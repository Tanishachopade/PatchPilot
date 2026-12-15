"""OpenTelemetry tracing for PatchPilot.

Design rules (docs/observability.md explains them in full):

* **Off by default, near-zero cost when off.** Until `configure_tracing` enables
  it, `span()` yields a shared no-op handle without touching OpenTelemetry at all.
* **Tracing can never break a run.** Every call into OpenTelemetry goes through
  `_safely`, which logs and swallows instrumentation errors. Exceptions raised by
  the *traced code* are never swallowed: they are recorded and re-raised.
* **Only safe metadata.** Callers pass identifiers, counts, durations, statuses and
  error types. Prompts, issue text, file contents, tool arguments and patch text
  are never recorded. Every string attribute is passed through the same secret
  redaction used for logs and is length-capped; exception messages are redacted
  and no stack traces are recorded.
* **Unavailable is not zero.** `None` values are dropped, so an attribute that the
  provider did not report is absent from the span rather than set to 0.

PatchPilot keeps its own `TracerProvider` instead of installing a global one, so
tests can enable and disable tracing without the OpenTelemetry API's
set-only-once global, and nothing else in the process is affected.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import Token
from dataclasses import dataclass, field

from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.sdk.resources import SERVICE_NAME, SERVICE_VERSION, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
    SpanExporter,
)
from opentelemetry.trace import Status, StatusCode

from patchpilot import __version__
from patchpilot.config import TelemetryConfig
from patchpilot.log import SecretRedactionFilter

logger = logging.getLogger(__name__)

TRACER_NAME = "patchpilot"
# Long enough for an error summary or a termination detail, short enough that a
# span can never carry a meaningful slice of a file or a prompt.
MAX_STRING_CHARS = 300
MAX_SEQUENCE_ITEMS = 20

AttributeValue = str | bool | int | float | Sequence[str]
Attributes = Mapping[str, AttributeValue | None]


@dataclass
class _State:
    provider: TracerProvider | None = None
    tracer: trace.Tracer | None = None
    redactor: SecretRedactionFilter = field(default_factory=SecretRedactionFilter)
    # Kinds of telemetry failure already reported at WARNING in this session.
    reported: set[str] = field(default_factory=set)


_state = _State()


def _report(what: str, exc: BaseException) -> None:
    """Note a telemetry failure. Never raises.

    Only the operation and the exception's type are logged: no message and no stack
    trace, because either could contain a value that was being recorded. The first
    failure of each kind is a WARNING, later ones DEBUG, so a broken exporter cannot
    flood the log.
    """
    try:
        first = what not in _state.reported
        _state.reported.add(what)
        logger.log(
            logging.WARNING if first else logging.DEBUG,
            "Tracing error while trying to %s (%s); continuing without it",
            what,
            type(exc).__name__,
        )
    except Exception:
        pass  # diagnostics must never break the traced code either


def _safely[T](what: str, fn: Callable[[], T], default: T) -> T:
    """Run a telemetry operation; on failure report it and return `default`."""
    try:
        return fn()
    except Exception as exc:  # instrumentation must never break the traced code
        _report(what, exc)
        return default


def _clean_attributes(attributes: Attributes) -> dict[str, AttributeValue]:
    """Redact and cap every value. A value that cannot be cleaned is dropped, never
    exported as it was, so a redaction failure can lose telemetry but not leak data."""
    cleaned: dict[str, AttributeValue] = {}
    for key, value in attributes.items():
        if value is None:
            continue
        try:
            cleaned[key] = _clean(value)
        except Exception as exc:
            _report("prepare a span attribute", exc)
    return cleaned


def _clean(value: AttributeValue) -> AttributeValue:
    redact = _state.redactor.redact
    if isinstance(value, str):
        return redact(value)[:MAX_STRING_CHARS]
    if isinstance(value, bool | int | float):
        return value
    return [redact(str(v))[:MAX_STRING_CHARS] for v in list(value)[:MAX_SEQUENCE_ITEMS]]


class SpanHandle:
    """What instrumented code holds while a span is open.

    All methods are safe to call when tracing is disabled (they do nothing) and
    never raise: every telemetry failure is reported by `_report` and the traced
    code carries on.
    """

    def __init__(self, span: trace.Span | None) -> None:
        self._span = span

    @property
    def recording(self) -> bool:
        return self._span is not None

    def set(self, attributes: Attributes) -> None:
        span = self._span
        if span is None:
            return
        try:
            cleaned = _clean_attributes(attributes)
            span.set_attributes(cleaned)
        except Exception as exc:
            _report("set span attributes", exc)

    def event(self, name: str, attributes: Attributes | None = None) -> None:
        span = self._span
        if span is None:
            return
        try:
            cleaned = _clean_attributes(attributes or {})
            span.add_event(name, cleaned)
        except Exception as exc:
            _report("add a span event", exc)

    def fail(self, error_type: str, description: str | None = None) -> None:
        """Mark the operation as failed (shown as an error in trace viewers)."""
        span = self._span
        if span is None:
            return
        self.set({"error.type": error_type})
        try:
            text: str | None = str(_clean(description or error_type))
        except Exception as exc:
            _report("prepare a span status", exc)
            text = None  # an error status without a description, never an uncleaned one
        _safely("set span status", lambda: span.set_status(Status(StatusCode.ERROR, text)), None)

    def record_exception(self, exc: BaseException) -> None:
        """Record an exception's type and redacted message; no stack trace."""
        if self._span is None:
            return
        try:
            type_name = type(exc).__qualname__
            # str() runs the exception's own __str__, which can itself fail.
            message = _safely("describe an exception", lambda: str(exc), None)
            self.event("exception", {"exception.type": type_name, "exception.message": message})
            self.fail(type_name, type_name if message is None else f"{type_name}: {message}")
        except Exception as error:
            _report("record an exception", error)


_NOOP = SpanHandle(None)


@contextmanager
def span(name: str, attributes: Attributes | None = None) -> Iterator[SpanHandle]:
    """Open a child span of the current span (or a new trace) for the `with` body."""
    tracer = _state.tracer
    if tracer is None:
        yield _NOOP
        return
    otel_span = _safely("start a span", lambda: tracer.start_span(name), None)
    if otel_span is None:
        yield _NOOP
        return
    previous = _safely("read the current context", otel_context.get_current, None)
    # If activation fails the body still runs and this span is still ended; spans
    # opened inside the body just do not nest under it.
    token = _safely(
        "activate a span",
        lambda: otel_context.attach(trace.set_span_in_context(otel_span)),
        None,
    )
    handle = SpanHandle(otel_span)
    if attributes:
        handle.set(attributes)  # never raises, so detach and end below always run
    try:
        yield handle
    except BaseException as exc:  # includes KeyboardInterrupt: record it, then re-raise
        if not isinstance(exc, GeneratorExit):
            handle.record_exception(exc)  # never raises: the original exception wins
        raise
    finally:
        # Nothing here can raise, so an exception from the body is never replaced.
        if token is not None and not _safely("deactivate a span", lambda: _detach(token), False):
            _restore(previous)
        _safely("end a span", otel_span.end, None)


def _detach(token: Token[otel_context.Context]) -> bool:
    otel_context.detach(token)
    return True


def _restore(previous: otel_context.Context | None) -> None:
    """After a failed detach, make the context from before the span current again, so
    later spans do not become children of this ended one."""
    if previous is not None:
        _safely("restore the previous context", lambda: otel_context.attach(previous), None)


def current_span() -> SpanHandle:
    """The innermost open PatchPilot span, or a no-op handle."""
    if _state.tracer is None:
        return _NOOP
    current = _safely("read the current span", trace.get_current_span, None)
    if current is None or not _safely("read the current span", current.is_recording, False):
        return _NOOP
    return SpanHandle(current)


def configure_tracing(
    config: TelemetryConfig,
    *,
    exporter: SpanExporter | None = None,
    secrets: Iterable[str] = (),
) -> bool:
    """Enable or disable tracing for this process. Returns True if enabled.

    `exporter` overrides the configured exporter and switches to synchronous export
    (used by tests). A failure to set tracing up is logged and leaves it disabled.
    """
    shutdown_tracing()
    _state.reported = set()
    if not config.enabled:
        return False
    redactor = _safely("prepare secret redaction", lambda: SecretRedactionFilter(secrets), None)
    if redactor is None:
        return False  # fail closed: no tracing if the known secrets cannot be redacted
    _state.redactor = redactor

    def build() -> TracerProvider:
        resource = Resource.create(
            {SERVICE_NAME: config.service_name, SERVICE_VERSION: __version__}
        )
        provider = TracerProvider(resource=resource)
        try:
            if exporter is not None:
                provider.add_span_processor(SimpleSpanProcessor(exporter))
            else:
                provider.add_span_processor(BatchSpanProcessor(_configured_exporter(config)))
        except Exception:
            # Shut the partly configured provider down, then re-raise the original
            # error for `_safely` to report. A shutdown failure is only reported, so it
            # can never replace the configuration error.
            try:
                provider.shutdown()
            except Exception as shutdown_error:
                _report("shut down a partly configured tracer provider", shutdown_error)
            raise
        return provider

    provider = _safely("configure tracing", build, None)
    if provider is None:
        return False
    tracer = _safely("create a tracer", lambda: provider.get_tracer(TRACER_NAME, __version__), None)
    if tracer is None:
        _safely("shut down a partly configured tracer provider", provider.shutdown, None)
        return False
    _state.provider = provider
    _state.tracer = tracer
    _safely(
        "log that tracing is enabled",
        lambda: logger.info(
            "Tracing enabled (exporter: %s)", "custom" if exporter else config.exporter
        ),
        None,
    )
    return True


def _configured_exporter(config: TelemetryConfig) -> SpanExporter:
    # Only "console" exists so far; OTLP export to Jaeger is added in Stage 5B.
    # stderr keeps spans out of stdout, which carries the command's own output.
    return ConsoleSpanExporter(service_name=config.service_name, out=sys.stderr)


def shutdown_tracing() -> None:
    """Flush pending spans and disable tracing. Safe to call at any time."""
    provider = _state.provider
    _state.provider = None
    _state.tracer = None
    if provider is not None:
        _safely("shut tracing down", provider.shutdown, None)


@contextmanager
def tracing_session(config: TelemetryConfig, *, secrets: Iterable[str] = ()) -> Iterator[bool]:
    """Enable tracing for the body of a CLI command and always flush it afterwards."""
    enabled = configure_tracing(config, secrets=secrets)
    try:
        yield enabled
    finally:
        shutdown_tracing()
