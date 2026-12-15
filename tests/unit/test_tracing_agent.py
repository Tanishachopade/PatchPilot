"""Traces produced by real agent runs (replay provider), the Docker runner and evaluations.

These use the same components as production: only the LLM (replay) and, where
noted, the test runner are scripted.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from patchpilot.agent.result import AgentResult
from patchpilot.config import RetryConfig, TelemetryConfig
from patchpilot.domain import TerminationReason
from patchpilot.llm.pricing import ModelPrice, PriceTable
from patchpilot.llm.retry import RetryingProvider
from patchpilot.observability.tracing import configure_tracing, shutdown_tracing
from patchpilot.sandbox import docker_runner as dr
from patchpilot.sandbox.workspace import Workspace
from patchpilot.tools.base import ToolContext
from tests.helpers import FakeTestRunner, fake_result, make_context
from tests.tracing_helpers import (
    attrs,
    children,
    event_names,
    everything_recorded,
    named,
    one,
    parent_of,
)
from tests.unit.test_agent_loop import FIX, TASK, replay, run, step, tool
from tests.unit.test_docker_runner import JUNIT_FAIL, FakeProcesses, _result, _runner

ISSUE_SECRET_PHRASE = "add(2, 3) returns -1"


@pytest.fixture
def ctx(workspace: Workspace) -> ToolContext:
    runner = FakeTestRunner(
        [fake_result(dr.TestStatus.FAILED, failing=["test_calculator::test_add"])],
        default=fake_result(dr.TestStatus.PASSED),
    )
    return make_context(workspace, runner)


def _successful_run(ctx: ToolContext, **kwargs: Any) -> AgentResult:
    provider = replay(
        step(tool("search_code", pattern="def add")),
        step(tool("read_file", path="calculator.py")),
        step(tool("apply_edit", **FIX)),
        step(tool("run_tests")),
        step(tool("submit_patch", summary="Fix add")),
    )
    return run(provider, ctx, **kwargs)


# -- agent run hierarchy -----------------------------------------------------------------


def test_agent_run_trace_hierarchy(spans: InMemorySpanExporter, ctx: ToolContext) -> None:
    result = _successful_run(ctx)
    assert result.termination_reason is TerminationReason.PATCH_SUBMITTED
    finished = spans.get_finished_spans()

    root = one(finished, "patchpilot.agent.run")
    assert root.parent is None
    assert len({s.context.trace_id for s in finished}) == 1  # one trace per run
    steps = named(finished, "patchpilot.agent.step")
    assert [attrs(s)["patchpilot.step"] for s in steps] == [1, 2, 3, 4, 5]
    assert all(parent_of(finished, s) is root for s in steps)
    for s in steps:
        kinds = sorted(c.name for c in children(finished, s))
        assert kinds == ["patchpilot.llm.request", "patchpilot.tool.execute"]

    tools = named(finished, "patchpilot.tool.execute")
    assert [attrs(t)["patchpilot.tool.name"] for t in tools] == [
        "search_code", "read_file", "apply_edit", "run_tests", "submit_patch",
    ]  # fmt: skip
    assert all(attrs(t)["patchpilot.tool.status"] == "ok" for t in tools)
    assert all(attrs(t)["patchpilot.tool.duration_s"] >= 0 for t in tools)
    submit = one(finished, "patchpilot.patch.submit")
    assert parent_of(finished, submit) is tools[-1]
    assert attrs(submit)["patchpilot.patch.sha256"] == result.submission.patch_sha256  # type: ignore[union-attr]
    assert attrs(submit)["patchpilot.patch.files_changed"] == 1


def test_agent_run_span_attributes_match_the_result(
    spans: InMemorySpanExporter, ctx: ToolContext
) -> None:
    result = _successful_run(ctx)
    root = attrs(one(spans.get_finished_spans(), "patchpilot.agent.run"))
    assert root["patchpilot.run_id"] == result.run_id
    assert root["patchpilot.task_id"] == TASK.task_id
    assert root["patchpilot.llm.provider"] == "replay"
    assert root["patchpilot.prompt_version"] == result.prompt_version
    assert root["patchpilot.termination_reason"] == "patch_submitted"
    assert root["patchpilot.outcome"] == "not_evaluated"  # tracing never claims resolution
    assert root["patchpilot.metrics.steps"] == result.metrics.steps == 5
    assert root["patchpilot.metrics.tool_calls"] == 5
    assert root["patchpilot.metrics.test_runs"] == 1
    assert root["patchpilot.metrics.input_tokens"] == result.metrics.input_tokens == 500
    assert root["patchpilot.patch.sha256"] == result.submission.patch_sha256  # type: ignore[union-attr]
    assert len(root["patchpilot.tools.enabled"]) == 6
    # A submitted patch stops the run inside the final step.
    last_step = named(spans.get_finished_spans(), "patchpilot.agent.step")[-1]
    assert "patchpilot.agent.terminated" in event_names(last_step)


def test_llm_request_span_reports_usage_and_cost(
    spans: InMemorySpanExporter, ctx: ToolContext
) -> None:
    price = ModelPrice(
        input_per_mtok=1.0, output_per_mtok=2.0, source="test", retrieved=date(2026, 1, 1)
    )
    prices = PriceTable(models={"replay": price})
    provider = replay(step(tool("apply_edit", **FIX)), step(tool("submit_patch", summary="s")))
    run(provider, ctx, prices=prices)
    llm = named(spans.get_finished_spans(), "patchpilot.llm.request")
    first = attrs(llm[0])
    assert first["patchpilot.llm.usage.input_tokens"] == 100
    assert first["patchpilot.llm.usage.output_tokens"] == 10
    assert first["patchpilot.llm.usage.reported"] is True
    assert first["patchpilot.llm.cost_usd"] == pytest.approx(100 / 1e6 + 20 / 1e6)
    assert first["patchpilot.llm.attempts"] == 1


def test_missing_usage_is_absent_not_zero(spans: InMemorySpanExporter, ctx: ToolContext) -> None:
    provider = replay(
        step(tool("apply_edit", **FIX), usage=None),
        step(tool("submit_patch", summary="s")),
    )
    result = run(provider, ctx)
    assert result.metrics.calls_without_usage == 1
    finished = spans.get_finished_spans()
    first, second = (attrs(s) for s in named(finished, "patchpilot.llm.request"))
    assert first["patchpilot.llm.usage.reported"] is False
    assert "patchpilot.llm.usage.input_tokens" not in first
    assert "patchpilot.llm.usage.output_tokens" not in first
    assert "patchpilot.llm.cost_usd" not in first
    assert second["patchpilot.llm.usage.input_tokens"] == 100
    root = attrs(one(finished, "patchpilot.agent.run"))
    # A partial sum would undercount, so run totals are unavailable, not 100 and not 0.
    assert "patchpilot.metrics.input_tokens" not in root
    assert "patchpilot.metrics.total_tokens" not in root
    assert "patchpilot.metrics.cost_usd" not in root
    assert root["patchpilot.metrics.calls_without_usage"] == 1


def test_no_prompts_arguments_file_contents_or_patch_text_are_recorded(
    spans: InMemorySpanExporter, ctx: ToolContext
) -> None:
    result = _successful_run(ctx)
    recorded = everything_recorded(spans.get_finished_spans())
    assert result.submission is not None
    forbidden = [
        ISSUE_SECRET_PHRASE,  # issue text
        FIX["old_text"], FIX["new_text"],  # tool arguments (edit contents)
        "def add",  # search query / file contents
        "calculator.py",  # tool argument (path)
        result.submission.patch.splitlines()[0],  # patch text
        "Fix add",  # submit summary written by the model
    ]  # fmt: skip
    for text in forbidden:
        assert text not in recorded, text


# -- failures and termination ------------------------------------------------------------


def test_provider_error_marks_llm_and_run_spans(
    spans: InMemorySpanExporter, ctx: ToolContext
) -> None:
    provider = replay(step(tool("list_files")), {"kind": "error", "error": "authentication"})
    result = run(provider, ctx)
    assert result.termination_reason is TerminationReason.MODEL_ERROR
    finished = spans.get_finished_spans()
    failed_llm = named(finished, "patchpilot.llm.request")[-1]
    assert failed_llm.status.status_code is StatusCode.ERROR
    assert attrs(failed_llm)["error.type"] == "authentication"
    root = one(finished, "patchpilot.agent.run")
    assert root.status.status_code is StatusCode.ERROR
    assert attrs(root)["patchpilot.termination_reason"] == "model_error"
    # The termination event sits on the span where the run was stopped.
    assert "patchpilot.agent.terminated" in event_names(failed_llm)


def test_retries_are_attempt_spans_with_retry_events(
    spans: InMemorySpanExporter, ctx: ToolContext
) -> None:
    inner = replay(
        {"kind": "error", "error": "overloaded"},
        step(tool("apply_edit", **FIX)),
        step(tool("submit_patch", summary="Fix")),
    )
    provider = RetryingProvider(inner, RetryConfig(max_retries=2), sleep=lambda _: None)
    run(provider, ctx)
    finished = spans.get_finished_spans()
    first_request = named(finished, "patchpilot.llm.request")[0]
    attempts = children(finished, first_request)
    assert [a.name for a in attempts] == ["patchpilot.llm.attempt"] * 2
    assert [attrs(a)["patchpilot.llm.attempt"] for a in attempts] == [1, 2]
    assert attempts[0].status.status_code is StatusCode.ERROR
    assert attempts[1].status.status_code is StatusCode.UNSET
    (retry,) = [e for e in first_request.events if e.name == "patchpilot.llm.retry"]
    assert dict(retry.attributes or {})["error.type"] == "overloaded"
    assert attrs(first_request)["patchpilot.llm.attempts"] == 2


def test_exhausted_retries_are_recorded(spans: InMemorySpanExporter, ctx: ToolContext) -> None:
    inner = replay(*[{"kind": "error", "error": "server"} for _ in range(3)])
    provider = RetryingProvider(inner, RetryConfig(max_retries=2), sleep=lambda _: None)
    run(provider, ctx)
    request = one(spans.get_finished_spans(), "patchpilot.llm.request")
    assert "patchpilot.llm.retries_exhausted" in event_names(request)
    assert request.status.status_code is StatusCode.ERROR


def test_invalid_and_unknown_tool_calls_are_step_events(
    spans: InMemorySpanExporter, ctx: ToolContext
) -> None:
    provider = replay(
        step(tool("shell", command="rm -rf /"), tool("read_file", path=7)),
        step(tool("apply_edit", **FIX)),
        step(tool("submit_patch", summary="s")),
    )
    run(provider, ctx)
    finished = spans.get_finished_spans()
    first_step = named(finished, "patchpilot.agent.step")[0]
    rejected = [dict(e.attributes or {}) for e in first_step.events]
    assert [(e["patchpilot.tool.name"], e["error.type"]) for e in rejected] == [
        ("shell", "unknown_tool"), ("read_file", "invalid_arguments"),
    ]  # fmt: skip
    assert attrs(first_step)["patchpilot.decision.rejected"] == 2
    assert attrs(first_step)["patchpilot.decision.tools"] == ("shell", "read_file")
    assert children(finished, first_step) == [named(finished, "patchpilot.llm.request")[0]]
    assert "rm -rf" not in everything_recorded(finished)


def test_tool_error_marks_the_tool_span(spans: InMemorySpanExporter, ctx: ToolContext) -> None:
    provider = replay(
        step(tool("read_file", path="nope.py")),
        step(tool("apply_edit", **FIX)),
        step(tool("submit_patch", summary="s")),
    )
    run(provider, ctx)
    failed = named(spans.get_finished_spans(), "patchpilot.tool.execute")[0]
    assert failed.status.status_code is StatusCode.ERROR
    assert attrs(failed)["patchpilot.tool.status"] == "error"
    assert attrs(failed)["error.type"] == "not_found"
    assert attrs(failed)["patchpilot.tool.fatal"] is False


def test_step_limit_termination_is_not_an_error(
    spans: InMemorySpanExporter, ctx: ToolContext
) -> None:
    provider = replay(*[step(tool("list_files", path=f"d{i}")) for i in range(5)])
    result = run(provider, ctx, max_steps=2)
    assert result.termination_reason is TerminationReason.MAX_STEPS_REACHED
    root = one(spans.get_finished_spans(), "patchpilot.agent.run")
    assert attrs(root)["patchpilot.termination_reason"] == "max_steps_reached"
    assert root.status.status_code is StatusCode.UNSET
    (event,) = [e for e in root.events if e.name == "patchpilot.agent.terminated"]
    assert dict(event.attributes or {})["patchpilot.termination_reason"] == "max_steps_reached"


# -- tracing never changes behaviour ---------------------------------------------------


def _comparable(result: AgentResult) -> dict[str, Any]:
    data = result.model_dump(mode="json")
    data.pop("run_id")
    data["metrics"].pop("wall_time_s")
    for s in data["steps"]:
        s.pop("latency_s")
        for c in s["tool_calls"]:
            c.pop("duration_s")
    return data


def test_results_are_identical_with_tracing_on_off_or_broken(source_repo: Path) -> None:
    from opentelemetry.sdk.trace.export import SpanExporter

    from tests.unit.test_tracing import FailingExporter

    def fresh_run() -> AgentResult:
        ws = Workspace.create(source_repo)
        try:
            runner = FakeTestRunner(default=fake_result(dr.TestStatus.PASSED))
            return _successful_run(make_context(ws, runner))
        finally:
            ws.cleanup()

    def with_exporter(exporter: SpanExporter | None) -> AgentResult:
        if exporter is not None:
            configure_tracing(TelemetryConfig(enabled=True), exporter=exporter)
        try:
            return fresh_run()
        finally:
            shutdown_tracing()

    off = with_exporter(None)
    on = with_exporter(InMemorySpanExporter())
    broken = with_exporter(FailingExporter())
    assert _comparable(off) == _comparable(on) == _comparable(broken)
    assert off.termination_reason is TerminationReason.PATCH_SUBMITTED


# -- Docker test runner ------------------------------------------------------------------


def test_docker_test_run_span(spans: InMemorySpanExporter, tmp_path: Path) -> None:
    fake = FakeProcesses(run_result=_result(1), junit=JUNIT_FAIL)
    _runner(fake).run(tmp_path, ["tests/test_calculator.py"])
    test_span = one(spans.get_finished_spans(), "patchpilot.tests.run")
    a = attrs(test_span)
    assert a["patchpilot.tests.status"] == "failed"
    assert a["patchpilot.tests.exit_code"] == 1
    assert (a["patchpilot.tests.total"], a["patchpilot.tests.passed"]) == (2, 1)
    assert a["patchpilot.tests.failed"] == 1
    assert a["patchpilot.tests.targets"] == 1
    # Failing tests are an expected result of running tests, not an operation failure.
    assert test_span.status.status_code is StatusCode.UNSET
    assert "test_add" not in everything_recorded([test_span])  # no test names or output


def test_docker_timeout_is_an_error_span_without_counts(
    spans: InMemorySpanExporter, tmp_path: Path
) -> None:
    fake = FakeProcesses(run_result=_result(None, timed_out=True))
    _runner(fake, test_timeout_s=7).run(tmp_path, [])
    test_span = one(spans.get_finished_spans(), "patchpilot.tests.run")
    assert test_span.status.status_code is StatusCode.ERROR
    a = attrs(test_span)
    assert a["patchpilot.tests.status"] == "timeout"
    assert "patchpilot.tests.exit_code" not in a  # unknown, not 0
    assert "patchpilot.tests.total" not in a


def test_docker_preflight_failure_is_recorded(spans: InMemorySpanExporter, tmp_path: Path) -> None:
    fake = FakeProcesses(run_result=_result(0), inspect_exit=1)
    with pytest.raises(dr.TestRunnerError):
        _runner(fake).run(tmp_path, [])
    test_span = one(spans.get_finished_spans(), "patchpilot.tests.run")
    assert test_span.status.status_code is StatusCode.ERROR
    assert attrs(test_span)["error.type"] == "TestRunnerError"
