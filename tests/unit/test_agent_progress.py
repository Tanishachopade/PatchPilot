"""Progress observer, cancel check and test-result summaries of the agent loop (W5, W6),
and the shared run service used by the CLI and the web worker."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from patchpilot.agent.loop import AgentRunner
from patchpilot.agent.progress import AgentCancelled, ProgressEvent
from patchpilot.agent.result import MAX_SUMMARY_FAILING_TESTS, AgentResult
from patchpilot.agent.service import price_table_or_empty, run_agent
from patchpilot.config import AgentLimits, PatchPilotConfig
from patchpilot.domain import TerminationReason
from patchpilot.llm.pricing import PriceTable
from patchpilot.sandbox import docker_runner as dr
from patchpilot.sandbox.workspace import Workspace
from patchpilot.tools.base import ToolContext
from patchpilot.tools.registry import build_registry
from tests.helpers import FakeTestRunner, fake_result, make_context
from tests.unit.test_agent_loop import FIX, TASK, replay, step, text, tool

FAILING = "test_calculator.py::test_add"
SECRET_RATIONALE = "RATIONALE-MUST-NOT-APPEAR-IN-EVENTS"


def full_run_steps() -> list[dict[str, Any]]:
    return [
        step(text(SECRET_RATIONALE), tool("list_files", "c1")),
        step(tool("read_file", "c2", path="calculator.py")),
        step(tool("run_tests", "c3")),
        step(tool("apply_edit", "c4", **FIX)),
        step(tool("run_tests", "c5")),
        step(tool("submit_patch", "c6", summary="Fix add")),
    ]


def fresh_context(workspace: Workspace) -> tuple[ToolContext, FakeTestRunner]:
    runner = FakeTestRunner(
        [fake_result(dr.TestStatus.FAILED, failing=[FAILING])],
        default=fake_result(dr.TestStatus.PASSED),
    )
    return make_context(workspace, runner), runner


def run_with(ctx: ToolContext, steps: list[dict[str, Any]], **hooks: Any) -> AgentResult:
    runner = AgentRunner(replay(*steps), build_registry(), AgentLimits(), **hooks)
    return runner.run(TASK, ctx)


def comparable(result: AgentResult) -> dict[str, Any]:
    """The run record without values that differ between any two runs (ids, timings)."""
    data = result.model_dump(mode="json")
    data.pop("run_id")
    data["metrics"].pop("wall_time_s")
    for s in data["steps"]:
        s.pop("latency_s")
        for call in s["tool_calls"]:
            call.pop("duration_s")
            if call["test_summary"] is not None:
                call["test_summary"].pop("duration_s")
    return data


@pytest.fixture
def second_workspace(source_repo: Path) -> Any:
    ws = Workspace.create(source_repo)
    yield ws
    ws.cleanup()


# -- observer ----------------------------------------------------------------------------


def test_observer_does_not_change_the_result(
    workspace: Workspace, second_workspace: Workspace
) -> None:
    ctx_a, _ = fresh_context(workspace)
    ctx_b, _ = fresh_context(second_workspace)
    events: list[ProgressEvent] = []
    without = run_with(ctx_a, full_run_steps())
    with_observer = run_with(
        ctx_b, full_run_steps(), observer=events.append, should_cancel=lambda: False
    )
    assert without.termination_reason is TerminationReason.PATCH_SUBMITTED
    assert comparable(without) == comparable(with_observer)
    assert events


def test_observer_receives_ordered_structured_events(workspace: Workspace) -> None:
    ctx, _ = fresh_context(workspace)
    events: list[ProgressEvent] = []
    result = run_with(ctx, full_run_steps(), observer=events.append)

    kinds = [e.kind for e in events]
    assert kinds[0] == "run_started" and kinds[-1] == "run_finished"
    assert kinds.count("step_started") == 6
    tools = [(e.step, e.tool, e.status) for e in events if e.kind == "tool_finished"]
    assert tools == [
        (1, "list_files", "ok"),
        (2, "read_file", "ok"),
        (3, "run_tests", "ok"),
        (4, "apply_edit", "ok"),
        (5, "run_tests", "ok"),
        (6, "submit_patch", "ok"),
    ]
    assert events[-1].termination_reason is TerminationReason.PATCH_SUBMITTED
    assert events[-1].step == result.metrics.steps == 6


def test_events_never_carry_arguments_rationale_or_patch(workspace: Workspace) -> None:
    ctx, _ = fresh_context(workspace)
    events: list[ProgressEvent] = []
    result = run_with(ctx, full_run_steps(), observer=events.append)
    assert result.submission is not None
    dumped = "\n".join(e.model_dump_json() for e in events)
    for forbidden in (
        SECRET_RATIONALE,
        "return a + b",
        "return a - b",
        '"path"',  # tool arguments (failing-test node IDs may name files; that is intended)
        "Fix add",
        result.submission.patch_sha256,
        "c1",
    ):
        assert forbidden not in dumped


def test_unknown_tool_names_are_labelled_unknown_in_events(workspace: Workspace) -> None:
    ctx, _ = fresh_context(workspace)
    events: list[ProgressEvent] = []
    run_with(
        ctx,
        [step(tool("rm_rf_everything", "x1")), step(tool("submit_patch", summary="s"))],
        observer=events.append,
    )
    finished = [e for e in events if e.kind == "tool_finished"]
    assert (finished[0].tool, finished[0].status, finished[0].error_code) == (
        "unknown",
        "invalid",
        "unknown_tool",
    )


def test_a_failing_observer_never_changes_the_run(
    workspace: Workspace, second_workspace: Workspace, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(event: ProgressEvent) -> None:
        raise RuntimeError("observer bug")

    ctx_a, _ = fresh_context(workspace)
    ctx_b, _ = fresh_context(second_workspace)
    expected = run_with(ctx_a, full_run_steps())
    actual = run_with(ctx_b, full_run_steps(), observer=broken)
    assert comparable(actual) == comparable(expected)
    assert "Progress observer failed" in caplog.text


# -- cancel ------------------------------------------------------------------------------


def test_cancel_before_the_first_step_makes_no_llm_call(workspace: Workspace) -> None:
    ctx, test_runner = fresh_context(workspace)
    provider = replay(*full_run_steps())
    runner = AgentRunner(provider, build_registry(), AgentLimits(), should_cancel=lambda: True)
    with pytest.raises(AgentCancelled) as info:
        runner.run(TASK, ctx)
    assert info.value.steps == 0
    assert provider.remaining == 6
    assert test_runner.calls == []
    assert ctx.submission is None


def test_cancel_between_tool_calls_of_one_step(workspace: Workspace) -> None:
    ctx, test_runner = fresh_context(workspace)
    events: list[ProgressEvent] = []

    def finished() -> int:
        return sum(e.kind == "tool_finished" for e in events)

    with pytest.raises(AgentCancelled) as info:
        run_with(
            ctx,
            [step(tool("list_files", "a"), tool("run_tests", "b"), tool("submit_patch", "c"))],
            observer=events.append,
            should_cancel=lambda: finished() >= 1,
        )
    assert info.value.steps == 1
    assert finished() == 1  # run_tests and submit_patch never ran
    assert test_runner.calls == []
    assert ctx.submission is None
    assert events[-1].kind == "tool_finished"  # no run_finished: there is no result


def test_cancel_between_steps(workspace: Workspace) -> None:
    ctx, _ = fresh_context(workspace)
    events: list[ProgressEvent] = []

    def started() -> int:
        return sum(e.kind == "step_started" for e in events)

    with pytest.raises(AgentCancelled) as info:
        run_with(
            ctx, full_run_steps(), observer=events.append, should_cancel=lambda: started() >= 2
        )
    assert info.value.steps == 2


def test_a_failing_cancel_check_stops_the_run(workspace: Workspace) -> None:
    ctx, _ = fresh_context(workspace)

    def broken() -> bool:
        raise OSError("cannot read the cancel flag")

    with pytest.raises(OSError, match="cancel flag"):
        run_with(ctx, full_run_steps(), should_cancel=broken)


# -- test-result summaries (W6) ---------------------------------------------------------


def test_run_tests_calls_record_a_test_summary(workspace: Workspace) -> None:
    ctx, _ = fresh_context(workspace)
    events: list[ProgressEvent] = []
    result = run_with(ctx, full_run_steps(), observer=events.append)
    calls = [c for s in result.steps for c in s.tool_calls]
    summaries = {c.call_id: c.test_summary for c in calls}
    first, second = summaries["c3"], summaries["c5"]
    assert first is not None and second is not None
    assert (first.status, first.exit_code, first.failing_tests) == (
        dr.TestStatus.FAILED,
        1,
        [FAILING],
    )
    assert first.counts is not None and first.counts.failed == 1
    assert (second.status, second.failing_tests, second.failing_tests_truncated) == (
        dr.TestStatus.PASSED,
        [],
        False,
    )
    assert all(summaries[k] is None for k in ("c1", "c2", "c4", "c6"))
    from_events = [e.test_summary for e in events if e.tool == "run_tests"]
    assert from_events == [first, second]
    # The model's view (output tail) is not part of the summary.
    assert "fake output" not in first.model_dump_json()


def test_a_long_failing_list_is_capped_and_marked(workspace: Workspace) -> None:
    failing = [f"test_x.py::t{i}" for i in range(MAX_SUMMARY_FAILING_TESTS + 7)]
    runner = FakeTestRunner(
        [fake_result(dr.TestStatus.FAILED, failing=failing)],
        default=fake_result(dr.TestStatus.PASSED),
    )
    result = run_with(
        make_context(workspace, runner),
        [
            step(tool("run_tests", "t")),
            step(tool("apply_edit", **FIX)),
            step(tool("submit_patch", summary="s")),
        ],
    )
    summary = result.steps[0].tool_calls[0].test_summary
    assert summary is not None
    assert summary.failing_tests == failing[:MAX_SUMMARY_FAILING_TESTS]
    assert summary.failing_tests_truncated is True


def test_a_test_runner_error_records_no_summary(workspace: Workspace) -> None:
    runner = FakeTestRunner(
        [dr.TestRunnerError("docker missing")], default=fake_result(dr.TestStatus.PASSED)
    )
    result = run_with(
        make_context(workspace, runner),
        [
            step(tool("run_tests", "t")),
            step(tool("apply_edit", **FIX)),
            step(tool("submit_patch", summary="s")),
        ],
    )
    call = result.steps[0].tool_calls[0]
    assert call.status == "error"
    assert call.test_summary is None


# -- shared service ----------------------------------------------------------------------


def test_run_agent_service_runs_the_six_tools(workspace: Workspace, tmp_path: Path) -> None:
    cfg = PatchPilotConfig()
    test_runner = FakeTestRunner(default=fake_result(dr.TestStatus.PASSED))
    events: list[ProgressEvent] = []
    result = run_agent(
        cfg,
        replay(
            step(tool("run_tests")),
            step(tool("apply_edit", **FIX)),
            step(tool("submit_patch", summary="s")),
        ),
        TASK,
        workspace,
        test_runner=test_runner,
        price_table=price_table_or_empty(tmp_path / "missing.toml"),
        observer=events.append,
    )
    assert result.termination_reason is TerminationReason.PATCH_SUBMITTED
    assert len(test_runner.calls) == 1
    assert events[-1].kind == "run_finished"


def test_missing_price_table_means_unknown_costs(tmp_path: Path) -> None:
    table = price_table_or_empty(tmp_path / "missing.toml")
    assert table == PriceTable()
