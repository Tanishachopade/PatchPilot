"""Plain data for the web UI's tables and labels (no Streamlit here, so it is easy to
test). Every value is a fixed PatchPilot string, a number, a validated identifier,
or untrusted text that the UI shows only inside tables or code blocks (plain text,
never Markdown or HTML).

Only structured fields are exposed: no model reasoning text and no tool-call
arguments (decision D2).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any

from patchpilot.agent.progress import ProgressEvent
from patchpilot.agent.result import TestSummary
from patchpilot.review.gate import ReviewState
from patchpilot.web.jobs import JobRequest, JobStatus
from patchpilot.web.liveness import WorkerLiveness

STATE_LABELS = {
    "queued": "Queued",
    "preparing": "Preparing (cloning)",
    "running": "Running",
    "finished": "Finished",
    "failed": "Failed",
    "cancelled": "Cancelled",
}
REVIEW_LABELS = {
    "pending": "Waiting for review",
    "approved": "Approved (not applied; export writes a new file)",
    "rejected": "Rejected",
    "stale": "The latest decision is for a different patch: review again",
    "modified": "The patch file changed after the run: it cannot be approved or exported",
}
_EVENT_LABELS = {
    "run_started": "Run started",
    "step_started": "Step started",
    "tool_finished": "Tool finished",
    "run_finished": "Run finished",
}


def fmt_time(moment: datetime | None) -> str:
    if moment is None:
        return ""
    return moment.strftime("%Y-%m-%d %H:%M:%S UTC")


def short(job_id: str) -> str:
    return job_id[:12]


def job_label(status: JobStatus, request: JobRequest | None) -> str:
    repo = f"{request.owner}/{request.name}" if request else "unknown repository"
    return f"{short(status.job_id)} · {repo} · {STATE_LABELS[status.state]}"


def job_rows(
    statuses: Sequence[JobStatus], requests: dict[str, JobRequest | None]
) -> list[dict[str, Any]]:
    rows = []
    for status in statuses:
        request = requests.get(status.job_id)
        rows.append(
            {
                "job": short(status.job_id),
                "repository": f"{request.owner}/{request.name}" if request else "",
                "profile": request.profile if request else "",
                "state": STATE_LABELS[status.state],
                "steps": status.steps,
                "result": status.termination_reason.value if status.termination_reason else "",
                "message": status.message,
                "updated": fmt_time(status.updated_at),
            }
        )
    return rows


def summary_rows(status: JobStatus, request: JobRequest) -> list[dict[str, str]]:
    rows = [
        ("Job", status.job_id),
        ("Repository", f"{request.owner}/{request.name}"),
        ("URL", request.repo_url),
        ("Model profile", request.profile),
        ("State", STATE_LABELS[status.state]),
        ("Steps", str(status.steps)),
        ("Commit", status.commit or ""),
        ("Termination", status.termination_reason.value if status.termination_reason else ""),
        ("Error code", status.error_code or ""),
        ("Message", status.message),
        ("Submitted", fmt_time(request.submitted_at)),
        ("Updated", fmt_time(status.updated_at)),
    ]
    return [{"field": k, "value": v} for k, v in rows]


def event_rows(events: Iterable[ProgressEvent]) -> list[dict[str, Any]]:
    rows = []
    for number, event in enumerate(events, start=1):
        rows.append(
            {
                "#": number,
                "event": _EVENT_LABELS[event.kind],
                "step": event.step if event.step is not None else "",
                "tool": event.tool or "",
                "status": event.status or "",
                "error code": event.error_code or "",
                "tests": event.test_summary.status.value if event.test_summary else "",
                "termination": event.termination_reason.value if event.termination_reason else "",
            }
        )
    return rows


def results_rows(summaries: Iterable[TestSummary]) -> list[dict[str, Any]]:
    rows = []
    for number, summary in enumerate(summaries, start=1):
        counts = summary.counts
        failing = ", ".join(summary.failing_tests)
        if summary.failing_tests_truncated:
            failing += " (more not listed)"
        rows.append(
            {
                "run": number,
                "status": summary.status.value,
                "passed": counts.passed if counts else "",
                "failed": counts.failed if counts else "",
                "errors": counts.errors if counts else "",
                "skipped": counts.skipped if counts else "",
                "failing tests": failing,
                "duration (s)": round(summary.duration_s, 2),
            }
        )
    return rows


def current_step(events: Sequence[ProgressEvent]) -> int | None:
    steps = [e.step for e in events if e.step is not None]
    return max(steps) if steps else None


def decision_rows(state: ReviewState) -> list[dict[str, str]]:
    latest = state.latest
    if latest is None:
        return []
    return [
        {
            "latest decision": latest.action,
            "reviewer": latest.reviewer,
            "at": fmt_time(latest.at),
            "note": latest.note,
            "exports": str(state.exports),
        }
    ]


def worker_notice(liveness: WorkerLiveness) -> tuple[str, str]:
    """(level, fixed text) for the worker status: level is success, warning or error."""
    if liveness.state == "running":
        return "success", "Worker: running"
    if liveness.state == "stale":
        return "error", "Worker: not responding (no heartbeat). Restart it."
    if liveness.state == "unknown":
        return "error", "Worker: status unreadable. Restart it."
    return "warning", "Worker: not running. Queued runs start once it is started."


def stalled(status: JobStatus, liveness: WorkerLiveness) -> bool:
    """An active job that no running worker is working on (or will pick up)."""
    if not status.active or liveness.state != "running":
        return status.active
    if status.state == "queued" or liveness.record is None:
        return False
    return status.worker_instance not in (None, liveness.record.instance_id)
