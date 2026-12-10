"""The structured decision the model makes in one response.

Each model response is turned into exactly one `AgentDecision`:

- `rationale`: the model's visible text for this step (it may be empty; models
  often call tools without commenting). Only visible text is stored, never
  hidden reasoning.
- `actions`: every tool call in the response, in order. A response may request
  several tools at once (the Anthropic API allows it and requires a result for
  each), so this is a list.

Every action is validated against its own tool's strict input schema through
the registry. An action is either a `ToolAction` (valid: typed, checked
arguments) or a `RejectedAction` (unknown tool or malformed arguments, with the
reason). Rejected actions are kept, not dropped, so the loop can return an
error result for each one and the model can correct itself. Building a
decision has no side effects: nothing is executed here.
"""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SerializeAsAny

from patchpilot.llm.types import LLMResponse, ToolResultBlock
from patchpilot.tools.base import ToolInput
from patchpilot.tools.registry import InvalidCall, ToolRegistry

MAX_RATIONALE_CHARS = 2000


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ToolAction(_Model):
    """A requested tool call whose name and arguments passed validation."""

    kind: Literal["tool_action"] = "tool_action"
    call_id: str
    tool: str
    # SerializeAsAny: serialise the concrete tool input (e.g. ReadFileInput),
    # not just the empty base class.
    arguments: SerializeAsAny[ToolInput]


class RejectedAction(_Model):
    """A requested tool call that failed validation. It is never executed."""

    kind: Literal["rejected"] = "rejected"
    call_id: str
    tool: str
    raw_arguments: dict[str, Any]
    code: Literal["unknown_tool", "invalid_arguments"]
    message: str

    def to_result_block(self) -> ToolResultBlock:
        body = {"error": self.code, "message": self.message}
        return ToolResultBlock(tool_call_id=self.call_id, content=json.dumps(body), is_error=True)


DecisionAction = Annotated[ToolAction | RejectedAction, Field(discriminator="kind")]


class AgentDecision(_Model):
    rationale: str = Field(max_length=MAX_RATIONALE_CHARS)
    actions: list[DecisionAction]

    @property
    def has_actions(self) -> bool:
        return bool(self.actions)


def decide(response: LLMResponse, registry: ToolRegistry) -> AgentDecision:
    """Turn a model response into a validated `AgentDecision`."""
    actions: list[ToolAction | RejectedAction] = []
    for call in response.tool_calls:
        checked = registry.validate(call)
        if isinstance(checked, InvalidCall):
            actions.append(
                RejectedAction(
                    call_id=call.id,
                    tool=call.name,
                    raw_arguments=dict(call.arguments),
                    code=checked.code,
                    message=checked.message,
                )
            )
        else:
            actions.append(ToolAction(call_id=call.id, tool=call.name, arguments=checked.arguments))
    return AgentDecision(rationale=response.text[:MAX_RATIONALE_CHARS], actions=actions)
