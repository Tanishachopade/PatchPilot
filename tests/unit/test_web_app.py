"""The web UI, rendered headless with Streamlit's AppTest: sign-in, the environment
check, every Agent Workspace action against the real backend, and the six read-only
observability pages."""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from patchpilot.web import auth
from patchpilot.web.config import load_web_config, open_job_store
from patchpilot.web.jobs import JobStore
from tests.unit.test_web_worker import ISSUE, Harness, git, origin  # noqa: F401 - fixture

try:
    import streamlit
    import streamlit.testing.v1 as streamlit_testing
except ImportError:  # the optional `dashboard` extra is not installed
    if os.environ.get("PATCHPILOT_REQUIRE_DASHBOARD") == "1":
        raise
    pytest.skip("Streamlit not installed (uv sync --extra dashboard)", allow_module_level=True)

import patchpilot.web.app as web_app

APP = Path(web_app.__file__)
TOKEN = "test-token-0123456789abcdefghijklmnopqrstuvwxyz"
URL = "https://github.com/example/sample"


@pytest.fixture
def web_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in auth.secret_names(os.environ):
        monkeypatch.delenv(name)
    monkeypatch.setenv(auth.TOKEN_HASH_ENV, auth.token_hash(TOKEN))
    path = tmp_path / "web.toml"
    path.write_text(
        f'[web]\njobs_dir = "{tmp_path / "web"}"\nexports_dir = "{tmp_path / "exports"}"\n'
        f"min_free_bytes = 0\nmax_active_jobs = 3\n\n"
        f'[[profiles]]\nname = "replay-demo"\nlabel = "Replay demo"\nconfig = "unused.toml"\n\n'
        f'[[profiles]]\nname = "replay-short"\nlabel = "Short"\nconfig = "unused.toml"\n'
    )
    return path


def store_of(web_toml: Path) -> JobStore:
    return open_job_store(load_web_config(web_toml).web)


def app(web_toml: Path, monkeypatch: pytest.MonkeyPatch, *, token: str | None = TOKEN) -> Any:
    monkeypatch.setattr(sys, "argv", [str(APP), "--web-config", str(web_toml)])
    at = streamlit_testing.AppTest.from_file(str(APP), default_timeout=30)
    if token is not None:
        at.query_params["token"] = token
    at.run()
    assert not at.exception, at.exception
    return at


def go(at: Any, page: str, **params: str) -> Any:
    at.switch_page(f"ui_pages/{page}.py")
    for key, value in params.items():
        at.query_params[key] = value
    at.run()
    assert not at.exception, at.exception
    return at


def texts(at: Any) -> str:
    """Every visible string on the page, for assertions."""
    parts: list[str] = []
    for kind in ("markdown", "caption", "header", "subheader", "title", "text", "code"):
        parts += [str(e.value) for e in at.get(kind)]
    for kind in ("success", "info", "warning", "error"):
        parts += [str(e.value) for e in at.get(kind)]
    parts += [e.value.to_csv() for e in at.dataframe]
    parts += [str(m.value) for m in at.metric]
    return "\n".join(parts)


def button(at: Any, label: str) -> Any:
    matches = [b for b in at.button if b.label == label]
    assert matches, f"no button {label!r}; have {[b.label for b in at.button]}"
    return matches[0]


def finished_job(tmp_path: Path, origin_path: Path, web_toml: Path) -> tuple[Harness, str]:
    """A real replay run (local clone, fake test runner) in the UI's jobs directory."""
    (tmp_path / "h").mkdir(exist_ok=True)
    harness = Harness(tmp_path / "h", origin_path, settings={"jobs_dir": str(tmp_path / "web")})
    job_id = harness.submit()
    assert harness.worker.run_once()
    assert harness.store.status(job_id).state == "finished"
    return harness, job_id


# -- process environment and sign-in -----------------------------------------------------


def test_without_the_launcher_nothing_is_shown(
    web_toml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(auth.TOKEN_HASH_ENV)
    at = app(web_toml, monkeypatch)
    assert "Start the web UI with `patchpilot web`" in at.error[0].value
    assert not at.text_input


def test_credentials_in_the_environment_stop_the_ui(
    web_toml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-sentinel-value")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp-sentinel-value")
    at = app(web_toml, monkeypatch)
    assert "Refusing to start" in at.error[0].value
    shown = texts(at)
    assert "ANTHROPIC_API_KEY" in shown and "GITHUB_TOKEN" in shown
    assert "sentinel-value" not in shown  # names only, never values
    assert not at.text_input


def test_an_empty_credential_variable_is_not_a_credential(
    web_toml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MAPBOX_API_KEY", "")  # Streamlit sets this itself
    at = app(web_toml, monkeypatch)
    assert "New run" in texts(at)


def test_without_a_token_only_the_sign_in_form_is_shown(
    web_toml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    submit_job(web_toml)
    at = app(web_toml, monkeypatch, token=None)
    shown = texts(at)
    assert [t.label for t in at.text_input] == ["Access token"]
    assert "New run" not in shown and "Runs" not in shown
    assert "example/sample" not in shown


def test_a_wrong_token_in_the_url_is_refused_and_removed(
    web_toml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = app(web_toml, monkeypatch, token="wrong")
    assert "token" not in at.query_params
    assert "The access token is not valid." in [e.value for e in at.error]
    assert [t.label for t in at.text_input] == ["Access token"]


def test_the_token_in_the_url_signs_in_and_is_removed(
    web_toml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = app(web_toml, monkeypatch)
    assert "token" not in at.query_params
    assert "New run" in texts(at)
    at.run()  # the session stays signed in without the token
    assert "GitHub repository URL" in [t.label for t in at.text_input]


def test_the_token_can_be_pasted(web_toml: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    at = app(web_toml, monkeypatch, token=None)
    at.text_input[0].set_value("nope")
    button(at, "Sign in").click().run()
    assert "The access token is not valid." in [e.value for e in at.error]
    at.text_input[0].set_value(TOKEN)
    button(at, "Sign in").click().run()
    assert "GitHub repository URL" in [t.label for t in at.text_input]


def test_repeated_failures_lock_the_session(
    web_toml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = app(web_toml, monkeypatch, token=None)
    for _ in range(10):
        at.text_input[0].set_value("nope")
        button(at, "Sign in").click().run()
    assert any("Too many failed sign-in attempts" in e.value for e in at.error)
    assert not at.text_input  # even the right token is no longer accepted here


# -- new run -----------------------------------------------------------------------------


def submit_job(web_toml: Path, issue: str = ISSUE, profile: str = "replay-demo") -> str:
    store = store_of(web_toml)
    return store.submit(
        URL, issue, profile, ["replay-demo", "replay-short"], datetime.now(UTC)
    ).job_id


def fill_new_run(at: Any, url: str, issue: str) -> Any:
    at.text_input[0].set_value(url)
    at.text_area[0].set_value(issue)
    button(at, "Start run").click().run()
    assert not at.exception, at.exception
    return at


def test_submitting_queues_a_job_and_opens_its_details(
    web_toml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = app(web_toml, monkeypatch)
    assert "The worker is not running." in texts(at)
    fill_new_run(at, URL, ISSUE)
    jobs = store_of(web_toml).list_jobs()
    assert [j.state for j in jobs] == ["queued"]
    request = store_of(web_toml).request(jobs[0].job_id)
    assert (request.owner, request.name, request.profile) == ("example", "sample", "replay-demo")
    shown = texts(at)
    assert "Run queued." in shown and "Run details" in shown
    assert at.query_params["job"] == jobs[0].job_id


def test_a_duplicate_submission_shows_the_existing_run(
    web_toml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    existing = submit_job(web_toml)
    at = fill_new_run(app(web_toml, monkeypatch), URL, ISSUE)
    assert "An identical run is already queued or running" in texts(at)
    assert at.query_params["job"] == existing
    assert len(store_of(web_toml).list_jobs()) == 1


@pytest.mark.parametrize(
    ("url", "issue", "message"),
    [
        ("http://github.com/example/sample", ISSUE, "The repository URL is not accepted."),
        ("https://gitlab.com/example/sample", ISSUE, "The repository URL is not accepted."),
        ("https://github.com/example/sample/../../x", ISSUE, "The repository URL is not accepted."),
        (URL, "   ", "The run could not be queued."),
    ],
)
def test_invalid_input_is_refused_with_a_message(
    web_toml: Path, monkeypatch: pytest.MonkeyPatch, url: str, issue: str, message: str
) -> None:
    at = fill_new_run(app(web_toml, monkeypatch), url, issue)
    assert message in [e.value for e in at.error]
    assert store_of(web_toml).list_jobs() == []


def test_a_full_queue_is_reported(web_toml: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for n in range(3):
        submit_job(web_toml, issue=f"issue {n}")
    at = fill_new_run(app(web_toml, monkeypatch), URL, "one more")
    assert "The run could not be queued." in [e.value for e in at.error]
    assert "already queued or running" in texts(at)


def test_the_storage_limit_is_reported(
    web_toml: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    web_toml.write_text(web_toml.read_text().replace("max_active_jobs = 3", "max_total_bytes = 10"))
    (tmp_path / "web" / "jobs").mkdir(parents=True)
    (tmp_path / "web" / "jobs" / "filler").write_bytes(b"x" * 100)
    at = fill_new_run(app(web_toml, monkeypatch), URL, ISSUE)
    assert "The run could not be queued." in [e.value for e in at.error]
    assert "approved patches that have not been exported are always kept" in texts(at)


# -- runs and run details ----------------------------------------------------------------


def test_the_runs_page_lists_jobs_and_opens_one(
    web_toml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = submit_job(web_toml, issue="first")
    submit_job(web_toml, issue="second")
    at = go(app(web_toml, monkeypatch), "runs")
    table = at.dataframe[0].value
    assert list(table["state"]) == ["Queued", "Queued"]
    assert set(table["repository"]) == {"example/sample"}
    at.selectbox[0].set_value(first)
    button(at, "Open run details").click().run()
    assert at.query_params["job"] == first
    assert f"Run {first[:12]}" in texts(at)


def test_an_unknown_or_invalid_job_is_reported(
    web_toml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = go(app(web_toml, monkeypatch), "run", job="0" * 32)
    assert "This run does not exist" in texts(at)
    at = go(app(web_toml, monkeypatch), "run", job="../../etc")
    assert "This run link is not valid." in texts(at)


def test_a_queued_job_can_be_cancelled(web_toml: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job_id = submit_job(web_toml)
    at = go(app(web_toml, monkeypatch), "run", job=job_id)
    assert "No running worker is working on this run." in texts(at)
    button(at, "Cancel run").click().run()
    assert store_of(web_toml).status(job_id).state == "cancelled"
    shown = texts(at)
    assert "The run was cancelled before it started." in shown
    assert not [b for b in at.button if b.label == "Cancel run"]


def test_cancelling_a_running_job_requests_it(
    web_toml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = submit_job(web_toml)
    store = store_of(web_toml)
    store.claim_next(datetime.now(UTC), os.getpid(), "a" * 32)
    at = go(app(web_toml, monkeypatch), "run", job=job_id)
    button(at, "Cancel run").click().run()
    assert store.cancel_requested(job_id)
    assert "Cancellation requested" in texts(at)


def test_refresh_runs_only_while_the_job_is_active(
    web_toml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intervals: list[float | None] = []
    real = streamlit.fragment

    def recording(func: Any = None, *, run_every: Any = None) -> Any:
        intervals.append(run_every)
        return real(func, run_every=run_every)

    monkeypatch.setattr(streamlit, "fragment", recording)
    job_id = submit_job(web_toml)
    at = go(app(web_toml, monkeypatch), "run", job=job_id)
    assert intervals == [1.0]
    store_of(web_toml).request_cancel(job_id, datetime.now(UTC))
    intervals.clear()
    at.run()
    assert not at.exception, at.exception
    assert intervals == []  # terminal: no refreshing fragment any more
    assert "Cancelled" in texts(at)


def test_a_failed_job_shows_its_error(web_toml: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job_id = submit_job(web_toml)
    store = store_of(web_toml)
    store.claim_next(datetime.now(UTC), 999_999_999, "a" * 32)
    store.recover_stale(datetime.now(UTC), stale_after_s=60, claims_are_dead=True)
    at = go(app(web_toml, monkeypatch), "run", job=job_id)
    assert "The run failed (worker_lost)." in [e.value for e in at.error]
    assert "The worker stopped while this job was in progress" in texts(at)


def test_run_again_queues_the_same_request(web_toml: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job_id = submit_job(web_toml)
    store_of(web_toml).request_cancel(job_id, datetime.now(UTC))
    at = go(app(web_toml, monkeypatch), "run", job=job_id)
    button(at, "Run again with the same repository, issue and profile").click().run()
    jobs = store_of(web_toml).list_jobs()
    new = [j.job_id for j in jobs if j.job_id != job_id]
    assert len(new) == 1 and at.query_params["job"] == new[0]
    assert store_of(web_toml).request(new[0]).issue == ISSUE
    assert "Run queued again." in texts(at)


# -- patch review ------------------------------------------------------------------------


@pytest.fixture
def reviewed(
    web_toml: Path,
    tmp_path: Path,
    origin: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any, Harness, str]:
    harness, job_id = finished_job(tmp_path, origin, web_toml)
    return go(app(web_toml, monkeypatch), "run", job=job_id), harness, job_id


def test_the_review_shows_patch_files_tests_and_fingerprint(
    reviewed: tuple[Any, Harness, str],
) -> None:
    at, harness, job_id = reviewed
    status = harness.store.status(job_id)
    patch = harness.store.run_store(status).patch_text()
    codes = [c.value for c in at.code]
    assert patch.rstrip("\n") in codes and status.patch_sha256 in codes
    shown = texts(at)
    assert "Review state: Waiting for review" in shown
    assert "calculator.py" in shown and "test_calculator.py::test_add" in shown
    assert not at.get("download_button")  # decision D3


def test_the_ui_never_shows_reasoning_or_tool_arguments(
    reviewed: tuple[Any, Harness, str],
) -> None:
    at, harness, job_id = reviewed
    result = harness.store.run_store(harness.store.status(job_id)).directory / "result.json"
    import json

    record = json.loads(result.read_text())
    rationales = [s["rationale"] for s in record["steps"] if len(s["rationale"]) > 12]
    arguments = [
        json.dumps(c["arguments"])
        for s in record["steps"]
        for c in s["tool_calls"]
        if c["arguments"]
    ]
    assert rationales and arguments
    shown = texts(at)
    for text in rationales:
        assert text not in shown
    assert '"path"' not in shown and '"query"' not in shown


def approve(at: Any, name: str = "Reviewer", tick: bool = True) -> Any:
    names = [t for t in at.text_input if t.label == "Your name"]
    names[0].set_value(name)
    if tick:
        at.checkbox[0].check()
    button(at, "Approve").click().run()
    assert not at.exception, at.exception
    return at


def test_approval_needs_the_confirmation_and_a_name(reviewed: tuple[Any, Harness, str]) -> None:
    at, harness, job_id = reviewed
    approve(at, tick=False)
    assert "Tick the confirmation box to approve the patch." in [e.value for e in at.error]
    approve(at, name="  ")
    assert "Enter your name (1 to 100 printable characters)." in [e.value for e in at.error]
    run = harness.store.run_store(harness.store.status(job_id))
    assert run.decisions() == []


def test_approve_then_export_writes_a_new_file_only(
    reviewed: tuple[Any, Harness, str],
    tmp_path: Path,
    origin: Path,  # noqa: F811
) -> None:
    at, harness, job_id = reviewed
    head = git(origin, "rev-parse", "HEAD")
    approve(at)
    shown = texts(at)
    assert "Patch approved. It has not been applied anywhere" in shown
    assert "Review state: Approved" in shown
    button(at, "Export approved patch to a new file").click().run()
    exported = list((tmp_path / "exports").iterdir())
    assert len(exported) == 1
    run = harness.store.run_store(harness.store.status(job_id))
    assert exported[0].read_text() == run.patch_text()
    assert str(exported[0]) in texts(at)
    assert "Nothing was applied, committed or pushed." in texts(at)
    # A second export never overwrites the first.
    button(at, "Export approved patch to a new file").click().run()
    assert len(list((tmp_path / "exports").iterdir())) == 2
    assert [d.action for d in run.decisions()] == ["approved", "exported", "exported"]
    assert git(origin, "rev-parse", "HEAD") == head
    assert git(origin, "status", "--porcelain") == ""


def test_reject_needs_a_reason_and_removes_export(reviewed: tuple[Any, Harness, str]) -> None:
    at, _harness, _job_id = reviewed
    approve(at)
    names = [t for t in at.text_input if t.label == "Your name"]
    names[1].set_value("Reviewer")
    button(at, "Reject").click().run()
    assert "The decision was not recorded." in [e.value for e in at.error]
    assert "A rejection needs a reason" in texts(at)
    at.text_area[1].set_value("Wrong fix")
    button(at, "Reject").click().run()
    assert "Review state: Rejected" in texts(at)
    assert not [b for b in at.button if b.label.startswith("Export")]


def test_an_approval_of_a_patch_that_changed_is_refused(
    reviewed: tuple[Any, Harness, str],
) -> None:
    """The fingerprint of the patch on screen is bound to the button: if the patch file
    changes before the click, the gate refuses and shows the patch as modified."""
    at, harness, job_id = reviewed
    patch = harness.store.run_store(harness.store.status(job_id)).directory / "patch.diff"
    patch.chmod(0o600)
    patch.write_text(patch.read_text() + "+tampered\n")
    approve(at)
    assert "The decision was not recorded." in [e.value for e in at.error]
    assert any("cannot be approved or exported" in e.value for e in at.error)
    assert not [b for b in at.button if b.label == "Approve"]


def test_a_run_without_a_patch_has_nothing_to_review(
    web_toml: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    origin: Path,  # noqa: F811
) -> None:
    (tmp_path / "h").mkdir()
    harness = Harness(tmp_path / "h", origin, settings={"jobs_dir": str(tmp_path / "web")})
    job_id = harness.submit(profile="replay-short")
    harness.worker.run_once()
    at = go(app(web_toml, monkeypatch), "run", job=job_id)
    assert "finished without submitting a patch" in texts(at)
    assert not [b for b in at.button if b.label == "Approve"]


# -- observability -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "page",
    ["obs_overview", "obs_comparison", "obs_failures", "obs_performance", "obs_history",
     "obs_saved_runs"],
)  # fmt: skip
def test_the_six_observability_pages_render_read_only(
    web_toml: Path, monkeypatch: pytest.MonkeyPatch, page: str
) -> None:
    at = go(app(web_toml, monkeypatch), page)
    assert "Read-only observability dashboard." in texts(at)
    assert not at.button and not at.get("download_button")


def test_the_sidebar_reports_the_worker(web_toml: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    at = app(web_toml, monkeypatch)
    assert "Worker: not running" in at.sidebar.warning[0].value
