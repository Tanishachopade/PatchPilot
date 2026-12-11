from __future__ import annotations

from pydantic import Field, model_validator

from patchpilot.sandbox.paths import PathViolation, resolve_inside, to_display
from patchpilot.sandbox.safe_fs import FileTooLargeError, NotRegularFileError, read_regular_file
from patchpilot.tools.base import Tool, ToolContext, ToolError, ToolErrorCode, ToolInput, ToolOutput

MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_LINES_PER_READ = 500


class ReadFileInput(ToolInput):
    path: str = Field(max_length=1024, description="File path, relative to the repository.")
    start_line: int = Field(default=1, ge=1)
    end_line: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _check_range(self) -> ReadFileInput:
        if self.end_line is not None and self.end_line < self.start_line:
            raise ValueError("end_line must be >= start_line")
        return self


class ReadFileOutput(ToolOutput):
    path: str
    start_line: int
    end_line: int
    total_lines: int
    content: str
    truncated: bool


class ReadFileTool(Tool[ReadFileInput, ReadFileOutput]):
    name = "read_file"
    description = (
        f"Read a UTF-8 text file (1-based, inclusive line range; at most {MAX_LINES_PER_READ} "
        "lines per call). 'truncated' is true when more lines follow."
    )
    input_model = ReadFileInput

    def run(self, args: ReadFileInput, ctx: ToolContext) -> ReadFileOutput:
        root = ctx.workspace.root
        try:
            path = resolve_inside(root, args.path)
        except PathViolation as exc:
            raise ToolError(ToolErrorCode.RESTRICTED, str(exc)) from exc
        try:
            # Opened component by component without following symlinks (safe_fs),
            # so the file read is exactly the one that passed the check above.
            data = read_regular_file(root, path, MAX_FILE_BYTES).data
        except FileNotFoundError as exc:
            raise ToolError(ToolErrorCode.NOT_FOUND, f"No such file: {args.path}") from exc
        except NotRegularFileError as exc:
            code = ToolErrorCode.VALIDATION if exc.kind == "directory" else ToolErrorCode.RESTRICTED
            raise ToolError(code, f"Not a regular file ({exc.kind}): {args.path}") from exc
        except PathViolation as exc:
            raise ToolError(ToolErrorCode.RESTRICTED, str(exc)) from exc
        except FileTooLargeError as exc:
            raise ToolError(ToolErrorCode.RESTRICTED, "File is larger than 2 MiB") from exc
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ToolError(ToolErrorCode.RESTRICTED, "File is binary or not UTF-8") from exc
        lines = text.splitlines(keepends=True)
        total = len(lines)
        if total and args.start_line > total:
            raise ToolError(
                ToolErrorCode.VALIDATION, f"start_line {args.start_line} is past the end ({total})"
            )
        requested_end = args.end_line if args.end_line is not None else total
        end = min(requested_end, total, args.start_line + MAX_LINES_PER_READ - 1)
        chunk = "".join(lines[args.start_line - 1 : end])
        return ReadFileOutput(
            path=to_display(root, path),
            start_line=args.start_line,
            end_line=end,
            total_lines=total,
            content=chunk,
            truncated=end < total,
        )
