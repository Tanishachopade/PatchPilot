"""Typed configuration loaded from TOML, plus credential lookup from the environment.

Rules enforced here:
- Configuration files never contain secrets. Every model forbids unknown keys,
  so an `api_key = "..."` line in a TOML file is rejected rather than silently used.
- Credentials come only from environment variables and are wrapped in `SecretStr`,
  so they are masked when a config or error is printed.
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, model_validator

ANTHROPIC_API_KEY_ENV = "ANTHROPIC_API_KEY"

Effort = Literal["low", "medium", "high", "xhigh", "max"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]


class ConfigError(Exception):
    """Raised when a configuration file is missing, malformed or invalid."""


class MissingCredentialError(ConfigError):
    """Raised when a provider needs a credential that is not set in the environment."""


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RetryConfig(_StrictModel):
    """Retry policy for transient LLM provider errors (rate limits, 5xx, timeouts)."""

    max_retries: int = Field(default=3, ge=0, le=10)
    initial_backoff_s: float = Field(default=1.0, gt=0)
    max_backoff_s: float = Field(default=30.0, gt=0)
    multiplier: float = Field(default=2.0, ge=1.0)

    @model_validator(mode="after")
    def _check_backoff_bounds(self) -> RetryConfig:
        if self.initial_backoff_s > self.max_backoff_s:
            raise ValueError("initial_backoff_s must not exceed max_backoff_s")
        return self


class LLMConfig(_StrictModel):
    """Model and provider settings.

    `provider` defaults to "replay" so that no configuration path can make a paid
    API call by accident; real runs must opt in with provider = "anthropic".

    `temperature` and `effort` are optional and only sent when set. Current
    Anthropic models reject sampling parameters such as temperature with HTTP 400,
    so the default is to omit it.
    """

    provider: Literal["anthropic", "replay"] = "replay"
    model: str = Field(default="claude-opus-5-5", min_length=1)
    max_output_tokens: int = Field(default=16000, gt=0)
    temperature: float | None = Field(default=None, ge=0.0, le=1.0)
    effort: Effort | None = None
    request_timeout_s: float = Field(default=300.0, gt=0)
    replay_script: Path | None = None
    retry: RetryConfig = RetryConfig()


class AgentLimits(_StrictModel):
    """Hard limits for one agent run. Initial defaults, not tuned values."""

    max_steps: int = Field(default=30, gt=0)
    max_test_runs: int = Field(default=5, gt=0)
    max_wall_seconds: float = Field(default=900.0, gt=0)
    max_total_tokens: int = Field(default=500_000, gt=0)
    max_consecutive_invalid_outputs: int = Field(default=3, gt=0)
    max_tool_calls: int = Field(default=60, gt=0)
    max_consecutive_tool_errors: int = Field(default=5, gt=0)
    max_identical_consecutive_calls: int = Field(default=3, ge=2)
    # Optional. When set, a call whose cost cannot be computed stops the run
    # (fail closed), because the limit could otherwise be exceeded silently.
    max_cost_usd: float | None = Field(default=None, gt=0)


class SandboxConfig(_StrictModel):
    """Docker test-runner settings.

    Network isolation, the non-root user, dropped capabilities and the read-only
    filesystem are NOT configurable: they are fixed in `DockerTestRunner`.
    """

    image: str = Field(default="patchpilot-sandbox:py3.12", pattern=r"^[a-z0-9][a-z0-9._/:@-]*$")
    cpus: float = Field(default=1.0, gt=0, le=16)
    memory_mb: int = Field(default=1024, ge=64, le=16384)
    pids_limit: int = Field(default=256, ge=16, le=4096)
    test_timeout_s: float = Field(default=300.0, gt=0, le=3600)
    docker_binary: str = Field(default="docker", min_length=1)


class LoggingConfig(_StrictModel):
    level: LogLevel = "INFO"


class TelemetryConfig(_StrictModel):
    """OpenTelemetry tracing. Off by default; when off, instrumentation is a no-op."""

    enabled: bool = False
    # "console" writes finished spans as JSON to stderr. OTLP export (for Jaeger)
    # is added in Phase 5 Stage 5B.
    exporter: Literal["console"] = "console"
    service_name: str = Field(default="patchpilot", min_length=1, max_length=100)


class PatchPilotConfig(_StrictModel):
    llm: LLMConfig = LLMConfig()
    agent: AgentLimits = AgentLimits()
    sandbox: SandboxConfig = SandboxConfig()
    logging: LoggingConfig = LoggingConfig()
    telemetry: TelemetryConfig = TelemetryConfig()


def load_config(path: Path | None = None) -> PatchPilotConfig:
    """Load configuration from a TOML file, or return defaults when `path` is None."""
    if path is None:
        return PatchPilotConfig()
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    except FileNotFoundError as exc:
        raise ConfigError(f"Config file not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Config file {path} is not valid TOML: {exc}") from exc
    try:
        return PatchPilotConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"Invalid configuration in {path}:\n{exc}") from exc


def get_anthropic_api_key(env: Mapping[str, str] | None = None) -> SecretStr | None:
    """Return the Anthropic API key from the environment, or None if unset or empty."""
    source = os.environ if env is None else env
    value = source.get(ANTHROPIC_API_KEY_ENV, "").strip()
    return SecretStr(value) if value else None


def known_secrets(env: Mapping[str, str] | None = None) -> list[str]:
    """Secret values to redact from logs and spans, besides key-shaped strings."""
    key = get_anthropic_api_key(env)
    return [key.get_secret_value()] if key is not None else []
