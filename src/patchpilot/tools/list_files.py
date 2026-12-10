from __future__ import annotations

import os
from pathlib import Path

from pydantic import Field

from patchpilot.sandbox.paths import PROTECTED_NAMES, PathViolation, resolve_inside, to_display
from patchpilot.tools.base import Tool, ToolContext, ToolError, ToolErrorCode, ToolInput, ToolOutput

_SKIPPED_DIRS = PROTECTED_NAMES | {"__pycache__", ".pytest_cache"}


class ListFilesInput(ToolInput):
    path: str = Field(default=".", max_length=1024, description="Directory, relative to the repo.")
    max_depth: int = Field(default=3, ge=1, le=10)
    max_entries: int = Field(default=200, ge=1, le=1000)


class ListFilesOutput(ToolOutput):
    path: str
    entries: list[str]
    truncated: bool


class ListFilesTool(Tool[ListFilesInput, ListFilesOutput]):
    name = "list_files"
    description = (
        "List files under a repository directory. Directories end with '/', symlinks with '@'. "
        "Symlinked directories are not followed. .git is never listed."
    )
    input_model = ListFilesInput

    def run(self, args: ListFilesInput, ctx: ToolContext) -> ListFilesOutput:
        root = ctx.workspace.root
        try:
            start = resolve_inside(root, args.path)
        except PathViolation as exc:
            raise ToolError(ToolErrorCode.RESTRICTED, str(exc)) from exc
        if not start.exists():
            raise ToolError(ToolErrorCode.NOT_FOUND, f"No such directory: {args.path}")
        if not start.is_dir():
            raise ToolError(ToolErrorCode.VALIDATION, f"Not a directory: {args.path}")
        entries: list[str] = []
        truncated = _walk(root, start, 1, args.max_depth, args.max_entries, entries)
        return ListFilesOutput(path=to_display(root, start), entries=entries, truncated=truncated)


def _walk(root: Path, directory: Path, depth: int, max_depth: int, limit: int,
          entries: list[str]) -> bool:  # fmt: skip
    """Depth-first, sorted listing. Returns True if the entry limit cut it short."""
    with os.scandir(directory) as iterator:
        children = sorted(iterator, key=lambda e: e.name)
    for child in children:
        if child.name in _SKIPPED_DIRS:
            continue
        if len(entries) >= limit:
            return True
        rel = to_display(root, Path(child.path))
        if child.is_symlink():
            entries.append(f"{rel}@")
        elif child.is_dir(follow_symlinks=False):
            entries.append(f"{rel}/")
            if depth < max_depth and _walk(root, Path(child.path), depth + 1, max_depth,
                                           limit, entries):  # fmt: skip
                return True
        else:
            entries.append(rel)
    return False
