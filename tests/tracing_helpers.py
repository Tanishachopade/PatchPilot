"""Helpers for inspecting spans captured by the `spans` fixture."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from opentelemetry.sdk.trace import ReadableSpan


def named(spans: Sequence[ReadableSpan], name: str) -> list[ReadableSpan]:
    return [s for s in spans if s.name == name]


def one(spans: Sequence[ReadableSpan], name: str) -> ReadableSpan:
    found = named(spans, name)
    assert len(found) == 1, f"expected one {name!r} span, found {len(found)}"
    return found[0]


def attrs(span: ReadableSpan) -> dict[str, Any]:
    return dict(span.attributes or {})


def parent_of(spans: Sequence[ReadableSpan], child: ReadableSpan) -> ReadableSpan | None:
    if child.parent is None:
        return None
    return next(s for s in spans if s.context.span_id == child.parent.span_id)


def children(spans: Sequence[ReadableSpan], parent: ReadableSpan) -> list[ReadableSpan]:
    return [s for s in spans if s.parent is not None and s.parent.span_id == parent.context.span_id]


def event_names(span: ReadableSpan) -> list[str]:
    return [e.name for e in span.events]


def everything_recorded(spans: Sequence[ReadableSpan]) -> str:
    """All names, attributes, events and statuses, as one string to search for leaks."""
    parts: list[Any] = []
    for s in spans:
        parts.append([s.name, attrs(s), s.status.description])
        parts.extend([e.name, dict(e.attributes or {})] for e in s.events)
    return json.dumps(parts, default=str)
