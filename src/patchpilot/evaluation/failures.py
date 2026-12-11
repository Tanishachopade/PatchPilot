"""Failure taxonomy and the automatic classifier.

Every unresolved run gets one or more *observations*; the first one in
`PRECEDENCE` order is the run's primary category. The classifier uses only
mechanical evidence (termination reason, recorded tool-call errors, grading
stage, per-test outcomes, files touched versus the reference fix), so the same
run is always classified the same way. Categories that need judgement
(`incorrect_problem_understanding`) are never assigned automatically; a human
adds them with `patchpilot eval label`, recorded with source = "human".
"""

from __future__ import annotations

from collections.abc import Callable
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from patchpilot.agent.result import AgentResult
from patchpilot.domain import TerminationReason
from patchpilot.evaluation.grader import GradeResult
from patchpilot.sandbox.docker_runner import TestStatus

SystemName = Literal["baseline", "agent"]


class FailureCategory(StrEnum):
    ENVIRONMENT_FAILURE = "environment_failure"
    MODEL_PROVIDER_FAILURE = "model_provider_failure"
    TIMEOUT_OR_RESOURCE = "timeout_or_resource_exhaustion"
    INVALID_MODEL_OUTPUT = "invalid_model_output"
    TOOL_CALL_FAILURE = "tool_call_failure"
    # Before NO_PATCH: when edits could not become a valid patch, that is the
    # more specific explanation of why no patch exists.
    PATCH_VALIDATION_FAILURE = "patch_validation_failure"
    NO_PATCH = "no_patch_produced"
    TEST_EXECUTION_FAILURE = "test_execution_failure"
    REGRESSION = "regression"
    RELEVANT_CODE_NOT_FOUND = "relevant_code_not_found"
    INCORRECT_CODE_CHANGE = "incorrect_code_change"
    INCORRECT_PROBLEM_UNDERSTANDING = "incorrect_problem_understanding"
    OTHER = "other_unknown"


# Earlier = more fundamental: if the environment broke, nothing after it is meaningful.
PRECEDENCE = list(FailureCategory)
HUMAN_ONLY = frozenset({FailureCategory.INCORRECT_PROBLEM_UNDERSTANDING})
_RESOURCE_LIMITS = frozenset(
    {
        TerminationReason.EXECUTION_TIMEOUT,
        TerminationReason.MAX_STEPS_REACHED,
        TerminationReason.MAX_RETRIES_REACHED,
        TerminationReason.TOKEN_BUDGET_EXCEEDED,
    }
)


class FailureObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    category: FailureCategory
    source: Literal["auto", "human"] = "auto"
    evidence: str = Field(min_length=1, max_length=2000)


def primary(observations: list[FailureObservation]) -> FailureCategory | None:
    if not observations:
        return None
    return min((o.category for o in observations), key=PRECEDENCE.index)


def classify(
    system: SystemName,
    result: AgentResult,
    grade: GradeResult,
    reference_files: list[str] | None,
) -> list[FailureObservation]:
    """Observations for one run; empty when the run resolved the task."""
    if grade.resolved:
        return []
    found: list[FailureObservation] = []

    def add(category: FailureCategory, evidence: str) -> None:
        found.append(FailureObservation(category=category, evidence=evidence[:2000]))

    reason = result.termination_reason
    env_calls = [
        c for s in result.steps for c in s.tool_calls if c.error_code == "environment_error"
    ]
    if env_calls:
        add(
            FailureCategory.ENVIRONMENT_FAILURE,
            f"{env_calls[0].tool}: {env_calls[0].error_message}",
        )
    if grade.stage == "test_environment_error":
        add(FailureCategory.ENVIRONMENT_FAILURE, f"grading could not run tests: {grade.detail}")
    if reason is TerminationReason.MODEL_ERROR:
        add(FailureCategory.MODEL_PROVIDER_FAILURE, result.termination_detail)
    if reason in _RESOURCE_LIMITS:
        add(FailureCategory.TIMEOUT_OR_RESOURCE, f"{reason.value}: {result.termination_detail}")
    if grade.test_status is TestStatus.TIMEOUT:
        add(FailureCategory.TIMEOUT_OR_RESOURCE, "the hidden tests timed out")
    if reason is TerminationReason.INVALID_OUTPUT:
        category = (
            FailureCategory.INVALID_MODEL_OUTPUT
            if system == "baseline"
            else FailureCategory.TOOL_CALL_FAILURE
        )
        add(category, result.termination_detail)
    if reason is TerminationReason.TOOL_ERROR and not env_calls:
        # The baseline makes no tool calls: its edits failing to apply means the
        # proposed change could not become a valid patch.
        category = (
            FailureCategory.PATCH_VALIDATION_FAILURE
            if system == "baseline"
            else FailureCategory.TOOL_CALL_FAILURE
        )
        add(category, result.termination_detail)
    if (
        system == "agent"
        and result.metrics.invalid_tool_calls
        and reason
        not in (
            TerminationReason.INVALID_OUTPUT,
            TerminationReason.TOOL_ERROR,
        )
    ):
        add(
            FailureCategory.TOOL_CALL_FAILURE,
            f"{result.metrics.invalid_tool_calls} invalid tool call(s) during the run",
        )
    if result.submission is None:
        add(FailureCategory.NO_PATCH, f"run ended with {reason.value} and no patch")
    if grade.stage in ("invalid_patch", "protected_paths", "does_not_apply"):
        files = (
            f" ({', '.join(grade.protected_files_touched)})"
            if grade.protected_files_touched
            else ""
        )
        add(FailureCategory.PATCH_VALIDATION_FAILURE, f"{grade.stage}{files}: {grade.detail}")
    if grade.tests_ran:
        _classify_test_results(grade, reference_files, add)
    if not found:
        add(FailureCategory.OTHER, "unresolved, but no automatic rule matched")
    return found


def _classify_test_results(
    grade: GradeResult,
    reference_files: list[str] | None,
    add: Callable[[FailureCategory, str], None],
) -> None:
    verdicts = [*grade.fail_to_pass, *grade.pass_to_pass]
    if grade.test_status in (TestStatus.ERROR, TestStatus.NO_TESTS) or all(
        v.outcome == "missing" for v in verdicts
    ):
        add(
            FailureCategory.TEST_EXECUTION_FAILURE,
            f"hidden test run ended with status {grade.test_status}: {grade.detail}",
        )
        return
    if grade.regression:
        broken = [v.node_id for v in grade.pass_to_pass if not v.passed]
        add(FailureCategory.REGRESSION, "previously passing tests fail: " + ", ".join(broken))
    still_failing = [v for v in grade.fail_to_pass if not v.passed]
    if not still_failing:
        return
    names = ", ".join(f"{v.node_id} ({v.outcome})" for v in still_failing)
    if reference_files is not None and not set(grade.touched_files) & set(reference_files):
        add(
            FailureCategory.RELEVANT_CODE_NOT_FOUND,
            f"patch changes {grade.touched_files}, the reference fix changes "
            f"{reference_files}; still failing: {names}",
        )
    else:
        add(FailureCategory.INCORRECT_CODE_CHANGE, f"still failing: {names}")
