"""Pages of the PatchPilot web UI (Streamlit). The entry script is `web/app.py`; the
small page scripts in `web/ui_pages/` call the functions here.

Sections:
  * Agent Workspace: New run, Runs, Run details (live progress, cancel, run again,
    and patch review: approve, reject, export to a new local file).
  * Observability: the six existing read-only dashboard pages, unchanged.

Rendering rule: text that is not a fixed PatchPilot string (repository content,
test names, patch text, error details, the issue) is shown only with `st.code`,
`st.text` or inside tables, never as Markdown or HTML. Model reasoning text and
tool-call arguments are never shown (decision D2). There is no download button
(decision D3): an approved patch is exported to a new file on this machine.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st
from pydantic import ValidationError

from patchpilot.dashboard import app as dashboard
from patchpilot.review.store import ReviewError
from patchpilot.web import auth, views
from patchpilot.web.config import WebConfig
from patchpilot.web.github import RepoUrlError
from patchpilot.web.jobs import JOB_ID, MAX_ISSUE_CHARS, JobError, JobRequest, JobStore
from patchpilot.web.liveness import WorkerLiveness, worker_liveness
from patchpilot.web.review import JobReview, approve_job, export_job, load_review, reject_job

MAX_FAILED_SIGN_INS = 10
_FLASH = "pp_flash"


@dataclass(frozen=True)
class Context:
    web: WebConfig
    web_config_path: Path
    store: JobStore
    db: Path
    runs_dir: Path | None
    jaeger: str | None
    service: str


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="patchpilot-web")
    parser.add_argument("--web-config", type=Path, default=Path("configs/web.toml"))
    parser.add_argument("--db", type=Path, default=Path("results/evaluations.sqlite3"))
    parser.add_argument("--runs-dir", type=Path, default=None)
    parser.add_argument("--jaeger-url", default=None)
    parser.add_argument("--service", default="patchpilot")
    return parser.parse_args(list(argv))


def now() -> datetime:
    return datetime.now(UTC)


# -- safe output ------------------------------------------------------------------------


def flash(level: str, text: str, detail: str | None = None) -> None:
    """Show a message on the next render. TEXT is fixed; DETAIL may be untrusted."""
    st.session_state[_FLASH] = (level, text, detail)


def say(level: str, text: str, detail: str | None = None) -> None:
    {"success": st.success, "info": st.info, "warning": st.warning, "error": st.error}[level](text)
    if detail:
        st.code(detail, language=None, wrap_lines=True)


def show_flash() -> None:
    message = st.session_state.pop(_FLASH, None)
    if message is not None:
        say(*message)


def table(rows: list[dict[str, Any]]) -> None:
    if rows:
        st.dataframe(pd.DataFrame(rows).astype(str), hide_index=True, width="stretch")


# -- sign-in ------------------------------------------------------------------------------


def signed_in(expected: str) -> bool:
    """True once this browser session has presented the access token."""
    if st.session_state.get("pp_signed_in"):
        return True
    from_url = st.query_params.get("token")
    if from_url is not None:
        del st.query_params["token"]  # keep it out of the address bar and history
        if auth.check_token(from_url, expected):
            st.session_state["pp_signed_in"] = True
            return True
        _failed_sign_in()
    st.title("PatchPilot")
    failures = st.session_state.get("pp_failures", 0)
    if failures >= MAX_FAILED_SIGN_INS:
        st.error("Too many failed sign-in attempts. Open the sign-in link from the terminal.")
        return False
    st.write("Open the sign-in link that `patchpilot web` printed, or paste its token.")
    with st.form("sign-in"):
        token = st.text_input("Access token", type="password", max_chars=auth.MAX_TOKEN_CHARS)
        if st.form_submit_button("Sign in"):
            if auth.check_token(token, expected):
                st.session_state["pp_signed_in"] = True
            else:
                _failed_sign_in()
            st.rerun()
    if st.session_state.get("pp_failures"):
        st.error("The access token is not valid.")
    return False


def _failed_sign_in() -> None:
    st.session_state["pp_failures"] = st.session_state.get("pp_failures", 0) + 1


# -- shared pieces ------------------------------------------------------------------------


def liveness(ctx: Context) -> WorkerLiveness:
    return worker_liveness(ctx.store, now(), stale_after_s=ctx.web.web.stale_after_s)


def worker_hint(ctx: Context) -> str:
    return f"uv run patchpilot worker --web-config {ctx.web_config_path}"


def request_or_none(store: JobStore, job_id: str) -> JobRequest | None:
    try:
        return store.request(job_id)
    except (OSError, JobError):
        return None


def selected_job(ctx: Context) -> str | None:
    job_id = st.query_params.get("job") or st.session_state.get("pp_job")
    if job_id and JOB_ID.fullmatch(job_id):
        return str(job_id)
    return None


def open_job(job_id: str) -> None:
    st.session_state["pp_job"] = job_id
    st.switch_page(RUN_PAGE, query_params={"job": job_id})


# -- Agent Workspace: new run -------------------------------------------------------------


def page_new_run(ctx: Context) -> None:
    st.header("New run")
    show_flash()
    alive = liveness(ctx)
    if not alive.running:
        st.info("The worker is not running. Your run will wait in the queue until you start it:")
        st.code(worker_hint(ctx), language="bash")
    labels = {p.name: p.label for p in ctx.web.profiles}
    with st.form("new-run"):
        url = st.text_input(
            "GitHub repository URL",
            max_chars=200,
            placeholder="https://github.com/owner/repository",
            help="Public repositories only. The repository is cloned by the worker and "
            "its code runs only inside the Docker sandbox.",
        )
        issue = st.text_area("Issue description", max_chars=MAX_ISSUE_CHARS, height=220)
        profile = st.selectbox("Model profile", list(labels), format_func=labels.__getitem__)
        submitted = st.form_submit_button("Start run", type="primary")
    if not submitted:
        st.caption(
            "Nothing is ever applied to the repository, committed or pushed. A submitted "
            "patch waits for your review; approval only allows exporting it to a new file."
        )
        return
    try:
        result = ctx.store.submit(url.strip(), issue, profile, ctx.web.profile_names, now())
    except RepoUrlError as exc:
        say("error", "The repository URL is not accepted.", str(exc))
        return
    except JobError as exc:  # includes a full queue and the storage limit
        say("error", "The run could not be queued.", str(exc))
        return
    if result.duplicate:
        flash("info", "An identical run is already queued or running; showing it instead.")
    else:
        flash("success", "Run queued.")
    open_job(result.job_id)


# -- Agent Workspace: runs list -----------------------------------------------------------


def page_runs(ctx: Context) -> None:
    st.header("Runs")
    show_flash()
    statuses = ctx.store.list_jobs()
    if not statuses:
        st.info("No runs yet. Start one on the New run page.")
        return
    requests = {s.job_id: request_or_none(ctx.store, s.job_id) for s in statuses}
    table(views.job_rows(statuses, requests))
    ids = [s.job_id for s in statuses]
    by_id = {s.job_id: s for s in statuses}
    choice = st.selectbox(
        "Run",
        ids,
        format_func=lambda job_id: views.job_label(by_id[job_id], requests[job_id]),
    )
    if st.button("Open run details", type="primary") and choice:
        open_job(choice)


# -- Agent Workspace: run details ---------------------------------------------------------


def page_run(ctx: Context) -> None:
    st.header("Run details")
    show_flash()
    job_id = selected_job(ctx)
    statuses = ctx.store.list_jobs()
    if job_id is None:
        if st.query_params.get("job") is not None:
            st.warning("This run link is not valid. Choose a run on the Runs page.")
            return
        if not statuses:
            st.info("No runs yet. Start one on the New run page.")
            return
        st.info("Choose a run on the Runs page.")
        return
    try:
        status = ctx.store.status(job_id)
        request = ctx.store.request(job_id)
    except (OSError, JobError):
        st.warning("This run does not exist (it may have been removed after its retention).")
        return
    st.subheader(f"Run {views.short(job_id)}")
    table(views.summary_rows(status, request))
    with st.expander("Issue description"):
        st.text(request.issue)

    if status.active:
        interval = max(1.0, ctx.web.web.poll_s)
        st.session_state[f"pp_active_{job_id}"] = True
        st.fragment(run_every=interval)(lambda: live_progress(ctx, job_id))()
        return
    st.session_state.pop(f"pp_active_{job_id}", None)
    live_progress(ctx, job_id)
    run_again(ctx, request)
    if status.state == "finished" and status.run_id is not None:
        patch_review(ctx, job_id)
    elif status.state == "finished":
        st.info("This run finished without submitting a patch, so there is nothing to review.")


def live_progress(ctx: Context, job_id: str) -> None:
    try:
        status = ctx.store.status(job_id)
    except (OSError, JobError):
        st.warning("This run no longer exists.")
        return
    if not status.active and st.session_state.get(f"pp_active_{job_id}"):
        st.session_state.pop(f"pp_active_{job_id}", None)
        st.rerun(scope="app")  # the run ended: show its result, stop refreshing
    events = ctx.store.events(job_id)
    st.subheader("Progress")
    step = views.current_step(events)
    cols = st.columns(3)
    cols[0].metric("State", views.STATE_LABELS[status.state])
    cols[1].metric("Current step", step if step is not None else "-")
    cols[2].metric("Events", len(events))
    if status.active:
        alive = liveness(ctx)
        if views.stalled(status, alive):
            st.warning(
                "No running worker is working on this run. Start the worker; a run that "
                "a stopped worker left behind is then marked as failed."
            )
            st.code(worker_hint(ctx), language="bash")
        st.button(
            "Cancel run",
            key=f"cancel-{job_id}",
            on_click=_cancel,
            args=(ctx, job_id),
            help="A queued run is removed at once; a running one stops at its next step.",
        )
        if ctx.store.cancel_requested(job_id):
            st.caption("Cancellation requested.")
    elif status.error_code:
        say("error", f"The run failed ({status.error_code}).", status.message)
    if status.events_truncated:
        st.caption("Only the first events are kept for long runs.")
    if events:
        table(views.event_rows(events))
    tests = [e.test_summary for e in events if e.test_summary is not None]
    if tests:
        st.subheader("Test runs")
        table(views.results_rows(tests))


def _cancel(ctx: Context, job_id: str) -> None:
    try:
        status = ctx.store.request_cancel(job_id, now())
    except (OSError, JobError) as exc:
        flash("error", "The run could not be cancelled.", str(exc))
        return
    if status.state == "cancelled":
        flash("success", "The run was cancelled before it started.")
    elif status.active:
        flash("info", "Cancellation requested: the run stops at its next step or tool call.")


def run_again(ctx: Context, request: JobRequest) -> None:
    if st.button("Run again with the same repository, issue and profile", key="run-again"):
        try:
            result = ctx.store.submit(
                request.repo_url, request.issue, request.profile, ctx.web.profile_names, now()
            )
        except JobError as exc:
            say("error", "The run could not be queued again.", str(exc))
            return
        flash(
            "info" if result.duplicate else "success",
            "An identical run is already queued or running; showing it instead."
            if result.duplicate
            else "Run queued again.",
        )
        open_job(result.job_id)


# -- Agent Workspace: patch review --------------------------------------------------------


def patch_review(ctx: Context, job_id: str) -> None:
    st.subheader("Patch review")
    try:
        view = load_review(ctx.store, job_id)
    except (OSError, JobError, ReviewError) as exc:
        say("error", "The patch cannot be shown.", str(exc))
        return
    level = {"approved": "success", "modified": "error", "stale": "warning"}.get(
        view.state.status, "info"
    )
    say(level, f"Review state: {views.REVIEW_LABELS[view.state.status]}")
    table(views.decision_rows(view.state))
    st.caption("Fingerprint (SHA-256 of the patch shown below)")
    st.code(view.fingerprint, language=None)
    if view.patch_problem:
        say("error", "The patch fails validation and cannot be approved.", view.patch_problem)
    if view.files:
        table([{"file": path} for path in view.files])
    if view.tests_unavailable:
        st.warning("The test summaries of this run could not be read.")
    elif view.tests:
        st.caption("Test runs during the agent run")
        table(views.results_rows(view.tests))
    st.code(view.patch, language="diff", line_numbers=True)
    if view.state.status == "modified":
        return
    review_forms(ctx, view)


def review_forms(ctx: Context, view: JobReview) -> None:
    job_id = view.job_id
    left, right = st.columns(2)
    with left, st.form(f"approve-{job_id}"):
        st.text_input("Your name", max_chars=100, key=f"pp_reviewer_a_{job_id}")
        st.text_area("Note (optional)", max_chars=2000, key=f"pp_note_{job_id}")
        st.checkbox(
            f"I reviewed this exact patch ({view.fingerprint[:12]}…)",
            key=f"pp_confirm_{job_id}",
        )
        # The fingerprint is bound now, from the bytes shown above: if the patch
        # changed before the click, the gate refuses the approval.
        st.form_submit_button(
            "Approve", type="primary", on_click=_approve, args=(ctx, job_id, view.fingerprint)
        )
    with right, st.form(f"reject-{job_id}"):
        st.text_input("Your name", max_chars=100, key=f"pp_reviewer_r_{job_id}")
        st.text_area("Reason", max_chars=2000, key=f"pp_reason_{job_id}")
        st.form_submit_button("Reject", on_click=_reject, args=(ctx, job_id, view.fingerprint))
    if view.state.status == "approved":
        st.button(
            "Export approved patch to a new file",
            key=f"export-{job_id}",
            on_click=_export,
            args=(ctx, job_id),
        )
        st.caption("Export folder (on this machine; existing files are never overwritten):")
        st.code(str(ctx.web.web.exports_path), language=None)
    st.caption(
        "Approval never applies, commits or pushes the patch. Apply an exported patch "
        "yourself, for example with `git apply`, after reading it."
    )


def _reviewer(job_id: str, which: str) -> str:
    return str(st.session_state.get(f"pp_reviewer_{which}_{job_id}", "")).strip()


def _approve(ctx: Context, job_id: str, fingerprint: str) -> None:
    if not st.session_state.get(f"pp_confirm_{job_id}"):
        flash("error", "Tick the confirmation box to approve the patch.")
        return
    _decide(
        lambda: approve_job(
            ctx.store,
            job_id,
            fingerprint=fingerprint,
            reviewer=_reviewer(job_id, "a"),
            note=str(st.session_state.get(f"pp_note_{job_id}", "")),
        ),
        "Patch approved. It has not been applied anywhere; export it to a new file.",
    )


def _reject(ctx: Context, job_id: str, fingerprint: str) -> None:
    _decide(
        lambda: reject_job(
            ctx.store,
            job_id,
            fingerprint=fingerprint,
            reviewer=_reviewer(job_id, "r"),
            reason=str(st.session_state.get(f"pp_reason_{job_id}", "")),
        ),
        "Patch rejected.",
    )


def _decide(action: Callable[[], object], done: str) -> None:
    try:
        action()
    except ValidationError:
        flash("error", "Enter your name (1 to 100 printable characters).")
    except (OSError, JobError, ReviewError) as exc:
        flash("error", "The decision was not recorded.", str(exc))
    else:
        flash("success", done)


def _export(ctx: Context, job_id: str) -> None:
    try:
        report = export_job(ctx.store, job_id, ctx.web.web.exports_path)
    except (OSError, JobError, ReviewError) as exc:
        flash("error", "The patch was not exported.", str(exc))
        return
    flash(
        "success",
        "Patch exported to a new file. Nothing was applied, committed or pushed.",
        report.path,
    )


# -- Observability (read-only, unchanged pages) -------------------------------------------


def page_observability(ctx: Context, page: str) -> None:
    st.caption("Read-only observability dashboard.")
    dashboard.render_page(
        page, db=ctx.db, runs_dir=ctx.runs_dir, jaeger=ctx.jaeger, service=ctx.service
    )


# -- context ------------------------------------------------------------------------------

_CONTEXT = "pp_context"
PAGES_DIR = "ui_pages"
RUN_PAGE = f"{PAGES_DIR}/run.py"


def set_context(ctx: Context) -> None:
    st.session_state[_CONTEXT] = ctx


def context() -> Context:
    """The context the entry script set for this run (it always runs first)."""
    ctx = st.session_state.get(_CONTEXT)
    if not isinstance(ctx, Context):
        st.error("Open the web UI through its main address.")
        st.stop()
    return ctx
