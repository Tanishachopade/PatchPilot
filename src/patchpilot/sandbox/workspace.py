"""Disposable working copies of a repository.

`Workspace.create` copies a source repository into a fresh private temporary
directory and records a git baseline commit there. The agent only ever touches
the copy, so the original repository is never modified, and `diff()` against
the baseline gives an exact patch.

Git is run with an isolated configuration (no system or global config, hooks
disabled), so a user's or attacker's git settings cannot run commands during
baseline creation or diffing.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from patchpilot.sandbox.paths import PROTECTED_NAMES
from patchpilot.sandbox.safe_fs import file_kind

# Every file is added, including ones the repository's own .gitignore lists, so
# no edit can be hidden from the patch. Only build/test by-products are excluded.
_ADD_PATHSPEC = (
    "--", ".",
    ":(exclude,glob)**/__pycache__/**",
    ":(exclude,glob)**/*.py[cod]",
    ":(exclude,glob)**/.pytest_cache/**",
)  # fmt: skip
# Highest-precedence attributes: disable end-of-line conversion, filters and
# re-encoding that a repository's .gitattributes could request, and reset `diff`
# to git's own text/binary detection (a repository's `-diff` would otherwise
# hide a text change behind a binary patch). The patch is then byte-exact.
_GIT_ATTRIBUTES = "* -text -eol -filter -ident -working-tree-encoding !diff\n"
_DIFF_OPTIONS = (
    "--no-color", "--no-ext-diff", "--no-textconv", "--binary", "--full-index",
    "--no-renames", "--src-prefix=a/", "--dst-prefix=b/",
)  # fmt: skip
_GIT_TIMEOUT_S = 60.0


class WorkspaceError(Exception):
    """Creating, diffing or cleaning up a workspace failed."""


class PatchStats(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    files_changed: list[str]
    insertions: int
    deletions: int


def _git_env(home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    }


def _ignore_protected(_directory: str, names: list[str]) -> set[str]:
    return {name for name in names if name in PROTECTED_NAMES}


class Workspace:
    def __init__(self, root: Path, private_parent: Path) -> None:
        self.root = root
        self._private_parent = private_parent

    @classmethod
    def create(cls, source: Path) -> Workspace:
        source = source.resolve(strict=True)
        if not source.is_dir():
            raise WorkspaceError(f"Source repository is not a directory: {source}")
        # mkdtemp creates the parent with mode 0700: other local users cannot enter it.
        _check_file_types(source)
        private_parent = Path(tempfile.mkdtemp(prefix="patchpilot-ws-"))
        root = private_parent / "repo"
        try:
            # symlinks=True copies links as links. Following them could copy files
            # from outside the repository into the workspace.
            shutil.copytree(source, root, symlinks=True, ignore=_ignore_protected)
            _make_world_readable(root)
            workspace = cls(root, private_parent)
            workspace._init_baseline()
        except (OSError, WorkspaceError):
            shutil.rmtree(private_parent, ignore_errors=True)
            raise
        return workspace

    def _git(self, *args: str, stdin: bytes | None = None) -> bytes:
        # Bytes, not text: text mode would turn \r\n into \n and corrupt patches
        # for files with Windows line endings.
        argv = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.quotepath=off", *args]
        try:
            completed = subprocess.run(
                argv,
                cwd=self.root,
                env=_git_env(self._private_parent),
                input=stdin,
                capture_output=True,
                timeout=_GIT_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise WorkspaceError(f"git {args[0]} failed to run: {exc}") from exc
        if completed.returncode != 0:
            stderr = completed.stderr.decode("utf-8", errors="replace").strip()
            raise WorkspaceError(f"git {args[0]} failed: {stderr[-500:]}")
        return completed.stdout

    def _init_baseline(self) -> None:
        self._git("init", "--quiet")
        (self.root / ".git" / "info" / "attributes").write_text(_GIT_ATTRIBUTES, encoding="utf-8")
        self._git("add", "--all", "--force", *_ADD_PATHSPEC)
        self._git(
            "-c", "user.name=PatchPilot", "-c", "user.email=patchpilot@localhost",
            "-c", "commit.gpgsign=false",
            "commit", "--quiet", "--no-verify", "--allow-empty", "-m", "PatchPilot baseline",
        )  # fmt: skip

    def diff(self) -> str:
        """Unified diff of all changes (including new files) against the baseline.

        Deterministic for the same changes: isolated git config, full blob hashes,
        fixed prefixes, no renames, no external diff or text conversion.
        """
        self._git("add", "--all", "--force", *_ADD_PATHSPEC)
        raw = self._git("diff", "--cached", *_DIFF_OPTIONS, "HEAD")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise WorkspaceError("The patch is not valid UTF-8") from exc

    def diff_stats(self) -> PatchStats:
        self._git("add", "--all", "--force", *_ADD_PATHSPEC)
        output = self._git("diff", "--cached", "--numstat", "-z", "--no-renames", "HEAD")
        files, insertions, deletions = [], 0, 0
        for record in output.decode("utf-8", errors="replace").split("\0"):
            if not record:
                continue
            added, removed, name = record.split("\t", 2)
            files.append(name)
            # Binary files report "-" for line counts.
            insertions += int(added) if added.isdigit() else 0
            deletions += int(removed) if removed.isdigit() else 0
        return PatchStats(files_changed=files, insertions=insertions, deletions=deletions)

    def patch_applies(self, patch: str) -> tuple[bool, str]:
        """Check (without changing anything) whether `patch` applies to this copy."""
        try:
            self._git("apply", "--check", "--whitespace=nowarn", "-", stdin=patch.encode("utf-8"))
        except WorkspaceError as exc:
            return False, str(exc)
        return True, ""

    def cleanup(self) -> None:
        shutil.rmtree(self._private_parent, ignore_errors=False)


def _check_file_types(source: Path) -> None:
    """Refuse repositories containing FIFOs, sockets or device files.

    Copying a FIFO or character device would block or read without end, and no
    source repository legitimately needs one. Symlinks are allowed (copied as
    links, never followed); .git is skipped because it is not copied.
    """
    for directory, dirnames, filenames in os.walk(source, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in PROTECTED_NAMES]
        for name in [*dirnames, *filenames]:
            path = Path(directory) / name
            mode = path.lstat().st_mode
            if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode)):
                relative = path.relative_to(source).as_posix()
                raise WorkspaceError(
                    f"Unsupported file type in repository ({file_kind(mode)}): {relative}"
                )


def _make_world_readable(root: Path) -> None:
    """Let the container's unprivileged user read the copy (the 0700 parent still
    keeps other local users out). Symlinks are left untouched."""
    for directory, dirnames, filenames in os.walk(root):
        for name in [*dirnames, *filenames]:
            path = Path(directory) / name
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                continue
            extra = stat.S_IRGRP | stat.S_IROTH
            if stat.S_ISDIR(info.st_mode):
                extra |= stat.S_IXGRP | stat.S_IXOTH
            path.chmod(stat.S_IMODE(info.st_mode) | extra)
    root.chmod(0o755)
