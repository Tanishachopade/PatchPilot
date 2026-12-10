"""Anthropic Messages API adapter (official `anthropic` SDK).

Phase 1 status: implemented and unit-tested against a fake `messages.create`
callable. It has NOT been exercised against the live API; no real call is made
until a later phase with explicit owner approval.

Notes on current API behaviour that shaped this adapter:
- `tool_choice` is not sent (the API default is "auto"). Forcing a tool call is
  rejected with HTTP 400 by current models, so the agent must handle responses
  that contain no tool call.
- Non-text, non-tool blocks (for example thinking blocks) are kept as
  `OpaqueBlock`s and sent back unchanged, because the API requires the full
  assistant content to be echoed on the next turn.
- The SDK's own retries are disabled (`max_retries=0`); `RetryingProvider` owns
  retries so that every attempt is counted.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import anthropic
from anthropic.types import Message as AnthropicMessage

from patchpilot.config import LLMConfig
from patchpilot.llm import errors
from patchpilot.llm.types import (
    ContentBlock,
    LLMRequest,
    LLMResponse,
    Message,
    OpaqueBlock,
    ResponseBlock,
    StopReason,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    ToolSpec,
    Usage,
)

PROVIDER_NAME = "anthropic"
logger = logging.getLogger(__name__)

CreateMessage = Callable[..., AnthropicMessage]

_STOP_REASONS = {
    "end_turn": StopReason.END_TURN,
    "tool_use": StopReason.TOOL_USE,
    "max_tokens": StopReason.MAX_TOKENS,
    "refusal": StopReason.REFUSAL,
}


class AnthropicProvider:
    def __init__(self, config: LLMConfig, create_message: CreateMessage) -> None:
        self._config = config
        self._create_message = create_message

    @classmethod
    def from_api_key(cls, config: LLMConfig, api_key: str) -> AnthropicProvider:
        """Build a provider backed by a real SDK client. Constructing it makes no request."""
        client = anthropic.Anthropic(
            api_key=api_key, max_retries=0, timeout=config.request_timeout_s
        )
        return cls(config, client.messages.create)

    @property
    def name(self) -> str:
        return PROVIDER_NAME

    def build_params(self, request: LLMRequest) -> dict[str, Any]:
        """Translate a provider-independent request into Messages API parameters."""
        params: dict[str, Any] = {
            "model": self._config.model,
            "max_tokens": self._config.max_output_tokens,
            "messages": [_message_to_param(m) for m in request.messages],
        }
        if request.system:
            params["system"] = request.system
        if request.tools:
            params["tools"] = [_tool_to_param(t) for t in request.tools]
        if self._config.temperature is not None:
            params["temperature"] = self._config.temperature
        if self._config.effort is not None:
            params["output_config"] = {"effort": self._config.effort}
        return params

    def complete(self, request: LLMRequest) -> LLMResponse:
        params = self.build_params(request)
        try:
            message = self._create_message(**params)
        except anthropic.APIError as exc:
            raise translate_sdk_error(exc) from exc
        return parse_message(message)


def _message_to_param(message: Message) -> dict[str, Any]:
    return {"role": message.role, "content": [_block_to_param(b) for b in message.content]}


def _block_to_param(block: ContentBlock) -> dict[str, Any]:
    if isinstance(block, TextBlock):
        return {"type": "text", "text": block.text}
    if isinstance(block, ToolCallBlock):
        return {"type": "tool_use", "id": block.id, "name": block.name, "input": block.arguments}
    if isinstance(block, ToolResultBlock):
        return {
            "type": "tool_result",
            "tool_use_id": block.tool_call_id,
            "content": block.content,
            "is_error": block.is_error,
        }
    if block.provider != PROVIDER_NAME:
        raise errors.BadRequestError(
            f"Cannot send an opaque block from provider '{block.provider}' to Anthropic"
        )
    return dict(block.data)


def _tool_to_param(tool: ToolSpec) -> dict[str, Any]:
    return {"name": tool.name, "description": tool.description, "input_schema": tool.input_schema}


def parse_message(message: AnthropicMessage) -> LLMResponse:
    """Translate an SDK `Message` into a provider-independent `LLMResponse`."""
    content: list[ResponseBlock] = []
    for block in message.content:
        if block.type == "text":
            content.append(TextBlock(text=block.text))
        elif block.type == "tool_use":
            content.append(ToolCallBlock(id=block.id, name=block.name, arguments=dict(block.input)))
        else:
            content.append(
                OpaqueBlock(
                    provider=PROVIDER_NAME,
                    data=block.model_dump(mode="json", exclude_none=True),
                )
            )
    raw_stop = message.stop_reason
    usage = message.usage
    return LLMResponse(
        content=content,
        stop_reason=_STOP_REASONS.get(raw_stop or "", StopReason.OTHER),
        raw_stop_reason=raw_stop,
        model=message.model,
        usage=Usage(
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_creation_input_tokens=usage.cache_creation_input_tokens,
            cache_read_input_tokens=usage.cache_read_input_tokens,
        ),
        request_id=getattr(message, "_request_id", None),
    )


def _retry_after_seconds(exc: anthropic.APIStatusError) -> float | None:
    value = exc.response.headers.get("retry-after")
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None  # HTTP-date form is not used by the API; ignore rather than guess.
    return seconds if seconds >= 0 else None


def translate_sdk_error(exc: anthropic.APIError) -> errors.LLMError:
    """Map an SDK exception to PatchPilot's error hierarchy.

    Order matters: subclasses are checked before their parents
    (APITimeoutError < APIConnectionError; OverloadedError < InternalServerError).
    """
    detail = f"{type(exc).__name__}: {exc}"
    if isinstance(exc, anthropic.APITimeoutError):
        return errors.LLMTimeoutError(detail)
    if isinstance(exc, anthropic.APIConnectionError):
        return errors.LLMConnectionError(detail)
    if isinstance(exc, anthropic.APIStatusError):
        retry_after = _retry_after_seconds(exc)
        if isinstance(exc, anthropic.RateLimitError):
            return errors.RateLimitError(detail, retry_after_s=retry_after)
        if isinstance(exc, anthropic.OverloadedError):
            return errors.OverloadedError(detail, retry_after_s=retry_after)
        if isinstance(exc, anthropic.InternalServerError):
            return errors.ServerError(detail, retry_after_s=retry_after)
        if isinstance(exc, anthropic.ConflictError):
            return errors.RetryableLLMError(detail, retry_after_s=retry_after)
        if isinstance(exc, anthropic.AuthenticationError):
            return errors.AuthenticationError(detail)
        if isinstance(exc, anthropic.PermissionDeniedError):
            return errors.PermissionDeniedError(detail)
        if isinstance(exc, anthropic.NotFoundError):
            return errors.NotFoundError(detail)
        if exc.status_code >= 500:
            return errors.ServerError(detail, retry_after_s=retry_after)
        return errors.BadRequestError(detail)
    return errors.FatalLLMError(detail)
