"""Benchmark task schema, provenance and dataset loading."""

from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path

import pytest
from pydantic import ValidationError

from patchpilot.evaluation.task import (
    BenchmarkTask,
    DatasetError,
    HistoricalProvenance,
    junit_key,
    load_dataset,
    load_task,
)
from patchpilot.evaluation.task import (
    TestSpec as Spec,
)
from tests.eval_helpers import DATASET, copy_task

TASK = "syn-intervals-merge-003"


def _raw(task_dir: Path) -> dict[str, object]:
    with (task_dir / "task.toml").open("rb") as handle:
        return tomllib.load(handle)


def _edit_toml(task_dir: Path, old: str, new: str) -> None:
    path = task_dir / "task.toml"
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new, 1))


# -- the shipped dataset --------------------------------------------------------------


def test_shipped_dataset_loads_and_is_labelled_synthetic() -> None:
    tasks = load_dataset(DATASET)
    assert len(tasks) == 5
    assert len({t.id for t in tasks}) == 5
    for task in tasks:
        # Every task is synthetic and says so; none claims to be a real issue.
        assert task.task.provenance.kind == "synthetic"
        assert "SYNTHETIC" in (task.directory / "task.toml").read_text()
        assert task.reference_patch is not None
        assert task.hidden_files
        for rel in task.hidden_files:
            assert not (task.repo / rel).exists(), "hidden test visible in the snapshot"


def test_dataset_has_both_splits() -> None:
    dev = load_dataset(DATASET, split="dev")
    heldout = load_dataset(DATASET, split="heldout")
    assert {t.task.split for t in dev} == {"dev"}
    assert {t.task.split for t in heldout} == {"heldout"}
    assert len(dev) + len(heldout) == 5


def test_select_by_id_and_unknown_id() -> None:
    assert [t.id for t in load_dataset(DATASET, task_ids=[TASK])] == [TASK]
    with pytest.raises(DatasetError, match="unknown task id: nope-999"):
        load_dataset(DATASET, task_ids=[TASK, "nope-999"])


def test_missing_tasks_directory(tmp_path: Path) -> None:
    with pytest.raises(DatasetError, match="No tasks directory"):
        load_dataset(tmp_path)


# -- schema ---------------------------------------------------------------------------


def test_schema_rejects_unknown_and_missing_fields() -> None:
    raw = _raw(DATASET / "tasks" / TASK)
    BenchmarkTask.model_validate(raw)
    with pytest.raises(ValidationError):
        BenchmarkTask.model_validate({**raw, "surprise": 1})
    without_expected = {k: v for k, v in raw.items() if k != "expected"}
    with pytest.raises(ValidationError):
        BenchmarkTask.model_validate(without_expected)


@pytest.mark.parametrize("bad_id", ["A-upper", "ab", "-leading", "has space", "x" * 81])
def test_schema_rejects_bad_ids(bad_id: str) -> None:
    raw = _raw(DATASET / "tasks" / TASK)
    with pytest.raises(ValidationError):
        BenchmarkTask.model_validate({**raw, "id": bad_id})


def test_schema_rejects_unknown_split_and_version() -> None:
    raw = _raw(DATASET / "tasks" / TASK)
    with pytest.raises(ValidationError):
        BenchmarkTask.model_validate({**raw, "split": "test"})
    with pytest.raises(ValidationError):
        BenchmarkTask.model_validate({**raw, "schema_version": 2})


@pytest.mark.parametrize(
    "node",
    ["test_x.py", "../test_x.py::t", "/abs/test_x.py::t", "test_x.txt::t", "t.py::a;rm -rf /"],
)
def test_test_spec_rejects_bad_node_ids(node: str) -> None:
    with pytest.raises(ValidationError):
        Spec(fail_to_pass=[node])


def test_test_spec_requires_a_fail_to_pass_test_and_no_duplicates() -> None:
    with pytest.raises(ValidationError):
        Spec(fail_to_pass=[])
    with pytest.raises(ValidationError, match="listed twice"):
        Spec(fail_to_pass=["t.py::a"], pass_to_pass=["t.py::a"])
    Spec(fail_to_pass=["tests/t.py::K::a[1-x]"], pass_to_pass=["t.py::b"])


def test_synthetic_provenance_must_explain_the_method() -> None:
    raw = _raw(DATASET / "tasks" / TASK)
    provenance = dict(raw["provenance"])  # type: ignore[call-overload]
    provenance["method"] = "short"
    with pytest.raises(ValidationError):
        BenchmarkTask.model_validate({**raw, "provenance": provenance})


VALID_HISTORICAL = {
    "kind": "historical",
    "repository_url": "https://example.org/owner/project",
    "upstream_commit": "0123456789abcdef0123456789abcdef01234567",
    "issue_url": "https://example.org/owner/project/issues/1",
    "fix_commit_url": "https://example.org/owner/project/commit/abc",
    "license_spdx": "MIT",
    "license_url": "https://example.org/owner/project/LICENSE",
    "verified_by": "reviewer",
    "verified_on": "2026-01-01",
}


def test_historical_provenance_requires_every_checkable_field() -> None:
    # Placeholder values used only to exercise the schema (example.org is reserved).
    HistoricalProvenance.model_validate(VALID_HISTORICAL)
    for field in [k for k in VALID_HISTORICAL if k != "kind"]:
        partial = {k: v for k, v in VALID_HISTORICAL.items() if k != field}
        with pytest.raises(ValidationError):
            HistoricalProvenance.model_validate(partial)
    with pytest.raises(ValidationError):
        HistoricalProvenance.model_validate({**VALID_HISTORICAL, "upstream_commit": "abc123"})
    with pytest.raises(ValidationError):
        HistoricalProvenance.model_validate({**VALID_HISTORICAL, "issue_url": "not a url"})


def test_provenance_kind_is_required() -> None:
    raw = _raw(DATASET / "tasks" / TASK)
    provenance = {k: v for k, v in raw["provenance"].items() if k != "kind"}  # type: ignore[attr-defined]
    with pytest.raises(ValidationError):
        BenchmarkTask.model_validate({**raw, "provenance": provenance})


# -- directory validation -------------------------------------------------------------


def test_loads_a_valid_copy(tmp_path: Path) -> None:
    task = load_task(copy_task(TASK, tmp_path))
    assert task.id == TASK
    assert task.hidden_files == ["test_hidden_intervals.py"]
    assert "touching" in task.issue.lower() or task.issue.strip()


def test_missing_task_file(tmp_path: Path) -> None:
    directory = copy_task(TASK, tmp_path)
    (directory / "task.toml").unlink()
    with pytest.raises(DatasetError, match=re.escape("missing task.toml")):
        load_task(directory)


def test_invalid_toml(tmp_path: Path) -> None:
    directory = copy_task(TASK, tmp_path)
    (directory / "task.toml").write_text("id = [unclosed")
    with pytest.raises(DatasetError, match="not valid TOML"):
        load_task(directory)


def test_id_must_match_directory(tmp_path: Path) -> None:
    directory = copy_task(TASK, tmp_path)
    directory.rename(directory.parent / "syn-other-999")
    with pytest.raises(DatasetError, match="does not match its directory"):
        load_task(directory.parent / "syn-other-999")


def test_empty_or_missing_issue(tmp_path: Path) -> None:
    directory = copy_task(TASK, tmp_path)
    (directory / "issue.md").write_text("  \n")
    with pytest.raises(DatasetError, match=re.escape("issue.md is empty")):
        load_task(directory)
    (directory / "issue.md").unlink()
    with pytest.raises(DatasetError, match=re.escape("issue.md is missing")):
        load_task(directory)


def test_hidden_test_must_not_be_in_the_snapshot(tmp_path: Path) -> None:
    directory = copy_task(TASK, tmp_path)
    (directory / "repo" / "test_hidden_intervals.py").write_text("leak = 1\n")
    with pytest.raises(DatasetError, match="would be visible"):
        load_task(directory)


def test_hidden_symlink_is_rejected(tmp_path: Path) -> None:
    directory = copy_task(TASK, tmp_path)
    (tmp_path / "outside.py").write_text("x = 1\n")
    os.symlink(tmp_path / "outside.py", directory / "hidden_tests" / "test_link.py")
    with pytest.raises(DatasetError, match="is a symlink"):
        load_task(directory)


def test_hidden_directory_must_exist_and_be_non_empty(tmp_path: Path) -> None:
    directory = copy_task(TASK, tmp_path)
    (directory / "hidden_tests" / "test_hidden_intervals.py").unlink()
    with pytest.raises(DatasetError, match="contains no files"):
        load_task(directory)


def test_listed_test_file_must_exist(tmp_path: Path) -> None:
    directory = copy_task(TASK, tmp_path)
    _edit_toml(directory, '"test_intervals.py::test_disjoint"', '"test_gone.py::test_disjoint"')
    with pytest.raises(DatasetError, match=re.escape("test_gone.py is neither hidden nor in repo")):
        load_task(directory)


def test_fail_to_pass_needs_a_hidden_test(tmp_path: Path) -> None:
    directory = copy_task(TASK, tmp_path)
    text = (directory / "task.toml").read_text()
    head = text[: text.index("[tests]")]
    tail = text[text.index("[expected]") :]
    tests = '[tests]\nfail_to_pass = ["test_intervals.py::test_disjoint"]\n\n'
    (directory / "task.toml").write_text(head + tests + tail)
    with pytest.raises(DatasetError, match="must come from a hidden test file"):
        load_task(directory)


def test_public_test_file_must_exist(tmp_path: Path) -> None:
    directory = copy_task(TASK, tmp_path)
    (directory / "repo" / "test_intervals.py").unlink()
    with pytest.raises(DatasetError, match=re.escape("public test file test_intervals.py")):
        load_task(directory)


def test_reference_patch_must_pass_the_patch_policy(tmp_path: Path) -> None:
    directory = copy_task(TASK, tmp_path)
    (directory / "reference.patch").write_text(
        "diff --git a/../escape.py b/../escape.py\n--- a/../escape.py\n+++ b/../escape.py\n"
        "@@ -1 +1 @@\n-a\n+b\n"
    )
    with pytest.raises(DatasetError, match="fails the patch policy"):
        load_task(directory)


def test_all_problems_are_reported_together(tmp_path: Path) -> None:
    directory = copy_task(TASK, tmp_path)
    (directory / "issue.md").write_text("")
    (directory / "repo" / "test_intervals.py").unlink()
    with pytest.raises(DatasetError) as info:
        load_task(directory)
    message = str(info.value)
    assert "issue.md is empty" in message
    assert "public test file" in message


def test_broken_task_fails_the_whole_dataset_load(tmp_path: Path) -> None:
    copy_task(TASK, tmp_path)
    broken = copy_task("syn-stats-median-005", tmp_path)
    (broken / "issue.md").unlink()
    with pytest.raises(DatasetError, match="syn-stats-median-005"):
        load_dataset(tmp_path)


@pytest.mark.parametrize(
    ("node", "key"),
    [
        ("test_x.py::test_a", "test_x::test_a"),
        ("tests/test_x.py::test_a", "tests.test_x::test_a"),
        ("tests/test_x.py::TestK::test_b[1]", "tests.test_x.TestK::test_b[1]"),
    ],
)
def test_junit_key(node: str, key: str) -> None:
    assert junit_key(node) == key
