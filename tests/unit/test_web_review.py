"""The web review service: the view, approve/reject/export through the unchanged gate,
server-chosen export names, no overwrite, refusals passed through, and the export
racing a prune in another process."""

from __future__ import annotations

import multiprocessing
import os
import stat
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from patchpilot.review import gate
from patchpilot.review.gate import ExportReport
from patchpilot.review.store import ReviewDecision, ReviewError, RunStore
from patchpilot.sandbox import docker_runner as dr
from patchpilot.web.jobs import JobError
from patchpilot.web.review import (
    JobReview,
    approve_job,
    export_job,
    load_review,
    prepare_exports_dir,
    reject_job,
)
from tests import process_helpers
from tests.unit.test_web_worker import Harness, origin  # noqa: F401 - fixture

T0 = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


@pytest.fixture
def done(tmp_path: Path, origin: Path) -> tuple[Harness, str]:  # noqa: F811
    harness = Harness(tmp_path, origin)
    job_id = harness.submit()
    assert harness.worker.run_once()
    assert harness.store.status(job_id).state == "finished"
    return harness, job_id


@pytest.fixture
def exports(tmp_path: Path) -> Path:
    return tmp_path / "exports"


def approved(harness: Harness, job_id: str) -> str:
    fingerprint = load_review(harness.store, job_id).fingerprint
    approve_job(harness.store, job_id, fingerprint=fingerprint, reviewer="tester")
    return fingerprint


# -- the view ----------------------------------------------------------------------------


def test_the_view_shows_the_patch_files_state_and_test_summaries(
    done: tuple[Harness, str],
) -> None:
    harness, job_id = done
    view = load_review(harness.store, job_id)
    status = harness.store.status(job_id)
    run = harness.store.run_store(status)
    assert view.patch == run.patch_text()
    assert view.fingerprint == status.patch_sha256 == view.state.current_fingerprint
    assert view.files == ["calculator.py"] and view.patch_problem is None
    assert view.state.status == "pending"
    assert (view.owner, view.name, view.profile) == ("example", "sample", "replay-demo")
    assert [t.status for t in view.tests] == [dr.TestStatus.FAILED, dr.TestStatus.PASSED]
    assert view.tests[0].failing_tests == ["test_calculator.py::test_add"]
    assert view.tests_unavailable is False


def test_the_view_never_carries_model_reasoning_or_tool_arguments(
    done: tuple[Harness, str],
) -> None:
    harness, job_id = done
    assert set(JobReview.model_fields) == {
        "job_id", "owner", "name", "profile", "commit", "steps", "termination_reason",
        "state", "patch", "fingerprint", "files", "patch_problem", "tests",
        "tests_unavailable",
    }  # fmt: skip
    dumped = load_review(harness.store, job_id).model_dump_json()
    run = harness.store.run_store(harness.store.status(job_id))
    result = (run.directory / "result.json").read_text()
    assert '"rationale"' in result and '"arguments"' in result  # present in the record ...
    assert '"rationale"' not in dumped and '"arguments"' not in dumped  # ... never shown


def test_an_unreadable_run_record_hides_only_the_test_summaries(
    done: tuple[Harness, str],
) -> None:
    harness, job_id = done
    run = harness.store.run_store(harness.store.status(job_id))
    (run.directory / "result.json").chmod(0o600)
    (run.directory / "result.json").write_text("{broken")
    view = load_review(harness.store, job_id)
    assert (view.tests, view.tests_unavailable) == ([], True)
    assert view.files == ["calculator.py"]


def test_jobs_without_a_patch_have_nothing_to_review(tmp_path: Path, origin: Path) -> None:  # noqa: F811
    harness = Harness(tmp_path, origin)
    queued = harness.submit()
    with pytest.raises(JobError, match="no patch"):
        load_review(harness.store, queued)
    short = harness.submit(profile="replay-short")
    harness.store.request_cancel(queued, datetime.now(UTC))
    harness.worker.run_once()
    assert harness.store.status(short).state == "finished"
    with pytest.raises(JobError, match="no patch"):
        load_review(harness.store, short)
    with pytest.raises(JobError, match="Unknown job"):
        load_review(harness.store, "0" * 32)
    with pytest.raises(JobError, match="Invalid job id"):
        load_review(harness.store, "../x")


# -- approve and reject go through the gate ----------------------------------------------


def test_approve_needs_the_exact_fingerprint(done: tuple[Harness, str]) -> None:
    harness, job_id = done
    with pytest.raises(ReviewError, match="fingerprint does not match"):
        approve_job(harness.store, job_id, fingerprint="0" * 64, reviewer="tester")
    fingerprint = approved(harness, job_id)
    view = load_review(harness.store, job_id)
    assert view.state.status == "approved"
    assert view.state.latest is not None and view.state.latest.patch_sha256 == fingerprint


def test_reject_needs_a_reason_and_blocks_export(done: tuple[Harness, str], exports: Path) -> None:
    harness, job_id = done
    fingerprint = load_review(harness.store, job_id).fingerprint
    with pytest.raises(ReviewError, match="needs a reason"):
        reject_job(harness.store, job_id, fingerprint=fingerprint, reviewer="t", reason=" ")
    reject_job(harness.store, job_id, fingerprint=fingerprint, reviewer="t", reason="wrong fix")
    assert load_review(harness.store, job_id).state.status == "rejected"
    with pytest.raises(ReviewError, match="rejected"):
        export_job(harness.store, job_id, exports)
    assert not any(exports.iterdir())


def test_an_invalid_reviewer_name_is_refused(done: tuple[Harness, str]) -> None:
    harness, job_id = done
    fingerprint = load_review(harness.store, job_id).fingerprint
    with pytest.raises(ValueError):
        approve_job(harness.store, job_id, fingerprint=fingerprint, reviewer="a\x1bb")


# -- export ------------------------------------------------------------------------------


def test_export_writes_a_new_file_with_a_server_chosen_name(
    done: tuple[Harness, str], exports: Path
) -> None:
    harness, job_id = done
    fingerprint = approved(harness, job_id)
    report = export_job(harness.store, job_id, exports)
    target = Path(report.path)
    assert target.parent == exports.resolve()
    assert target.name == f"patchpilot-example-sample-{job_id[:12]}-{fingerprint[:12]}.patch"
    patch = load_review(harness.store, job_id).patch
    assert target.read_bytes() == patch.encode("utf-8")
    assert report.fingerprint == fingerprint and report.files == ["calculator.py"]
    assert stat.S_IMODE(exports.stat().st_mode) == 0o700
    view = load_review(harness.store, job_id)
    assert view.state.exports == 1
    # Exporting changed nothing in the snapshot (the original copy of the repository).
    snapshot = harness.store.job_dir(job_id) / "snapshot"
    assert "return a - b" in (snapshot / "calculator.py").read_text()


def test_a_second_export_never_overwrites_the_first(
    done: tuple[Harness, str], exports: Path
) -> None:
    harness, job_id = done
    approved(harness, job_id)
    first = Path(export_job(harness.store, job_id, exports).path)
    second = Path(export_job(harness.store, job_id, exports).path)
    assert second.name == first.name.replace(".patch", "-2.patch")
    assert first.read_text() == second.read_text()


def test_an_existing_file_or_symlink_with_the_name_is_left_alone(
    done: tuple[Harness, str], exports: Path, tmp_path: Path
) -> None:
    harness, job_id = done
    fingerprint = approved(harness, job_id)
    exports.mkdir()
    base = f"patchpilot-example-sample-{job_id[:12]}-{fingerprint[:12]}"
    (exports / f"{base}.patch").write_text("mine")
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    (exports / f"{base}-2.patch").symlink_to(victim)
    report = export_job(harness.store, job_id, exports)
    assert Path(report.path).name == f"{base}-3.patch"
    assert (exports / f"{base}.patch").read_text() == "mine"
    assert victim.read_text() == "keep"


def test_a_name_taken_during_the_export_moves_to_the_next_suffix(
    done: tuple[Harness, str], exports: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another program creates the chosen file between the existence check and the
    gate's exclusive create: the gate refuses, and the next name is used."""
    harness, job_id = done
    approved(harness, job_id)
    real_export = gate.export_patch
    raced: list[Path] = []

    def racing(run: RunStore, out: Path, **kw: Any) -> ExportReport:
        if not raced:
            out.write_text("someone else")
            raced.append(out)
        return real_export(run, out, **kw)

    monkeypatch.setattr(gate, "export_patch", racing)
    report = export_job(harness.store, job_id, exports)
    assert raced[0].read_text() == "someone else"
    assert Path(report.path).name.endswith("-2.patch")


@pytest.mark.parametrize("decision", ["none", "stale", "modified"])
def test_export_refusals_of_the_gate_are_passed_through(
    done: tuple[Harness, str], exports: Path, decision: str
) -> None:
    harness, job_id = done
    run = harness.store.run_store(harness.store.status(job_id))
    if decision == "stale":
        run.append_decision(
            ReviewDecision(action="approved", patch_sha256="0" * 64, reviewer="x", at=T0)
        )
        expected = "different patch"
    elif decision == "modified":
        approved(harness, job_id)
        patch = run.directory / "patch.diff"
        patch.chmod(0o600)
        patch.write_text(patch.read_text() + "+tampered\n")
        expected = "no longer matches"
    else:
        expected = "not been approved"
    with pytest.raises(ReviewError, match=expected):
        export_job(harness.store, job_id, exports)
    assert not any(exports.iterdir())


def test_a_modified_patch_cannot_be_approved(done: tuple[Harness, str]) -> None:
    harness, job_id = done
    run = harness.store.run_store(harness.store.status(job_id))
    patch = run.directory / "patch.diff"
    patch.chmod(0o600)
    patch.write_text(patch.read_text() + "+tampered\n")
    view = load_review(harness.store, job_id)
    assert view.state.status == "modified"
    with pytest.raises(ReviewError, match="no longer matches"):
        approve_job(harness.store, job_id, fingerprint=view.fingerprint, reviewer="t")


def test_the_exports_directory_must_be_safe(tmp_path: Path) -> None:
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    with pytest.raises(ReviewError, match="symlink"):
        prepare_exports_dir(tmp_path / "link", jobs)
    (tmp_path / "file").write_text("x")
    with pytest.raises(ReviewError):
        prepare_exports_dir(tmp_path / "file", jobs)
    for inside in (jobs, jobs / "exports", tmp_path):
        with pytest.raises(ReviewError, match="outside the jobs directory"):
            prepare_exports_dir(inside, jobs)
    created = prepare_exports_dir(tmp_path / "out" / "patches", jobs)
    assert created.is_dir() and stat.S_IMODE(created.stat().st_mode) == 0o700


# -- retention interplay -----------------------------------------------------------------


def test_an_approved_patch_is_kept_until_it_is_exported(
    done: tuple[Harness, str], exports: Path
) -> None:
    harness, job_id = done
    approved(harness, job_id)
    later = datetime.now(UTC) + timedelta(days=365)
    assert harness.store.prune(later, retention_days=7, max_total_bytes=1) == []
    export_job(harness.store, job_id, exports)
    assert harness.store.prune(later, retention_days=7, max_total_bytes=1) == [job_id]
    with pytest.raises(JobError, match="Unknown job"):
        load_review(harness.store, job_id)


def test_an_export_racing_a_prune_in_another_process_is_never_cut_short(
    done: tuple[Harness, str], exports: Path
) -> None:
    """A second process prunes as hard as it can (far past retention, a 1-byte limit)
    while this one exports. The approved, unexported job is protected, and the export
    holds the job lock, so the export always completes; only after the export is
    recorded may the job be pruned.

    The pruner runs `tests.process_helpers` (a light module, so it starts quickly even
    on a slow filesystem), signals when it is running, and reports its result or its
    traceback; the export starts only after it has already tried to prune the job."""
    harness, job_id = done
    approved(harness, job_id)
    ctx = multiprocessing.get_context("spawn")
    out = ctx.Queue()
    ready = ctx.Event()
    attempts = ctx.Value("i", 0)
    pruner = ctx.Process(
        target=process_helpers.prune_until_removed,
        args=(str(harness.store.root), job_id, 60.0, attempts, ready, out),
    )
    recorded: list[datetime] = []

    def clock() -> datetime:  # the time stamped on the "exported" decision
        recorded.append(datetime.now(UTC))
        return recorded[-1]

    pruner.start()
    try:
        process_helpers.wait_until_ready(ready, pruner, timeout_s=60)
        # The pruner is now pruning concurrently. Let it try several times first:
        # the approved, unexported job must survive every attempt.
        deadline = time.monotonic() + 30
        while attempts.value < 3:
            if not pruner.is_alive():
                early = process_helpers.collect(out, pruner, timeout_s=5)
                raise AssertionError(f"the pruner finished before the export started: {early}")
            assert time.monotonic() < deadline, "the pruner made no progress"
            time.sleep(0.01)
        assert job_id in harness.store.job_ids()
        assert load_review(harness.store, job_id).state.status == "approved"

        report = export_job(harness.store, job_id, exports, now=clock)
        assert Path(report.path).read_text() == report_patch(report.path)
        result = process_helpers.collect(out, pruner, timeout_s=60)
    finally:
        pruner.join(10)
        if pruner.is_alive():
            pruner.kill()
            pruner.join()
    assert pruner.exitcode == 0
    assert result["removed"] == [job_id]  # pruned, but only after the export was recorded
    assert len(recorded) == 1
    assert datetime.fromisoformat(result["removed_at"]) >= recorded[0]
    assert job_id not in harness.store.job_ids()
    assert os.listdir(exports) == [Path(report.path).name]


def report_patch(path: str) -> str:
    text = Path(path).read_text()
    assert text.startswith("diff --git a/calculator.py b/calculator.py")
    return text
