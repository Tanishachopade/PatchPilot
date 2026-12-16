"""Builds the configured provider, wrapped with retries."""

from __future__ import annotations

from collections.abc import Mapping

from patchpilot.config import (
    ANTHROPIC_API_KEY_ENV,
    OPENROUTER_API_KEY_ENV,
    ConfigError,
    LLMConfig,
    MissingCredentialError,
    get_anthropic_api_key,
    get_openrouter_api_key,
)
from patchpilot.llm.anthropic_provider import AnthropicProvider
from patchpilot.llm.base import LLMProvider
from patchpilot.llm.openrouter_provider import OpenRouterProvider
from patchpilot.llm.replay import ReplayProvider, load_replay_script
from patchpilot.llm.retry import RetryingProvider


def create_base_provider(config: LLMConfig, env: Mapping[str, str] | None = None) -> LLMProvider:
    if config.provider == "replay":
        if config.replay_script is None:
            raise ConfigError("llm.provider is 'replay' but llm.replay_script is not set")
        return ReplayProvider(load_replay_script(config.replay_script))
    if config.provider == "openrouter":
        key = get_openrouter_api_key(env)
        if key is None:
            raise MissingCredentialError(
                f"llm.provider is 'openrouter' but the {OPENROUTER_API_KEY_ENV} environment "
                "variable is not set"
            )
        return OpenRouterProvider.from_api_key(config, key.get_secret_value())
    api_key = get_anthropic_api_key(env)
    if api_key is None:
        raise MissingCredentialError(
            f"llm.provider is 'anthropic' but the {ANTHROPIC_API_KEY_ENV} environment "
            "variable is not set"
        )
    return AnthropicProvider.from_api_key(config, api_key.get_secret_value())


def create_provider(config: LLMConfig, env: Mapping[str, str] | None = None) -> LLMProvider:
    return RetryingProvider(create_base_provider(config, env), config.retry)
