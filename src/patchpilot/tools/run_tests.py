"""Run the repository's tests in the Docker sandbox.

The command is fixed by `DockerTestRunner`; the model can only narrow which
tests run, by passing pytest node IDs such as `tests/test_x.py::test_name`.
"""

from __future__ import annotations

import re

from pydantic import Field, field_validator

from patchpilot.sandbox.docker_runner import TestCounts, TestRunnerError, TestStatus
from patchpilot.sandbox.paths import PathViolation, resolve_inside
from patchpilot.tools.base import Tool, ToolContext, ToolError, ToolErrorCode, ToolInput, ToolOutput

MAX_TARGETS = 20
MAX_OUTPUT_CHARS = 6000
# path[::name[::name...]] using a conservative character set. The leading
# character can never be '-', so a target can never be read as a pytest option.
_TARGET = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./-]*(::[A-Za-z0-9_.\[\]-]+)*$")


class RunTestsInput(ToolInput):
    targets: list[str] = Field(
        default_factory=list,
        max_length=MAX_TARGETS,
        description="Optional pytest node IDs or test file paths. Empty = whole suite.",
    )

    @field_validator("targets")
    @classmethod
    def _check_targets(cls, value: list[str]) -> list[str]:
        for target in value:
            if len(target) > 300 or not _TARGET.fullmatch(target):
                raise ValueError(f"invalid test target: {target!r}")
        return value


class RunTestsOutput(ToolOutput):
    status: TestStatus
    exit_code: int | None
    counts: TestCounts | None
    failing_tests: list[str]
    duration_s: float
    output_tail: str
    note: str


class RunTestsTool(Tool[RunTestsInput, RunTestsOutput]):
    name = "run_tests"
    description = (
        "Run the repository's pytest suite (or the given node IDs) in an isolated, "
        "network-less container. Returns status, counts, failing tests and the end of the output."
    )
    input_model = RunTestsInput

    def run(self, args: RunTestsInput, ctx: ToolContext) -> RunTestsOutput:
        root = ctx.workspace.root
        for target in args.targets:
            file_part = target.split("::", 1)[0]
            try:
                path = resolve_inside(root, file_part)
            except PathViolation as exc:
                raise ToolError(ToolErrorCode.RESTRICTED, f"{target}: {exc}") from exc
            if not path.exists():
                raise ToolError(ToolErrorCode.NOT_FOUND, f"No such test path: {file_part}")
        try:
            result = ctx.test_runner.run(root, args.targets)
        except TestRunnerError as exc:
            raise ToolError(ToolErrorCode.ENVIRONMENT, str(exc), fatal=True) from exc
        tail = result.output_tail
        if len(tail) > MAX_OUTPUT_CHARS or result.output_truncated:
            tail = "[... earlier output omitted ...]\n" + tail[-MAX_OUTPUT_CHARS:]
        return RunTestsOutput(
            status=result.status,
            exit_code=result.exit_code,
            counts=result.counts,
            failing_tests=result.failing_tests[:50],
            duration_s=result.duration_s,
            output_tail=tail,
            note=result.note,
        )
