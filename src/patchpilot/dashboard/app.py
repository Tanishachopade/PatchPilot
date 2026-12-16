"""PatchPilot observability dashboard (Streamlit). Strictly read-only.

Launch it with `patchpilot dashboard` (which sets safe server options), not with
`streamlit run` directly. Every number comes from `patchpilot.dashboard.data`,
which reads the result database read-only and exposes allow-listed fields only:
no patch text, prompts, tool arguments, failure evidence, hidden-test details or
error messages. There are no buttons that change anything: reviewing, approving
and exporting patches stay in the `patchpilot review` CLI.

Values that were not measured are shown as "unavailable", never as 0. Database
strings are only ever displayed inside tables (plain text), never as Markdown.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import altair as alt
import pandas as pd
import streamlit as st

from patchpilot.dashboard.data import (
    EvalRunView,
    EvaluationData,
    ExperimentView,
    SavedRunView,
    StoreError,
    saved_runs,
)
from patchpilot.dashboard.links import normalise_base_url
from patchpilot.evaluation.metrics import GroupSummary, Rate, Stat

UNAVAILABLE = "unavailable"
# Categorical colours follow the entity, never its rank (validated default palette:
# slot 1 blue, slot 2 orange). Text is never drawn in these colours.
SYSTEM_COLOURS = {"baseline": "#257de0", "agent": "#f47230"}
SINGLE_SERIES = "#257de0"
PAGES = (
    "Overview",
    "Baseline vs agent",
    "Failure analysis",
    "Performance",
    "Experiment history",
    "Saved agent runs",
)


# -- arguments ------------------------------------------------------------------------------


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="patchpilot-dashboard")
    parser.add_argument("--db", type=Path, default=Path("results/evaluations.sqlite3"))
    parser.add_argument("--runs-dir", type=Path, default=None)
    parser.add_argument("--jaeger-url", default=None)
    parser.add_argument("--service", default="patchpilot")
    return parser.parse_args(list(argv))


# -- formatting -----------------------------------------------------------------------------


def fmt_rate(rate: Rate | None) -> str:
    if rate is None or rate.value is None:
        return f"{UNAVAILABLE} (0 measured)" if rate is not None else UNAVAILABLE
    return f"{rate.value:.1%} ({rate.numerator}/{rate.denominator})"


def fmt_stat(value: Stat, digits: int = 2, unit: str = "") -> str:
    if value.mean is None:
        return f"{UNAVAILABLE} (n=0)"
    text = f"{value.mean:.{digits}f}{unit}"
    if value.sd is not None:
        text += f" ± {value.sd:.{digits}f}"
    return f"{text} (n={value.n})"


def fmt_value(value: Any, digits: int = 3) -> str:
    """One cell: None is "unavailable"; a real 0 stays 0."""
    if value is None:
        return UNAVAILABLE
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def _table(rows: list[dict[str, Any]]) -> None:
    if not rows:
        st.info("Nothing recorded yet.")
        return
    st.dataframe(pd.DataFrame(rows).astype(str), hide_index=True, width="stretch")


def _system_bars(rows: list[dict[str, Any]], measure: str, title: str, fmt: str) -> None:
    """Grouped bars, one bar per system, colour by system. Missing values are not
    drawn (and are listed as unavailable in the table next to the chart)."""
    data = pd.DataFrame([r for r in rows if r.get(measure) is not None])
    if data.empty:
        st.caption(f"{title}: {UNAVAILABLE} (no measured runs).")
        return
    systems = [s for s in SYSTEM_COLOURS if s in set(data["system"])]
    chart = (
        alt.Chart(data, title=title)
        .mark_bar(cornerRadiusTopLeft=4, cornerRadiusTopRight=4, size=28)
        .encode(
            x=alt.X("variant:N", title="variant"),
            xOffset=alt.XOffset("system:N", sort=systems),
            y=alt.Y(f"{measure}:Q", title=title, axis=alt.Axis(format=fmt)),
            color=alt.Color(
                "system:N",
                scale=alt.Scale(domain=systems, range=[SYSTEM_COLOURS[s] for s in systems]),
                legend=alt.Legend(title="system", orient="top"),
            ),
            tooltip=[
                alt.Tooltip("system:N"),
                alt.Tooltip("variant:N"),
                alt.Tooltip(f"{measure}:Q", format=fmt, title=title),
                alt.Tooltip("n:Q", title="runs measured"),
            ],
        )
    )
    st.altair_chart(chart, width="stretch")


def _count_bars(counts: dict[str, int], title: str) -> None:
    if not counts:
        st.caption(f"{title}: none recorded.")
        return
    data = pd.DataFrame(
        sorted(counts.items(), key=lambda kv: -kv[1]), columns=["category", "count"]
    )
    chart = (
        alt.Chart(data, title=title)
        .mark_bar(color=SINGLE_SERIES, cornerRadiusTopRight=4, cornerRadiusBottomRight=4)
        .encode(
            y=alt.Y("category:N", sort="-x", title=None),
            x=alt.X("count:Q", title="runs", axis=alt.Axis(tickMinStep=1)),
            tooltip=["category:N", "count:Q"],
        )
    )
    st.altair_chart(chart, width="stretch")


# -- pages ----------------------------------------------------------------------------------


def _group_row(g: GroupSummary) -> dict[str, Any]:
    return {
        "system": g.system,
        "variant": g.variant,
        "tasks": g.tasks,
        "runs": g.runs,
        "completed": g.completed,
        "errored": g.errored,
        "incomplete": g.incomplete,
        "resolution rate": fmt_rate(g.resolved),
        "hidden-test pass rate": fmt_rate(g.hidden_test_pass),
        "regression rate": fmt_rate(g.regression),
        "patch validity": fmt_rate(g.patch_validity),
        "tool-call validity": fmt_rate(g.tool_call_validity)
        if g.tool_call_validity is not None
        else "n/a (baseline makes no tool choices)",
    }


def page_overview(data: EvaluationData, experiments: list[ExperimentView]) -> None:
    groups = data.overall()
    runs = sum(g.runs for g in groups)
    tasks = len({t for g in groups for t in g.per_task_resolved})
    cols = st.columns(3)
    cols[0].metric("Experiments", len(experiments))
    cols[1].metric("Evaluation runs", runs)
    cols[2].metric("Distinct tasks evaluated", tasks)
    st.caption(
        "Rates are shown with their counts. Baseline and agent are never pooled. "
        "Errored and unfinished runs are counted but never scored."
    )
    _table([_group_row(g) for g in groups])


def _experiment_picker(experiments: list[ExperimentView], key: str) -> ExperimentView:
    labels = {
        f"{e.name or '(unnamed)'} · {e.created_at or '?'} · {e.experiment_id[:8]}": e
        for e in experiments
    }
    choice = st.selectbox("Experiment", list(labels), key=key)
    return labels[str(choice)]


def page_comparison(data: EvaluationData, experiment: ExperimentView) -> None:
    groups = data.groups(experiment.experiment_id)
    st.caption(
        "Both systems ran on the same tasks with the same repeats. Bars show means of "
        "measured runs only; the table gives the counts behind every rate."
    )
    _table([_group_row(g) for g in groups])
    rate_rows = [
        {"system": g.system, "variant": g.variant, "n": g.resolved.denominator,
         "resolution": g.resolved.value}
        for g in groups
    ]  # fmt: skip
    regression_rows = [
        {"system": g.system, "variant": g.variant, "n": g.regression.denominator,
         "regression": g.regression.value}
        for g in groups
    ]  # fmt: skip
    left, right = st.columns(2)
    with left:
        _system_bars(rate_rows, "resolution", "Resolution rate", ".0%")
    with right:
        _system_bars(regression_rows, "regression", "Regression rate", ".0%")
    effort = []
    for g in groups:
        effort.append(
            {
                "system": g.system,
                "variant": g.variant,
                "mean tool calls": fmt_stat(g.tool_calls),
                "mean iterations (LLM steps)": fmt_stat(g.steps),
                "mean wall time": fmt_stat(g.system_wall_s, unit=" s"),
                "mean LLM latency": fmt_stat(g.mean_llm_latency_s, digits=3, unit=" s"),
            }
        )
    st.subheader("Effort and latency")
    _table(effort)
    latency_rows = [
        {"system": g.system, "variant": g.variant, "n": g.system_wall_s.n,
         "wall": g.system_wall_s.mean}
        for g in groups
    ]  # fmt: skip
    _system_bars(latency_rows, "wall", "Mean wall time per run (s)", ".2f")


def page_failures(data: EvaluationData, experiment: ExperimentView) -> None:
    groups = data.groups(experiment.experiment_id)
    st.caption(
        "Primary failure: the one category that best explains an unresolved run. "
        "Observations: every category that applies (a run can have several). "
        "Evidence text is not shown here; it stays in the result database."
    )
    for g in groups:
        st.subheader(f"{g.system} · {g.variant}")
        left, right = st.columns(2)
        with left:
            _count_bars(g.primary_failures, "Primary failure")
        with right:
            _count_bars(g.termination_reasons, "Termination reason")
    runs = data.runs(experiment.experiment_id)
    st.subheader("Task-level outcomes")
    _table(
        [
            {
                "task": r.task_id or UNAVAILABLE,
                "system": r.system,
                "variant": r.variant,
                "repeat": r.repeat_index,
                "status": r.status,
                "resolved": fmt_value(r.resolved),
                "primary failure": r.primary_failure or "",
                "failure observations": ", ".join(r.failure_categories),
                "termination": r.termination_reason or "",
                "infrastructure error": fmt_value(r.infrastructure_error),
            }
            for r in runs
        ]
    )


def page_performance(data: EvaluationData, experiment: ExperimentView) -> None:
    groups = data.groups(experiment.experiment_id)
    st.caption(
        "Token and cost figures exist only when the provider reported usage and a "
        "price was known. The replay provider's usage numbers are scripted, not "
        "measured; 'unavailable' means not reported, which is different from 0."
    )
    _table(
        [
            {
                "system": g.system,
                "variant": g.variant,
                "mean tool calls": fmt_stat(g.tool_calls),
                "mean iterations": fmt_stat(g.steps),
                "mean test runs": fmt_stat(g.test_runs),
                "mean total tokens": fmt_stat(g.total_tokens, digits=0),
                "mean cost (USD)": fmt_stat(g.cost_usd, digits=4),
                "mean wall time": fmt_stat(g.system_wall_s, unit=" s"),
            }
            for g in groups
        ]
    )
    runs = data.runs(experiment.experiment_id)
    st.subheader("Per run")
    _table([_run_metrics_row(r) for r in runs])


def _run_metrics_row(r: EvalRunView) -> dict[str, Any]:
    return {
        "task": r.task_id or UNAVAILABLE,
        "system": r.system,
        "variant": r.variant,
        "repeat": r.repeat_index,
        "steps": fmt_value(r.steps),
        "tool calls": fmt_value(r.tool_calls),
        "valid": fmt_value(r.valid_tool_calls),
        "invalid": fmt_value(r.invalid_tool_calls),
        "test runs": fmt_value(r.test_runs),
        "input tokens": fmt_value(r.input_tokens),
        "output tokens": fmt_value(r.output_tokens),
        "calls without usage": fmt_value(r.llm_calls_without_usage),
        "cost (USD)": fmt_value(r.cost_usd, 4),
        "wall time (s)": fmt_value(r.system_wall_s),
        "grading (s)": fmt_value(r.grading_wall_s),
    }


def page_history(
    data: EvaluationData, experiments: list[ExperimentView], jaeger: str | None, service: str
) -> None:
    _table(
        [
            {
                "name": e.name or "(unnamed)",
                "experiment": e.experiment_id,
                "status": e.status,
                "created": e.created_at,
                "finished": e.finished_at or "",
                "tasks": fmt_value(e.task_count),
                "variants": ", ".join(v.name or "?" for v in e.variants),
                "PatchPilot": e.patchpilot_version,
                "git": (e.git_revision or "")[:12],
                "config sha256": (e.config_sha256 or "")[:12],
                "dataset sha256": (e.dataset_sha256 or "")[:12],
            }
            for e in experiments
        ]
    )
    experiment = _experiment_picker(experiments, key="history")
    st.subheader("Configuration and ablations")
    _table(
        [
            {"variant": v.name, "factor changed": v.factor or "none (base)",
             "setting": v.setting or ""}
            for v in experiment.variants
        ]
    )  # fmt: skip
    st.subheader("Runs")
    runs = data.runs(experiment.experiment_id)
    rows = []
    for r in runs:
        row = {
            "run": r.run_id,
            "task": r.task_id or UNAVAILABLE,
            "system": r.system,
            "variant": r.variant,
            "repeat": r.repeat_index,
            "status": r.status,
            "started": r.started_at,
            "model": r.model or UNAVAILABLE,
            "prompt": r.prompt_version or UNAVAILABLE,
            "resolved": fmt_value(r.resolved),
            "patch sha256": (r.patch_sha256 or "")[:12],
        }
        if jaeger:
            row["trace"] = r.trace_link(jaeger, service) or ""
        rows.append(row)
    _link_table(rows, bool(jaeger))
    if runs:
        chosen = st.selectbox("Inspect run", [r.run_id for r in runs], key="run")
        run = next(r for r in runs if r.run_id == chosen)
        detail = {k: fmt_value(v) for k, v in _run_metrics_row(run).items()}
        detail.update(
            {
                "termination reason": run.termination_reason or UNAVAILABLE,
                "primary failure": run.primary_failure or "",
                "failure observations": ", ".join(run.failure_categories),
                "hidden tests passed": f"{fmt_value(run.hidden_tests_passed)} of "
                f"{fmt_value(run.hidden_tests_total)}",
                "regression": fmt_value(run.regression),
                "patch valid": fmt_value(run.patch_valid),
            }
        )
        _table([{"field": k, "value": v} for k, v in detail.items()])


def _link_table(rows: list[dict[str, Any]], with_links: bool) -> None:
    if not rows:
        st.info("Nothing recorded yet.")
        return
    frame = pd.DataFrame(rows).astype(str)
    config = {}
    if with_links:
        config["trace"] = st.column_config.LinkColumn("trace", display_text="open in Jaeger")
    st.dataframe(frame, hide_index=True, width="stretch", column_config=config)


def page_saved_runs(runs_dir: Path | None, jaeger: str | None, service: str) -> None:
    if runs_dir is None:
        st.info(
            "Start the dashboard with --runs-dir to list `patchpilot agent run --save-dir` runs."
        )
        return
    views, unreadable = saved_runs(runs_dir)
    if unreadable:
        st.warning(f"{unreadable} run director(ies) could not be read and are not shown.")
    st.caption(
        "Runs saved for human review. The review status is read-only here; use "
        "`patchpilot review` to approve, reject or export."
    )
    rows = []
    for v in views:
        row = _saved_row(v)
        if jaeger:
            row["trace"] = v.trace_link(jaeger, service) or ""
        rows.append(row)
    _link_table(rows, bool(jaeger))


def _saved_row(v: SavedRunView) -> dict[str, Any]:
    return {
        "run": v.run_id,
        "task": v.task_id or UNAVAILABLE,
        "saved": v.created_at.isoformat() if v.created_at else UNAVAILABLE,
        "model": v.model or UNAVAILABLE,
        "termination": v.termination_reason,
        "outcome": v.outcome,
        "review": v.review_status,
        "steps": v.steps,
        "tool calls": v.tool_calls,
        "invalid calls": v.invalid_tool_calls,
        "test runs": v.test_runs,
        "input tokens": fmt_value(v.input_tokens),
        "output tokens": fmt_value(v.output_tokens),
        "cost (USD)": fmt_value(v.cost_usd, 4),
        "wall time (s)": fmt_value(v.wall_time_s),
        "patch sha256": (v.patch_sha256 or "")[:12],
    }


# -- main -----------------------------------------------------------------------------------


def main(argv: Sequence[str]) -> None:
    args = parse_args(argv)
    st.set_page_config(page_title="PatchPilot dashboard", layout="wide")
    st.title("PatchPilot")
    jaeger = normalise_base_url(args.jaeger_url) if args.jaeger_url else None
    page = st.sidebar.radio("View", PAGES)
    st.sidebar.caption("Read-only. Approval and export stay in the CLI.")
    st.sidebar.caption("Trace links: on" if jaeger else "Trace links: off (no --jaeger-url)")
    render_page(page, db=args.db, runs_dir=args.runs_dir, jaeger=jaeger, service=args.service)


def render_page(
    page: str, *, db: Path, runs_dir: Path | None, jaeger: str | None, service: str
) -> None:
    """Render one of the six read-only PAGES. Also used by the web UI's Observability
    section, so both show exactly the same pages."""
    if page not in PAGES:
        raise ValueError(f"Unknown dashboard page: {page}")
    if page == "Saved agent runs":
        page_saved_runs(runs_dir, jaeger, service)
        return
    try:
        data = EvaluationData.open(db)
    except StoreError as exc:
        st.warning(
            "No evaluation results to show. Run `patchpilot eval run` first, or pass "
            "--db with the path to an existing result database."
        )
        st.caption(f"Details: {type(exc).__name__}")
        return
    with data:
        experiments = data.experiments()
        if not experiments:
            st.info("The result database has no experiments yet.")
            return
        if page == "Overview":
            page_overview(data, experiments)
        elif page == "Experiment history":
            page_history(data, experiments, jaeger, service)
        else:
            experiment = _experiment_picker(experiments, key="experiment")
            {
                "Baseline vs agent": page_comparison,
                "Failure analysis": page_failures,
                "Performance": page_performance,
            }[page](data, experiment)


if __name__ == "__main__":  # executed by `streamlit run`
    main(sys.argv[1:])
