"""Tool registry: only the six approved tools, safe handling of bad calls."""

from __future__ import annotations

import json
from typing import Any, ClassVar

import pytest

from patchpilot.llm.types import ToolCallBlock
from patchpilot.sandbox.workspace import Workspace
from patchpilot.tools.base import Tool, ToolContext, ToolInput, ToolOutput
from patchpilot.tools.list_files import ListFilesTool
from patchpilot.tools.registry import (
    APPROVED_TOOL_NAMES,
    MAX_RESULT_CHARS,
    InvalidCall,
    ToolExecution,
    ToolRegistry,
    ValidatedCall,
    build_registry,
)
from tests.helpers import make_context

EXPECTED = ["list_files", "read_file", "search_code", "run_tests", "apply_edit", "submit_patch"]


def test_exactly_the_six_approved_tools_are_registered() -> None:
    assert list(APPROVED_TOOL_NAMES) == EXPECTED
    assert build_registry().names == EXPECTED


def test_specs_have_strict_object_schemas() -> None:
    for spec in build_registry().specs():
        assert spec.description
        assert spec.input_schema["type"] == "object"
        assert spec.input_schema["additionalProperties"] is False


class _ShellInput(ToolInput):
    command: str


class _ShellOutput(ToolOutput):
    output: str


class _ShellTool(Tool[_ShellInput, _ShellOutput]):
    name: ClassVar[str] = "run_shell"
    description: ClassVar[str] = "not allowed"
    input_model = _ShellInput

    def run(self, args: _ShellInput, ctx: ToolContext) -> _ShellOutput:
        raise AssertionError("must never run")


def test_registry_refuses_unapproved_and_duplicate_tools() -> None:
    with pytest.raises(ValueError, match="not an approved"):
        ToolRegistry([_ShellTool()])
    with pytest.raises(ValueError, match="twice"):
        ToolRegistry([ListFilesTool(), ListFilesTool()])


def test_subset_registry_for_ablations_always_keeps_submit_patch() -> None:
    assert build_registry(["read_file"]).names == ["read_file", "submit_patch"]
    without_search = build_registry([n for n in EXPECTED if n != "search_code"])
    assert "search_code" not in without_search.names
    with pytest.raises(ValueError, match="Unknown tools"):
        build_registry(["run_shell"])


def test_unknown_tool_is_an_invalid_call_with_error_result() -> None:
    result = build_registry().validate(ToolCallBlock(id="x", name="bash", arguments={"cmd": "ls"}))
    assert isinstance(result, InvalidCall)
    assert result.code == "unknown_tool"
    block = result.to_result_block()
    assert block.is_error is True
    assert block.tool_call_id == "x"
    body = json.loads(block.content)
    assert body["error"] == "unknown_tool"
    assert "list_files" in body["message"]


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("read_file", {}),
        ("read_file", {"path": 42}),
        ("read_file", {"path": "a.py", "extra": 1}),
        ("list_files", {"max_depth": "deep"}),
        ("apply_edit", {"path": "a.py", "old_text": "x"}),
    ],
)
def test_malformed_arguments_are_invalid_calls(name: str, arguments: dict[str, Any]) -> None:
    result = build_registry().validate(ToolCallBlock(id="x", name=name, arguments=arguments))
    assert isinstance(result, InvalidCall)
    assert result.code == "invalid_arguments"
    assert result.message.startswith("Invalid arguments:")


def test_validation_message_does_not_echo_argument_values() -> None:
    secret = "SECRET-VALUE-" + "x" * 50
    result = build_registry().validate(
        ToolCallBlock(id="x", name="read_file", arguments={"path": "a", "bogus": secret})
    )
    assert isinstance(result, InvalidCall)
    assert secret not in result.message


def test_valid_call_executes_and_serializes(workspace: Workspace) -> None:
    registry = build_registry()
    checked = registry.validate(ToolCallBlock(id="c", name="list_files", arguments={}))
    assert isinstance(checked, ValidatedCall)
    execution = registry.execute(checked, make_context(workspace))
    assert execution.status == "ok"
    block = execution.to_result_block()
    assert block.is_error is False
    assert "calculator.py" in json.loads(block.content)["entries"]


def test_large_results_are_truncated() -> None:
    execution = ToolExecution(
        call_id="c",
        tool="read_file",
        status="ok",
        output={"content": "x" * (MAX_RESULT_CHARS * 2)},
        duration_s=0.0,
    )
    content = execution.to_result_block().content
    assert len(content) < MAX_RESULT_CHARS + 100
    assert content.endswith("[... result truncated ...]")


def test_unexpected_tool_exception_propagates(workspace: Workspace) -> None:
    class Boom(ListFilesTool):
        def run(self, args: Any, ctx: ToolContext) -> Any:
            raise RuntimeError("bug")

    registry = ToolRegistry([Boom()])
    checked = registry.validate(ToolCallBlock(id="c", name="list_files", arguments={}))
    assert isinstance(checked, ValidatedCall)
    with pytest.raises(RuntimeError, match="bug"):
        registry.execute(checked, make_context(workspace))
