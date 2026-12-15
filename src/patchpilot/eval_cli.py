"""`patchpilot eval ...` commands: dataset validation, experiments, reports, labels.

patchpilot eval validate [--dataset DIR] [--verify]
patchpilot eval run CONFIG [--db FILE]
patchpilot eval list [--db FILE]
patchpilot eval report [EXPERIMENT_ID] [--db FILE] [--json]
patchpilot eval label RUN_ID --category CATEGORY --evidence TEXT [--db FILE]
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer

from patchpilot.config import ConfigError, known_secrets, load_config
from patchpilot.evaluation.experiment import (
    EvaluationRunner,
    ExperimentConfigError,
    RunPlan,
    docker_runner_factory,
    load_experiment_config,
)
from patchpilot.evaluation.failures import FailureCategory, FailureObservation
from patchpilot.evaluation.grader import verify_task
from patchpilot.evaluation.metrics import GroupSummary, Rate, Stat, aggregate
from patchpilot.evaluation.store import ResultStore, StoreError
from patchpilot.evaluation.task import DatasetError, load_dataset
from patchpilot.log import configure_logging
from patchpilot.observability.tracing import tracing_session
from patchpilot.sandbox.docker_runner import TestRunnerError

DEFAULT_DB = Path("results/evaluations.sqlite3")
eval_app = typer.Typer(no_args_is_help=True, help="Benchmark evaluation (Phase 4).")
DbOption = Annotated[Path, typer.Option("--db", help="SQLite result database.")]


def _fail(message: str, code: int = 2) -> typer.Exit:
    typer.echo(f"error: {message}", err=True)
    return typer.Exit(code=code)


@eval_app.command("validate")
def validate(
    dataset: Annotated[Path, typer.Option(help="Dataset root.")] = Path("evaluation_data"),
    verify: Annotated[
        bool,
        typer.Option(
            help="Also run the hidden tests in Docker: they must fail on the snapshot "
            "and pass with the reference fix."
        ),
    ] = False,
    config: Annotated[Path | None, typer.Option(help="PatchPilot config (sandbox).")] = None,
) -> None:
    """Check every task's format, provenance and hidden-test separation."""
    try:
        tasks = load_dataset(dataset)
    except DatasetError as exc:
        typer.echo(f"INVALID dataset {dataset}:\n{exc}", err=True)
        raise typer.Exit(code=1) from exc
    for task in tasks:
        t = task.task
        typer.echo(
            f"ok  {t.id}  split={t.split}  kind={t.provenance.kind}  "
            f"fail_to_pass={len(t.tests.fail_to_pass)} pass_to_pass={len(t.tests.pass_to_pass)}"
            f"  hidden_files={len(task.hidden_files)}"
            f"  reference={'yes' if task.reference_patch else 'no'}"
        )
    typer.echo(f"{len(tasks)} task(s) valid (static checks)")
    if not verify:
        return
    try:
        cfg = load_config(config)
    except ConfigError as exc:
        raise _fail(str(exc)) from exc
    runner = docker_runner_factory(cfg, True)
    failed = 0
    for task in tasks:
        try:
            report = verify_task(task, runner)
        except TestRunnerError as exc:
            raise _fail(f"Docker is not usable: {exc}") from exc
        if report.ok:
            typer.echo(
                f"verified  {task.id}: fail_to_pass fail on the snapshot, all pass with "
                "the reference fix"
            )
        else:
            failed += 1
            for problem in report.problems:
                typer.echo(f"PROBLEM  {task.id}: {problem}", err=True)
    if failed:
        raise typer.Exit(code=1)
    typer.echo(f"{len(tasks)} task(s) verified with real test runs")


@eval_app.command("run")
def run(
    config: Annotated[Path, typer.Argument(help="Experiment config (TOML).")],
    db: DbOption = DEFAULT_DB,
) -> None:
    """Run an experiment. Results are appended to the database; nothing is overwritten."""
    try:
        experiment = load_experiment_config(config)
    except ExperimentConfigError as exc:
        raise _fail(str(exc)) from exc
    store = ResultStore(db)
    try:
        try:
            base = load_config(experiment.patchpilot_config)
        except ConfigError as exc:
            raise _fail(str(exc)) from exc
        configure_logging(base.logging.level)

        def progress(plan: RunPlan, outcome: str) -> None:
            typer.echo(
                f"  repeat {plan.repeat_index}  {plan.task_id:<30} {plan.variant:<12} "
                f"{plan.system:<8} -> {outcome}"
            )

        try:
            with tracing_session(base.telemetry, secrets=known_secrets()):
                runner = EvaluationRunner(experiment, store, on_run=progress)
                experiment_id = runner.run()
        except (ExperimentConfigError, DatasetError) as exc:
            raise _fail(str(exc)) from exc
        typer.echo(f"experiment: {experiment_id}")
        typer.echo(f"report: patchpilot eval report {experiment_id} --db {db}")
    finally:
        store.close()


@eval_app.command("list")
def list_experiments(db: DbOption = DEFAULT_DB) -> None:
    """List stored experiments, oldest first."""
    store = _open(db)
    try:
        for e in store.experiments():
            typer.echo(f"{e.experiment_id}  {e.created_at}  {e.status:<11} {e.name}")
    finally:
        store.close()


@eval_app.command("report")
def report(
    experiment_id: Annotated[str | None, typer.Argument(help="Default: the latest.")] = None,
    db: DbOption = DEFAULT_DB,
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable output.")] = False,
) -> None:
    """Aggregate an experiment: counts, rates, means and variation across repeats."""
    store = _open(db)
    try:
        experiments = store.experiments()
        if not experiments:
            raise _fail(f"no experiments in {db}")
        chosen = experiment_id or experiments[-1].experiment_id
        try:
            record = store.experiment(chosen)
        except StoreError as exc:
            raise _fail(str(exc)) from exc
        groups = aggregate(store.summaries(chosen))
        rows = store.run_rows(chosen)
        providers = {r["provider"] for r in rows if r["provider"]}
    finally:
        store.close()
    if as_json:
        payload = {
            "experiment": record.model_dump(exclude={"config_json"}),
            "config": json.loads(record.config_json),
            "groups": [g.model_dump() for g in groups],
            "runs": [
                {
                    k: r[k]
                    for k in (
                        "run_id",
                        "task_id",
                        "system",
                        "variant",
                        "repeat_index",
                        "status",
                        "resolved",
                        "termination_reason",
                        "primary_failure",
                        "error",
                    )
                }
                for r in rows
            ],
        }
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
        return
    config = json.loads(record.config_json)["experiment"]
    typer.echo(f'experiment {record.experiment_id} "{record.name}"  status={record.status}')
    typer.echo(
        f"created {record.created_at}  patchpilot {record.patchpilot_version}  "
        f"git {record.git_revision or 'unknown'}"
    )
    typer.echo(
        f"dataset sha256 {record.dataset_sha256[:16]}…  tasks {json.loads(record.task_ids_json)}"
    )
    typer.echo(
        f"systems {config['systems']}  repeats {config['repeats']}  "
        f"variants {[v['name'] for v in config['variants']]}"
    )
    if providers == {"replay"}:
        typer.echo(
            "NOTE: every run used the replay provider (scripted responses). These numbers "
            "show the pipeline works; they say nothing about model capability."
        )
    for group in groups:
        _print_group(group)


def _rate(rate: Rate | None) -> str:
    if rate is None:
        return "n/a"
    value = rate.value
    pct = f"{value * 100:.1f}%" if value is not None else "n/a"
    return f"{rate.numerator}/{rate.denominator} ({pct})"


def _stat(s: Stat, unit: str = "", total: int | None = None) -> str:
    if s.n == 0:
        return "unavailable" + (f" (0 of {total} runs)" if total is not None else "")
    sd = f" sd {s.sd:.3g}" if s.sd is not None else ""
    of = f" of {total}" if total is not None else ""
    return f"mean {s.mean:.4g}{unit}{sd} (n={s.n}{of})"


def _print_group(g: GroupSummary) -> None:
    typer.echo("")
    typer.echo(
        f"[{g.variant} / {g.system}]  tasks {g.tasks} | runs {g.runs} | completed "
        f"{g.completed} | errored {g.errored} | incomplete {g.incomplete}"
    )
    across = g.resolution_rate_across_repeats
    spread = (
        f"  per-repeat mean {across.mean * 100:.1f}%"
        + (f" sd {across.sd * 100:.1f}%" if across.sd is not None else " (sd needs ≥2 repeats)")
        if across.mean is not None
        else ""
    )
    rows = [
        ("resolved", _rate(g.resolved) + spread),
        ("hidden tests passed", _rate(g.hidden_test_pass)),
        ("regression", _rate(g.regression)),
        ("patch validity", _rate(g.patch_validity)),
        ("tool-call validity", _rate(g.tool_call_validity)),
        ("steps (LLM calls)", _stat(g.steps, total=g.completed)),
        ("tool calls", _tool_stat(g, g.tool_calls)),
        ("test runs", _tool_stat(g, g.test_runs)),
        ("total tokens", _stat(g.total_tokens, total=g.completed)),
        ("cost (USD)", _stat(g.cost_usd, total=g.completed)),
        ("system wall time", _stat(g.system_wall_s, "s", g.completed)),
        ("mean LLM latency", _stat(g.mean_llm_latency_s, "s", g.completed)),
        ("termination", _counts(g.termination_reasons)),
        ("primary failure", _counts(g.primary_failures)),
        ("all observations", _counts(g.failure_observations)),
        (
            "per task",
            ", ".join(f"{t} {r.numerator}/{r.denominator}" for t, r in g.per_task_resolved.items())
            or "-",
        ),
    ]
    for label, value in rows:
        typer.echo(f"  {label:<20} {value}")


def _tool_stat(g: GroupSummary, s: Stat) -> str:
    # The baseline has no tool loop: "not applicable" is different from "not measured".
    if g.system == "baseline":
        return "n/a (single pass, no tools)"
    return _stat(s, total=g.completed)


def _counts(counts: dict[str, int]) -> str:
    return ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "-"


@eval_app.command("label")
def label(
    run_id: Annotated[str, typer.Argument(help="Run ID from 'eval report --json'.")],
    category: Annotated[FailureCategory, typer.Option(help="Failure category.")],
    evidence: Annotated[str, typer.Option(help="Why this category applies.")],
    db: DbOption = DEFAULT_DB,
) -> None:
    """Add a human failure observation (source = human) to a stored run."""
    store = _open(db)
    try:
        observation = FailureObservation(category=category, source="human", evidence=evidence)
        store.add_observation(run_id, observation, datetime.now(UTC))
    except (StoreError, ValueError) as exc:
        raise _fail(str(exc), code=1) from exc
    finally:
        store.close()
    typer.echo(f"labelled {run_id}: {category.value} (human)")


def _open(db: Path) -> ResultStore:
    if not db.exists():
        raise _fail(f"no result database at {db}")
    return ResultStore(db)
