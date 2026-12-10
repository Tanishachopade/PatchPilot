"""Exact, unique text replacement (or new-file creation) inside the workspace."""

from __future__ import annotations

import difflib
import os
import tempfile
from pathlib import Path

from pydantic import Field

from patchpilot.sandbox.paths import PathViolation, normalize_relative, resolve_inside, to_display
from patchpilot.tools.base import Tool, ToolContext, ToolError, ToolErrorCode, ToolInput, ToolOutput

MAX_FILE_BYTES = 1024 * 1024
MAX_TEXT_CHARS = 100_000
MAX_DIFF_LINES = 80


class ApplyEditInput(ToolInput):
    path: str = Field(max_length=1024)
    old_text: str = Field(
        max_length=MAX_TEXT_CHARS,
        description="Exact text to replace; must occur exactly once. Empty = create a new file.",
    )
    new_text: str = Field(max_length=MAX_TEXT_CHARS)


class ApplyEditOutput(ToolOutput):
    path: str
    created: bool
    diff: str


class ApplyEditTool(Tool[ApplyEditInput, ApplyEditOutput]):
    name = "apply_edit"
    description = (
        "Edit a repository file by replacing old_text, which must match exactly once "
        "(including whitespace), with new_text. With an empty old_text, creates a new file "
        "containing new_text. Symlinks and .git cannot be edited."
    )
    input_model = ApplyEditInput

    def run(self, args: ApplyEditInput, ctx: ToolContext) -> ApplyEditOutput:
        root = ctx.workspace.root
        try:
            path = resolve_inside(root, args.path)
            lexical = root.resolve() / normalize_relative(args.path)
        except PathViolation as exc:
            raise ToolError(ToolErrorCode.RESTRICTED, str(exc)) from exc
        if path != lexical:
            raise ToolError(ToolErrorCode.RESTRICTED, "Editing through a symlink is not allowed")
        if args.old_text == args.new_text:
            raise ToolError(ToolErrorCode.VALIDATION, "old_text and new_text are identical")
        if len(args.new_text.encode("utf-8")) > MAX_FILE_BYTES:
            raise ToolError(ToolErrorCode.RESTRICTED, "new_text is larger than 1 MiB")

        if args.old_text == "":
            return self._create(root, path, args.new_text)
        return self._replace(root, path, args)

    def _create(self, root: Path, path: Path, text: str) -> ApplyEditOutput:
        if path.exists() or path.is_symlink():
            raise ToolError(
                ToolErrorCode.VALIDATION, "File already exists; give old_text to modify it"
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(path, text, mode=0o644)
        return ApplyEditOutput(
            path=to_display(root, path), created=True, diff=_diff("", text, to_display(root, path))
        )

    def _replace(self, root: Path, path: Path, args: ApplyEditInput) -> ApplyEditOutput:
        if not path.exists():
            raise ToolError(ToolErrorCode.NOT_FOUND, f"No such file: {args.path}")
        if not path.is_file():
            raise ToolError(ToolErrorCode.VALIDATION, f"Not a regular file: {args.path}")
        if path.stat().st_size > MAX_FILE_BYTES:
            raise ToolError(ToolErrorCode.RESTRICTED, "File is larger than 1 MiB")
        try:
            # newline="" keeps \r\n line endings intact on read and write.
            with path.open(encoding="utf-8", newline="") as handle:
                original = handle.read()
        except UnicodeDecodeError as exc:
            raise ToolError(ToolErrorCode.RESTRICTED, "File is binary or not UTF-8") from exc
        occurrences = original.count(args.old_text)
        if occurrences == 0:
            raise ToolError(ToolErrorCode.VALIDATION, "old_text was not found in the file")
        if occurrences > 1:
            raise ToolError(
                ToolErrorCode.VALIDATION,
                f"old_text occurs {occurrences} times; include more context to make it unique",
            )
        updated = original.replace(args.old_text, args.new_text, 1)
        if len(updated.encode("utf-8")) > MAX_FILE_BYTES:
            raise ToolError(ToolErrorCode.RESTRICTED, "Edited file would exceed 1 MiB")
        _atomic_write(path, updated, mode=path.stat().st_mode & 0o777)
        display = to_display(root, path)
        return ApplyEditOutput(path=display, created=False, diff=_diff(original, updated, display))


def _atomic_write(path: Path, text: str, *, mode: int) -> None:
    """Write via a temp file and rename, so a failure never leaves a half-written file."""
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=".patchpilot-edit-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.chmod(temp_name, mode)
        os.replace(temp_name, path)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise


def _diff(before: str, after: str, name: str) -> str:
    lines = list(
        difflib.unified_diff(
            before.splitlines(keepends=True), after.splitlines(keepends=True),
            fromfile=f"a/{name}", tofile=f"b/{name}", n=2,
        )
    )  # fmt: skip
    if len(lines) > MAX_DIFF_LINES:
        lines = [*lines[:MAX_DIFF_LINES], "[... diff truncated ...]\n"]
    return "".join(lines)
