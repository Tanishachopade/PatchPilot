"""Anthropic adapter tests. The SDK call is replaced by a fake; no request leaves the process."""

from typing import Any

import anthropic
import httpx2
import pytest
from anthropic.types import Message as AnthropicMessage

from patchpilot.config import LLMConfig
from patchpilot.llm import errors
from patchpilot.llm.anthropic_provider import (
    AnthropicProvider,
    parse_message,
    translate_sdk_error,
)
from patchpilot.llm.types import (
    LLMRequest,
    Message,
    OpaqueBlock,
    StopReason,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    ToolSpec,
)

THINKING = {"type": "thinking", "thinking": "", "signature": "sig-abc"}


def _sdk_message(
    content: list[dict[str, Any]],
    stop_reason: str | None = "end_turn",
    usage: dict[str, Any] | None = None,
) -> AnthropicMessage:
    return AnthropicMessage.model_validate(
        {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": content,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": usage or {"input_tokens": 11, "output_tokens": 7},
        }
    )


class FakeCreate:
    def __init__(self, result: AnthropicMessage | Exception) -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> AnthropicMessage:
        self.calls.append(kwargs)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _request(**overrides: Any) -> LLMRequest:
    base: dict[str, Any] = {
        "system": "You are PatchPilot.",
        "messages": [Message(role="user", content=[TextBlock(text="Fix the bug.")])],
    }
    base.update(overrides)
    return LLMRequest(**base)


def test_minimal_params_omit_unsupported_and_unset_fields() -> None:
    params = AnthropicProvider(LLMConfig(), FakeCreate(_sdk_message([]))).build_params(_request())
    assert params == {
        "model": "claude-opus-5-5",
        "max_tokens": 16000,
        "system": "You are PatchPilot.",
        "messages": [{"role": "user", "content": [{"type": "text", "text": "Fix the bug."}]}],
    }
    # Current models reject forced tool choice and sampling parameters.
    assert "tool_choice" not in params and "temperature" not in params


def test_optional_settings_are_sent_only_when_configured() -> None:
    config = LLMConfig(temperature=0.2, effort="high", model="claude-sonnet-5-5")
    tool = ToolSpec(name="read_file", description="Read a file.", input_schema={"type": "object"})
    params = AnthropicProvider(config, FakeCreate(_sdk_message([]))).build_params(
        _request(system="", tools=[tool])
    )
    assert params["temperature"] == 0.2
    assert params["output_config"] == {"effort": "high"}
    assert params["model"] == "claude-sonnet-5-5"
    assert "system" not in params
    assert params["tools"] == [
        {"name": "read_file", "description": "Read a file.", "input_schema": {"type": "object"}}
    ]


def test_conversation_blocks_are_translated() -> None:
    request = _request(
        messages=[
            Message(role="user", content=[TextBlock(text="go")]),
            Message(
                role="assistant",
                content=[
                    OpaqueBlock(provider="anthropic", data=THINKING),
                    ToolCallBlock(id="toolu_1", name="read_file", arguments={"path": "a.py"}),
                ],
            ),
            Message(
                role="user",
                content=[ToolResultBlock(tool_call_id="toolu_1", content="x=1", is_error=False)],
            ),
        ]
    )
    messages = AnthropicProvider(LLMConfig(), FakeCreate(_sdk_message([]))).build_params(request)[
        "messages"
    ]
    assert messages[1]["content"] == [
        THINKING,
        {"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {"path": "a.py"}},
    ]
    assert messages[2]["content"] == [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "x=1", "is_error": False}
    ]


def test_opaque_blocks_from_other_providers_are_refused() -> None:
    request = _request(
        messages=[
            Message(role="user", content=[TextBlock(text="go")]),
            Message(role="assistant", content=[OpaqueBlock(provider="other", data={})]),
            Message(role="user", content=[TextBlock(text="again")]),
        ]
    )
    provider = AnthropicProvider(LLMConfig(), FakeCreate(_sdk_message([])))
    with pytest.raises(errors.BadRequestError, match="other"):
        provider.complete(request)


def test_response_is_parsed_with_usage_and_tool_calls() -> None:
    message = _sdk_message(
        [
            THINKING,
            {"type": "text", "text": "Reading the file."},
            {"type": "tool_use", "id": "toolu_9", "name": "read_file", "input": {"path": "b.py"}},
        ],
        stop_reason="tool_use",
        usage={
            "input_tokens": 100,
            "output_tokens": 30,
            "cache_creation_input_tokens": 5,
            "cache_read_input_tokens": 40,
        },
    )
    fake = FakeCreate(message)
    response = AnthropicProvider(LLMConfig(), fake).complete(_request())
    assert len(fake.calls) == 1
    assert response.stop_reason is StopReason.TOOL_USE
    assert response.raw_stop_reason == "tool_use"
    assert response.model == "claude-opus-5-5"
    assert response.text == "Reading the file."
    assert response.tool_calls == [
        ToolCallBlock(id="toolu_9", name="read_file", arguments={"path": "b.py"})
    ]
    assert response.content[0] == OpaqueBlock(provider="anthropic", data=THINKING)
    assert response.usage.total_tokens == 175
    assert response.usage.cache_read_input_tokens == 40


def test_thinking_block_round_trips_verbatim() -> None:
    response = parse_message(_sdk_message([THINKING, {"type": "text", "text": "ok"}]))
    request = _request(
        messages=[
            Message(role="user", content=[TextBlock(text="go")]),
            response.as_assistant_message(),
            Message(role="user", content=[TextBlock(text="continue")]),
        ]
    )
    params = AnthropicProvider(LLMConfig(), FakeCreate(_sdk_message([]))).build_params(request)
    assert params["messages"][1]["content"][0] == THINKING


def test_unreported_cache_usage_stays_unavailable() -> None:
    response = parse_message(_sdk_message([{"type": "text", "text": "ok"}]))
    assert response.usage.input_tokens == 11
    assert response.usage.cache_read_input_tokens is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("end_turn", StopReason.END_TURN),
        ("tool_use", StopReason.TOOL_USE),
        ("max_tokens", StopReason.MAX_TOKENS),
        ("refusal", StopReason.REFUSAL),
        ("pause_turn", StopReason.OTHER),
        (None, StopReason.OTHER),
    ],
)
def test_stop_reasons_are_normalised(raw: str | None, expected: StopReason) -> None:
    response = parse_message(_sdk_message([], stop_reason=raw))
    assert response.stop_reason is expected
    assert response.raw_stop_reason == raw


_REQ = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


def _status_error(
    cls: type[anthropic.APIStatusError], status: int, headers: dict[str, str] | None = None
) -> anthropic.APIStatusError:
    response = httpx2.Response(status, headers=headers or {}, request=_REQ)
    return cls("api error", response=response, body=None)


@pytest.mark.parametrize(
    ("sdk_error", "expected"),
    [
        (_status_error(anthropic.RateLimitError, 429), errors.RateLimitError),
        (_status_error(anthropic.OverloadedError, 529), errors.OverloadedError),
        (_status_error(anthropic.InternalServerError, 500), errors.ServerError),
        (_status_error(anthropic.ServiceUnavailableError, 503), errors.ServerError),
        (_status_error(anthropic.ConflictError, 409), errors.RetryableLLMError),
        (_status_error(anthropic.AuthenticationError, 401), errors.AuthenticationError),
        (_status_error(anthropic.PermissionDeniedError, 403), errors.PermissionDeniedError),
        (_status_error(anthropic.NotFoundError, 404), errors.NotFoundError),
        (_status_error(anthropic.BadRequestError, 400), errors.BadRequestError),
        (_status_error(anthropic.RequestTooLargeError, 413), errors.BadRequestError),
        (anthropic.APITimeoutError(request=_REQ), errors.LLMTimeoutError),
        (anthropic.APIConnectionError(request=_REQ), errors.LLMConnectionError),
    ],
)
def test_sdk_errors_are_translated(
    sdk_error: anthropic.APIError, expected: type[errors.LLMError]
) -> None:
    translated = translate_sdk_error(sdk_error)
    assert type(translated) is expected


def test_retry_after_header_is_parsed() -> None:
    error = translate_sdk_error(
        _status_error(anthropic.RateLimitError, 429, headers={"retry-after": "7"})
    )
    assert isinstance(error, errors.RateLimitError)
    assert error.retry_after_s == 7.0


def test_unparseable_retry_after_is_ignored() -> None:
    error = translate_sdk_error(
        _status_error(anthropic.RateLimitError, 429, headers={"retry-after": "Wed, 21 Oct"})
    )
    assert isinstance(error, errors.RateLimitError)
    assert error.retry_after_s is None


def test_complete_raises_translated_error_with_cause() -> None:
    sdk_error = _status_error(anthropic.AuthenticationError, 401)
    provider = AnthropicProvider(LLMConfig(), FakeCreate(sdk_error))
    with pytest.raises(errors.AuthenticationError) as info:
        provider.complete(_request())
    assert info.value.__cause__ is sdk_error


def test_real_client_disables_sdk_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    real_client_class = anthropic.Anthropic

    def recording_client(**kwargs: Any) -> anthropic.Anthropic:
        captured.update(kwargs)
        return real_client_class(**kwargs)

    monkeypatch.setattr(anthropic, "Anthropic", recording_client)
    provider = AnthropicProvider.from_api_key(LLMConfig(request_timeout_s=42.0), "sk-ant-fake")
    assert provider.name == "anthropic"
    assert captured["max_retries"] == 0
    assert captured["timeout"] == 42.0
