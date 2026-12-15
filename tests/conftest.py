"""Test-wide safety guards.

Every test runs with outbound network blocked and ANTHROPIC_API_KEY removed, so
the suite proves it needs neither a paid API call nor a credential.
"""

from __future__ import annotations

import shutil
import socket
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

# Fixture repositories contain their own (deliberately failing) tests. They are
# data for the agent, never part of PatchPilot's own test suite.
collect_ignore_glob = ["fixtures/*"]


class NetworkAccessError(RuntimeError):
    pass


def _blocked(*_args: Any, **_kwargs: Any) -> Any:
    raise NetworkAccessError("Network access attempted during tests")


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)


@pytest.fixture(autouse=True)
def _no_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)


@pytest.fixture
def source_repo(tmp_path: Path) -> Path:
    """A fresh copy of the synthetic sample repository, outside the workspace."""
    repo = tmp_path / "source"
    shutil.copytree(Path(__file__).parent / "fixtures" / "sample_repo", repo)
    return repo


@pytest.fixture
def workspace(source_repo: Path) -> Iterator[Any]:
    from patchpilot.sandbox.workspace import Workspace

    ws = Workspace.create(source_repo)
    yield ws
    ws.cleanup()


@pytest.fixture
def spans() -> Iterator[Any]:
    """Enable tracing into an in-memory exporter for one test, then disable it."""
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from patchpilot.config import TelemetryConfig
    from patchpilot.observability.tracing import configure_tracing, shutdown_tracing

    exporter = InMemorySpanExporter()
    assert configure_tracing(TelemetryConfig(enabled=True), exporter=exporter)
    yield exporter
    shutdown_tracing()
