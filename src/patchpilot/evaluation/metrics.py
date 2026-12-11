"""Per-run metrics and aggregation across tasks and repeats.

Rules:
- `None` means "not measured / not applicable", never zero. Token counts are
  None when any LLM call did not report usage; cost is None when any call's
  price is unknown; tool-call metrics are None for the baseline, which makes no
  model tool calls.
- Every rate is reported with its numerator and denominator. Runs that ended in
  an infrastructure error, or never finished, are counted separately as missing
  and excluded from rates rather than counted as failures.
"""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence

from pydantic import BaseModel, ConfigDict

from patchpilot.agent.result import AgentResult
from patchpilot.evaluation.grader import GradeResult


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RunMetrics(_Model):
    resolved: bool
    patch_submitted: bool
    patch_valid: bool | None
    hidden_tests_passed: int | None
    hidden_tests_total: int
    regression: bool | None
    steps: int
    tool_calls: int | None
    valid_tool_calls: int | None
    invalid_tool_calls: int | None
    test_runs: int | None
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    llm_calls_without_usage: int
    cost_usd: float | None
    system_wall_s: float
    grading_wall_s: float | None
    mean_llm_latency_s: float | None


def compute_metrics(system: str, result: AgentResult, grade: GradeResult) -> RunMetrics:
    m = result.metrics
    is_agent = system == "agent"
    usage_complete = m.steps > 0 and m.calls_without_usage == 0
    latencies = [s.latency_s for s in result.steps if s.latency_s is not None]
    return RunMetrics(
        resolved=grade.resolved,
        patch_submitted=result.submission is not None,
        patch_valid=grade.patch_valid,
        hidden_tests_passed=grade.hidden_passed,
        hidden_tests_total=grade.hidden_total,
        regression=grade.regression,
        steps=m.steps,
        tool_calls=m.tool_calls if is_agent else None,
        valid_tool_calls=m.valid_tool_calls if is_agent else None,
        invalid_tool_calls=m.invalid_tool_calls if is_agent else None,
        test_runs=m.test_runs if is_agent else None,
        input_tokens=m.input_tokens if usage_complete else None,
        output_tokens=m.output_tokens if usage_complete else None,
        total_tokens=m.total_tokens if usage_complete else None,
        llm_calls_without_usage=m.calls_without_usage,
        cost_usd=m.estimated_cost_usd if m.steps > 0 else None,
        system_wall_s=m.wall_time_s,
        grading_wall_s=grade.duration_s if grade.stage == "tests_ran" else None,
        mean_llm_latency_s=round(statistics.fmean(latencies), 6) if latencies else None,
    )


# -- aggregation -----------------------------------------------------------------------------


class RunSummary(_Model):
    """What aggregation needs from one stored run."""

    task_id: str
    system: str
    variant: str
    repeat_index: int
    status: str  # completed | error | running (never finished)
    termination_reason: str | None
    primary_failure: str | None
    failure_categories: list[str]
    metrics: RunMetrics | None


class Stat(_Model):
    n: int  # how many runs had this value available
    mean: float | None
    sd: float | None  # sample standard deviation; None when n < 2


class Rate(_Model):
    numerator: int
    denominator: int

    @property
    def value(self) -> float | None:
        return self.numerator / self.denominator if self.denominator else None


class GroupSummary(_Model):
    variant: str
    system: str
    tasks: int
    runs: int
    completed: int
    errored: int
    incomplete: int
    resolved: Rate
    resolution_rate_across_repeats: Stat  # mean/sd of the per-repeat resolution rates
    per_task_resolved: dict[str, Rate]
    hidden_test_pass: Rate
    regression: Rate
    patch_validity: Rate
    tool_call_validity: Rate | None
    steps: Stat
    tool_calls: Stat
    test_runs: Stat
    total_tokens: Stat
    cost_usd: Stat
    system_wall_s: Stat
    mean_llm_latency_s: Stat
    termination_reasons: dict[str, int]
    primary_failures: dict[str, int]
    failure_observations: dict[str, int]


def stat(values: Iterable[float | int | None]) -> Stat:
    present = [float(v) for v in values if v is not None]
    if not present:
        return Stat(n=0, mean=None, sd=None)
    sd = statistics.stdev(present) if len(present) > 1 else None
    return Stat(n=len(present), mean=statistics.fmean(present), sd=sd)


def aggregate(runs: Sequence[RunSummary]) -> list[GroupSummary]:
    groups: dict[tuple[str, str], list[RunSummary]] = defaultdict(list)
    for run in runs:
        groups[(run.variant, run.system)].append(run)
    return [
        _summarize(variant, system, group) for (variant, system), group in sorted(groups.items())
    ]


def _summarize(variant: str, system: str, runs: list[RunSummary]) -> GroupSummary:
    done = [r for r in runs if r.status == "completed" and r.metrics is not None]
    metrics = [r.metrics for r in done if r.metrics is not None]
    tested = [m for m in metrics if m.hidden_tests_passed is not None]
    submitted = [m for m in metrics if m.patch_submitted]

    by_repeat: dict[int, list[bool]] = defaultdict(list)
    by_task: dict[str, list[bool]] = defaultdict(list)
    for r in done:
        assert r.metrics is not None
        by_repeat[r.repeat_index].append(r.metrics.resolved)
        by_task[r.task_id].append(r.metrics.resolved)

    tool_validity = None
    if system == "agent":
        valid = sum(m.valid_tool_calls or 0 for m in metrics)
        invalid = sum(m.invalid_tool_calls or 0 for m in metrics)
        tool_validity = Rate(numerator=valid, denominator=valid + invalid)

    observations: Counter[str] = Counter()
    for r in done:
        observations.update(set(r.failure_categories))
    return GroupSummary(
        variant=variant,
        system=system,
        tasks=len({r.task_id for r in runs}),
        runs=len(runs),
        completed=len(done),
        errored=sum(r.status == "error" for r in runs),
        incomplete=sum(r.status == "running" for r in runs),
        resolved=Rate(numerator=sum(m.resolved for m in metrics), denominator=len(metrics)),
        resolution_rate_across_repeats=stat(
            sum(values) / len(values) for values in by_repeat.values()
        ),
        per_task_resolved={
            task: Rate(numerator=sum(values), denominator=len(values))
            for task, values in sorted(by_task.items())
        },
        hidden_test_pass=Rate(
            numerator=sum(m.hidden_tests_passed or 0 for m in tested),
            denominator=sum(m.hidden_tests_total for m in tested),
        ),
        regression=Rate(numerator=sum(bool(m.regression) for m in tested), denominator=len(tested)),
        patch_validity=Rate(
            numerator=sum(m.patch_valid is True for m in submitted), denominator=len(submitted)
        ),
        tool_call_validity=tool_validity,
        steps=stat(m.steps for m in metrics),
        tool_calls=stat(m.tool_calls for m in metrics),
        test_runs=stat(m.test_runs for m in metrics),
        total_tokens=stat(m.total_tokens for m in metrics),
        cost_usd=stat(m.cost_usd for m in metrics),
        system_wall_s=stat(m.system_wall_s for m in metrics),
        mean_llm_latency_s=stat(m.mean_llm_latency_s for m in metrics),
        termination_reasons=dict(Counter(r.termination_reason or "none" for r in done)),
        primary_failures=dict(Counter(r.primary_failure for r in done if r.primary_failure)),
        failure_observations=dict(observations),
    )
