"""Failure classification, per-run metrics and aggregation."""

from __future__ import annotations

from typing import Any

import pytest

from patchpilot.agent.result import AgentMetrics, AgentResult, StepRecord, ToolCallRecord
from patchpilot.domain import TerminationReason
from patchpilot.evaluation.failures import (
    PRECEDENCE,
    FailureCategory,
    FailureObservation,
    classify,
    primary,
)
from patchpilot.evaluation.grader import GradeResult
from patchpilot.evaluation.grader import TestVerdict as Verdict
from patchpilot.evaluation.metrics import RunMetrics, RunSummary, aggregate, compute_metrics, stat
from patchpilot.llm.types import StopReason, Usage
from patchpilot.sandbox.docker_runner import TestStatus as Status
from patchpilot.sandbox.workspace import PatchStats
from patchpilot.tools.base import Submission

FC = FailureCategory
REF = ["pkg/mod.py"]


def _submission() -> Submission:
    return Submission(
        summary="s",
        patch="diff",
        patch_sha256="0" * 64,
        stats=PatchStats(files_changed=["pkg/mod.py"], insertions=1, deletions=1),
    )


def _result(
    reason: TerminationReason = TerminationReason.PATCH_SUBMITTED,
    *,
    submitted: bool = True,
    detail: str = "detail",
    metrics: dict[str, Any] | None = None,
    steps: list[StepRecord] | None = None,
) -> AgentResult:
    return AgentResult(
        run_id="r",
        task_id="t",
        provider="replay",
        model="replay",
        prompt_version="v",
        termination_reason=reason,
        termination_detail=detail,
        metrics=AgentMetrics(**(metrics or {"steps": 1})),
        steps=steps or [],
        submission=_submission() if submitted else None,
    )


def _v(outcome: str, node: str = "t.py::a") -> Verdict:
    return Verdict(node_id=node, outcome=outcome)


def _ran(f2p: list[str], p2p: list[str], *, touched: list[str] = REF,
         status: Status = Status.FAILED) -> GradeResult:  # fmt: skip
    return GradeResult(
        stage="tests_ran",
        patch_valid=True,
        patch_applies=True,
        touched_files=touched,
        test_status=status,
        fail_to_pass=[_v(o, f"t.py::f{i}") for i, o in enumerate(f2p)],
        pass_to_pass=[_v(o, f"t.py::p{i}") for i, o in enumerate(p2p)],
        duration_s=1.5,
    )


def _cats(observations: list[FailureObservation]) -> list[FailureCategory]:
    return [o.category for o in observations]


# -- classification -------------------------------------------------------------------


def test_resolved_run_has_no_failure() -> None:
    graded = _ran(["passed"], ["passed"], status=Status.PASSED)
    assert classify("agent", _result(), graded, REF) == []


def test_incorrect_code_change_when_the_right_file_was_changed() -> None:
    obs = classify("agent", _result(), _ran(["failed"], ["passed"]), REF)
    assert _cats(obs) == [FC.INCORRECT_CODE_CHANGE]
    assert "t.py::f0 (failed)" in obs[0].evidence


def test_relevant_code_not_found_when_no_reference_file_was_changed() -> None:
    graded = _ran(["failed"], ["passed"], touched=["pkg/other.py"])
    assert _cats(classify("agent", _result(), graded, REF)) == [FC.RELEVANT_CODE_NOT_FOUND]


def test_without_a_reference_fix_location_is_not_guessed() -> None:
    graded = _ran(["failed"], ["passed"], touched=["pkg/other.py"])
    assert _cats(classify("agent", _result(), graded, None)) == [FC.INCORRECT_CODE_CHANGE]


def test_regression_and_incorrect_change_can_both_be_observed() -> None:
    obs = classify("agent", _result(), _ran(["failed"], ["failed"]), REF)
    assert _cats(obs) == [FC.REGRESSION, FC.INCORRECT_CODE_CHANGE]
    assert primary(obs) is FC.REGRESSION


def test_regression_alone() -> None:
    obs = classify("agent", _result(), _ran(["passed"], ["failed"]), REF)
    assert _cats(obs) == [FC.REGRESSION]


def test_test_execution_failure() -> None:
    graded = _ran(["missing"], ["missing"], status=Status.ERROR)
    assert _cats(classify("agent", _result(), graded, REF)) == [FC.TEST_EXECUTION_FAILURE]


def test_hidden_test_timeout() -> None:
    graded = _ran(["passed"], ["passed"], status=Status.TIMEOUT)
    assert FC.TIMEOUT_OR_RESOURCE in _cats(classify("agent", _result(), graded, REF))


@pytest.mark.parametrize(
    "reason",
    [TerminationReason.MAX_STEPS_REACHED, TerminationReason.EXECUTION_TIMEOUT,
     TerminationReason.TOKEN_BUDGET_EXCEEDED, TerminationReason.MAX_RETRIES_REACHED],
)  # fmt: skip
def test_resource_limits_without_a_patch(reason: TerminationReason) -> None:
    obs = classify("agent", _result(reason, submitted=False), GradeResult(stage="no_patch"), REF)
    assert _cats(obs) == [FC.TIMEOUT_OR_RESOURCE, FC.NO_PATCH]
    assert primary(obs) is FC.TIMEOUT_OR_RESOURCE


def test_model_error() -> None:
    result = _result(TerminationReason.MODEL_ERROR, submitted=False)
    obs = classify("agent", result, GradeResult(stage="no_patch"), REF)
    assert primary(obs) is FC.MODEL_PROVIDER_FAILURE


def test_invalid_output_depends_on_the_system() -> None:
    result = _result(TerminationReason.INVALID_OUTPUT, submitted=False)
    no_patch = GradeResult(stage="no_patch")
    assert primary(classify("baseline", result, no_patch, REF)) is FC.INVALID_MODEL_OUTPUT
    assert primary(classify("agent", result, no_patch, REF)) is FC.TOOL_CALL_FAILURE


def test_tool_error_depends_on_the_system() -> None:
    result = _result(TerminationReason.TOOL_ERROR, submitted=False)
    no_patch = GradeResult(stage="no_patch")
    assert primary(classify("baseline", result, no_patch, REF)) is FC.PATCH_VALIDATION_FAILURE
    assert primary(classify("agent", result, no_patch, REF)) is FC.TOOL_CALL_FAILURE


def test_environment_failure_takes_precedence() -> None:
    call = ToolCallRecord(call_id="c", tool="run_tests", arguments={}, status="error",
                          error_code="environment_error", error_message="no docker")  # fmt: skip
    step = StepRecord(step=1, stop_reason=StopReason.TOOL_USE, raw_stop_reason=None,
                      usage=Usage(), attempts=1, cost_usd=None, rationale="",
                      tool_calls=[call])  # fmt: skip
    result = _result(TerminationReason.TOOL_ERROR, submitted=False, steps=[step])
    obs = classify("agent", result, GradeResult(stage="no_patch"), REF)
    assert primary(obs) is FC.ENVIRONMENT_FAILURE
    assert FC.TOOL_CALL_FAILURE not in _cats(obs)  # caused by the environment, not the model
    graded = GradeResult(stage="test_environment_error", detail="image missing")
    assert primary(classify("agent", _result(), graded, REF)) is FC.ENVIRONMENT_FAILURE


def test_invalid_tool_calls_are_a_secondary_observation() -> None:
    result = _result(metrics={"steps": 3, "invalid_tool_calls": 2})
    obs = classify("agent", result, _ran(["failed"], ["passed"]), REF)
    assert _cats(obs) == [FC.TOOL_CALL_FAILURE, FC.INCORRECT_CODE_CHANGE]


@pytest.mark.parametrize("stage", ["invalid_patch", "protected_paths", "does_not_apply"])
def test_patch_validation_failure(stage: str) -> None:
    graded = GradeResult(stage=stage, detail="d", protected_files_touched=["conftest.py"])
    obs = classify("agent", _result(), graded, REF)
    assert _cats(obs) == [FC.PATCH_VALIDATION_FAILURE]


def test_other_is_the_fallback_for_inconsistent_evidence() -> None:
    # A submitted patch but a "no_patch" grade matches no rule: it is flagged, not guessed.
    obs = classify("agent", _result(), GradeResult(stage="no_patch"), REF)
    assert _cats(obs) == [FC.OTHER]


def test_precedence_covers_every_category_once() -> None:
    assert sorted(PRECEDENCE) == sorted(FailureCategory)
    assert len(PRECEDENCE) == len(set(PRECEDENCE))
    assert primary([]) is None


def test_human_only_category_is_never_assigned_automatically() -> None:
    cases = [
        ("agent", _result(), _ran(["failed"], ["failed"])),
        ("baseline", _result(TerminationReason.INVALID_OUTPUT, submitted=False),
         GradeResult(stage="no_patch")),
    ]  # fmt: skip
    for system, result, graded in cases:
        assert FC.INCORRECT_PROBLEM_UNDERSTANDING not in _cats(
            classify(system, result, graded, REF)  # type: ignore[arg-type]
        )


# -- metrics --------------------------------------------------------------------------


def test_agent_metrics_with_unavailable_usage() -> None:
    step = StepRecord(step=1, stop_reason=StopReason.TOOL_USE, raw_stop_reason=None,
                      usage=Usage(), attempts=1, cost_usd=None, rationale="",
                      latency_s=0.5)  # fmt: skip
    result = _result(
        metrics={
            "steps": 2,
            "tool_calls": 4,
            "valid_tool_calls": 3,
            "invalid_tool_calls": 1,
            "test_runs": 1,
            "calls_without_usage": 2,
            "calls_without_cost": 2,
            "wall_time_s": 3.0,
        },
        steps=[step, step.model_copy(update={"latency_s": 1.5})],
    )
    m = compute_metrics("agent", result, _ran(["passed"], ["failed"]))
    assert (m.tool_calls, m.valid_tool_calls, m.invalid_tool_calls, m.test_runs) == (4, 3, 1, 1)
    # Unavailable is None, never 0.
    assert m.input_tokens is None and m.total_tokens is None and m.cost_usd is None
    assert m.llm_calls_without_usage == 2
    assert m.mean_llm_latency_s == 1.0
    assert m.regression is True and not m.resolved
    assert m.hidden_tests_passed == 1 and m.hidden_tests_total == 2
    assert m.grading_wall_s == 1.5


def test_metrics_with_reported_usage_and_cost() -> None:
    result = _result(metrics={"steps": 1, "input_tokens": 10, "output_tokens": 5,
                              "total_tokens": 15, "known_cost_usd": 0.25})  # fmt: skip
    m = compute_metrics("agent", result, _ran(["passed"], ["passed"], status=Status.PASSED))
    assert (m.input_tokens, m.output_tokens, m.total_tokens, m.cost_usd) == (10, 5, 15, 0.25)
    assert m.resolved


def test_partial_usage_is_not_summed() -> None:
    # One of two calls reported usage: totals would be an undercount, so they are unavailable.
    result = _result(metrics={"steps": 2, "input_tokens": 10, "output_tokens": 5,
                              "total_tokens": 15, "calls_without_usage": 1,
                              "calls_without_cost": 1})  # fmt: skip
    m = compute_metrics("agent", result, _ran(["passed"], ["passed"]))
    assert m.total_tokens is None and m.cost_usd is None


def test_baseline_tool_metrics_are_not_applicable() -> None:
    m = compute_metrics("baseline", _result(), _ran(["failed"], ["passed"]))
    assert m.tool_calls is None and m.test_runs is None and m.valid_tool_calls is None


def test_no_llm_call_means_no_cost_and_no_grading_time() -> None:
    result = _result(TerminationReason.MODEL_ERROR, submitted=False, metrics={"steps": 0})
    m = compute_metrics("agent", result, GradeResult(stage="no_patch"))
    assert m.cost_usd is None and m.grading_wall_s is None and m.mean_llm_latency_s is None
    assert m.patch_submitted is False and m.patch_valid is None and m.regression is None


# -- aggregation ----------------------------------------------------------------------


def _metrics(**overrides: Any) -> RunMetrics:
    base: dict[str, Any] = dict(
        resolved=False, patch_submitted=True, patch_valid=True, hidden_tests_passed=1,
        hidden_tests_total=2, regression=False, steps=2, tool_calls=4, valid_tool_calls=4,
        invalid_tool_calls=0, test_runs=1, input_tokens=None, output_tokens=None,
        total_tokens=None, llm_calls_without_usage=2, cost_usd=None, system_wall_s=1.0,
        grading_wall_s=1.0, mean_llm_latency_s=0.1,
    )  # fmt: skip
    base.update(overrides)
    return RunMetrics(**base)


def _summary(task: str, repeat: int, *, status: str = "completed", system: str = "agent",
             variant: str = "base", failure: str | None = None,
             **metric_overrides: Any) -> RunSummary:  # fmt: skip
    return RunSummary(
        task_id=task, system=system, variant=variant, repeat_index=repeat, status=status,
        termination_reason="patch_submitted" if status == "completed" else None,
        primary_failure=failure, failure_categories=[failure] if failure else [],
        metrics=_metrics(**metric_overrides) if status == "completed" else None,
    )  # fmt: skip


def test_aggregate_rates_and_repeat_spread() -> None:
    runs = [
        _summary("a", 0, resolved=True, hidden_tests_passed=2),
        _summary("b", 0, failure="incorrect_code_change"),
        _summary("a", 1, resolved=True, hidden_tests_passed=2),
        _summary("b", 1, resolved=True, hidden_tests_passed=2),
    ]
    (group,) = aggregate(runs)
    assert (group.resolved.numerator, group.resolved.denominator) == (3, 4)
    assert group.resolution_rate_across_repeats.mean == pytest.approx(0.75)
    assert group.resolution_rate_across_repeats.sd == pytest.approx(0.3535533905932738)
    assert group.per_task_resolved["a"].value == 1.0
    assert group.per_task_resolved["b"].value == 0.5
    assert (group.hidden_test_pass.numerator, group.hidden_test_pass.denominator) == (7, 8)
    assert group.primary_failures == {"incorrect_code_change": 1}
    assert group.tool_call_validity is not None and group.tool_call_validity.value == 1.0


def test_errors_and_incomplete_runs_are_counted_not_scored() -> None:
    runs = [
        _summary("a", 0, resolved=True),
        _summary("b", 0, status="error"),
        _summary("c", 0, status="running"),
    ]
    (group,) = aggregate(runs)
    assert (group.runs, group.completed, group.errored, group.incomplete) == (3, 1, 1, 1)
    assert (group.resolved.numerator, group.resolved.denominator) == (1, 1)


def test_unavailable_metrics_stay_unavailable() -> None:
    (group,) = aggregate([_summary("a", 0), _summary("b", 0)])
    assert group.total_tokens.n == 0 and group.total_tokens.mean is None
    assert group.cost_usd.n == 0
    assert group.steps.n == 2 and group.steps.mean == 2.0


def test_groups_are_split_by_variant_and_system() -> None:
    runs = [
        _summary("a", 0, system="agent", variant="base"),
        _summary("a", 0, system="baseline", variant="base", tool_calls=None,
                 valid_tool_calls=None, invalid_tool_calls=None, test_runs=None),
        _summary("a", 0, system="agent", variant="no-search"),
    ]  # fmt: skip
    groups = aggregate(runs)
    assert [(g.variant, g.system) for g in groups] == [
        ("base", "agent"), ("base", "baseline"), ("no-search", "agent")
    ]  # fmt: skip
    baseline = groups[1]
    assert baseline.tool_call_validity is None
    assert baseline.tool_calls.n == 0


def test_stat() -> None:
    assert stat([]).n == 0
    single = stat([None, 2.0])
    assert (single.n, single.mean, single.sd) == (1, 2.0, None)
    assert stat([1, 3]).sd == pytest.approx(1.4142135623730951)
