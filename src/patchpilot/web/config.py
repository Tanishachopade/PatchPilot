"""Settings for the web backend and the fixed list of model profiles (W7).

The browser never sends a model name, provider or limit: it picks one of the
profiles listed here by name. Each profile points to an ordinary PatchPilot config
file, so a profile has exactly the limits, sandbox settings and provider that file
sets. A profile that can spend money (provider "anthropic" or "openrouter") must
set `agent.max_cost_usd`; such a profile is refused at load time otherwise. This
holds for OpenRouter's free models too: the limit is what stops a run when a call's
cost cannot be computed, for example when a response names a model that the price
table does not list.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from patchpilot.config import ConfigError, PatchPilotConfig, load_config
from patchpilot.llm.openrouter_provider import is_free_model
from patchpilot.web.github import CloneLimits
from patchpilot.web.jobs import PROFILE_NAME, JobStore

# Providers whose calls can cost money. Every profile using one must set a cost limit.
PAID_PROVIDERS = frozenset({"anthropic", "openrouter"})


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class WebSettings(_Strict):
    # "~" is expanded. Working copies live below it, so keep it on a Linux filesystem.
    jobs_dir: Path = Path("~/.local/state/patchpilot/web")
    max_active_jobs: int = Field(default=5, gt=0, le=100)
    poll_s: float = Field(default=1.0, gt=0)
    heartbeat_s: float = Field(default=5.0, gt=0)
    stale_after_s: float = Field(default=60.0, gt=0)
    # Finished jobs (snapshot, review records) are deleted this many days after their
    # last update or review decision, or earlier, least recently active first, when all
    # jobs together exceed max_total_bytes. Approved, not yet exported patches are never
    # deleted automatically; submissions are refused while storage is over the limit.
    retention_days: float = Field(default=7.0, gt=0)
    max_total_bytes: int = Field(default=5 * 1024**3, gt=0)
    # A job is refused (failed, "storage_limit") when less than this is free on disk.
    min_free_bytes: int = Field(default=1024**3, ge=0)
    pricing: Path = Path("configs/pricing.toml")
    clone: CloneLimits = CloneLimits()
    # Approved patches are exported here, to new files with names PatchPilot chooses
    # (created 0700; never inside jobs_dir). "~" is expanded.
    exports_dir: Path = Path("~/PatchPilot-exports")
    # The browser UI listens on 127.0.0.1 only, on this port.
    ui_port: int = Field(default=8502, ge=1024, le=65535)

    @model_validator(mode="after")
    def _stale_after_heartbeats(self) -> WebSettings:
        if self.stale_after_s < 3 * self.heartbeat_s:
            raise ValueError("stale_after_s must be at least 3 x heartbeat_s")
        jobs, exports = self.jobs_path, self.exports_path
        if exports == jobs or exports.is_relative_to(jobs) or jobs.is_relative_to(exports):
            raise ValueError("exports_dir and jobs_dir must not contain each other")
        return self

    @property
    def jobs_path(self) -> Path:
        return self.jobs_dir.expanduser().resolve()

    @property
    def exports_path(self) -> Path:
        return self.exports_dir.expanduser().resolve()


def open_job_store(settings: WebSettings) -> JobStore:
    """The job store with the configured queue and storage limits (both processes)."""
    return JobStore(
        settings.jobs_path,
        max_active_jobs=settings.max_active_jobs,
        max_total_bytes=settings.max_total_bytes,
        min_free_bytes=settings.min_free_bytes,
    )


class ModelProfile(_Strict):
    name: str = Field(pattern=f"^{PROFILE_NAME}$")
    label: str = Field(min_length=1, max_length=120)
    config: Path


class WebConfig(_Strict):
    web: WebSettings = WebSettings()
    profiles: list[ModelProfile] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_names(self) -> WebConfig:
        names = [p.name for p in self.profiles]
        if len(names) != len(set(names)):
            raise ValueError("profile names must be unique")
        return self

    @property
    def profile_names(self) -> list[str]:
        return [p.name for p in self.profiles]


def load_web_config(path: Path) -> WebConfig:
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    except FileNotFoundError as exc:
        raise ConfigError(f"Web config file not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Web config file {path} is not valid TOML: {exc}") from exc
    try:
        return WebConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"Invalid web configuration in {path}:\n{exc}") from exc


def load_profiles(web: WebConfig) -> dict[str, PatchPilotConfig]:
    """Every profile's PatchPilot config, checked. Loaded once, when the worker starts."""
    loaded: dict[str, PatchPilotConfig] = {}
    for profile in web.profiles:
        cfg = load_config(profile.config)
        if cfg.llm.provider in PAID_PROVIDERS and cfg.agent.max_cost_usd is None:
            raise ConfigError(
                f"Profile '{profile.name}' uses a paid provider but sets no agent.max_cost_usd"
            )
        if "free" in profile.name.split("-") and not (
            cfg.llm.provider == "openrouter" and is_free_model(cfg.llm.model)
        ):
            # A profile that promises "free" must name a free model, so that editing the
            # model ID cannot silently turn it into a paid profile.
            raise ConfigError(
                f"Profile '{profile.name}' is named free but does not use an OpenRouter "
                "model ending in ':free'"
            )
        if cfg.llm.provider == "replay" and cfg.llm.replay_script is None:
            raise ConfigError(f"Profile '{profile.name}' uses replay but sets no replay_script")
        loaded[profile.name] = cfg
    return loaded
