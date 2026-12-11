"""Benchmark task format, loading and static validation.

A task is a directory with a fixed layout:

    evaluation_data/tasks/<task_id>/
        task.toml        metadata, provenance, licence, test specification
        issue.md         the issue text (the only task text the agent and baseline see)
        repo/            the repository snapshot the agent works on (copied, never modified)
        hidden_tests/    evaluator-only test files, injected at the same relative paths
                         into a *fresh* copy only after the system under test has finished
        reference.patch  optional known fix (never shown to any system)

Only `repo/` and `issue.md` ever reach the system under test. Static validation
here checks the format and the separation (hidden test files must not exist in
the snapshot); `grader.verify_task` checks behaviour with Docker (the hidden
fail-to-pass tests fail on the snapshot and pass with the reference fix).
"""

from __future__ import annotations

import datetime as dt
import re
import tomllib
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, ValidationError, model_validator

from patchpilot.sandbox.patch import PatchPolicyError, validate_patch
from patchpilot.sandbox.paths import PROTECTED_NAMES, PathViolation, normalize_relative

TASK_FILE = "task.toml"
ISSUE_FILE = "issue.md"
REPO_DIR = "repo"
HIDDEN_DIR = "hidden_tests"
REFERENCE_PATCH = "reference.patch"
MAX_ISSUE_CHARS = 50_000
MAX_HIDDEN_FILE_BYTES = 512 * 1024

_TASK_ID = r"^[a-z0-9][a-z0-9._-]{2,79}$"
# Same conservative node-ID grammar as the run_tests tool: never starts with '-'.
_NODE_ID = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./-]*\.py(::[A-Za-z0-9_.\[\] -]+)+$")
_SHA1 = r"^[0-9a-f]{40}$"


class DatasetError(Exception):
    """A task or dataset cannot be loaded."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SyntheticProvenance(_Model):
    """A task written for PatchPilot. It is NOT a real issue from any project."""

    kind: Literal["synthetic"]
    author: str = Field(min_length=1, max_length=200)
    created: dt.date
    method: str = Field(min_length=10, max_length=2000, description="How the bug was made")


class HistoricalProvenance(_Model):
    """A real issue from a public repository. Every field must be checkable."""

    kind: Literal["historical"]
    repository_url: HttpUrl
    upstream_commit: str = Field(pattern=_SHA1, description="Snapshot commit (before the fix)")
    issue_url: HttpUrl
    fix_commit_url: HttpUrl
    license_spdx: str = Field(min_length=2, max_length=60)
    license_url: HttpUrl
    verified_by: str = Field(min_length=1, max_length=200)
    verified_on: dt.date


Provenance = Annotated[SyntheticProvenance | HistoricalProvenance, Field(discriminator="kind")]


class TestSpec(_Model):
    """Which tests decide resolution. Node IDs are pytest IDs relative to the repo root."""

    # Agent-visible test files in repo/ (documentation for humans; run_tests runs them).
    public: list[str] = Field(default_factory=list)
    fail_to_pass: list[str] = Field(min_length=1)
    pass_to_pass: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_ids(self) -> TestSpec:
        for node in [*self.fail_to_pass, *self.pass_to_pass]:
            if not _NODE_ID.fullmatch(node):
                raise ValueError(f"invalid pytest node ID: {node!r}")
        both = [*self.fail_to_pass, *self.pass_to_pass]
        if len(set(both)) != len(both):
            raise ValueError("a test is listed twice (or in both fail_to_pass and pass_to_pass)")
        return self


class Expected(_Model):
    behavior: str = Field(min_length=10, max_length=4000)


class BenchmarkTask(_Model):
    schema_version: Literal[1] = 1
    id: str = Field(pattern=_TASK_ID)
    title: str = Field(min_length=5, max_length=200)
    split: Literal["dev", "heldout"]
    license: str = Field(min_length=3, max_length=500)
    provenance: Provenance
    tests: TestSpec
    expected: Expected


class LoadedTask(_Model):
    """A validated task plus the locations of its files."""

    task: BenchmarkTask
    directory: Path
    issue: str
    reference_patch: str | None
    hidden_files: list[str]  # repo-relative POSIX paths

    @property
    def id(self) -> str:
        return self.task.id

    @property
    def repo(self) -> Path:
        return self.directory / REPO_DIR

    @property
    def hidden_dir(self) -> Path:
        return self.directory / HIDDEN_DIR


def junit_key(node_id: str) -> str:
    """The `classname::name` key pytest's JUnit report uses for a node ID.

    `tests/test_x.py::TestK::test_b[1]` -> `tests.test_x.TestK::test_b[1]`
    (checked against the sandbox's pytest).
    """
    path, *parts = node_id.split("::")
    module = path.removesuffix(".py").replace("/", ".")
    return "::".join([".".join([module, *parts[:-1]]), parts[-1]])


def load_task(directory: Path) -> LoadedTask:
    """Load and statically validate one task directory. Raises DatasetError."""
    problems: list[str] = []
    try:
        with (directory / TASK_FILE).open("rb") as handle:
            raw = tomllib.load(handle)
        task = BenchmarkTask.model_validate(raw)
    except FileNotFoundError as exc:
        raise DatasetError(f"{directory.name}: missing {TASK_FILE}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise DatasetError(f"{directory.name}: {TASK_FILE} is not valid TOML: {exc}") from exc
    except ValidationError as exc:
        raise DatasetError(f"{directory.name}: invalid {TASK_FILE}:\n{exc}") from exc

    if task.id != directory.name:
        problems.append(f"task id {task.id!r} does not match its directory name")
    issue = _read_text(directory / ISSUE_FILE, problems)
    if issue is not None and not issue.strip():
        problems.append(f"{ISSUE_FILE} is empty")
    if issue is not None and len(issue) > MAX_ISSUE_CHARS:
        problems.append(f"{ISSUE_FILE} is longer than {MAX_ISSUE_CHARS} characters")
    repo = directory / REPO_DIR
    if not repo.is_dir() or repo.is_symlink():
        problems.append(f"{REPO_DIR}/ is missing or not a directory")
    hidden = _hidden_files(directory / HIDDEN_DIR, problems)

    for rel in hidden:
        if (repo / rel).exists() or (repo / rel).is_symlink():
            problems.append(f"hidden test {rel} also exists in {REPO_DIR}/ (it would be visible)")
    for node in [*task.tests.fail_to_pass, *task.tests.pass_to_pass]:
        file_part = node.split("::", 1)[0]
        if file_part not in hidden and not (repo / file_part).is_file():
            problems.append(f"test {node}: file {file_part} is neither hidden nor in {REPO_DIR}/")
    if not any(node.split("::", 1)[0] in hidden for node in task.tests.fail_to_pass):
        problems.append("at least one fail_to_pass test must come from a hidden test file")
    for rel in task.tests.public:
        if not (repo / rel).is_file():
            problems.append(f"public test file {rel} is not in {REPO_DIR}/")

    reference = None
    if (directory / REFERENCE_PATCH).exists():
        reference = _read_text(directory / REFERENCE_PATCH, problems)
        if reference is not None:
            try:
                validate_patch(reference)
            except PatchPolicyError as exc:
                problems.append(f"{REFERENCE_PATCH} fails the patch policy: {exc}")

    if problems:
        raise DatasetError(f"{task.id}: " + "; ".join(problems))
    assert issue is not None
    return LoadedTask(
        task=task, directory=directory, issue=issue, reference_patch=reference, hidden_files=hidden
    )


def load_dataset(
    root: Path, *, task_ids: list[str] | None = None, split: str | None = None
) -> list[LoadedTask]:
    """Load tasks from `root/tasks`, optionally filtered. Every problem is reported."""
    tasks_dir = root / "tasks"
    if not tasks_dir.is_dir():
        raise DatasetError(f"No tasks directory at {tasks_dir}")
    loaded: list[LoadedTask] = []
    problems: list[str] = []
    for directory in sorted(p for p in tasks_dir.iterdir() if p.is_dir()):
        if task_ids is not None and directory.name not in task_ids:
            continue
        try:
            task = load_task(directory)
        except DatasetError as exc:
            problems.append(str(exc))
            continue
        if split is None or task.task.split == split:
            loaded.append(task)
    if task_ids is not None:
        missing = sorted(set(task_ids) - {t.id for t in loaded} - _named_in(problems))
        problems.extend(f"unknown task id: {name}" for name in missing)
    if problems:
        raise DatasetError("\n".join(problems))
    return loaded


def _named_in(problems: list[str]) -> set[str]:
    return {p.split(":", 1)[0] for p in problems}


def _read_text(path: Path, problems: list[str]) -> str | None:
    if path.is_symlink() or not path.is_file():
        problems.append(f"{path.name} is missing or not a regular file")
        return None
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        problems.append(f"{path.name} is not valid UTF-8")
        return None


def _hidden_files(hidden_dir: Path, problems: list[str]) -> list[str]:
    if not hidden_dir.is_dir() or hidden_dir.is_symlink():
        problems.append(f"{HIDDEN_DIR}/ is missing or not a directory")
        return []
    found: list[str] = []
    for path in sorted(hidden_dir.rglob("*")):
        rel = path.relative_to(hidden_dir).as_posix()
        if "__pycache__" in path.parts or path.suffix in (".pyc", ".pyo"):
            continue
        if path.is_symlink():
            problems.append(f"hidden test path {rel} is a symlink")
        elif path.is_dir():
            continue
        elif not path.is_file():
            problems.append(f"hidden test path {rel} is not a regular file")
        elif path.stat().st_size > MAX_HIDDEN_FILE_BYTES:
            problems.append(f"hidden test file {rel} is too large")
        else:
            try:
                normalize_relative(rel)
            except PathViolation as exc:
                problems.append(f"hidden test path {rel} is unsafe: {exc}")
                continue
            if any(part in PROTECTED_NAMES for part in Path(rel).parts):
                problems.append(f"hidden test path {rel} uses a protected name")
                continue
            found.append(rel)
    if not found:
        problems.append(f"{HIDDEN_DIR}/ contains no files")
    return found
