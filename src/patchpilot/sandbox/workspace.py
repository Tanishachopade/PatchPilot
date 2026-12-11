"""Disposable working copies of a repository.

`Workspace.create` copies a source repository into a fresh private temporary
directory and records a git baseline commit there. The agent only ever touches
the copy, so the original repository is never modified, and `diff()` against
the baseline gives an exact patch.

Git is run with an isolated configuration (no system or global config, hooks
disabled), so a user's or attacker's git settings cannot run commands during
baseline creation or diffing.

File modes in the copy are set deliberately, never copied from the source
filesystem: some filesystems report misleading permission bits (WSL's DrvFS
shows every file as 0777). A file tracked by git gets the mode git records for
it (100755 -> 0755, otherwise 0644); every other file gets 0644, so no file
becomes executable just because its filesystem says so. The baseline therefore
records the source repository's real modes, and the copy's own git keeps
detecting genuine mode changes (core.fileMode is left on).
"""

from __future__ import annotations

import logging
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
_TRACKED_EXECUTABLE = "100755"

logger = logging.getLogger(__name__)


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
            _set_modes(root, _tracked_executables(source, private_parent))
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

    def apply_patch(self, patch: str) -> None:
        """Apply `patch` to this copy (used by the evaluator on a fresh copy).
        Raises WorkspaceError if it does not apply cleanly."""
        self._git("apply", "--whitespace=nowarn", "-", stdin=patch.encode("utf-8"))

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


def _tracked_executables(source: Path, home: Path) -> set[str] | None:
    """Paths (relative to `source`) that the source's git index records as 100755.

    Returns None if `source` is not inside a git work tree (or git refuses to
    read it). Only reads the source repository: optional locks are disabled so
    the index is never rewritten, the repository's fsmonitor and hooks are
    switched off so its config cannot run commands, and no system or global
    config is loaded.
    """
    argv = [
        "git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
        "-c", "core.quotepath=off", "ls-files", "--stage", "-z", "--", ".",
    ]  # fmt: skip
    env = {**_git_env(home), "GIT_OPTIONAL_LOCKS": "0"}
    try:
        completed = subprocess.run(
            argv, cwd=source, env=env, capture_output=True, timeout=_GIT_TIMEOUT_S, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorkspaceError(f"git ls-files failed to run: {exc}") from exc
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        logger.info("Source is not a usable git work tree; all files copied as 0644 (%s)",
                    detail[-200:])  # fmt: skip
        return None
    executables: set[str] = set()
    for record in completed.stdout.split(b"\0"):
        if not record:
            continue
        meta, _, raw_path = record.partition(b"\t")
        mode = meta.split(b" ", 1)[0].decode("ascii", errors="replace")
        if mode == _TRACKED_EXECUTABLE:
            executables.add(os.fsdecode(raw_path))
    return executables


def _set_modes(root: Path, tracked_executables: set[str] | None) -> None:
    """Give every copied file and directory a deliberate mode (see module docstring).

    Directories get 0755 and files 0644, except files git tracks as 100755,
    which get 0755. The container's unprivileged user can read everything; the
    0700 parent still keeps other local users out. Setuid/setgid/sticky bits
    and group/world write bits from the source never survive. Symlinks are left
    untouched (their own mode is meaningless and they are never followed).
    """
    executables = tracked_executables or set()
    dropped = 0
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames:
            path = Path(directory) / name
            if stat.S_ISDIR(path.lstat().st_mode):
                path.chmod(0o755)
        for name in filenames:
            path = Path(directory) / name
            if not stat.S_ISREG(path.lstat().st_mode):
                continue  # symlinks: left as they are, never followed
            relative = path.relative_to(root).as_posix()
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    continue
                mode = 0o755 if relative in executables else 0o644
                if mode == 0o644 and info.st_mode & 0o111:
                    dropped += 1
                os.fchmod(fd, mode)
            finally:
                os.close(fd)
    root.chmod(0o755)
    if dropped:
        logger.debug("Execute permission not carried over for %d untracked file(s)", dropped)
