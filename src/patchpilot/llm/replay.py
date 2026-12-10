"""Deterministic replay provider for tests, CI and demos.

A replay script is a JSON file listing, in order, exactly what the "model" does
on each call: return content, or fail with a given error. The provider makes no
network calls and has no randomness, so the same script always produces the
same sequence. Scripts can also assert what each request contained, which lets
tests check that the agent fed test failures back to the model.

JSON is used rather than TOML because scripts hold arbitrary nested tool
arguments, which TOML expresses awkwardly.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from patchpilot.llm import errors
from patchpilot.llm.types import (
    LLMRequest,
    LLMResponse,
    StopReason,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    Usage,
)

REPLAY_MODEL_NAME = "replay"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ReplayToolCall(_Model):
    type: Literal["tool_call"] = "tool_call"
    name: str = Field(min_length=1)
    # Arguments are kept as raw JSON values on purpose: scripts must be able to
    # express invalid arguments to test the agent's validation.
    arguments: dict[str, object] = Field(default_factory=dict)
    id: str | None = None


class ReplayText(_Model):
    type: Literal["text"] = "text"
    text: str


class ReplayExpectation(_Model):
    """Checks applied to the incoming request before this step is replayed."""

    last_message_contains: str | None = None
    tool_names: list[str] | None = None


class ResponseStep(_Model):
    kind: Literal["response"] = "response"
    content: list[Annotated[ReplayText | ReplayToolCall, Field(discriminator="type")]]
    stop_reason: StopReason | None = None
    usage: Usage | None = None
    expect: ReplayExpectation | None = None


ErrorKind = Literal[
    "rate_limit",
    "overloaded",
    "server",
    "timeout",
    "connection",
    "authentication",
    "permission_denied",
    "bad_request",
    "not_found",
]

_ERROR_CLASSES: dict[str, type[errors.LLMError]] = {
    "rate_limit": errors.RateLimitError,
    "overloaded": errors.OverloadedError,
    "server": errors.ServerError,
    "timeout": errors.LLMTimeoutError,
    "connection": errors.LLMConnectionError,
    "authentication": errors.AuthenticationError,
    "permission_denied": errors.PermissionDeniedError,
    "bad_request": errors.BadRequestError,
    "not_found": errors.NotFoundError,
}


class ErrorStep(_Model):
    kind: Literal["error"] = "error"
    error: ErrorKind
    message: str = "scripted error"
    retry_after_s: float | None = Field(default=None, ge=0)
    expect: ReplayExpectation | None = None


ReplayStep = Annotated[ResponseStep | ErrorStep, Field(discriminator="kind")]


class ReplayScript(_Model):
    name: str = Field(min_length=1)
    description: str = ""
    steps: list[ReplayStep] = Field(min_length=1)


def load_replay_script(path: Path) -> ReplayScript:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise errors.FatalLLMError(f"Replay script not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise errors.FatalLLMError(f"Replay script {path} is not valid JSON: {exc}") from exc
    try:
        return ReplayScript.model_validate(raw)
    except ValidationError as exc:
        raise errors.FatalLLMError(f"Invalid replay script {path}:\n{exc}") from exc


class ReplayProvider:
    """Serves scripted steps in order. Not thread-safe; one instance per run."""

    def __init__(self, script: ReplayScript) -> None:
        self._script = script
        self._position = 0
        self.requests: list[LLMRequest] = []

    @property
    def name(self) -> str:
        return "replay"

    @property
    def remaining(self) -> int:
        return len(self._script.steps) - self._position

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        if self._position >= len(self._script.steps):
            raise errors.ReplayExhaustedError(
                f"Replay script '{self._script.name}' has no step for call "
                f"{self._position + 1} (it has {len(self._script.steps)} steps)"
            )
        index = self._position
        step = self._script.steps[index]
        self._position += 1

        if step.expect is not None:
            _check_expectation(step.expect, request, index)

        if isinstance(step, ErrorStep):
            error_class = _ERROR_CLASSES[step.error]
            if issubclass(error_class, errors.RetryableLLMError):
                raise error_class(step.message, retry_after_s=step.retry_after_s)
            raise error_class(step.message)
        return _to_response(step, index)


def _check_expectation(expect: ReplayExpectation, request: LLMRequest, index: int) -> None:
    if expect.tool_names is not None:
        offered = sorted(tool.name for tool in request.tools)
        if offered != sorted(expect.tool_names):
            raise errors.ReplayMismatchError(
                f"Step {index}: expected tools {sorted(expect.tool_names)}, got {offered}"
            )
    if expect.last_message_contains is not None:
        last_text = _message_text(request)
        if expect.last_message_contains not in last_text:
            raise errors.ReplayMismatchError(
                f"Step {index}: last message does not contain {expect.last_message_contains!r}"
            )


def _message_text(request: LLMRequest) -> str:
    parts: list[str] = []
    for block in request.messages[-1].content:
        if isinstance(block, TextBlock):
            parts.append(block.text)
        elif isinstance(block, ToolResultBlock):
            parts.append(block.content)
    return "\n".join(parts)


def _to_response(step: ResponseStep, index: int) -> LLMResponse:
    content: list[TextBlock | ToolCallBlock] = []
    for block_index, block in enumerate(step.content):
        if isinstance(block, ReplayText):
            content.append(TextBlock(text=block.text))
        else:
            call_id = block.id or f"replay_call_{index}_{block_index}"
            content.append(ToolCallBlock(id=call_id, name=block.name, arguments=block.arguments))
    stop_reason = step.stop_reason
    if stop_reason is None:
        has_call = any(isinstance(b, ToolCallBlock) for b in content)
        stop_reason = StopReason.TOOL_USE if has_call else StopReason.END_TURN
    return LLMResponse(
        content=list(content),
        stop_reason=stop_reason,
        raw_stop_reason=stop_reason.value,
        model=REPLAY_MODEL_NAME,
        # A step without usage models a provider that reports none: unavailable, not zero.
        usage=step.usage if step.usage is not None else Usage(),
        request_id=f"replay-{index}",
    )
