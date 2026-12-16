"""OTLP/HTTP export (Stage 5B): real exporter, fake in-process collector.

These tests use the real OpenTelemetry OTLP exporter and a real HTTP connection to
a fake collector on 127.0.0.1, so the protobuf payload a collector such as Jaeger
receives is checked directly. They also cover every way export can fail: nothing
listening, a collector that never answers, error statuses and bad configuration.
In all of them the agent run must give the same result as an untraced run, and the
end of the command must stay within the configured shutdown deadline.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

from patchpilot.agent.result import AgentResult
from patchpilot.config import TelemetryConfig, load_config
from patchpilot.domain import TerminationReason
from patchpilot.observability import tracing
from patchpilot.observability.tracing import configure_tracing, shutdown_tracing
from patchpilot.sandbox import docker_runner as dr
from patchpilot.sandbox.workspace import Workspace
from tests.helpers import FakeTestRunner, fake_result, make_context
from tests.otlp_helpers import FakeCollector, collector, unused_port
from tests.unit.test_tracing_agent import ISSUE_SECRET_PHRASE, _comparable, _successful_run

pytestmark = pytest.mark.usefixtures("loopback_network")

SECRET = "sk-ant-api03-" + "z" * 40


@pytest.fixture
def ok_collector() -> Iterator[FakeCollector]:
    yield from collector("ok")


def _otlp(endpoint: str | None, **overrides: Any) -> TelemetryConfig:
    return TelemetryConfig(enabled=True, exporter="otlp", otlp_endpoint=endpoint, **overrides)


def _fresh_run(source_repo: Path) -> AgentResult:
    ws = Workspace.create(source_repo)
    try:
        runner = FakeTestRunner(default=fake_result(dr.TestStatus.PASSED))
        return _successful_run(make_context(ws, runner))
    finally:
        ws.cleanup()


def _traced_run(source_repo: Path, config: TelemetryConfig) -> tuple[AgentResult, float, bool]:
    """Run the agent with `config`; return the result, the shutdown time and whether
    the flush finished."""
    assert configure_tracing(config, secrets=[SECRET])
    try:
        result = _fresh_run(source_repo)
    finally:
        started = time.monotonic()
        flushed = shutdown_tracing()
        elapsed = time.monotonic() - started
    return result, elapsed, flushed


# -- successful export ------------------------------------------------------------------


def test_spans_reach_the_collector_as_one_trace(
    ok_collector: FakeCollector, source_repo: Path
) -> None:
    result, _, flushed = _traced_run(source_repo, _otlp(ok_collector.endpoint))
    assert flushed
    assert ok_collector.paths and set(ok_collector.paths) == {"/v1/traces"}
    received = ok_collector.spans()
    names = [s.name for s in received]
    for expected in (
        "patchpilot.agent.run",
        "patchpilot.agent.step",
        "patchpilot.llm.request",
        "patchpilot.tool.execute",
        "patchpilot.patch.submit",
    ):
        assert expected in names, expected
    (root,) = [s for s in received if s.name == "patchpilot.agent.run"]
    assert root.parent_span_id == ""
    assert {s.trace_id for s in received} == {root.trace_id}  # one run, one trace
    by_id = {s.span_id: s for s in received}
    for s in received:
        if s is not root:
            assert s.parent_span_id in by_id  # every parent was exported too
    assert root.service_name == "patchpilot"
    assert root.attributes["patchpilot.run_id"] == result.run_id
    assert root.attributes["patchpilot.termination_reason"] == "patch_submitted"


def test_exported_payload_holds_no_sensitive_content(
    ok_collector: FakeCollector, source_repo: Path
) -> None:
    result, _, _ = _traced_run(source_repo, _otlp(ok_collector.endpoint))
    payload = b"".join(ok_collector.requests)
    assert payload
    assert result.submission is not None
    for fragment in (
        ISSUE_SECRET_PHRASE,  # issue text
        "def add",  # search argument and file contents
        "return a + b",  # edit argument and patch text
        result.termination_detail,
        "calculator.py",  # file path
        SECRET,
    ):
        assert fragment.encode() not in payload, fragment
    for s in ok_collector.spans():
        assert "patchpilot.termination_detail" not in s.attributes
        for _name, attributes in s.events:
            assert "exception.message" not in attributes


def test_endpoint_from_the_standard_environment_variable(
    ok_collector: FakeCollector, source_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", ok_collector.endpoint)
    _traced_run(source_repo, _otlp(None))
    assert ok_collector.spans()


def test_configured_endpoint_wins_over_the_environment(
    ok_collector: FakeCollector, source_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", f"http://127.0.0.1:{unused_port()}")
    _traced_run(source_repo, _otlp(ok_collector.endpoint))
    assert ok_collector.spans()


def test_disabled_tracing_sends_nothing(ok_collector: FakeCollector, source_repo: Path) -> None:
    config = TelemetryConfig(enabled=False, exporter="otlp", otlp_endpoint=ok_collector.endpoint)
    assert not configure_tracing(config)
    _fresh_run(source_repo)
    assert shutdown_tracing()
    assert ok_collector.requests == []


# -- export failures never change the run and never delay exit unboundedly --------------


def test_unreachable_collector_does_not_affect_the_run(source_repo: Path) -> None:
    untraced = _fresh_run(source_repo)
    endpoint = f"http://127.0.0.1:{unused_port()}/v1/traces"
    result, elapsed, _ = _traced_run(source_repo, _otlp(endpoint, shutdown_timeout_s=3))
    assert _comparable(result) == _comparable(untraced)
    assert result.termination_reason is TerminationReason.PATCH_SUBMITTED
    assert elapsed < 3.5


def test_hanging_collector_cannot_delay_exit_beyond_the_deadline(source_repo: Path) -> None:
    hung = FakeCollector("hang").start()
    try:
        untraced = _fresh_run(source_repo)
        config = _otlp(hung.endpoint, export_timeout_s=30, shutdown_timeout_s=1)
        result, elapsed, flushed = _traced_run(source_repo, config)
        assert _comparable(result) == _comparable(untraced)
        assert hung.requests  # the export really was attempted and left hanging
        assert not flushed  # abandoned at the deadline...
        assert elapsed < 2.0  # ...instead of waiting the 30 s export timeout
    finally:
        hung.stop()


def test_abandoned_export_leaves_nothing_that_blocks_interpreter_exit(source_repo: Path) -> None:
    """Python waits at exit for non-daemon threads and runs `atexit` hooks. After the
    deadline gives up on a hung collector, the export that is still in flight must
    live only on daemon threads, and no exit hook may be left to wait for it."""
    hung = FakeCollector("hang").start()
    try:
        before = {thread.ident for thread in threading.enumerate()}
        config = _otlp(hung.endpoint, export_timeout_s=30, shutdown_timeout_s=1)
        assert configure_tracing(config, secrets=[SECRET])
        provider = tracing._state.provider
        assert provider is not None
        try:
            _fresh_run(source_repo)
        finally:
            flushed = shutdown_tracing()
        assert not flushed  # abandoned at the deadline
        assert hung.requests  # the export really is still hanging
        new_threads = [
            thread
            for thread in threading.enumerate()
            if thread.ident not in before and thread.is_alive()
        ]
        names = {thread.name for thread in new_threads}
        assert "patchpilot-tracing-shutdown" in names  # still stuck behind the export
        assert all(thread.daemon for thread in new_threads), sorted(
            thread.name for thread in new_threads if not thread.daemon
        )
        assert provider._atexit_handler is None  # no exit hook would wait for it
    finally:
        hung.stop()


@pytest.mark.parametrize("status", [500, 503, 400, 404])
def test_error_statuses_do_not_affect_the_run(source_repo: Path, status: int) -> None:
    failing = FakeCollector(status).start()
    try:
        untraced = _fresh_run(source_repo)
        # Retryable statuses are retried with backoff, but only within the export
        # timeout; the shutdown deadline bounds the total either way.
        config = _otlp(failing.endpoint, export_timeout_s=1, shutdown_timeout_s=3)
        result, elapsed, _ = _traced_run(source_repo, config)
        assert _comparable(result) == _comparable(untraced)
        assert failing.requests
        assert elapsed < 3.5
    finally:
        failing.stop()


def test_exporter_construction_failure_leaves_tracing_off(
    source_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(config: TelemetryConfig) -> SpanExporter:
        raise RuntimeError("exporter could not be built")

    monkeypatch.setattr(tracing, "_configured_exporter", broken)
    assert not configure_tracing(_otlp("http://127.0.0.1:1/v1/traces"))
    assert _comparable(_fresh_run(source_repo)) == _comparable(_fresh_run(source_repo))


class _BlockingExporter(SpanExporter):
    """An exporter whose shutdown never returns until released."""

    def __init__(self) -> None:
        self.release = threading.Event()

    def export(self, spans: Any) -> SpanExportResult:
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        self.release.wait(30)


def test_shutdown_is_bounded_even_if_the_provider_blocks() -> None:
    exporter = _BlockingExporter()
    configure_tracing(TelemetryConfig(enabled=True, shutdown_timeout_s=0.5), exporter=exporter)
    try:
        started = time.monotonic()
        assert shutdown_tracing() is False
        assert time.monotonic() - started < 1.5
        assert tracing._state.tracer is None  # tracing is off even though the flush hung
    finally:
        exporter.release.set()


# -- configuration ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "endpoint",
    [
        "ftp://localhost:4318/v1/traces",
        "localhost:4318",
        "http:///v1/traces",
        "http://user:pw@localhost:4318/v1/traces",
        "http://localhost:4318/v1/traces?token=abc",
        "http://localhost:4318/v1/traces#x",
        "http://localhost:99999/v1/traces",
    ],
)
def test_unsafe_or_malformed_endpoints_are_rejected(endpoint: str) -> None:
    with pytest.raises(ValueError, match="otlp_endpoint"):
        TelemetryConfig(exporter="otlp", otlp_endpoint=endpoint)


def test_valid_otlp_config_loads(tmp_path: Path) -> None:
    path = tmp_path / "c.toml"
    path.write_text(
        "[telemetry]\nenabled = true\nexporter = 'otlp'\n"
        "otlp_endpoint = 'https://collector.example:4318/v1/traces'\n"
        "export_timeout_s = 2\nshutdown_timeout_s = 3\n"
    )
    telemetry = load_config(path).telemetry
    assert telemetry.exporter == "otlp"
    assert telemetry.otlp_endpoint == "https://collector.example:4318/v1/traces"
    assert (telemetry.export_timeout_s, telemetry.shutdown_timeout_s) == (2, 3)


@pytest.mark.parametrize("field", ["export_timeout_s", "shutdown_timeout_s"])
@pytest.mark.parametrize("value", [0, -1, 61])
def test_timeouts_are_bounded(field: str, value: float) -> None:
    with pytest.raises(ValueError, match=field):
        TelemetryConfig(**{field: value})


# -- a real process: the command's exit is bounded --------------------------------------


def _timestamped_lines(stream: Any, lines: list[tuple[float, str]]) -> None:
    for line in stream:
        lines.append((time.monotonic(), line))


def test_cli_exit_is_bounded_when_the_collector_hangs(tmp_path: Path, source_repo: Path) -> None:
    """End to end in a separate interpreter: `patchpilot agent run` with OTLP export
    to a collector that never answers must still exit successfully, and no later
    than the shutdown deadline after the run itself has finished.

    The bound is measured from the moment the agent run ends (its "Agent run
    finished" log line on stderr) to process exit, not from process start:
    interpreter start-up and imports are not part of the exit path and vary a lot
    between machines (on a WSL DrvFS checkout they alone can take 20-30 s).
    """
    hung = FakeCollector("hang").start()
    try:
        script = tmp_path / "script.json"
        script.write_text(
            textwrap.dedent(
                """\
                {"name": "otlp-exit", "steps": [
                  {"kind": "response", "content": [{"type": "tool_call", "name": "apply_edit",
                    "arguments": {"path": "calculator.py", "old_text": "return a - b",
                                  "new_text": "return a + b"}}]},
                  {"kind": "response", "content": [{"type": "tool_call",
                    "name": "submit_patch", "arguments": {"summary": "fix"}}]}
                ]}
                """
            )
        )
        issue = tmp_path / "issue.md"
        issue.write_text("add is wrong\n")
        config = tmp_path / "otlp.toml"
        config.write_text(
            "[telemetry]\nenabled = true\nexporter = 'otlp'\n"
            f"otlp_endpoint = '{hung.endpoint}'\n"
            "export_timeout_s = 30\nshutdown_timeout_s = 1\n"
        )
        env = {"PATH": "/usr/bin:/bin", "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "from patchpilot.cli import app; app()",
                "agent",
                "run",
                "--repo",
                str(source_repo),
                "--issue-file",
                str(issue),
                "--script",
                str(script),
                "--config",
                str(config),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        stderr: list[tuple[float, str]] = []
        reader = threading.Thread(target=_timestamped_lines, args=(process.stderr, stderr))
        reader.start()
        try:
            stdout = process.stdout.read() if process.stdout else ""
            returncode = process.wait(timeout=180)
        finally:
            if process.poll() is None:
                process.kill()
            exited = time.monotonic()
            reader.join(timeout=10)
        text = "".join(line for _, line in stderr)
        assert returncode == 0, text[-2000:]
        assert "patch_submitted" in stdout
        assert hung.requests  # the export was attempted and hung
        # The deadline path ran: the flush was abandoned, not completed.
        assert "flush spans before the shutdown deadline" in text
        finished = [at for at, line in stderr if "Agent run finished" in line]
        assert finished, text[-2000:]
        # 1 s shutdown deadline plus generous slack for printing the result; an
        # exit that waited for the hung export would take the 30 s export timeout.
        assert exited - finished[0] < 10
    finally:
        hung.stop()
