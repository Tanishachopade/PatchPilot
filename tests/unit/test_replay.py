import json
from pathlib import Path
from typing import Any

import pytest

from patchpilot.llm import errors
from patchpilot.llm.replay import ReplayProvider, ReplayScript, load_replay_script
from patchpilot.llm.types import (
    LLMRequest,
    Message,
    StopReason,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    ToolSpec,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _script(*steps: dict[str, Any]) -> ReplayScript:
    return ReplayScript.model_validate({"name": "test", "steps": list(steps)})


def _request(text: str = "hello") -> LLMRequest:
    return LLMRequest(messages=[Message(role="user", content=[TextBlock(text=text)])])


TOOL_STEP = {
    "kind": "response",
    "content": [
        {"type": "text", "text": "Looking."},
        {"type": "tool_call", "name": "read_file", "arguments": {"path": "a.py"}},
    ],
    "usage": {"input_tokens": 100, "output_tokens": 20},
}
FINAL_STEP = {"kind": "response", "content": [{"type": "text", "text": "Done."}]}


def test_steps_are_served_in_order() -> None:
    provider = ReplayProvider(_script(TOOL_STEP, FINAL_STEP))
    assert provider.remaining == 2
    first = provider.complete(_request())
    second = provider.complete(_request())
    assert provider.remaining == 0
    assert first.stop_reason is StopReason.TOOL_USE
    assert first.tool_calls[0].name == "read_file"
    assert first.tool_calls[0].arguments == {"path": "a.py"}
    assert second.stop_reason is StopReason.END_TURN
    assert second.text == "Done."


def test_replay_is_deterministic() -> None:
    script = _script(TOOL_STEP, FINAL_STEP)
    runs = []
    for _ in range(2):
        provider = ReplayProvider(script)
        runs.append([provider.complete(_request()) for _ in range(2)])
    assert runs[0] == runs[1]
    assert runs[0][0].tool_calls[0].id == "replay_call_0_1"


def test_missing_usage_is_unavailable_not_zero() -> None:
    response = ReplayProvider(_script(FINAL_STEP)).complete(_request())
    assert response.usage.input_tokens is None
    assert response.usage.total_tokens is None


def test_reported_usage_is_passed_through() -> None:
    response = ReplayProvider(_script(TOOL_STEP)).complete(_request())
    assert response.usage.total_tokens == 120


def test_explicit_stop_reason_overrides_inference() -> None:
    step = {
        "kind": "response",
        "content": [{"type": "text", "text": "..."}],
        "stop_reason": "max_tokens",
    }
    assert ReplayProvider(_script(step)).complete(_request()).stop_reason is StopReason.MAX_TOKENS


def test_invalid_tool_calls_are_replayed_unvalidated() -> None:
    # The provider must not "fix" bad model output; validating it is the agent's job.
    step = {
        "kind": "response",
        "content": [
            {"type": "tool_call", "name": "rm_rf", "arguments": {"path": 42, "unexpected": True}}
        ],
    }
    call = ReplayProvider(_script(step)).complete(_request()).tool_calls[0]
    assert call.name == "rm_rf"
    assert call.arguments == {"path": 42, "unexpected": True}


@pytest.mark.parametrize(
    ("kind", "error_class", "retryable"),
    [
        ("rate_limit", errors.RateLimitError, True),
        ("overloaded", errors.OverloadedError, True),
        ("server", errors.ServerError, True),
        ("timeout", errors.LLMTimeoutError, True),
        ("connection", errors.LLMConnectionError, True),
        ("authentication", errors.AuthenticationError, False),
        ("permission_denied", errors.PermissionDeniedError, False),
        ("bad_request", errors.BadRequestError, False),
        ("not_found", errors.NotFoundError, False),
    ],
)
def test_error_steps_raise_mapped_errors(
    kind: str, error_class: type[errors.LLMError], retryable: bool
) -> None:
    provider = ReplayProvider(_script({"kind": "error", "error": kind, "message": "boom"}))
    with pytest.raises(error_class, match="boom") as info:
        provider.complete(_request())
    assert isinstance(info.value, errors.RetryableLLMError) is retryable


def test_retry_after_is_carried_on_retryable_errors() -> None:
    provider = ReplayProvider(_script({"kind": "error", "error": "rate_limit", "retry_after_s": 2}))
    with pytest.raises(errors.RateLimitError) as info:
        provider.complete(_request())
    assert info.value.retry_after_s == 2


def test_exhausted_script_raises_fatal_error() -> None:
    provider = ReplayProvider(_script(FINAL_STEP))
    provider.complete(_request())
    with pytest.raises(errors.ReplayExhaustedError):
        provider.complete(_request())


def test_requests_are_recorded() -> None:
    provider = ReplayProvider(_script(FINAL_STEP))
    request = _request("inspect me")
    provider.complete(request)
    assert provider.requests == [request]


def test_expectation_on_last_message_matches_tool_results() -> None:
    step = {**FINAL_STEP, "expect": {"last_message_contains": "1 failed"}}
    request = LLMRequest(
        messages=[
            Message(role="user", content=[TextBlock(text="fix the bug")]),
            Message(
                role="assistant",
                content=[ToolCallBlock(id="c1", name="run_tests", arguments={})],
            ),
            Message(
                role="user",
                content=[ToolResultBlock(tool_call_id="c1", content="1 failed, 3 passed")],
            ),
        ]
    )
    assert ReplayProvider(_script(step)).complete(request).text == "Done."


def test_expectation_mismatch_is_fatal() -> None:
    step = {**FINAL_STEP, "expect": {"last_message_contains": "1 failed"}}
    with pytest.raises(errors.ReplayMismatchError):
        ReplayProvider(_script(step)).complete(_request("all tests passed"))


def test_expectation_on_offered_tools() -> None:
    step = {**FINAL_STEP, "expect": {"tool_names": ["read_file", "list_files"]}}
    tools = [
        ToolSpec(name=n, description="d", input_schema={"type": "object"})
        for n in ("list_files", "read_file")
    ]
    request = LLMRequest(messages=_request().messages, tools=tools)
    ReplayProvider(_script(step)).complete(request)
    with pytest.raises(errors.ReplayMismatchError):
        ReplayProvider(_script(step)).complete(_request())


def test_load_script_errors_are_fatal(tmp_path: Path) -> None:
    with pytest.raises(errors.FatalLLMError, match="not found"):
        load_replay_script(tmp_path / "missing.json")
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")
    with pytest.raises(errors.FatalLLMError, match="not valid JSON"):
        load_replay_script(bad_json)
    bad_schema = tmp_path / "schema.json"
    bad_schema.write_text(json.dumps({"name": "x", "steps": [{"kind": "nope"}]}), encoding="utf-8")
    with pytest.raises(errors.FatalLLMError, match="Invalid replay script"):
        load_replay_script(bad_schema)


def test_bundled_smoke_script_is_valid() -> None:
    script = load_replay_script(REPO_ROOT / "configs" / "replay" / "smoke.json")
    assert len(script.steps) == 4
