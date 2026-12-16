"""Start the Streamlit dashboard with safe server settings.

The server listens on 127.0.0.1 only (the dashboard has no authentication), runs
headless (it opens no browser itself), sends no usage statistics, and does not
watch files. The page itself is read-only.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

from patchpilot.config import ANTHROPIC_API_KEY_ENV, OPENROUTER_API_KEY_ENV
from patchpilot.dashboard.links import SERVICE, normalise_base_url

# The dashboard makes no model calls, so provider credentials are never passed to it.
_CREDENTIALS = frozenset({ANTHROPIC_API_KEY_ENV, OPENROUTER_API_KEY_ENV})

APP = Path(__file__).with_name("app.py")
DEFAULT_PORT = 8501


class DashboardError(Exception):
    pass


def streamlit_installed() -> bool:
    return importlib.util.find_spec("streamlit") is not None


def build_command(
    db: Path,
    runs_dir: Path | None,
    jaeger_url: str | None,
    service: str,
    port: int,
) -> list[str]:
    """The exact `streamlit run` command. Validates every value first."""
    if not 1024 <= port <= 65535:
        raise DashboardError("--port must be between 1024 and 65535")
    if not SERVICE.fullmatch(service):
        raise DashboardError("--service must be a plain service name")
    if jaeger_url is not None and normalise_base_url(jaeger_url) is None:
        raise DashboardError("--jaeger-url must be a plain http(s) URL")
    command = [
        sys.executable, "-m", "streamlit", "run", str(APP),
        "--server.address", "127.0.0.1",
        "--server.port", str(port),
        "--server.headless", "true",
        "--server.fileWatcherType", "none",
        "--server.runOnSave", "false",
        "--browser.gatherUsageStats", "false",
        "--global.developmentMode", "false",
        "--client.toolbarMode", "viewer",
        "--",
        "--db", str(db),
        "--service", service,
    ]  # fmt: skip
    if runs_dir is not None:
        command += ["--runs-dir", str(runs_dir)]
    if jaeger_url is not None:
        command += ["--jaeger-url", jaeger_url]
    return command


def child_environment() -> dict[str, str]:
    """The dashboard needs no credentials, so none are passed to it."""
    env = {k: v for k, v in os.environ.items() if k not in _CREDENTIALS}
    env["STREAMLIT_BROWSER_GATHER_USAGE_STATS"] = "false"
    return env


def launch(command: list[str]) -> int:
    return subprocess.call(command, env=child_environment())
