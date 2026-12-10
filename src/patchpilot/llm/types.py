"""Provider-independent request and response models.

The agent only ever sees these types. Each provider adapter translates them to
and from its own wire format, so swapping providers never touches agent code.

`OpaqueBlock` carries provider-specific content (for example Anthropic thinking
blocks) that the agent must not interpret but must send back unchanged on the
next turn. Keeping it opaque avoids leaking one provider's concepts into the
shared model while still preserving the conversation exactly.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, model_validator


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TextBlock(_Model):
    type: Literal["text"] = "text"
    text: str


class ToolCallBlock(_Model):
    """A request from the model to run a tool. `arguments` is not yet validated."""

    type: Literal["tool_call"] = "tool_call"
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    arguments: dict[str, Any]


class ToolResultBlock(_Model):
    type: Literal["tool_result"] = "tool_result"
    tool_call_id: str = Field(min_length=1)
    content: str
    is_error: bool = False


class OpaqueBlock(_Model):
    """Provider-specific content that must be echoed back verbatim to the same provider."""

    type: Literal["opaque"] = "opaque"
    provider: str = Field(min_length=1)
    data: dict[str, Any]


ContentBlock = Annotated[
    TextBlock | ToolCallBlock | ToolResultBlock | OpaqueBlock, Field(discriminator="type")
]
ResponseBlock = Annotated[TextBlock | ToolCallBlock | OpaqueBlock, Field(discriminator="type")]


class Message(_Model):
    role: Literal["user", "assistant"]
    content: list[ContentBlock] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_block_roles(self) -> Message:
        # Tool results are produced by PatchPilot (user turn); tool calls and opaque
        # provider content are produced by the model (assistant turn).
        for block in self.content:
            if self.role == "user" and isinstance(block, ToolCallBlock | OpaqueBlock):
                raise ValueError(f"{block.type} blocks are only allowed in assistant messages")
            if self.role == "assistant" and isinstance(block, ToolResultBlock):
                raise ValueError("tool_result blocks are only allowed in user messages")
        return self


class ToolSpec(_Model):
    """A tool offered to the model. `input_schema` is a JSON Schema object."""

    name: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    description: str = Field(min_length=1)
    input_schema: dict[str, Any]


class LLMRequest(_Model):
    system: str = ""
    messages: list[Message] = Field(min_length=1)
    tools: list[ToolSpec] = Field(default_factory=list)


class StopReason(StrEnum):
    """Normalised reason the model stopped generating."""

    END_TURN = "end_turn"
    TOOL_USE = "tool_use"
    MAX_TOKENS = "max_tokens"
    REFUSAL = "refusal"
    OTHER = "other"


class Usage(_Model):
    """Token usage as reported by the provider.

    `None` means "not reported", which is different from zero. Totals are only
    computed when every component they depend on was reported.
    """

    input_tokens: NonNegativeInt | None = None
    output_tokens: NonNegativeInt | None = None
    cache_creation_input_tokens: NonNegativeInt | None = None
    cache_read_input_tokens: NonNegativeInt | None = None

    @property
    def total_tokens(self) -> int | None:
        if self.input_tokens is None or self.output_tokens is None:
            return None
        cache = (self.cache_creation_input_tokens or 0) + (self.cache_read_input_tokens or 0)
        return self.input_tokens + self.output_tokens + cache


class LLMResponse(_Model):
    content: list[ResponseBlock]
    stop_reason: StopReason
    raw_stop_reason: str | None = None
    model: str
    usage: Usage = Usage()
    request_id: str | None = None
    attempts: int = Field(default=1, ge=1)

    @property
    def tool_calls(self) -> list[ToolCallBlock]:
        return [b for b in self.content if isinstance(b, ToolCallBlock)]

    @property
    def text(self) -> str:
        return "".join(b.text for b in self.content if isinstance(b, TextBlock))

    def as_assistant_message(self) -> Message:
        """The response as it must be appended to the conversation (all blocks, in order)."""
        return Message(role="assistant", content=list(self.content))
