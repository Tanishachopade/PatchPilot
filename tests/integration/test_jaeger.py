"""Real Jaeger: traces exported over OTLP/HTTP arrive, keep their hierarchy and can
be found with the dashboard's trace links.

Opt-in: skipped unless a Jaeger is reachable (start it with
`docker compose -f docker/observability.compose.yaml up -d --wait`). With
PATCHPILOT_REQUIRE_JAEGER=1 (the CI Jaeger job) the tests fail instead of skipping.
The URLs default to the Compose file's localhost ports and can be overridden with
PATCHPILOT_JAEGER_URL and PATCHPILOT_OTLP_ENDPOINT.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from patchpilot.agent.result import AgentResult
from patchpilot.config import TelemetryConfig
from patchpilot.dashboard.links import RunKind, trace_search_url
from patchpilot.evaluation.experiment import EvaluationRunner
from patchpilot.evaluation.store import ResultStore
from patchpilot.observability.tracing import configure_tracing, shutdown_tracing
from patchpilot.sandbox import docker_runner as dr
from patchpilot.sandbox.workspace import Workspace
from tests.eval_helpers import local_runner_factory
from tests.helpers import FakeTestRunner, fake_result, make_context
from tests.unit.test_eval_experiment import Providers, _config
from tests.unit.test_tracing_agent import ISSUE_SECRET_PHRASE, _successful_run

pytestmark = [pytest.mark.jaeger, pytest.mark.usefixtures("loopback_network")]

JAEGER_URL = os.environ.get("PATCHPILOT_JAEGER_URL", "http://127.0.0.1:16686")
OTLP_ENDPOINT = os.environ.get("PATCHPILOT_OTLP_ENDPOINT", "http://127.0.0.1:4318/v1/traces")
# A unique service name per test session, so traces from earlier runs never match.
SERVICE = f"patchpilot-test-{os.getpid()}-{int(time.time())}"


def _get(url: str) -> Any:
    with urllib.request.urlopen(url, timeout=5) as response:  # loopback only
        return json.load(response)


@pytest.fixture(scope="module")
def jaeger() -> str:
    try:
        _get(f"{JAEGER_URL}/api/services")
    except (OSError, urllib.error.URLError, ValueError) as exc:
        reason = f"Jaeger not reachable at {JAEGER_URL} ({type(exc).__name__})"
        if os.environ.get("PATCHPILOT_REQUIRE_JAEGER") == "1":
            pytest.fail(f"PATCHPILOT_REQUIRE_JAEGER=1 but {reason}")
        pytest.skip(reason)
    return JAEGER_URL


@pytest.fixture(autouse=True)
def _real_loopback(jaeger: str, loopback_network: None) -> None:
    """The module-scoped probe ran before the per-test network guard; nothing else."""


def _traced(fn: Callable[[], Any]) -> Any:
    config = TelemetryConfig(
        enabled=True, exporter="otlp", otlp_endpoint=OTLP_ENDPOINT, service_name=SERVICE
    )
    assert configure_tracing(config)
    try:
        return fn()
    finally:
        assert shutdown_tracing(), "spans were not flushed to Jaeger"


def _find(link: str) -> list[dict[str, Any]]:
    """Query Jaeger's API with exactly the parameters of a dashboard UI link."""
    query = {k: v[0] for k, v in parse_qs(urlsplit(link).query).items()}
    url = f"{JAEGER_URL}/api/traces?{urlencode(query)}"
    for _ in range(40):  # Jaeger indexes asynchronously; allow a few seconds
        traces: list[dict[str, Any]] = _get(url)["data"]
        if traces:
            return traces
        time.sleep(0.25)
    return []


def _tags(span: dict[str, Any]) -> dict[str, Any]:
    return {t["key"]: t["value"] for t in span["tags"]}


def test_agent_run_trace_reaches_jaeger_and_its_link_finds_it(source_repo: Path) -> None:
    def run() -> AgentResult:
        ws = Workspace.create(source_repo)
        try:
            runner = FakeTestRunner(default=fake_result(dr.TestStatus.PASSED))
            return _successful_run(make_context(ws, runner))
        finally:
            ws.cleanup()

    started = datetime.now(UTC)
    result: AgentResult = _traced(run)
    link = trace_search_url(
        JAEGER_URL, RunKind.AGENT, result.run_id, SERVICE, started, datetime.now(UTC)
    )
    assert link is not None
    traces = _find(link)
    assert len(traces) == 1, "the link must find exactly this run's trace"
    spans = traces[0]["spans"]
    by_id = {s["spanID"]: s for s in spans}
    roots = [s for s in spans if not s["references"]]
    assert [r["operationName"] for r in roots] == ["patchpilot.agent.run"]
    assert _tags(roots[0])["patchpilot.run_id"] == result.run_id
    for s in spans:
        for ref in s["references"]:
            assert ref["refType"] == "CHILD_OF" and ref["spanID"] in by_id
    names = {s["operationName"] for s in spans}
    assert {"patchpilot.agent.step", "patchpilot.llm.request", "patchpilot.tool.execute",
            "patchpilot.patch.submit"} <= names  # fmt: skip
    dumped = json.dumps(traces)
    for fragment in (ISSUE_SECRET_PHRASE, "def add", "return a + b", "calculator.py"):
        assert fragment not in dumped, fragment
    assert result.termination_detail not in dumped


def test_evaluation_run_traces_are_found_by_their_stored_run_ids(tmp_path: Path) -> None:
    store = ResultStore(tmp_path / "results.sqlite3")
    config = _config(tasks=["syn-intervals-merge-003"], split=None)
    runner = EvaluationRunner(
        config,
        store,
        provider_factory=Providers(),
        runner_factory=local_runner_factory,
        now=lambda: datetime.now(UTC),
    )
    experiment_id: str = _traced(runner.run)
    rows = store.run_rows(experiment_id)
    assert len(rows) == 2  # baseline and agent
    for row in rows:
        link = trace_search_url(
            JAEGER_URL,
            RunKind.EVAL,
            row["run_id"],
            SERVICE,
            datetime.fromisoformat(row["started_at"]),
            datetime.fromisoformat(row["finished_at"]),
        )
        assert link is not None
        traces = _find(link)
        assert len(traces) == 1
        # Each eval run's span lives inside the experiment's trace.
        matching = [
            s for s in traces[0]["spans"] if _tags(s).get("patchpilot.eval.run_id") == row["run_id"]
        ]
        assert [s["operationName"] for s in matching] == ["patchpilot.eval.run"]
        assert _tags(matching[0])["patchpilot.eval.system"] == row["system"]
        assert "hidden_tests" not in json.dumps(traces)


def test_a_link_for_another_run_id_finds_nothing(jaeger: str) -> None:
    link = trace_search_url(JAEGER_URL, RunKind.AGENT, "0" * 32, SERVICE)
    assert link is not None
    query = {k: v[0] for k, v in parse_qs(urlsplit(link).query).items()}
    assert _get(f"{JAEGER_URL}/api/traces?{urlencode(query)}")["data"] == []
