import pytest
from pydantic import ValidationError

from patchpilot.llm.types import (
    LLMRequest,
    LLMResponse,
    Message,
    OpaqueBlock,
    StopReason,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    ToolSpec,
    Usage,
)


def test_user_message_cannot_contain_tool_calls() -> None:
    with pytest.raises(ValidationError, match="only allowed in assistant"):
        Message(role="user", content=[ToolCallBlock(id="1", name="read_file", arguments={})])


def test_user_message_cannot_contain_opaque_blocks() -> None:
    with pytest.raises(ValidationError, match="only allowed in assistant"):
        Message(role="user", content=[OpaqueBlock(provider="anthropic", data={})])


def test_assistant_message_cannot_contain_tool_results() -> None:
    with pytest.raises(ValidationError, match="only allowed in user"):
        Message(role="assistant", content=[ToolResultBlock(tool_call_id="1", content="x")])


def test_message_requires_content() -> None:
    with pytest.raises(ValidationError):
        Message(role="user", content=[])


def test_request_requires_a_message() -> None:
    with pytest.raises(ValidationError):
        LLMRequest(messages=[])


def test_blocks_parse_from_dicts_by_discriminator() -> None:
    message = Message.model_validate(
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "hi"},
                {"type": "tool_call", "id": "c1", "name": "list_files", "arguments": {}},
            ],
        }
    )
    assert isinstance(message.content[0], TextBlock)
    assert isinstance(message.content[1], ToolCallBlock)


def test_unknown_fields_are_rejected() -> None:
    with pytest.raises(ValidationError):
        TextBlock.model_validate({"type": "text", "text": "hi", "extra": 1})


@pytest.mark.parametrize("name", ["", "has space", "x" * 65, "semi;colon"])
def test_tool_names_are_restricted(name: str) -> None:
    with pytest.raises(ValidationError):
        ToolSpec(name=name, description="d", input_schema={"type": "object"})


def test_usage_total_is_unavailable_when_any_part_is_missing() -> None:
    assert Usage().total_tokens is None
    assert Usage(input_tokens=10).total_tokens is None
    assert Usage(input_tokens=10, output_tokens=5).total_tokens == 15
    assert (
        Usage(
            input_tokens=10,
            output_tokens=5,
            cache_creation_input_tokens=3,
            cache_read_input_tokens=2,
        ).total_tokens
        == 20
    )


def test_usage_rejects_negative_counts() -> None:
    with pytest.raises(ValidationError):
        Usage(input_tokens=-1)


def test_response_helpers_preserve_order_including_opaque_blocks() -> None:
    thinking = OpaqueBlock(provider="anthropic", data={"type": "thinking", "signature": "s"})
    call = ToolCallBlock(id="c1", name="read_file", arguments={"path": "a.py"})
    response = LLMResponse(
        content=[thinking, TextBlock(text="Reading."), call],
        stop_reason=StopReason.TOOL_USE,
        model="m",
    )
    assert response.tool_calls == [call]
    assert response.text == "Reading."
    assert response.attempts == 1
    assert response.as_assistant_message().content == [thinking, TextBlock(text="Reading."), call]
