"""Shared tool contract: strict input/output models, structured errors, run context."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum
from typing import ClassVar

from pydantic import BaseModel, ConfigDict

from patchpilot.sandbox.docker_runner import TestRunner
from patchpilot.sandbox.workspace import PatchStats, Workspace


class ToolErrorCode(StrEnum):
    VALIDATION = "validation_error"  # arguments were well-formed but semantically unusable
    RESTRICTED = "restricted"  # the request crosses a permission boundary
    NOT_FOUND = "not_found"
    EXECUTION = "execution_error"  # the operation itself failed
    ENVIRONMENT = "environment_error"  # PatchPilot's environment is broken (not the model's fault)


class ToolError(Exception):
    """An expected, reportable tool failure. `fatal` errors end the run."""

    def __init__(self, code: ToolErrorCode, message: str, *, fatal: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.fatal = fatal


class ToolInput(BaseModel):
    # extra="forbid" also makes the JSON schema say additionalProperties: false.
    model_config = ConfigDict(extra="forbid", frozen=True)


class ToolOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    summary: str
    patch: str
    patch_sha256: str
    stats: PatchStats


@dataclass
class ToolContext:
    workspace: Workspace
    test_runner: TestRunner
    rg_binary: str | None
    submission: Submission | None = field(default=None)


class Tool[InputT: ToolInput, OutputT: ToolOutput](ABC):
    name: ClassVar[str]
    description: ClassVar[str]
    input_model: ClassVar[type[ToolInput]]

    @abstractmethod
    def run(self, args: InputT, ctx: ToolContext) -> OutputT: ...
