"""The web worker: takes jobs from the queue one at a time and runs the agent (W3).

This is the only web process that holds the LLM API key and the only one that
starts Docker containers. The browser-facing UI process only writes requests to
the queue and reads results.

For each job:
  1. check free disk space, then shallow-clone the repository into the job's
     `snapshot/` (hardened, size-limited; see `web.github`);
  2. create a separate working copy of the snapshot (`Workspace.create`, unchanged);
  3. run the agent through the same service the CLI uses (`agent.service.run_agent`),
     with the job's model profile, a Docker test runner whose containers carry the
     job's label, a progress observer and a cancel check;
  4. save the result: a submitted patch goes to `run/` as an ordinary RunStore
     directory (review and export use the existing fingerprint-checked gate, and
     nothing is applied, committed or pushed), anything else to `result.json`;
  5. always: delete the working copy, remove any container left with the job's
     label, stop the heartbeat.

At start the worker (holding the single-worker lock) marks jobs a crashed worker
left behind as failed, removes leftover working copies and leftover containers of
web jobs, and prunes old finished jobs. For its whole life it keeps `worker.json`
fresh (`beacon()`, see `web.liveness`) so the UI can tell whether it is running.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import threading
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from patchpilot.agent.progress import AgentCancelled, ProgressEvent
from patchpilot.agent.result import AgentResult, AgentTask
from patchpilot.agent.service import price_table_or_empty, run_agent
from patchpilot.config import ConfigError, LLMConfig, PatchPilotConfig
from patchpilot.domain import TerminationReason
from patchpilot.llm.base import LLMProvider
from patchpilot.llm.errors import LLMError
from patchpilot.llm.factory import create_provider
from patchpilot.review.store import RunStore
from patchpilot.sandbox.docker_runner import (
    DockerTestRunner,
    TestRunner,
    docker_cli_env,
    run_capped,
)
from patchpilot.sandbox.workspace import Workspace, WorkspaceError
from patchpilot.web.config import WebConfig
from patchpilot.web.github import (
    CloneError,
    CloneLimits,
    CloneResult,
    GitHubRepo,
    clone_github_repo,
)
from patchpilot.web.jobs import JobRequest, JobStore, utc_now
from patchpilot.web.liveness import WorkerBeacon

logger = logging.getLogger(__name__)

JOB_LABEL = "patchpilot.web-job"
_CONTAINER_ID = re.compile(r"[0-9a-f]{12,64}")
_PRUNE_EVERY_S = 300.0

Cloner = Callable[[GitHubRepo, Path, CloneLimits], CloneResult]
TestRunnerFactory = Callable[[PatchPilotConfig, str], TestRunner]
ProviderFactory = Callable[[LLMConfig], LLMProvider]


def docker_test_runner(cfg: PatchPilotConfig, job_id: str) -> TestRunner:
    """The sandbox runner, unchanged, with the job's label on its containers."""
    return DockerTestRunner(cfg.sandbox, labels={JOB_LABEL: job_id})


def remove_job_containers(docker_binary: str, job_id: str | None = None) -> int:
    """Force-remove containers labelled as web jobs (all of them, or JOB_ID's).
    Returns how many were removed. Docker being unavailable is logged, not raised."""
    if shutil.which(docker_binary) is None:
        return 0
    label = JOB_LABEL if job_id is None else f"{JOB_LABEL}={job_id}"
    listed = run_capped(
        [docker_binary, "ps", "-aq", "--no-trunc", "--filter", f"label={label}"],
        30.0,
        docker_cli_env(),
    )
    if listed.exit_code != 0:
        logger.warning("Could not list leftover containers: %s", listed.output.strip()[-300:])
        return 0
    ids = [i for i in listed.output.split() if _CONTAINER_ID.fullmatch(i)]
    if not ids:
        return 0
    removed = run_capped([docker_binary, "rm", "-f", *ids], 60.0, docker_cli_env())
    if removed.exit_code != 0:
        logger.warning("Could not remove containers: %s", removed.output.strip()[-300:])
        return 0
    logger.info("Removed %d leftover container(s) of web jobs", len(ids))
    return len(ids)


class _Heartbeat:
    def __init__(
        self, store: JobStore, job_id: str, interval_s: float, now: Callable[[], datetime]
    ):
        self._store, self._job_id, self._interval, self._now = store, job_id, interval_s, now
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._beat, name="patchpilot-heartbeat", daemon=True)

    def __enter__(self) -> _Heartbeat:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join()

    def _beat(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self._store.heartbeat(self._job_id, self._now())
            except Exception:
                logger.exception("Heartbeat for job %s failed", self._job_id)


def _no_patch_message(result: AgentResult) -> str:
    """Why a run ended without a patch. A model error carries the provider's reason
    (our own text plus the provider's short message; never a key), so the user can
    tell a missing key, a rate limit or an unavailable model apart."""
    if result.termination_reason is TerminationReason.MODEL_ERROR:
        return f"No patch was submitted. The model call failed: {result.termination_detail}"[:500]
    return "No patch was submitted"


class Worker:
    def __init__(
        self,
        store: JobStore,
        web: WebConfig,
        profiles: dict[str, PatchPilotConfig],
        *,
        docker_binary: str = "docker",
        clone: Cloner = clone_github_repo,
        make_test_runner: TestRunnerFactory = docker_test_runner,
        make_provider: ProviderFactory = create_provider,
        remove_containers: Callable[[str, str | None], int] = remove_job_containers,
        free_bytes: Callable[[Path], int] = lambda path: shutil.disk_usage(path).free,
        now: Callable[[], datetime] = utc_now,
    ) -> None:
        self.store = store
        self.web = web
        self.settings = web.web
        self.profiles = profiles
        self._docker = docker_binary
        self._clone = clone
        self._make_test_runner = make_test_runner
        self._make_provider = make_provider
        self._remove_containers = remove_containers
        self._free_bytes = free_bytes
        self._now = now
        self._pid = os.getpid()
        # Recorded on every job this worker claims, and in worker.json.
        self.instance_id = uuid.uuid4().hex
        self._current: str | None = None
        # Set by a signal handler, so it must not do file I/O or take locks: the main
        # thread may hold a job lock when the signal arrives.
        self._interrupted = threading.Event()
        self._last_prune: datetime | None = None

    # -- lifecycle ----------------------------------------------------------------------

    def start(self) -> None:
        """Clean up after a previous worker. Call while holding the worker lock."""
        lost = self.store.recover_stale(
            self._now(), stale_after_s=self.settings.stale_after_s, claims_are_dead=True
        )
        if lost:
            logger.warning("Marked %d job(s) of a stopped worker as failed", len(lost))
        self.store.clear_tmp()
        self._remove_containers(self._docker, None)
        self._prune()

    def beacon(self) -> WorkerBeacon:
        """The liveness record writer; enter it before `start()`, leave it on exit."""
        return WorkerBeacon(
            self.store,
            interval_s=self.settings.heartbeat_s,
            now=self._now,
            current_job=lambda: self._current,
            instance_id=self.instance_id,
            pid=self._pid,
        )

    def serve(self, stop: threading.Event, *, until_idle: bool = False) -> None:
        """Process jobs until STOP is set (or, with UNTIL_IDLE, until the queue is empty)."""
        while not stop.is_set():
            self.store.recover_stale(
                self._now(),
                stale_after_s=self.settings.stale_after_s,
                live_instance=self.instance_id,
            )
            if self._last_prune is None or (
                (self._now() - self._last_prune).total_seconds() > _PRUNE_EVERY_S
            ):
                self._prune()
            if not self.run_once():
                if until_idle:
                    return
                stop.wait(self.settings.poll_s)

    def cancel_current(self) -> None:
        """Ask the job in progress (if any) to stop at its next step or tool call.
        Safe to call from a signal handler: it only sets an in-memory flag."""
        self._interrupted.set()

    def _should_cancel(self, job_id: str) -> bool:
        return self._interrupted.is_set() or self.store.cancel_requested(job_id)

    def _cancel_message(self) -> str:
        if self._interrupted.is_set():
            return "Cancelled because the worker was stopped"
        return "Cancelled by request"

    def run_once(self) -> bool:
        request = self.store.claim_next(self._now(), self._pid, self.instance_id)
        if request is None:
            return False
        self._current = request.job_id
        try:
            self.process(request)
        finally:
            self._current = None
        return True

    # -- one job ------------------------------------------------------------------------

    def process(self, request: JobRequest) -> None:
        job_id = request.job_id
        store = self.store
        with _Heartbeat(store, job_id, self.settings.heartbeat_s, self._now):
            try:
                self._process(request)
            except Exception:
                # A PatchPilot bug. The details go to the worker log only.
                logger.exception("Job %s failed with an internal error", job_id)
                self._fail(job_id, "internal_error", "Internal error; see the worker log")
            finally:
                try:
                    self._remove_containers(self._docker, job_id)
                except Exception:
                    logger.exception("Container cleanup for job %s failed", job_id)

    def _process(self, request: JobRequest) -> None:
        job_id = request.job_id
        store = self.store
        directory = store.job_dir(job_id)
        cfg = self.profiles.get(request.profile)
        if cfg is None:
            self._fail(job_id, "setup_failed", "The selected model profile is not configured")
            return
        if self._free_bytes(store.root) < self.settings.min_free_bytes:
            self._fail(job_id, "storage_limit", "Not enough free disk space to start the job")
            return
        if store.storage_used() > self.settings.max_total_bytes:
            self._prune()
            if store.storage_used() > self.settings.max_total_bytes:
                self._fail(job_id, "storage_limit", "The job storage limit is reached")
                return

        snapshot = directory / "snapshot"
        try:
            cloned = self._clone(
                GitHubRepo(request.owner, request.name), snapshot, self.settings.clone
            )
        except CloneError as exc:
            self._fail(job_id, "clone_failed", str(exc)[:400])
            return
        store.update(job_id, self._now(), commit=cloned.commit)
        if self._should_cancel(job_id):
            self._set(job_id, state="cancelled", message=self._cancel_message())
            return

        try:
            provider = self._make_provider(cfg.llm)
        except (ConfigError, LLMError, OSError, ValueError) as exc:
            # Our own messages (e.g. a missing ANTHROPIC_API_KEY or OPENROUTER_API_KEY);
            # never a key value.
            self._fail(job_id, "setup_failed", f"Model profile could not start: {exc}"[:400])
            return
        try:
            workspace = Workspace.create(snapshot)
        except (OSError, WorkspaceError) as exc:
            self._fail(job_id, "setup_failed", f"Working copy could not be created: {exc}"[:400])
            return

        try:
            self._set(job_id, state="running")
            result = run_agent(
                cfg,
                provider,
                AgentTask(task_id=f"web-{job_id[:12]}", issue=request.issue),
                workspace,
                test_runner=self._make_test_runner(cfg, job_id),
                price_table=price_table_or_empty(self.settings.pricing),
                observer=self._observer(job_id),
                should_cancel=lambda: self._should_cancel(job_id),
            )
        except AgentCancelled as exc:
            self._set(job_id, state="cancelled", steps=exc.steps, message=self._cancel_message())
            return
        finally:
            workspace.cleanup()

        run_id = None
        patch_sha256 = None
        if result.submission is not None:
            saved = RunStore.save(directory / "run", result, snapshot, self._now())
            run_id = saved.directory.name
            patch_sha256 = result.submission.patch_sha256
        else:
            fd = os.open(
                directory / "result.json",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
            )
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(result.model_dump_json(indent=2))
        self._set(
            job_id,
            state="finished",
            steps=result.metrics.steps,
            termination_reason=result.termination_reason,
            run_id=run_id,
            patch_sha256=patch_sha256,
            message="Patch ready for review" if run_id else _no_patch_message(result),
        )

    def _observer(self, job_id: str) -> Callable[[ProgressEvent], None]:
        def observe(event: ProgressEvent) -> None:
            self.store.append_event(job_id, event)
            if event.kind == "step_started" and event.step is not None:
                self.store.update(job_id, self._now(), steps=event.step)

        return observe

    # -- helpers ------------------------------------------------------------------------

    def _set(self, job_id: str, **changes: object) -> None:
        self.store.update(job_id, self._now(), **changes)

    def _fail(self, job_id: str, code: str, message: str) -> None:
        self._set(job_id, state="failed", error_code=code, message=message)

    def _prune(self) -> None:
        now = self._now()
        self._last_prune = now
        removed = self.store.prune(
            now,
            retention_days=self.settings.retention_days,
            max_total_bytes=self.settings.max_total_bytes,
        )
        if removed:
            logger.info("Pruned %d finished job(s)", len(removed))
