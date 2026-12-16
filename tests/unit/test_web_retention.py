"""Pruning and storage limits around review: retention from the last decision, approved
but unexported patches are never deleted, held jobs are skipped, submissions are
refused when storage is full."""

from __future__ import annotations

import multiprocessing
import os
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import pytest

from patchpilot.review.store import ReviewDecision, RunManifest
from patchpilot.sandbox.patch import patch_fingerprint
from patchpilot.web.jobs import JobError, JobStore, StorageLimitError

URL = "https://github.com/octocat/Hello-World"
PROFILES = ("p",)
T0 = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
DAY = 86400.0
PATCH = "diff --git a/f.py b/f.py\n--- a/f.py\n+++ b/f.py\n@@ -1 +1 @@\n-a\n+b\n"
SHA = patch_fingerprint(PATCH)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


@pytest.fixture
def store(tmp_path: Path) -> JobStore:
    return JobStore(tmp_path / "web", max_active_jobs=20)


def finished(store: JobStore, issue: str, when: float = 0, *, patch: bool = True) -> str:
    """A finished job, with a saved run (manifest + patch) when PATCH."""
    job_id = store.submit(URL, issue, "p", PROFILES, at(when)).job_id
    assert store.claim_next(at(when), os.getpid()) is not None
    changes: dict[str, object] = {"state": "finished"}
    if patch:
        run_id = uuid.uuid4().hex
        run_dir = store.job_dir(job_id) / "run" / run_id
        run_dir.mkdir(parents=True)
        (run_dir / "patch.diff").write_text(PATCH)
        manifest = RunManifest(
            run_id=run_id, task_id="t", source_repo="/nonexistent", patch_sha256=SHA,
            created_at=at(when),
        )  # fmt: skip
        (run_dir / "manifest.json").write_text(manifest.model_dump_json())
        changes.update(run_id=run_id, patch_sha256=SHA)
    store.update(job_id, at(when), **changes)
    return job_id


Action = Literal["approved", "rejected", "exported"]


def decide(store: JobStore, job_id: str, action: Action, when: float, sha: str = SHA) -> None:
    run = store.run_store(store.status(job_id))
    run.append_decision(ReviewDecision(action=action, patch_sha256=sha, reviewer="me", at=at(when)))


def prune(store: JobStore, when: float, max_total_bytes: int = 10**12) -> list[str]:
    return store.prune(at(when), retention_days=7, max_total_bytes=max_total_bytes)


def fill(store: JobStore, job_id: str, size: int = 10_000) -> None:
    (store.job_dir(job_id) / "snapshot.bin").write_bytes(b"x" * size)


# -- retention ---------------------------------------------------------------------------


def test_retention_counts_from_the_last_review_decision(store: JobStore) -> None:
    job_id = finished(store, "a")
    decide(store, job_id, "rejected", 5 * DAY)
    assert store.retention(store.status(job_id)) == (False, at(5 * DAY))
    assert prune(store, 8 * DAY) == []  # 8 days after the job, 3 after the decision
    assert prune(store, 12.5 * DAY) == [job_id]


def test_an_unreviewed_patch_is_pruned_after_the_retention_period(store: JobStore) -> None:
    job_id = finished(store, "a")
    assert prune(store, 6 * DAY) == []
    assert prune(store, 8 * DAY) == [job_id]


def test_jobs_without_a_patch_are_pruned_as_before(store: JobStore) -> None:
    job_id = finished(store, "a", patch=False)
    assert store.retention(store.status(job_id)) == (False, at(0))
    assert prune(store, 8 * DAY) == [job_id]


# -- approved but not exported: never deleted -------------------------------------------


def test_an_approved_unexported_patch_is_kept_past_retention(store: JobStore) -> None:
    job_id = finished(store, "a")
    decide(store, job_id, "approved", 1)
    assert store.retention(store.status(job_id))[0] is True
    assert prune(store, 365 * DAY) == []
    assert store.job_ids() == [job_id]


def test_an_approved_unexported_patch_is_kept_above_the_size_limit(store: JobStore) -> None:
    keep = finished(store, "keep", 0)
    decide(store, keep, "approved", 1)
    fill(store, keep, 50_000)
    other = finished(store, "other", 10)
    fill(store, other)
    # Far over the limit: only the unprotected job goes, the approved one stays.
    assert prune(store, 20, max_total_bytes=1_000) == [other]
    assert store.job_ids() == [keep]


def test_once_exported_an_approved_patch_follows_normal_retention(store: JobStore) -> None:
    job_id = finished(store, "a")
    decide(store, job_id, "approved", 1)
    decide(store, job_id, "exported", 2)
    assert store.retention(store.status(job_id)) == (False, at(2))
    assert prune(store, 8 * DAY) == [job_id]


def test_a_new_approval_after_an_export_is_protected_again(store: JobStore) -> None:
    job_id = finished(store, "a")
    decide(store, job_id, "approved", 1)
    decide(store, job_id, "exported", 2)
    decide(store, job_id, "rejected", 3)
    decide(store, job_id, "approved", 4)  # approved again, not exported since
    assert store.retention(store.status(job_id))[0] is True


def test_an_export_of_another_fingerprint_does_not_count(store: JobStore) -> None:
    job_id = finished(store, "a")
    decide(store, job_id, "approved", 1)
    decide(store, job_id, "exported", 2, sha="0" * 64)
    assert store.retention(store.status(job_id))[0] is True


def test_a_rejected_patch_is_not_protected(store: JobStore) -> None:
    job_id = finished(store, "a")
    decide(store, job_id, "approved", 1)
    decide(store, job_id, "rejected", 2)
    assert store.retention(store.status(job_id))[0] is False


def test_a_stale_approval_is_not_protected(store: JobStore) -> None:
    job_id = finished(store, "a")
    decide(store, job_id, "approved", 1, sha="0" * 64)  # for some other patch
    assert store.retention(store.status(job_id))[0] is False


@pytest.mark.parametrize("damage", ["manifest", "decisions", "patch_changed", "run_symlink"])
def test_unreadable_or_modified_review_records_are_kept(
    store: JobStore, tmp_path: Path, damage: str
) -> None:
    job_id = finished(store, "a")
    run_dir = store.run_store(store.status(job_id)).directory
    if damage == "manifest":
        (run_dir / "manifest.json").write_text("{")
    elif damage == "decisions":
        (run_dir / "decisions.jsonl").write_text("not json\n")
    elif damage == "patch_changed":
        (run_dir / "patch.diff").write_text(PATCH + "+more\n")
    else:
        moved = tmp_path / "moved"
        run_dir.rename(moved)
        run_dir.symlink_to(moved)
    assert store.retention(store.status(job_id))[0] is True
    assert prune(store, 365 * DAY, max_total_bytes=1) == []
    assert store.job_ids() == [job_id]


# -- held jobs are skipped ---------------------------------------------------------------


def _hold_lock(root: str, job_id: str, ready: str, release: str) -> None:
    store = JobStore(Path(root))
    with store.job_lock(job_id):
        Path(ready).touch()
        deadline = time.monotonic() + 30
        while not Path(release).exists() and time.monotonic() < deadline:
            time.sleep(0.01)


def test_prune_skips_a_job_another_process_is_reviewing(store: JobStore, tmp_path: Path) -> None:
    """Another process (a review action) holds the job lock: prune must not wait for it
    and must not delete the job under it; once released, the job is pruned normally."""
    job_id = finished(store, "a")
    ready, release = tmp_path / "ready", tmp_path / "release"
    ctx = multiprocessing.get_context("spawn")
    holder = ctx.Process(
        target=_hold_lock, args=(str(store.root), job_id, str(ready), str(release))
    )
    holder.start()
    try:
        deadline = time.monotonic() + 30
        while not ready.exists():
            assert time.monotonic() < deadline, "the holder never took the lock"
            time.sleep(0.01)
        started = time.monotonic()
        assert prune(store, 365 * DAY, max_total_bytes=1) == []
        assert time.monotonic() - started < 5  # did not block on the lock
        assert store.job_ids() == [job_id]
    finally:
        release.touch()
        holder.join(30)
    assert holder.exitcode == 0
    assert prune(store, 365 * DAY) == [job_id]


def test_a_waiter_on_a_pruned_job_finds_it_gone(store: JobStore) -> None:
    job_id = finished(store, "a")
    assert prune(store, 365 * DAY) == [job_id]
    with pytest.raises(FileNotFoundError), store.job_lock(job_id):
        pass
    with pytest.raises(JobError, match="Unknown job"):
        store.status(job_id)


# -- submissions at the storage limit ----------------------------------------------------


def test_submit_is_refused_when_storage_is_full(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "web", max_total_bytes=5_000)
    job_id = finished(store, "a")
    decide(store, job_id, "approved", 1)
    fill(store, job_id, 10_000)
    with pytest.raises(StorageLimitError) as raised:
        store.submit(URL, "new issue", "p", PROFILES, at(2))
    message = str(raised.value)
    assert "storage is full" in message
    assert "approved patches that have not been exported are always kept" in message
    assert isinstance(raised.value, JobError)
    # Nothing was created for the refused submission, and the approved job is intact.
    assert store.job_ids() == [job_id]
    assert os.listdir(store.root / "queue") == []


def test_submit_works_again_once_space_is_freed(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "web", max_total_bytes=5_000)
    job_id = finished(store, "a")
    fill(store, job_id, 10_000)
    with pytest.raises(StorageLimitError):
        store.submit(URL, "new issue", "p", PROFILES, at(2))
    assert prune(store, 3, max_total_bytes=5_000) == [job_id]  # not approved: may go
    assert store.submit(URL, "new issue", "p", PROFILES, at(4)).duplicate is False


def test_submit_is_refused_when_the_disk_is_nearly_full(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "web", min_free_bytes=10**9, free_bytes=lambda path: 10**6)
    with pytest.raises(StorageLimitError, match="free disk space"):
        store.submit(URL, "issue", "p", PROFILES, at(0))
    assert store.job_ids() == []


def test_without_limits_submit_is_unchanged(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "web")
    job_id = finished(store, "a")
    fill(store, job_id, 100_000)
    assert store.submit(URL, "new", "p", PROFILES, at(1)).duplicate is False
