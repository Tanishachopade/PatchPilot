"""Records produced by an agent run. Everything here is data for later evaluation;
nothing in a result claims the task was resolved (`outcome` stays NOT_EVALUATED)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from patchpilot.domain import Outcome, TerminationReason
from patchpilot.llm.types import StopReason, Usage
from patchpilot.sandbox.docker_runner import TestCounts, TestStatus
from patchpilot.tools.base import Submission

MAX_SUMMARY_FAILING_TESTS = 50


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AgentTask(_Record):
    task_id: str = Field(min_length=1, max_length=200)
    issue: str = Field(min_length=1, max_length=50_000)


class TestSummary(_Record):
    """What a `run_tests` call found, kept with the call so a run's test history can be
    reviewed later. Structured fields only: the output tail goes to the model, not here."""

    status: TestStatus
    exit_code: int | None
    counts: TestCounts | None
    failing_tests: list[str] = Field(max_length=MAX_SUMMARY_FAILING_TESTS)
    # True when more failing tests were reported than are listed.
    failing_tests_truncated: bool = False
    duration_s: float


class ToolCallRecord(_Record):
    call_id: str
    tool: str
    arguments: dict[str, Any]
    # invalid = rejected by validation; refused = valid but blocked by a limit.
    status: Literal["ok", "error", "invalid", "refused"]
    error_code: str | None = None
    error_message: str | None = None
    duration_s: float | None = None
    # Set for successful run_tests calls only.
    test_summary: TestSummary | None = None


class StepRecord(_Record):
    step: int
    stop_reason: StopReason
    raw_stop_reason: str | None
    usage: Usage
    attempts: int
    cost_usd: float | None
    # Wall-clock seconds for this LLM call, retries included (measured, never estimated).
    latency_s: float | None = None
    # The model's visible text for this step (AgentDecision.rationale).
    rationale: str
    tool_calls: list[ToolCallRecord] = Field(default_factory=list)


class AgentMetrics(_Record):
    steps: int = 0
    tool_calls: int = 0
    valid_tool_calls: int = 0
    invalid_tool_calls: int = 0
    tool_errors: int = 0
    responses_without_tool_call: int = 0
    test_runs: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    calls_without_usage: int = 0
    # Sum of costs that could be computed; see `estimated_cost_usd`.
    known_cost_usd: float = 0.0
    calls_without_cost: int = 0
    wall_time_s: float = 0.0

    @property
    def estimated_cost_usd(self) -> float | None:
        """Total cost, or None when any call's cost was unavailable (never a partial guess)."""
        return None if self.calls_without_cost else self.known_cost_usd


class AgentResult(_Record):
    run_id: str
    task_id: str
    provider: str
    model: str | None
    prompt_version: str
    termination_reason: TerminationReason
    termination_detail: str
    outcome: Outcome = Outcome.NOT_EVALUATED
    metrics: AgentMetrics
    steps: list[StepRecord]
    submission: Submission | None
