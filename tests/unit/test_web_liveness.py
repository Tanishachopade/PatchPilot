"""Worker liveness: heartbeat age, PID reuse, reboots, unreadable records, the beacon,
and stale-job recovery by worker instance."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from patchpilot.web.jobs import JobStore
from patchpilot.web.liveness import (
    RECORD,
    ProcessIdentity,
    WorkerBeacon,
    WorkerRecord,
    boot_id,
    parse_start_ticks,
    process_identity,
    process_start_ticks,
    read_record,
    worker_liveness,
)

T0 = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
URL = "https://github.com/octocat/Hello-World"
LINUX = sys.platform.startswith("linux")


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


@pytest.fixture
def store(tmp_path: Path) -> JobStore:
    return JobStore(tmp_path / "web")


def write_record(store: JobStore, **changes: object) -> WorkerRecord:
    identity = process_identity(os.getpid())
    data: dict[str, object] = {
        "instance_id": "a" * 32,
        "pid": os.getpid(),
        "start_ticks": identity.start_ticks,
        "boot_id": identity.boot_id,
        "started_at": at(0),
        "heartbeat_at": at(0),
    }
    data.update(changes)
    record = WorkerRecord.model_validate(data)
    (store.root / RECORD).write_text(record.model_dump_json())
    return record


def liveness(store: JobStore, now: datetime, **kw: object) -> str:
    return worker_liveness(store, now, stale_after_s=30, **kw).state  # type: ignore[arg-type]


# -- /proc parsing -----------------------------------------------------------------------


@pytest.mark.skipif(not LINUX, reason="/proc is Linux only")
def test_the_own_process_has_a_start_time_and_boot_id() -> None:
    ticks = process_start_ticks(os.getpid())
    assert isinstance(ticks, int) and ticks > 0
    assert process_start_ticks(os.getpid()) == ticks  # stable
    assert boot_id()


def test_the_start_time_is_counted_from_the_last_parenthesis() -> None:
    fields = " ".join(str(n) for n in range(3, 23))  # fields 3..22
    raw = f"123 (evil) name) (x) {fields} 23 24".encode()
    assert parse_start_ticks(raw) == 22


@pytest.mark.parametrize("raw", [b"", b"123 no-paren", b"1 (x) S 2 3", b"1 (x) " + b"z " * 30])
def test_malformed_stat_lines_give_no_start_time(raw: bytes) -> None:
    assert parse_start_ticks(raw) is None


def test_a_missing_process_has_no_start_time() -> None:
    assert process_start_ticks(2**22 + 12345) is None  # above the kernel's pid_max


# -- worker_liveness ---------------------------------------------------------------------


def test_no_record_means_stopped(store: JobStore) -> None:
    result = worker_liveness(store, at(0), stale_after_s=30)
    assert (result.state, result.record) == ("stopped", None)


def test_a_fresh_record_of_a_live_process_is_running(store: JobStore) -> None:
    write_record(store)
    assert liveness(store, at(29)) == "running"


def test_a_stale_heartbeat_is_reported_even_if_the_pid_is_alive(store: JobStore) -> None:
    write_record(store)
    result = worker_liveness(store, at(31), stale_after_s=30)
    assert result.state == "stale"
    assert "heartbeat" in result.reason


def test_a_dead_pid_is_stopped_even_with_a_fresh_heartbeat(store: JobStore) -> None:
    write_record(store)
    assert liveness(store, at(1), alive=lambda pid: False) == "stopped"


def test_a_reused_pid_is_not_mistaken_for_the_worker(store: JobStore) -> None:
    """The PID exists and the heartbeat is fresh, but the process at that PID started at
    a different time: it is another process, so the worker is gone."""
    write_record(store, pid=4242, start_ticks=1000)
    reused = worker_liveness(
        store,
        at(1),
        stale_after_s=30,
        alive=lambda pid: True,
        identity=lambda pid: ProcessIdentity(start_ticks=2000, boot_id=None),
    )
    assert reused.state == "stopped"
    assert "another process" in reused.reason
    same = worker_liveness(
        store,
        at(1),
        stale_after_s=30,
        alive=lambda pid: True,
        identity=lambda pid: ProcessIdentity(start_ticks=1000, boot_id=None),
    )
    assert same.state == "running"


@pytest.mark.skipif(not LINUX, reason="/proc is Linux only")
def test_pid_reuse_is_detected_with_real_processes(store: JobStore) -> None:
    """A real other process, recorded with the worker's PID but the wrong start time."""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        real = process_start_ticks(child.pid)
        assert real is not None
        write_record(store, pid=child.pid, start_ticks=real + 1)
        assert liveness(store, at(1)) == "stopped"
        write_record(store, pid=child.pid, start_ticks=real)
        assert liveness(store, at(1)) == "running"
    finally:
        child.kill()
        child.wait()
    assert liveness(store, at(1)) == "stopped"  # now really exited


def test_a_record_from_before_a_reboot_is_stopped(store: JobStore) -> None:
    write_record(store, boot_id="old-boot")
    result = worker_liveness(
        store, at(1), stale_after_s=30, alive=lambda pid: True, current_boot_id=lambda: "new-boot"
    )
    assert result.state == "stopped"
    assert "restart" in result.reason


def test_without_proc_the_heartbeat_decides(store: JobStore) -> None:
    write_record(store, start_ticks=None, boot_id=None)
    kw = {"alive": lambda pid: True, "current_boot_id": lambda: None}
    assert liveness(store, at(1), **kw) == "running"
    assert liveness(store, at(31), **kw) == "stale"


@pytest.mark.parametrize("content", ["", "{", '{"pid": 1}', "x" * 5000, '{"instance_id": "../x"}'])
def test_an_unusable_record_is_unknown(store: JobStore, content: str) -> None:
    (store.root / RECORD).write_text(content)
    result = worker_liveness(store, at(0), stale_after_s=30)
    assert result.state == "unknown"


def test_a_symlinked_record_is_not_followed(store: JobStore, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.json"
    write_record(store)
    (store.root / RECORD).rename(target)
    (store.root / RECORD).symlink_to(target)
    assert liveness(store, at(0)) == "unknown"


# -- the beacon --------------------------------------------------------------------------


def test_the_beacon_writes_refreshes_and_removes_its_record(store: JobStore) -> None:
    beacon = WorkerBeacon(store, interval_s=0.05, now=lambda: datetime.now(UTC))
    with beacon:
        first = read_record(store)
        assert first is not None
        assert (first.instance_id, first.pid) == (beacon.instance_id, os.getpid())
        assert stat.S_IMODE((store.root / RECORD).stat().st_mode) == 0o600
        assert worker_liveness(store, datetime.now(UTC), stale_after_s=30).state == "running"
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            later = read_record(store)
            assert later is not None
            if later.heartbeat_at > first.heartbeat_at:
                break
            time.sleep(0.02)
        else:
            pytest.fail("the heartbeat was never refreshed")
        assert later.started_at == first.started_at
    assert read_record(store) is None
    assert worker_liveness(store, datetime.now(UTC), stale_after_s=30).state == "stopped"
    assert not [p for p in os.listdir(store.root) if p.endswith(".tmp")]


def test_the_beacon_reports_the_current_job(store: JobStore) -> None:
    current: list[str | None] = [None]
    beacon = WorkerBeacon(store, interval_s=60, now=lambda: at(0), current_job=lambda: current[0])
    with beacon:
        record = read_record(store)
        assert record is not None and record.current_job is None
        current[0] = "b" * 32
        beacon.write()
        record = read_record(store)
        assert record is not None and record.current_job == "b" * 32


def test_the_beacon_never_removes_a_later_workers_record(store: JobStore) -> None:
    with WorkerBeacon(store, interval_s=60, now=lambda: at(0)):
        write_record(store, instance_id="c" * 32)  # another worker took over
    record = read_record(store)
    assert record is not None and record.instance_id == "c" * 32


# -- stale job recovery by worker instance ----------------------------------------------


def claimed(store: JobStore, instance: str | None) -> str:
    job_id = store.submit(URL, "issue", "p", ("p",), at(0)).job_id
    request = store.claim_next(at(0), os.getpid(), instance)
    assert request is not None and request.job_id == job_id
    return job_id


def test_claims_record_the_worker_instance(store: JobStore) -> None:
    job_id = claimed(store, "d" * 32)
    assert store.status(job_id).worker_instance == "d" * 32


def test_a_job_of_another_worker_instance_is_recovered_despite_a_live_pid(
    store: JobStore,
) -> None:
    """Same PID, fresh heartbeat, but claimed by a worker instance that is not the one
    running now (e.g. a container restart gave the new worker the old PID)."""
    job_id = claimed(store, "d" * 32)
    lost = store.recover_stale(
        at(1), stale_after_s=30, alive=lambda pid: True, live_instance="e" * 32
    )
    assert lost == [job_id]
    status = store.status(job_id)
    assert (status.state, status.error_code) == ("failed", "worker_lost")


def test_the_live_instances_own_jobs_are_kept(store: JobStore) -> None:
    job_id = claimed(store, "d" * 32)
    assert store.recover_stale(at(1), stale_after_s=30, live_instance="d" * 32) == []
    assert store.status(job_id).state == "preparing"


def test_jobs_without_an_instance_fall_back_to_pid_and_heartbeat(store: JobStore) -> None:
    job_id = claimed(store, None)
    assert store.recover_stale(at(1), stale_after_s=30, live_instance="e" * 32) == []
    assert store.recover_stale(at(31), stale_after_s=30, live_instance="e" * 32) == [job_id]
