"""Review of a web job's patch: what the Agent Workspace shows, and the three actions.

Approve, reject and export call the existing fingerprint-checked gate
(`patchpilot.review.gate`) unchanged; nothing here relaxes it. Each action holds the
job's lock, so the job cannot be pruned while it runs, and the job is re-read under
the lock (it may have been pruned while the caller waited).

Export writes the approved patch to a NEW file in the configured exports directory,
under a name PatchPilot chooses: `patchpilot-<owner>-<repo>-<job12>-<sha12>.patch`,
with `-2`, `-3`, ... added when that name is taken. The browser never sends a path.
An existing file is never overwritten, and nothing is applied, committed or pushed.

The view contains the patch, its fingerprint (of exactly the bytes shown), the files
it touches, the review state and the structured summaries of the agent's test runs.
It never contains the model's reasoning text or tool-call arguments.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from patchpilot.agent.result import AgentResult, TestSummary
from patchpilot.domain import TerminationReason
from patchpilot.review import gate
from patchpilot.review.gate import ExportReport, ReviewState
from patchpilot.review.store import RESULT, ReviewDecision, ReviewError, RunStore, read_capped
from patchpilot.sandbox.patch import PatchPolicyError, patch_fingerprint, validate_patch
from patchpilot.web.jobs import JobError, JobStatus, JobStore

_MAX_RESULT_BYTES = 8 * 1024 * 1024
_MAX_EXPORT_ATTEMPTS = 100
_NAME_PART = re.compile(r"[^A-Za-z0-9_.-]")

Clock = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(UTC)


class JobReview(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    job_id: str
    owner: str
    name: str
    profile: str
    commit: str | None
    steps: int
    termination_reason: TerminationReason | None
    state: ReviewState
    patch: str
    # SHA-256 of exactly `patch`: what the reviewer approves or rejects.
    fingerprint: str
    files: list[str]
    # Set when the patch no longer passes validation (it can then not be approved).
    patch_problem: str | None
    tests: list[TestSummary]
    # True when the run record with the test summaries could not be read.
    tests_unavailable: bool


@contextmanager
def _locked_run(store: JobStore, job_id: str) -> Iterator[tuple[JobStatus, RunStore]]:
    """Hold the job's lock; yield its status and saved run (finished jobs with a patch)."""
    with ExitStack() as stack:
        try:
            stack.enter_context(store.job_lock(job_id))
        except FileNotFoundError as exc:
            raise JobError("Unknown job") from exc
        status = store.status(job_id)  # JobError("Unknown job") if pruned meanwhile
        if status.state != "finished" or status.run_id is None:
            raise JobError("This job has no patch to review")
        yield status, store.run_store(status)


def load_review(store: JobStore, job_id: str) -> JobReview:
    with _locked_run(store, job_id) as (status, run):
        request = store.request(job_id)
        patch = run.patch_text()
        state = gate.review_state(run)
        files: list[str] = []
        problem = None
        try:
            files = validate_patch(patch).paths
        except PatchPolicyError as exc:
            problem = str(exc)[:500]
        tests, unavailable = _test_summaries(run)
    return JobReview(
        job_id=job_id,
        owner=request.owner,
        name=request.name,
        profile=request.profile,
        commit=status.commit,
        steps=status.steps,
        termination_reason=status.termination_reason,
        state=state,
        patch=patch,
        fingerprint=patch_fingerprint(patch),
        files=files,
        patch_problem=problem,
        tests=tests,
        tests_unavailable=unavailable,
    )


def approve_job(
    store: JobStore,
    job_id: str,
    *,
    fingerprint: str,
    reviewer: str,
    note: str = "",
    now: Clock = _utc_now,
) -> ReviewDecision:
    with _locked_run(store, job_id) as (_status, run):
        return gate.approve(run, fingerprint=fingerprint, reviewer=reviewer, note=note, now=now)


def reject_job(
    store: JobStore,
    job_id: str,
    *,
    fingerprint: str,
    reviewer: str,
    reason: str,
    now: Clock = _utc_now,
) -> ReviewDecision:
    with _locked_run(store, job_id) as (_status, run):
        return gate.reject(run, fingerprint=fingerprint, reviewer=reviewer, reason=reason, now=now)


def export_job(
    store: JobStore, job_id: str, exports_dir: Path, *, now: Clock = _utc_now
) -> ExportReport:
    """Export the approved patch to a new file in EXPORTS_DIR (see the module doc)."""
    directory = prepare_exports_dir(exports_dir, store.root)
    with _locked_run(store, job_id) as (_status, run):
        request = store.request(job_id)
        sha = patch_fingerprint(run.patch_text())
        base = f"patchpilot-{_part(request.owner)}-{_part(request.name)}-{job_id[:12]}-{sha[:12]}"
        for attempt in range(1, _MAX_EXPORT_ATTEMPTS + 1):
            suffix = "" if attempt == 1 else f"-{attempt}"
            target = directory / f"{base}{suffix}.patch"
            if os.path.lexists(target):
                continue
            try:
                return gate.export_patch(run, target, now=now)
            except ReviewError:
                if os.path.lexists(target):
                    continue  # created by someone else meanwhile: never overwritten
                raise
    raise ReviewError(f"Too many exports named {base}*.patch in {directory}")


def prepare_exports_dir(exports_dir: Path, jobs_root: Path) -> Path:
    """Create EXPORTS_DIR (0700) if needed; refuse a symlink, a non-directory, or a
    location inside the jobs directory (or containing it)."""
    path = exports_dir.expanduser()
    if path.is_symlink():
        raise ReviewError(f"The exports directory must not be a symlink: {path}")
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = os.lstat(path)
    except OSError as exc:
        raise ReviewError(f"The exports directory cannot be created: {exc.strerror}") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise ReviewError(f"The exports path is not a directory: {path}")
    real = path.resolve(strict=True)
    jobs = jobs_root.resolve(strict=False)
    if real == jobs or real.is_relative_to(jobs) or jobs.is_relative_to(real):
        raise ReviewError("The exports directory must be outside the jobs directory")
    return real


def _test_summaries(run: RunStore) -> tuple[list[TestSummary], bool]:
    try:
        raw = read_capped(run.directory / RESULT, _MAX_RESULT_BYTES)
        result = AgentResult.model_validate_json(raw)
    except (ReviewError, ValidationError, ValueError):
        return [], True
    summaries = [
        call.test_summary
        for step in result.steps
        for call in step.tool_calls
        if call.test_summary is not None
    ]
    return summaries, False


def _part(value: str) -> str:
    cleaned = _NAME_PART.sub("_", value).lstrip(".")[:60]
    return cleaned or "_"
