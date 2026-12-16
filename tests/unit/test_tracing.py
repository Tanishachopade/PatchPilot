"""The tracing module: enable/disable, span hierarchy, safety and redaction."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from patchpilot.config import PatchPilotConfig, TelemetryConfig, load_config
from patchpilot.observability import tracing
from patchpilot.observability.tracing import (
    FILTERED,
    MAX_SEQUENCE_ITEMS,
    configure_tracing,
    current_span,
    shutdown_tracing,
    span,
    tracing_session,
)
from tests.tracing_helpers import attrs, everything_recorded, one, parent_of

KEY = "sk-ant-api03-" + "x" * 40


class FailingExporter(SpanExporter):
    def __init__(self) -> None:
        self.calls = 0

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        self.calls += 1
        raise RuntimeError("collector unreachable")

    def shutdown(self) -> None:
        pass


# -- configuration --------------------------------------------------------------------


def test_tracing_is_off_by_default() -> None:
    assert PatchPilotConfig().telemetry == TelemetryConfig(enabled=False)


def test_telemetry_config_is_strict(tmp_path: Any) -> None:
    path = tmp_path / "c.toml"
    path.write_text("[telemetry]\nenabled = true\nendpoint = 'http://x'\n")
    with pytest.raises(Exception, match="endpoint"):
        load_config(path)
    path.write_text("[telemetry]\nexporter = 'zipkin'\n")  # only console and otlp exist
    with pytest.raises(Exception, match="exporter"):
        load_config(path)


def test_disabled_tracing_records_nothing_and_touches_no_otel() -> None:
    exporter = InMemorySpanExporter()
    assert configure_tracing(TelemetryConfig(enabled=False), exporter=exporter) is False
    with span("patchpilot.test", {"a": 1}) as handle:
        assert handle.recording is False
        handle.set({"b": 2})
        handle.event("e")
        handle.fail("x")
        assert current_span().recording is False
    assert exporter.get_finished_spans() == ()


def test_shutdown_disables_tracing(spans: InMemorySpanExporter) -> None:
    shutdown_tracing()
    with span("patchpilot.after") as handle:
        assert handle.recording is False
    assert spans.get_finished_spans() == ()


def test_tracing_session_always_shuts_down(monkeypatch: pytest.MonkeyPatch) -> None:
    exporter = InMemorySpanExporter()
    real = configure_tracing
    monkeypatch.setattr(
        tracing, "configure_tracing", lambda cfg, secrets=(): real(cfg, exporter=exporter)
    )
    with pytest.raises(RuntimeError), tracing_session(TelemetryConfig(enabled=True)) as on:
        assert on is True
        with span("patchpilot.inside"):
            pass
        raise RuntimeError("command failed")
    assert [s.name for s in exporter.get_finished_spans()] == ["patchpilot.inside"]
    assert tracing._state.tracer is None


def test_failed_setup_leaves_tracing_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("bad exporter setup")

    monkeypatch.setattr(tracing, "TracerProvider", broken)
    assert configure_tracing(TelemetryConfig(enabled=True)) is False
    with span("patchpilot.x") as handle:
        assert handle.recording is False


def test_console_exporter_writes_to_stderr_not_stdout(capsys: pytest.CaptureFixture[str]) -> None:
    configure_tracing(TelemetryConfig(enabled=True))  # the configured (console) exporter
    with span("patchpilot.console", {"patchpilot.task_id": "t1"}):
        pass
    shutdown_tracing()  # flushes the batch processor
    out, err = capsys.readouterr()
    assert out == ""
    assert '"name": "patchpilot.console"' in err


# -- spans ----------------------------------------------------------------------------


def test_nested_spans_form_a_tree(spans: InMemorySpanExporter) -> None:
    with span("patchpilot.parent"), span("patchpilot.child"), span("patchpilot.grandchild"):
        assert current_span().recording
    finished = spans.get_finished_spans()
    parent, child = one(finished, "patchpilot.parent"), one(finished, "patchpilot.child")
    grandchild = one(finished, "patchpilot.grandchild")
    assert parent_of(finished, grandchild) is child
    assert parent_of(finished, child) is parent
    assert parent.parent is None
    assert len({s.context.trace_id for s in finished}) == 1
    assert current_span().recording is False  # context restored after the spans end


def test_sibling_root_spans_are_separate_traces(spans: InMemorySpanExporter) -> None:
    with span("patchpilot.a"):
        pass
    with span("patchpilot.b"):
        pass
    a, b = spans.get_finished_spans()
    assert a.context.trace_id != b.context.trace_id


def test_none_values_are_dropped_not_zeroed(spans: InMemorySpanExporter) -> None:
    with span("patchpilot.x", {"known": 0, "unknown": None}) as handle:
        handle.set({"later": None, "flag": False})
    recorded = attrs(one(spans.get_finished_spans(), "patchpilot.x"))
    assert recorded == {"known": 0, "flag": False}


def test_only_safe_tokens_are_exported(spans: InMemorySpanExporter) -> None:
    free_text = {
        "sentence": "AssertionError: expected 3 got 4",
        "path": "/home/user/.ssh/id_rsa",
        "relative": "src/app/settings.py",
        "url": "https://example.com/x",
        "long": "y" * 10_000,
        "newline": "a\nb",
        "empty": "",
    }
    safe = {
        "run": "0123456789abcdef0123456789abcdef",
        "task": "syn-textkit-slugify-001",
        "model": "claude-opus-5-5",
        "version": "agent-v1.2",
    }
    with span("patchpilot.x", {**free_text, **safe}) as handle:
        handle.set({"many": [f"n{i}" for i in range(100)], "mixed": ["ok", "not ok"]})
    recorded = attrs(one(spans.get_finished_spans(), "patchpilot.x"))
    for key in free_text:
        assert recorded[key] == FILTERED, key
    for key, value in safe.items():
        assert recorded[key] == value
    assert len(recorded["many"]) == MAX_SEQUENCE_ITEMS
    assert recorded["mixed"] == ("ok", FILTERED)
    text = everything_recorded(spans.get_finished_spans())
    for fragment in ("expected 3", ".ssh", "settings.py", "example.com", "yyyy"):
        assert fragment not in text


def test_secrets_are_removed_even_when_token_shaped(spans: InMemorySpanExporter) -> None:
    with span("patchpilot.x", {"bare": KEY, "detail": f"bad key {KEY}"}) as handle:
        handle.event("e", {"msg": f"key={KEY}"})
    recorded = one(spans.get_finished_spans(), "patchpilot.x")
    assert KEY not in everything_recorded([recorded])
    assert attrs(recorded)["bare"] == FILTERED


def test_configured_secrets_are_redacted() -> None:
    exporter = InMemorySpanExporter()
    configure_tracing(
        TelemetryConfig(enabled=True), exporter=exporter, secrets=["hunter2-plain-secret"]
    )
    try:
        with span("patchpilot.x", {"detail": "hunter2-plain-secret"}):
            pass
    finally:
        shutdown_tracing()
    assert "hunter2" not in everything_recorded(exporter.get_finished_spans())


def test_exceptions_are_recorded_by_type_only_and_reraised(
    spans: InMemorySpanExporter,
) -> None:
    with pytest.raises(ValueError, match="boom"), span("patchpilot.x"):
        raise ValueError(f"boom with {KEY}")
    recorded = one(spans.get_finished_spans(), "patchpilot.x")
    assert recorded.status.status_code is StatusCode.ERROR
    assert attrs(recorded)["error.type"] == "ValueError"
    (event,) = recorded.events
    assert event.name == "exception"
    # Type only: no message (which can carry paths or values) and no stack trace.
    assert dict(event.attributes or {}) == {"exception.type": "ValueError"}
    assert recorded.status.description == "ValueError"
    assert "boom" not in everything_recorded([recorded])
    assert KEY not in everything_recorded([recorded])


def test_keyboard_interrupt_is_recorded_and_reraised(spans: InMemorySpanExporter) -> None:
    with pytest.raises(KeyboardInterrupt), span("patchpilot.x"):
        raise KeyboardInterrupt
    assert attrs(one(spans.get_finished_spans(), "patchpilot.x"))["error.type"] == (
        "KeyboardInterrupt"
    )


# -- instrumentation failures never break the traced code ------------------------------


def test_exporter_failure_does_not_break_the_body() -> None:
    exporter = FailingExporter()
    configure_tracing(TelemetryConfig(enabled=True), exporter=exporter)
    try:
        with span("patchpilot.x") as handle:
            handle.set({"a": 1})
            value = 42
    finally:
        shutdown_tracing()
    assert value == 42
    assert exporter.calls == 1


def test_tracer_failure_runs_the_body_untraced(spans: InMemorySpanExporter) -> None:
    class BrokenTracer:
        def start_span(self, *_a: Any, **_k: Any) -> Any:
            raise RuntimeError("tracer broken")

    tracing._state.tracer = BrokenTracer()  # type: ignore[assignment]
    ran = False
    with span("patchpilot.x") as handle:
        handle.set({"a": 1})
        ran = True
    assert ran and handle.recording is False


def test_span_method_failures_are_swallowed(spans: InMemorySpanExporter) -> None:
    with span("patchpilot.x") as handle:
        broken: Any = handle._span

        def explode(*_a: Any, **_k: Any) -> None:
            raise RuntimeError("attribute store broken")

        broken.set_attributes = explode
        broken.add_event = explode
        broken.set_status = explode
        handle.set({"a": 1})
        handle.event("e")
        handle.fail("x")
        handle.record_exception(ValueError("v"))
    assert one(spans.get_finished_spans(), "patchpilot.x")
