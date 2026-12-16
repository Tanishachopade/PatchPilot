"""The PatchPilot agent loop.

One *step* is one LLM call. Each step:
  1. check every limit (steps, wall clock, tokens, cost) -- stop if any is hit;
  2. send the conversation and the tool specs to the provider;
  3. turn the response into an `AgentDecision` (rationale + actions), validating
     every requested action against its tool's strict input schema;
  4. execute the valid actions, return a result for every action;
  5. stop when the model submits a patch or a stopping condition fires.

The loop is provider-independent (it only sees `LLMProvider` and the shared
types) and tool-independent (it only sees the registry). It can never run
unboundedly: `max_steps` caps LLM calls and `max_tool_calls` caps tool calls,
and both are checked before the corresponding work starts.

`termination_reason` records why the loop stopped. Whether the task was
resolved is NOT decided here; `outcome` stays NOT_EVALUATED (design D3).

Two optional hooks exist for callers that show a run while it happens (the web
worker): an observer that receives structured `ProgressEvent`s, and a cancel check
asked before every LLM call and every tool call. Without them the loop behaves
exactly as before. An observer that raises is logged and ignored: reporting progress
must never change how a run goes.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from patchpilot.agent.decision import AgentDecision, RejectedAction, ToolAction, decide
from patchpilot.agent.progress import AgentCancelled, ProgressEvent
from patchpilot.agent.prompts import (
    NO_TOOL_CALL_REMINDER,
    PROMPT_VERSION,
    SYSTEM_PROMPT,
    initial_user_message,
)
from patchpilot.agent.result import (
    MAX_SUMMARY_FAILING_TESTS,
    AgentMetrics,
    AgentResult,
    AgentTask,
    StepRecord,
    TestSummary,
    ToolCallRecord,
)
from patchpilot.config import AgentLimits
from patchpilot.domain import TerminationReason
from patchpilot.llm.base import LLMProvider
from patchpilot.llm.errors import LLMError
from patchpilot.llm.pricing import PriceTable, estimate_cost_usd
from patchpilot.llm.types import (
    LLMRequest,
    LLMResponse,
    Message,
    StopReason,
    TextBlock,
    ToolResultBlock,
)
from patchpilot.observability.attributes import agent_result_attributes, llm_response_attributes
from patchpilot.observability.tracing import current_span, span
from patchpilot.tools.base import ToolContext
from patchpilot.tools.registry import ToolExecution, ToolRegistry
from patchpilot.tools.run_tests import RunTestsOutput

logger = logging.getLogger(__name__)

ProgressObserver = Callable[[ProgressEvent], None]
CancelCheck = Callable[[], bool]


@dataclass
class _RunState:
    started: float
    metrics: AgentMetrics = field(default_factory=AgentMetrics)
    steps: list[StepRecord] = field(default_factory=list)
    termination: TerminationReason | None = None
    detail: str = ""
    model: str | None = None
    consecutive_invalid: int = 0
    consecutive_tool_errors: int = 0
    last_call_key: str | None = None
    identical_count: int = 0
    call_started: float = 0.0

    def stop(self, reason: TerminationReason, detail: str) -> None:
        if self.termination is None:  # the first reason wins
            self.termination = reason
            self.detail = detail
            # Marks where in the trace (run or step span) the run was stopped. The
            # free-form detail stays in the result record; only the reason is traced.
            current_span().event(
                "patchpilot.agent.terminated", {"patchpilot.termination_reason": reason.value}
            )


class AgentRunner:
    def __init__(
        self,
        provider: LLMProvider,
        registry: ToolRegistry,
        limits: AgentLimits,
        *,
        price_table: PriceTable | None = None,
        clock: Callable[[], float] = time.monotonic,
        system_prompt: str = SYSTEM_PROMPT,
        prompt_version: str = PROMPT_VERSION,
        observer: ProgressObserver | None = None,
        should_cancel: CancelCheck | None = None,
    ) -> None:
        # system_prompt/prompt_version exist for prompt ablations; the version is
        # recorded in every result so a run can always be traced to its prompt.
        self._system_prompt = system_prompt
        self._prompt_version = prompt_version
        self._provider = provider
        self._registry = registry
        self._limits = limits
        self._prices = price_table if price_table is not None else PriceTable()
        self._clock = clock
        self._observer = observer
        self._should_cancel = should_cancel

    def _notify(self, event: ProgressEvent) -> None:
        if self._observer is None:
            return
        try:
            self._observer(event)
        except Exception:
            logger.exception("Progress observer failed; the run continues")

    def _check_cancel(self, state: _RunState) -> None:
        # Not guarded like the observer: a cancel check that fails must not be read as
        # "keep going", so its exception ends the run.
        if self._should_cancel is not None and self._should_cancel():
            logger.info("Agent run cancelled after %d step(s)", state.metrics.steps)
            current_span().event("patchpilot.agent.cancelled", {})
            raise AgentCancelled(state.metrics.steps)

    def run(self, task: AgentTask, ctx: ToolContext) -> AgentResult:
        run_id = uuid.uuid4().hex
        limits = self._limits
        with span(
            "patchpilot.agent.run",
            {
                "patchpilot.run_id": run_id,
                "patchpilot.task_id": task.task_id,
                "patchpilot.llm.provider": self._provider.name,
                "patchpilot.prompt_version": self._prompt_version,
                "patchpilot.tools.enabled": [s.name for s in self._registry.specs()],
                "patchpilot.limits.max_steps": limits.max_steps,
                "patchpilot.limits.max_tool_calls": limits.max_tool_calls,
                "patchpilot.limits.max_test_runs": limits.max_test_runs,
                "patchpilot.limits.max_wall_seconds": limits.max_wall_seconds,
            },
        ) as run_span:
            result = self._run(run_id, task, ctx)
            run_span.set(agent_result_attributes(result))
            if result.termination_reason in _FAILED_TERMINATIONS:
                run_span.fail(result.termination_reason.value)
            return result

    def _run(self, run_id: str, task: AgentTask, ctx: ToolContext) -> AgentResult:
        state = _RunState(started=self._clock())
        messages = [
            Message(role="user", content=[TextBlock(text=initial_user_message(task.issue))])
        ]
        tool_specs = self._registry.specs()
        logger.info("Agent run started for task %s", task.task_id)
        self._notify(ProgressEvent(kind="run_started"))

        while state.termination is None:
            self._check_cancel(state)
            self._check_budgets(state)
            if state.termination is not None:
                break
            request = LLMRequest(system=self._system_prompt, messages=messages, tools=tool_specs)
            self._notify(ProgressEvent(kind="step_started", step=state.metrics.steps + 1))
            with span(
                "patchpilot.agent.step", {"patchpilot.step": state.metrics.steps + 1}
            ) as step_span:
                response = self._complete(request, state)
                if response is None:
                    break
                latency = round(self._clock() - state.call_started, 6)
                decision = decide(response, self._registry)
                step = self._record_response(state, response, decision, latency)
                messages.append(response.as_assistant_message())
                step_span.set(_decision_attributes(decision, self._tool_label))

                if response.stop_reason is StopReason.REFUSAL:
                    state.stop(TerminationReason.MODEL_ERROR, "The model refused the request")
                    break
                if not decision.has_actions:
                    self._handle_missing_tool_call(state)
                    messages.append(
                        Message(role="user", content=[TextBlock(text=NO_TOOL_CALL_REMINDER)])
                    )
                    continue

                results: list[ToolResultBlock] = []
                for action in decision.actions:
                    self._check_cancel(state)
                    recorded = len(step.tool_calls)
                    results.append(self._handle_action(action, ctx, state, step))
                    for record in step.tool_calls[recorded:]:
                        self._notify(
                            ProgressEvent(
                                kind="tool_finished",
                                step=step.step,
                                tool=self._tool_label(record.tool),
                                status=record.status,
                                error_code=record.error_code,
                                test_summary=record.test_summary,
                            )
                        )
                    if state.termination is not None:
                        break
                messages.append(Message(role="user", content=list(results)))

        assert state.termination is not None
        state.metrics.wall_time_s = round(self._clock() - state.started, 3)
        logger.info("Agent run finished: %s (%s)", state.termination.value, state.detail)
        self._notify(
            ProgressEvent(
                kind="run_finished", step=state.metrics.steps, termination_reason=state.termination
            )
        )
        return AgentResult(
            run_id=run_id,
            task_id=task.task_id,
            provider=self._provider.name,
            model=state.model,
            prompt_version=self._prompt_version,
            termination_reason=state.termination,
            termination_detail=state.detail,
            metrics=state.metrics,
            steps=state.steps,
            submission=ctx.submission,
        )

    def _complete(self, request: LLMRequest, state: _RunState) -> LLMResponse | None:
        """One LLM request, traced. Returns None (and stops the run) on a provider error."""
        with span(
            "patchpilot.llm.request", {"patchpilot.llm.provider": self._provider.name}
        ) as llm_span:
            state.call_started = self._clock()
            try:
                response = self._provider.complete(request)
            except LLMError as exc:
                llm_span.fail(exc.error_type)
                state.stop(TerminationReason.MODEL_ERROR, f"{exc.error_type}: {exc}")
                return None
            cost = estimate_cost_usd(response.usage, response.model, self._prices)
            llm_span.set(llm_response_attributes(response, cost))
            return response

    # -- limits -------------------------------------------------------------------------

    def _check_budgets(self, state: _RunState) -> None:
        limits, m = self._limits, state.metrics
        elapsed = self._clock() - state.started
        if elapsed >= limits.max_wall_seconds:
            state.stop(
                TerminationReason.EXECUTION_TIMEOUT,
                f"Wall-clock limit of {limits.max_wall_seconds}s reached",
            )
        elif m.steps >= limits.max_steps:
            state.stop(
                TerminationReason.MAX_STEPS_REACHED, f"Step limit of {limits.max_steps} reached"
            )
        elif m.total_tokens >= limits.max_total_tokens:
            state.stop(
                TerminationReason.TOKEN_BUDGET_EXCEEDED,
                f"Token budget of {limits.max_total_tokens} reached ({m.total_tokens})",
            )
        elif limits.max_cost_usd is not None:
            if m.calls_without_cost:
                # Fail closed: an unknown cost could already exceed the limit.
                state.stop(
                    TerminationReason.TOKEN_BUDGET_EXCEEDED,
                    "A cost limit is set but the cost of a call could not be computed",
                )
            elif m.known_cost_usd >= limits.max_cost_usd:
                state.stop(
                    TerminationReason.TOKEN_BUDGET_EXCEEDED,
                    f"Cost limit of ${limits.max_cost_usd} reached",
                )

    # -- model responses ----------------------------------------------------------------

    def _record_response(
        self, state: _RunState, response: LLMResponse, decision: AgentDecision, latency: float
    ) -> StepRecord:
        m = state.metrics
        m.steps += 1
        state.model = state.model or response.model
        usage = response.usage
        if usage.input_tokens is None or usage.output_tokens is None:
            m.calls_without_usage += 1
        else:
            m.input_tokens += usage.input_tokens
            m.output_tokens += usage.output_tokens
            m.total_tokens += usage.total_tokens or 0
        cost = estimate_cost_usd(usage, response.model, self._prices)
        if cost is None:
            m.calls_without_cost += 1
        else:
            m.known_cost_usd += cost
        step = StepRecord(
            step=m.steps,
            stop_reason=response.stop_reason,
            raw_stop_reason=response.raw_stop_reason,
            usage=usage,
            attempts=response.attempts,
            cost_usd=cost,
            latency_s=latency,
            rationale=decision.rationale,
        )
        state.steps.append(step)
        return step

    def _tool_label(self, name: str) -> str:
        """A tool name safe to trace: registered names only. The model chooses the
        name it sends, so anything else is recorded as "unknown"."""
        return name if name in self._registry.names else "unknown"

    def _handle_missing_tool_call(self, state: _RunState) -> None:
        state.metrics.responses_without_tool_call += 1
        state.consecutive_invalid += 1
        if state.consecutive_invalid >= self._limits.max_consecutive_invalid_outputs:
            state.stop(
                TerminationReason.INVALID_OUTPUT,
                f"{state.consecutive_invalid} consecutive responses without a valid tool call",
            )

    # -- tool calls ---------------------------------------------------------------------

    def _handle_action(
        self,
        action: ToolAction | RejectedAction,
        ctx: ToolContext,
        state: _RunState,
        step: StepRecord,
    ) -> ToolResultBlock:
        limits, m = self._limits, state.metrics
        m.tool_calls += 1
        # For the trajectory record: validated arguments (defaults filled in), or the
        # raw arguments as the model sent them when the action was rejected.
        raw_arguments = (
            action.raw_arguments
            if isinstance(action, RejectedAction)
            else action.arguments.model_dump(mode="json")
        )

        def refuse(reason: TerminationReason, detail: str) -> ToolResultBlock:
            current_span().event(
                "patchpilot.tool.refused",
                {
                    "patchpilot.tool.name": self._tool_label(action.tool),
                    "patchpilot.reason": reason.value,
                },
            )
            state.stop(reason, detail)
            step.tool_calls.append(
                ToolCallRecord(
                    call_id=action.call_id,
                    tool=action.tool,
                    arguments=raw_arguments,
                    status="refused",
                    error_message=detail,
                )
            )
            return _error_block(action.call_id, "refused", detail)

        if m.tool_calls > limits.max_tool_calls:
            return refuse(
                TerminationReason.MAX_STEPS_REACHED,
                f"Tool-call limit of {limits.max_tool_calls} reached",
            )
        if self._clock() - state.started >= limits.max_wall_seconds:
            return refuse(
                TerminationReason.EXECUTION_TIMEOUT,
                f"Wall-clock limit of {limits.max_wall_seconds}s reached",
            )

        if isinstance(action, RejectedAction):
            current_span().event(
                "patchpilot.tool.rejected",
                {"patchpilot.tool.name": self._tool_label(action.tool), "error.type": action.code},
            )
            m.invalid_tool_calls += 1
            state.consecutive_invalid += 1
            step.tool_calls.append(
                ToolCallRecord(
                    call_id=action.call_id,
                    tool=action.tool,
                    arguments=raw_arguments,
                    status="invalid",
                    error_code=action.code,
                    error_message=action.message,
                )
            )
            if state.consecutive_invalid >= limits.max_consecutive_invalid_outputs:
                state.stop(
                    TerminationReason.INVALID_OUTPUT,
                    f"{state.consecutive_invalid} consecutive invalid tool calls",
                )
            return action.to_result_block()
        state.consecutive_invalid = 0
        m.valid_tool_calls += 1

        # Loop protection: refuse the Nth identical call in a row.
        key = json.dumps([action.tool, raw_arguments], sort_keys=True)
        state.identical_count = state.identical_count + 1 if key == state.last_call_key else 1
        state.last_call_key = key
        if state.identical_count >= limits.max_identical_consecutive_calls:
            message = (
                f"Refused: this exact call was made {state.identical_count} times in a "
                "row. Try a different approach."
            )
            current_span().event(
                "patchpilot.tool.rejected",
                {
                    "patchpilot.tool.name": self._tool_label(action.tool),
                    "error.type": "repeated_call",
                },
            )
            m.tool_errors += 1
            self._count_tool_error(state, fatal=False)
            step.tool_calls.append(
                ToolCallRecord(
                    call_id=action.call_id,
                    tool=action.tool,
                    arguments=raw_arguments,
                    status="error",
                    error_code="repeated_call",
                    error_message=message,
                )
            )
            return _error_block(action.call_id, "repeated_call", message)

        if action.tool == "run_tests":
            if m.test_runs >= limits.max_test_runs:
                return refuse(
                    TerminationReason.MAX_RETRIES_REACHED,
                    f"Test-run limit of {limits.max_test_runs} reached",
                )
            m.test_runs += 1

        try:
            bound = self._registry.bind(action.call_id, action.tool, action.arguments)
            execution = self._registry.execute(bound, ctx)
        except Exception as exc:
            # Not a ToolError: this is a PatchPilot bug. Log it with the traceback,
            # record it, and stop the run; never continue in an unknown state.
            logger.exception("Unexpected error in tool %s", action.tool)
            detail = f"Internal error in {action.tool}: {type(exc).__name__}: {exc}"
            state.stop(TerminationReason.TOOL_ERROR, detail)
            step.tool_calls.append(
                ToolCallRecord(
                    call_id=action.call_id,
                    tool=action.tool,
                    arguments=raw_arguments,
                    status="error",
                    error_code="internal_error",
                    error_message=detail,
                )
            )
            return _error_block(action.call_id, "internal_error", detail)

        step.tool_calls.append(
            ToolCallRecord(
                call_id=action.call_id,
                tool=action.tool,
                arguments=raw_arguments,
                status=execution.status,
                error_code=execution.error_code,
                error_message=execution.error_message,
                duration_s=execution.duration_s,
                test_summary=_test_summary(action.tool, execution),
            )
        )
        if execution.status == "error":
            m.tool_errors += 1
            self._count_tool_error(
                state, fatal=execution.fatal, detail=f"{action.tool}: {execution.error_message}"
            )
        else:
            state.consecutive_tool_errors = 0
            if action.tool == "submit_patch":
                state.stop(TerminationReason.PATCH_SUBMITTED, "The model submitted a patch")
        return execution.to_result_block()

    def _count_tool_error(self, state: _RunState, *, fatal: bool, detail: str = "") -> None:
        state.consecutive_tool_errors += 1
        if fatal:
            state.stop(TerminationReason.TOOL_ERROR, f"Fatal tool error: {detail}")
        elif state.consecutive_tool_errors >= self._limits.max_consecutive_tool_errors:
            state.stop(
                TerminationReason.TOOL_ERROR,
                f"{state.consecutive_tool_errors} consecutive tool errors",
            )


# Terminations that mean the run itself failed (marked as errors in trace viewers).
# Limits being reached is an expected way for a run to end, not an error.
_FAILED_TERMINATIONS = frozenset({TerminationReason.MODEL_ERROR, TerminationReason.TOOL_ERROR})


def _decision_attributes(
    decision: AgentDecision, label: Callable[[str], str]
) -> dict[str, list[str] | int]:
    # Tool names only: the model's arguments and rationale are never recorded.
    return {
        "patchpilot.decision.actions": len(decision.actions),
        "patchpilot.decision.rejected": sum(
            isinstance(a, RejectedAction) for a in decision.actions
        ),
        "patchpilot.decision.tools": [label(a.tool) for a in decision.actions],
    }


def _test_summary(tool: str, execution: ToolExecution) -> TestSummary | None:
    """The structured part of a successful run_tests result (W6); None for anything else."""
    if tool != "run_tests" or execution.status != "ok" or execution.output is None:
        return None
    output = RunTestsOutput.model_validate(execution.output)
    listed = output.failing_tests[:MAX_SUMMARY_FAILING_TESTS]
    # The tool itself already shortens the list, so compare with the reported counts.
    reported = output.counts.failed + output.counts.errors if output.counts else 0
    return TestSummary(
        status=output.status,
        exit_code=output.exit_code,
        counts=output.counts,
        failing_tests=listed,
        failing_tests_truncated=len(output.failing_tests) > len(listed) or reported > len(listed),
        duration_s=output.duration_s,
    )


def _error_block(call_id: str, code: str, message: str) -> ToolResultBlock:
    body = json.dumps({"error": code, "message": message})
    return ToolResultBlock(tool_call_id=call_id, content=body, is_error=True)
