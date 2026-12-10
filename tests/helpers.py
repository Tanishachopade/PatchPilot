"""Shared test doubles. No network, no Docker, no API key."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from patchpilot.sandbox.docker_runner import TestCounts, TestRunnerError, TestRunResult, TestStatus
from patchpilot.sandbox.workspace import Workspace
from patchpilot.tools.base import ToolContext

SAMPLE_REPO = Path(__file__).parent / "fixtures" / "sample_repo"


def fake_result(status: TestStatus, *, failing: Sequence[str] = ()) -> TestRunResult:
    failed = len(failing)
    total = max(failed, 1) + 1
    return TestRunResult(
        status=status,
        exit_code={TestStatus.PASSED: 0, TestStatus.FAILED: 1}.get(status, 2),
        counts=TestCounts(total=total, passed=total - failed, failed=failed, errors=0, skipped=0),
        failing_tests=list(failing),
        duration_s=0.01,
        output_tail="fake output",
        output_truncated=False,
        note="",
    )


class FakeTestRunner:
    """Returns scripted results in order and records every call."""

    __test__ = False

    def __init__(
        self, results: Sequence[TestRunResult | TestRunnerError] = (), *, default: TestRunResult
    ) -> None:
        self._results = list(results)
        self._default = default
        self.calls: list[tuple[Path, list[str]]] = []

    def run(self, workspace: Path, targets: Sequence[str]) -> TestRunResult:
        self.calls.append((workspace, list(targets)))
        result = self._results.pop(0) if self._results else self._default
        if isinstance(result, TestRunnerError):
            raise result
        return result


def make_context(workspace: Workspace, runner: FakeTestRunner | None = None) -> ToolContext:
    from shutil import which

    if runner is None:
        runner = FakeTestRunner(default=fake_result(TestStatus.PASSED))
    return ToolContext(workspace=workspace, test_runner=runner, rg_binary=which("rg"))
