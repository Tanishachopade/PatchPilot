"""OpenRouter adapter tests. HTTP is served by `httpx2.MockTransport`; no request
leaves the process and no credits are used."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx2
import pytest

from patchpilot.config import LLMConfig, RetryConfig
from patchpilot.llm import errors
from patchpilot.llm.openrouter_provider import (
    BASE_URL,
    UNPARSED_ARGUMENTS,
    OpenRouterProvider,
    is_free_model,
    parse_completion,
    parse_usage,
)
from patchpilot.llm.retry import RetryingProvider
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

FREE = "z-ai/glm-5.3:free"
KEY = "sk-or-v1-" + "ab12" * 16
TOOL = ToolSpec(
    name="read_file",
    description="Read a file.",
    input_schema={"type": "object", "properties": {"path": {"type": "string"}}},
)

Handler = Callable[[httpx2.Request], httpx2.Response]


def _config(**overrides: Any) -> LLMConfig:
    values: dict[str, Any] = {"provider": "openrouter", "model": FREE, **overrides}
    return LLMConfig(**values)


def _provider(handler: Handler, *, now: float = 1_000.0, **overrides: Any) -> OpenRouterProvider:
    client = httpx2.Client(
        base_url=BASE_URL,
        headers={"Authorization": f"Bearer {KEY}"},
        transport=httpx2.MockTransport(handler),
    )
    return OpenRouterProvider(_config(**overrides), client, secret=KEY, clock=lambda: now)


def _body(
    message: dict[str, Any],
    finish: str | None = "stop",
    usage: dict[str, Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "id": "gen-123",
        "model": FREE,
        "choices": [{"index": 0, "finish_reason": finish, "message": message}],
        "usage": usage if usage is not None else {"prompt_tokens": 12, "completion_tokens": 5},
        **extra,
    }


def _ok(body: dict[str, Any]) -> Handler:
    return lambda _request: httpx2.Response(200, json=body)


def _request(*messages: Message, tools: list[ToolSpec] | None = None) -> LLMRequest:
    if not messages:
        messages = (Message(role="user", content=[TextBlock(text="Fix the bug.")]),)
    return LLMRequest(system="You are PatchPilot.", messages=list(messages), tools=tools or [])


class Recorder:
    def __init__(self, body: dict[str, Any]) -> None:
        self.body = body
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return httpx2.Response(200, json=self.body)

    @property
    def sent(self) -> dict[str, Any]:
        return json.loads(self.requests[-1].content)  # type: ignore[no-any-return]


# -- request serialisation ---------------------------------------------------------------


def test_request_goes_to_chat_completions_with_bearer_auth() -> None:
    recorder = Recorder(_body({"role": "assistant", "content": "Done."}))
    _provider(recorder).complete(_request(tools=[TOOL]))
    request = recorder.requests[0]
    assert request.method == "POST"
    assert str(request.url) == "https://openrouter.ai/api/v1/chat/completions"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    sent = recorder.sent
    assert sent["model"] == FREE
    assert sent["max_tokens"] == 16000
    assert sent["usage"] == {"include": True}
    assert sent["messages"][0] == {"role": "system", "content": "You are PatchPilot."}
    assert sent["messages"][1] == {"role": "user", "content": "Fix the bug."}
    assert sent["tools"] == [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read a file.",
                "parameters": TOOL.input_schema,
            },
        }
    ]


def test_no_fallback_models_router_or_unset_options_are_sent() -> None:
    recorder = Recorder(_body({"role": "assistant", "content": "x"}))
    _provider(recorder).complete(_request())
    sent = recorder.sent
    for key in ("models", "route", "tools", "temperature", "reasoning", "tool_choice"):
        assert key not in sent
    assert "system" not in [m["role"] for m in sent["messages"][1:]]


def test_optional_temperature_and_effort_are_sent_when_set() -> None:
    recorder = Recorder(_body({"role": "assistant", "content": "x"}))
    _provider(recorder, temperature=0.2, effort="low").complete(_request())
    assert recorder.sent["temperature"] == 0.2
    assert recorder.sent["reasoning"] == {"effort": "low"}


def test_system_message_is_omitted_when_empty() -> None:
    recorder = Recorder(_body({"role": "assistant", "content": "x"}))
    provider = _provider(recorder)
    provider.complete(LLMRequest(messages=[Message(role="user", content=[TextBlock(text="hi")])]))
    assert recorder.sent["messages"] == [{"role": "user", "content": "hi"}]


def test_assistant_tool_calls_and_tool_results_round_trip() -> None:
    """Several tool calls in one assistant turn, then one `tool` message per result in
    the same order, then any user text."""
    assistant = Message(
        role="assistant",
        content=[
            TextBlock(text="Looking."),
            ToolCallBlock(id="c1", name="read_file", arguments={"path": "a.py"}),
            ToolCallBlock(id="c2", name="list_files", arguments={}),
        ],
    )
    results = Message(
        role="user",
        content=[
            ToolResultBlock(tool_call_id="c1", content="print(1)"),
            ToolResultBlock(tool_call_id="c2", content="no such dir", is_error=True),
            TextBlock(text="Keep going."),
        ],
    )
    recorder = Recorder(_body({"role": "assistant", "content": "ok"}))
    _provider(recorder).complete(
        _request(Message(role="user", content=[TextBlock(text="go")]), assistant, results)
    )
    messages = recorder.sent["messages"][1:]
    assert messages[1] == {
        "role": "assistant",
        "content": "Looking.",
        "tool_calls": [
            {
                "id": "c1",
                "type": "function",
                "function": {"name": "read_file", "arguments": '{"path": "a.py"}'},
            },
            {"id": "c2", "type": "function", "function": {"name": "list_files", "arguments": "{}"}},
        ],
    }
    assert messages[2] == {"role": "tool", "tool_call_id": "c1", "content": "print(1)"}
    assert messages[3] == {"role": "tool", "tool_call_id": "c2", "content": "ERROR: no such dir"}
    assert messages[4] == {"role": "user", "content": "Keep going."}


def test_assistant_with_only_tool_calls_sends_null_content() -> None:
    assistant = Message(
        role="assistant", content=[ToolCallBlock(id="c1", name="read_file", arguments={})]
    )
    recorder = Recorder(_body({"role": "assistant", "content": "ok"}))
    _provider(recorder).complete(
        _request(
            Message(role="user", content=[TextBlock(text="go")]),
            assistant,
            Message(role="user", content=[ToolResultBlock(tool_call_id="c1", content="x")]),
        )
    )
    assert recorder.sent["messages"][2]["content"] is None


def test_reasoning_details_are_echoed_back_but_never_become_text() -> None:
    details = [{"type": "reasoning.encrypted", "data": "opaque-blob", "index": 0}]
    first = _body(
        {
            "role": "assistant",
            "content": None,
            "reasoning": "secret chain of thought",
            "reasoning_details": details,
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                }
            ],
        },
        finish="tool_calls",
    )
    response = _provider(_ok(first)).complete(_request(tools=[TOOL]))
    assert response.text == ""
    assert "secret chain of thought" not in response.model_dump_json()
    assert response.content[0] == OpaqueBlock(
        provider="openrouter", data={"reasoning_details": details}
    )

    recorder = Recorder(_body({"role": "assistant", "content": "done"}))
    _provider(recorder).complete(
        _request(
            Message(role="user", content=[TextBlock(text="go")]),
            response.as_assistant_message(),
            Message(role="user", content=[ToolResultBlock(tool_call_id="c1", content="x")]),
        )
    )
    assert recorder.sent["messages"][2]["reasoning_details"] == details


def test_opaque_block_from_another_provider_is_refused() -> None:
    assistant = Message(
        role="assistant",
        content=[OpaqueBlock(provider="anthropic", data={"type": "thinking"}), TextBlock(text="x")],
    )
    provider = _provider(_ok(_body({"role": "assistant", "content": "x"})))
    with pytest.raises(errors.BadRequestError, match="anthropic"):
        provider.complete(
            _request(
                Message(role="user", content=[TextBlock(text="go")]),
                assistant,
                Message(role="user", content=[TextBlock(text="more")]),
            )
        )


# -- response parsing --------------------------------------------------------------------


def test_text_response_is_parsed() -> None:
    response = _provider(_ok(_body({"role": "assistant", "content": "All done."}))).complete(
        _request()
    )
    assert response.text == "All done."
    assert response.tool_calls == []
    assert response.stop_reason is StopReason.END_TURN
    assert response.raw_stop_reason == "stop"
    assert response.model == FREE
    assert response.request_id == "gen-123"
    assert response.usage.input_tokens == 12
    assert response.usage.output_tokens == 5


def test_multiple_tool_calls_are_parsed_in_order() -> None:
    body = _body(
        {
            "role": "assistant",
            "content": "Reading two files.",
            "tool_calls": [
                {
                    "id": "call_a",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path": "a.py"}'},
                },
                {
                    "id": "call_b",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path": "b.py"}'},
                },
            ],
        },
        finish="tool_calls",
    )
    response = _provider(_ok(body)).complete(_request(tools=[TOOL]))
    assert response.stop_reason is StopReason.TOOL_USE
    assert [(c.id, c.name, c.arguments) for c in response.tool_calls] == [
        ("call_a", "read_file", {"path": "a.py"}),
        ("call_b", "read_file", {"path": "b.py"}),
    ]
    assert response.text == "Reading two files."


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"path": "a.py"}', {"path": "a.py"}),
        ("", {}),
        (None, {}),
        ({"path": "a.py"}, {"path": "a.py"}),
        ("{not json", {UNPARSED_ARGUMENTS: "{not json"}),
        ('["a.py"]', {UNPARSED_ARGUMENTS: '["a.py"]'}),
        ("42", {UNPARSED_ARGUMENTS: "42"}),
    ],
)
def test_tool_arguments_are_parsed_or_kept_for_rejection(
    raw: Any, expected: dict[str, Any]
) -> None:
    body = _body(
        {
            "role": "assistant",
            "tool_calls": [
                {"id": "c", "type": "function", "function": {"name": "read_file", "arguments": raw}}
            ],
        },
        finish="tool_calls",
    )
    response = parse_completion(body, FREE)
    assert response.tool_calls[0].arguments == expected


def test_malformed_arguments_are_rejected_by_the_tool_schema_not_executed() -> None:
    """The agent's strict schema refuses the placeholder key, so a malformed call
    becomes an error result the model can correct."""
    from patchpilot.agent.decision import RejectedAction, decide
    from patchpilot.tools.registry import build_registry

    body = _body(
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "c",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{oops"},
                }
            ],
        },
        finish="tool_calls",
    )
    decision = decide(parse_completion(body, FREE), build_registry())
    assert isinstance(decision.actions[0], RejectedAction)
    assert decision.actions[0].code == "invalid_arguments"


def test_missing_tool_call_id_gets_a_stable_one() -> None:
    body = _body(
        {
            "role": "assistant",
            "tool_calls": [
                {"type": "function", "function": {"name": "list_files", "arguments": "{}"}},
                {
                    "id": "",
                    "type": "function",
                    "function": {"name": "list_files", "arguments": "{}"},
                },
            ],
        },
        finish="tool_calls",
    )
    assert [c.id for c in parse_completion(body, FREE).tool_calls] == ["call_0", "call_1"]


@pytest.mark.parametrize(
    ("finish", "expected"),
    [
        ("stop", StopReason.END_TURN),
        ("tool_calls", StopReason.TOOL_USE),
        ("length", StopReason.MAX_TOKENS),
        ("content_filter", StopReason.REFUSAL),
        ("something_new", StopReason.OTHER),
        (None, StopReason.OTHER),
    ],
)
def test_stop_reason_mapping(finish: str | None, expected: StopReason) -> None:
    response = parse_completion(_body({"role": "assistant", "content": "x"}, finish=finish), FREE)
    assert response.stop_reason is expected
    assert response.raw_stop_reason == finish


def test_finish_reason_error_is_a_retryable_server_error() -> None:
    with pytest.raises(errors.ServerError):
        parse_completion(_body({"role": "assistant", "content": ""}, finish="error"), FREE)


@pytest.mark.parametrize(
    "body",
    [
        {"choices": []},
        {"choices": "x"},
        {"choices": [{"message": "x"}]},
        {"choices": [{"message": {"tool_calls": "x"}}]},
        {"choices": [{"message": {"tool_calls": [{"function": {"arguments": "{}"}}]}}]},
    ],
)
def test_malformed_responses_raise_retryable_errors(body: dict[str, Any]) -> None:
    with pytest.raises(errors.ServerError):
        parse_completion(body, FREE)


def test_non_json_success_body_is_a_server_error() -> None:
    provider = _provider(lambda _r: httpx2.Response(200, text="<html>oops</html>"))
    with pytest.raises(errors.ServerError):
        provider.complete(_request())


def test_model_and_request_id_fall_back_when_missing() -> None:
    body = {"choices": [{"finish_reason": "stop", "message": {"content": "x"}}]}
    response = parse_completion(body, FREE, httpx2.Headers({"x-request-id": "req-9"}))
    assert response.model == FREE
    assert response.request_id == "req-9"
    assert parse_completion(body, FREE).request_id is None


# -- usage -------------------------------------------------------------------------------


def test_usage_counts_cached_tokens_once() -> None:
    usage = parse_usage(
        {
            "prompt_tokens": 1000,
            "completion_tokens": 50,
            "prompt_tokens_details": {"cached_tokens": 600, "cache_write_tokens": 100},
        }
    )
    assert usage.input_tokens == 300
    assert usage.cache_read_input_tokens == 600
    assert usage.cache_creation_input_tokens == 100
    assert usage.total_tokens == 1050


@pytest.mark.parametrize(
    "raw",
    [None, "x", {}, {"prompt_tokens": "12"}, {"prompt_tokens": -1}, {"prompt_tokens": True}],
)
def test_missing_or_invalid_usage_is_unreported_not_zero(raw: Any) -> None:
    usage = parse_usage(raw)
    assert usage.input_tokens is None
    assert usage.total_tokens is None


def test_zero_cached_tokens_are_not_reported() -> None:
    usage = parse_usage(
        {"prompt_tokens": 10, "completion_tokens": 2, "prompt_tokens_details": {"cached_tokens": 0}}
    )
    assert usage.input_tokens == 10
    assert usage.cache_read_input_tokens is None


# -- free-model guard --------------------------------------------------------------------


def test_free_model_detection() -> None:
    assert is_free_model("z-ai/glm-5.3:free")
    assert not is_free_model("z-ai/glm-5.3")
    assert not is_free_model("vendor/free-model")


def test_a_charge_for_a_free_model_stops_the_run() -> None:
    body = _body(
        {"role": "assistant", "content": "x"},
        usage={"prompt_tokens": 10, "completion_tokens": 2, "cost": 0.0042},
    )
    with pytest.raises(errors.UnexpectedChargeError, match="free model"):
        _provider(_ok(body)).complete(_request())


def test_zero_cost_for_a_free_model_is_fine_and_paid_models_are_not_checked() -> None:
    zero = _body({"role": "assistant", "content": "x"}, usage={"prompt_tokens": 1, "cost": 0})
    assert _provider(_ok(zero)).complete(_request()).text == "x"
    charged = _body({"role": "assistant", "content": "x"}, usage={"prompt_tokens": 1, "cost": 0.5})
    assert _provider(_ok(charged), model="z-ai/glm-5.3").complete(_request()).text == "x"


# -- errors ------------------------------------------------------------------------------


def _error(status: int, message: str = "", headers: dict[str, str] | None = None) -> Handler:
    body = {"error": {"code": status, "message": message}}
    return lambda _r: httpx2.Response(status, json=body, headers=headers or {})


@pytest.mark.parametrize(
    ("status", "message", "error_type", "hint"),
    [
        (400, "Invalid tools", errors.BadRequestError, "Invalid tools"),
        (401, "No auth credentials found", errors.AuthenticationError, "OPENROUTER_API_KEY"),
        (402, "Insufficient credits", errors.PermissionDeniedError, "insufficient credits"),
        (403, "Flagged by moderation", errors.PermissionDeniedError, "moderation"),
        (404, "No endpoints found for x", errors.NotFoundError, "is not available"),
        (
            404,
            "No endpoints found that support tool use",
            errors.NotFoundError,
            "supports tool calling",
        ),
        (408, "Request timeout", errors.LLMTimeoutError, "408"),
        (500, "boom", errors.ServerError, "500"),
        (502, "Provider returned error", errors.OverloadedError, "502"),
        (503, "No available providers", errors.OverloadedError, "503"),
    ],
)
def test_http_errors_map_to_the_error_hierarchy(
    status: int, message: str, error_type: type[errors.LLMError], hint: str
) -> None:
    with pytest.raises(error_type) as caught:
        _provider(_error(status, message)).complete(_request())
    assert type(caught.value) is error_type
    assert f"HTTP {status}" in str(caught.value)
    assert hint in str(caught.value)


def test_error_without_a_json_body_still_maps() -> None:
    with pytest.raises(errors.AuthenticationError):
        _provider(lambda _r: httpx2.Response(401, text="nope")).complete(_request())


def test_error_inside_a_200_response_is_mapped() -> None:
    body = {"error": {"code": 429, "message": "Rate limit exceeded: free-models-per-min"}}
    with pytest.raises(errors.RateLimitError):
        _provider(_ok(body)).complete(_request())
    with pytest.raises(errors.OverloadedError):
        _provider(_ok({"error": {"message": "upstream"}})).complete(_request())


def test_rate_limit_carries_retry_after() -> None:
    with pytest.raises(errors.RateLimitError) as caught:
        _provider(_error(429, "slow down", {"Retry-After": "7"})).complete(_request())
    assert caught.value.retry_after_s == 7.0


def test_rate_limit_uses_the_reset_header_in_epoch_milliseconds() -> None:
    reset_ms = str(int((1_000.0 + 12) * 1000))
    with pytest.raises(errors.RateLimitError) as caught:
        _provider(_error(429, "slow", {"X-RateLimit-Reset": reset_ms}), now=1_000.0).complete(
            _request()
        )
    assert caught.value.retry_after_s == pytest.approx(12.0)


def test_a_rate_limit_that_resets_much_later_is_a_quota_and_not_retried() -> None:
    reset_ms = str(int((1_000.0 + 6 * 3600) * 1000))
    handler = _error(
        429, "Rate limit exceeded: free-models-per-day", {"X-RateLimit-Reset": reset_ms}
    )
    with pytest.raises(errors.QuotaExceededError, match="360 minutes"):
        _provider(handler, now=1_000.0).complete(_request())
    assert issubclass(errors.QuotaExceededError, errors.FatalLLMError)


def test_timeout_and_connection_failures_are_retryable() -> None:
    def timeout(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("timed out", request=request)

    def refused(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("connection refused", request=request)

    with pytest.raises(errors.LLMTimeoutError):
        _provider(timeout).complete(_request())
    with pytest.raises(errors.LLMConnectionError, match="ConnectError"):
        _provider(refused).complete(_request())


def test_the_key_never_appears_in_error_messages() -> None:
    def echo(request: httpx2.Request) -> httpx2.Response:
        auth = request.headers["authorization"]
        return httpx2.Response(401, json={"error": {"code": 401, "message": f"bad {auth}"}})

    def leak(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError(f"failed with {KEY}", request=request)

    for handler in (echo, leak):
        with pytest.raises(errors.LLMError) as caught:
            _provider(handler).complete(_request())
        assert KEY not in str(caught.value)
        assert "[REDACTED]" in str(caught.value)


def test_long_provider_messages_are_truncated() -> None:
    with pytest.raises(errors.BadRequestError) as caught:
        _provider(_error(400, "x" * 5000)).complete(_request())
    assert len(str(caught.value)) < 400


# -- retries -----------------------------------------------------------------------------


def test_retrying_provider_retries_rate_limits_then_succeeds() -> None:
    calls: list[int] = []

    def flaky(_request: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        if len(calls) < 3:
            return httpx2.Response(
                429, json={"error": {"code": 429, "message": "slow"}}, headers={"Retry-After": "2"}
            )
        return httpx2.Response(200, json=_body({"role": "assistant", "content": "ok"}))

    sleeps: list[float] = []
    provider = RetryingProvider(_provider(flaky), RetryConfig(max_retries=3), sleep=sleeps.append)
    response = provider.complete(_request())
    assert response.text == "ok"
    assert response.attempts == 3
    assert len(sleeps) == 2 and all(s >= 2.0 for s in sleeps)


def test_retrying_provider_does_not_retry_fatal_errors() -> None:
    calls: list[int] = []

    def unauthorised(_request: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        return httpx2.Response(401, json={"error": {"code": 401, "message": "bad key"}})

    provider = RetryingProvider(
        _provider(unauthorised), RetryConfig(max_retries=3), sleep=lambda _s: None
    )
    with pytest.raises(errors.AuthenticationError):
        provider.complete(_request())
    assert len(calls) == 1


def test_retries_exhausted_after_persistent_rate_limits() -> None:
    provider = RetryingProvider(
        _provider(_error(429, "slow")), RetryConfig(max_retries=2), sleep=lambda _s: None
    )
    with pytest.raises(errors.RetriesExhaustedError) as caught:
        provider.complete(_request())
    assert caught.value.attempts == 3


def test_from_api_key_builds_a_client_without_making_a_request() -> None:
    provider = OpenRouterProvider.from_api_key(_config(request_timeout_s=42.0), KEY)
    client = provider._client
    assert str(client.base_url) == "https://openrouter.ai/api/v1/"
    assert client.headers["authorization"] == f"Bearer {KEY}"
    assert client.timeout.read == 42.0
    assert client.follow_redirects is False
    assert provider.name == "openrouter"
    assert KEY not in repr(provider)
