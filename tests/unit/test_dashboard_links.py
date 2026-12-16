"""Jaeger trace links: correct, and safely encoded whatever the input."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

from patchpilot.dashboard.links import (
    WINDOW_MARGIN,
    RunKind,
    normalise_base_url,
    parse_timestamp,
    trace_search_params,
    trace_search_url,
)

RUN = "0123456789abcdef0123456789abcdef"
START = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
END = START + timedelta(seconds=42)


def _query(url: str) -> dict[str, str]:
    values = parse_qs(urlsplit(url).query, strict_parsing=True)
    assert all(len(v) == 1 for v in values.values())  # no duplicated parameters
    return {k: v[0] for k, v in values.items()}


@pytest.mark.parametrize("kind", list(RunKind))
def test_link_searches_for_exactly_this_run(kind: RunKind) -> None:
    url = trace_search_url("http://localhost:16686", kind, RUN, "patchpilot", START, END)
    assert url is not None
    assert url.startswith("http://localhost:16686/search?")
    query = _query(url)
    assert query["service"] == "patchpilot"
    assert json.loads(query["tags"]) == {kind.value: RUN}
    assert query["lookback"] == "custom"
    micros = int((START - WINDOW_MARGIN).timestamp() * 1_000_000)
    assert int(query["start"]) == micros
    assert int(query["end"]) == int((END + WINDOW_MARGIN).timestamp() * 1_000_000)


def test_the_two_kinds_use_the_tags_the_spans_carry() -> None:
    assert RunKind.AGENT.value == "patchpilot.run_id"  # patchpilot.agent.run
    assert RunKind.EVAL.value == "patchpilot.eval.run_id"  # patchpilot.eval.run


def test_special_characters_are_percent_encoded() -> None:
    url = trace_search_url("http://localhost:16686", RunKind.AGENT, RUN, "patchpilot")
    assert url is not None
    query_string = urlsplit(url).query
    for raw in ('"', "{", "}", " ", "<", ">"):
        assert raw not in query_string


def test_without_times_a_fixed_lookback_is_used() -> None:
    params = trace_search_params(RunKind.AGENT, RUN, "patchpilot")
    assert params is not None
    assert params["lookback"] == "7d" and "start" not in params
    naive = datetime(2026, 3, 1, 12, 0)  # no timezone: cannot be placed in time
    params = trace_search_params(RunKind.AGENT, RUN, "patchpilot", naive, naive)
    assert params is not None and params["lookback"] == "7d"


def test_end_before_start_still_gives_a_valid_window() -> None:
    params = trace_search_params(RunKind.EVAL, RUN, "patchpilot", END, START)
    assert params is not None
    assert int(params["start"]) < int(params["end"])


@pytest.mark.parametrize(
    "run_id",
    ["", "0123", RUN.upper(), RUN + "0", RUN[:-1] + "g", f'{RUN[:-1]}"', "../" + RUN[3:],
     RUN[:16] + "&x=1" + RUN[20:]],
)  # fmt: skip
def test_invalid_run_ids_give_no_link(run_id: str) -> None:
    assert trace_search_url("http://localhost:16686", RunKind.AGENT, run_id, "patchpilot") is None


@pytest.mark.parametrize("service", ["", "a b", "x&tags=1", "x/y", "<svc>", "-x"])
def test_invalid_services_give_no_link(service: str) -> None:
    assert trace_search_url("http://localhost:16686", RunKind.AGENT, RUN, service) is None


@pytest.mark.parametrize(
    "base",
    ["javascript:alert(1)", "file:///etc/passwd", "data:text/html,x", "localhost:16686",
     "http://user:pw@localhost:16686", "http://localhost:16686/?x=1", "http://localhost:16686#f",
     "http://", "http://localhost:99999", ""],
)  # fmt: skip
def test_unsafe_base_urls_give_no_link(base: str) -> None:
    assert normalise_base_url(base) is None
    assert trace_search_url(base, RunKind.AGENT, RUN, "patchpilot") is None


@pytest.mark.parametrize(
    ("base", "expected"),
    [("http://localhost:16686", "http://localhost:16686"),
     ("http://localhost:16686/", "http://localhost:16686"),
     ("https://jaeger.example/ui/", "https://jaeger.example/ui"),
     (" http://127.0.0.1:16686 ", "http://127.0.0.1:16686")],
)  # fmt: skip
def test_base_urls_are_normalised(base: str, expected: str) -> None:
    assert normalise_base_url(base) == expected
    url = trace_search_url(base, RunKind.AGENT, RUN, "patchpilot")
    assert url is not None and url.startswith(f"{expected}/search?")


@pytest.mark.parametrize(
    ("value", "expected"),
    [("2026-03-01T12:00:00+00:00", START), ("2026-03-01T12:00:00", None), ("nonsense", None),
     ("", None), (None, None)],
)  # fmt: skip
def test_parse_timestamp(value: str | None, expected: datetime | None) -> None:
    assert parse_timestamp(value) == expected
