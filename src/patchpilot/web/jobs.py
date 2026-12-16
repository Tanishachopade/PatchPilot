"""File-based job queue shared by the web UI process and the worker process (W3).

Layout below the jobs root (every directory 0700, created by PatchPilot):

    queue/<ns>-<job_id>        empty claim token; the oldest token is the next job
    jobs/<job_id>/request.json what was asked (written once, O_EXCL)
    jobs/<job_id>/status.json  current state (replaced atomically, under a per-job lock)
    jobs/<job_id>/events.jsonl structured progress events (append only, capped)
    jobs/<job_id>/cancel       present once cancellation was requested
    jobs/<job_id>/snapshot/    the cloned repository (source_repo for review export)
    jobs/<job_id>/result.json  the full run record, for runs that submitted no patch
    jobs/<job_id>/run/<run_id> RunStore directory, for runs that submitted a patch
    tmp/                       the worker's temporary files (working copies)
    worker.lock                held by the one running worker

Guarantees, and how they are kept:
  * a job runs at most once: the worker claims it by unlinking its queue token, and
    only one unlink of a file can succeed;
  * duplicate submissions (same repository, issue and profile while an earlier job is
    still queued or running) return the earlier job instead of starting another;
    the check and the creation happen under one lock, so two clicks cannot race;
  * the queue is bounded (`max_active_jobs`);
  * a job whose worker died is detected (dead PID or stale heartbeat) and marked
    failed, never left "running" forever;
  * cancellation: a queued job is removed from the queue at once; a running job
    stops at its next step or tool call;
  * storage: finished jobs are pruned by age (counted from their last update or
    review decision, whichever is later) and by total size. Never pruned: active
    jobs, jobs a review action is using (their lock is held), and approved patches
    that have not been exported yet (nor runs whose review records cannot be read).
    When the limit is reached and nothing can be pruned, new submissions are
    refused with a clear storage-limit error.

The UI process only submits, cancels and reads (and, through `web.review`, records
review decisions and exports). It never runs anything.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import time
import uuid
from collections.abc import Callable, Collection, Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from patchpilot.agent.progress import ProgressEvent
from patchpilot.domain import TerminationReason
from patchpilot.review.gate import review_state
from patchpilot.review.store import ReviewDecision, ReviewError, RunStore
from patchpilot.web.github import parse_github_url

JOB_ID = re.compile(r"[0-9a-f]{32}")
RUN_ID = re.compile(r"[0-9a-f]{32}")
PROFILE_NAME = r"[a-z0-9][a-z0-9-]{0,39}"
MAX_ISSUE_CHARS = 50_000  # AgentTask.issue's limit (a test keeps the two equal)
MAX_EVENTS = 2000
_MAX_JSON_BYTES = 1_000_000

JobState = Literal["queued", "preparing", "running", "finished", "failed", "cancelled"]
ACTIVE_STATES: frozenset[str] = frozenset({"queued", "preparing", "running"})
JobErrorCode = Literal[
    "clone_failed",
    "setup_failed",
    "worker_lost",
    "storage_limit",
    "internal_error",
]


class JobError(Exception):
    """A queue operation was refused (bad input, unknown job, full queue)."""


class QueueFullError(JobError):
    pass


class StorageLimitError(JobError):
    """Job storage is full (or the disk is nearly full); nothing new is accepted."""


class JobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    job_id: str = Field(pattern=JOB_ID.pattern)
    repo_url: str = Field(max_length=200)
    owner: str
    name: str
    issue: str = Field(min_length=1, max_length=MAX_ISSUE_CHARS)
    profile: str = Field(pattern=f"^{PROFILE_NAME}$")
    submitted_at: datetime
    request_key: str = Field(pattern=r"^[0-9a-f]{64}$")


class JobStatus(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    job_id: str = Field(pattern=JOB_ID.pattern)
    state: JobState
    updated_at: datetime
    heartbeat_at: datetime | None = None
    worker_pid: int | None = None
    # The claiming worker's instance id (see web.liveness): a PID can be reused, an
    # instance id cannot.
    worker_instance: str | None = Field(default=None, pattern=JOB_ID.pattern)
    steps: int = 0
    commit: str | None = None
    termination_reason: TerminationReason | None = None
    patch_sha256: str | None = None
    run_id: str | None = None
    error_code: JobErrorCode | None = None
    # Short, written by PatchPilot (never model output or repository content).
    message: str = Field(default="", max_length=500)
    events_truncated: bool = False

    @property
    def active(self) -> bool:
        return self.state in ACTIVE_STATES


class SubmitResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    job_id: str
    duplicate: bool


def request_key(owner: str, name: str, issue: str, profile: str) -> str:
    """Same repository (case-insensitive, as on GitHub), same issue text, same profile."""
    payload = json.dumps([owner.lower(), name.lower(), issue.strip(), profile])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    return True


def _disk_free(path: Path) -> int:
    return shutil.disk_usage(path).free


class JobStore:
    def __init__(
        self,
        root: Path,
        *,
        max_active_jobs: int = 5,
        max_total_bytes: int | None = None,
        min_free_bytes: int = 0,
        free_bytes: Callable[[Path], int] = _disk_free,
    ) -> None:
        if root.is_symlink():
            raise JobError(f"Jobs directory must not be a symlink: {root}")
        self.root = root
        self.max_active_jobs = max_active_jobs
        # Checked when a job is submitted (None: no limit at submission).
        self.max_total_bytes = max_total_bytes
        self.min_free_bytes = min_free_bytes
        self._free_bytes = free_bytes
        for directory in (root, root / "queue", root / "jobs", root / "tmp"):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            if directory.is_symlink() or not directory.is_dir():
                raise JobError(f"Not a directory: {directory}")
        root.chmod(0o700)

    # -- paths ------------------------------------------------------------------------

    def job_dir(self, job_id: str) -> Path:
        if not JOB_ID.fullmatch(job_id):
            raise JobError("Invalid job id")
        return self.root / "jobs" / job_id

    @property
    def tmp_dir(self) -> Path:
        return self.root / "tmp"

    # -- locks ------------------------------------------------------------------------

    @contextmanager
    def _lock(self, path: Path) -> Iterator[None]:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)  # releases the lock

    def _job_lock(self, job_id: str) -> AbstractContextManager[None]:
        return self._lock(self.job_dir(job_id) / ".lock")

    def job_lock(self, job_id: str) -> AbstractContextManager[None]:
        """The per-job lock, for review actions. While it is held the job is never
        pruned. Entering it raises FileNotFoundError if the job no longer exists; re-read
        the job after taking it: it may have been pruned while the caller waited."""
        return self._job_lock(job_id)

    @contextmanager
    def _try_job_lock(self, job_id: str) -> Iterator[bool]:
        """Take the job's lock without waiting; yields False if it is held."""
        try:
            fd = os.open(
                self.job_dir(job_id) / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600
            )
        except OSError:
            yield False
            return
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            yield True
        finally:
            os.close(fd)

    def try_worker_lock(self) -> int | None:
        """Hold the single-worker lock for the life of the process; None if another
        worker holds it. The lock is released by the kernel if the worker dies."""
        fd = os.open(self.root / "worker.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
        return fd

    # -- reading ----------------------------------------------------------------------

    def status(self, job_id: str) -> JobStatus:
        return self._read(self.job_dir(job_id) / "status.json", JobStatus)

    def request(self, job_id: str) -> JobRequest:
        return self._read(self.job_dir(job_id) / "request.json", JobRequest)

    def job_ids(self) -> list[str]:
        names = os.listdir(self.root / "jobs")
        return sorted(n for n in names if JOB_ID.fullmatch(n))

    def list_jobs(self) -> list[JobStatus]:
        """Every readable job, newest update first. Unreadable entries are skipped."""
        statuses = []
        for job_id in self.job_ids():
            try:
                statuses.append(self.status(job_id))
            except (OSError, JobError):
                continue
        return sorted(statuses, key=lambda s: s.updated_at, reverse=True)

    def events(self, job_id: str) -> list[ProgressEvent]:
        path = self.job_dir(job_id) / "events.jsonl"
        if not path.exists():
            return []
        events = []
        for line in _read_capped(path, MAX_EVENTS * 2000).splitlines():
            try:
                events.append(ProgressEvent.model_validate_json(line))
            except ValidationError:
                continue
        return events

    def cancel_requested(self, job_id: str) -> bool:
        return (self.job_dir(job_id) / "cancel").exists()

    def run_store(self, status: JobStatus) -> RunStore:
        """The saved run (patch and review records) of a finished job."""
        if status.run_id is None:
            raise JobError("This job has no patch to review")
        if not RUN_ID.fullmatch(status.run_id):
            raise JobError("The job's run id is invalid")
        runs = self.job_dir(status.job_id) / "run"
        directory = runs / status.run_id
        for path in (runs, directory):
            if path.is_symlink() or not path.is_dir():
                raise JobError("The job's saved run is missing or is not a directory")
        return RunStore(directory)

    # -- submitting (UI process) --------------------------------------------------------

    def submit(
        self, repo_url: str, issue: str, profile: str, profiles: Collection[str], now: datetime
    ) -> SubmitResult:
        repo = parse_github_url(repo_url)  # RepoUrlError (a ValueError) on a bad URL
        if profile not in profiles:
            raise JobError("Unknown model profile")
        if not issue.strip():
            raise JobError("The issue description is empty")
        if len(issue) > MAX_ISSUE_CHARS:
            raise JobError(f"The issue description is longer than {MAX_ISSUE_CHARS} characters")
        key = request_key(repo.owner, repo.name, issue, profile)
        with self._lock(self.root / ".submit.lock"):
            active = [s for s in self.list_jobs() if s.active]
            for status in active:
                try:
                    if self.request(status.job_id).request_key == key:
                        return SubmitResult(job_id=status.job_id, duplicate=True)
                except (OSError, JobError):
                    continue
            self._check_storage()
            if len(active) >= self.max_active_jobs:
                raise QueueFullError(
                    f"{len(active)} jobs are already queued or running; try again later"
                )
            job_id = uuid.uuid4().hex
            directory = self.job_dir(job_id)
            directory.mkdir(mode=0o700)
            request = JobRequest(
                job_id=job_id,
                repo_url=repo_url,
                owner=repo.owner,
                name=repo.name,
                issue=issue,
                profile=profile,
                submitted_at=now,
                request_key=key,
            )
            _write_new(directory / "request.json", request.model_dump_json(indent=2))
            self._write_status(JobStatus(job_id=job_id, state="queued", updated_at=now))
            # The token last: a worker can only find jobs that are completely written.
            _write_new(self.root / "queue" / f"{time.time_ns():020d}-{job_id}", "")
        return SubmitResult(job_id=job_id, duplicate=False)

    def request_cancel(self, job_id: str, now: datetime) -> JobStatus:
        status = self.status(job_id)
        if not status.active:
            return status
        flag = self.job_dir(job_id) / "cancel"
        fd = os.open(flag, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        if self._unqueue(job_id):
            return self.update(
                job_id, now, state="cancelled", message="Cancelled before it started"
            )
        return self.status(job_id)

    # -- worker side ------------------------------------------------------------------

    def claim_next(
        self, now: datetime, worker_pid: int, worker_instance: str | None = None
    ) -> JobRequest | None:
        """The oldest queued job, now marked "preparing" for WORKER_PID (and the
        worker's WORKER_INSTANCE); None if the queue is empty."""
        for token in sorted(os.listdir(self.root / "queue")):
            job_id = token.rpartition("-")[2]
            try:
                os.unlink(self.root / "queue" / token)
            except FileNotFoundError:
                continue  # cancelled, or claimed by someone else
            if not JOB_ID.fullmatch(job_id):
                continue
            try:
                request = self.request(job_id)
                if self.cancel_requested(job_id):
                    self.update(
                        job_id, now, state="cancelled", message="Cancelled before it started"
                    )
                    continue
                self.update(
                    job_id,
                    now,
                    state="preparing",
                    worker_pid=worker_pid,
                    worker_instance=worker_instance,
                    heartbeat_at=now,
                )
            except (OSError, JobError) as exc:
                self._fail_quietly(job_id, now, f"Job record unreadable: {type(exc).__name__}")
                continue
            return request
        return None

    def update(self, job_id: str, now: datetime, **changes: object) -> JobStatus:
        with self._job_lock(job_id):
            current = self.status(job_id)
            if not current.active and changes.get("state") not in (None, current.state):
                return current  # a finished job never changes state again
            data = current.model_dump()
            data.update(changes)
            data["updated_at"] = now
            status = JobStatus.model_validate(data)
            self._write_status(status)
            return status

    def heartbeat(self, job_id: str, now: datetime) -> None:
        self.update(job_id, now, heartbeat_at=now)

    def append_event(self, job_id: str, event: ProgressEvent) -> None:
        path = self.job_dir(job_id) / "events.jsonl"
        with self._job_lock(job_id):
            count = _count_lines(path)
            if count >= MAX_EVENTS:
                status = self.status(job_id)
                if not status.events_truncated:
                    self._write_status(status.model_copy(update={"events_truncated": True}))
                return
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                os.write(fd, (event.model_dump_json() + "\n").encode("utf-8"))
            finally:
                os.close(fd)

    def recover_stale(
        self,
        now: datetime,
        *,
        stale_after_s: float,
        alive: Callable[[int], bool] = pid_alive,
        claims_are_dead: bool = False,
        live_instance: str | None = None,
    ) -> list[str]:
        """Mark jobs whose worker is gone as failed. Returns their ids.

        preparing/running: the worker PID no longer exists, or its heartbeat is older
        than STALE_AFTER_S, or CLAIMS_ARE_DEAD (a worker that just took the single-worker
        lock knows no other worker is running, even if an old PID was reused), or the
        job was claimed by a worker instance other than LIVE_INSTANCE (the one worker
        that is running: the caller, holding the worker lock).
        queued: the queue token is gone (a worker unlinked it and died before recording
        the claim) for longer than STALE_AFTER_S.
        """
        limit = timedelta(seconds=stale_after_s)
        tokens = {t.rpartition("-")[2] for t in os.listdir(self.root / "queue")}
        recovered = []
        for status in self.list_jobs():
            if not status.active:
                continue
            if status.state == "queued":
                lost = status.job_id not in tokens and now - status.updated_at > limit
            else:
                beat = status.heartbeat_at or status.updated_at
                lost = (
                    claims_are_dead
                    or (
                        live_instance is not None
                        and status.worker_instance is not None
                        and status.worker_instance != live_instance
                    )
                    or status.worker_pid is None
                    or not alive(status.worker_pid)
                    or now - beat > limit
                )
            if lost:
                self.update(
                    status.job_id,
                    now,
                    state="failed",
                    error_code="worker_lost",
                    message="The worker stopped while this job was in progress",
                )
                recovered.append(status.job_id)
        return recovered

    def clear_tmp(self) -> None:
        """Remove leftovers (working copies) of a crashed worker. Call only while holding
        the worker lock: then no other process is using these files."""
        for entry in os.listdir(self.tmp_dir):
            path = self.tmp_dir / entry
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)

    def retention(self, status: JobStatus) -> tuple[bool, datetime]:
        """(keep, last_activity) for a finished job.

        LAST_ACTIVITY is the later of its last status update and its last review
        decision (approve, reject or export). KEEP is True when the job must not be
        pruned automatically: its patch is approved and that approval has not been
        exported yet, or its review records cannot be read or no longer match the
        submitted patch (PatchPilot cannot tell, so it keeps them).
        """
        last = status.updated_at
        if status.run_id is None:
            return False, last
        try:
            run = self.run_store(status)
            decisions = run.decisions()
            state = review_state(run)
        except (OSError, JobError, ReviewError, ValidationError, UnicodeError):
            return True, last
        if decisions:
            last = max(last, max(_aware(d.at) for d in decisions))
        if state.status == "modified":
            return True, last
        return state.status == "approved" and not _exported_since_approval(decisions), last

    def prune(self, now: datetime, *, retention_days: float, max_total_bytes: int) -> list[str]:
        """Delete finished jobs inactive for RETENTION_DAYS, then the least recently
        active finished jobs until all jobs together fit in MAX_TOTAL_BYTES.

        Never deleted: active jobs; jobs whose lock is held (a review action is in
        progress; they are looked at again next time); jobs `retention` keeps, above
        all approved patches not yet exported, even when that leaves storage above
        MAX_TOTAL_BYTES (submissions are then refused instead).
        """
        candidates = []
        for status in self.list_jobs():
            if not status.active:
                keep, last = self.retention(status)
                if not keep:
                    candidates.append((last, status.job_id))
        candidates.sort()
        removed: list[str] = []
        cutoff = now - timedelta(days=retention_days)
        for last, job_id in candidates:
            if last < cutoff and self._prune_one(job_id):
                removed.append(job_id)
        total = _tree_bytes(self.root / "jobs")
        for _last, job_id in candidates:
            if total <= max_total_bytes:
                break
            if job_id in removed:
                continue
            size = _tree_bytes(self.job_dir(job_id))
            if self._prune_one(job_id):
                total -= size
                removed.append(job_id)
        return removed

    def _prune_one(self, job_id: str) -> bool:
        """Delete one finished job if nobody holds its lock and it may be deleted;
        everything is checked again under the lock."""
        with self._try_job_lock(job_id) as locked:
            if not locked:
                return False
            try:
                status = self.status(job_id)
            except (OSError, JobError):
                return False  # unreadable: never guess
            if status.active or self.retention(status)[0]:
                return False
            shutil.rmtree(self.job_dir(job_id), ignore_errors=True)
            return True

    def storage_used(self) -> int:
        return _tree_bytes(self.root / "jobs") + _tree_bytes(self.tmp_dir)

    def _check_storage(self) -> None:
        if self._free_bytes(self.root) < self.min_free_bytes:
            raise StorageLimitError(
                "Not enough free disk space for a new job. Free some space and try again."
            )
        if self.max_total_bytes is None:
            return
        used = self.storage_used()
        if used > self.max_total_bytes:
            raise StorageLimitError(
                f"Job storage is full ({_mib(used)} of {_mib(self.max_total_bytes)} MiB used). "
                "Finished jobs are removed automatically after the retention period, but "
                "approved patches that have not been exported are always kept: export or "
                "reject them, then try again."
            )

    # -- internals ----------------------------------------------------------------------

    def _unqueue(self, job_id: str) -> bool:
        for token in os.listdir(self.root / "queue"):
            if token.rpartition("-")[2] == job_id:
                try:
                    os.unlink(self.root / "queue" / token)
                except FileNotFoundError:
                    return False
                return True
        return False

    def _write_status(self, status: JobStatus) -> None:
        directory = self.job_dir(status.job_id)
        temporary = directory / f".status.{uuid.uuid4().hex}.tmp"
        _write_new(temporary, status.model_dump_json(indent=2))
        os.replace(temporary, directory / "status.json")

    def _fail_quietly(self, job_id: str, now: datetime, message: str) -> None:
        with suppress(OSError, JobError, ValidationError):
            self.update(job_id, now, state="failed", error_code="internal_error", message=message)

    @staticmethod
    def _read[M: BaseModel](path: Path, model: type[M]) -> M:
        try:
            return model.model_validate_json(_read_capped(path, _MAX_JSON_BYTES))
        except FileNotFoundError as exc:
            raise JobError("Unknown job") from exc
        except ValidationError as exc:
            raise JobError(f"{path.name} is invalid") from exc


def _write_new(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())


def _read_capped(path: Path, limit: int) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise JobError(f"{path.name} is too large")
    return data.decode("utf-8", errors="replace")


def _count_lines(path: Path) -> int:
    if not path.exists():
        return 0
    with open(path, "rb") as handle:
        return sum(1 for _ in handle)


def _tree_bytes(root: Path) -> int:
    total = 0
    for directory, _dirs, files in os.walk(root, followlinks=False):
        for name in files:
            try:
                total += Path(directory, name).lstat().st_size
            except OSError:
                continue
    return total


def _exported_since_approval(decisions: list[ReviewDecision]) -> bool:
    """An export of the approved fingerprint follows the latest approve/reject."""
    verdicts = [i for i, d in enumerate(decisions) if d.action in ("approved", "rejected")]
    if not verdicts:
        return False
    latest = decisions[verdicts[-1]]
    return any(
        d.action == "exported" and d.patch_sha256 == latest.patch_sha256
        for d in decisions[verdicts[-1] + 1 :]
    )


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _mib(size: int) -> int:
    return -(-size // (1024 * 1024))


def utc_now() -> datetime:
    return datetime.now(UTC)
