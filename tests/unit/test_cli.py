import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from patchpilot import __version__
from patchpilot.cli import app

REPO_ROOT = Path(__file__).resolve().parents[2]
SMOKE = REPO_ROOT / "configs" / "replay" / "smoke.json"
runner = CliRunner()


@pytest.fixture
def fast_retry_config(tmp_path: Path) -> Path:
    path = tmp_path / "fast.toml"
    path.write_text("[llm.retry]\ninitial_backoff_s = 0.001\nmax_backoff_s = 0.01\n", "utf-8")
    return path


def test_version() -> None:
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert result.stdout.strip() == __version__


def test_config_show_reports_key_state_without_value(monkeypatch: pytest.MonkeyPatch) -> None:
    result = runner.invoke(app, ["config", "show"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["config"]["llm"]["provider"] == "replay"
    assert payload["credentials"]["ANTHROPIC_API_KEY"] == "not set"

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-super-secret")
    result = runner.invoke(app, ["config", "show"])
    assert json.loads(result.stdout)["credentials"]["ANTHROPIC_API_KEY"] == "set"
    assert "sk-ant-super-secret" not in result.output


def test_config_show_rejects_invalid_config(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text('[llm]\napi_key = "x"\n', encoding="utf-8")
    result = runner.invoke(app, ["config", "show", "--config", str(bad)])
    assert result.exit_code == 2
    assert "Invalid configuration" in result.stderr


def test_smoke_runs_replay_script_without_api_key(fast_retry_config: Path) -> None:
    result = runner.invoke(
        app, ["llm", "smoke", "--script", str(SMOKE), "--config", str(fast_retry_config)]
    )
    assert result.exit_code == 0, result.output
    out = result.stdout
    assert "call 1: stop_reason=tool_use attempts=1 input_tokens=1200" in out
    assert "call 2: stop_reason=tool_use attempts=2 input_tokens=unavailable" in out
    assert "call 3: stop_reason=end_turn" in out
    assert "summary: calls=3 reported_input_tokens=2700 reported_output_tokens=57" in out
    assert "calls_without_usage=1" in out


def test_smoke_reports_fatal_errors(tmp_path: Path) -> None:
    script = tmp_path / "fail.json"
    script.write_text(
        json.dumps({"name": "fail", "steps": [{"kind": "error", "error": "authentication"}]}),
        encoding="utf-8",
    )
    result = runner.invoke(app, ["llm", "smoke", "--script", str(script)])
    assert result.exit_code == 1
    assert "FAILED (authentication)" in result.stderr


def test_smoke_reports_missing_script(tmp_path: Path) -> None:
    result = runner.invoke(app, ["llm", "smoke", "--script", str(tmp_path / "none.json")])
    assert result.exit_code == 2
    assert "not found" in result.stderr
