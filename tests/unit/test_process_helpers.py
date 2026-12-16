"""Regression tests for the cross-process test helpers (`tests/process_helpers.py`).

The export-versus-prune test once hung for 60 s and then failed with `queue.Empty`
on WSL with the repository on `/mnt/<drive>`: its spawned child imported a test
module, which pulled in the whole agent and the Anthropic SDK, and on that slow
filesystem the import alone took longer than the parent waited. A child that failed
was also only ever visible as that timeout. These tests keep both from coming back.
"""

from __future__ import annotations

import json
import multiprocessing
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests import process_helpers

ROOT = Path(__file__).resolve().parents[2]
HEAVY = ("anthropic", "httpx2", "streamlit", "patchpilot.agent.loop", "patchpilot.llm.factory")


def test_the_child_entry_module_stays_light() -> None:
    """What a spawned child must import before it can run: a few hundred modules, never
    the SDKs (thousands of files, slow to import from a DrvFS mount)."""
    code = (
        "import json, sys; before = set(sys.modules); import tests.process_helpers; "
        "print(json.dumps(sorted(set(sys.modules) - before)))"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True
    )
    loaded = json.loads(done.stdout)
    assert "patchpilot.web.jobs" in loaded
    for name in HEAVY:
        assert name not in loaded, f"{name} is imported by the child entry module"
    assert len(loaded) < 1000


def test_a_crashing_child_is_reported_with_its_traceback_at_once() -> None:
    ctx = multiprocessing.get_context("spawn")
    out = ctx.Queue()
    child = ctx.Process(target=process_helpers.fail_immediately, args=(out,))
    started = time.monotonic()
    child.start()
    with pytest.raises(AssertionError, match="deliberate failure in the child process"):
        process_helpers.collect(out, child, timeout_s=60)
    child.join(10)
    assert child.exitcode != 0
    assert time.monotonic() - started < 30  # not the full timeout


def test_a_child_that_ends_without_reporting_is_reported_at_once() -> None:
    ctx = multiprocessing.get_context("spawn")
    out = ctx.Queue()
    child = ctx.Process(target=process_helpers.exit_silently)
    started = time.monotonic()
    child.start()
    with pytest.raises(AssertionError, match=r"exited \(exit code 0\) without reporting"):
        process_helpers.collect(out, child, timeout_s=60)
    assert time.monotonic() - started < 30


def test_a_child_that_dies_before_it_is_ready_is_reported_at_once() -> None:
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    child = ctx.Process(target=process_helpers.exit_silently)
    started = time.monotonic()
    child.start()
    with pytest.raises(AssertionError, match=r"exited .* before it was ready"):
        process_helpers.wait_until_ready(ready, child, timeout_s=60)
    assert time.monotonic() - started < 30


def test_the_pruners_budget_starts_in_the_child_and_it_always_reports(tmp_path: Path) -> None:
    """With nothing to remove, the pruner keeps trying for its whole budget, then
    reports an empty result instead of hanging."""
    from patchpilot.web.jobs import JobStore

    store = JobStore(tmp_path / "web")
    ctx = multiprocessing.get_context("spawn")
    out, ready, attempts = ctx.Queue(), ctx.Event(), ctx.Value("i", 0)
    child = ctx.Process(
        target=process_helpers.prune_until_removed,
        args=(str(store.root), "0" * 32, 0.5, attempts, ready, out),
    )
    child.start()
    process_helpers.wait_until_ready(ready, child, timeout_s=60)
    result = process_helpers.collect(out, child, timeout_s=60)
    child.join(10)
    assert child.exitcode == 0
    assert result == {"removed": [], "removed_at": None}
    assert attempts.value >= 1


def test_a_pruner_with_an_unusable_store_reports_its_error(tmp_path: Path) -> None:
    ctx = multiprocessing.get_context("spawn")
    out, ready, attempts = ctx.Queue(), ctx.Event(), ctx.Value("i", 0)
    missing = tmp_path / "file-not-a-directory"
    missing.write_text("x")
    child = ctx.Process(
        target=process_helpers.prune_until_removed,
        args=(str(missing), "0" * 32, 5.0, attempts, ready, out),
    )
    child.start()
    with pytest.raises(AssertionError, match="the child process failed"):
        process_helpers.collect(out, child, timeout_s=60)
    child.join(10)
    assert child.exitcode != 0
