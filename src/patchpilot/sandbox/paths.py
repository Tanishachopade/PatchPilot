"""Safe resolution of model-supplied paths inside a workspace.

Every path the model sends is treated as hostile. The check is done on the
*resolved* path (symlinks followed), because a lexical check alone accepts
`link -> /etc` style escapes.

Known limitation (documented in the design, hardened in Phase 3): this is a
check-then-use pattern, so a symlink swapped in between the check and the use
could still redirect access. In Phase 2 nothing else writes to the workspace
while a tool runs: test containers mount it read-only, and `apply_edit` never
creates symlinks.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath

PROTECTED_NAMES = frozenset({".git"})
MAX_PATH_LENGTH = 1024


class PathViolation(ValueError):
    """A model-supplied path is malformed or points outside the allowed area."""


def normalize_relative(user_path: str) -> PurePosixPath:
    """Validate the *syntax* of a model-supplied relative POSIX path."""
    if not isinstance(user_path, str) or len(user_path) > MAX_PATH_LENGTH:
        raise PathViolation("path must be a string of at most 1024 characters")
    if "\x00" in user_path:
        raise PathViolation("path contains a NUL byte")
    if "\\" in user_path:
        raise PathViolation("use forward slashes in paths")
    if user_path.startswith("/") or (len(user_path) > 1 and user_path[1] == ":"):
        raise PathViolation("absolute paths are not allowed; use a path relative to the repository")
    relative = PurePosixPath(user_path or ".")
    if ".." in relative.parts:
        raise PathViolation("'..' is not allowed in paths")
    if any(part in PROTECTED_NAMES for part in relative.parts):
        raise PathViolation("access to .git is not allowed")
    return relative


def resolve_inside(root: Path, user_path: str) -> Path:
    """Return the resolved absolute path for `user_path`, guaranteed to be inside `root`."""
    relative = normalize_relative(user_path)
    real_root = root.resolve(strict=True)
    resolved = (real_root / relative).resolve(strict=False)
    if resolved != real_root and not resolved.is_relative_to(real_root):
        raise PathViolation("path resolves outside the repository (symlink escape)")
    inner = resolved.relative_to(real_root).parts
    if any(part in PROTECTED_NAMES for part in inner):
        raise PathViolation("access to .git is not allowed")
    return resolved


def to_display(root: Path, absolute: Path) -> str:
    """Workspace-relative POSIX path for messages to the model."""
    relative = absolute.relative_to(root.resolve())
    return relative.as_posix() if relative.parts else "."
