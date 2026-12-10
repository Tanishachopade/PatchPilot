"""PatchPilot command-line interface (Typer).

Phase 1 commands:
  patchpilot version
  patchpilot config show [--config PATH]
  patchpilot llm smoke --script PATH [--config PATH] [--pricing PATH]

The smoke command drives the replay provider through the same factory-style
wiring (retry wrapper, request/response types, cost estimation) that the agent
will use. It runs no tools: tool calls in the script are answered with a fixed
"not implemented in Phase 1" tool result.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer

from patchpilot import __version__
from patchpilot.config import (
    ANTHROPIC_API_KEY_ENV,
    ConfigError,
    PatchPilotConfig,
    get_anthropic_api_key,
    load_config,
)
from patchpilot.llm.errors import LLMError
from patchpilot.llm.pricing import PriceTable, estimate_cost_usd, load_price_table
from patchpilot.llm.replay import ReplayProvider, load_replay_script
from patchpilot.llm.retry import RetryingProvider
from patchpilot.llm.types import (
    LLMRequest,
    LLMResponse,
    Message,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
)
from patchpilot.log import configure_logging

app = typer.Typer(no_args_is_help=True, help="PatchPilot: evaluated AI issue-resolution agent.")
config_app = typer.Typer(no_args_is_help=True, help="Inspect configuration.")
llm_app = typer.Typer(no_args_is_help=True, help="LLM provider utilities.")
app.add_typer(config_app, name="config")
app.add_typer(llm_app, name="llm")

ConfigOption = Annotated[
    Path | None, typer.Option("--config", "-c", help="TOML config file (default: built-ins).")
]
UNAVAILABLE = "unavailable"
_PHASE1_TOOL_RESULT = "Tool execution is not implemented in Phase 1 (smoke test only)."


def _load_or_exit(path: Path | None) -> PatchPilotConfig:
    try:
        return load_config(path)
    except ConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc


@app.command()
def version() -> None:
    """Print the PatchPilot version."""
    typer.echo(__version__)


@config_app.command("show")
def config_show(config: ConfigOption = None) -> None:
    """Print the effective configuration as JSON. Secrets are never printed."""
    cfg = _load_or_exit(config)
    key_state = "set" if get_anthropic_api_key() is not None else "not set"
    payload = {
        "config": cfg.model_dump(mode="json"),
        "credentials": {ANTHROPIC_API_KEY_ENV: key_state},
    }
    typer.echo(json.dumps(payload, indent=2))


def _format(value: float | int | None, spec: str = "") -> str:
    return UNAVAILABLE if value is None else format(value, spec)


def _describe(response: LLMResponse) -> list[str]:
    lines = []
    for block in response.content:
        if isinstance(block, TextBlock):
            lines.append(f"    text: {block.text}")
        elif isinstance(block, ToolCallBlock):
            lines.append(f"    tool_call: {block.name} {json.dumps(block.arguments)}")
        else:
            lines.append(f"    opaque ({block.provider})")
    return lines


def _next_user_message(response: LLMResponse) -> Message:
    if response.tool_calls:
        return Message(
            role="user",
            content=[
                ToolResultBlock(tool_call_id=c.id, content=_PHASE1_TOOL_RESULT, is_error=True)
                for c in response.tool_calls
            ],
        )
    return Message(role="user", content=[TextBlock(text="Continue.")])


@llm_app.command("smoke")
def llm_smoke(
    script: Annotated[Path, typer.Option(help="Replay script (JSON).")],
    config: ConfigOption = None,
    pricing: Annotated[Path, typer.Option(help="Price table (TOML) for cost estimates.")] = Path(
        "configs/pricing.toml"
    ),
) -> None:
    """Run a replay script through the provider stack. Needs no API key, makes no network calls."""
    cfg = _load_or_exit(config)
    configure_logging(cfg.logging.level)
    try:
        replay = ReplayProvider(load_replay_script(script))
    except LLMError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    provider = RetryingProvider(replay, cfg.llm.retry)
    table = load_price_table(pricing) if pricing.exists() else PriceTable()

    messages = [Message(role="user", content=[TextBlock(text="PatchPilot smoke test.")])]
    calls = 0
    totals = {"input": 0, "output": 0}
    calls_missing_usage = 0
    typer.echo(f"provider: {provider.name} | script: {script}")
    while replay.remaining > 0:
        request = LLMRequest(system="PatchPilot Phase 1 smoke test.", messages=messages)
        try:
            response = provider.complete(request)
        except LLMError as exc:
            typer.echo(f"call {calls + 1}: FAILED ({exc.error_type}): {exc}", err=True)
            raise typer.Exit(code=1) from exc
        calls += 1
        usage = response.usage
        cost = estimate_cost_usd(usage, response.model, table)
        typer.echo(
            f"call {calls}: stop_reason={response.stop_reason.value} "
            f"attempts={response.attempts} input_tokens={_format(usage.input_tokens)} "
            f"output_tokens={_format(usage.output_tokens)} "
            f"est_cost_usd={_format(cost, '.6f')}"
        )
        for line in _describe(response):
            typer.echo(line)
        if usage.input_tokens is None or usage.output_tokens is None:
            calls_missing_usage += 1
        else:
            totals["input"] += usage.input_tokens
            totals["output"] += usage.output_tokens
        messages = [*messages, response.as_assistant_message(), _next_user_message(response)]

    typer.echo(
        f"summary: calls={calls} reported_input_tokens={totals['input']} "
        f"reported_output_tokens={totals['output']} "
        f"calls_without_usage={calls_missing_usage}"
    )
