"""Hidden-test grading: patch checks, test-file protection, verdicts and task verification.

Uses LocalPytestRunner (host pytest on the project's own synthetic tasks) so the
real grading logic runs without Docker; the Docker path is covered by the
integration tests.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from patchpilot.evaluation.grader import GradeResult, grade, protected_paths, verify_task
from patchpilot.evaluation.grader import TestVerdict as Verdict
from patchpilot.evaluation.task import load_task
from patchpilot.sandbox.docker_runner import TestRunnerError as RunnerError
from patchpilot.sandbox.docker_runner import TestStatus as Status
from patchpilot.sandbox.workspace import Workspace
from tests.eval_helpers import DEV_TASKS, LocalPytestRunner, copy_task, loaded
from tests.helpers import FakeTestRunner, fake_result

INTERVALS = "syn-intervals-merge-003"
BOOL = "syn-settings-parse-bool-004"


def _patch_for(task_name: str, edits: dict[str, tuple[str, str]]) -> str:
    """Build a real git patch by editing a private copy of the task snapshot."""
    task = loaded(task_name)
    ws = Workspace.create(task.repo)
    try:
        for rel, (old, new) in edits.items():
            path = ws.root / rel
            text = path.read_text() if path.exists() else ""
            assert old in text
            path.write_text(text.replace(old, new, 1) if old else new)
        return ws.diff()
    finally:
        ws.cleanup()


def _grade(task_name: str, patch: str | None) -> tuple[GradeResult, LocalPytestRunner]:
    runner = LocalPytestRunner(grading=True)
    return grade(loaded(task_name), patch, runner), runner


@pytest.mark.parametrize("name", DEV_TASKS)
def test_reference_patch_resolves(name: str) -> None:
    task = loaded(name)
    result, _ = _grade(name, task.reference_patch)
    assert result.stage == "tests_ran"
    assert result.resolved
    assert result.regression is False
    assert result.hidden_passed == result.hidden_total > 0


def test_no_patch() -> None:
    result, runner = _grade(INTERVALS, None)
    assert result.stage == "no_patch"
    assert not result.resolved
    assert result.patch_valid is None
    assert result.regression is None
    assert runner.calls == []


def test_unpatched_snapshot_fails_the_fail_to_pass_tests() -> None:
    report = verify_task(loaded(INTERVALS), LocalPytestRunner(grading=True))
    assert report.ok, report.problems
    assert all(not v.passed for v in report.unpatched.fail_to_pass)
    assert all(v.passed for v in report.unpatched.pass_to_pass)


def test_invalid_patch_is_not_graded() -> None:
    result, runner = _grade(INTERVALS, "this is not a diff\n")
    assert result.stage == "invalid_patch"
    assert result.patch_valid is False
    assert not result.resolved
    assert runner.calls == []


def test_patch_touching_test_infrastructure_is_not_graded() -> None:
    patch = _patch_for(INTERVALS, {"conftest.py": ("", "import pytest\n")})
    result, runner = _grade(INTERVALS, patch)
    assert result.stage == "protected_paths"
    assert result.protected_files_touched == ["conftest.py"]
    assert not result.resolved
    assert runner.calls == []


@pytest.mark.parametrize(
    "path",
    ["conftest.py", "sub/conftest.py", "pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml",
     "sitecustomize.py", "usercustomize.py"],
)  # fmt: skip
def test_protected_names(path: str) -> None:
    assert protected_paths([path, "src/ok.py"]) == [path]


def test_patch_that_does_not_apply() -> None:
    patch = _patch_for(INTERVALS, {"intervals.py": ("start < result", "start <= result")})
    stale = patch.replace("start < result[-1][1]", "start < result[-1][99]")
    result, runner = _grade(INTERVALS, stale)
    assert result.stage == "does_not_apply"
    assert result.patch_applies is False
    assert not result.resolved
    assert runner.calls == []


def test_patch_that_rewrites_a_listed_public_test_is_reset_before_grading() -> None:
    # A "fix" that only edits the public test so it passes: the test file is put back.
    patch = _patch_for(
        INTERVALS,
        {
            "test_intervals.py": (
                "def test_disjoint",
                "def _gone():\n    pass\n\n\ndef test_disjoint",
            )
        },
    )
    result, _ = _grade(INTERVALS, patch)
    assert result.stage == "tests_ran"
    assert result.test_files_reset == ["test_intervals.py"]
    assert not result.resolved  # the bug is still there


def test_patch_cannot_plant_a_file_with_a_hidden_test_name() -> None:
    fake = (
        "def test_touching_intervals_merge():\n    pass\n\n\n"
        "def test_chain_of_touching():\n    pass\n"
    )
    patch = _patch_for(INTERVALS, {"test_hidden_intervals.py": ("", fake)})
    result, runner = _grade(INTERVALS, patch)
    # The real hidden file overwrites the planted one, so the bug is still caught.
    assert result.stage == "tests_ran"
    assert not result.resolved
    graded_files = runner.calls[0][2]
    assert "test_hidden_intervals.py" in graded_files
    assert not all(v.passed for v in result.fail_to_pass)


def test_regression_is_detected() -> None:
    # Fixes the reported bug but breaks the "invalid values still raise" behaviour.
    patch = _patch_for(
        BOOL,
        {
            "settings/values.py": (
                "    if value in _TRUE:\n        return True\n    if value in _FALSE:\n"
                '        return False\n    raise ValueError(f"not a boolean: {value!r}")',
                "    value = value.strip().lower()\n    return value not in _FALSE",
            )
        },
    )
    result, _ = _grade(BOOL, patch)
    assert result.stage == "tests_ran"
    assert all(v.passed for v in result.fail_to_pass)
    assert result.regression is True
    assert not result.resolved


def test_hidden_tests_are_only_present_in_the_grading_copy() -> None:
    task = loaded(INTERVALS)
    result, runner = _grade(INTERVALS, task.reference_patch)
    assert result.resolved
    (root, targets, files) = runner.calls[0]
    assert "test_hidden_intervals.py" in files
    assert targets == [*task.task.tests.fail_to_pass, *task.task.tests.pass_to_pass]
    assert not root.exists()  # the grading copy is removed afterwards
    assert not (task.repo / "test_hidden_intervals.py").exists()


def test_test_environment_error() -> None:
    runner = LocalPytestRunner(error=RunnerError("image missing"))
    result = grade(loaded(INTERVALS), loaded(INTERVALS).reference_patch, runner)
    assert result.stage == "test_environment_error"
    assert "image missing" in result.detail
    assert not result.resolved


def test_missing_tests_count_as_not_passed() -> None:
    # A runner that reports success but no per-test outcomes cannot resolve anything.
    runner = FakeTestRunner(default=fake_result(Status.PASSED))
    result = grade(loaded(INTERVALS), loaded(INTERVALS).reference_patch, runner)
    assert result.stage == "tests_ran"
    assert {v.outcome for v in [*result.fail_to_pass, *result.pass_to_pass]} == {"missing"}
    assert not result.resolved


def test_timeout_is_never_resolved() -> None:
    task = loaded(INTERVALS)
    every_pass = {
        k: "passed"
        for k in ("test_hidden_intervals::test_touching_intervals_merge",
                  "test_hidden_intervals::test_chain_of_touching",
                  "test_hidden_intervals::test_empty", "test_hidden_intervals::test_nested",
                  "test_intervals::test_disjoint")
    }  # fmt: skip
    timed_out = fake_result(Status.TIMEOUT).model_copy(update={"test_outcomes": every_pass})
    result = grade(task, task.reference_patch, FakeTestRunner(default=timed_out))
    assert all(v.passed for v in result.fail_to_pass)
    assert not result.resolved


def test_grade_result_properties() -> None:
    passed = Verdict(node_id="t.py::a", outcome="passed")
    failed = Verdict(node_id="t.py::b", outcome="failed")
    ran = GradeResult(stage="tests_ran", fail_to_pass=[passed], pass_to_pass=[failed])
    assert ran.regression is True and not ran.resolved
    assert ran.hidden_passed == 1 and ran.hidden_total == 2
    not_ran = GradeResult(stage="no_patch")
    assert not_ran.regression is None and not_ran.hidden_passed is None


def test_verify_task_catches_a_task_whose_tests_do_not_measure_the_bug(tmp_path: Path) -> None:
    directory = copy_task(INTERVALS, tmp_path)
    # Fix the bug in the snapshot itself: the fail_to_pass tests now pass without a fix.
    source = directory / "repo" / "intervals.py"
    source.write_text(source.read_text().replace("start < result", "start <= result"))
    (directory / "reference.patch").unlink()
    report = verify_task(load_task(directory), LocalPytestRunner(grading=True))
    assert not report.ok
    assert any("already passes without a fix" in p for p in report.problems)


def test_verify_task_catches_a_wrong_reference_patch(tmp_path: Path) -> None:
    directory = copy_task(BOOL, tmp_path)
    (directory / "reference.patch").write_text(
        _patch_for(BOOL, {"settings/values.py": ("_TRUE = {", '_TRUE = {"y", ')})
    )
    report = verify_task(load_task(directory), LocalPytestRunner(grading=True))
    assert not report.ok
    assert any("reference patch does not resolve" in p for p in report.problems)
