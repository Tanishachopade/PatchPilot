"""Is the web worker alive? A heartbeat file plus a process identity check.

The worker writes `worker.json` below the jobs root when it starts and rewrites it
every `heartbeat_s` from its own thread, whether or not a job is running. The file
records which process wrote it:

  * `instance_id`: random per worker start, also stored on every job it claims;
  * `pid`;
  * `start_ticks`: the process start time (field 22 of /proc/<pid>/stat, in clock
    ticks since boot), so a different process that later gets the same PID does
    not look like the worker;
  * `boot_id`: /proc/sys/kernel/random/boot_id, so a PID and start time from
    before a reboot are never matched against a process after it.

`worker_liveness` (used by the UI, read only) answers:

  running  the heartbeat is fresh and the PID still belongs to the same process;
  stale    the process exists but has not written a heartbeat for `stale_after_s`
           (hung, or suspended);
  stopped  no record, a clean stop, the PID is gone, the PID now belongs to a
           different process, or the machine has rebooted since;
  unknown  the record cannot be read or is invalid.

A PID alone is never trusted. Where /proc is unavailable (not Linux) the identity
check cannot be made; the heartbeat age then decides between running and stale.

The single-worker lock (`worker.lock`, flock) remains what stops two workers from
running at once; this file only reports on the worker, it grants nothing.
"""

from __future__ import annotations

import logging
import os
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from patchpilot.web.jobs import JOB_ID, JobError, JobStore, pid_alive

logger = logging.getLogger(__name__)

RECORD = "worker.json"
_MAX_RECORD_BYTES = 4096
_BOOT_ID = Path("/proc/sys/kernel/random/boot_id")

LivenessState = Literal["running", "stale", "stopped", "unknown"]


@dataclass(frozen=True)
class ProcessIdentity:
    start_ticks: int | None
    boot_id: str | None


def boot_id() -> str | None:
    try:
        return _BOOT_ID.read_text(encoding="ascii").strip() or None
    except OSError:
        return None


def process_start_ticks(pid: int) -> int | None:
    """Field 22 of /proc/<pid>/stat; None if the process or /proc is not there.

    The command name (field 2) is in parentheses and may itself contain spaces or
    parentheses, so the fields are counted from the LAST ')'.
    """
    try:
        raw = Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        return None
    return parse_start_ticks(raw)


def parse_start_ticks(raw: bytes) -> int | None:
    _, sep, rest = raw.rpartition(b")")
    if not sep:
        return None
    fields = rest.split()
    # rest starts at field 3 (state); field 22 is index 19.
    try:
        return int(fields[19])
    except (IndexError, ValueError):
        return None


def process_identity(pid: int) -> ProcessIdentity:
    return ProcessIdentity(start_ticks=process_start_ticks(pid), boot_id=boot_id())


class WorkerRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    instance_id: str = Field(pattern=JOB_ID.pattern)
    pid: int = Field(gt=0)
    start_ticks: int | None
    boot_id: str | None = Field(max_length=64)
    started_at: datetime
    heartbeat_at: datetime
    current_job: str | None = Field(default=None, pattern=JOB_ID.pattern)


class WorkerLiveness(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    state: LivenessState
    # Short, written by PatchPilot.
    reason: str
    record: WorkerRecord | None = None

    @property
    def running(self) -> bool:
        return self.state == "running"


def read_record(store: JobStore) -> WorkerRecord | None:
    """The current record; None if there is none. JobError if it is unusable."""
    path = store.root / RECORD
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise JobError(f"{RECORD} cannot be opened: {exc.strerror}") from exc
    with os.fdopen(fd, "rb") as handle:
        data = handle.read(_MAX_RECORD_BYTES + 1)
    if len(data) > _MAX_RECORD_BYTES:
        raise JobError(f"{RECORD} is too large")
    try:
        return WorkerRecord.model_validate_json(data)
    except ValidationError as exc:
        raise JobError(f"{RECORD} is invalid") from exc


def worker_liveness(
    store: JobStore,
    now: datetime,
    *,
    stale_after_s: float,
    alive: Callable[[int], bool] = pid_alive,
    identity: Callable[[int], ProcessIdentity] = process_identity,
    current_boot_id: Callable[[], str | None] = boot_id,
) -> WorkerLiveness:
    try:
        record = read_record(store)
    except JobError as exc:
        return WorkerLiveness(state="unknown", reason=str(exc))
    if record is None:
        return WorkerLiveness(state="stopped", reason="No worker is running")
    booted = current_boot_id()
    if record.boot_id and booted and record.boot_id != booted:
        return WorkerLiveness(
            state="stopped", reason="The worker record is from before a restart", record=record
        )
    if not alive(record.pid):
        return WorkerLiveness(
            state="stopped", reason="The worker process has exited", record=record
        )
    if record.start_ticks is not None:
        found = identity(record.pid)
        if found.start_ticks is not None and found.start_ticks != record.start_ticks:
            return WorkerLiveness(
                state="stopped",
                reason="The worker process has exited (its PID now belongs to another process)",
                record=record,
            )
    if now - record.heartbeat_at > timedelta(seconds=stale_after_s):
        return WorkerLiveness(
            state="stale", reason="The worker has stopped sending heartbeats", record=record
        )
    return WorkerLiveness(state="running", reason="The worker is running", record=record)


class WorkerBeacon:
    """Writes the worker record now and every INTERVAL_S from its own thread; removes
    it on exit. Use for the whole life of a worker that holds the worker lock."""

    def __init__(
        self,
        store: JobStore,
        *,
        interval_s: float,
        now: Callable[[], datetime],
        current_job: Callable[[], str | None] = lambda: None,
        instance_id: str | None = None,
        pid: int | None = None,
    ) -> None:
        self.store = store
        self.instance_id = instance_id or uuid.uuid4().hex
        self._pid = pid or os.getpid()
        self._interval = interval_s
        self._now = now
        self._current_job = current_job
        identity = process_identity(self._pid)
        self._start_ticks = identity.start_ticks
        self._boot_id = identity.boot_id
        self._started_at: datetime | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._beat, name="patchpilot-worker-beacon", daemon=True
        )

    def __enter__(self) -> WorkerBeacon:
        self._started_at = self._now()
        self.write()  # synchronously: the worker is visible before it takes any job
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join()
        # Remove only our own record (never one a later worker wrote).
        try:
            record = read_record(self.store)
        except JobError:
            return
        if record is not None and record.instance_id == self.instance_id:
            (self.store.root / RECORD).unlink(missing_ok=True)

    def write(self) -> None:
        now = self._now()
        record = WorkerRecord(
            instance_id=self.instance_id,
            pid=self._pid,
            start_ticks=self._start_ticks,
            boot_id=self._boot_id,
            started_at=self._started_at or now,
            heartbeat_at=now,
            current_job=self._current_job(),
        )
        root = self.store.root
        temporary = root / f".{RECORD}.{uuid.uuid4().hex}.tmp"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(record.model_dump_json())
            os.replace(temporary, root / RECORD)
        finally:
            temporary.unlink(missing_ok=True)

    def _beat(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self.write()
            except Exception:
                logger.exception("Writing the worker heartbeat failed")
