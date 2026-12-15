"""The central tool registry: the only way the agent can act.

Validation and execution are separate steps. `validate()` turns a raw model
tool call into either a typed, checked call or a structured rejection; only a
validated call can be passed to `execute()`. Nothing outside the six approved
tools can be registered.
"""

from __future__ import annotations

import json
import time
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from patchpilot.llm.types import ToolCallBlock, ToolResultBlock, ToolSpec
from patchpilot.observability.tracing import span
from patchpilot.tools.apply_edit import ApplyEditTool
from patchpilot.tools.base import Tool, ToolContext, ToolError, ToolInput
from patchpilot.tools.list_files import ListFilesTool
from patchpilot.tools.read_file import ReadFileTool
from patchpilot.tools.run_tests import RunTestsTool
from patchpilot.tools.search_code import SearchCodeTool
from patchpilot.tools.submit_patch import SubmitPatchTool

APPROVED_TOOL_NAMES = (
    "list_files",
    "read_file",
    "search_code",
    "run_tests",
    "apply_edit",
    "submit_patch",
)
MAX_RESULT_CHARS = 20_000


@dataclass(frozen=True)
class ValidatedCall:
    call_id: str
    tool: Tool[Any, Any]
    arguments: ToolInput


@dataclass(frozen=True)
class InvalidCall:
    call_id: str
    name: str
    code: Literal["unknown_tool", "invalid_arguments"]
    message: str

    def to_result_block(self) -> ToolResultBlock:
        body = {"error": self.code, "message": self.message}
        return ToolResultBlock(tool_call_id=self.call_id, content=json.dumps(body), is_error=True)


class ToolExecution(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    call_id: str
    tool: str
    status: Literal["ok", "error"]
    output: dict[str, Any] | None = None
    error_code: str | None = None
    error_message: str | None = None
    fatal: bool = False
    duration_s: float

    def to_result_block(self) -> ToolResultBlock:
        if self.status == "ok":
            body: dict[str, Any] = self.output or {}
        else:
            body = {"error": self.error_code, "message": self.error_message}
        content = json.dumps(body, ensure_ascii=False)
        if len(content) > MAX_RESULT_CHARS:
            content = content[:MAX_RESULT_CHARS] + " [... result truncated ...]"
        return ToolResultBlock(
            tool_call_id=self.call_id, content=content, is_error=self.status == "error"
        )


class ToolRegistry:
    def __init__(self, tools: Sequence[Tool[Any, Any]]) -> None:
        self._tools: dict[str, Tool[Any, Any]] = {}
        for tool in tools:
            if tool.name not in APPROVED_TOOL_NAMES:
                raise ValueError(f"Tool '{tool.name}' is not an approved PatchPilot tool")
            if tool.name in self._tools:
                raise ValueError(f"Tool '{tool.name}' registered twice")
            self._tools[tool.name] = tool

    @property
    def names(self) -> list[str]:
        return list(self._tools)

    def specs(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name=tool.name,
                description=tool.description,
                input_schema=tool.input_model.model_json_schema(),
            )
            for tool in self._tools.values()
        ]

    def validate(self, call: ToolCallBlock) -> ValidatedCall | InvalidCall:
        tool = self._tools.get(call.name)
        if tool is None:
            return InvalidCall(
                call.id, call.name, "unknown_tool",
                f"Unknown tool '{call.name}'. Available tools: {', '.join(self._tools)}",
            )  # fmt: skip
        try:
            arguments = tool.input_model.model_validate(call.arguments)
        except ValidationError as exc:
            return InvalidCall(call.id, call.name, "invalid_arguments", _summarize(exc))
        return ValidatedCall(call.id, tool, arguments)

    def bind(self, call_id: str, name: str, arguments: ToolInput) -> ValidatedCall:
        """Re-attach already-validated arguments to their registered tool.

        Refuses (ValueError) an unregistered tool or arguments of the wrong input
        model, so arguments validated for one tool can never run another.
        """
        tool = self._tools.get(name)
        if tool is None or type(arguments) is not tool.input_model:
            raise ValueError(f"Arguments were not validated for registered tool '{name}'")
        return ValidatedCall(call_id, tool, arguments)

    def execute(self, call: ValidatedCall, ctx: ToolContext) -> ToolExecution:
        """Run a validated call. Expected failures (`ToolError`) become structured
        results; any other exception is a PatchPilot bug and propagates."""
        # The span records the tool name, call id and outcome; never the arguments
        # or the output, which can contain repository content.
        with span(
            "patchpilot.tool.execute",
            {"patchpilot.tool.name": call.tool.name, "patchpilot.tool.call_id": call.call_id},
        ) as tool_span:
            execution = self._execute(call, ctx)
            tool_span.set(
                {
                    "patchpilot.tool.status": execution.status,
                    "patchpilot.tool.duration_s": execution.duration_s,
                }
            )
            if execution.status == "error":
                tool_span.set({"patchpilot.tool.fatal": execution.fatal})
                tool_span.fail(execution.error_code or "tool_error", execution.error_message)
            return execution

    @staticmethod
    def _execute(call: ValidatedCall, ctx: ToolContext) -> ToolExecution:
        started = time.monotonic()
        try:
            output = call.tool.run(call.arguments, ctx)
        except ToolError as exc:
            return ToolExecution(
                call_id=call.call_id, tool=call.tool.name, status="error",
                error_code=exc.code.value, error_message=exc.message, fatal=exc.fatal,
                duration_s=round(time.monotonic() - started, 4),
            )  # fmt: skip
        return ToolExecution(
            call_id=call.call_id, tool=call.tool.name, status="ok",
            output=output.model_dump(mode="json"),
            duration_s=round(time.monotonic() - started, 4),
        )  # fmt: skip


def _summarize(exc: ValidationError) -> str:
    # include_input=False: never echo (possibly huge) argument values back.
    parts = []
    for error in exc.errors(include_url=False, include_input=False)[:10]:
        location = ".".join(str(p) for p in error["loc"]) or "(arguments)"
        parts.append(f"{location}: {error['msg']}")
    return "Invalid arguments: " + "; ".join(parts)


def build_registry(enabled: Collection[str] | None = None) -> ToolRegistry:
    """All six tools, or an approved subset (for ablations such as 'search disabled').
    `submit_patch` is always included so a run can always finish."""
    tools: list[Tool[Any, Any]] = [
        ListFilesTool(), ReadFileTool(), SearchCodeTool(),
        RunTestsTool(), ApplyEditTool(), SubmitPatchTool(),
    ]  # fmt: skip
    if enabled is None:
        return ToolRegistry(tools)
    unknown = set(enabled) - set(APPROVED_TOOL_NAMES)
    if unknown:
        raise ValueError(f"Unknown tools requested: {sorted(unknown)}")
    wanted = set(enabled) | {"submit_patch"}
    return ToolRegistry([t for t in tools if t.name in wanted])
