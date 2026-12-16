"""The web worker, end to end with the replay provider and a fake test runner.

Repositories are cloned from a local fixture through the real hardened clone path
(file protocol instead of https). No network, no API calls, no Docker here; the
Docker-backed variant is in tests/integration/test_web_docker.py.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from patchpilot.config import ConfigError, LLMConfig, PatchPilotConfig, load_config
from patchpilot.domain import TerminationReason
from patchpilot.llm.base import LLMProvider
from patchpilot.review.gate import approve, export_patch, review_state
from patchpilot.review.store import RunStore
from patchpilot.sandbox import docker_runner as dr
from patchpilot.web import github as gh
from patchpilot.web import worker as worker_module
from patchpilot.web.config import WebConfig, load_profiles, load_web_config, open_job_store
from patchpilot.web.github import CloneError, CloneLimits, CloneResult, GitHubRepo
from patchpilot.web.jobs import JobStore
from patchpilot.web.liveness import read_record, worker_liveness
from patchpilot.web.worker import Worker
from tests.helpers import FakeTestRunner, fake_result

ROOT = Path(__file__).resolve().parents[2]
DEMO_SCRIPT = ROOT / "configs" / "replay" / "agent_demo.json"
ISSUE = (ROOT / "tests" / "fixtures" / "sample_repo" / "ISSUE.md").read_text()
URL = "https://github.com/example/sample"
SENTINEL_KEY = "sk-ant-api03-SENTINEL-must-never-be-written-anywhere-0000000000"


def git(cwd: Path, *args: str) -> str:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(cwd),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }
    done = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, check=True)
    return done.stdout.decode().strip()


@pytest.fixture
def origin(tmp_path: Path) -> Path:
    repo = tmp_path / "origin"
    shutil.copytree(ROOT / "tests" / "fixtures" / "sample_repo", repo)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "sample")
    return repo


def web_config(tmp_path: Path, **settings: Any) -> WebConfig:
    return WebConfig.model_validate(
        {
            "web": {
                "jobs_dir": str(tmp_path / "web"),
                "pricing": str(ROOT / "configs" / "pricing.toml"),
                "min_free_bytes": 0,
                **settings,
            },
            "profiles": [
                {"name": "replay-demo", "label": "demo", "config": "unused.toml"},
                {"name": "replay-short", "label": "short", "config": "unused.toml"},
            ],
        }
    )


def replay_profile(script: Path) -> PatchPilotConfig:
    return PatchPilotConfig(llm=LLMConfig(provider="replay", replay_script=script))


class Harness:
    def __init__(self, tmp_path: Path, origin: Path, **overrides: Any) -> None:
        settings = overrides.pop("settings", {})
        self.web = web_config(tmp_path, **settings)
        self.store = JobStore(self.web.web.jobs_dir, max_active_jobs=5)
        self.origin = origin
        self.cleanups: list[str | None] = []
        self.runners: dict[str, FakeTestRunner] = {}
        short = tmp_path / "short.json"
        short.write_text(
            '{"name": "short", "steps": [{"kind": "response", "content": '
            '[{"type": "tool_call", "name": "list_files", "arguments": {}}]}]}'
        )
        profiles = {
            "replay-demo": replay_profile(DEMO_SCRIPT),
            "replay-short": replay_profile(short),
        }
        kwargs: dict[str, Any] = {
            "clone": self.clone,
            "make_test_runner": self.make_runner,
            "remove_containers": self.remove,
        }
        kwargs.update(overrides)
        self.worker = Worker(self.store, self.web, profiles, **kwargs)

    def clone(self, repo: GitHubRepo, dest: Path, limits: CloneLimits) -> CloneResult:
        assert (repo.owner, repo.name) == ("example", "sample")
        return gh._clone(f"file://{self.origin}", dest, limits, protocol="file")

    def make_runner(self, cfg: PatchPilotConfig, job_id: str) -> dr.TestRunner:
        runner = FakeTestRunner(
            [fake_result(dr.TestStatus.FAILED, failing=["test_calculator.py::test_add"])],
            default=fake_result(dr.TestStatus.PASSED),
        )
        self.runners[job_id] = runner
        return runner

    def remove(self, docker: str, job_id: str | None) -> int:
        self.cleanups.append(job_id)
        return 0

    def submit(self, profile: str = "replay-demo", issue: str = ISSUE) -> str:
        return self.store.submit(
            URL, issue, profile, self.web.profile_names, datetime.now(UTC)
        ).job_id


@pytest.fixture
def harness(tmp_path: Path, origin: Path) -> Harness:
    return Harness(tmp_path, origin)


# -- the happy path ----------------------------------------------------------------------


def test_a_replay_job_runs_end_to_end_and_reaches_the_review_gate(
    harness: Harness, tmp_path: Path
) -> None:
    origin_head = git(harness.origin, "rev-parse", "HEAD")
    origin_text = (harness.origin / "calculator.py").read_text()
    job_id = harness.submit()

    assert harness.worker.run_once() is True
    status = harness.store.status(job_id)
    assert status.state == "finished"
    assert status.termination_reason is TerminationReason.PATCH_SUBMITTED
    assert status.commit == origin_head
    assert status.steps == 7 and status.run_id and status.patch_sha256
    assert status.message == "Patch ready for review"

    # Progress events were recorded, structured only.
    kinds = [e.kind for e in harness.store.events(job_id)]
    assert kinds[0] == "run_started" and kinds[-1] == "run_finished"
    summaries = [e.test_summary for e in harness.store.events(job_id) if e.test_summary]
    assert [s.status for s in summaries] == [dr.TestStatus.FAILED, dr.TestStatus.PASSED]

    # The saved run is an ordinary RunStore directory: the existing gate applies.
    run = RunStore(harness.store.job_dir(job_id) / "run" / status.run_id)
    manifest = run.manifest()
    assert Path(manifest.source_repo) == (harness.store.job_dir(job_id) / "snapshot").resolve()
    assert manifest.patch_sha256 == status.patch_sha256
    assert review_state(run).status == "pending"
    approve(run, fingerprint=status.patch_sha256, reviewer="tester")
    assert review_state(run).status == "approved"
    out = tmp_path / "exported.patch"
    report = export_patch(run, out)
    assert out.read_text() == run.patch_text()
    assert report.files == ["calculator.py"]

    # Nothing was applied anywhere: origin and snapshot are unchanged.
    assert (harness.origin / "calculator.py").read_text() == origin_text
    assert git(harness.origin, "rev-parse", "HEAD") == origin_head
    snapshot = harness.store.job_dir(job_id) / "snapshot"
    assert (snapshot / "calculator.py").read_text() == origin_text
    assert git(snapshot, "status", "--porcelain") == ""
    # The working copy is gone; containers of the job were cleaned up.
    assert os.listdir(harness.store.tmp_dir) == []
    assert harness.cleanups == [job_id]


def test_a_run_without_a_patch_is_recorded_as_finished(harness: Harness) -> None:
    job_id = harness.submit(profile="replay-short")
    harness.worker.run_once()
    status = harness.store.status(job_id)
    assert (status.state, status.run_id, status.patch_sha256) == ("finished", None, None)
    assert status.termination_reason is TerminationReason.MODEL_ERROR  # script ran out
    # A model error says why, so a missing key or a rate limit can be told apart.
    assert status.message == (
        "No patch was submitted. The model call failed: replay_exhausted: Replay script "
        "'short' has no step for call 2 (it has 1 steps)"
    )
    assert (harness.store.job_dir(job_id) / "result.json").exists()
    assert not (harness.store.job_dir(job_id) / "run").exists()


def test_serve_until_idle_processes_the_queue_in_order(harness: Harness) -> None:
    first = harness.submit()
    second = harness.submit(profile="replay-short")
    harness.worker.serve(threading.Event(), until_idle=True)
    assert harness.store.status(first).state == "finished"
    assert harness.store.status(second).state == "finished"
    assert harness.cleanups == [first, second]  # serve() does not run start()


# -- failures ----------------------------------------------------------------------------


def test_a_clone_failure_fails_the_job(harness: Harness) -> None:
    def failing_clone(repo: GitHubRepo, dest: Path, limits: CloneLimits) -> CloneResult:
        raise CloneError("Repository is larger than 10 bytes")

    harness.worker._clone = failing_clone
    job_id = harness.submit()
    harness.worker.run_once()
    status = harness.store.status(job_id)
    assert (status.state, status.error_code) == ("failed", "clone_failed")
    assert status.message == "Repository is larger than 10 bytes"
    assert harness.runners == {}


def test_low_disk_space_refuses_the_job_before_cloning(harness: Harness) -> None:
    harness.worker._free_bytes = lambda path: 0
    harness.worker.settings = harness.web.web.model_copy(update={"min_free_bytes": 1})
    job_id = harness.submit()
    harness.worker.run_once()
    status = harness.store.status(job_id)
    assert (status.state, status.error_code) == ("failed", "storage_limit")
    assert not (harness.store.job_dir(job_id) / "snapshot").exists()


def test_a_profile_removed_from_the_config_fails_the_job(harness: Harness) -> None:
    job_id = harness.submit()
    del harness.worker.profiles["replay-demo"]
    harness.worker.run_once()
    status = harness.store.status(job_id)
    assert (status.state, status.error_code) == ("failed", "setup_failed")


def test_a_paid_profile_without_a_key_fails_with_a_clear_message(
    tmp_path: Path, origin: Path
) -> None:
    harness = Harness(tmp_path, origin)
    harness.worker.profiles["replay-demo"] = PatchPilotConfig.model_validate(
        {"llm": {"provider": "anthropic"}, "agent": {"max_cost_usd": 1.0}}
    )
    job_id = harness.submit()
    harness.worker.run_once()  # ANTHROPIC_API_KEY is removed for every test
    status = harness.store.status(job_id)
    assert (status.state, status.error_code) == ("failed", "setup_failed")
    assert "ANTHROPIC_API_KEY" in status.message
    assert harness.runners == {}  # no test runner, so no container was ever started


def test_an_internal_error_is_contained_and_cleaned_up(harness: Harness) -> None:
    def broken_runner(cfg: PatchPilotConfig, job_id: str) -> dr.TestRunner:
        raise RuntimeError("bug with /secret/path in it")

    harness.worker._make_test_runner = broken_runner
    job_id = harness.submit()
    harness.worker.run_once()
    status = harness.store.status(job_id)
    assert (status.state, status.error_code) == ("failed", "internal_error")
    assert "secret" not in status.message
    assert harness.cleanups == [job_id]
    assert os.listdir(harness.store.tmp_dir) == []


# -- cancel ------------------------------------------------------------------------------


def test_cancel_during_a_run_stops_it_at_the_next_check(harness: Harness) -> None:
    job_id = harness.submit()

    class CancellingRunner(FakeTestRunner):
        def run(self, workspace: Path, targets: Any) -> dr.TestRunResult:
            harness.store.request_cancel(job_id, datetime.now(UTC))
            return super().run(workspace, targets)

    def make(cfg: PatchPilotConfig, jid: str) -> dr.TestRunner:
        runner = CancellingRunner(default=fake_result(dr.TestStatus.FAILED))
        harness.runners[jid] = runner
        return runner

    harness.worker._make_test_runner = make
    harness.worker.run_once()
    status = harness.store.status(job_id)
    assert status.state == "cancelled"
    assert status.steps == 4  # the run_tests step; nothing after it ran
    assert len(harness.runners[job_id].calls) == 1
    assert not (harness.store.job_dir(job_id) / "run").exists()
    assert harness.cleanups == [job_id]
    assert os.listdir(harness.store.tmp_dir) == []


def test_cancel_after_clone_never_starts_the_agent(harness: Harness) -> None:
    job_id = harness.submit()
    real_clone = harness.clone

    def clone_then_cancel(repo: GitHubRepo, dest: Path, limits: CloneLimits) -> CloneResult:
        result = real_clone(repo, dest, limits)
        harness.store.request_cancel(job_id, datetime.now(UTC))
        return result

    harness.worker._clone = clone_then_cancel
    harness.worker.run_once()
    assert harness.store.status(job_id).state == "cancelled"
    assert harness.runners == {}
    assert harness.store.events(job_id) == []


def test_cancel_current_stops_the_running_job_without_file_io(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = harness.submit()

    def make(cfg: PatchPilotConfig, jid: str) -> dr.TestRunner:
        # What the worker's signal handler does. It may run while the main thread
        # holds a job lock, so it must not touch the job store at all.
        with monkeypatch.context() as m:
            m.setattr(JobStore, "update", lambda *a, **k: pytest.fail("file I/O"))
            m.setattr(JobStore, "request_cancel", lambda *a, **k: pytest.fail("file I/O"))
            harness.worker.cancel_current()
        return FakeTestRunner(default=fake_result(dr.TestStatus.PASSED))

    harness.worker._make_test_runner = make
    harness.worker.run_once()
    status = harness.store.status(job_id)
    assert (status.state, status.steps) == ("cancelled", 0)
    assert status.message == "Cancelled because the worker was stopped"


# -- crash recovery, heartbeat -----------------------------------------------------------


def test_start_recovers_after_a_crashed_worker(harness: Harness) -> None:
    job_id = harness.submit()
    harness.store.claim_next(datetime.now(UTC), worker_pid=os.getpid())  # "crashed" mid-job
    leftover = harness.store.tmp_dir / "patchpilot-ws-old" / "repo"
    leftover.mkdir(parents=True)
    harness.worker.start()
    status = harness.store.status(job_id)
    assert (status.state, status.error_code) == ("failed", "worker_lost")
    assert os.listdir(harness.store.tmp_dir) == []
    assert harness.cleanups == [None]  # every web-job container, not one job's


def test_serve_fails_a_job_claimed_by_an_earlier_worker_instance(harness: Harness) -> None:
    """The old claim has this process's (live) PID and a fresh heartbeat, so only the
    instance id shows that the worker which claimed it is not the one running now."""
    job_id = harness.submit()
    harness.store.claim_next(datetime.now(UTC), os.getpid(), "f" * 32)
    harness.worker.serve(threading.Event(), until_idle=True)
    status = harness.store.status(job_id)
    assert (status.state, status.error_code) == ("failed", "worker_lost")


def test_jobs_record_the_claiming_worker_instance(harness: Harness) -> None:
    job_id = harness.submit()
    harness.worker.run_once()
    assert harness.store.status(job_id).worker_instance == harness.worker.instance_id


def test_the_worker_beacon_is_visible_while_serving(harness: Harness) -> None:
    with harness.worker.beacon():
        record = read_record(harness.store)
        assert record is not None and record.instance_id == harness.worker.instance_id
        state = worker_liveness(
            harness.store, datetime.now(UTC), stale_after_s=harness.web.web.stale_after_s
        ).state
        assert state == "running"
    assert read_record(harness.store) is None


def test_the_heartbeat_advances_while_a_job_runs(tmp_path: Path, origin: Path) -> None:
    harness = Harness(tmp_path, origin, settings={"heartbeat_s": 0.05, "stale_after_s": 1.0})
    job_id = harness.submit()
    beats: list[datetime | None] = []

    class SlowRunner(FakeTestRunner):
        def run(self, workspace: Path, targets: Any) -> dr.TestRunResult:
            beats.append(harness.store.status(job_id).heartbeat_at)
            time.sleep(0.3)
            beats.append(harness.store.status(job_id).heartbeat_at)
            return super().run(workspace, targets)

    harness.worker._make_test_runner = lambda cfg, jid: SlowRunner(
        [fake_result(dr.TestStatus.FAILED)], default=fake_result(dr.TestStatus.PASSED)
    )
    harness.worker.run_once()
    assert beats[0] is not None and beats[1] is not None and beats[1] > beats[0]
    assert harness.store.status(job_id).state == "finished"


# -- secrets -----------------------------------------------------------------------------


def test_the_api_key_is_never_written_to_job_records(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", SENTINEL_KEY)
    job_id = harness.submit()
    harness.worker.run_once()
    assert harness.store.status(job_id).state == "finished"
    for directory, _dirs, files in os.walk(harness.store.root):
        for name in files:
            assert SENTINEL_KEY.encode() not in Path(directory, name).read_bytes()


def test_providers_are_created_from_the_profile_only(harness: Harness) -> None:
    seen: list[LLMConfig] = []

    def make_provider(config: LLMConfig) -> LLMProvider:
        seen.append(config)
        raise ConfigError("stop here")

    harness.worker._make_provider = make_provider
    harness.submit()
    harness.worker.run_once()
    assert seen == [harness.worker.profiles["replay-demo"].llm]


# -- profiles (W7) -----------------------------------------------------------------------


def test_the_shipped_web_config_and_profiles_load() -> None:
    web = load_web_config(ROOT / "configs" / "web.toml")
    cwd = os.getcwd()
    try:
        os.chdir(ROOT)
        profiles = load_profiles(web)
    finally:
        os.chdir(cwd)
    assert web.profile_names == ["replay-demo", "claude-opus", "openrouter-free"]
    assert profiles["replay-demo"].llm.provider == "replay"
    paid = profiles["claude-opus"]
    assert paid.llm.provider == "anthropic" and paid.agent.max_cost_usd is not None
    free = profiles["openrouter-free"]
    assert free.llm.provider == "openrouter" and free.llm.model.endswith(":free")
    assert free.agent.max_cost_usd is not None


def test_a_paid_profile_without_a_cost_limit_is_refused(tmp_path: Path) -> None:
    profile = tmp_path / "paid.toml"
    profile.write_text('[llm]\nprovider = "anthropic"\n')
    web = WebConfig.model_validate(
        {"profiles": [{"name": "paid", "label": "Paid", "config": str(profile)}]}
    )
    with pytest.raises(ConfigError, match="max_cost_usd"):
        load_profiles(web)


@pytest.mark.parametrize(
    "profiles",
    [
        [],
        [{"name": "Bad Name", "label": "x", "config": "a.toml"}],
        [
            {"name": "a", "label": "x", "config": "a.toml"},
            {"name": "a", "label": "y", "config": "b.toml"},
        ],
        [{"name": "a", "label": "x", "config": "a.toml", "model": "free-text"}],
    ],
)
def test_invalid_profile_lists_are_refused(profiles: list[dict[str, str]]) -> None:
    with pytest.raises(ValueError):
        WebConfig.model_validate({"profiles": profiles})


def test_stale_timeout_must_cover_several_heartbeats() -> None:
    with pytest.raises(ValueError, match="stale_after_s"):
        WebConfig.model_validate(
            {
                "web": {"heartbeat_s": 10, "stale_after_s": 20},
                "profiles": [{"name": "a", "label": "x", "config": "a.toml"}],
            }
        )


def test_the_shipped_web_config_sets_exports_and_ui_port() -> None:
    settings = load_web_config(ROOT / "configs" / "web.toml").web
    assert settings.exports_dir == Path("~/PatchPilot-exports")
    assert settings.exports_path == Path("~/PatchPilot-exports").expanduser().resolve()
    assert settings.ui_port == 8502


@pytest.mark.parametrize(
    ("jobs", "exports"),
    [("/srv/jobs", "/srv/jobs"), ("/srv/jobs", "/srv/jobs/exports"), ("/srv/a/jobs", "/srv/a")],
)
def test_exports_and_jobs_directories_must_be_separate(jobs: str, exports: str) -> None:
    with pytest.raises(ValueError, match="exports_dir and jobs_dir"):
        WebConfig.model_validate(
            {
                "web": {"jobs_dir": jobs, "exports_dir": exports},
                "profiles": [{"name": "a", "label": "x", "config": "a.toml"}],
            }
        )


@pytest.mark.parametrize("port", [0, 80, 1023, 65536])
def test_the_ui_port_must_be_unprivileged(port: int) -> None:
    with pytest.raises(ValueError):
        WebConfig.model_validate(
            {"web": {"ui_port": port}, "profiles": [{"name": "a", "label": "x", "config": "a"}]}
        )


def test_open_job_store_applies_the_storage_limits(tmp_path: Path) -> None:
    settings = web_config(tmp_path, max_total_bytes=1234, min_free_bytes=99).web
    store = open_job_store(settings)
    assert store.root == settings.jobs_path
    assert (store.max_total_bytes, store.min_free_bytes) == (1234, 99)


def test_load_config_of_the_demo_profile_matches_the_script() -> None:
    cwd = os.getcwd()
    try:
        os.chdir(ROOT)
        cfg = load_config(Path("configs/web/replay-demo.toml"))
    finally:
        os.chdir(cwd)
    assert cfg.llm.replay_script == Path("configs/replay/agent_demo.json")


# -- container cleanup -------------------------------------------------------------------


def test_remove_job_containers_only_targets_web_job_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "docker.log"
    fake = tmp_path / "bin" / "fake-docker"
    fake.parent.mkdir()
    fake.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> {log}\n'
        'if [ "$1" = ps ]; then\n'
        "  echo 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef\n"
        "  echo '--privileged'\n"
        "  echo 'not-an-id'\n"
        "fi\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")
    job = "0" * 32
    assert worker_module.remove_job_containers("fake-docker", job) == 1
    lines = log.read_text().splitlines()
    assert lines[0] == f"ps -aq --no-trunc --filter label=patchpilot.web-job={job}"
    assert lines[1] == "rm -f " + "0123456789abcdef" * 4
    log.unlink()
    worker_module.remove_job_containers("fake-docker", None)
    assert log.read_text().splitlines()[0].endswith("--filter label=patchpilot.web-job")


def test_container_cleanup_without_docker_is_a_no_op() -> None:
    assert worker_module.remove_job_containers("no-such-docker-binary", None) == 0
