"""Traces of evaluation experiments (replay provider, host pytest runner; no Docker, no API)."""

from __future__ import annotations

from pathlib import Path

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from patchpilot.config import LLMConfig
from patchpilot.evaluation.experiment import EvaluationRunner
from patchpilot.evaluation.store import ResultStore
from patchpilot.llm.replay import ReplayProvider
from tests.eval_helpers import DATASET, local_runner_factory
from tests.tracing_helpers import attrs, children, everything_recorded, named, one, parent_of
from tests.unit.test_eval_experiment import NOW, Providers, _config, _run

TASK = "syn-intervals-merge-003"


def test_experiment_trace_hierarchy(spans: InMemorySpanExporter, tmp_path: Path) -> None:
    store, experiment_id = _run(tmp_path, _config(tasks=[TASK], split=None))
    finished = spans.get_finished_spans()

    experiment = one(finished, "patchpilot.eval.experiment")
    assert experiment.parent is None
    assert attrs(experiment)["patchpilot.eval.experiment_id"] == experiment_id
    assert attrs(experiment)["patchpilot.eval.status"] == "completed"
    assert attrs(experiment)["patchpilot.eval.planned_runs"] == 2

    runs = named(finished, "patchpilot.eval.run")
    assert all(parent_of(finished, r) is experiment for r in runs)
    stored = {r["run_id"]: r for r in store.run_rows(experiment_id)}
    assert {attrs(r)["patchpilot.eval.run_id"] for r in runs} == set(stored)
    by_system = {attrs(r)["patchpilot.eval.system"]: r for r in runs}
    assert set(by_system) == {"baseline", "agent"}

    for system, system_span in [("baseline", "patchpilot.baseline.run"),
                                ("agent", "patchpilot.agent.run")]:  # fmt: skip
        run_span = by_system[system]
        kinds = [c.name for c in children(finished, run_span)]
        # The system runs first; hidden tests are graded only after it has finished.
        assert kinds == [system_span, "patchpilot.eval.grade"]
        system_run, grade = children(finished, run_span)
        assert system_run.end_time is not None and grade.start_time is not None
        assert system_run.end_time <= grade.start_time
        assert attrs(run_span)["patchpilot.task_id"] == TASK
        outcome = attrs(run_span)["patchpilot.eval.outcome"]
        row = stored[attrs(run_span)["patchpilot.eval.run_id"]]
        assert (outcome == "resolved") == bool(row["resolved"])
        assert attrs(grade)["patchpilot.grade.resolved"] == bool(row["resolved"])

    baseline = one(finished, "patchpilot.baseline.run")
    assert [c.name for c in children(finished, baseline)][:1] == ["patchpilot.llm.request"]


def test_hidden_tests_never_appear_in_traces(spans: InMemorySpanExporter, tmp_path: Path) -> None:
    _run(tmp_path, _config(tasks=[TASK], split=None))
    recorded = everything_recorded(spans.get_finished_spans())
    hidden = DATASET / "tasks" / TASK / "hidden_tests" / "test_hidden_intervals.py"
    assert "hidden_intervals" not in recorded
    assert "hidden_tests" not in recorded
    for line in hidden.read_text().splitlines():
        if line.strip().startswith("def test_"):
            name = line.split("def ", 1)[1].split("(", 1)[0]
            assert name not in recorded


def test_grade_span_for_a_run_without_a_patch_has_no_test_metrics(
    spans: InMemorySpanExporter, tmp_path: Path
) -> None:
    def failing(llm: LLMConfig) -> ReplayProvider:
        from tests.unit.test_agent_loop import replay

        return replay({"kind": "error", "error": "authentication"})

    _run(tmp_path, _config(tasks=[TASK], split=None, systems=["agent"]), providers=failing)
    grade = attrs(one(spans.get_finished_spans(), "patchpilot.eval.grade"))
    assert grade["patchpilot.grade.stage"] == "no_patch"
    assert grade["patchpilot.grade.resolved"] is False
    for unavailable in ("regression", "hidden_passed", "hidden_total", "duration_s"):
        assert f"patchpilot.grade.{unavailable}" not in grade


def test_infrastructure_error_marks_the_eval_run_span(
    spans: InMemorySpanExporter, tmp_path: Path
) -> None:
    def broken(llm: LLMConfig) -> ReplayProvider:
        raise RuntimeError("provider construction failed")

    _run(tmp_path, _config(tasks=[TASK], split=None, systems=["agent"]), providers=broken)
    run_span = one(spans.get_finished_spans(), "patchpilot.eval.run")
    assert run_span.status.status_code is StatusCode.ERROR
    assert attrs(run_span)["patchpilot.eval.outcome"] == "error"
    assert attrs(run_span)["error.type"] == "RuntimeError"


def test_interrupted_experiment_is_recorded(spans: InMemorySpanExporter, tmp_path: Path) -> None:
    providers = Providers()

    def interrupt(llm: LLMConfig) -> ReplayProvider:
        raise KeyboardInterrupt

    store = ResultStore(tmp_path / "r.sqlite3")
    runner = EvaluationRunner(_config(tasks=[TASK], split=None), store,
                              provider_factory=interrupt, runner_factory=local_runner_factory,
                              now=lambda: NOW)  # fmt: skip
    with pytest.raises(KeyboardInterrupt):
        runner.run()
    assert providers.made == []
    experiment = one(spans.get_finished_spans(), "patchpilot.eval.experiment")
    assert attrs(experiment)["patchpilot.eval.status"] == "interrupted"
    assert experiment.status.status_code is StatusCode.ERROR
