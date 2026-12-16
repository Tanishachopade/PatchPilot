"""Entry script of the PatchPilot web UI (Streamlit).

Start it with `patchpilot web` (safe server options, a clean environment and an
access token), not with `streamlit run` directly: started any other way it refuses
to show anything. This script runs first on every interaction: it checks the
process environment, requires the access token, loads the web configuration and
then runs the selected page from `ui_pages/` (the page code is in `web/ui.py`).

The worker that runs agents is a separate process (`patchpilot worker`). This
process never runs an agent or repository code and never holds an API key.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence

import streamlit as st

from patchpilot.config import ConfigError
from patchpilot.dashboard import app as dashboard
from patchpilot.dashboard.links import normalise_base_url
from patchpilot.web import auth, views
from patchpilot.web.config import load_web_config, open_job_store
from patchpilot.web.jobs import JobError
from patchpilot.web.ui import (
    PAGES_DIR,
    RUN_PAGE,
    Context,
    liveness,
    parse_args,
    say,
    set_context,
    signed_in,
)

OBSERVABILITY_FILES = {
    "Overview": "obs_overview.py",
    "Baseline vs agent": "obs_comparison.py",
    "Failure analysis": "obs_failures.py",
    "Performance": "obs_performance.py",
    "Experiment history": "obs_history.py",
    "Saved agent runs": "obs_saved_runs.py",
}


def main(argv: Sequence[str]) -> None:
    st.set_page_config(page_title="PatchPilot", layout="wide")
    expected = auth.expected_hash(os.environ)
    if expected is None:
        st.error("Start the web UI with `patchpilot web`.")
        return
    leaked = auth.secret_names(os.environ)
    if leaked:
        # Fail closed: the UI process must never hold credentials. Names only.
        say(
            "error",
            "Refusing to start: this process has credentials in its environment.",
            ", ".join(leaked),
        )
        return
    if not signed_in(expected):
        return
    args = parse_args(argv)
    try:
        web = load_web_config(args.web_config)
        store = open_job_store(web.web)
    except (ConfigError, JobError, OSError) as exc:
        say("error", "The web configuration could not be loaded.", str(exc))
        return
    ctx = Context(
        web=web,
        web_config_path=args.web_config,
        store=store,
        db=args.db,
        runs_dir=args.runs_dir,
        jaeger=normalise_base_url(args.jaeger_url) if args.jaeger_url else None,
        service=args.service,
    )
    set_context(ctx)
    current = st.navigation(
        {
            "Agent Workspace": [
                st.Page(f"{PAGES_DIR}/new_run.py", title="New run", default=True),
                st.Page(f"{PAGES_DIR}/runs.py", title="Runs"),
                st.Page(RUN_PAGE, title="Run details"),
            ],
            "Observability (read-only)": [
                st.Page(f"{PAGES_DIR}/{OBSERVABILITY_FILES[name]}", title=name)
                for name in dashboard.PAGES
            ],
        }
    )
    level, text = views.worker_notice(liveness(ctx))
    getattr(st.sidebar, level)(text)
    current.run()


if __name__ == "__main__":  # executed by `streamlit run`
    main(sys.argv[1:])
