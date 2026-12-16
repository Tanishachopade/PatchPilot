"""PatchPilot command-line interface (Typer).

Commands:
  patchpilot version
  patchpilot config show [--config PATH]
  patchpilot llm smoke --script PATH [--config PATH] [--pricing PATH]
  patchpilot llm check --config PATH [--pricing PATH] [--allow-paid]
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

`llm check` is the one command that deliberately makes a real model call: a single
small request offering one tool, to confirm that the API key works, the model is
available and the model calls tools. It refuses to make a paid call unless
`--allow-paid` is given (OpenRouter models ending in ":free" are not paid).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer

from patchpilot import __version__
from patchpilot.agent.result import AgentResult, AgentTask
from patchpilot.agent.service import price_table_or_empty, run_agent
from patchpilot.config import (
    ANTHROPIC_API_KEY_ENV,
    OPENROUTER_API_KEY_ENV,
    ConfigError,
    PatchPilotConfig,
    get_anthropic_api_key,
    get_openrouter_api_key,
    known_secrets,
    load_config,
)
from patchpilot.domain import TerminationReason
from patchpilot.eval_cli import eval_app
from patchpilot.llm.errors import LLMError
from patchpilot.llm.factory import create_provider
from patchpilot.llm.openrouter_provider import is_free_model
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
    ToolSpec,
)
from patchpilot.log import configure_logging
from patchpilot.observability.tracing import tracing_session
from patchpilot.review.gate import approve, export_patch, reject, review_state
from patchpilot.review.store import ReviewError, RunStore
from patchpilot.sandbox.docker_runner import DockerTestRunner
from patchpilot.sandbox.patch import PatchPolicyError, validate_patch
from patchpilot.sandbox.workspace import Workspace, WorkspaceError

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


@app.command()
def dashboard(
    db: Annotated[
        Path, typer.Option(help="Evaluation result database (read only; never created).")
    ] = Path("results/evaluations.sqlite3"),
    runs_dir: Annotated[
        Path | None, typer.Option(help="Also list runs saved with `agent run --save-dir`.")
    ] = None,
    jaeger_url: Annotated[
        str | None, typer.Option(help="Jaeger UI base URL, e.g. http://localhost:16686.")
    ] = None,
    service: Annotated[str, typer.Option(help="Service name the traces use.")] = "patchpilot",
    port: Annotated[int, typer.Option(help="Local port (the server binds 127.0.0.1).")] = 8501,
) -> None:
    """Open the read-only observability dashboard (needs the `dashboard` extra)."""
    from patchpilot.dashboard import launch

    if not launch.streamlit_installed():
        typer.echo(
            "The dashboard needs Streamlit: install it with `uv sync --extra dashboard`.",
            err=True,
        )
        raise typer.Exit(2)
    try:
        command = launch.build_command(db, runs_dir, jaeger_url, service, port)
    except launch.DashboardError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from exc
    typer.echo(f"PatchPilot dashboard on http://127.0.0.1:{port} (Ctrl-C to stop)")
    raise typer.Exit(launch.launch(command))


@app.command()
def web(
    web_config: Annotated[
        Path, typer.Option(help="Web settings and model profiles (TOML).")
    ] = Path("configs/web.toml"),
    db: Annotated[
        Path, typer.Option(help="Evaluation result database for the Observability pages.")
    ] = Path("results/evaluations.sqlite3"),
    runs_dir: Annotated[
        Path | None, typer.Option(help="Also list runs saved with `agent run --save-dir`.")
    ] = None,
    jaeger_url: Annotated[
        str | None, typer.Option(help="Jaeger UI base URL, e.g. http://localhost:16686.")
    ] = None,
    service: Annotated[str, typer.Option(help="Service name the traces use.")] = "patchpilot",
    port: Annotated[
        int | None, typer.Option(help="Local port (default: ui_port from the web config).")
    ] = None,
) -> None:
    """Open the web UI: Agent Workspace and the read-only dashboard (needs the
    `dashboard` extra). Binds 127.0.0.1 only and requires the access token printed
    here. Start `patchpilot worker` separately to run the queued jobs."""
    from patchpilot.dashboard import launch as dashboard_launch
    from patchpilot.web import auth
    from patchpilot.web import launch as web_launch
    from patchpilot.web.config import load_web_config, open_job_store
    from patchpilot.web.jobs import JobError

    if not dashboard_launch.streamlit_installed():
        typer.echo(
            "The web UI needs Streamlit: install it with `uv sync --extra dashboard`.", err=True
        )
        raise typer.Exit(2)
    try:
        settings = load_web_config(web_config).web
        open_job_store(settings)  # create the jobs directory now; fail early if unusable
        chosen = settings.ui_port if port is None else port
        command = web_launch.build_command(
            web_config=web_config,
            db=db,
            runs_dir=runs_dir,
            jaeger_url=jaeger_url,
            service=service,
            port=chosen,
        )
    except (ConfigError, JobError, OSError, web_launch.LaunchError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from exc
    token = auth.new_token()
    env = web_launch.child_environment(auth.token_hash(token))
    typer.echo("PatchPilot web UI (localhost only). Open this sign-in link in your browser:")
    typer.echo(f"  {web_launch.sign_in_url(chosen, token)}")
    typer.echo("The token is new for every start; keep it private. Ctrl-C stops the UI.")
    typer.echo(f"Start the worker separately: patchpilot worker --web-config {web_config}")
    raise typer.Exit(web_launch.launch(command, env))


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

    def state(present: bool) -> str:
        return "set" if present else "not set"

    payload = {
        "config": cfg.model_dump(mode="json"),
        "credentials": {
            ANTHROPIC_API_KEY_ENV: state(get_anthropic_api_key() is not None),
            OPENROUTER_API_KEY_ENV: state(get_openrouter_api_key() is not None),
        },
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


_CHECK_TOOL = ToolSpec(
    name="report_status",
    description="Report that tool calling works. Call it with status 'ok'.",
    input_schema={
        "type": "object",
        "properties": {"status": {"type": "string", "enum": ["ok"]}},
        "required": ["status"],
        "additionalProperties": False,
    },
)
_CHECK_MAX_OUTPUT_TOKENS = 2048
_CHECK_HINTS = {
    "authentication": "The API key was rejected: check the key in the environment variable.",
    "permission_denied": "The account may not use this model, or it has no credits for it.",
    "not_found": "The model is unavailable, or none of its endpoints supports tool calling.",
    "rate_limit": "The rate limit is reached: wait and try again.",
    "quota_exceeded": "The rate limit or daily quota is used up: wait until it resets.",
    "retries_exhausted": "Every retry failed (often a rate limit on free models): try later.",
    "unexpected_charge": "A model configured as free was charged: check the model ID.",
}


def _is_paid(cfg: PatchPilotConfig) -> bool:
    return not (cfg.llm.provider == "openrouter" and is_free_model(cfg.llm.model))


@llm_app.command("check")
def llm_check(
    config: Annotated[Path, typer.Option(help="PatchPilot config naming the provider and model.")],
    pricing: Annotated[Path, typer.Option(help="Price table (TOML) for cost estimates.")] = Path(
        "configs/pricing.toml"
    ),
    allow_paid: Annotated[
        bool, typer.Option("--allow-paid", help="Allow the check to make one paid call.")
    ] = False,
) -> None:
    """Make ONE real model call that offers a tool: checks the key, model and tool calling."""
    cfg = _load_or_exit(config)
    configure_logging(cfg.logging.level, secrets=known_secrets())
    if cfg.llm.provider == "replay":
        typer.echo("error: llm check tests a real provider; this config uses replay", err=True)
        raise typer.Exit(code=2)
    if _is_paid(cfg) and not allow_paid:
        typer.echo(
            f"error: model '{cfg.llm.model}' ({cfg.llm.provider}) is paid; "
            "pass --allow-paid to make one paid call",
            err=True,
        )
        raise typer.Exit(code=2)
    llm = cfg.llm.model_copy(
        update={"max_output_tokens": min(cfg.llm.max_output_tokens, _CHECK_MAX_OUTPUT_TOKENS)}
    )
    try:
        provider = create_provider(llm)
    except (ConfigError, LLMError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    request = LLMRequest(
        system="You are checking that tool calling works. Answer only by calling the tool.",
        messages=[
            Message(
                role="user",
                content=[TextBlock(text="Call the report_status tool with status 'ok'.")],
            )
        ],
        tools=[_CHECK_TOOL],
    )
    typer.echo(f"provider: {provider.name} | model: {llm.model}")
    try:
        response = provider.complete(request)
    except LLMError as exc:
        typer.echo(f"FAILED ({exc.error_type}): {exc}", err=True)
        hint = _CHECK_HINTS.get(exc.error_type)
        if hint:
            typer.echo(f"hint: {hint}", err=True)
        raise typer.Exit(code=1) from exc
    usage = response.usage
    cost = estimate_cost_usd(usage, response.model, price_table_or_empty(pricing))
    typer.echo(
        f"response: model={response.model} stop_reason={response.stop_reason.value} "
        f"attempts={response.attempts} input_tokens={_format(usage.input_tokens)} "
        f"output_tokens={_format(usage.output_tokens)} est_cost_usd={_format(cost, '.6f')}"
    )
    calls = [c for c in response.tool_calls if c.name == _CHECK_TOOL.name]
    if not calls:
        typer.echo(
            "FAILED (no_tool_call): the model answered without calling the tool, so it "
            "cannot drive PatchPilot's tools reliably; choose another model",
            err=True,
        )
        raise typer.Exit(code=1)
    if calls[0].arguments != {"status": "ok"}:
        typer.echo("WARNING: the tool was called, but with unexpected arguments", err=True)
    if cost is None:
        typer.echo(
            f"WARNING: no price for '{response.model}' in {pricing}; a run with a cost "
            "limit stops after the first call until the price table lists it",
            err=True,
        )
    typer.echo("OK: the key works, the model is available and it calls tools")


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
        table = price_table_or_empty(pricing)
        try:
            workspace = Workspace.create(repo)
        except (OSError, WorkspaceError) as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=2) from exc
        try:
            typer.echo(f"provider: {provider.name} | working copy: {workspace.root}")
            result = run_agent(
                cfg,
                provider,
                task,
                workspace,
                test_runner=DockerTestRunner(cfg.sandbox),
                price_table=table,
            )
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


@app.command()
def worker(
    web_config: Annotated[
        Path, typer.Option(help="Web settings and model profiles (TOML).")
    ] = Path("configs/web.toml"),
    config: ConfigOption = None,
    until_idle: Annotated[
        bool, typer.Option(help="Exit once the queue is empty instead of waiting for jobs.")
    ] = False,
) -> None:
    """Run queued web jobs, one at a time. The only web process that holds the API key.

    --config supplies logging, telemetry and the Docker binary; each job runs with the
    config of the model profile it selected. Ctrl-C cancels the job in progress and exits.
    """
    import os
    import signal
    import tempfile
    import threading

    from patchpilot.web.config import load_profiles, load_web_config, open_job_store
    from patchpilot.web.jobs import JobError
    from patchpilot.web.worker import Worker

    cfg = _load_or_exit(config)
    try:
        web = load_web_config(web_config)
        profiles = load_profiles(web)
        store = open_job_store(web.web)
    except (ConfigError, JobError, OSError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    lock = store.try_worker_lock()
    if lock is None:
        typer.echo(f"error: another worker is already running for {store.root}", err=True)
        raise typer.Exit(code=2)
    configure_logging(cfg.logging.level)
    # Working copies and test-output directories go below the jobs directory, so a
    # restarted worker can remove what a crashed one left behind (and nothing else).
    tempfile.tempdir = str(store.tmp_dir)
    stop = threading.Event()
    runner = Worker(store, web, profiles, docker_binary=cfg.sandbox.docker_binary)

    def on_signal(signum: int, _frame: object) -> None:
        stop.set()
        runner.cancel_current()

    previous = {sig: signal.signal(sig, on_signal) for sig in (signal.SIGINT, signal.SIGTERM)}
    typer.echo(f"worker: jobs in {store.root} | profiles: {', '.join(web.profile_names)}")
    try:
        with tracing_session(cfg.telemetry, secrets=known_secrets()), runner.beacon():
            runner.start()
            runner.serve(stop, until_idle=until_idle)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        tempfile.tempdir = None
        os.close(lock)
    typer.echo("worker: stopped")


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
