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

# Build/test by-products that must never appear in a patch.
_GIT_EXCLUDES = "__pycache__/\n*.py[cod]\n.pytest_cache/\n"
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

    def _git(self, *args: str) -> str:
        argv = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.quotepath=off", *args]
        try:
            completed = subprocess.run(
                argv,
                cwd=self.root,
                env=_git_env(self._private_parent),
                capture_output=True,
                text=True,
                timeout=_GIT_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise WorkspaceError(f"git {args[0]} failed to run: {exc}") from exc
        if completed.returncode != 0:
            raise WorkspaceError(f"git {args[0]} failed: {completed.stderr.strip()[-500:]}")
        return completed.stdout

    def _init_baseline(self) -> None:
        self._git("init", "--quiet")
        (self.root / ".git" / "info" / "exclude").write_text(_GIT_EXCLUDES, encoding="utf-8")
        self._git("add", "--all")
        self._git(
            "-c", "user.name=PatchPilot", "-c", "user.email=patchpilot@localhost",
            "-c", "commit.gpgsign=false",
            "commit", "--quiet", "--no-verify", "--allow-empty", "-m", "PatchPilot baseline",
        )  # fmt: skip

    def diff(self) -> str:
        """Unified diff of all changes (including new files) against the baseline."""
        self._git("add", "--all")
        return self._git("diff", "--cached", "--no-color", "--no-ext-diff", "--no-textconv",
                         "--binary", "HEAD")  # fmt: skip

    def diff_stats(self) -> PatchStats:
        self._git("add", "--all")
        output = self._git("diff", "--cached", "--numstat", "--no-renames", "HEAD")
        files, insertions, deletions = [], 0, 0
        for line in output.splitlines():
            added, removed, name = line.split("\t", 2)
            files.append(name)
            # Binary files report "-" for line counts.
            insertions += int(added) if added.isdigit() else 0
            deletions += int(removed) if removed.isdigit() else 0
        return PatchStats(files_changed=files, insertions=insertions, deletions=deletions)

    def cleanup(self) -> None:
        shutil.rmtree(self._private_parent, ignore_errors=False)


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
