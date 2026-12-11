"""`patchpilot eval` commands. Test runs use host pytest on the synthetic tasks (no Docker)."""

from __future__ import annotations

import functools
import json
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from patchpilot import eval_cli
from patchpilot.cli import app
from patchpilot.evaluation.experiment import EvaluationRunner
from tests.eval_helpers import DATASET, REPLAY_DIR, copy_task, local_runner_factory

runner = CliRunner()


@pytest.fixture
def no_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        eval_cli,
        "EvaluationRunner",
        functools.partial(EvaluationRunner, runner_factory=local_runner_factory),
    )


def _experiment(tmp_path: Path, **extra: str) -> Path:
    path = tmp_path / "exp.toml"
    lines = [
        'name = "cli-test"',
        f'dataset = "{DATASET.as_posix()}"',
        'tasks = ["syn-intervals-merge-003", "syn-textkit-slugify-001"]',
        f'replay_dir = "{REPLAY_DIR.as_posix()}"',
        *(f"{k} = {v}" for k, v in extra.items()),
    ]
    path.write_text("\n".join(lines) + "\n")
    return path


def test_validate_static() -> None:
    result = runner.invoke(app, ["eval", "validate", "--dataset", str(DATASET)])
    assert result.exit_code == 0, result.output
    assert "5 task(s) valid" in result.output
    assert "synthetic" in result.output


def test_validate_reports_a_broken_task(tmp_path: Path) -> None:
    broken = copy_task("syn-intervals-merge-003", tmp_path)
    (broken / "issue.md").write_text("")
    result = runner.invoke(app, ["eval", "validate", "--dataset", str(tmp_path)])
    assert result.exit_code == 1
    assert "issue.md is empty" in result.output


def test_run_list_report_and_label(tmp_path: Path, no_docker: None) -> None:
    db = tmp_path / "results.sqlite3"
    result = runner.invoke(app, ["eval", "run", str(_experiment(tmp_path)), "--db", str(db)])
    assert result.exit_code == 0, result.output
    assert "syn-textkit-slugify-001" in result.output and "-> resolved" in result.output
    experiment_id = re.search(r"^experiment: (\w+)$", result.output, re.M).group(1)  # type: ignore[union-attr]

    listed = runner.invoke(app, ["eval", "list", "--db", str(db)])
    assert experiment_id in listed.output and "completed" in listed.output

    text = runner.invoke(app, ["eval", "report", "--db", str(db)])
    assert text.exit_code == 0, text.output
    assert "every run used the replay provider" in text.output
    assert "[base / agent]" in text.output and "[base / baseline]" in text.output
    assert "total tokens         unavailable (0 of 2 runs)" in text.output
    assert "n/a (single pass, no tools)" in text.output

    as_json = runner.invoke(app, ["eval", "report", experiment_id, "--db", str(db), "--json"])
    payload = json.loads(as_json.output)
    assert payload["experiment"]["experiment_id"] == experiment_id
    assert len(payload["runs"]) == 4
    unresolved = next(r for r in payload["runs"] if not r["resolved"])

    labelled = runner.invoke(
        app,
        ["eval", "label", unresolved["run_id"], "--category", "incorrect_problem_understanding",
         "--evidence", "kept separators at the ends", "--db", str(db)],
    )  # fmt: skip
    assert labelled.exit_code == 0, labelled.output
    again = json.loads(runner.invoke(app, ["eval", "report", "--db", str(db), "--json"]).output)
    (group,) = [g for g in again["groups"] if g["system"] == "baseline"]
    assert group["failure_observations"]["incorrect_problem_understanding"] == 1


def test_label_rejects_unknown_category_and_run(tmp_path: Path, no_docker: None) -> None:
    db = tmp_path / "results.sqlite3"
    runner.invoke(app, ["eval", "run", str(_experiment(tmp_path)), "--db", str(db)])
    bad_category = runner.invoke(
        app, ["eval", "label", "x", "--category", "made_up", "--evidence", "e", "--db", str(db)]
    )
    assert bad_category.exit_code != 0
    missing = runner.invoke(
        app, ["eval", "label", "nope", "--category", "other_unknown", "--evidence", "e",
              "--db", str(db)],
    )  # fmt: skip
    assert missing.exit_code == 1 and "No run nope" in missing.output


def test_run_rejects_an_invalid_config(tmp_path: Path) -> None:
    path = _experiment(tmp_path, repeats="0")
    result = runner.invoke(app, ["eval", "run", str(path), "--db", str(tmp_path / "r.db")])
    assert result.exit_code == 2
    assert "Invalid experiment config" in result.output


def test_run_refuses_heldout_without_opt_in(tmp_path: Path, no_docker: None) -> None:
    path = tmp_path / "exp.toml"
    path.write_text(f'name = "h"\ndataset = "{DATASET.as_posix()}"\nsplit = "heldout"\n'
                    f'replay_dir = "{REPLAY_DIR.as_posix()}"\n')  # fmt: skip
    result = runner.invoke(app, ["eval", "run", str(path), "--db", str(tmp_path / "r.db")])
    assert result.exit_code == 2
    assert "Held-out tasks selected" in result.output


def test_report_without_a_database(tmp_path: Path) -> None:
    result = runner.invoke(app, ["eval", "report", "--db", str(tmp_path / "missing.db")])
    assert result.exit_code == 2
    assert "no result database" in result.output
