"""The web worker with the real Docker sandbox. Skipped when Docker or the sandbox image
is unavailable, unless PATCHPILOT_REQUIRE_DOCKER=1, in which case they fail instead."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from patchpilot.config import LLMConfig, PatchPilotConfig, SandboxConfig
from patchpilot.domain import TerminationReason
from patchpilot.web import github as gh
from patchpilot.web import worker as worker_module
from patchpilot.web.github import CloneLimits, CloneResult, GitHubRepo
from patchpilot.web.jobs import JobStore
from patchpilot.web.worker import JOB_LABEL, Worker
from tests.integration.test_docker_sandbox import _docker_ready
from tests.unit.test_web_worker import DEMO_SCRIPT, ISSUE, ROOT, URL, git, web_config

pytestmark = pytest.mark.docker
IMAGE = SandboxConfig().image


@pytest.fixture
def docker_ok() -> None:
    reason = _docker_ready()
    if reason is not None:
        if os.environ.get("PATCHPILOT_REQUIRE_DOCKER") == "1":
            pytest.fail(f"PATCHPILOT_REQUIRE_DOCKER=1 but {reason}")
        pytest.skip(reason)


def containers(label: str) -> list[str]:
    done = subprocess.run(
        ["docker", "ps", "-aq", "--filter", f"label={label}"],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.split()


@pytest.fixture
def origin(tmp_path: Path) -> Path:
    repo = tmp_path / "origin"
    shutil.copytree(ROOT / "tests" / "fixtures" / "sample_repo", repo)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "sample")
    return repo


@pytest.fixture
def private_tmp(tmp_path: Path) -> Iterator[None]:
    """What `patchpilot worker` does: working copies below the jobs directory."""
    previous = tempfile.tempdir
    yield
    tempfile.tempdir = previous


def make_worker(tmp_path: Path, origin: Path, script: Path) -> tuple[Worker, JobStore]:
    web = web_config(tmp_path)
    store = JobStore(web.web.jobs_dir)
    tempfile.tempdir = str(store.tmp_dir)

    def clone(repo: GitHubRepo, dest: Path, limits: CloneLimits) -> CloneResult:
        return gh._clone(f"file://{origin}", dest, limits, protocol="file")

    profile = PatchPilotConfig(
        llm=LLMConfig(provider="replay", replay_script=script),
        sandbox=SandboxConfig(test_timeout_s=120, memory_mb=512),
    )
    worker = Worker(store, web, {"replay-demo": profile, "replay-short": profile}, clone=clone)
    return worker, store


def test_a_web_job_runs_in_the_real_sandbox_and_leaves_no_container(
    tmp_path: Path,
    origin: Path,
    docker_ok: None,
    private_tmp: None,
) -> None:
    worker, store = make_worker(tmp_path, origin, DEMO_SCRIPT)
    job_id = store.submit(URL, ISSUE, "replay-demo", ["replay-demo"], datetime.now(UTC)).job_id
    worker.start()
    assert worker.run_once()
    status = store.status(job_id)
    assert status.state == "finished", status
    assert status.termination_reason is TerminationReason.PATCH_SUBMITTED
    summaries = [e.test_summary for e in store.events(job_id) if e.test_summary]
    assert [s.status.value for s in summaries] == ["failed", "passed"]
    assert containers(f"{JOB_LABEL}={job_id}") == []
    assert os.listdir(store.tmp_dir) == []


def test_sandbox_containers_carry_the_job_label(
    tmp_path: Path,
    origin: Path,
    docker_ok: None,
    private_tmp: None,
) -> None:
    (origin / "test_slow.py").write_text("import time\n\ndef test_slow():\n    time.sleep(4)\n")
    git(origin, "add", "-A")
    git(origin, "commit", "-q", "-m", "slow")
    script = tmp_path / "tests-only.json"
    script.write_text(
        '{"name": "t", "steps": [{"kind": "response", "content": [{"type": "tool_call", '
        '"name": "run_tests", "arguments": {"targets": ["test_slow.py"]}}]}]}'
    )
    worker, store = make_worker(tmp_path, origin, script)
    job_id = store.submit(URL, "slow", "replay-demo", ["replay-demo"], datetime.now(UTC)).job_id
    seen: list[str] = []
    thread = threading.Thread(target=worker.run_once)
    thread.start()
    deadline = time.monotonic() + 60
    while thread.is_alive() and time.monotonic() < deadline and not seen:
        seen = containers(f"{JOB_LABEL}={job_id}")
        time.sleep(0.2)
    thread.join(120)
    assert seen, "no container with the job label was seen while tests ran"
    assert containers(f"{JOB_LABEL}={job_id}") == []
    assert store.status(job_id).state == "finished"


def test_leftover_containers_of_web_jobs_are_removed_and_others_kept(
    docker_ok: None,
) -> None:
    job = uuid.uuid4().hex
    common = ["docker", "run", "-d", "--network", "none", "--entrypoint", "sleep"]
    web_job = subprocess.run(
        [*common[:3], "--label", f"{JOB_LABEL}={job}", *common[3:], IMAGE, "120"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip
    other = subprocess.run(
        [*common[:3], "--label", "patchpilot=test-run", *common[3:], IMAGE, "120"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip
    try:
        assert worker_module.remove_job_containers("docker", job) == 1
        assert containers(f"{JOB_LABEL}={job}") == []
        running = subprocess.run(
            ["docker", "ps", "-q", "--no-trunc"], capture_output=True, text=True, check=True
        ).stdout.split()
        assert other in running  # a CLI or evaluation run's container is untouched
        assert web_job not in running
    finally:
        subprocess.run(["docker", "rm", "-f", web_job, other], capture_output=True, check=False)
