"""Docker test runner (minimal in Phase 2, hardened in Phase 3; see docs/security.md).

Responsibilities are split between host and container:

- Host (this module, trusted): builds the complete `docker run` argument list,
  enforces the wall-clock timeout, caps captured output, and parses the JUnit
  XML report.
- Container (untrusted repository code): runs exactly
  `python -m pytest <fixed options> <validated targets>` and nothing else.

The model never chooses the image, command, mounts, environment or Docker
options. It can only pass pytest targets, which `run_tests` validates first.

Security-relevant choices fixed here (not configurable):
  --network none, --cap-drop ALL, --security-opt no-new-privileges,
  --read-only root filesystem; the only writable places are a small
  noexec tmpfs /tmp and a private output directory for the JUnit report,
  non-root --user 65534, private IPC and cgroup namespaces,
  ulimits (no core dumps, bounded open files), --log-driver none (output is
  streamed to PatchPilot, never stored by the daemon on the host),
  --pull never, and the image pinned by ID once checked (a re-tagged image
  cannot be swapped in mid-run), workspace mounted READ-ONLY, no host
  environment variables passed in.

Before the first run, the daemon must report an active seccomp profile; a
daemon with seccomp disabled is refused (fail closed).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, NonNegativeInt

from patchpilot.config import SandboxConfig
from patchpilot.observability.attributes import test_result_attributes
from patchpilot.observability.tracing import span

logger = logging.getLogger(__name__)

CONTAINER_WORKSPACE = "/workspace"
CONTAINER_OUTPUT = "/patchpilot-out"
CONTAINER_USER = "65534:65534"
JUNIT_FILENAME = "junit.xml"
MAX_OUTPUT_BYTES = 64 * 1024
MAX_JUNIT_BYTES = 5 * 1024 * 1024
MAX_TEST_OUTCOMES = 10_000
# Extra pytest options trusted code may add. Grading uses this one so that a
# collection error in one file does not stop every other test from running.
ALLOWED_PYTEST_OPTIONS = frozenset({"--continue-on-collection-errors"})
_KILL_TIMEOUT_S = 30.0
# Environment for the docker CLI process itself (never forwarded into the container).
_DOCKER_CLI_ENV_KEYS = (
    "PATH",
    "HOME",
    "DOCKER_HOST",
    "DOCKER_CONFIG",
    "DOCKER_CONTEXT",
    "DOCKER_CERT_PATH",
    "DOCKER_TLS_VERIFY",
    "XDG_RUNTIME_DIR",
    "SYSTEMROOT",
)


class TestStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    NO_TESTS = "no_tests"
    ERROR = "error"
    TIMEOUT = "timeout"


class TestCounts(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    total: NonNegativeInt
    passed: NonNegativeInt
    failed: NonNegativeInt
    errors: NonNegativeInt
    skipped: NonNegativeInt


TestOutcome = Literal["passed", "failed", "error", "skipped"]


class TestRunResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: TestStatus
    exit_code: int | None
    counts: TestCounts | None
    failing_tests: list[str]
    duration_s: float
    output_tail: str
    output_truncated: bool
    note: str = ""
    # Per-test outcome keyed "classname::name" as in the JUnit report (for the
    # evaluator; the run_tests tool does not pass this to the model).
    test_outcomes: dict[str, TestOutcome] = {}


class TestRunnerError(Exception):
    """The test environment itself is unusable (Docker missing, image absent, ...)."""


class TestRunner(Protocol):
    def run(self, workspace: Path, targets: Sequence[str]) -> TestRunResult: ...


class ProcessResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    exit_code: int | None
    output: str
    timed_out: bool
    truncated: bool


ProcessRunner = Callable[[list[str], float, dict[str, str]], ProcessResult]


def run_capped(argv: list[str], timeout_s: float, env: dict[str, str]) -> ProcessResult:
    """Run a command, keeping only the last MAX_OUTPUT_BYTES of combined output."""
    proc = subprocess.Popen(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env
    )
    tail = bytearray()
    total = 0

    def _drain() -> None:
        nonlocal total
        assert proc.stdout is not None
        while chunk := os.read(proc.stdout.fileno(), 65536):
            total += len(chunk)
            tail.extend(chunk)
            if len(tail) > MAX_OUTPUT_BYTES:
                del tail[: len(tail) - MAX_OUTPUT_BYTES]

    reader = threading.Thread(target=_drain, daemon=True)
    reader.start()
    timed_out = False
    try:
        exit_code: int | None = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        proc.wait()
        exit_code = None
    reader.join(timeout=5)
    return ProcessResult(
        exit_code=exit_code,
        output=bytes(tail).decode("utf-8", errors="replace"),
        timed_out=timed_out,
        truncated=total > len(tail),
    )


_LABEL_KEY = re.compile(r"patchpilot\.[a-z][a-z-]{0,31}")
_LABEL_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")


def check_daemon_security(security_options_json: str) -> None:
    """Refuse a daemon that runs containers without seccomp (fail closed)."""
    try:
        options = json.loads(security_options_json)
    except json.JSONDecodeError as exc:
        raise TestRunnerError("Could not read the Docker daemon's security options") from exc
    if not isinstance(options, list) or not all(isinstance(o, str) for o in options):
        raise TestRunnerError("Unexpected format of the Docker daemon's security options")
    seccomp = [o for o in options if "name=seccomp" in o.split(",")]
    if not seccomp or any("profile=unconfined" in o.split(",") for o in seccomp):
        raise TestRunnerError(
            "The Docker daemon does not apply a seccomp profile; refusing to run tests"
        )


def docker_cli_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k.upper() in _DOCKER_CLI_ENV_KEYS}


class DockerTestRunner:
    def __init__(
        self,
        config: SandboxConfig,
        *,
        process_runner: ProcessRunner = run_capped,
        which: Callable[[str], str | None] = shutil.which,
        pytest_options: Sequence[str] = (),
        labels: Mapping[str, str] | None = None,
    ) -> None:
        # pytest_options are chosen by trusted PatchPilot code (the evaluator), never
        # by the model, and are limited to an explicit allow-list.
        for option in pytest_options:
            if option not in ALLOWED_PYTEST_OPTIONS:
                raise ValueError(f"unsupported pytest option: {option!r}")
        self._pytest_options = tuple(pytest_options)
        # Extra container labels, set by trusted PatchPilot code (the web worker marks
        # its containers so it can remove leftovers of a crashed run, and only those).
        # Labels change no isolation setting; keys and values are strictly checked.
        self._labels: tuple[str, ...] = ()
        for key, value in (labels or {}).items():
            if not _LABEL_KEY.fullmatch(key) or not _LABEL_VALUE.fullmatch(value):
                raise ValueError(f"unsupported container label: {key!r}={value!r}")
            self._labels += ("--label", f"{key}={value}")
        self._config = config
        self._run_process = process_runner
        self._which = which
        self._preflight_done = False
        # Replaced by the immutable image ID once the preflight check passes.
        self._image_ref = config.image

    def build_command(
        self, workspace: Path, output_dir: Path, container_name: str, targets: Sequence[str]
    ) -> list[str]:
        for path in (workspace, output_dir):
            # --mount uses commas and '=' as separators; refuse paths that could inject options.
            if "," in str(path) or "=" in str(path):
                raise TestRunnerError(f"Unsupported characters in mount path: {path}")
        cfg = self._config
        return [
            cfg.docker_binary, "run", "--rm",
            "--name", container_name,
            "--label", "patchpilot=test-run",
            *self._labels,
            "--pull", "never",
            "--network", "none",
            "--ipc", "private",
            "--cgroupns", "private",
            "--log-driver", "none",
            "--cpus", str(cfg.cpus),
            "--memory", f"{cfg.memory_mb}m",
            "--memory-swap", f"{cfg.memory_mb}m",
            "--pids-limit", str(cfg.pids_limit),
            "--ulimit", "core=0",
            "--ulimit", "nofile=1024:1024",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--read-only",
            "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=64m",
            "--user", CONTAINER_USER,
            "--env", "PYTHONDONTWRITEBYTECODE=1",
            "--env", "HOME=/tmp",
            "--mount", f"type=bind,source={workspace},target={CONTAINER_WORKSPACE},readonly",
            "--mount", f"type=bind,source={output_dir},target={CONTAINER_OUTPUT}",
            "--workdir", CONTAINER_WORKSPACE,
            self._image_ref,
            "python", "-m", "pytest",
            "-q", "--tb=short", "-rfE", "--color=no",
            "-p", "no:cacheprovider",
            f"--junitxml={CONTAINER_OUTPUT}/{JUNIT_FILENAME}",
            *self._pytest_options,
            *targets,
        ]  # fmt: skip

    def _preflight(self) -> None:
        if self._preflight_done:
            return
        docker = self._config.docker_binary
        if self._which(docker) is None:
            raise TestRunnerError(f"Docker CLI '{docker}' not found on PATH")
        info = self._run_process(
            [docker, "info", "--format", "{{json .SecurityOptions}}"],
            _KILL_TIMEOUT_S,
            docker_cli_env(),
        )
        if info.exit_code != 0:
            raise TestRunnerError(f"Docker daemon is not reachable: {info.output.strip()[-500:]}")
        check_daemon_security(info.output)
        result = self._run_process(
            [docker, "image", "inspect", "--format", "{{.Id}}", self._config.image],
            _KILL_TIMEOUT_S,
            docker_cli_env(),
        )
        image_id = result.output.strip()
        if result.exit_code != 0 or not _IMAGE_ID.fullmatch(image_id):
            raise TestRunnerError(
                f"Sandbox image '{self._config.image}' is not available (is Docker running? "
                f"run scripts/build_images.sh): {result.output.strip()[-500:]}"
            )
        self._image_ref = image_id
        self._preflight_done = True

    def run(self, workspace: Path, targets: Sequence[str]) -> TestRunResult:
        with span(
            "patchpilot.tests.run",
            {
                "patchpilot.tests.targets": len(targets),
            },
        ) as test_span:
            result = self._run(workspace, targets)
            test_span.set(test_result_attributes(result))
            if result.status in (TestStatus.ERROR, TestStatus.TIMEOUT):
                test_span.fail(result.status.value)
            return result

    def _run(self, workspace: Path, targets: Sequence[str]) -> TestRunResult:
        self._preflight()
        # The writable output dir sits inside a private (0700) parent, so other local
        # users cannot plant files in it even though the dir itself must be writable
        # by the container's unprivileged user.
        private_parent = Path(tempfile.mkdtemp(prefix="patchpilot-run-"))
        output_dir = private_parent / "out"
        output_dir.mkdir()
        output_dir.chmod(0o777)
        container_name = f"patchpilot-test-{uuid.uuid4().hex[:12]}"
        try:
            argv = self.build_command(workspace, output_dir, container_name, targets)
            started = time.monotonic()
            result = self._run_process(argv, self._config.test_timeout_s, docker_cli_env())
            duration = time.monotonic() - started
            if result.timed_out:
                self._kill(container_name)
            return self._interpret(result, output_dir / JUNIT_FILENAME, duration)
        finally:
            shutil.rmtree(private_parent, ignore_errors=True)

    def _kill(self, container_name: str) -> None:
        kill = self._run_process(
            [self._config.docker_binary, "kill", container_name], _KILL_TIMEOUT_S, docker_cli_env()
        )
        if kill.exit_code != 0:
            logger.warning("docker kill %s failed: %s", container_name, kill.output.strip())

    def _interpret(self, result: ProcessResult, junit: Path, duration: float) -> TestRunResult:
        report = read_junit_report(junit)
        counts, failing, junit_note = report.counts, report.failing, report.note
        common = {
            "exit_code": result.exit_code,
            "counts": counts,
            "failing_tests": failing,
            "test_outcomes": report.outcomes,
            "duration_s": round(duration, 3),
            "output_tail": result.output,
            "output_truncated": result.truncated,
        }
        if result.timed_out:
            note = f"Test run exceeded {self._config.test_timeout_s}s and was killed."
            return TestRunResult(status=TestStatus.TIMEOUT, note=note, **common)
        code = result.exit_code
        if code == 125:
            # docker run itself failed (not the tests): an environment problem.
            raise TestRunnerError(f"docker run failed: {result.output.strip()[-500:]}")
        status = {0: TestStatus.PASSED, 1: TestStatus.FAILED, 5: TestStatus.NO_TESTS}.get(
            code if code is not None else -1, TestStatus.ERROR
        )
        note = junit_note
        if code == 137:
            note = "Container was killed (exit 137); the memory limit may have been exceeded."
        return TestRunResult(status=status, note=note, **common)


class JunitReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    counts: TestCounts | None
    failing: list[str]
    note: str
    outcomes: dict[str, TestOutcome] = {}


def read_junit(path: Path) -> tuple[TestCounts | None, list[str], str]:
    """Parse pytest's JUnit XML. The file is untrusted: no symlinks, size-capped."""
    report = read_junit_report(path)
    return report.counts, report.failing, report.note


def read_junit_report(path: Path) -> JunitReport:
    """Like `read_junit`, plus the outcome of every test case (capped in number)."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return JunitReport(counts=None, failing=[], note="No JUnit report was produced.")
    except OSError as exc:
        note = f"JUnit report could not be opened safely: {exc.strerror}"
        return JunitReport(counts=None, failing=[], note=note)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_JUNIT_BYTES:
            note = "JUnit report ignored (not a regular file or too large)."
            return JunitReport(counts=None, failing=[], note=note)
        data = handle.read()
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        return JunitReport(counts=None, failing=[], note=f"JUnit report could not be parsed: {exc}")
    try:
        return _summarize_junit(root)
    except ValueError as exc:  # includes pydantic.ValidationError (e.g. negative counts)
        note = f"JUnit report has invalid values: {str(exc).splitlines()[0]}"
        return JunitReport(counts=None, failing=[], note=note)


def _summarize_junit(root: ET.Element) -> JunitReport:
    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    totals = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    failing: list[str] = []
    outcomes: dict[str, TestOutcome] = {}
    duplicates = False
    for suite in suites:
        for key in totals:
            totals[key] += int(suite.get(key, "0") or 0)
        for case in suite.iter("testcase"):
            label = f"{case.get('classname', '')}::{case.get('name', '')}"
            problem = case.find("failure")
            outcome: TestOutcome = "failed"
            if problem is None:
                problem = case.find("error")
                outcome = "error"
            if problem is not None:
                message = (problem.get("message") or "").splitlines()[:1]
                failing.append(f"{label} - {message[0][:200]}" if message else label)
            elif case.find("skipped") is not None:
                outcome = "skipped"
            else:
                outcome = "passed"
            if label in outcomes:
                # A test reported twice (e.g. a teardown error after a pass): keep the
                # worse result, so a later "passed" can never hide a failure.
                duplicates = True
                if outcomes[label] == "passed":
                    outcomes[label] = outcome
            elif len(outcomes) < MAX_TEST_OUTCOMES:
                outcomes[label] = outcome
    counts = TestCounts(
        total=totals["tests"],
        passed=max(totals["tests"] - totals["failures"] - totals["errors"] - totals["skipped"], 0),
        failed=totals["failures"],
        errors=totals["errors"],
        skipped=totals["skipped"],
    )
    note = "Some tests were reported more than once." if duplicates else ""
    return JunitReport(counts=counts, failing=failing, note=note, outcomes=outcomes)
