"""One agent run on an existing working copy, shared by the CLI and the web worker.

This is the part of `patchpilot agent run` that does not print anything: build the
tool context, build the runner, run it. Creating the provider, the test runner and
the working copy, cleaning up and saving the result stay with the caller, because the
CLI and the worker report those steps differently. The test runner is passed in (in
production always `DockerTestRunner(cfg.sandbox)`) so tests can replace Docker.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from patchpilot.agent.loop import AgentRunner, CancelCheck, ProgressObserver
from patchpilot.agent.result import AgentResult, AgentTask
from patchpilot.config import PatchPilotConfig
from patchpilot.llm.base import LLMProvider
from patchpilot.llm.pricing import PriceTable, load_price_table
from patchpilot.sandbox.docker_runner import TestRunner
from patchpilot.sandbox.workspace import Workspace
from patchpilot.tools.base import ToolContext
from patchpilot.tools.registry import build_registry


def price_table_or_empty(path: Path) -> PriceTable:
    """The price table at PATH, or an empty one (costs then stay unknown, never guessed)."""
    return load_price_table(path) if path.exists() else PriceTable()


def run_agent(
    cfg: PatchPilotConfig,
    provider: LLMProvider,
    task: AgentTask,
    workspace: Workspace,
    *,
    test_runner: TestRunner,
    price_table: PriceTable,
    observer: ProgressObserver | None = None,
    should_cancel: CancelCheck | None = None,
) -> AgentResult:
    """Run the agent on WORKSPACE with the six registered tools and the configured limits.

    Raises `AgentCancelled` if SHOULD_CANCEL returns True between steps or tool calls.
    """
    ctx = ToolContext(
        workspace=workspace,
        test_runner=test_runner,
        rg_binary=shutil.which("rg"),
    )
    runner = AgentRunner(
        provider,
        build_registry(),
        cfg.agent,
        price_table=price_table,
        observer=observer,
        should_cancel=should_cancel,
    )
    return runner.run(task, ctx)
