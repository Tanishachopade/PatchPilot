"""Grading a proposed patch with the task's hidden tests.

Trust boundaries (see docs/evaluation.md):
- The system under test never sees the hidden tests: they live outside `repo/`
  and are copied into a *fresh* copy of the snapshot only here, after the run.
- The patch is untrusted. It must pass the Phase 3 patch policy, must not touch
  test infrastructure (conftest.py, pytest/tox/setup config, sitecustomize), and
  must apply cleanly. Test files named in the task's test lists are restored to
  their original content (hidden files are written last), so a patch cannot
  edit the tests that grade it.
- The tests run in the hardened Docker sandbox. Each listed test must appear in
  the JUnit report as passed; a missing test counts as not passed. The patched
  code still runs in the same process as the tests, so a deliberately malicious
  patch could tamper with pytest itself. That residual risk is documented, and
  every patch still goes through human review before it can be exported.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict

from patchpilot.evaluation.task import LoadedTask, junit_key
from patchpilot.observability.tracing import span
from patchpilot.sandbox.docker_runner import TestRunner, TestRunnerError, TestStatus
from patchpilot.sandbox.patch import PatchPolicyError, validate_patch
from patchpilot.sandbox.paths import PathViolation, resolve_inside
from patchpilot.sandbox.safe_fs import write_regular_file
from patchpilot.sandbox.workspace import Workspace, WorkspaceError

# Files that change how pytest or Python start up. A patch touching any of them
# could change the verdict without fixing anything, so it is not graded.
PROTECTED_FILE_NAMES = frozenset(
    {"conftest.py", "pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml",
     "sitecustomize.py", "usercustomize.py"}
)  # fmt: skip
MAX_EVALUATOR_OUTPUT_CHARS = 20_000

TestOutcomeLabel = Literal["passed", "failed", "error", "skipped", "missing"]
GradeStage = Literal[
    "no_patch",
    "invalid_patch",
    "protected_paths",
    "does_not_apply",
    "test_environment_error",
    "tests_ran",
]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TestVerdict(_Model):
    node_id: str
    outcome: TestOutcomeLabel

    @property
    def passed(self) -> bool:
        return self.outcome == "passed"


class GradeResult(_Model):
    stage: GradeStage
    detail: str = ""
    patch_valid: bool | None = None  # None: no patch to judge
    patch_applies: bool | None = None
    touched_files: list[str] = []
    protected_files_touched: list[str] = []
    test_files_reset: list[str] = []
    test_status: TestStatus | None = None
    fail_to_pass: list[TestVerdict] = []
    pass_to_pass: list[TestVerdict] = []
    duration_s: float = 0.0
    # Evaluator-only: stored for analysis, never shown to the system under test.
    output_tail: str = ""

    @property
    def tests_ran(self) -> bool:
        return self.stage == "tests_ran"

    @property
    def resolved(self) -> bool:
        return (
            self.tests_ran
            and self.test_status is not TestStatus.TIMEOUT
            and all(v.passed for v in self.fail_to_pass)
            and all(v.passed for v in self.pass_to_pass)
        )

    @property
    def regression(self) -> bool | None:
        """A previously passing test no longer passes. None when tests did not run."""
        if not self.tests_ran:
            return None
        return any(not v.passed for v in self.pass_to_pass)

    @property
    def hidden_passed(self) -> int | None:
        if not self.tests_ran:
            return None
        return sum(v.passed for v in [*self.fail_to_pass, *self.pass_to_pass])

    @property
    def hidden_total(self) -> int:
        return len(self.fail_to_pass) + len(self.pass_to_pass)


def protected_paths(files: list[str]) -> list[str]:
    return [f for f in files if PurePosixPath(f).name in PROTECTED_FILE_NAMES]


def grade(
    task: LoadedTask,
    patch: str | None,
    runner: TestRunner,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> GradeResult:
    """Grade `patch` (None = no patch was produced) against the task's hidden tests."""
    # Only the verdict is traced; hidden test names and output stay in the grade record.
    with span("patchpilot.eval.grade", {"patchpilot.task_id": task.id}) as grade_span:
        result = _grade(task, patch, runner, clock)
        grade_span.set(
            {
                "patchpilot.grade.stage": result.stage,
                "patchpilot.grade.patch_valid": result.patch_valid,
                "patchpilot.grade.resolved": result.resolved,
                # The rest exist only when the hidden tests actually ran.
                "patchpilot.grade.regression": result.regression,
                "patchpilot.grade.hidden_passed": result.hidden_passed,
                "patchpilot.grade.hidden_total": result.hidden_total if result.tests_ran else None,
                "patchpilot.grade.duration_s": result.duration_s if result.tests_ran else None,
            }
        )
        return result


def _grade(
    task: LoadedTask, patch: str | None, runner: TestRunner, clock: Callable[[], float]
) -> GradeResult:
    started = clock()
    if patch is None:
        return GradeResult(stage="no_patch", detail="No patch was submitted")
    try:
        checked = validate_patch(patch)
    except PatchPolicyError as exc:
        return GradeResult(stage="invalid_patch", detail=str(exc), patch_valid=False)
    touched = checked.paths
    protected = protected_paths(touched)
    if protected:
        return GradeResult(
            stage="protected_paths",
            detail="The patch changes test infrastructure; it is not graded",
            patch_valid=True,
            touched_files=touched,
            protected_files_touched=protected,
        )
    result = _run_hidden_tests(task, patch, runner)
    return result.model_copy(
        update={
            "patch_valid": True,
            "touched_files": touched,
            "duration_s": round(clock() - started, 3),
        }
    )


def _run_hidden_tests(task: LoadedTask, patch: str | None, runner: TestRunner) -> GradeResult:
    """Fresh copy of the snapshot -> apply patch -> restore and inject tests -> run."""
    spec = task.task.tests
    fresh = Workspace.create(task.repo)
    try:
        if patch is not None:
            try:
                fresh.apply_patch(patch)
            except WorkspaceError as exc:
                return GradeResult(stage="does_not_apply", detail=str(exc), patch_applies=False)
        try:
            reset = _restore_and_inject_tests(task, fresh.root, patched=patch is not None)
        except (PathViolation, OSError) as exc:
            return GradeResult(
                stage="invalid_patch",
                detail=f"Cannot place the evaluation tests: {exc}",
                patch_applies=True,
            )
        nodes = [*spec.fail_to_pass, *spec.pass_to_pass]
        try:
            run = runner.run(fresh.root, nodes)
        except TestRunnerError as exc:
            return GradeResult(stage="test_environment_error", detail=str(exc), patch_applies=True)
        outcomes = run.test_outcomes

        def verdicts(node_ids: list[str]) -> list[TestVerdict]:
            return [
                TestVerdict(node_id=n, outcome=outcomes.get(junit_key(n), "missing"))
                for n in node_ids
            ]

        return GradeResult(
            stage="tests_ran",
            detail=run.note,
            patch_applies=True if patch is not None else None,
            test_files_reset=reset,
            test_status=run.status,
            fail_to_pass=verdicts(spec.fail_to_pass),
            pass_to_pass=verdicts(spec.pass_to_pass),
            output_tail=run.output_tail[-MAX_EVALUATOR_OUTPUT_CHARS:],
        )
    finally:
        fresh.cleanup()


def _restore_and_inject_tests(task: LoadedTask, root: Path, *, patched: bool) -> list[str]:
    """Put back the snapshot's version of every test file the task's tests use, then
    write the hidden test files. Returns the snapshot test files a patch had changed."""
    spec = task.task.tests
    hidden = set(task.hidden_files)
    test_files = sorted({n.split("::", 1)[0] for n in [*spec.fail_to_pass, *spec.pass_to_pass]})
    reset: list[str] = []
    for rel in test_files:
        if rel in hidden:
            continue
        original = (task.repo / rel).read_bytes()
        target = resolve_inside(root, rel)
        if patched and (not target.is_file() or target.read_bytes() != original):
            reset.append(rel)
        write_regular_file(root, target, original, mode=0o644, create_new=not target.exists())
    for rel in task.hidden_files:
        data = (task.hidden_dir / rel).read_bytes()
        target = resolve_inside(root, rel)
        write_regular_file(root, target, data, mode=0o644, create_new=not target.exists())
    return reset


class VerificationReport(_Model):
    task_id: str
    ok: bool
    problems: list[str]
    unpatched: GradeResult
    reference: GradeResult | None


def verify_task(task: LoadedTask, runner: TestRunner) -> VerificationReport:
    """Check with real test runs that the task measures what it claims:
    every fail_to_pass test fails on the snapshot and every pass_to_pass test
    passes there; with the reference fix (if any), every listed test passes."""
    problems: list[str] = []
    unpatched = _run_hidden_tests(task, None, runner)
    if not unpatched.tests_ran:
        problems.append(f"unpatched snapshot: tests did not run ({unpatched.detail})")
    else:
        problems += [
            f"fail_to_pass test {v.node_id} already passes without a fix"
            for v in unpatched.fail_to_pass
            if v.passed
        ]
        problems += [
            f"fail_to_pass test {v.node_id} is {v.outcome} (expected a real failure)"
            for v in unpatched.fail_to_pass
            if v.outcome in ("missing", "skipped")
        ]
        problems += [
            f"pass_to_pass test {v.node_id} is {v.outcome} without a fix"
            for v in unpatched.pass_to_pass
            if not v.passed
        ]
    reference = None
    if task.reference_patch is not None:
        reference = grade(task, task.reference_patch, runner)
        if not reference.resolved:
            failing = [v.node_id for v in [*reference.fail_to_pass, *reference.pass_to_pass]
                       if not v.passed]  # fmt: skip
            problems.append(
                f"reference patch does not resolve the task ({reference.stage}: "
                f"{reference.detail or ', '.join(failing)})"
            )
    return VerificationReport(
        task_id=task.id,
        ok=not problems,
        problems=problems,
        unpatched=unpatched,
        reference=reference,
    )
