from datetime import date
from pathlib import Path

import pytest

from patchpilot.config import ConfigError, LLMConfig, MissingCredentialError
from patchpilot.llm.factory import create_base_provider, create_provider
from patchpilot.llm.pricing import ModelPrice, PriceTable, estimate_cost_usd, load_price_table
from patchpilot.llm.replay import ReplayProvider
from patchpilot.llm.retry import RetryingProvider
from patchpilot.llm.types import Usage

REPO_ROOT = Path(__file__).resolve().parents[2]
TABLE = PriceTable(
    models={
        "m": ModelPrice(
            input_per_mtok=4.0,
            output_per_mtok=20.0,
            cache_read_per_mtok=0.2,
            source="test fixture",
            retrieved=date(2026, 1, 1),
        )
    }
)


def test_cost_is_computed_from_the_table() -> None:
    usage = Usage(input_tokens=1_000_000, output_tokens=500_000)
    assert estimate_cost_usd(usage, "m", TABLE) == pytest.approx(4.0 + 10.0)


def test_cache_reads_are_priced() -> None:
    usage = Usage(input_tokens=0, output_tokens=0, cache_read_input_tokens=1_000_000)
    assert estimate_cost_usd(usage, "m", TABLE) == pytest.approx(0.2)


def test_cost_is_unavailable_rather_than_guessed() -> None:
    assert estimate_cost_usd(Usage(input_tokens=1, output_tokens=1), "unknown", TABLE) is None
    assert estimate_cost_usd(Usage(input_tokens=1), "m", TABLE) is None
    # Cache writes occurred but the table has no cache-write price.
    usage = Usage(input_tokens=1, output_tokens=1, cache_creation_input_tokens=10)
    assert estimate_cost_usd(usage, "m", TABLE) is None


def test_zero_cache_tokens_do_not_require_a_cache_price() -> None:
    usage = Usage(input_tokens=1_000_000, output_tokens=0, cache_creation_input_tokens=0)
    assert estimate_cost_usd(usage, "m", TABLE) == pytest.approx(4.0)


def test_bundled_price_table_records_sources() -> None:
    table = load_price_table(REPO_ROOT / "configs" / "pricing.toml")
    assert table.models
    assert all(price.source for price in table.models.values())


def test_invalid_price_table_is_reported(tmp_path: Path) -> None:
    path = tmp_path / "p.toml"
    path.write_text("[models.m]\ninput_per_mtok = 1.0\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_price_table(path)
    with pytest.raises(ConfigError, match="not found"):
        load_price_table(tmp_path / "missing.toml")


def test_replay_provider_requires_a_script() -> None:
    with pytest.raises(ConfigError, match="replay_script"):
        create_provider(LLMConfig(provider="replay"))


def test_replay_provider_is_built_and_wrapped_with_retries() -> None:
    config = LLMConfig(replay_script=REPO_ROOT / "configs" / "replay" / "smoke.json")
    assert isinstance(create_base_provider(config), ReplayProvider)
    assert isinstance(create_provider(config), RetryingProvider)


def test_anthropic_provider_requires_a_key_and_never_echoes_it() -> None:
    with pytest.raises(MissingCredentialError, match="ANTHROPIC_API_KEY") as info:
        create_provider(LLMConfig(provider="anthropic"), env={})
    assert "sk-ant" not in str(info.value)


def test_anthropic_provider_builds_offline_with_a_key() -> None:
    # Construction must not touch the network (the conftest guard would raise).
    provider = create_provider(
        LLMConfig(provider="anthropic"), env={"ANTHROPIC_API_KEY": "sk-ant-fake"}
    )
    assert provider.name == "anthropic"
