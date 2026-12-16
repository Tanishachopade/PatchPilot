"""Test-wide safety guards.

Every test runs with outbound network blocked and ANTHROPIC_API_KEY and
OPENROUTER_API_KEY removed, so the suite proves it needs neither a real model call
nor a credential. The only exception is the opt-in `openrouter` test, which keeps
OPENROUTER_API_KEY and asks for the `real_network` fixture explicitly.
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


_REAL_CONNECT = socket.socket.connect
_REAL_CONNECT_EX = socket.socket.connect_ex
_REAL_CREATE_CONNECTION = socket.create_connection
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def _loopback_connect(sock: socket.socket, address: Any) -> Any:
    host = address[0] if isinstance(address, tuple) else None
    if host not in _LOOPBACK:
        raise NetworkAccessError(f"Only loopback connections are allowed, not {host!r}")
    return _REAL_CONNECT(sock, address)


def _loopback_create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
    if address[0] not in _LOOPBACK:
        raise NetworkAccessError(f"Only loopback connections are allowed, not {address[0]!r}")
    return _REAL_CREATE_CONNECTION(address, *args, **kwargs)


@pytest.fixture
def loopback_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Allow connections to 127.0.0.1 only (for in-process fake servers). Everything
    else stays blocked, and proxies are bypassed so loopback traffic stays local."""
    monkeypatch.setattr(socket.socket, "connect", _loopback_connect)
    monkeypatch.setattr(socket, "create_connection", _loopback_create_connection)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")


@pytest.fixture
def real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo the network block. Only for opt-in tests that call a real service."""
    monkeypatch.setattr(socket.socket, "connect", _REAL_CONNECT)
    monkeypatch.setattr(socket.socket, "connect_ex", _REAL_CONNECT_EX)
    monkeypatch.setattr(socket, "create_connection", _REAL_CREATE_CONNECTION)


@pytest.fixture(autouse=True)
def _no_api_key(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    if request.node.get_closest_marker("openrouter") is None:
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)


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
