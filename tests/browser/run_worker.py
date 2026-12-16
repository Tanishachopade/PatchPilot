"""Test-only worker for the browser end-to-end test.

It is the real `Worker` (real replay provider, real Docker test runner with the
sandbox unchanged, real liveness beacon and signal handling), except for one
substitution: the clone step reads a local origin repository over file:// instead of
github.com, because the scripted demo run only fits the sample repository. The real
GitHub clone is covered by the opt-in network test.

Usage: python tests/browser/run_worker.py WEB_TOML ORIGIN_DIR   (from the repo root)
"""

from __future__ import annotations

import os
import signal
import sys
import tempfile
import threading
from pathlib import Path

from patchpilot.web import github as gh
from patchpilot.web.config import load_profiles, load_web_config, open_job_store
from patchpilot.web.github import CloneLimits, CloneResult, GitHubRepo
from patchpilot.web.worker import Worker


def main(web_toml: Path, origin: Path) -> int:
    web = load_web_config(web_toml)
    store = open_job_store(web.web)
    lock = store.try_worker_lock()
    if lock is None:
        print("another worker is running", file=sys.stderr)
        return 2

    def clone(repo: GitHubRepo, dest: Path, limits: CloneLimits) -> CloneResult:
        if (repo.owner, repo.name) != ("example", "sample"):
            raise gh.CloneError("this test worker only serves example/sample")
        return gh._clone(f"file://{origin}", dest, limits, protocol="file")

    tempfile.tempdir = str(store.tmp_dir)
    worker = Worker(store, web, load_profiles(web), clone=clone)
    stop = threading.Event()

    def on_signal(signum: int, _frame: object) -> None:
        stop.set()
        worker.cancel_current()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    print("worker ready", flush=True)
    try:
        with worker.beacon():
            worker.start()
            worker.serve(stop)
    finally:
        os.close(lock)
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), Path(sys.argv[2])))
