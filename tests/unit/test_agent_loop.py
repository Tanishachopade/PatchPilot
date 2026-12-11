"""Agent loop tests driven by the deterministic replay provider and a fake test runner."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from patchpilot.agent.loop import AgentRunner
from patchpilot.agent.prompts import NO_TOOL_CALL_REMINDER, PROMPT_VERSION
from patchpilot.agent.result import AgentResult, AgentTask
from patchpilot.config import AgentLimits, RetryConfig
from patchpilot.domain import Outcome, TerminationReason
from patchpilot.llm.base import LLMProvider
from patchpilot.llm.pricing import ModelPrice, PriceTable
from patchpilot.llm.replay import ReplayProvider, ReplayScript
from patchpilot.llm.retry import RetryingProvider
from patchpilot.llm.types import LLMRequest, LLMResponse, ToolResultBlock
from patchpilot.sandbox import docker_runner as dr
from patchpilot.sandbox.workspace import Workspace
from patchpilot.tools.base import ToolContext
from patchpilot.tools.list_files import ListFilesTool
from patchpilot.tools.registry import ToolRegistry, build_registry
from tests.helpers import FakeTestRunner, fake_result, make_context

TASK = AgentTask(task_id="t1", issue="add(2, 3) returns -1 instead of 5.")
FIX = {"path": "calculator.py", "old_text": "return a - b", "new_text": "return a + b"}
USAGE = {"input_tokens": 100, "output_tokens": 10}


def tool(name: str, call_id: str | None = None, **arguments: Any) -> dict[str, Any]:
    block: dict[str, Any] = {"type": "tool_call", "name": name, "arguments": arguments}
    if call_id is not None:
        block["id"] = call_id
    return block


def step(
    *blocks: dict[str, Any], usage: dict[str, int] | None = USAGE, **extra: Any
) -> dict[str, Any]:
    payload: dict[str, Any] = {"kind": "response", "content": list(blocks), **extra}
    if usage is not None:
        payload["usage"] = usage
    return payload


def text(value: str) -> dict[str, Any]:
    return {"type": "text", "text": value}


def replay(*steps: dict[str, Any]) -> ReplayProvider:
    return ReplayProvider(ReplayScript.model_validate({"name": "test", "steps": list(steps)}))


def run(
    provider: LLMProvider,
    ctx: ToolContext,
    *,
    registry: ToolRegistry | None = None,
    prices: PriceTable | None = None,
    clock: Any = None,
    **limits: Any,
) -> AgentResult:
    kwargs: dict[str, Any] = {"price_table": prices}
    if clock is not None:
        kwargs["clock"] = clock
    runner = AgentRunner(provider, registry or build_registry(), AgentLimits(**limits), **kwargs)
    return runner.run(TASK, ctx)


def results_in(request: LLMRequest) -> list[ToolResultBlock]:
    return [b for b in request.messages[-1].content if isinstance(b, ToolResultBlock)]


@pytest.fixture
def runner() -> FakeTestRunner:
    return FakeTestRunner(
        [fake_result(dr.TestStatus.FAILED, failing=["test_calculator::test_add - assert -1 == 5"])],
        default=fake_result(dr.TestStatus.PASSED),
    )


@pytest.fixture
def ctx(workspace: Workspace, runner: FakeTestRunner) -> ToolContext:
    return make_context(workspace, runner)


# -- success path ------------------------------------------------------------------------


def test_multi_step_run_iterates_on_test_failure_and_submits(
    ctx: ToolContext, runner: FakeTestRunner, source_repo: Path
) -> None:
    original = (source_repo / "calculator.py").read_text()
    provider = replay(
        step(
            text("Exploring."),
            tool("list_files", "c1"),
            expect={
                "tool_names": [
                    "apply_edit",
                    "list_files",
                    "read_file",
                    "run_tests",
                    "search_code",
                    "submit_patch",
                ]
            },
        ),
        step(
            tool("read_file", "c2", path="calculator.py"),
            expect={"last_message_contains": "calculator.py"},
        ),
        step(tool("run_tests", "c3"), expect={"last_message_contains": "return a - b"}),
        step(
            tool("apply_edit", "c4", **FIX), expect={"last_message_contains": '"status": "failed"'}
        ),
        step(tool("run_tests", "c5"), expect={"last_message_contains": "+    return a + b"}),
        step(
            tool("submit_patch", "c6", summary="Fix add"),
            expect={"last_message_contains": '"status": "passed"'},
        ),
    )
    result = run(provider, ctx)

    assert result.termination_reason is TerminationReason.PATCH_SUBMITTED
    assert result.outcome is Outcome.NOT_EVALUATED  # never "resolved" without evaluation
    assert result.prompt_version == PROMPT_VERSION
    assert provider.remaining == 0
    m = result.metrics
    assert (m.steps, m.tool_calls, m.valid_tool_calls, m.invalid_tool_calls) == (6, 6, 6, 0)
    assert (m.tool_errors, m.test_runs) == (0, 2)
    assert (m.input_tokens, m.output_tokens, m.total_tokens) == (600, 60, 660)
    assert m.calls_without_usage == 0
    assert len(runner.calls) == 2
    assert result.submission is not None
    assert "+    return a + b" in result.submission.patch
    assert [c.tool for s in result.steps for c in s.tool_calls] == [
        "list_files",
        "read_file",
        "run_tests",
        "apply_edit",
        "run_tests",
        "submit_patch",
    ]
    # The original repository is untouched; only the working copy changed.
    assert (source_repo / "calculator.py").read_text() == original
    assert "return a + b" in (ctx.workspace.root / "calculator.py").read_text()


def test_every_tool_call_gets_a_matching_result(ctx: ToolContext) -> None:
    provider = replay(
        step(tool("list_files", "a"), tool("read_file", "b", path="calculator.py")),
        step(tool("apply_edit", "c", **FIX)),
        step(tool("submit_patch", "d", summary="Fix")),
    )
    run(provider, ctx)
    first = results_in(provider.requests[1])
    assert [r.tool_call_id for r in first] == ["a", "b"]
    assert all(not r.is_error for r in first)


def test_system_prompt_and_issue_are_sent(ctx: ToolContext) -> None:
    provider = replay(step(tool("apply_edit", **FIX)), step(tool("submit_patch", summary="x")))
    run(provider, ctx)
    request = provider.requests[0]
    assert "submit_patch" in request.system
    assert "<issue>" in request.messages[0].content[0].text  # type: ignore[union-attr]
    assert TASK.issue in request.messages[0].content[0].text  # type: ignore[union-attr]


# -- invalid model output ------------------------------------------------------------------


def test_unknown_and_malformed_calls_are_reported_and_the_run_continues(ctx: ToolContext) -> None:
    provider = replay(
        step(tool("run_shell", "x1", command="rm -rf /")),
        step(
            tool("read_file", "x2", path=7, mode="raw"),
            expect={"last_message_contains": "unknown_tool"},
        ),
        step(tool("apply_edit", **FIX), expect={"last_message_contains": "invalid_arguments"}),
        step(tool("submit_patch", summary="Fix")),
    )
    result = run(provider, ctx)
    assert result.termination_reason is TerminationReason.PATCH_SUBMITTED
    assert result.metrics.invalid_tool_calls == 2
    assert result.metrics.valid_tool_calls == 2
    assert results_in(provider.requests[1])[0].is_error is True
    statuses = [c.status for s in result.steps for c in s.tool_calls]
    assert statuses == ["invalid", "invalid", "ok", "ok"]


def test_repeated_invalid_calls_stop_the_run(ctx: ToolContext) -> None:
    provider = replay(*[step(tool("bash", cmd="ls")) for _ in range(5)])
    result = run(provider, ctx, max_consecutive_invalid_outputs=3)
    assert result.termination_reason is TerminationReason.INVALID_OUTPUT
    assert result.metrics.steps == 3
    assert result.submission is None


def test_responses_without_tool_calls_get_a_reminder_then_stop(ctx: ToolContext) -> None:
    provider = replay(*[step(text("I think it is fixed.")) for _ in range(5)])
    result = run(provider, ctx, max_consecutive_invalid_outputs=3)
    assert result.termination_reason is TerminationReason.INVALID_OUTPUT
    assert result.metrics.responses_without_tool_call == 3
    reminder = provider.requests[1].messages[-1].content[0]
    assert reminder.text == NO_TOOL_CALL_REMINDER  # type: ignore[union-attr]


def test_a_valid_call_resets_the_invalid_counter(ctx: ToolContext) -> None:
    provider = replay(
        step(tool("bash")),
        step(tool("bash")),
        step(tool("list_files")),
        step(tool("bash")),
        step(tool("bash")),
        step(tool("apply_edit", **FIX)),
        step(tool("submit_patch", summary="Fix")),
    )
    result = run(provider, ctx, max_consecutive_invalid_outputs=3)
    assert result.termination_reason is TerminationReason.PATCH_SUBMITTED


# -- tool errors ---------------------------------------------------------------------------


def test_recoverable_tool_error_is_returned_to_the_model(ctx: ToolContext) -> None:
    provider = replay(
        step(tool("read_file", path="nope.py")),
        step(tool("apply_edit", **FIX), expect={"last_message_contains": "not_found"}),
        step(tool("submit_patch", summary="Fix")),
    )
    result = run(provider, ctx)
    assert result.termination_reason is TerminationReason.PATCH_SUBMITTED
    assert result.metrics.tool_errors == 1


def test_consecutive_tool_errors_stop_the_run(ctx: ToolContext) -> None:
    provider = replay(*[step(tool("read_file", path=f"missing{i}.py")) for i in range(10)])
    result = run(provider, ctx, max_consecutive_tool_errors=4)
    assert result.termination_reason is TerminationReason.TOOL_ERROR
    assert result.metrics.tool_errors == 4
    assert "4 consecutive tool errors" in result.termination_detail


def test_fatal_environment_error_stops_immediately(workspace: Workspace) -> None:
    broken = FakeTestRunner(
        [dr.TestRunnerError("Sandbox image missing")], default=fake_result(dr.TestStatus.PASSED)
    )
    provider = replay(step(tool("run_tests")), step(tool("list_files")))
    result = run(provider, make_context(workspace, broken))
    assert result.termination_reason is TerminationReason.TOOL_ERROR
    assert "Sandbox image missing" in result.termination_detail
    assert provider.remaining == 1


def test_unexpected_tool_exception_stops_with_tool_error(ctx: ToolContext) -> None:
    class Broken(ListFilesTool):
        def run(self, args: Any, ctx: ToolContext) -> Any:
            raise RuntimeError("bug in tool")

    provider = replay(step(tool("list_files")), step(tool("list_files")))
    result = run(provider, ctx, registry=ToolRegistry([Broken()]))
    assert result.termination_reason is TerminationReason.TOOL_ERROR
    assert "RuntimeError: bug in tool" in result.termination_detail
    assert result.steps[0].tool_calls[0].error_code == "internal_error"


def test_submit_without_changes_is_an_error_not_a_success(ctx: ToolContext) -> None:
    provider = replay(
        step(tool("submit_patch", summary="nothing")),
        step(tool("apply_edit", **FIX), expect={"last_message_contains": "no changes"}),
        step(tool("submit_patch", summary="Fix")),
    )
    result = run(provider, ctx)
    assert result.termination_reason is TerminationReason.PATCH_SUBMITTED
    assert result.metrics.tool_errors == 1


# -- limits --------------------------------------------------------------------------------


def test_step_limit_is_enforced(ctx: ToolContext) -> None:
    provider = replay(*[step(tool("list_files", max_depth=(i % 9) + 1)) for i in range(20)])
    result = run(provider, ctx, max_steps=4)
    assert result.termination_reason is TerminationReason.MAX_STEPS_REACHED
    assert result.metrics.steps == 4
    assert len(provider.requests) == 4


def test_tool_call_limit_stops_mid_response(ctx: ToolContext) -> None:
    calls = [tool("list_files", f"c{i}", max_depth=i + 1) for i in range(5)]
    provider = replay(step(*calls), step(tool("submit_patch", summary="x")))
    result = run(provider, ctx, max_tool_calls=3)
    assert result.termination_reason is TerminationReason.MAX_STEPS_REACHED
    assert "Tool-call limit" in result.termination_detail
    statuses = [c.status for c in result.steps[0].tool_calls]
    assert statuses == ["ok", "ok", "ok", "refused"]  # the 5th call is never looked at


def test_test_run_limit_is_enforced(ctx: ToolContext, runner: FakeTestRunner) -> None:
    provider = replay(
        *[step(tool("run_tests", targets=[f"test_calculator.py::t{i}"])) for i in range(6)]
    )
    # Targets must exist: the file part is checked, the node name is not.
    result = run(provider, ctx, max_test_runs=2)
    assert result.termination_reason is TerminationReason.MAX_RETRIES_REACHED
    assert result.metrics.test_runs == 2
    assert len(runner.calls) == 2


def test_identical_repeated_calls_are_refused(ctx: ToolContext) -> None:
    provider = replay(
        *[step(tool("list_files")) for _ in range(4)],
        step(tool("apply_edit", **FIX)),
        step(tool("submit_patch", summary="Fix")),
    )
    result = run(provider, ctx, max_identical_consecutive_calls=3, max_consecutive_tool_errors=5)
    codes = [c.error_code for s in result.steps for c in s.tool_calls]
    assert codes[:4] == [None, None, "repeated_call", "repeated_call"]
    assert result.termination_reason is TerminationReason.PATCH_SUBMITTED


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class SlowProvider:
    """Each call takes `seconds` of (fake) time."""

    def __init__(self, inner: ReplayProvider, clock: FakeClock, seconds: float) -> None:
        self._inner, self._clock, self._seconds = inner, clock, seconds

    @property
    def name(self) -> str:
        return "slow"

    def complete(self, request: LLMRequest) -> LLMResponse:
        self._clock.now += self._seconds
        return self._inner.complete(request)


def test_wall_clock_timeout(ctx: ToolContext) -> None:
    clock = FakeClock()
    inner = replay(*[step(tool("list_files", max_depth=(i % 9) + 1)) for i in range(20)])
    result = run(SlowProvider(inner, clock, 100), ctx, clock=clock, max_wall_seconds=250)
    assert result.termination_reason is TerminationReason.EXECUTION_TIMEOUT
    # Call 3 ends at t=300: its tool call is refused, and no 4th call is made.
    assert len(inner.requests) == 3
    assert result.steps[-1].tool_calls[0].status == "refused"
    assert result.metrics.wall_time_s == 300


def test_token_budget(ctx: ToolContext) -> None:
    big = {"input_tokens": 4000, "output_tokens": 1000}
    provider = replay(*[step(tool("list_files", max_depth=i + 1), usage=big) for i in range(5)])
    result = run(provider, ctx, max_total_tokens=12_000)
    assert result.termination_reason is TerminationReason.TOKEN_BUDGET_EXCEEDED
    assert result.metrics.steps == 3
    assert result.metrics.total_tokens == 15_000


def test_missing_usage_is_counted_not_invented(ctx: ToolContext) -> None:
    provider = replay(
        step(tool("apply_edit", **FIX), usage=None), step(tool("submit_patch", summary="Fix"))
    )
    result = run(provider, ctx)
    assert result.metrics.calls_without_usage == 1
    assert result.metrics.total_tokens == 110  # only the call that reported usage
    assert result.steps[0].usage.input_tokens is None


def _prices(per_mtok: float) -> PriceTable:
    price = ModelPrice(
        input_per_mtok=per_mtok, output_per_mtok=per_mtok, source="test", retrieved=date(2026, 1, 1)
    )
    return PriceTable(models={"replay": price})


def test_cost_limit_with_known_prices(ctx: ToolContext) -> None:
    provider = replay(*[step(tool("list_files", max_depth=i + 1)) for i in range(5)])
    # 110 tokens per call at $1000/MTok = $0.11 per call; the limit is reached after 2 calls.
    result = run(provider, ctx, prices=_prices(1000), max_cost_usd=0.2)
    assert result.termination_reason is TerminationReason.TOKEN_BUDGET_EXCEEDED
    assert result.metrics.steps == 2
    assert result.metrics.estimated_cost_usd == pytest.approx(0.22)


def test_cost_limit_fails_closed_when_cost_is_unknown(ctx: ToolContext) -> None:
    provider = replay(*[step(tool("list_files", max_depth=i + 1)) for i in range(5)])
    result = run(provider, ctx, prices=PriceTable(), max_cost_usd=100)
    assert result.termination_reason is TerminationReason.TOKEN_BUDGET_EXCEEDED
    assert "could not be computed" in result.termination_detail
    assert result.metrics.steps == 1
    assert result.metrics.estimated_cost_usd is None


def test_cost_is_unavailable_without_a_price_and_no_limit_set(ctx: ToolContext) -> None:
    provider = replay(step(tool("apply_edit", **FIX)), step(tool("submit_patch", summary="Fix")))
    result = run(provider, ctx)
    assert result.termination_reason is TerminationReason.PATCH_SUBMITTED
    assert result.metrics.estimated_cost_usd is None  # not 0.0


# -- provider failures ---------------------------------------------------------------------


def test_fatal_provider_error_is_a_model_error(ctx: ToolContext) -> None:
    provider = replay(step(tool("list_files")), {"kind": "error", "error": "authentication"})
    result = run(provider, ctx)
    assert result.termination_reason is TerminationReason.MODEL_ERROR
    assert "authentication" in result.termination_detail.lower()
    assert result.metrics.steps == 1


def test_transient_errors_are_retried_then_succeed(ctx: ToolContext) -> None:
    inner = replay(
        {"kind": "error", "error": "overloaded"},
        step(tool("apply_edit", **FIX)),
        step(tool("submit_patch", summary="Fix")),
    )
    provider = RetryingProvider(inner, RetryConfig(max_retries=2), sleep=lambda _: None)
    result = run(provider, ctx)
    assert result.termination_reason is TerminationReason.PATCH_SUBMITTED
    assert result.steps[0].attempts == 2


def test_exhausted_retries_are_a_model_error(ctx: ToolContext) -> None:
    inner = replay(*[{"kind": "error", "error": "server"} for _ in range(3)])
    provider = RetryingProvider(inner, RetryConfig(max_retries=2), sleep=lambda _: None)
    result = run(provider, ctx)
    assert result.termination_reason is TerminationReason.MODEL_ERROR
    assert result.metrics.steps == 0


def test_script_exhaustion_is_a_model_error(ctx: ToolContext) -> None:
    result = run(replay(step(tool("list_files"))), ctx)
    assert result.termination_reason is TerminationReason.MODEL_ERROR


def test_refusal_is_a_model_error(ctx: ToolContext) -> None:
    provider = replay(step(text("I can't help with that."), stop_reason="refusal"))
    result = run(provider, ctx)
    assert result.termination_reason is TerminationReason.MODEL_ERROR
    assert "refused" in result.termination_detail


def test_result_serializes_to_json(ctx: ToolContext) -> None:
    provider = replay(step(tool("apply_edit", **FIX)), step(tool("submit_patch", summary="Fix")))
    result = run(provider, ctx)
    data = json.loads(result.model_dump_json())
    assert data["termination_reason"] == "patch_submitted"
    assert data["outcome"] == "not_evaluated"
    assert AgentResult.model_validate(data) == result


# -- AgentDecision in the loop -------------------------------------------------------------


def test_multiple_valid_calls_in_one_response_all_execute(ctx: ToolContext) -> None:
    provider = replay(
        step(
            text("Explore and fix in one go."),
            tool("list_files", "m1"),
            tool("search_code", "m2", pattern="def add"),
            tool("read_file", "m3", path="calculator.py"),
            tool("apply_edit", "m4", **FIX),
        ),
        step(tool("submit_patch", "m5", summary="Fix")),
    )
    result = run(provider, ctx)
    assert result.termination_reason is TerminationReason.PATCH_SUBMITTED
    assert result.steps[0].rationale == "Explore and fix in one go."
    assert [c.status for c in result.steps[0].tool_calls] == ["ok", "ok", "ok", "ok"]
    assert result.metrics.valid_tool_calls == 5
    returned = results_in(provider.requests[1])
    assert [r.tool_call_id for r in returned] == ["m1", "m2", "m3", "m4"]
    assert not any(r.is_error for r in returned)


def test_mixed_response_runs_valid_calls_and_rejects_the_rest(ctx: ToolContext) -> None:
    provider = replay(
        step(
            tool("list_files", "v1"),
            tool("bash", "u1", cmd="cat /etc/passwd"),
            tool("read_file", "x1", path=["not", "a", "string"]),
            tool("apply_edit", "v2", **FIX),
        ),
        step(tool("submit_patch", summary="Fix")),
    )
    result = run(provider, ctx)
    assert result.termination_reason is TerminationReason.PATCH_SUBMITTED
    records = result.steps[0].tool_calls
    assert [(r.call_id, r.status, r.error_code) for r in records] == [
        ("v1", "ok", None),
        ("u1", "invalid", "unknown_tool"),
        ("x1", "invalid", "invalid_arguments"),
        ("v2", "ok", None),
    ]
    assert records[1].arguments == {"cmd": "cat /etc/passwd"}
    returned = results_in(provider.requests[1])
    assert [(r.tool_call_id, r.is_error) for r in returned] == [
        ("v1", False),
        ("u1", True),
        ("x1", True),
        ("v2", False),
    ]
    assert "return a + b" in (ctx.workspace.root / "calculator.py").read_text()


# -- Phase 4: measured LLM latency and configurable prompt (for evaluation) ------------


def test_llm_latency_is_measured_per_step(ctx: ToolContext) -> None:
    clock = FakeClock()
    inner = replay(step(tool("list_files")), step(tool("read_file", path="calculator.py")))
    result = run(SlowProvider(inner, clock, 2.5), ctx, clock=clock, max_steps=2)
    assert [s.latency_s for s in result.steps] == [2.5, 2.5]


def test_custom_system_prompt_and_version(ctx: ToolContext) -> None:
    provider = replay(step(tool("list_files")))
    agent = AgentRunner(provider, build_registry(), AgentLimits(max_steps=1),
                        system_prompt="ALT PROMPT", prompt_version="file:abc")  # fmt: skip
    result = agent.run(TASK, ctx)
    assert provider.requests[0].system == "ALT PROMPT"
    assert result.prompt_version == "file:abc"


def test_disabled_tools_are_not_offered_and_calls_to_them_are_invalid(ctx: ToolContext) -> None:
    provider = replay(step(tool("search_code", pattern="add")), step(tool("list_files")))
    registry = build_registry({"list_files", "read_file", "apply_edit", "submit_patch"})
    result = run(provider, ctx, registry=registry, max_steps=2)
    assert "search_code" not in {t.name for t in provider.requests[0].tools}
    assert result.metrics.invalid_tool_calls == 1
    assert result.steps[0].tool_calls[0].status == "invalid"
