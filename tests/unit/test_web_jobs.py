"""The file-based job queue: submit, duplicates, claims, cancel, stale recovery, storage."""

from __future__ import annotations

import multiprocessing
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from patchpilot.agent.progress import ProgressEvent
from patchpilot.agent.result import AgentTask
from patchpilot.web import jobs as jobs_module
from patchpilot.web.github import RepoUrlError
from patchpilot.web.jobs import (
    MAX_EVENTS,
    MAX_ISSUE_CHARS,
    JobError,
    JobStore,
    QueueFullError,
)

URL = "https://github.com/octocat/Hello-World"
PROFILES = ("replay-demo", "claude")
T0 = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


@pytest.fixture
def store(tmp_path: Path) -> JobStore:
    return JobStore(tmp_path / "web", max_active_jobs=3)


def submit(store: JobStore, issue: str = "add() is wrong", **kw: object) -> str:
    result = store.submit(
        str(kw.get("url", URL)), issue, str(kw.get("profile", "replay-demo")), PROFILES, at(0)
    )
    return result.job_id


# -- layout ------------------------------------------------------------------------------


def test_directories_are_private(store: JobStore) -> None:
    for directory in (store.root, store.root / "queue", store.root / "jobs", store.tmp_dir):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_a_symlinked_root_is_refused(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    with pytest.raises(JobError, match="symlink"):
        JobStore(tmp_path / "link")


def test_issue_limit_matches_the_agent_task() -> None:
    AgentTask(task_id="x", issue="a" * MAX_ISSUE_CHARS)
    with pytest.raises(ValueError):
        AgentTask(task_id="x", issue="a" * (MAX_ISSUE_CHARS + 1))


@pytest.mark.parametrize("job_id", ["../etc", "x" * 32, "", "0" * 31, "0" * 32 + "/"])
def test_job_ids_are_validated(store: JobStore, job_id: str) -> None:
    with pytest.raises(JobError, match="Invalid job id"):
        store.status(job_id)


# -- submit ------------------------------------------------------------------------------


def test_submit_creates_a_queued_job(store: JobStore) -> None:
    job_id = submit(store)
    status = store.status(job_id)
    request = store.request(job_id)
    assert (status.state, status.updated_at) == ("queued", at(0))
    assert (request.owner, request.name, request.profile) == (
        "octocat",
        "Hello-World",
        "replay-demo",
    )
    assert len(os.listdir(store.root / "queue")) == 1
    for name in ("request.json", "status.json"):
        assert stat.S_IMODE((store.job_dir(job_id) / name).stat().st_mode) == 0o600


def test_bad_url_unknown_profile_and_bad_issue_are_refused(store: JobStore) -> None:
    with pytest.raises(RepoUrlError):
        submit(store, url="https://user:pw@github.com/a/b")
    with pytest.raises(JobError, match="Unknown model profile"):
        submit(store, profile="free-text-model")
    with pytest.raises(JobError, match="empty"):
        submit(store, issue="   ")
    with pytest.raises(JobError, match="longer than"):
        submit(store, issue="a" * (MAX_ISSUE_CHARS + 1))
    assert store.job_ids() == []
    assert os.listdir(store.root / "queue") == []


def test_duplicate_submission_returns_the_active_job(store: JobStore) -> None:
    first = store.submit(URL, "issue text", "replay-demo", PROFILES, at(0))
    again = store.submit(URL + ".git", "issue text\n", "replay-demo", PROFILES, at(1))
    other_case = store.submit(
        "https://github.com/OctoCat/hello-world", "issue text", "replay-demo", PROFILES, at(2)
    )
    assert not first.duplicate
    assert again.duplicate and again.job_id == first.job_id
    assert other_case.duplicate and other_case.job_id == first.job_id
    assert len(store.job_ids()) == 1


def test_a_different_issue_or_profile_is_not_a_duplicate(store: JobStore) -> None:
    a = submit(store, issue="one")
    b = submit(store, issue="two")
    c = submit(store, issue="one", profile="claude")
    assert len({a, b, c}) == 3


def test_resubmitting_after_the_job_ended_starts_a_new_job(store: JobStore) -> None:
    first = submit(store)
    store.request_cancel(first, at(1))
    second = submit(store)
    assert second != first


def test_the_queue_is_bounded(store: JobStore) -> None:
    for i in range(3):
        submit(store, issue=f"issue {i}")
    with pytest.raises(QueueFullError):
        submit(store, issue="one too many")
    assert len(store.job_ids()) == 3


def _submit_same(root: str, barrier: multiprocessing.synchronize.Barrier, out: object) -> None:
    store = JobStore(Path(root))
    barrier.wait()
    result = store.submit(URL, "same issue", "replay-demo", PROFILES, datetime.now(UTC))
    out.put(result.job_id)  # type: ignore[attr-defined]


def test_concurrent_duplicate_submissions_create_one_job(store: JobStore) -> None:
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(4)
    out = ctx.Queue()
    processes = [
        ctx.Process(target=_submit_same, args=(str(store.root), barrier, out)) for _ in range(4)
    ]
    for p in processes:
        p.start()
    for p in processes:
        p.join(30)
        assert p.exitcode == 0
    ids = {out.get(timeout=5) for _ in processes}
    assert len(ids) == 1
    assert store.job_ids() == list(ids)


# -- claim -------------------------------------------------------------------------------


def test_jobs_are_claimed_oldest_first_and_only_once(store: JobStore) -> None:
    first = submit(store, issue="first")
    second = submit(store, issue="second")
    a = store.claim_next(at(5), worker_pid=os.getpid())
    b = store.claim_next(at(6), worker_pid=os.getpid())
    assert a is not None and b is not None
    assert (a.job_id, b.job_id) == (first, second)
    assert store.claim_next(at(7), worker_pid=os.getpid()) is None
    status = store.status(first)
    assert (status.state, status.worker_pid, status.heartbeat_at) == (
        "preparing",
        os.getpid(),
        at(5),
    )


def _claim_all(root: str, barrier: multiprocessing.synchronize.Barrier, out: object) -> None:
    store = JobStore(Path(root), max_active_jobs=100)
    barrier.wait()
    while (request := store.claim_next(datetime.now(UTC), os.getpid())) is not None:
        out.put(request.job_id)  # type: ignore[attr-defined]
    out.put(None)  # type: ignore[attr-defined]


def test_concurrent_workers_never_claim_the_same_job(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "web", max_active_jobs=100)
    submitted = {submit(store, issue=f"issue {i}") for i in range(40)}
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(4)
    out = ctx.Queue()
    processes = [
        ctx.Process(target=_claim_all, args=(str(store.root), barrier, out)) for _ in range(4)
    ]
    for p in processes:
        p.start()
    claimed: list[str] = []
    done = 0
    while done < len(processes):
        item = out.get(timeout=30)
        if item is None:
            done += 1
        else:
            claimed.append(item)
    for p in processes:
        p.join(30)
    assert sorted(claimed) == sorted(submitted)  # every job exactly once


def test_only_one_worker_lock_at_a_time(store: JobStore) -> None:
    first = store.try_worker_lock()
    assert first is not None
    other = JobStore(store.root)
    try:
        assert other.try_worker_lock() is None
    finally:
        os.close(first)
    again = other.try_worker_lock()
    assert again is not None
    os.close(again)


# -- cancel ------------------------------------------------------------------------------


def test_cancelling_a_queued_job_removes_it_from_the_queue(store: JobStore) -> None:
    job_id = submit(store)
    status = store.request_cancel(job_id, at(1))
    assert status.state == "cancelled"
    assert os.listdir(store.root / "queue") == []
    assert store.claim_next(at(2), os.getpid()) is None


def test_cancelling_a_running_job_sets_the_flag(store: JobStore) -> None:
    job_id = submit(store)
    store.claim_next(at(1), os.getpid())
    store.update(job_id, at(2), state="running")
    status = store.request_cancel(job_id, at(3))
    assert status.state == "running"  # the worker stops it at the next step
    assert store.cancel_requested(job_id)


def test_a_cancel_that_races_the_claim_is_honoured(store: JobStore) -> None:
    job_id = submit(store)
    (store.job_dir(job_id) / "cancel").touch()  # flag set, token not yet removed
    assert store.claim_next(at(1), os.getpid()) is None
    assert store.status(job_id).state == "cancelled"


def test_cancelling_a_finished_job_changes_nothing(store: JobStore) -> None:
    job_id = submit(store)
    store.claim_next(at(1), os.getpid())
    store.update(job_id, at(2), state="finished")
    assert store.request_cancel(job_id, at(3)).state == "finished"
    assert not store.cancel_requested(job_id)


def test_a_finished_job_never_changes_state_again(store: JobStore) -> None:
    job_id = submit(store)
    store.request_cancel(job_id, at(1))
    assert store.update(job_id, at(2), state="running").state == "cancelled"


# -- stale jobs --------------------------------------------------------------------------


def test_a_job_whose_worker_died_is_marked_failed(store: JobStore) -> None:
    job_id = submit(store)
    store.claim_next(at(1), worker_pid=999_999)
    recovered = store.recover_stale(at(2), stale_after_s=60, alive=lambda pid: False)
    assert recovered == [job_id]
    status = store.status(job_id)
    assert (status.state, status.error_code) == ("failed", "worker_lost")


def test_a_stale_heartbeat_is_detected_even_if_the_pid_was_reused(store: JobStore) -> None:
    job_id = submit(store)
    store.claim_next(at(1), worker_pid=123)
    assert store.recover_stale(at(30), stale_after_s=60, alive=lambda pid: True) == []
    assert store.recover_stale(at(62), stale_after_s=60, alive=lambda pid: True) == [job_id]


def test_a_live_heartbeat_is_left_alone(store: JobStore) -> None:
    job_id = submit(store)
    store.claim_next(at(1), worker_pid=os.getpid())
    store.heartbeat(job_id, at(100))
    assert store.recover_stale(at(150), stale_after_s=60) == []


def test_a_claim_that_was_never_recorded_is_recovered(store: JobStore) -> None:
    job_id = submit(store)
    for token in os.listdir(store.root / "queue"):  # a worker unlinked it, then died
        os.unlink(store.root / "queue" / token)
    assert store.recover_stale(at(30), stale_after_s=60) == []
    assert store.recover_stale(at(61), stale_after_s=60) == [job_id]


def test_queued_jobs_with_a_token_are_not_stale(store: JobStore) -> None:
    submit(store)
    assert store.recover_stale(at(10_000), stale_after_s=60) == []


# -- events ------------------------------------------------------------------------------


def test_events_are_appended_and_read_back(store: JobStore) -> None:
    job_id = submit(store)
    store.append_event(job_id, ProgressEvent(kind="run_started"))
    store.append_event(job_id, ProgressEvent(kind="step_started", step=1))
    assert [e.kind for e in store.events(job_id)] == ["run_started", "step_started"]


def test_events_are_capped(store: JobStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jobs_module, "MAX_EVENTS", 3)
    job_id = submit(store)
    for i in range(5):
        store.append_event(job_id, ProgressEvent(kind="step_started", step=i))
    assert len(store.events(job_id)) == 3
    assert store.status(job_id).events_truncated
    assert MAX_EVENTS == 2000


def test_a_corrupt_event_line_is_skipped(store: JobStore) -> None:
    job_id = submit(store)
    store.append_event(job_id, ProgressEvent(kind="run_started"))
    with open(store.job_dir(job_id) / "events.jsonl", "a") as handle:
        handle.write("{not json\n")
    store.append_event(job_id, ProgressEvent(kind="run_finished"))
    assert [e.kind for e in store.events(job_id)] == ["run_started", "run_finished"]


def test_symlinked_records_are_not_followed(store: JobStore, tmp_path: Path) -> None:
    job_id = submit(store)
    target = tmp_path / "elsewhere.json"
    target.write_text(store.status(job_id).model_dump_json())
    status_file = store.job_dir(job_id) / "status.json"
    status_file.unlink()
    status_file.symlink_to(target)
    with pytest.raises(OSError):
        store.status(job_id)


# -- storage -----------------------------------------------------------------------------


def test_prune_removes_old_finished_jobs_but_never_active_ones(store: JobStore) -> None:
    old_done = submit(store, issue="old")
    store.request_cancel(old_done, at(0))
    active = submit(store, issue="active")
    store.claim_next(at(0), os.getpid())
    removed = store.prune(at(8 * 86400), retention_days=7, max_total_bytes=10**12)
    assert removed == [old_done]
    assert store.job_ids() == [active]


def test_prune_enforces_the_size_limit_oldest_first(store: JobStore) -> None:
    ids = []
    for i in range(3):
        job_id = submit(store, issue=f"issue {i}")
        store.request_cancel(job_id, at(i))
        (store.job_dir(job_id) / "snapshot.bin").write_bytes(b"x" * 10_000)
        ids.append(job_id)
    removed = store.prune(at(10), retention_days=7, max_total_bytes=25_000)
    assert removed == [ids[0]]
    assert sorted(store.job_ids()) == sorted(ids[1:])


def test_clear_tmp_removes_leftover_working_copies(store: JobStore) -> None:
    leftover = store.tmp_dir / "patchpilot-ws-abc" / "repo"
    leftover.mkdir(parents=True)
    (leftover / "f.py").write_text("x")
    (store.tmp_dir / "stray").write_text("x")
    store.clear_tmp()
    assert os.listdir(store.tmp_dir) == []


def test_after_a_restart_every_claimed_job_is_lost(store: JobStore) -> None:
    job_id = submit(store)
    store.claim_next(at(1), worker_pid=os.getpid())  # this PID is alive: reused
    store.heartbeat(job_id, at(2))
    assert store.recover_stale(at(3), stale_after_s=60) == []
    assert store.recover_stale(at(3), stale_after_s=60, claims_are_dead=True) == [job_id]
