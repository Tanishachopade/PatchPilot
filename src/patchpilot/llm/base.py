"""The provider interface every LLM backend implements."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from patchpilot.llm.types import LLMRequest, LLMResponse


@runtime_checkable
class LLMProvider(Protocol):
    """A synchronous LLM backend.

    Implementations must raise only `patchpilot.llm.errors.LLMError` subclasses
    for provider failures, so callers can handle errors without knowing the SDK.
    """

    @property
    def name(self) -> str: ...

    def complete(self, request: LLMRequest) -> LLMResponse: ...
