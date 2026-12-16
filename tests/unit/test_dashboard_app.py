"""The Streamlit page (rendered headless with Streamlit's AppTest) and its launcher."""

from __future__ import annotations

import hashlib
import inspect
import itertools
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from patchpilot.cli import app as cli_app
from patchpilot.dashboard import launch
from patchpilot.dashboard.app import PAGES, fmt_rate, fmt_stat, fmt_value
from patchpilot.evaluation.metrics import Rate, Stat
from tests.unit.test_eval_experiment import _config, _run

try:
    import streamlit.testing.v1 as streamlit_testing
except ImportError:  # the optional `dashboard` extra is not installed
    if os.environ.get("PATCHPILOT_REQUIRE_DASHBOARD") == "1":
        raise  # CI installs every extra: a missing Streamlit must fail, not skip
    pytest.skip("Streamlit not installed (uv sync --extra dashboard)", allow_module_level=True)
APP = Path(launch.APP)
MARKER = "SENSITIVE-MARKER-91bd"


_WARMED: set[str] = set()


def _has_file(module: object) -> bool:
    return inspect.ismodule(module) and isinstance(getattr(module, "__file__", None), str)


@pytest.fixture(scope="module", autouse=True)
def _warm_inspect_module_cache() -> None:
    """Fill `inspect`'s file-to-module cache before any timed render.

    Streamlit's per-command usage tracking calls `inspect.getmodule()` on the first
    `st.*` command of every script run (whether or not usage statistics are sent).
    The first such call in a process resolves the source path of every loaded
    module, which on a slow filesystem such as a WSL DrvFS checkout takes longer than
    AppTest's script timeout by itself; later calls reuse the cache. Doing that
    one-time scan here keeps it out of the timed window. Every render below is
    still timed and checked in full.
    """
    inspect.getmodule(compile("", "<inspect-cache-warm-up>", "exec"))
    _WARMED.update(name for name, module in list(sys.modules.items()) if _has_file(module))


@pytest.fixture
def db(tmp_path: Path) -> Path:
    store, _ = _run(tmp_path, _config(tasks=["syn-intervals-merge-003"], split=None))
    store.close()
    path = tmp_path / "results.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute(
        "UPDATE runs SET patch = ?, trajectory_json = ?, termination_detail = ?, error = ?",
        (MARKER, f'["{MARKER}"]', MARKER, MARKER),
    )
    conn.execute("UPDATE failure_observations SET evidence = ?", (MARKER,))
    conn.commit()
    conn.close()
    return path


def _render(
    monkeypatch: pytest.MonkeyPatch, page: str, *args: str, select: str | None = None
) -> Any:
    monkeypatch.setattr(sys, "argv", [str(APP), *args])
    at = streamlit_testing.AppTest.from_file(str(APP), default_timeout=30)
    at.run()
    assert not at.exception, at.exception
    at.sidebar.radio[0].set_value(page).run()
    assert not at.exception, at.exception
    return at


def _all_text(at: Any) -> str:
    parts: list[str] = []
    for kind in ("markdown", "caption", "info", "warning", "title", "subheader", "metric"):
        for element in getattr(at, kind):
            parts.append(str(getattr(element, "value", "")))
            parts.append(str(getattr(element, "label", "")))
    for frame in at.dataframe:
        parts.append(frame.value.to_csv())
    return "\n".join(parts)


def test_module_cache_is_warm_before_any_render() -> None:
    """Guards the warm-up: every module loaded before the first render must already
    be in `inspect`'s cache, so Streamlit's first `inspect.getmodule()` call inside
    a timed render has no modules left to resolve."""
    assert len(_WARMED) > 100  # the app, Streamlit, pandas and altair are loaded
    unscanned = sorted(
        name
        for name in _WARMED
        if _has_file(module := sys.modules.get(name))
        and inspect._filesbymodname.get(name) != getattr(module, "__file__", None)  # type: ignore[attr-defined]
    )
    assert not unscanned, unscanned[:20]


def test_missing_database_shows_guidance_and_creates_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    missing = tmp_path / "results" / "evaluations.sqlite3"
    at = _render(monkeypatch, "Overview", "--db", str(missing))
    assert any("No evaluation results" in w.value for w in at.warning)
    assert not missing.exists() and not missing.parent.exists()


@pytest.mark.parametrize("page", [p for p in PAGES if p != "Saved agent runs"])
def test_every_page_renders_real_results_without_sensitive_content(
    monkeypatch: pytest.MonkeyPatch, db: Path, page: str
) -> None:
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    at = _render(monkeypatch, page, "--db", str(db), "--jaeger-url", "http://localhost:16686")
    text = _all_text(at)
    assert MARKER not in text
    assert "baseline" in text and "agent" in text
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before  # nothing written


def test_overview_counts_come_from_the_database(monkeypatch: pytest.MonkeyPatch, db: Path) -> None:
    at = _render(monkeypatch, "Overview", "--db", str(db))
    metrics = {m.label: m.value for m in at.metric}
    assert metrics == {"Experiments": "1", "Evaluation runs": "2", "Distinct tasks evaluated": "1"}


def test_trace_links_only_with_a_jaeger_url(monkeypatch: pytest.MonkeyPatch, db: Path) -> None:
    at = _render(monkeypatch, "Experiment history", "--db", str(db))
    runs_table = at.dataframe[2].value
    assert "trace" not in runs_table.columns
    at = _render(
        monkeypatch, "Experiment history", "--db", str(db), "--jaeger-url", "http://localhost:16686"
    )
    links = list(at.dataframe[2].value["trace"])
    assert links and all(link.startswith("http://localhost:16686/search?") for link in links)


def test_an_unsafe_jaeger_url_gives_no_links(monkeypatch: pytest.MonkeyPatch, db: Path) -> None:
    at = _render(
        monkeypatch, "Experiment history", "--db", str(db), "--jaeger-url", "javascript:alert(1)"
    )
    assert "trace" not in at.dataframe[2].value.columns
    assert "javascript" not in _all_text(at)


def test_missing_usage_is_shown_as_unavailable(monkeypatch: pytest.MonkeyPatch, db: Path) -> None:
    conn = sqlite3.connect(db)
    conn.execute("UPDATE runs SET input_tokens = NULL, total_tokens = NULL, cost_usd = NULL")
    conn.commit()
    conn.close()
    at = _render(monkeypatch, "Performance", "--db", str(db))
    summary, per_run = at.dataframe[0].value, at.dataframe[1].value
    assert set(summary["mean total tokens"]) == {"unavailable (n=0)"}
    assert set(summary["mean cost (USD)"]) == {"unavailable (n=0)"}
    assert set(per_run["input tokens"]) == {"unavailable"}
    assert set(per_run["cost (USD)"]) == {"unavailable"}


def test_saved_runs_page_without_a_directory(monkeypatch: pytest.MonkeyPatch, db: Path) -> None:
    at = _render(monkeypatch, "Saved agent runs", "--db", str(db))
    assert any("--runs-dir" in i.value for i in at.info)


def test_the_page_has_no_controls_that_change_anything(
    monkeypatch: pytest.MonkeyPatch, db: Path
) -> None:
    for page in PAGES:
        at = _render(monkeypatch, page, "--db", str(db))
        assert len(at.button) == 0
        assert len(at.text_input) == 0 and len(at.text_area) == 0


# -- formatting: unavailable is not zero -------------------------------------------------


def test_formatting_keeps_unavailable_distinct_from_zero() -> None:
    assert fmt_value(None) == "unavailable"
    assert fmt_value(0) == "0"
    assert fmt_value(0.0) == "0.000"
    assert fmt_value(False) == "no"
    assert fmt_rate(Rate(numerator=0, denominator=0)) == "unavailable (0 measured)"
    assert fmt_rate(Rate(numerator=0, denominator=4)) == "0.0% (0/4)"
    assert fmt_rate(None) == "unavailable"
    assert fmt_stat(Stat(n=0, mean=None, sd=None)) == "unavailable (n=0)"
    assert fmt_stat(Stat(n=1, mean=0.0, sd=None)) == "0.00 (n=1)"
    assert fmt_stat(Stat(n=3, mean=2.0, sd=0.5), unit=" s") == "2.00 s ± 0.50 (n=3)"


# -- launcher -----------------------------------------------------------------------------


def test_launch_command_is_local_headless_and_private(tmp_path: Path) -> None:
    command = launch.build_command(
        tmp_path / "r.sqlite3", tmp_path / "runs", "http://localhost:16686", "patchpilot", 8600
    )
    pairs = dict(itertools.pairwise(command))
    assert pairs["--server.address"] == "127.0.0.1"
    assert pairs["--server.port"] == "8600"
    assert pairs["--server.headless"] == "true"
    assert pairs["--browser.gatherUsageStats"] == "false"
    assert pairs["--server.fileWatcherType"] == "none"
    script_args = command[command.index("--") + 1 :]
    assert script_args == [
        "--db", str(tmp_path / "r.sqlite3"), "--service", "patchpilot",
        "--runs-dir", str(tmp_path / "runs"), "--jaeger-url", "http://localhost:16686",
    ]  # fmt: skip


@pytest.mark.parametrize(
    "kwargs",
    [{"port": 80}, {"port": 70000}, {"service": "a b"}, {"jaeger_url": "javascript:x"}],
)
def test_launch_rejects_unsafe_options(tmp_path: Path, kwargs: dict[str, Any]) -> None:
    values: dict[str, Any] = {"db": tmp_path / "r", "runs_dir": None, "jaeger_url": None,
                              "service": "patchpilot", "port": 8501, **kwargs}  # fmt: skip
    with pytest.raises(launch.DashboardError):
        launch.build_command(**values)


def test_the_dashboard_process_gets_no_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-" + "k" * 40)
    env = launch.child_environment()
    assert "ANTHROPIC_API_KEY" not in env
    assert env["STREAMLIT_BROWSER_GATHER_USAGE_STATS"] == "false"


def test_cli_explains_a_missing_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launch, "streamlit_installed", lambda: False)
    result = CliRunner().invoke(cli_app, ["dashboard"])
    assert result.exit_code == 2
    assert "uv sync --extra dashboard" in result.output


def test_cli_launches_the_validated_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launched: list[list[str]] = []

    def fake_launch(command: list[str]) -> int:
        launched.append(command)
        return 0

    monkeypatch.setattr(launch, "launch", fake_launch)
    result = CliRunner().invoke(
        cli_app, ["dashboard", "--db", str(tmp_path / "r.sqlite3"), "--port", "8602"]
    )
    assert result.exit_code == 0, result.output
    assert "http://127.0.0.1:8602" in result.output
    (command,) = launched
    assert command[command.index("--server.address") + 1] == "127.0.0.1"
    assert not (tmp_path / "r.sqlite3").exists()  # launching creates nothing
    result = CliRunner().invoke(cli_app, ["dashboard", "--jaeger-url", "ftp://x"])
    assert result.exit_code == 2 and not launched[1:]
