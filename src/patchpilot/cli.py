"""PatchPilot command-line interface (Typer).

Commands:
  patchpilot version
  patchpilot config show [--config PATH]
  patchpilot llm smoke --script PATH [--config PATH] [--pricing PATH]
  patchpilot agent run --repo PATH --issue-file PATH [--script PATH] [--config PATH]
                       [--save-dir DIR]
  patchpilot review show RUN_DIR
  patchpilot review approve RUN_DIR --fingerprint SHA256 --reviewer NAME [--note TEXT]
  patchpilot review reject RUN_DIR --fingerprint SHA256 --reviewer NAME --reason TEXT
  patchpilot review export RUN_DIR --out FILE
  patchpilot eval validate|run|list|report|label ...   (see eval_cli.py)

The smoke command drives the replay provider through the same factory-style
wiring (retry wrapper, request/response types, cost estimation) that the agent
will use. It runs no tools: tool calls in the script are answered with a fixed
"not implemented in Phase 1" tool result.
"""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer

from patchpilot import __version__
from patchpilot.agent.loop import AgentRunner
from patchpilot.agent.result import AgentResult, AgentTask
from patchpilot.config import (
    ANTHROPIC_API_KEY_ENV,
    ConfigError,
    PatchPilotConfig,
    get_anthropic_api_key,
    known_secrets,
    load_config,
)
from patchpilot.domain import TerminationReason
from patchpilot.eval_cli import eval_app
from patchpilot.llm.errors import LLMError
from patchpilot.llm.factory import create_provider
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
from patchpilot.observability.tracing import tracing_session
from patchpilot.review.gate import approve, export_patch, reject, review_state
from patchpilot.review.store import ReviewError, RunStore
from patchpilot.sandbox.docker_runner import DockerTestRunner
from patchpilot.sandbox.patch import PatchPolicyError, validate_patch
from patchpilot.sandbox.workspace import Workspace, WorkspaceError
from patchpilot.tools.base import ToolContext
from patchpilot.tools.registry import build_registry

app = typer.Typer(no_args_is_help=True, help="PatchPilot: evaluated AI issue-resolution agent.")
config_app = typer.Typer(no_args_is_help=True, help="Inspect configuration.")
llm_app = typer.Typer(no_args_is_help=True, help="LLM provider utilities.")
app.add_typer(config_app, name="config")
agent_app = typer.Typer(no_args_is_help=True, help="Run the agent.")
app.add_typer(llm_app, name="llm")
app.add_typer(agent_app, name="agent")
review_app = typer.Typer(
    no_args_is_help=True, help="Human review: approve or reject a saved run, export its patch."
)
app.add_typer(review_app, name="review")
app.add_typer(eval_app, name="eval")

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


def _print_agent_result(result: AgentResult) -> None:
    for step in result.steps:
        typer.echo(
            f"step {step.step}: stop_reason={step.stop_reason.value} "
            f"input_tokens={_format(step.usage.input_tokens)} "
            f"output_tokens={_format(step.usage.output_tokens)}"
        )
        for call in step.tool_calls:
            extra = f" [{call.error_code}] {call.error_message}" if call.error_code else ""
            typer.echo(f"    {call.tool} {json.dumps(call.arguments)} -> {call.status}{extra}")
    m = result.metrics
    typer.echo(
        f"termination_reason: {result.termination_reason.value} ({result.termination_detail})"
    )
    typer.echo(f"outcome: {result.outcome.value}")
    typer.echo(
        f"metrics: steps={m.steps} tool_calls={m.tool_calls} valid={m.valid_tool_calls} "
        f"invalid={m.invalid_tool_calls} tool_errors={m.tool_errors} test_runs={m.test_runs} "
        f"reported_tokens={m.total_tokens} calls_without_usage={m.calls_without_usage} "
        f"est_cost_usd={_format(m.estimated_cost_usd, '.6f')} wall_time_s={m.wall_time_s}"
    )
    if result.submission is not None:
        sub = result.submission
        typer.echo(f"summary: {sub.summary}")
        typer.echo(f"patch_sha256: {sub.patch_sha256}")
        typer.echo("--- proposed patch (NOT evaluated, NOT exported) ---")
        typer.echo(sub.patch, nl=False)


@agent_app.command("run")
def agent_run(
    repo: Annotated[Path, typer.Option(help="Repository to work on. It is never modified.")],
    issue_file: Annotated[Path, typer.Option(help="Text file containing the issue.")],
    script: Annotated[
        Path | None, typer.Option(help="Replay script; overrides llm.replay_script.")
    ] = None,
    config: ConfigOption = None,
    task_id: Annotated[str, typer.Option(help="Identifier recorded in the result.")] = "adhoc",
    pricing: Annotated[Path, typer.Option(help="Price table (TOML) for cost estimates.")] = Path(
        "configs/pricing.toml"
    ),
    json_out: Annotated[
        Path | None, typer.Option(help="Also write the full run record here as JSON.")
    ] = None,
    save_dir: Annotated[
        Path | None,
        typer.Option(help="Save a submitted patch here for human review (run directory)."),
    ] = None,
    keep_workspace: Annotated[
        bool, typer.Option(help="Keep the temporary working copy for inspection.")
    ] = False,
) -> None:
    """Run the agent on a separate working copy of REPO. Prints the proposed patch.

    The patch is not applied to REPO and not exported: approval-gated export is Phase 3.
    Exit code 0 means a patch was submitted, not that the issue was resolved.
    """
    cfg = _load_or_exit(config)
    if script is not None:
        cfg = cfg.model_copy(
            update={
                "llm": cfg.llm.model_copy(update={"provider": "replay", "replay_script": script})
            }
        )
    configure_logging(cfg.logging.level)
    with tracing_session(cfg.telemetry, secrets=known_secrets()):
        try:
            issue = issue_file.read_text(encoding="utf-8")
            task = AgentTask(task_id=task_id, issue=issue)
            provider = create_provider(cfg.llm)
        except (OSError, ValueError, ConfigError, LLMError) as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=2) from exc
        table = load_price_table(pricing) if pricing.exists() else PriceTable()
        try:
            workspace = Workspace.create(repo)
        except (OSError, WorkspaceError) as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=2) from exc
        try:
            typer.echo(f"provider: {provider.name} | working copy: {workspace.root}")
            ctx = ToolContext(
                workspace=workspace,
                test_runner=DockerTestRunner(cfg.sandbox),
                rg_binary=shutil.which("rg"),
            )
            runner = AgentRunner(provider, build_registry(), cfg.agent, price_table=table)
            result = runner.run(task, ctx)
            _print_agent_result(result)
            if json_out is not None:
                json_out.write_text(result.model_dump_json(indent=2), encoding="utf-8")
            if save_dir is not None and result.submission is not None:
                store = RunStore.save(save_dir, result, repo, datetime.now(UTC))
                typer.echo(f"saved for review: {store.directory}")
                typer.echo(f"next: patchpilot review show {store.directory}")
        finally:
            if keep_workspace:
                typer.echo(f"working copy kept at: {workspace.root}")
            else:
                workspace.cleanup()
        if result.termination_reason is not TerminationReason.PATCH_SUBMITTED:
            raise typer.Exit(code=1)


RunDirArg = Annotated[Path, typer.Argument(help="Run directory created by 'agent run --save-dir'.")]
ReviewerOption = Annotated[str, typer.Option(help="Your name, recorded with the decision.")]
FingerprintOption = Annotated[
    str, typer.Option(help="SHA-256 fingerprint of the patch you reviewed (from 'review show').")
]


def _store_or_exit(run_dir: Path) -> RunStore:
    if not run_dir.is_dir():
        typer.echo(f"error: not a run directory: {run_dir}", err=True)
        raise typer.Exit(code=2)
    return RunStore(run_dir)


def _refused(exc: Exception) -> typer.Exit:
    typer.echo(f"refused: {exc}", err=True)
    return typer.Exit(code=1)


@review_app.command("show")
def review_show(run_dir: RunDirArg) -> None:
    """Show a saved run's patch, its fingerprint, validation result and review status."""
    store = _store_or_exit(run_dir)
    try:
        manifest = store.manifest()
        state = review_state(store)
        patch = store.patch_text()
        decisions = store.decisions()
    except ReviewError as exc:
        raise _refused(exc) from exc
    typer.echo(f"run: {manifest.run_id} | task: {manifest.task_id}")
    typer.echo(f"original repository: {manifest.source_repo}")
    typer.echo(f"status: {state.status}")
    typer.echo(f"fingerprint (sha256): {state.current_fingerprint}")
    try:
        checked = validate_patch(patch)
        for f in checked.files:
            typer.echo(f"  {f.change}: {f.path} (+{f.additions} -{f.deletions})")
        typer.echo("validation: passed")
    except PatchPolicyError as exc:
        typer.echo(f"validation: FAILED: {exc}")
    for d in decisions:
        typer.echo(f"decision: {d.at.isoformat()} {d.action} by {d.reviewer} "
                   f"[{d.patch_sha256[:12]}] {d.note}")  # fmt: skip
    typer.echo("--- patch ---")
    typer.echo(patch, nl=False)
    typer.echo("--- end of patch ---")
    if state.status in ("pending", "stale"):
        typer.echo("To approve after reviewing the patch above:")
        typer.echo(f"  patchpilot review approve {run_dir} --fingerprint "
                   f"{state.current_fingerprint} --reviewer NAME")  # fmt: skip


@review_app.command("approve")
def review_approve(
    run_dir: RunDirArg,
    fingerprint: FingerprintOption,
    reviewer: ReviewerOption,
    note: Annotated[str, typer.Option(help="Optional comment.")] = "",
) -> None:
    """Approve exactly the patch with this fingerprint. Approval does not export anything."""
    store = _store_or_exit(run_dir)
    try:
        decision = approve(store, fingerprint=fingerprint, reviewer=reviewer, note=note)
    except (ReviewError, ValueError) as exc:
        raise _refused(exc) from exc
    typer.echo(f"approved {decision.patch_sha256} by {decision.reviewer}")


@review_app.command("reject")
def review_reject(
    run_dir: RunDirArg,
    fingerprint: FingerprintOption,
    reviewer: ReviewerOption,
    reason: Annotated[str, typer.Option(help="Why the patch is rejected.")],
) -> None:
    """Reject the patch with this fingerprint (outcome: user_rejected)."""
    store = _store_or_exit(run_dir)
    try:
        decision = reject(store, fingerprint=fingerprint, reviewer=reviewer, reason=reason)
    except (ReviewError, ValueError) as exc:
        raise _refused(exc) from exc
    typer.echo(f"rejected {decision.patch_sha256} by {decision.reviewer}")


@review_app.command("export")
def review_export(
    run_dir: RunDirArg,
    out: Annotated[Path, typer.Option(help="New file to write the approved patch to.")],
) -> None:
    """Write an APPROVED patch to a new file. Never applies, commits or pushes it."""
    store = _store_or_exit(run_dir)
    try:
        report = export_patch(store, out)
    except ReviewError as exc:
        raise _refused(exc) from exc
    typer.echo(f"exported {report.fingerprint} ({', '.join(report.files)}) to {report.path}")
    typer.echo("The original repository was not modified. Apply it yourself with: git apply")
