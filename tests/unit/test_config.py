from pathlib import Path

import pytest
from pydantic import ValidationError

from patchpilot.config import (
    ConfigError,
    LLMConfig,
    PatchPilotConfig,
    RetryConfig,
    get_anthropic_api_key,
    load_config,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_defaults_are_offline_and_valid() -> None:
    config = load_config(None)
    assert config.llm.provider == "replay"
    assert config.llm.temperature is None
    assert config.agent.max_steps > 0


def test_default_toml_matches_builtin_defaults() -> None:
    assert load_config(REPO_ROOT / "configs" / "default.toml") == PatchPilotConfig()


def test_overrides_are_loaded(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        '[llm]\nprovider = "anthropic"\nmodel = "claude-sonnet-5-5"\neffort = "high"\n'
        "[agent]\nmax_steps = 7\n",
    )
    config = load_config(path)
    assert config.llm.provider == "anthropic"
    assert config.llm.model == "claude-sonnet-5-5"
    assert config.llm.effort == "high"
    assert config.agent.max_steps == 7
    assert config.agent.max_test_runs == PatchPilotConfig().agent.max_test_runs


def test_api_key_in_config_file_is_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, '[llm]\napi_key = "sk-ant-should-not-be-here"\n')
    with pytest.raises(ConfigError, match="api_key"):
        load_config(path)


@pytest.mark.parametrize(
    "text",
    [
        "[llm]\nunknown = 1\n",
        "[llm]\ntemperature = 1.5\n",
        '[llm]\neffort = "extreme"\n',
        "[agent]\nmax_steps = 0\n",
        "[llm.retry]\ninitial_backoff_s = 10.0\nmax_backoff_s = 1.0\n",
        '[logging]\nlevel = "VERBOSE"\n',
    ],
)
def test_invalid_values_are_rejected(tmp_path: Path, text: str) -> None:
    with pytest.raises(ConfigError, match="Invalid configuration"):
        load_config(_write(tmp_path, text))


def test_malformed_toml_is_reported(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not valid TOML"):
        load_config(_write(tmp_path, "[llm\nprovider = "))


def test_missing_file_is_reported(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "missing.toml")


def test_config_is_immutable() -> None:
    config = LLMConfig()
    with pytest.raises(ValidationError):
        config.model = "other"  # type: ignore[misc]


def test_retry_bounds_validated() -> None:
    with pytest.raises(ValidationError):
        RetryConfig(initial_backoff_s=5.0, max_backoff_s=1.0)


def test_api_key_absent_or_blank_is_none() -> None:
    assert get_anthropic_api_key({}) is None
    assert get_anthropic_api_key({"ANTHROPIC_API_KEY": "   "}) is None


def test_api_key_is_masked() -> None:
    secret = get_anthropic_api_key({"ANTHROPIC_API_KEY": "sk-ant-test-value"})
    assert secret is not None
    assert secret.get_secret_value() == "sk-ant-test-value"
    assert "sk-ant-test-value" not in repr(secret)
    assert "sk-ant-test-value" not in str(secret)


def test_api_key_read_from_process_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    assert get_anthropic_api_key() is None
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-from-env")
    secret = get_anthropic_api_key()
    assert secret is not None and secret.get_secret_value() == "sk-ant-from-env"
