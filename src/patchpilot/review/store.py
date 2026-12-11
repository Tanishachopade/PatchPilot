"""On-disk review records for one agent run.

A run saved for review is a private directory (mode 0700) named after the run ID:

    <save-dir>/<run_id>/
        manifest.json    what was submitted: task, source repository, patch fingerprint
        result.json      the full AgentResult (trajectory and metrics)
        patch.diff       the submitted patch, byte for byte
        decisions.jsonl  append-only log of approve / reject / export records

Files are created with O_EXCL and never rewritten; decisions are only ever
appended. Every read refuses symlinks, caps the size, and validates the
content, so a corrupt or tampered file makes the gate refuse rather than guess.
These files are NOT authenticated: anyone who can write them can forge a
decision. The gate protects against accidental or automated export, not against
a malicious user with access to the run directory (see PROJECT_STATUS.md).
"""

from __future__ import annotations

import os
import re
import stat
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from patchpilot.agent.result import AgentResult
from patchpilot.sandbox.patch import MAX_PATCH_BYTES

MANIFEST = "manifest.json"
RESULT = "result.json"
PATCH = "patch.diff"
DECISIONS = "decisions.jsonl"
_MAX_JSON_BYTES = 8 * 1024 * 1024
_MAX_DECISIONS_BYTES = 1024 * 1024
_SHA256 = r"^[0-9a-f]{64}$"
_CREATE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
_APPEND = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class ReviewError(Exception):
    """A review action was refused, or the review records are unusable."""


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RunManifest(_Record):
    format_version: Literal[1] = 1
    run_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    task_id: str
    source_repo: str
    patch_sha256: str = Field(pattern=_SHA256)
    created_at: datetime


class ReviewDecision(_Record):
    action: Literal["approved", "rejected", "exported"]
    patch_sha256: str = Field(pattern=_SHA256)
    reviewer: str = Field(min_length=1, max_length=100)
    note: str = Field(default="", max_length=2000)
    at: datetime
    export_path: str | None = None

    @field_validator("reviewer")
    @classmethod
    def _printable(cls, value: str) -> str:
        if not value.strip() or re.search(r"[\x00-\x1f\x7f]", value):
            raise ValueError("reviewer must be printable text")
        return value


def _write_new(path: Path, data: bytes, mode: int = 0o600) -> None:
    fd = os.open(path, _CREATE, mode)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def read_capped(path: Path, max_bytes: int) -> bytes:
    """Read a regular file without following symlinks; refuse anything larger."""
    try:
        fd = os.open(path, _READ)
    except FileNotFoundError as exc:
        raise ReviewError(f"{path.name} is missing from the run directory") from exc
    except OSError as exc:
        raise ReviewError(f"{path.name} could not be opened safely: {exc.strerror}") from exc
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ReviewError(f"{path.name} is not a regular file")
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ReviewError(f"{path.name} is larger than {max_bytes} bytes")
    return data


class RunStore:
    """Access to one saved run's review directory."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    @classmethod
    def save(
        cls, base_dir: Path, result: AgentResult, source_repo: Path, created_at: datetime
    ) -> RunStore:
        submission = result.submission
        if submission is None:
            raise ReviewError("Only runs that submitted a patch can be saved for review")
        base_dir.mkdir(parents=True, exist_ok=True)
        directory = base_dir / result.run_id
        directory.mkdir(mode=0o700)  # fails if it already exists
        manifest = RunManifest(
            run_id=result.run_id,
            task_id=result.task_id,
            source_repo=str(source_repo.resolve(strict=True)),
            patch_sha256=submission.patch_sha256,
            created_at=created_at,
        )
        _write_new(directory / PATCH, submission.patch.encode("utf-8"))
        _write_new(directory / RESULT, result.model_dump_json(indent=2).encode("utf-8"))
        _write_new(directory / MANIFEST, manifest.model_dump_json(indent=2).encode("utf-8"))
        return cls(directory)

    def manifest(self) -> RunManifest:
        try:
            return RunManifest.model_validate_json(
                read_capped(self.directory / MANIFEST, _MAX_JSON_BYTES)
            )
        except ValidationError as exc:
            raise ReviewError(f"manifest.json is invalid: {exc.error_count()} error(s)") from exc

    def patch_text(self) -> str:
        data = read_capped(self.directory / PATCH, MAX_PATCH_BYTES)
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ReviewError("patch.diff is not valid UTF-8") from exc

    def decisions(self) -> list[ReviewDecision]:
        path = self.directory / DECISIONS
        if not path.exists() and not path.is_symlink():
            return []
        raw = read_capped(path, _MAX_DECISIONS_BYTES)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ReviewError("decisions.jsonl is not valid UTF-8") from exc
        if text and not text.endswith("\n"):
            raise ReviewError("decisions.jsonl ends with an incomplete record")
        records = []
        for number, line in enumerate(text.splitlines(), start=1):
            try:
                records.append(ReviewDecision.model_validate_json(line))
            except ValidationError as exc:
                raise ReviewError(f"decisions.jsonl line {number} is invalid") from exc
        return records

    def append_decision(self, decision: ReviewDecision) -> None:
        line = decision.model_dump_json() + "\n"
        fd = os.open(self.directory / DECISIONS, _APPEND, 0o600)
        with os.fdopen(fd, "ab") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ReviewError("decisions.jsonl is not a regular file")
            handle.write(line.encode("utf-8"))
