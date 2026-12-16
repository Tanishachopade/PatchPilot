"""Progress events an `AgentRunner` reports while it runs, for live progress views.

An event carries structure only: step numbers, registered tool names, statuses,
error codes and test-result summaries. It never carries the model's text, tool
arguments, file contents or patches, so the events can be shown and stored more
freely than the full run record.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

from patchpilot.agent.result import TestSummary
from patchpilot.domain import TerminationReason

ProgressKind = Literal["run_started", "step_started", "tool_finished", "run_finished"]
ToolStatus = Literal["ok", "error", "invalid", "refused"]


class ProgressEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: ProgressKind
    step: int | None = None
    # A registered tool name, or "unknown" when the model asked for anything else.
    tool: str | None = None
    status: ToolStatus | None = None
    error_code: str | None = None
    test_summary: TestSummary | None = None
    termination_reason: TerminationReason | None = None


class AgentCancelled(Exception):
    """Raised by the runner when its cancel check asks it to stop. No result is produced:
    a cancelled run is not a run that ended for one of the recorded termination reasons."""

    def __init__(self, steps: int) -> None:
        super().__init__(f"Agent run cancelled after {steps} step(s)")
        self.steps = steps
