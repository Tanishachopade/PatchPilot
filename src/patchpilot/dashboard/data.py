"""Read-only data access for the dashboard (no Streamlit import; tested directly).

Two sources, both PatchPilot's own records and both only read:

* the evaluation result database, opened with `ResultStore.open_read_only`, and
  summarised with the evaluation package's own `summaries()` and `aggregate()`,
  so the dashboard shows exactly the numbers `patchpilot eval report` computes;
* optionally, the run directories written by `patchpilot agent run --save-dir`.

What the dashboard may show is decided here, by allow-list. Every view is built
from named, non-sensitive fields: identifiers, enum values, counts, durations,
tokens, costs and flags. Patch text, trajectories (prompts, tool arguments, file
contents), grade records (hidden test names and output), failure evidence,
termination details, error messages, run configurations (which contain paths)
and reviewer notes are never read into a view. Values that were not measured stay
`None`, which the page shows as "unavailable", never as 0.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from patchpilot.agent.result import AgentResult
from patchpilot.dashboard.links import RunKind, parse_timestamp, trace_search_url
from patchpilot.evaluation.metrics import GroupSummary, RunSummary, aggregate
from patchpilot.evaluation.store import ResultStore, StoreError
from patchpilot.review.store import RESULT, ReviewError, RunStore, read_capped

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:+-]{0,127}")
_EXPERIMENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,79}")  # as validated at creation
_MAX_RESULT_BYTES = 8 * 1024 * 1024
_MAX_SAVED_RUNS = 500  # the page lists the most recent runs only


def safe_text(value: Any) -> str | None:
    """A stored string if it is a plain identifier, else None. Applied to every
    string shown from a record, as a second line of defence behind the allow-list."""
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        return None
    return value


# -- views --------------------------------------------------------------------------------


@dataclass(frozen=True)
class ExperimentView:
    experiment_id: str
    name: str | None
    status: str | None
    created_at: str | None
    finished_at: str | None
    task_count: int | None
    patchpilot_version: str | None
    git_revision: str | None
    config_sha256: str | None
    dataset_sha256: str | None
    variants: tuple[VariantView, ...]


@dataclass(frozen=True)
class VariantView:
    """One ablation variant: its name and the single factor it changes."""

    name: str | None
    factor: str | None  # None for the base configuration
    setting: str | None  # the factor's value, shown as text; a prompt file is not shown


@dataclass(frozen=True)
class EvalRunView:
    run_id: str
    experiment_id: str
    task_id: str | None
    task_split: str | None
    task_kind: str | None
    system: str | None
    variant: str | None
    repeat_index: int | None
    status: str | None
    started_at: str | None
    finished_at: str | None
    provider: str | None
    model: str | None
    prompt_version: str | None
    termination_reason: str | None
    primary_failure: str | None
    failure_categories: tuple[str, ...]
    patch_sha256: str | None
    resolved: bool | None
    patch_submitted: bool | None
    patch_valid: bool | None
    regression: bool | None
    hidden_tests_passed: int | None
    hidden_tests_total: int | None
    steps: int | None
    tool_calls: int | None
    valid_tool_calls: int | None
    invalid_tool_calls: int | None
    test_runs: int | None
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    llm_calls_without_usage: int | None
    cost_usd: float | None
    system_wall_s: float | None
    grading_wall_s: float | None
    mean_llm_latency_s: float | None
    infrastructure_error: bool  # the message itself is not shown

    def trace_link(self, jaeger_url: str | None, service: str) -> str | None:
        if not jaeger_url:
            return None
        return trace_search_url(
            jaeger_url,
            RunKind.EVAL,
            self.run_id,
            service,
            parse_timestamp(self.started_at),
            parse_timestamp(self.finished_at),
        )


@dataclass(frozen=True)
class SavedRunView:
    """A standalone `patchpilot agent run --save-dir` run (one that submitted a patch)."""

    run_id: str
    task_id: str | None
    created_at: datetime | None
    provider: str | None
    model: str | None
    termination_reason: str | None
    outcome: str | None
    steps: int
    tool_calls: int
    valid_tool_calls: int
    invalid_tool_calls: int
    test_runs: int
    input_tokens: int | None  # None unless every LLM call reported usage
    output_tokens: int | None
    cost_usd: float | None
    wall_time_s: float
    patch_sha256: str | None
    review_status: str  # pending | approved | rejected | exported

    def trace_link(self, jaeger_url: str | None, service: str) -> str | None:
        if not jaeger_url:
            return None
        started = None
        if self.created_at is not None and self.created_at.tzinfo is not None:
            started = self.created_at - timedelta(seconds=self.wall_time_s)
        return trace_search_url(
            jaeger_url, RunKind.AGENT, self.run_id, service, started, self.created_at
        )


# -- evaluation database ------------------------------------------------------------------

# The only `runs` columns the dashboard reads. Everything else (patch, trajectory,
# grade, termination detail, error text, run configuration) stays in the database.
_RUN_COLUMNS = (
    "run_id", "experiment_id", "task_id", "task_split", "task_kind", "system", "variant",
    "repeat_index", "status", "started_at", "finished_at", "provider", "model",
    "prompt_version", "termination_reason", "primary_failure", "patch_sha256", "resolved",
    "patch_submitted", "patch_valid", "regression", "hidden_tests_passed",
    "hidden_tests_total", "steps", "tool_calls", "valid_tool_calls", "invalid_tool_calls",
    "test_runs", "input_tokens", "output_tokens", "total_tokens", "llm_calls_without_usage",
    "cost_usd", "system_wall_s", "grading_wall_s", "mean_llm_latency_s",
)  # fmt: skip
_TEXT_COLUMNS = (
    "task_id", "task_split", "task_kind", "system", "variant", "status", "started_at",
    "finished_at", "provider", "model", "prompt_version", "termination_reason",
    "primary_failure", "patch_sha256",
)  # fmt: skip
_TIMESTAMP_COLUMNS = ("started_at", "finished_at")


class EvaluationData:
    """Read-only views over one result database. Use as a context manager."""

    def __init__(self, store: ResultStore) -> None:
        self._store = store

    @classmethod
    def open(cls, path: Path) -> EvaluationData:
        """Raises `StoreError` if the file is missing or not a result database; the
        file is never created."""
        return cls(ResultStore.open_read_only(path))

    def __enter__(self) -> EvaluationData:
        return self

    def __exit__(self, *exc: object) -> None:
        self._store.close()

    def experiments(self) -> list[ExperimentView]:
        """Newest first."""
        views = [_experiment_view(record.model_dump()) for record in self._store.experiments()]
        return list(reversed(views))

    def runs(self, experiment_id: str) -> list[EvalRunView]:
        # Category names only: the evidence column is never selected.
        return [
            _run_view(row, tuple(self._store.observation_categories(row["run_id"])))
            for row in self._store.run_rows(experiment_id)
        ]

    def summaries(self, experiment_id: str) -> list[RunSummary]:
        return self._store.summaries(experiment_id)

    def groups(self, experiment_id: str) -> list[GroupSummary]:
        """Per (variant, system) metrics, exactly as `patchpilot eval report`."""
        return aggregate(self._store.summaries(experiment_id))

    def overall(self) -> list[GroupSummary]:
        """All experiments together, one group per system. Baseline and agent are
        never pooled, because their rates answer different questions."""
        pooled = [
            summary.model_copy(update={"variant": "all"})
            for experiment in self._store.experiments()
            for summary in self._store.summaries(experiment.experiment_id)
        ]
        return aggregate(pooled)


def _experiment_view(record: dict[str, Any]) -> ExperimentView:
    task_count: int | None
    try:
        task_ids = json.loads(record["task_ids_json"])
        task_count = len(task_ids) if isinstance(task_ids, list) else None
    except (TypeError, ValueError):
        task_count = None
    return ExperimentView(
        experiment_id=str(record["experiment_id"]),
        # The experiment name may contain spaces; it is validated at creation as
        # letters, digits, spaces and ._- only, so it is shown if it still matches.
        name=str(record["name"]) if _EXPERIMENT_NAME.fullmatch(str(record["name"])) else None,
        status=safe_text(record["status"]),
        created_at=safe_text(record["created_at"]),
        finished_at=safe_text(record["finished_at"]),
        task_count=task_count,
        patchpilot_version=safe_text(record["patchpilot_version"]),
        git_revision=safe_text(record["git_revision"]),
        config_sha256=safe_text(record["config_sha256"]),
        dataset_sha256=safe_text(record["dataset_sha256"]),
        variants=_variants(record["config_json"]),
    )  # fmt: skip


def _variants(config_json: Any) -> tuple[VariantView, ...]:
    """Each variant's name, factor and value. Paths (dataset, replay directory,
    prompt file) in the stored configuration are never shown."""
    try:
        config = json.loads(config_json)
        variants = config.get("experiment", {}).get("variants", [])
    except (TypeError, ValueError, AttributeError):
        return ()
    views = []
    for variant in variants if isinstance(variants, list) else []:
        if not isinstance(variant, dict):
            continue
        factor, setting = None, None
        if variant.get("disabled_tools"):
            tools = [safe_text(t) or "?" for t in variant["disabled_tools"]]
            factor, setting = "disabled_tools", ", ".join(tools)
        elif variant.get("max_test_runs") is not None:
            factor, setting = "max_test_runs", str(int(variant["max_test_runs"]))
        elif variant.get("model"):
            factor, setting = "model", safe_text(variant["model"])
        elif variant.get("prompt_file"):
            factor, setting = "prompt_file", "custom prompt (see prompt_version per run)"
        views.append(
            VariantView(name=safe_text(variant.get("name")), factor=factor, setting=setting)
        )
    return tuple(views)


def _run_view(row: dict[str, Any], categories: tuple[str, ...]) -> EvalRunView:
    values = {column: row[column] for column in _RUN_COLUMNS}
    for column in _TEXT_COLUMNS:
        values[column] = safe_text(values[column])
    for column in ("resolved", "patch_submitted", "patch_valid", "regression"):
        values[column] = None if values[column] is None else bool(values[column])
    run_id = safe_text(row["run_id"]) or "invalid"
    return EvalRunView(
        **{**values, "run_id": run_id, "experiment_id": str(row["experiment_id"])},
        failure_categories=tuple(c for c in categories if safe_text(c)),
        # `error` holds a message; only whether there was one is shown.
        infrastructure_error=row["status"] == "error",
    )


# -- standalone runs (agent run --save-dir) ------------------------------------------------


def saved_runs(runs_dir: Path) -> tuple[list[SavedRunView], int]:
    """Views of the saved runs in `runs_dir`, newest first, and how many run
    directories could not be read (they are skipped, never guessed at). Nothing in
    the directory is created or modified."""
    if not runs_dir.is_dir():
        return [], 0
    views: list[SavedRunView] = []
    unreadable = 0
    candidates = sorted(
        (p for p in runs_dir.iterdir() if p.is_dir() and not p.is_symlink()),
        key=lambda p: p.name,
    )
    for directory in candidates[:_MAX_SAVED_RUNS]:
        try:
            views.append(_saved_run_view(RunStore(directory)))
        except (ReviewError, ValidationError, OSError, ValueError):
            unreadable += 1
    views.sort(key=lambda v: v.created_at.timestamp() if v.created_at else 0.0, reverse=True)
    return views, unreadable


def _saved_run_view(store: RunStore) -> SavedRunView:
    manifest = store.manifest()
    result = AgentResult.model_validate_json(
        read_capped(store.directory / RESULT, _MAX_RESULT_BYTES)
    )
    if result.run_id != manifest.run_id:
        raise ReviewError("result.json and manifest.json describe different runs")
    m = result.metrics
    usage_complete = m.steps > 0 and m.calls_without_usage == 0
    decisions = store.decisions()
    return SavedRunView(
        run_id=manifest.run_id,
        task_id=safe_text(manifest.task_id),
        created_at=manifest.created_at,
        provider=safe_text(result.provider),
        model=safe_text(result.model),
        termination_reason=result.termination_reason.value,
        outcome=result.outcome.value,
        steps=m.steps,
        tool_calls=m.tool_calls,
        valid_tool_calls=m.valid_tool_calls,
        invalid_tool_calls=m.invalid_tool_calls,
        test_runs=m.test_runs,
        input_tokens=m.input_tokens if usage_complete else None,
        output_tokens=m.output_tokens if usage_complete else None,
        cost_usd=m.estimated_cost_usd if m.steps > 0 else None,
        wall_time_s=m.wall_time_s,
        patch_sha256=manifest.patch_sha256,
        # Only the latest action: reviewer names, notes and export paths are not shown.
        review_status=decisions[-1].action if decisions else "pending",
    )  # fmt: skip


__all__ = [
    "EvalRunView",
    "EvaluationData",
    "ExperimentView",
    "SavedRunView",
    "StoreError",
    "VariantView",
    "safe_text",
    "saved_runs",
]
