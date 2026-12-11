"""Phase 4 evaluation against real Docker: task verification and a small replay experiment.

Skipped when Docker or the sandbox image is unavailable, unless
PATCHPILOT_REQUIRE_DOCKER=1 (set in CI), in which case they fail instead.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from patchpilot.config import PatchPilotConfig
from patchpilot.evaluation.experiment import (
    EvaluationRunner,
    ExperimentConfig,
    docker_runner_factory,
    tree_digest,
)
from patchpilot.evaluation.grader import grade, verify_task
from patchpilot.evaluation.store import ResultStore
from patchpilot.evaluation.task import load_dataset
from patchpilot.sandbox.workspace import Workspace
from tests.eval_helpers import DATASET, REPLAY_DIR, loaded
from tests.integration.test_docker_sandbox import _docker_ready

pytestmark = pytest.mark.docker


@pytest.fixture(scope="module")
def docker_available() -> None:
    reason = _docker_ready()
    if reason is not None:
        if os.environ.get("PATCHPILOT_REQUIRE_DOCKER") == "1":
            pytest.fail(f"PATCHPILOT_REQUIRE_DOCKER=1 but {reason}")
        pytest.skip(reason)


def test_every_task_verifies_in_the_sandbox(docker_available: None) -> None:
    runner = docker_runner_factory(PatchPilotConfig(), True)
    for task in load_dataset(DATASET):
        report = verify_task(task, runner)
        assert report.ok, (task.id, report.problems)


def test_conftest_planted_by_a_patch_is_refused_before_docker(docker_available: None) -> None:
    task = loaded("syn-intervals-merge-003")
    ws = Workspace.create(task.repo)
    try:
        (ws.root / "conftest.py").write_text("import pytest\n")
        patch = ws.diff()
    finally:
        ws.cleanup()
    result = grade(task, patch, docker_runner_factory(PatchPilotConfig(), True))
    assert result.stage == "protected_paths" and not result.resolved


def test_replay_experiment_with_real_sandbox(docker_available: None, tmp_path: Path) -> None:
    before = {t.id: tree_digest(t.directory) for t in load_dataset(DATASET)}
    config = ExperimentConfig.model_validate(
        {"name": "docker-smoke", "dataset": DATASET, "split": "dev", "replay_dir": REPLAY_DIR}
    )
    store = ResultStore(tmp_path / "r.sqlite3")
    experiment_id = EvaluationRunner(config, store).run()
    rows = {(r["task_id"], r["system"]): r for r in store.run_rows(experiment_id)}
    assert {r["status"] for r in rows.values()} == {"completed"}
    expected = {
        ("syn-intervals-merge-003", "agent"): 1,
        ("syn-intervals-merge-003", "baseline"): 1,
        ("syn-textkit-slugify-001", "agent"): 1,
        ("syn-textkit-slugify-001", "baseline"): 0,
        ("syn-settings-parse-bool-004", "agent"): 0,
        ("syn-settings-parse-bool-004", "baseline"): 0,
    }
    assert {k: r["resolved"] for k, r in rows.items()} == expected
    assert rows[("syn-settings-parse-bool-004", "agent")]["primary_failure"] == "regression"
    assert rows[("syn-textkit-slugify-001", "agent")]["test_runs"] == 1
    after = {t.id: tree_digest(t.directory) for t in load_dataset(DATASET)}
    assert after == before
