"""Dashboard data layer: read-only access, allow-listed fields, unavailable-is-not-zero.

The databases here are real result databases produced by a real (replay-provider,
host-pytest) evaluation run, so the dashboard is tested against exactly what
`patchpilot eval run` writes.
"""

from __future__ import annotations

import dataclasses
import hashlib
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from patchpilot.dashboard.data import EvaluationData, safe_text, saved_runs
from patchpilot.evaluation.metrics import aggregate
from patchpilot.evaluation.store import ResultStore, StoreError
from patchpilot.review.store import ReviewDecision, RunStore
from patchpilot.sandbox import docker_runner as dr
from patchpilot.sandbox.workspace import Workspace
from tests.helpers import FakeTestRunner, fake_result, make_context
from tests.unit.test_eval_experiment import _config, _run
from tests.unit.test_tracing_agent import _successful_run

TASK = "syn-intervals-merge-003"
MARKER = "SENSITIVE-MARKER-7f3a"


@pytest.fixture
def db(tmp_path: Path) -> tuple[Path, str]:
    store, experiment_id = _run(tmp_path, _config(tasks=[TASK], split=None))
    store.close()
    return tmp_path / "results.sqlite3", experiment_id


def _fingerprint(directory: Path) -> dict[str, tuple[str, int]]:
    """Name -> (sha256, mtime_ns) of every file in `directory`."""
    return {
        p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
        for p in sorted(directory.iterdir())
        if p.is_file()
    }


def _everything(data: EvaluationData, experiment_id: str) -> str:
    """Every value the dashboard can obtain, as text."""
    parts = [repr(data.experiments()), repr(data.runs(experiment_id))]
    parts += [g.model_dump_json() for g in data.groups(experiment_id)]
    parts += [g.model_dump_json() for g in data.overall()]
    return "\n".join(parts)


# -- read-only --------------------------------------------------------------------------


def test_a_missing_database_is_never_created(tmp_path: Path) -> None:
    missing = tmp_path / "nowhere" / "results.sqlite3"
    with pytest.raises(StoreError, match="No result database"):
        EvaluationData.open(missing)
    assert not missing.exists()
    assert not missing.parent.exists()  # not even the directory


def test_reading_everything_leaves_the_database_byte_identical(db: tuple[Path, str]) -> None:
    path, experiment_id = db
    before = _fingerprint(path.parent)
    with EvaluationData.open(path) as data:
        _everything(data, experiment_id)
    assert _fingerprint(path.parent) == before  # no new journal/WAL files, no changes


def test_the_connection_refuses_writes(db: tuple[Path, str]) -> None:
    path, _ = db
    store = ResultStore.open_read_only(path)
    try:
        for statement in (
            "DELETE FROM runs",
            "UPDATE experiments SET name = 'x'",
            "CREATE TABLE t (x INTEGER)",
        ):
            with pytest.raises(sqlite3.OperationalError):
                store._conn.execute(statement)
    finally:
        store.close()


def test_a_read_only_file_can_still_be_viewed(db: tuple[Path, str]) -> None:
    path, experiment_id = db
    os.chmod(path, 0o444)
    try:
        with EvaluationData.open(path) as data:
            assert data.runs(experiment_id)
    finally:
        os.chmod(path, 0o644)


@pytest.mark.parametrize("kind", ["not_sqlite", "other_sqlite", "future_schema"])
def test_foreign_or_unsupported_files_are_refused_unchanged(tmp_path: Path, kind: str) -> None:
    path = tmp_path / "x.sqlite3"
    if kind == "not_sqlite":
        path.write_bytes(b"this is not a database\n" * 10)
    else:
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE notes (text TEXT)")
        if kind == "future_schema":
            conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
            conn.execute("INSERT INTO schema_version VALUES (99)")
        conn.commit()
        conn.close()
    before = _fingerprint(tmp_path)
    with pytest.raises(StoreError):
        EvaluationData.open(path)
    assert _fingerprint(tmp_path) == before


# -- allow-list: sensitive columns never reach a view -------------------------------------


def test_sensitive_columns_never_reach_the_dashboard(db: tuple[Path, str]) -> None:
    path, experiment_id = db
    conn = sqlite3.connect(path)
    conn.execute(
        "UPDATE runs SET patch = ?, trajectory_json = ?, grade_json = ?, "
        "termination_detail = ?, error = ?, run_config_json = ?",
        (f"+{MARKER}", f'{{"x": "{MARKER}"}}', f'{{"y": "{MARKER}"}}', MARKER, MARKER,
         f'{{"z": "/home/{MARKER}"}}'),
    )  # fmt: skip
    conn.execute("UPDATE failure_observations SET evidence = ?", (f"hidden test {MARKER}",))
    conn.execute(
        "UPDATE experiments SET config_json = json_set(config_json, '$.experiment.dataset', ?)",
        (f"/secret/{MARKER}",),
    )
    conn.commit()
    conn.close()
    with EvaluationData.open(path) as data:
        text = _everything(data, experiment_id)
        runs = data.runs(experiment_id)
    assert MARKER not in text
    assert runs and all(r.failure_categories is not None for r in runs)
    fields = {f.name for f in dataclasses.fields(runs[0])}
    for forbidden in ("patch", "trajectory_json", "grade_json", "termination_detail",
                      "error", "run_config_json", "evidence"):  # fmt: skip
        assert forbidden not in fields


def test_unexpected_text_in_a_shown_column_is_suppressed(db: tuple[Path, str]) -> None:
    path, experiment_id = db
    conn = sqlite3.connect(path)
    conn.execute("UPDATE runs SET model = ?, task_id = ?", ("<script>x</script>", "a b/c"))
    conn.commit()
    conn.close()
    with EvaluationData.open(path) as data:
        runs = data.runs(experiment_id)
    assert {r.model for r in runs} == {None}
    assert {r.task_id for r in runs} == {None}


SAFE_TEXT_CASES = [
    ("claude-opus-5-5", "claude-opus-5-5"),
    ("2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
    ("has space", None),
    ("../etc", None),
    ("", None),
    (None, None),
    (5, None),
]


@pytest.mark.parametrize(("value", "shown"), SAFE_TEXT_CASES)
def test_safe_text(value: object, shown: str | None) -> None:
    assert safe_text(value) == shown


# -- the numbers are the evaluation package's own ------------------------------------------


def test_groups_are_exactly_the_eval_report_aggregation(db: tuple[Path, str]) -> None:
    path, experiment_id = db
    store = ResultStore.open_read_only(path)
    expected = aggregate(store.summaries(experiment_id))
    store.close()
    with EvaluationData.open(path) as data:
        assert data.groups(experiment_id) == expected
        overall = data.overall()
    # One experiment, one variant: the overall view is the same per system.
    assert [(g.system, g.runs, g.resolved) for g in overall] == [
        (g.system, g.runs, g.resolved) for g in expected
    ]


def test_overall_never_pools_baseline_and_agent(tmp_path: Path) -> None:
    store, _ = _run(tmp_path, _config(tasks=[TASK], split=None, repeats=2))
    store.close()
    with EvaluationData.open(tmp_path / "results.sqlite3") as data:
        overall = data.overall()
    assert sorted(g.system for g in overall) == ["agent", "baseline"]
    assert all(g.runs == 2 for g in overall)


def test_unavailable_metrics_stay_unavailable(db: tuple[Path, str]) -> None:
    path, experiment_id = db
    conn = sqlite3.connect(path)
    conn.execute(
        "UPDATE runs SET input_tokens = NULL, output_tokens = NULL, total_tokens = NULL, "
        "cost_usd = NULL, mean_llm_latency_s = NULL"
    )
    conn.commit()
    conn.close()
    with EvaluationData.open(path) as data:
        runs = data.runs(experiment_id)
        groups = data.groups(experiment_id)
    for run in runs:
        assert run.total_tokens is None and run.cost_usd is None  # not 0
    for group in groups:
        assert group.total_tokens.n == 0 and group.total_tokens.mean is None
        assert group.cost_usd.n == 0 and group.cost_usd.mean is None


def test_incomplete_and_errored_runs_are_counted_not_scored(db: tuple[Path, str]) -> None:
    path, experiment_id = db
    conn = sqlite3.connect(path)
    run_ids = [r[0] for r in conn.execute("SELECT run_id FROM runs ORDER BY system")]
    conn.execute(
        "UPDATE runs SET status = 'running', resolved = NULL, finished_at = NULL WHERE run_id = ?",
        (run_ids[0],),
    )
    conn.commit()
    conn.close()
    with EvaluationData.open(path) as data:
        runs = {r.run_id: r for r in data.runs(experiment_id)}
        groups = {g.system: g for g in data.groups(experiment_id)}
    assert runs[run_ids[0]].status == "running"
    assert runs[run_ids[0]].resolved is None
    agent_or_baseline = groups[runs[run_ids[0]].system or ""]
    assert agent_or_baseline.incomplete == 1
    assert agent_or_baseline.resolved.denominator == 0  # no rate from an unfinished run


def test_experiment_view_lists_variants_without_paths(tmp_path: Path) -> None:
    from patchpilot.evaluation.experiment import Variant

    variants = [Variant(name="base"), Variant(name="no-search", disabled_tools=["search_code"]),
                Variant(name="retries-0", max_test_runs=0)]  # fmt: skip
    store, experiment_id = _run(
        tmp_path, _config(tasks=[TASK], split=None, systems=["agent"], variants=variants)
    )
    store.close()
    with EvaluationData.open(tmp_path / "results.sqlite3") as data:
        (experiment,) = data.experiments()
        groups = data.groups(experiment_id)
    assert experiment.experiment_id == experiment_id
    assert experiment.task_count == 1
    assert [(v.name, v.factor, v.setting) for v in experiment.variants] == [
        ("base", None, None),
        ("no-search", "disabled_tools", "search_code"),
        ("retries-0", "max_test_runs", "0"),
    ]
    assert "evaluation_data" not in repr(experiment)  # the dataset path is not shown
    assert sorted(g.variant for g in groups) == ["base", "no-search", "retries-0"]


def test_eval_run_trace_links(db: tuple[Path, str]) -> None:
    path, experiment_id = db
    with EvaluationData.open(path) as data:
        run = data.runs(experiment_id)[0]
    assert run.trace_link(None, "patchpilot") is None  # no Jaeger configured: no link
    link = run.trace_link("http://localhost:16686", "patchpilot")
    assert link is not None and link.startswith("http://localhost:16686/search?")
    assert run.run_id in link
    assert run.trace_link("javascript:alert(1)", "patchpilot") is None


# -- standalone saved runs -----------------------------------------------------------------


def _save_run(source_repo: Path, runs_dir: Path) -> str:
    ws = Workspace.create(source_repo)
    try:
        runner = FakeTestRunner(default=fake_result(dr.TestStatus.PASSED))
        result = _successful_run(make_context(ws, runner))
    finally:
        ws.cleanup()
    RunStore.save(runs_dir, result, source_repo, datetime.now(UTC))
    return result.run_id


def test_saved_runs_are_listed_with_review_status(source_repo: Path, tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    first = _save_run(source_repo, runs_dir)
    second = _save_run(source_repo, runs_dir)
    store = RunStore(runs_dir / first)
    store.append_decision(
        ReviewDecision(
            action="approved",
            patch_sha256=store.manifest().patch_sha256,
            reviewer=f"Reviewer {MARKER}",
            note=f"looks fine {MARKER}",
            at=datetime.now(UTC),
        )
    )
    (runs_dir / "garbage").mkdir()  # an unreadable run directory
    before = {p: _fingerprint(p) for p in runs_dir.iterdir()}
    views, unreadable = saved_runs(runs_dir)
    assert {p: _fingerprint(p) for p in runs_dir.iterdir()} == before  # nothing written
    assert unreadable == 1
    by_id = {v.run_id: v for v in views}
    assert set(by_id) == {first, second}
    assert by_id[first].review_status == "approved"
    assert by_id[second].review_status == "pending"
    view = by_id[first]
    assert view.termination_reason == "patch_submitted"
    assert view.outcome == "not_evaluated"
    assert view.input_tokens is not None  # every replay step reported usage
    text = repr(views)
    assert MARKER not in text
    assert str(source_repo) not in text  # the source repository path is not shown
    link = view.trace_link("http://localhost:16686", "patchpilot")
    assert link is not None and first in link and "patchpilot.run_id" in link


def test_saved_runs_skip_symlinks_and_handle_a_missing_directory(tmp_path: Path) -> None:
    assert saved_runs(tmp_path / "absent") == ([], 0)
    assert not (tmp_path / "absent").exists()
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (runs_dir / ("a" * 32)).symlink_to(outside, target_is_directory=True)
    assert saved_runs(runs_dir) == ([], 0)


def test_usage_totals_are_unavailable_when_a_call_did_not_report(
    source_repo: Path, tmp_path: Path
) -> None:
    from tests.unit.test_agent_loop import FIX, replay, run, step, tool

    ws = Workspace.create(source_repo)
    try:
        provider = replay(
            step(tool("apply_edit", **FIX), usage=None),
            step(tool("submit_patch", summary="s")),
        )
        result = run(
            provider, make_context(ws, FakeTestRunner(default=fake_result(dr.TestStatus.PASSED)))
        )
    finally:
        ws.cleanup()
    RunStore.save(tmp_path / "runs", result, source_repo, datetime.now(UTC))
    (view,) = saved_runs(tmp_path / "runs")[0]
    assert view.input_tokens is None and view.output_tokens is None  # not a partial sum
