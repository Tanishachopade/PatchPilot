"""Table rows and labels of the web UI: structured fields only, stalled-run detection."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from patchpilot.agent import result as ar
from patchpilot.agent.progress import ProgressEvent
from patchpilot.domain import TerminationReason
from patchpilot.sandbox import docker_runner as dr
from patchpilot.web import views
from patchpilot.web.jobs import JobRequest, JobStatus
from patchpilot.web.liveness import WorkerLiveness, WorkerRecord

T0 = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
JOB = "a" * 32


def status(state: str, **kw: object) -> JobStatus:
    return JobStatus.model_validate({"job_id": JOB, "state": state, "updated_at": T0, **kw})


def request() -> JobRequest:
    return JobRequest(
        job_id=JOB, repo_url="https://github.com/o/r", owner="o", name="r", issue="x",
        profile="p", submitted_at=T0, request_key="0" * 64,
    )  # fmt: skip


def alive(instance: str = "b" * 32) -> WorkerLiveness:
    record = WorkerRecord(
        instance_id=instance, pid=1, start_ticks=1, boot_id="x", started_at=T0, heartbeat_at=T0
    )
    return WorkerLiveness(state="running", reason="", record=record)


STOPPED = WorkerLiveness(state="stopped", reason="")


def test_job_rows_hold_structured_fields_only() -> None:
    rows = views.job_rows(
        [status("finished", steps=7, termination_reason=TerminationReason.PATCH_SUBMITTED)],
        {JOB: request()},
    )
    assert rows == [
        {
            "job": JOB[:12], "repository": "o/r", "profile": "p", "state": "Finished",
            "steps": 7, "result": "patch_submitted", "message": "",
            "updated": "2026-12-16 12:00:00 UTC",
        }
    ]  # fmt: skip


def test_an_unreadable_request_still_lists_the_job() -> None:
    rows = views.job_rows([status("queued")], {JOB: None})
    assert rows[0]["repository"] == "" and rows[0]["state"] == "Queued"


def test_event_rows_and_current_step() -> None:
    summary = ar.TestSummary(
        status=dr.TestStatus.FAILED, exit_code=1,
        counts=dr.TestCounts(total=3, passed=2, failed=1, errors=0, skipped=0),
        failing_tests=["t.py::test_a"], duration_s=1.234,
    )  # fmt: skip
    events = [
        ProgressEvent(kind="run_started"),
        ProgressEvent(kind="step_started", step=1),
        ProgressEvent(kind="tool_finished", step=1, tool="run_tests", status="ok",
                      test_summary=summary),
        ProgressEvent(kind="step_started", step=2),
    ]  # fmt: skip
    rows = views.event_rows(events)
    assert [r["event"] for r in rows] == [
        "Run started", "Step started", "Tool finished", "Step started",
    ]  # fmt: skip
    assert rows[2]["tool"] == "run_tests" and rows[2]["tests"] == "failed"
    assert views.current_step(events) == 2
    assert views.current_step([]) is None
    tests = views.results_rows([summary])
    assert tests[0]["failing tests"] == "t.py::test_a" and tests[0]["duration (s)"] == 1.23


def test_truncated_failing_tests_are_marked() -> None:
    summary = ar.TestSummary(
        status=dr.TestStatus.FAILED, exit_code=1, counts=None, failing_tests=["a"],
        failing_tests_truncated=True, duration_s=0.0,
    )  # fmt: skip
    assert views.results_rows([summary])[0]["failing tests"] == "a (more not listed)"


@pytest.mark.parametrize(
    ("state", "liveness", "expected"),
    [
        ("queued", STOPPED, True),  # nobody will pick it up
        ("queued", alive(), False),
        ("running", STOPPED, True),
        ("finished", STOPPED, False),
        ("cancelled", alive(), False),
    ],
)
def test_stalled_runs_are_detected(state: str, liveness: WorkerLiveness, expected: bool) -> None:
    assert views.stalled(status(state, worker_instance="b" * 32), liveness) is expected


def test_a_run_claimed_by_an_earlier_worker_is_stalled_even_if_a_worker_runs() -> None:
    claimed = status("running", worker_instance="c" * 32)
    assert views.stalled(claimed, alive("b" * 32)) is True
    assert views.stalled(claimed, alive("c" * 32)) is False


@pytest.mark.parametrize(
    ("state", "level"),
    [("running", "success"), ("stale", "error"), ("unknown", "error"), ("stopped", "warning")],
)
def test_worker_notices(state: str, level: str) -> None:
    liveness = (
        alive()
        if state == "running"
        else WorkerLiveness.model_validate({"state": state, "reason": ""})
    )
    assert views.worker_notice(liveness)[0] == level
