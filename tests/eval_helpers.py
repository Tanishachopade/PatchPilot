"""Test doubles for the evaluation tests. No Docker, no network, no API key.

`LocalPytestRunner` runs pytest in a subprocess on the host instead of in the
sandbox container. It is only used on the project's own synthetic benchmark
tasks (trusted test data), so the evaluation pipeline can be tested end to end
without Docker. The real grading path uses the hardened DockerTestRunner, which
the Docker integration tests exercise.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

from patchpilot.evaluation.task import LoadedTask, load_task
from patchpilot.sandbox.docker_runner import (
    TestRunnerError,
    TestRunResult,
    TestStatus,
    read_junit_report,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
DATASET = REPO_ROOT / "evaluation_data"
REPLAY_DIR = REPO_ROOT / "configs" / "replay" / "eval"
DEV_TASKS = ("syn-intervals-merge-003", "syn-settings-parse-bool-004", "syn-textkit-slugify-001")


class LocalPytestRunner:
    """Runs exactly the requested node IDs with host pytest; records every call."""

    __test__ = False

    def __init__(
        self, *, grading: bool = False, error: TestRunnerError | None = None, timeout_s: int = 60
    ) -> None:
        self._grading = grading
        self._error = error
        self._timeout_s = timeout_s
        self.calls: list[tuple[Path, list[str], list[str]]] = []  # (root, targets, files)

    def run(self, workspace: Path, targets: Sequence[str]) -> TestRunResult:
        files = sorted(
            p.relative_to(workspace).as_posix()
            for p in workspace.rglob("*")
            if p.is_file() and ".git" not in p.relative_to(workspace).parts
        )
        self.calls.append((workspace, list(targets), files))
        if self._error is not None:
            raise self._error
        with tempfile.TemporaryDirectory() as out:
            junit = Path(out) / "junit.xml"
            command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                       f"--junitxml={junit}"]  # fmt: skip
            if self._grading:
                command.append("--continue-on-collection-errors")
            command += list(targets)
            env = {"PATH": os.environ.get("PATH", ""), "PYTHONDONTWRITEBYTECODE": "1"}
            proc = subprocess.run(
                command, cwd=workspace, env=env, capture_output=True, text=True,
                timeout=self._timeout_s, check=False,
            )  # fmt: skip
            report = read_junit_report(junit)
        status = {0: TestStatus.PASSED, 1: TestStatus.FAILED, 5: TestStatus.NO_TESTS}.get(
            proc.returncode, TestStatus.ERROR
        )
        return TestRunResult(
            status=status,
            exit_code=proc.returncode,
            counts=report.counts,
            failing_tests=report.failing,
            test_outcomes=report.outcomes,
            duration_s=0.0,
            output_tail=(proc.stdout + proc.stderr)[-4000:],
            output_truncated=False,
            note=report.note,
        )


def local_runner_factory(_config: object, grading: bool) -> LocalPytestRunner:
    return LocalPytestRunner(grading=grading)


def copy_task(name: str, destination: Path) -> Path:
    """A private, writable copy of one benchmark task (so tests can break it)."""
    target = destination / "tasks" / name
    shutil.copytree(DATASET / "tasks" / name, target)
    return target


def loaded(name: str) -> LoadedTask:
    return load_task(DATASET / "tasks" / name)
