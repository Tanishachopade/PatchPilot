"""`patchpilot agent run` end to end with the replay provider and a fake test runner."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from patchpilot import cli
from patchpilot.sandbox import docker_runner as dr
from tests.helpers import SAMPLE_REPO, FakeTestRunner, fake_result

DEMO_SCRIPT = Path(__file__).parents[2] / "configs" / "replay" / "agent_demo.json"
runner = CliRunner()


@pytest.fixture(autouse=True)
def _fake_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    def make(_config: Any) -> FakeTestRunner:
        return FakeTestRunner(
            [fake_result(dr.TestStatus.FAILED, failing=["test_calculator::test_add"])],
            default=fake_result(dr.TestStatus.PASSED),
        )

    monkeypatch.setattr(cli, "DockerTestRunner", make)


def _snapshot(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_demo_script_runs_end_to_end(source_repo: Path, tmp_path: Path) -> None:
    before = _snapshot(source_repo)
    out = tmp_path / "result.json"
    result = runner.invoke(
        cli.app,
        [
            "agent",
            "run",
            "--repo",
            str(source_repo),
            "--issue-file",
            str(SAMPLE_REPO / "ISSUE.md"),
            "--script",
            str(DEMO_SCRIPT),
            "--task-id",
            "demo",
            "--json-out",
            str(out),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "termination_reason: patch_submitted" in result.output
    assert "outcome: not_evaluated" in result.output
    assert "+    return a + b" in result.output
    assert "est_cost_usd=unavailable" in result.output
    record = json.loads(out.read_text())
    assert record["task_id"] == "demo"
    assert record["metrics"]["test_runs"] == 2
    assert _snapshot(source_repo) == before  # the original repository is unchanged


def test_workspace_is_removed_unless_kept(source_repo: Path) -> None:
    args = [
        "agent",
        "run",
        "--repo",
        str(source_repo),
        "--issue-file",
        str(SAMPLE_REPO / "ISSUE.md"),
        "--script",
        str(DEMO_SCRIPT),
    ]
    removed = runner.invoke(cli.app, args)
    path = Path(removed.output.split("working copy: ")[1].splitlines()[0])
    assert not path.exists()
    kept = runner.invoke(cli.app, [*args, "--keep-workspace"])
    kept_path = Path(kept.output.split("working copy kept at: ")[1].splitlines()[0])
    try:
        assert "return a + b" in (kept_path / "calculator.py").read_text()
    finally:
        import shutil

        shutil.rmtree(kept_path.parent)


def test_non_submitted_run_exits_nonzero(source_repo: Path, tmp_path: Path) -> None:
    script = tmp_path / "s.json"
    script.write_text(
        json.dumps(
            {
                "name": "x",
                "steps": [{"kind": "response", "content": [{"type": "text", "text": "done"}]}],
            }
        )
    )
    result = runner.invoke(
        cli.app,
        [
            "agent",
            "run",
            "--repo",
            str(source_repo),
            "--issue-file",
            str(SAMPLE_REPO / "ISSUE.md"),
            "--script",
            str(script),
        ],
    )
    assert result.exit_code == 1
    assert "termination_reason: model_error" in result.output


def test_missing_repo_or_issue_is_a_usage_error(tmp_path: Path) -> None:
    missing_repo = runner.invoke(
        cli.app,
        [
            "agent",
            "run",
            "--repo",
            str(tmp_path / "nope"),
            "--issue-file",
            str(SAMPLE_REPO / "ISSUE.md"),
            "--script",
            str(DEMO_SCRIPT),
        ],
    )
    assert missing_repo.exit_code == 2
    missing_issue = runner.invoke(
        cli.app,
        [
            "agent",
            "run",
            "--repo",
            str(SAMPLE_REPO),
            "--issue-file",
            str(tmp_path / "nope.md"),
            "--script",
            str(DEMO_SCRIPT),
        ],
    )
    assert missing_issue.exit_code == 2


def test_anthropic_provider_without_key_is_refused(tmp_path: Path) -> None:
    config = tmp_path / "c.toml"
    config.write_text('[llm]\nprovider = "anthropic"\n')
    result = runner.invoke(
        cli.app,
        [
            "agent",
            "run",
            "--repo",
            str(SAMPLE_REPO),
            "--issue-file",
            str(SAMPLE_REPO / "ISSUE.md"),
            "--config",
            str(config),
        ],
    )
    assert result.exit_code == 2
    assert "ANTHROPIC_API_KEY" in result.output


@pytest.mark.parametrize("enabled", [True, False])
def test_agent_run_traces_only_when_enabled(
    source_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from patchpilot.observability import tracing

    exporter = InMemorySpanExporter()
    real = tracing.configure_tracing
    monkeypatch.setattr(
        tracing,
        "configure_tracing",
        lambda cfg, secrets=(): real(cfg, exporter=exporter, secrets=secrets),
    )
    config = tmp_path / "patchpilot.toml"
    config.write_text(f"[telemetry]\nenabled = {str(enabled).lower()}\n")
    out = tmp_path / "result.json"
    result = runner.invoke(
        cli.app,
        ["agent", "run", "--repo", str(source_repo), "--issue-file",
         str(SAMPLE_REPO / "ISSUE.md"), "--script", str(DEMO_SCRIPT), "--config", str(config),
         "--json-out", str(out)],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    finished = exporter.get_finished_spans()
    if not enabled:
        assert finished == ()
        return
    (root,) = [s for s in finished if s.name == "patchpilot.agent.run"]
    assert dict(root.attributes or {})["patchpilot.run_id"] == json.loads(out.read_text())["run_id"]
    assert tracing._state.tracer is None  # the command shut tracing down (spans flushed)
