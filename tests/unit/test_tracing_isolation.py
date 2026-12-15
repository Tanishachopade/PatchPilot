"""Telemetry error isolation: a failure inside tracing never changes what the traced
code does, never replaces the traced code's own exception, and never exports data
that could not be redacted.

Most tests run the real agent loop (replay provider, fake test runner) with one part
of the telemetry broken, and compare its result with an untraced run.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from opentelemetry import context as otel_context
from opentelemetry.sdk import trace as sdk_trace
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from patchpilot.agent.result import AgentResult
from patchpilot.config import TelemetryConfig
from patchpilot.domain import TerminationReason
from patchpilot.observability import tracing
from patchpilot.observability.tracing import (
    configure_tracing,
    current_span,
    shutdown_tracing,
    span,
)
from patchpilot.sandbox import docker_runner as dr
from patchpilot.sandbox.workspace import Workspace
from tests.helpers import FakeTestRunner, fake_result, make_context
from tests.tracing_helpers import attrs, everything_recorded, one
from tests.unit.test_agent_loop import replay, run, step, tool
from tests.unit.test_tracing_agent import _comparable, _successful_run

SENSITIVE = "sk-ant-api03-" + "q" * 40


class RaisingRedactor:
    """A redactor that fails; its error message even contains the value."""

    def redact(self, text: str) -> str:
        raise RuntimeError(f"redactor broken while handling {text!r}")


class Boom(Exception):
    """The application's own exception."""


class Unprintable(Exception):
    """An application exception whose own __str__ fails."""

    def __str__(self) -> str:
        raise RuntimeError("cannot describe")


@pytest.fixture
def broken_redactor(spans: InMemorySpanExporter) -> Iterator[InMemorySpanExporter]:
    tracing._state.redactor = RaisingRedactor()  # type: ignore[assignment]
    yield spans


@pytest.fixture
def log_records() -> Iterator[list[logging.LogRecord]]:
    """Capture the tracing module's diagnostics directly (other tests may stop
    propagation on the `patchpilot` logger)."""
    records: list[logging.LogRecord] = []

    class ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    log = logging.getLogger(tracing.__name__)
    handler, level = ListHandler(level=logging.DEBUG), log.level
    log.addHandler(handler)
    log.setLevel(logging.DEBUG)
    yield records
    log.removeHandler(handler)
    log.setLevel(level)


def _untraced_run(source_repo: Path, provider_steps: list[dict[str, Any]] | None = None) -> Any:
    """The same run with tracing off: the reference behaviour."""
    shutdown_tracing()
    return _run_fresh(source_repo, provider_steps)


def _run_fresh(source_repo: Path, provider_steps: list[dict[str, Any]] | None = None) -> Any:
    ws = Workspace.create(source_repo)
    try:
        ctx = make_context(ws, FakeTestRunner(default=fake_result(dr.TestStatus.PASSED)))
        if provider_steps is None:
            return _successful_run(ctx)
        return run(replay(*provider_steps), ctx)
    finally:
        ws.cleanup()


MODEL_ERROR_STEPS = [step(tool("list_files")), {"kind": "error", "error": "authentication"}]


# -- A. attribute cleaning (redaction) fails ----------------------------------------------


def test_redactor_failure_in_set_drops_the_attribute_and_the_body_completes(
    broken_redactor: InMemorySpanExporter,
) -> None:
    progress = []
    with span("patchpilot.x") as handle:
        handle.set({"patchpilot.secret": SENSITIVE, "patchpilot.count": 3})
        progress.append("after set")
    assert progress == ["after set"]
    recorded = one(broken_redactor.get_finished_spans(), "patchpilot.x")
    # Never exported uncleaned: the string is dropped, the number is kept.
    assert attrs(recorded) == {"patchpilot.count": 3}
    assert SENSITIVE not in everything_recorded([recorded])


def test_redactor_failure_in_event_drops_the_value_and_the_body_completes(
    broken_redactor: InMemorySpanExporter,
) -> None:
    progress = []
    with span("patchpilot.x") as handle:
        handle.event("patchpilot.note", {"patchpilot.detail": SENSITIVE, "patchpilot.n": 1})
        progress.append("after event")
    assert progress == ["after event"]
    (event,) = one(broken_redactor.get_finished_spans(), "patchpilot.x").events
    assert dict(event.attributes or {}) == {"patchpilot.n": 1}
    assert SENSITIVE not in everything_recorded(broken_redactor.get_finished_spans())


def test_redactor_failure_in_fail_sets_an_error_without_description_and_continues(
    broken_redactor: InMemorySpanExporter,
) -> None:
    progress = []
    with span("patchpilot.x") as handle:
        handle.fail("model_error", f"authentication failed for {SENSITIVE}")
        progress.append("after fail")
    assert progress == ["after fail"]
    recorded = one(broken_redactor.get_finished_spans(), "patchpilot.x")
    assert recorded.status.status_code is StatusCode.ERROR
    assert recorded.status.description is None
    assert SENSITIVE not in everything_recorded([recorded])


def test_agent_runs_unchanged_when_redaction_fails(
    broken_redactor: InMemorySpanExporter, source_repo: Path
) -> None:
    traced = _run_fresh(source_repo)
    traced_error = _run_fresh(source_repo, MODEL_ERROR_STEPS)
    finished = broken_redactor.get_finished_spans()
    reference = _untraced_run(source_repo)
    reference_error = _run_fresh(source_repo, MODEL_ERROR_STEPS)

    assert traced.termination_reason is TerminationReason.PATCH_SUBMITTED
    assert _comparable(traced) == _comparable(reference)
    assert traced_error.termination_reason is TerminationReason.MODEL_ERROR
    assert _comparable(traced_error) == _comparable(reference_error)
    # set, event and fail all ran during the runs (the model error marks spans as
    # failed); no string value could be cleaned, so none was exported.
    assert any(s.status.status_code is StatusCode.ERROR for s in finished)
    for s in finished:
        assert not any(isinstance(v, str) for v in attrs(s).values())
        for e in s.events:
            assert not any(isinstance(v, str) for v in (e.attributes or {}).values())


def test_exception_whose_str_fails_is_still_the_exception_raised(
    spans: InMemorySpanExporter,
) -> None:
    original = Unprintable()
    with pytest.raises(Unprintable) as raised, span("patchpilot.x"):
        raise original
    assert raised.value is original
    recorded = one(spans.get_finished_spans(), "patchpilot.x")
    assert recorded.status.status_code is StatusCode.ERROR
    (event,) = recorded.events
    assert dict(event.attributes or {}) == {"exception.type": "Unprintable"}


# -- B. tracer initialisation fails -------------------------------------------------------


def test_get_tracer_failure_leaves_tracing_disabled_and_runs_continue(
    monkeypatch: pytest.MonkeyPatch, source_repo: Path
) -> None:
    shutdowns = []

    def broken_get_tracer(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("no tracer")

    real_shutdown = sdk_trace.TracerProvider.shutdown

    def spy_shutdown(self: sdk_trace.TracerProvider) -> None:
        shutdowns.append(self)
        real_shutdown(self)

    monkeypatch.setattr(sdk_trace.TracerProvider, "get_tracer", broken_get_tracer)
    monkeypatch.setattr(sdk_trace.TracerProvider, "shutdown", spy_shutdown)
    exporter = InMemorySpanExporter()
    assert configure_tracing(TelemetryConfig(enabled=True), exporter=exporter) is False
    assert len(shutdowns) == 1  # the partly configured provider was shut down
    assert tracing._state.tracer is None and tracing._state.provider is None
    result = _run_fresh(source_repo)
    assert result.termination_reason is TerminationReason.PATCH_SUBMITTED
    assert exporter.get_finished_spans() == ()


def test_redactor_setup_failure_keeps_tracing_off(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("cannot read secrets")

    monkeypatch.setattr(tracing, "SecretRedactionFilter", broken)
    exporter = InMemorySpanExporter()
    assert configure_tracing(TelemetryConfig(enabled=True), exporter=exporter) is False
    with span("patchpilot.x") as handle:
        assert handle.recording is False
    assert exporter.get_finished_spans() == ()


# -- C. context activation, deactivation and span ending fail -----------------------------


def test_context_attach_failure_still_runs_the_body_and_ends_spans(
    spans: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch, source_repo: Path
) -> None:
    def broken_attach(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("attach failed")

    monkeypatch.setattr(otel_context, "attach", broken_attach)
    result = _run_fresh(source_repo)
    monkeypatch.undo()
    assert _comparable(result) == _comparable(_untraced_run(source_repo))
    finished = spans.get_finished_spans()
    # Every span was still ended and exported; without an active context they
    # simply do not nest.
    assert len([s for s in finished if s.name == "patchpilot.agent.step"]) == 5
    assert all(s.end_time is not None for s in finished)


def test_context_detach_failure_does_not_replace_the_application_exception(
    spans: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_detach(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("detach failed")

    monkeypatch.setattr(otel_context, "detach", broken_detach)
    with pytest.raises(Boom, match="application failure"), span("patchpilot.outer"):
        raise Boom("application failure")
    monkeypatch.undo()
    outer = one(spans.get_finished_spans(), "patchpilot.outer")
    assert attrs(outer)["error.type"] == "Boom"
    assert outer.end_time is not None
    # The previous context was restored: a new span is a new root, not a child of
    # the ended span.
    assert current_span().recording is False
    with span("patchpilot.next"):
        pass
    assert one(spans.get_finished_spans(), "patchpilot.next").parent is None


def test_span_end_failure_does_not_replace_the_application_exception(
    spans: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch, source_repo: Path
) -> None:
    def broken_end(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("end failed")

    monkeypatch.setattr(sdk_trace.Span, "end", broken_end)
    with pytest.raises(Boom, match="application failure"), span("patchpilot.x"):
        raise Boom("application failure")
    assert current_span().recording is False  # context was still restored
    result = _run_fresh(source_repo)  # a whole run with every span end failing
    monkeypatch.undo()
    assert _comparable(result) == _comparable(_untraced_run(source_repo))


# -- D. telemetry diagnostics -------------------------------------------------------------


def test_diagnostic_logging_failure_does_not_break_the_run(
    broken_redactor: InMemorySpanExporter, source_repo: Path
) -> None:
    class ExplodingFilter(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            raise RuntimeError("log filter broken")

    log = logging.getLogger(tracing.__name__)
    exploding = ExplodingFilter()
    log.addFilter(exploding)
    try:
        traced = _run_fresh(source_repo)
        with pytest.raises(Boom), span("patchpilot.x") as handle:
            handle.set({"patchpilot.secret": SENSITIVE})  # fails, then logging fails
            raise Boom("still the application's exception")
    finally:
        log.removeFilter(exploding)
    reference = _untraced_run(source_repo)
    assert _comparable(traced) == _comparable(reference)


def test_diagnostics_name_the_failure_without_values_or_tracebacks(
    broken_redactor: InMemorySpanExporter, log_records: list[logging.LogRecord]
) -> None:
    for _ in range(3):
        with span("patchpilot.x") as handle:
            handle.set({"patchpilot.secret": SENSITIVE})
    messages = [r.getMessage() for r in log_records]
    assert messages[0] == (
        "Tracing error while trying to prepare a span attribute (RuntimeError); "
        "continuing without it"
    )
    assert all(SENSITIVE not in m and "redactor broken" not in m for m in messages)
    assert all(r.exc_info is None and r.exc_text is None for r in log_records)
    # The first failure of a kind is a warning; repeats are debug, so the log is not flooded.
    levels = [r.levelno for r in log_records if "span attribute" in r.getMessage()]
    assert levels == [logging.WARNING, logging.DEBUG, logging.DEBUG]


def test_agent_result_identical_when_set_attributes_always_fails(
    spans: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch, source_repo: Path
) -> None:
    def broken(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("attribute store broken")

    monkeypatch.setattr(sdk_trace.Span, "set_attributes", broken)
    monkeypatch.setattr(sdk_trace.Span, "add_event", broken)
    monkeypatch.setattr(sdk_trace.Span, "set_status", broken)
    traced: AgentResult = _run_fresh(source_repo)
    monkeypatch.undo()
    assert _comparable(traced) == _comparable(_untraced_run(source_repo))


# -- partly configured provider (span processor setup fails) ------------------------------


class ProcessorSetupError(Exception):
    """The original configuration failure."""


class ShutdownError(Exception):
    """A failure while cleaning up after it."""


@pytest.fixture
def provider_shutdowns(monkeypatch: pytest.MonkeyPatch) -> list[sdk_trace.TracerProvider]:
    """Record every TracerProvider.shutdown call (the real shutdown still runs)."""
    calls: list[sdk_trace.TracerProvider] = []
    real_shutdown = sdk_trace.TracerProvider.shutdown

    def spy(self: sdk_trace.TracerProvider) -> None:
        calls.append(self)
        real_shutdown(self)

    monkeypatch.setattr(sdk_trace.TracerProvider, "shutdown", spy)
    return calls


def _break_processor_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_a: Any, **_k: Any) -> None:
        raise ProcessorSetupError("cannot add span processor")

    monkeypatch.setattr(sdk_trace.TracerProvider, "add_span_processor", broken)


def test_processor_setup_failure_shuts_down_the_partial_provider(
    monkeypatch: pytest.MonkeyPatch,
    provider_shutdowns: list[sdk_trace.TracerProvider],
    log_records: list[logging.LogRecord],
    source_repo: Path,
) -> None:
    _break_processor_setup(monkeypatch)
    exporter = InMemorySpanExporter()
    assert configure_tracing(TelemetryConfig(enabled=True), exporter=exporter) is False
    assert len(provider_shutdowns) == 1  # the partly built provider, cleaned up once
    assert tracing._state.provider is None and tracing._state.tracer is None
    # The original configuration error is what `_safely` reported.
    messages = [r.getMessage() for r in log_records]
    assert "Tracing error while trying to configure tracing (ProcessorSetupError); " \
        "continuing without it" in messages  # fmt: skip
    # Fail closed: tracing is off and the application runs normally.
    result = _run_fresh(source_repo)
    assert result.termination_reason is TerminationReason.PATCH_SUBMITTED
    assert exporter.get_finished_spans() == ()


def test_shutdown_failure_does_not_mask_the_configuration_failure(
    monkeypatch: pytest.MonkeyPatch, log_records: list[logging.LogRecord]
) -> None:
    _break_processor_setup(monkeypatch)
    shutdown_attempts: list[object] = []

    real_shutdown = sdk_trace.TracerProvider.shutdown

    def broken_shutdown(self: sdk_trace.TracerProvider) -> None:
        shutdown_attempts.append(self)
        if len(shutdown_attempts) == 1:  # only the cleanup inside configure_tracing fails;
            raise ShutdownError("shutdown failed too")  # the provider's exit hook later works
        real_shutdown(self)

    monkeypatch.setattr(sdk_trace.TracerProvider, "shutdown", broken_shutdown)
    assert configure_tracing(TelemetryConfig(enabled=True)) is False  # nothing raised
    assert len(shutdown_attempts) == 1
    assert tracing._state.provider is None and tracing._state.tracer is None
    reported = [(r.levelno, r.getMessage()) for r in log_records]
    assert reported == [
        (logging.WARNING, "Tracing error while trying to shut down a partly configured "
                          "tracer provider (ShutdownError); continuing without it"),
        (logging.WARNING, "Tracing error while trying to configure tracing "
                          "(ProcessorSetupError); continuing without it"),
    ]  # fmt: skip
    with span("patchpilot.x") as handle:
        assert handle.recording is False


def test_successful_configuration_does_not_shut_the_provider_down(
    provider_shutdowns: list[sdk_trace.TracerProvider],
) -> None:
    exporter = InMemorySpanExporter()
    try:
        assert configure_tracing(TelemetryConfig(enabled=True), exporter=exporter) is True
        assert provider_shutdowns == []
        with span("patchpilot.x"):
            pass
    finally:
        shutdown_tracing()
    assert [s.name for s in exporter.get_finished_spans()] == ["patchpilot.x"]
    assert len(provider_shutdowns) == 1  # only the normal shutdown at the end


def test_failed_context_restore_is_suppressed_and_the_application_exception_wins(
    spans: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Restoration after a failed detach is best-effort (docs/observability.md §8)."""
    real_attach = otel_context.attach
    attaches = {"n": 0}

    def attach_then_fail(ctx: Any) -> Any:
        attaches["n"] += 1
        if attaches["n"] == 1:
            return real_attach(ctx)  # activating the span works
        raise RuntimeError("restore failed")  # re-attaching the previous context fails

    def broken_detach(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("detach failed")

    token_holder = otel_context.get_current()
    monkeypatch.setattr(otel_context, "attach", attach_then_fail)
    monkeypatch.setattr(otel_context, "detach", broken_detach)
    with pytest.raises(Boom, match="application failure"), span("patchpilot.x"):
        raise Boom("application failure")
    monkeypatch.undo()
    assert attaches["n"] == 2  # restoration was attempted
    assert one(spans.get_finished_spans(), "patchpilot.x").end_time is not None
    # Clean up the context this test deliberately left behind.
    otel_context.attach(token_holder)
