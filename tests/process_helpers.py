"""Child-process entry points and result collection for the cross-process tests.

A `spawn` child starts a fresh interpreter and imports the module that defines its
target function before it can do anything. Keep this module LIGHT: it imports only
the standard library and `patchpilot.web.jobs`. A target defined in a test module
drags in everything that module imports; for `test_web_review` that is the whole
agent and the Anthropic SDK (about 4,000 modules instead of about 400). On a
filesystem with a high per-file cost, such as WSL's `/mnt/<drive>` (DrvFS), that
import alone outlasted the parent's 60 s wait, so the child never reported and the
test failed with `queue.Empty` (see `test_process_helpers.py`).

Every child reports through a queue as `("ok", value)` or `("error", traceback)`,
and `collect` watches the child process while it waits, so a crash or an early exit
is reported at once, with the child's traceback, instead of as a timeout.
"""

from __future__ import annotations

import queue
import time
import traceback
from datetime import UTC, datetime, timedelta
from multiprocessing.process import BaseProcess
from multiprocessing.sharedctypes import Synchronized
from multiprocessing.synchronize import Event
from pathlib import Path
from typing import Any

from patchpilot.web.jobs import JobStore


def prune_until_removed(
    root: str,
    job_id: str,
    budget_s: float,
    attempts: Synchronized,  # type: ignore[type-arg]
    ready: Event,
    out: Any,
) -> None:
    """Prune as hard as possible (far past retention, a 1-byte storage limit) until
    JOB_ID is removed or BUDGET_S has passed. The budget starts once this process is
    running, not when the parent started it, so a slow start cannot use it up.
    Reports ("ok", {"removed": [...], "removed_at": iso-time or None}).
    """
    try:
        store = JobStore(Path(root))
        later = datetime.now(UTC) + timedelta(days=365)
        deadline = time.monotonic() + budget_s
        ready.set()
        removed: list[str] = []
        while time.monotonic() < deadline:
            removed = store.prune(later, retention_days=7, max_total_bytes=1)
            with attempts.get_lock():
                attempts.value += 1
            if job_id in removed:
                break
        removed_at = datetime.now(UTC).isoformat() if job_id in removed else None
        out.put(("ok", {"removed": removed, "removed_at": removed_at}))
    except BaseException:
        out.put(("error", traceback.format_exc()))
        raise


def fail_immediately(out: Any) -> None:
    """A child that crashes (for the test that failures are reported clearly)."""
    try:
        raise RuntimeError("deliberate failure in the child process")
    except BaseException:
        out.put(("error", traceback.format_exc()))
        raise


def exit_silently() -> None:
    """A child that ends without reporting anything."""


def wait_until_ready(ready: Event, process: BaseProcess, timeout_s: float) -> None:
    """Wait for the child to signal that it is running; fail at once if it dies."""
    deadline = time.monotonic() + timeout_s
    while not ready.wait(0.05):
        if not process.is_alive():
            raise AssertionError(
                f"the child process exited (exit code {process.exitcode}) before it was ready"
            )
        if time.monotonic() > deadline:
            raise AssertionError(f"the child process was not ready after {timeout_s:.0f}s")


def collect(out: Any, process: BaseProcess, timeout_s: float) -> Any:
    """The child's reported value. Raises AssertionError with the child's traceback if
    it failed, or with its exit code if it ended without reporting."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            kind, value = out.get(timeout=0.1)
        except queue.Empty:
            if not process.is_alive():
                try:  # it may have reported just before exiting
                    kind, value = out.get(timeout=1.0)
                except queue.Empty:
                    raise AssertionError(
                        f"the child process exited (exit code {process.exitcode}) "
                        "without reporting a result"
                    ) from None
            elif time.monotonic() > deadline:
                raise AssertionError(
                    f"the child process is still running after {timeout_s:.0f}s "
                    "and has not reported a result"
                ) from None
            else:
                continue
        if kind == "error":
            raise AssertionError(f"the child process failed:\n{value}")
        return value
