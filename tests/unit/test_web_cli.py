"""`patchpilot worker`: start-up checks, the single-worker lock, clean exit."""

from __future__ import annotations

import os
import signal
import tempfile
from pathlib import Path

from typer.testing import CliRunner

from patchpilot.cli import app
from patchpilot.web.jobs import JobStore
from tests.unit.test_web_worker import DEMO_SCRIPT

runner = CliRunner()


def write_configs(tmp_path: Path, *, paid_without_limit: bool = False) -> Path:
    profile = tmp_path / "profile.toml"
    if paid_without_limit:
        profile.write_text('[llm]\nprovider = "anthropic"\n')
    else:
        profile.write_text(f'[llm]\nprovider = "replay"\nreplay_script = "{DEMO_SCRIPT}"\n')
    web = tmp_path / "web.toml"
    web.write_text(
        f'[web]\njobs_dir = "{tmp_path / "jobs"}"\npoll_s = 0.05\n\n'
        f'[[profiles]]\nname = "demo"\nlabel = "Demo"\nconfig = "{profile}"\n'
    )
    return web


def test_worker_until_idle_starts_and_stops_cleanly(tmp_path: Path) -> None:
    web = write_configs(tmp_path)
    handler = signal.getsignal(signal.SIGTERM)
    result = runner.invoke(app, ["worker", "--web-config", str(web), "--until-idle"])
    assert result.exit_code == 0, result.output
    assert "profiles: demo" in result.output
    assert "worker: stopped" in result.output
    assert signal.getsignal(signal.SIGTERM) is handler
    assert tempfile.tempdir is None
    assert not (tmp_path / "jobs" / "worker.json").exists()  # a clean stop removes it
    lock = JobStore(tmp_path / "jobs").try_worker_lock()  # released on exit
    assert lock is not None
    os.close(lock)


def test_a_second_worker_is_refused(tmp_path: Path) -> None:
    web = write_configs(tmp_path)
    held = JobStore(tmp_path / "jobs").try_worker_lock()
    assert held is not None
    try:
        result = runner.invoke(app, ["worker", "--web-config", str(web), "--until-idle"])
    finally:
        os.close(held)
    assert result.exit_code == 2
    assert "another worker is already running" in result.output


def test_a_paid_profile_without_a_cost_limit_stops_the_worker(tmp_path: Path) -> None:
    web = write_configs(tmp_path, paid_without_limit=True)
    result = runner.invoke(app, ["worker", "--web-config", str(web), "--until-idle"])
    assert result.exit_code == 2
    assert "max_cost_usd" in result.output


def test_a_missing_web_config_is_a_usage_error(tmp_path: Path) -> None:
    result = runner.invoke(app, ["worker", "--web-config", str(tmp_path / "nope.toml")])
    assert result.exit_code == 2
    assert "not found" in result.output
