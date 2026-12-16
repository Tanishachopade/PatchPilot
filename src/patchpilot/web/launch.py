"""Start the web UI (`patchpilot web`) with safe server settings and a clean environment.

* The server binds 127.0.0.1 only and accepts only the Host names `localhost` and
  `127.0.0.1` (against DNS rebinding). It runs headless, watches no files, sends no
  usage statistics, and shows no exception details in the browser.
* The UI process gets an allow-listed environment: no API key, GitHub token, proxy
  setting or any other variable that is not on the list, plus the access token's
  SHA-256 (`web.auth`). The token itself is printed once, in the terminal.
* The UI never runs agents or repository code. The worker (`patchpilot worker`) is
  started separately and is the only web process that holds the API key.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from patchpilot.dashboard.links import SERVICE, normalise_base_url
from patchpilot.web.auth import TOKEN_HASH_ENV

APP = Path(__file__).with_name("app.py")

# Variables the UI process may inherit. Everything else (credentials, proxies,
# PYTHONPATH, ...) is dropped.
_ALLOWED_ENV = frozenset(
    {"PATH", "HOME", "USER", "LOGNAME", "LANG", "LANGUAGE", "TZ", "TMPDIR", "TERM",
     "VIRTUAL_ENV", "SYSTEMROOT"}
)  # fmt: skip


class LaunchError(Exception):
    pass


def build_command(
    *,
    web_config: Path,
    db: Path,
    runs_dir: Path | None,
    jaeger_url: str | None,
    service: str,
    port: int,
) -> list[str]:
    """The exact `streamlit run` command. Validates every value first."""
    if not 1024 <= port <= 65535:
        raise LaunchError("--port must be between 1024 and 65535")
    if not SERVICE.fullmatch(service):
        raise LaunchError("--service must be a plain service name")
    if jaeger_url is not None and normalise_base_url(jaeger_url) is None:
        raise LaunchError("--jaeger-url must be a plain http(s) URL")
    command = [
        sys.executable, "-m", "streamlit", "run", str(APP),
        "--server.address", "127.0.0.1",
        "--server.port", str(port),
        "--server.allowedHosts", "localhost",
        "--server.allowedHosts", "127.0.0.1",
        "--server.enableCORS", "true",
        "--server.enableXsrfProtection", "true",
        "--server.headless", "true",
        "--server.fileWatcherType", "none",
        "--server.runOnSave", "false",
        "--server.maxUploadSize", "1",
        "--browser.gatherUsageStats", "false",
        "--global.developmentMode", "false",
        "--client.toolbarMode", "viewer",
        "--client.showErrorDetails", "none",
        "--",
        "--web-config", str(web_config.resolve()),
        "--db", str(db),
        "--service", service,
    ]  # fmt: skip
    if runs_dir is not None:
        command += ["--runs-dir", str(runs_dir)]
    if jaeger_url is not None:
        command += ["--jaeger-url", jaeger_url]
    return command


def child_environment(token_sha256: str, parent: Mapping[str, str] = os.environ) -> dict[str, str]:
    env = {k: v for k, v in parent.items() if k in _ALLOWED_ENV or k.startswith("LC_")}
    env[TOKEN_HASH_ENV] = token_sha256
    env["STREAMLIT_BROWSER_GATHER_USAGE_STATS"] = "false"
    return env


def sign_in_url(port: int, token: str) -> str:
    return f"http://127.0.0.1:{port}/?token={token}"


def launch(command: list[str], env: dict[str, str]) -> int:
    return subprocess.call(command, env=env)
