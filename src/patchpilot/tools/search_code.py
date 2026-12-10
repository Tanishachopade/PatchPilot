"""Code search via ripgrep, run on the host (it only reads files).

The argument list is built here; the model supplies only the pattern, an
optional glob and a result limit. The pattern is passed with `--regexp`, so a
pattern such as `--pre=/bin/sh` is always treated as a pattern, never as a flag.
ripgrep's config file is disabled (`--no-config`) and it gets a minimal
environment, so user-level ripgrep settings cannot change its behaviour.
"""

from __future__ import annotations

import json
import os
import subprocess

from pydantic import Field, field_validator

from patchpilot.tools.base import Tool, ToolContext, ToolError, ToolErrorCode, ToolInput, ToolOutput

SEARCH_TIMEOUT_S = 20.0
MAX_LINE_CHARS = 300


class SearchCodeInput(ToolInput):
    pattern: str = Field(min_length=1, max_length=500)
    is_regex: bool = Field(default=False, description="false = literal text search")
    path_glob: str | None = Field(default=None, max_length=200, description="e.g. 'src/**/*.py'")
    max_results: int = Field(default=50, ge=1, le=200)

    @field_validator("path_glob")
    @classmethod
    def _check_glob(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value.startswith(("/", "!")) or ".." in value or "\\" in value or "\x00" in value:
            raise ValueError("glob must be relative, without '..', '!' or backslashes")
        return value


class SearchMatch(ToolOutput):
    path: str
    line: int
    text: str


class SearchCodeOutput(ToolOutput):
    matches: list[SearchMatch]
    truncated: bool


class SearchCodeTool(Tool[SearchCodeInput, SearchCodeOutput]):
    name = "search_code"
    description = (
        "Search file contents in the repository with ripgrep. Returns path, line number and "
        "line text for each match. Literal search unless is_regex is true."
    )
    input_model = SearchCodeInput

    def build_argv(self, rg_binary: str, args: SearchCodeInput) -> list[str]:
        argv = [
            rg_binary,
            "--json",
            "--no-config",
            "--hidden",
            "--no-follow",
            "--max-filesize",
            "1M",
            "--max-columns",
            "1000",
        ]
        if not args.is_regex:
            argv.append("--fixed-strings")
        if args.path_glob is not None:
            argv += ["--glob", args.path_glob]
        # Applied last so it overrides any user glob: .git is never searched.
        argv += ["--glob", "!.git"]
        argv += ["--regexp", args.pattern, "."]
        return argv

    def run(self, args: SearchCodeInput, ctx: ToolContext) -> SearchCodeOutput:
        if ctx.rg_binary is None:
            raise ToolError(ToolErrorCode.ENVIRONMENT, "ripgrep (rg) is not installed", fatal=True)
        try:
            completed = subprocess.run(
                self.build_argv(ctx.rg_binary, args),
                cwd=ctx.workspace.root,
                env={"PATH": os.environ.get("PATH", "")},
                capture_output=True,
                timeout=SEARCH_TIMEOUT_S,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ToolError(ToolErrorCode.EXECUTION, "Search timed out; narrow it") from exc
        if completed.returncode == 2:
            message = completed.stderr.decode("utf-8", "replace").strip()[-300:]
            raise ToolError(ToolErrorCode.VALIDATION, f"Search failed: {message}")
        return _parse(completed.stdout, args.max_results)


def _parse(stdout: bytes, limit: int) -> SearchCodeOutput:
    matches: list[SearchMatch] = []
    truncated = False
    for raw in stdout.splitlines():
        event = json.loads(raw)
        if event.get("type") != "match":
            continue
        data = event["data"]
        path_text = data["path"].get("text")
        line_text = data["lines"].get("text")
        if path_text is None or line_text is None:
            continue  # non-UTF-8 path or content: skipped rather than mangled
        if len(matches) >= limit:
            truncated = True
            break
        path = path_text.removeprefix("./")
        matches.append(
            SearchMatch(
                path=path, line=data["line_number"], text=line_text.rstrip("\n")[:MAX_LINE_CHARS]
            )
        )
    return SearchCodeOutput(matches=matches, truncated=truncated)
