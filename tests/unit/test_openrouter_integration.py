"""OpenRouter wired into PatchPilot: factory, configuration, cost, web profiles, the
worker and the CLI, and the credential isolation around them. HTTP is mocked; no
request leaves the process."""

from __future__ import annotations

import json
import logging
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest
from typer.testing import CliRunner

from patchpilot import cli
from patchpilot.config import (
    ConfigError,
    LLMConfig,
    MissingCredentialError,
    PatchPilotConfig,
    get_openrouter_api_key,
    known_secrets,
    load_config,
)
from patchpilot.dashboard import launch as dashboard_launch
from patchpilot.llm import errors
from patchpilot.llm.factory import create_base_provider, create_provider
from patchpilot.llm.openrouter_provider import BASE_URL, OpenRouterProvider
from patchpilot.llm.pricing import estimate_cost_usd, load_price_table
from patchpilot.llm.retry import RetryingProvider
from patchpilot.llm.types import LLMResponse, StopReason, TextBlock, ToolCallBlock, Usage
from patchpilot.log import SecretRedactionFilter
from patchpilot.observability.attributes import model_identifier
from patchpilot.observability.tracing import FILTERED
from patchpilot.sandbox import docker_runner
from patchpilot.web import auth
from patchpilot.web import github as gh
from patchpilot.web import launch as web_launch
from patchpilot.web.config import WebConfig, load_profiles, load_web_config
from patchpilot.web.jobs import JobStore
from patchpilot.web.worker import Worker
from tests.unit.test_web_worker import ISSUE, URL, Harness, git

ROOT = Path(__file__).resolve().parents[2]
FREE = "z-ai/glm-5.3:free"
KEY = "sk-or-v1-" + "5e" * 32
runner = CliRunner()


@pytest.fixture
def origin(tmp_path: Path) -> Path:
    """A local origin repository holding the sample project (as in test_web_worker)."""
    repo = tmp_path / "origin"
    shutil.copytree(ROOT / "tests" / "fixtures" / "sample_repo", repo)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "sample")
    return repo


def _openrouter(**overrides: Any) -> LLMConfig:
    return LLMConfig(**{"provider": "openrouter", "model": FREE, **overrides})


# -- factory -----------------------------------------------------------------------------


def test_factory_selects_openrouter_and_wraps_it_with_retries() -> None:
    env = {"OPENROUTER_API_KEY": KEY}
    base = create_base_provider(_openrouter(), env)
    assert isinstance(base, OpenRouterProvider)
    wrapped = create_provider(_openrouter(), env)
    assert isinstance(wrapped, RetryingProvider)
    assert wrapped.name == "openrouter"


def test_factory_requires_the_openrouter_key_and_ignores_the_anthropic_one() -> None:
    for env in ({}, {"OPENROUTER_API_KEY": "  "}, {"ANTHROPIC_API_KEY": "sk-ant-x"}):
        with pytest.raises(MissingCredentialError, match="OPENROUTER_API_KEY") as caught:
            create_provider(_openrouter(), env)
        assert "sk-" not in str(caught.value)


def test_anthropic_and_replay_providers_are_unchanged() -> None:
    assert create_provider(
        LLMConfig(provider="anthropic"), {"ANTHROPIC_API_KEY": "sk-ant-x"}
    ).name == ("anthropic")
    with pytest.raises(MissingCredentialError, match="ANTHROPIC_API_KEY"):
        create_provider(LLMConfig(provider="anthropic"), {"OPENROUTER_API_KEY": KEY})
    replay = LLMConfig(replay_script=ROOT / "configs" / "replay" / "smoke.json")
    assert create_provider(replay).name == "replay"


# -- configuration -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "model",
    [
        "z-ai/glm-5.3:free",
        "nvidia/nemotron-3-ultra-550b-a55b:free",
        "anthropic/claude-sonnet-4.5",
        "qwen/Qwen3-Coder",
    ],
)
def test_openrouter_model_ids_are_accepted(model: str) -> None:
    assert _openrouter(model=model).model == model


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"model": "claude-opus-5-5"}, "exact OpenRouter model ID"),
        ({"model": "z-ai/glm 5.3"}, "exact OpenRouter model ID"),
        ({"model": "https://evil.example/x"}, "exact OpenRouter model ID"),
        ({"model": "a/b/c"}, "exact OpenRouter model ID"),
        ({"model": "openrouter/auto"}, "routers"),
        ({"model": "openrouter/free"}, "routers"),
        ({"effort": "max"}, "'low', 'medium' or 'high'"),
    ],
)
def test_invalid_openrouter_settings_are_refused(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _openrouter(**overrides)


def test_no_base_url_or_key_can_be_configured(tmp_path: Path) -> None:
    for line in ('base_url = "https://evil.example"', 'api_key = "sk-or-v1-x"'):
        path = tmp_path / "c.toml"
        path.write_text(f'[llm]\nprovider = "openrouter"\nmodel = "{FREE}"\n{line}\n')
        with pytest.raises(ConfigError, match="Extra inputs"):
            load_config(path)


def test_key_lookup_and_known_secrets() -> None:
    assert get_openrouter_api_key({}) is None
    key = get_openrouter_api_key({"OPENROUTER_API_KEY": f" {KEY} "})
    assert key is not None and key.get_secret_value() == KEY
    assert KEY not in repr(key)
    assert known_secrets({"OPENROUTER_API_KEY": KEY, "ANTHROPIC_API_KEY": "sk-ant-a"}) == [
        "sk-ant-a",
        KEY,
    ]


def test_log_redaction_covers_openrouter_keys() -> None:
    redactor = SecretRedactionFilter()
    assert KEY not in redactor.redact(f"failed with {KEY}")
    record = logging.LogRecord("patchpilot", logging.ERROR, __file__, 1, "key=%s", (KEY,), None)
    redactor.filter(record)
    assert KEY not in record.getMessage()


def test_openrouter_model_ids_and_keys_are_filtered_in_traces() -> None:
    """The Stage 5 trace rules are unchanged: a model name with a slash is not a safe
    token, so OpenRouter IDs are exported as [filtered] (the provider name is not)."""
    assert model_identifier(FREE) == FILTERED
    assert model_identifier(KEY) == FILTERED


# -- cost --------------------------------------------------------------------------------


def test_bundled_price_table_lists_the_free_model_at_zero_with_a_source() -> None:
    table = load_price_table(ROOT / "configs" / "pricing.toml")
    price = table.models[FREE]
    assert price.input_per_mtok == price.output_per_mtok == 0
    assert "openrouter.ai" in price.source
    usage = Usage(input_tokens=10_000, output_tokens=2_000, cache_read_input_tokens=500)
    assert estimate_cost_usd(usage, FREE, table) == 0.0


def test_an_unlisted_openrouter_model_has_an_unknown_cost_not_zero() -> None:
    table = load_price_table(ROOT / "configs" / "pricing.toml")
    usage = Usage(input_tokens=10, output_tokens=2)
    assert estimate_cost_usd(usage, "z-ai/glm-5.3", table) is None
    assert estimate_cost_usd(usage, "some/other-model:free", table) is None


# -- web profiles ------------------------------------------------------------------------


def test_bundled_web_config_has_the_openrouter_free_profile() -> None:
    web = load_web_config(ROOT / "configs" / "web.toml")
    assert "openrouter-free" in web.profile_names
    profiles = load_profiles(web)
    cfg = profiles["openrouter-free"]
    assert cfg.llm.provider == "openrouter"
    assert cfg.llm.model.endswith(":free")
    assert cfg.agent.max_cost_usd is not None
    table = load_price_table(ROOT / web.web.pricing)
    assert cfg.llm.model in table.models  # its cost is known (zero), not guessed
    assert profiles["claude-opus"].llm.provider == "anthropic"
    assert profiles["replay-demo"].llm.provider == "replay"


def _profile_web(tmp_path: Path, name: str, toml: str) -> WebConfig:
    path = tmp_path / f"{name}.toml"
    path.write_text(toml)
    return WebConfig.model_validate(
        {"profiles": [{"name": name, "label": name, "config": str(path)}]}
    )


def test_an_openrouter_profile_needs_a_cost_limit(tmp_path: Path) -> None:
    web = _profile_web(
        tmp_path, "openrouter-paid", '[llm]\nprovider = "openrouter"\nmodel = "z-ai/glm-5.3"\n'
    )
    with pytest.raises(ConfigError, match="max_cost_usd"):
        load_profiles(web)


@pytest.mark.parametrize(
    "llm",
    [
        'provider = "openrouter"\nmodel = "z-ai/glm-5.3"',
        'provider = "anthropic"\nmodel = "claude-opus-5-5"',
    ],
)
def test_a_profile_named_free_must_use_a_free_model(tmp_path: Path, llm: str) -> None:
    web = _profile_web(tmp_path, "my-free", f"[llm]\n{llm}\n[agent]\nmax_cost_usd = 1.0\n")
    with pytest.raises(ConfigError, match="named free"):
        load_profiles(web)


def test_a_free_profile_with_a_free_model_loads(tmp_path: Path) -> None:
    web = _profile_web(
        tmp_path,
        "other-free",
        f'[llm]\nprovider = "openrouter"\nmodel = "{FREE}"\n[agent]\nmax_cost_usd = 0.01\n',
    )
    assert load_profiles(web)["other-free"].llm.model == FREE


# -- credential isolation ----------------------------------------------------------------


def test_the_ui_process_never_receives_the_openrouter_key() -> None:
    parent = {"PATH": "/usr/bin", "HOME": "/home/u", "OPENROUTER_API_KEY": KEY}
    child = web_launch.child_environment("a" * 64, parent)
    assert "OPENROUTER_API_KEY" not in child
    assert KEY not in json.dumps(child)
    # ...and the UI refuses to run if it ever had one.
    assert auth.secret_names({"OPENROUTER_API_KEY": KEY}) == ["OPENROUTER_API_KEY"]


def test_the_dashboard_never_receives_provider_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-x")
    env = dashboard_launch.child_environment()
    assert "OPENROUTER_API_KEY" not in env
    assert "ANTHROPIC_API_KEY" not in env


def test_git_and_docker_subprocesses_never_receive_the_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    assert KEY not in json.dumps(gh._git_environment(tmp_path))
    assert KEY not in json.dumps(docker_runner.docker_cli_env())


# -- worker ------------------------------------------------------------------------------


def _harness_with_openrouter(
    tmp_path: Path, origin: Path, responses: list[httpx2.Response]
) -> tuple[Harness, list[httpx2.Request]]:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return responses.pop(0) if responses else responses_exhausted()

    def responses_exhausted() -> httpx2.Response:
        raise AssertionError("more calls than scripted")

    def make_provider(llm: LLMConfig) -> RetryingProvider:
        client = httpx2.Client(
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {KEY}"},
            transport=httpx2.MockTransport(handler),
        )
        return RetryingProvider(
            OpenRouterProvider(llm, client, secret=KEY), llm.retry, sleep=lambda _s: None
        )

    harness = Harness(tmp_path, origin, make_provider=make_provider)
    cfg = PatchPilotConfig.model_validate(
        {"llm": {"provider": "openrouter", "model": FREE}, "agent": {"max_cost_usd": 0.05}}
    )
    web = WebConfig.model_validate(
        {
            "web": harness.web.web.model_dump(),
            "profiles": [{"name": "openrouter-free", "label": "free", "config": "unused.toml"}],
        }
    )
    harness.web = web
    harness.worker = Worker(
        harness.store,
        web,
        {"openrouter-free": cfg},
        clone=harness.clone,
        make_test_runner=harness.make_runner,
        make_provider=make_provider,
        remove_containers=harness.remove,
    )
    return harness, seen


def _all_job_text(store: JobStore) -> str:
    return "\n".join(
        p.read_text(errors="replace") for p in Path(store.root).rglob("*") if p.is_file()
    )


def _chat(message: dict[str, Any], finish: str) -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "id": "gen-1",
            "model": FREE,
            "choices": [{"finish_reason": finish, "message": message}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10, "cost": 0},
        },
    )


def test_worker_runs_an_openrouter_job_without_storing_key_or_reasoning(
    tmp_path: Path, origin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    responses = [
        _chat(
            {
                "content": None,
                "reasoning": "PRIVATE-REASONING-TEXT",
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "list_files", "arguments": "{}"},
                    }
                ],
            },
            "tool_calls",
        ),
        _chat({"content": "I cannot fix this."}, "stop"),
        _chat({"content": "Still nothing."}, "stop"),
        _chat({"content": "Done."}, "stop"),
    ]
    harness, seen = _harness_with_openrouter(tmp_path, origin, responses)
    job_id = harness.store.submit(
        URL, ISSUE, "openrouter-free", harness.web.profile_names, datetime.now(UTC)
    ).job_id
    harness.worker.run_once()
    status = harness.store.status(job_id)
    assert status.state == "finished"
    assert len(seen) >= 2
    assert all(r.headers["authorization"] == f"Bearer {KEY}" for r in seen)
    # The second request carries the tool result for the first call.
    second = json.loads(seen[1].content)
    assert any(m.get("role") == "tool" and m["tool_call_id"] == "c1" for m in second["messages"])
    stored = _all_job_text(harness.store)
    assert KEY not in stored
    assert "PRIVATE-REASONING-TEXT" not in stored


def test_worker_reports_a_model_error_clearly_without_the_key(tmp_path: Path, origin: Path) -> None:
    unauthorised = httpx2.Response(401, json={"error": {"code": 401, "message": "User not found."}})
    harness, _seen = _harness_with_openrouter(tmp_path, origin, [unauthorised])
    job_id = harness.store.submit(
        URL, ISSUE, "openrouter-free", harness.web.profile_names, datetime.now(UTC)
    ).job_id
    harness.worker.run_once()
    status = harness.store.status(job_id)
    assert status.state == "finished"
    assert status.termination_reason is not None
    assert status.termination_reason.value == "model_error"
    assert "authentication" in status.message
    assert "OPENROUTER_API_KEY" in status.message
    assert KEY not in _all_job_text(harness.store)


def test_worker_fails_a_job_clearly_when_the_key_is_missing(tmp_path: Path, origin: Path) -> None:
    harness, _ = _harness_with_openrouter(tmp_path, origin, [])
    harness.worker._make_provider = create_provider  # the real factory, no key set
    job_id = harness.store.submit(
        URL, ISSUE, "openrouter-free", harness.web.profile_names, datetime.now(UTC)
    ).job_id
    harness.worker.run_once()
    status = harness.store.status(job_id)
    assert status.state == "failed"
    assert status.error_code == "setup_failed"
    assert "OPENROUTER_API_KEY" in status.message


# -- CLI ---------------------------------------------------------------------------------


def test_config_show_reports_the_openrouter_key_state_only(monkeypatch: pytest.MonkeyPatch) -> None:
    result = runner.invoke(cli.app, ["config", "show"])
    assert json.loads(result.stdout)["credentials"]["OPENROUTER_API_KEY"] == "not set"
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    result = runner.invoke(cli.app, ["config", "show"])
    assert json.loads(result.stdout)["credentials"]["OPENROUTER_API_KEY"] == "set"
    assert KEY not in result.output


class FakeProvider:
    name = "openrouter"

    def __init__(self, outcome: LLMResponse | errors.LLMError) -> None:
        self.outcome = outcome
        self.llm: LLMConfig | None = None
        self.requests: list[Any] = []

    def complete(self, request: Any) -> LLMResponse:
        self.requests.append(request)
        if isinstance(self.outcome, errors.LLMError):
            raise self.outcome
        return self.outcome


def _install(monkeypatch: pytest.MonkeyPatch, fake: FakeProvider) -> None:
    def factory(llm: LLMConfig) -> FakeProvider:
        fake.llm = llm
        return fake

    monkeypatch.setattr(cli, "create_provider", factory)


FREE_CONFIG = str(ROOT / "configs" / "web" / "openrouter-free.toml")


def _response(*blocks: Any, model: str = FREE) -> LLMResponse:
    return LLMResponse(
        content=list(blocks),
        stop_reason=StopReason.TOOL_USE,
        model=model,
        usage=Usage(input_tokens=50, output_tokens=8),
    )


def test_llm_check_passes_when_the_model_calls_the_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeProvider(
        _response(ToolCallBlock(id="c", name="report_status", arguments={"status": "ok"}))
    )
    _install(monkeypatch, fake)
    result = runner.invoke(cli.app, ["llm", "check", "--config", FREE_CONFIG])
    assert result.exit_code == 0, result.output
    assert "OK: the key works" in result.output
    assert "est_cost_usd=0.000000" in result.output
    assert fake.llm is not None and fake.llm.max_output_tokens <= 2048
    assert [t.name for t in fake.requests[0].tools] == ["report_status"]


def test_llm_check_fails_when_the_model_does_not_call_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, FakeProvider(_response(TextBlock(text="ok"))))
    result = runner.invoke(cli.app, ["llm", "check", "--config", FREE_CONFIG])
    assert result.exit_code == 1
    assert "no_tool_call" in result.output


@pytest.mark.parametrize(
    ("error", "hint"),
    [
        (errors.AuthenticationError("OpenRouter HTTP 401"), "API key was rejected"),
        (errors.NotFoundError("OpenRouter HTTP 404"), "none of its endpoints supports tool"),
        (
            errors.RetriesExhaustedError(4, errors.RateLimitError("OpenRouter HTTP 429")),
            "rate limit",
        ),
        (errors.QuotaExceededError("OpenRouter HTTP 429"), "daily quota"),
    ],
)
def test_llm_check_explains_failures(
    monkeypatch: pytest.MonkeyPatch, error: errors.LLMError, hint: str
) -> None:
    _install(monkeypatch, FakeProvider(error))
    result = runner.invoke(cli.app, ["llm", "check", "--config", FREE_CONFIG])
    assert result.exit_code == 1
    assert error.error_type in result.output
    assert hint in result.output


def test_llm_check_reports_a_missing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    result = runner.invoke(cli.app, ["llm", "check", "--config", FREE_CONFIG])
    assert result.exit_code == 2
    assert "OPENROUTER_API_KEY" in result.output


def test_llm_check_refuses_paid_and_replay_configs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeProvider(_response(TextBlock(text="x")))
    _install(monkeypatch, fake)
    paid = tmp_path / "paid.toml"
    paid.write_text('[llm]\nprovider = "openrouter"\nmodel = "z-ai/glm-5.3"\n')
    for config in (paid, ROOT / "configs" / "web" / "anthropic.toml"):
        result = runner.invoke(cli.app, ["llm", "check", "--config", str(config)])
        assert result.exit_code == 2
        assert "--allow-paid" in result.output
    replay = ROOT / "configs" / "web" / "replay-demo.toml"
    result = runner.invoke(cli.app, ["llm", "check", "--config", str(replay)])
    assert result.exit_code == 2
    assert "replay" in result.output
    assert fake.requests == []  # nothing was called


def test_llm_check_warns_when_the_model_has_no_price(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeProvider(
        _response(
            ToolCallBlock(id="c", name="report_status", arguments={"status": "ok"}),
            model="z-ai/glm-5.3",
        )
    )
    _install(monkeypatch, fake)
    result = runner.invoke(cli.app, ["llm", "check", "--config", FREE_CONFIG])
    assert result.exit_code == 0
    assert "no price for 'z-ai/glm-5.3'" in result.output
