"""AgentDecision: one structured decision per model response."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError

from patchpilot.agent.decision import (
    MAX_RATIONALE_CHARS,
    AgentDecision,
    RejectedAction,
    ToolAction,
    decide,
)
from patchpilot.llm.types import LLMResponse, StopReason, TextBlock, ToolCallBlock, Usage
from patchpilot.tools.apply_edit import ApplyEditInput
from patchpilot.tools.list_files import ListFilesInput
from patchpilot.tools.read_file import ReadFileInput
from patchpilot.tools.registry import build_registry

REGISTRY = build_registry()


def response(*blocks: TextBlock | ToolCallBlock) -> LLMResponse:
    return LLMResponse(
        content=list(blocks),
        stop_reason=StopReason.TOOL_USE,
        raw_stop_reason="tool_use",
        usage=Usage(input_tokens=1, output_tokens=1),
        model="replay",
    )


def call(call_id: str, name: str, **arguments: Any) -> ToolCallBlock:
    return ToolCallBlock(id=call_id, name=name, arguments=arguments)


def test_multiple_valid_tool_calls_become_typed_actions_in_order() -> None:
    decision = decide(
        response(
            TextBlock(text="Look around, then read the module."),
            call("a", "list_files", path="."),
            call("b", "read_file", path="calculator.py", start_line=2),
            call("c", "apply_edit", path="x.py", old_text="", new_text="y = 1\n"),
        ),
        REGISTRY,
    )
    assert decision.rationale == "Look around, then read the module."
    assert [a.call_id for a in decision.actions] == ["a", "b", "c"]
    assert all(isinstance(a, ToolAction) for a in decision.actions)
    first, second, third = decision.actions
    assert isinstance(first, ToolAction) and isinstance(first.arguments, ListFilesInput)
    assert first.arguments.max_depth == 3  # schema defaults filled in
    assert isinstance(second, ToolAction) and isinstance(second.arguments, ReadFileInput)
    assert second.arguments.start_line == 2
    assert isinstance(third, ToolAction) and isinstance(third.arguments, ApplyEditInput)


def test_valid_and_rejected_actions_can_be_mixed() -> None:
    decision = decide(
        response(
            call("ok", "list_files"),
            call("unknown", "run_shell", command="rm -rf /"),
            call("bad", "read_file", path=42),
            call("extra", "read_file", path="a.py", mode="raw"),
            call("missing", "apply_edit", path="a.py", old_text="x"),
        ),
        REGISTRY,
    )
    kinds = [type(a).__name__ for a in decision.actions]
    assert kinds == [
        "ToolAction",
        "RejectedAction",
        "RejectedAction",
        "RejectedAction",
        "RejectedAction",
    ]
    rejected = [a for a in decision.actions if isinstance(a, RejectedAction)]
    assert [a.code for a in rejected] == [
        "unknown_tool",
        "invalid_arguments",
        "invalid_arguments",
        "invalid_arguments",
    ]
    assert rejected[0].raw_arguments == {"command": "rm -rf /"}
    assert "Available tools" in rejected[0].message


def test_rejected_action_produces_an_error_result_for_its_call() -> None:
    decision = decide(response(call("z9", "bash", cmd="ls")), REGISTRY)
    action = decision.actions[0]
    assert isinstance(action, RejectedAction)
    block = action.to_result_block()
    assert block.tool_call_id == "z9"
    assert block.is_error is True
    assert json.loads(block.content)["error"] == "unknown_tool"


def test_rejection_message_does_not_echo_argument_values() -> None:
    secret = "SECRET-" + "x" * 40
    decision = decide(response(call("s", "read_file", path="a.py", junk=secret)), REGISTRY)
    action = decision.actions[0]
    assert isinstance(action, RejectedAction)
    assert secret not in action.message


def test_disabled_tool_is_rejected_as_unknown() -> None:
    without_search = build_registry(["list_files", "read_file"])
    decision = decide(response(call("s", "search_code", pattern="x")), without_search)
    action = decision.actions[0]
    assert isinstance(action, RejectedAction)
    assert action.code == "unknown_tool"


def test_text_only_response_has_no_actions() -> None:
    decision = decide(response(TextBlock(text="I think it is fixed.")), REGISTRY)
    assert decision.has_actions is False
    assert decision.rationale == "I think it is fixed."


def test_tool_calls_without_text_have_empty_rationale() -> None:
    decision = decide(response(call("a", "list_files")), REGISTRY)
    assert decision.rationale == ""
    assert decision.has_actions is True


def test_rationale_is_capped() -> None:
    decision = decide(response(TextBlock(text="x" * 5000), call("a", "list_files")), REGISTRY)
    assert len(decision.rationale) == MAX_RATIONALE_CHARS


def test_decision_is_strict_and_immutable() -> None:
    decision = decide(response(call("a", "list_files")), REGISTRY)
    with pytest.raises(ValidationError):
        decision.rationale = "changed"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        AgentDecision.model_validate({"rationale": "", "actions": [], "extra": 1})


def test_decision_serializes_concrete_tool_arguments() -> None:
    decision = decide(response(call("a", "read_file", path="calculator.py")), REGISTRY)
    data = json.loads(decision.model_dump_json())
    assert data["actions"][0]["kind"] == "tool_action"
    assert data["actions"][0]["arguments"] == {
        "path": "calculator.py",
        "start_line": 1,
        "end_line": None,
    }


def test_registry_bind_refuses_mismatched_arguments() -> None:
    with pytest.raises(ValueError, match="not validated"):
        REGISTRY.bind("a", "apply_edit", ListFilesInput())
    with pytest.raises(ValueError, match="not validated"):
        REGISTRY.bind("a", "run_shell", ListFilesInput())
    assert REGISTRY.bind("a", "list_files", ListFilesInput()).tool.name == "list_files"
