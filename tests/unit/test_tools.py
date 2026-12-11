"""Unit tests for the six tools, each through the registry so validation is exercised too."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from patchpilot.llm.types import ToolCallBlock
from patchpilot.sandbox import docker_runner as dr
from patchpilot.sandbox.workspace import Workspace
from patchpilot.tools.base import ToolContext
from patchpilot.tools.registry import InvalidCall, ToolExecution, build_registry
from tests.helpers import FakeTestRunner, fake_result, make_context

REGISTRY = build_registry()
needs_rg = pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not installed")


def call(ctx: ToolContext, name: str, **arguments: Any) -> ToolExecution:
    checked = REGISTRY.validate(ToolCallBlock(id="c1", name=name, arguments=arguments))
    assert not isinstance(checked, InvalidCall), checked
    return REGISTRY.execute(checked, ctx)


def invalid(name: str, **arguments: Any) -> InvalidCall:
    checked = REGISTRY.validate(ToolCallBlock(id="c1", name=name, arguments=arguments))
    assert isinstance(checked, InvalidCall)
    return checked


def ok(execution: ToolExecution) -> dict[str, Any]:
    assert execution.status == "ok", execution
    assert execution.output is not None
    return execution.output


@pytest.fixture
def ctx(workspace: Workspace) -> ToolContext:
    return make_context(workspace)


# -- list_files ----------------------------------------------------------------------------


def test_list_files_lists_repository_and_hides_git(ctx: ToolContext) -> None:
    out = ok(call(ctx, "list_files"))
    assert out["path"] == "."
    assert "calculator.py" in out["entries"]
    assert "test_calculator.py" in out["entries"]
    assert not any(e.startswith(".git") for e in out["entries"])


def test_list_files_marks_dirs_and_symlinks_and_respects_depth(ctx: ToolContext) -> None:
    root = ctx.workspace.root
    (root / "pkg" / "deep").mkdir(parents=True)
    (root / "pkg" / "deep" / "x.py").write_text("")
    os.symlink("/etc", root / "etc_link")
    out = ok(call(ctx, "list_files", max_depth=1))
    assert "pkg/" in out["entries"]
    assert "etc_link@" in out["entries"]
    assert "pkg/deep/x.py" not in out["entries"]
    deep = ok(call(ctx, "list_files", path="pkg", max_depth=3))
    assert "pkg/deep/x.py" in deep["entries"]


def test_list_files_does_not_follow_symlinked_directories(ctx: ToolContext) -> None:
    os.symlink("/etc", ctx.workspace.root / "etc_link")
    out = ok(call(ctx, "list_files", max_depth=5))
    assert not any(e.startswith("etc_link/") for e in out["entries"])


def test_list_files_truncates(ctx: ToolContext) -> None:
    out = ok(call(ctx, "list_files", max_entries=1))
    assert len(out["entries"]) == 1
    assert out["truncated"] is True


@pytest.mark.parametrize(
    ("path", "code"),
    [
        ("../", "restricted"),
        (".git", "restricted"),
        ("missing", "not_found"),
        ("calculator.py", "validation_error"),
    ],
)
def test_list_files_errors(ctx: ToolContext, path: str, code: str) -> None:
    result = call(ctx, "list_files", path=path)
    assert (result.status, result.error_code) == ("error", code)


def test_list_files_rejects_out_of_range_arguments() -> None:
    assert invalid("list_files", max_depth=0).code == "invalid_arguments"
    assert invalid("list_files", max_entries=5000).code == "invalid_arguments"
    assert invalid("list_files", unexpected=True).code == "invalid_arguments"


# -- read_file -----------------------------------------------------------------------------


def test_read_file_returns_content_and_line_range(ctx: ToolContext) -> None:
    out = ok(call(ctx, "read_file", path="calculator.py"))
    assert "return a - b" in out["content"]
    assert out["start_line"] == 1
    assert out["end_line"] == out["total_lines"]
    part = ok(call(ctx, "read_file", path="calculator.py", start_line=2, end_line=3))
    assert (part["start_line"], part["end_line"]) == (2, 3)
    assert part["truncated"] is True


def test_read_file_caps_lines_per_read(ctx: ToolContext) -> None:
    (ctx.workspace.root / "big.py").write_text("".join(f"x{i} = {i}\n" for i in range(1200)))
    out = ok(call(ctx, "read_file", path="big.py"))
    assert out["end_line"] == 500
    assert out["truncated"] is True


def test_read_file_rejects_symlink_escape(ctx: ToolContext, tmp_path: Path) -> None:
    secret = tmp_path / "host_secret.txt"
    secret.write_text("TOKEN=abc\n")
    os.symlink(secret, ctx.workspace.root / "leak.txt")
    result = call(ctx, "read_file", path="leak.txt")
    assert (result.status, result.error_code) == ("error", "restricted")
    assert "TOKEN" not in json.dumps(result.model_dump())


@pytest.mark.parametrize(
    ("path", "code"),
    [
        ("../../etc/passwd", "restricted"),
        ("/etc/passwd", "restricted"),
        (".git/HEAD", "restricted"),
        ("nope.py", "not_found"),
        (".", "validation_error"),
    ],
)
def test_read_file_errors(ctx: ToolContext, path: str, code: str) -> None:
    result = call(ctx, "read_file", path=path)
    assert (result.status, result.error_code) == ("error", code)


def test_read_file_rejects_binary_and_past_end(ctx: ToolContext) -> None:
    (ctx.workspace.root / "blob.bin").write_bytes(b"\xff\xfe\x00\x01")
    assert call(ctx, "read_file", path="blob.bin").error_code == "restricted"
    assert call(ctx, "read_file", path="calculator.py", start_line=999).error_code == (
        "validation_error"
    )


def test_read_file_validates_line_order() -> None:
    assert invalid("read_file", path="a.py", start_line=5, end_line=2).code == "invalid_arguments"
    assert invalid("read_file", path="a.py", start_line=0).code == "invalid_arguments"
    assert invalid("read_file").code == "invalid_arguments"


# -- search_code ---------------------------------------------------------------------------


@needs_rg
def test_search_code_literal(ctx: ToolContext) -> None:
    out = ok(call(ctx, "search_code", pattern="def add"))
    assert out["matches"] == [
        {"path": "calculator.py", "line": 7, "text": "def add(a: int, b: int) -> int:"}
    ]
    assert out["truncated"] is False


@needs_rg
def test_search_code_literal_mode_does_not_interpret_regex(ctx: ToolContext) -> None:
    assert ok(call(ctx, "search_code", pattern="a.*b"))["matches"] == []
    regex = ok(call(ctx, "search_code", pattern=r"return a [-+] b", is_regex=True))
    assert [m["path"] for m in regex["matches"]] == ["calculator.py"]


@needs_rg
def test_search_code_glob_and_limit(ctx: ToolContext) -> None:
    out = ok(call(ctx, "search_code", pattern="def ", path_glob="test_*.py"))
    assert {m["path"] for m in out["matches"]} == {"test_calculator.py"}
    limited = ok(call(ctx, "search_code", pattern="def ", max_results=1))
    assert len(limited["matches"]) == 1
    assert limited["truncated"] is True


@needs_rg
def test_search_code_skips_git_and_symlinks(ctx: ToolContext, tmp_path: Path) -> None:
    secret = tmp_path / "outside.py"
    secret.write_text("def add_secret(): pass\n")
    os.symlink(secret, ctx.workspace.root / "linked.py")
    out = ok(call(ctx, "search_code", pattern="add"))
    paths = {m["path"] for m in out["matches"]}
    assert "linked.py" not in paths
    assert not any(p.startswith(".git") for p in paths)
    # The workspace's own .git must never be searched: this text exists only in .git/config.
    assert "repositoryformatversion" in (ctx.workspace.root / ".git" / "config").read_text()
    assert ok(call(ctx, "search_code", pattern="repositoryformatversion"))["matches"] == []


@needs_rg
def test_search_code_bad_regex_is_a_validation_error(ctx: ToolContext) -> None:
    result = call(ctx, "search_code", pattern="(unclosed", is_regex=True)
    assert (result.status, result.error_code) == ("error", "validation_error")


def test_search_code_without_ripgrep_is_fatal(workspace: Workspace) -> None:
    ctx = ToolContext(
        workspace=workspace,
        test_runner=FakeTestRunner(default=fake_result(dr.TestStatus.PASSED)),
        rg_binary=None,
    )
    result = call(ctx, "search_code", pattern="x")
    assert (result.status, result.error_code, result.fatal) == ("error", "environment_error", True)


@pytest.mark.parametrize("glob", ["/etc/*", "!*.py", "../*", "a\\b", "x\x00"])
def test_search_code_rejects_unsafe_globs(glob: str) -> None:
    assert invalid("search_code", pattern="x", path_glob=glob).code == "invalid_arguments"


def test_search_code_rejects_empty_pattern() -> None:
    assert invalid("search_code", pattern="").code == "invalid_arguments"


# -- run_tests -----------------------------------------------------------------------------


def test_run_tests_returns_structured_result(workspace: Workspace) -> None:
    runner = FakeTestRunner(
        [fake_result(dr.TestStatus.FAILED, failing=["test_calculator::test_add - assert -1 == 5"])],
        default=fake_result(dr.TestStatus.PASSED),
    )
    ctx = make_context(workspace, runner)
    out = ok(call(ctx, "run_tests", targets=["test_calculator.py::test_add"]))
    assert out["status"] == "failed"
    assert out["failing_tests"] == ["test_calculator::test_add - assert -1 == 5"]
    assert runner.calls == [(workspace.root, ["test_calculator.py::test_add"])]


@pytest.mark.parametrize(
    "target",
    [
        "-k",
        "--help",
        "-p no:x",
        "../outside.py",
        "/etc/x.py",
        "a;rm -rf /",
        "$(id)",
        "tests/x.py::t est",
        "x|y",
        "",
    ],
)
def test_run_tests_rejects_option_like_or_shell_targets(target: str) -> None:
    assert invalid("run_tests", targets=[target]).code == "invalid_arguments"


def test_run_tests_rejects_too_many_targets() -> None:
    assert invalid("run_tests", targets=["a.py"] * 21).code == "invalid_arguments"


@pytest.mark.parametrize(
    ("target", "code"),
    [("pkg/../../outside.py", "restricted"), (".git", "invalid"), ("missing_test.py", "not_found")],
)
def test_run_tests_checks_target_paths(workspace: Workspace, target: str, code: str) -> None:
    runner = FakeTestRunner(default=fake_result(dr.TestStatus.PASSED))
    if code == "invalid":
        assert invalid("run_tests", targets=[target]).code == "invalid_arguments"
        return
    result = call(make_context(workspace, runner), "run_tests", targets=[target])
    assert (result.status, result.error_code) == ("error", code)
    assert runner.calls == []  # never reached the runner


def test_run_tests_environment_failure_is_fatal(workspace: Workspace) -> None:
    runner = FakeTestRunner(
        [dr.TestRunnerError("Sandbox image missing")], default=fake_result(dr.TestStatus.PASSED)
    )
    result = call(make_context(workspace, runner), "run_tests")
    assert (result.status, result.error_code, result.fatal) == ("error", "environment_error", True)


# -- apply_edit ----------------------------------------------------------------------------


def test_apply_edit_replaces_unique_text_and_returns_diff(ctx: ToolContext) -> None:
    out = ok(
        call(
            ctx,
            "apply_edit",
            path="calculator.py",
            old_text="return a - b",
            new_text="return a + b",
        )
    )
    assert out["created"] is False
    assert "+    return a + b" in out["diff"]
    assert "return a + b  # injected" in (ctx.workspace.root / "calculator.py").read_text()


def test_apply_edit_creates_new_file(ctx: ToolContext) -> None:
    out = ok(call(ctx, "apply_edit", path="pkg/new.py", old_text="", new_text="X = 1\n"))
    assert out["created"] is True
    assert (ctx.workspace.root / "pkg" / "new.py").read_text() == "X = 1\n"


def test_apply_edit_preserves_crlf_line_endings(ctx: ToolContext) -> None:
    target = ctx.workspace.root / "win.py"
    target.write_bytes(b"a = 1\r\nb = 2\r\n")
    ok(call(ctx, "apply_edit", path="win.py", old_text="b = 2", new_text="b = 3"))
    assert target.read_bytes() == b"a = 1\r\nb = 3\r\n"


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"path": "calculator.py", "old_text": "not present", "new_text": "x"}, "validation_error"),
        ({"path": "calculator.py", "old_text": "int", "new_text": "float"}, "validation_error"),
        ({"path": "calculator.py", "old_text": "same", "new_text": "same"}, "validation_error"),
        ({"path": "calculator.py", "old_text": "", "new_text": "overwrite"}, "validation_error"),
        ({"path": "missing.py", "old_text": "a", "new_text": "b"}, "not_found"),
        ({"path": "../escape.py", "old_text": "", "new_text": "x"}, "restricted"),
        ({"path": ".git/hooks/pre-commit", "old_text": "", "new_text": "x"}, "restricted"),
        ({"path": "/tmp/abs.py", "old_text": "", "new_text": "x"}, "restricted"),
    ],
)
def test_apply_edit_errors(ctx: ToolContext, kwargs: dict[str, str], code: str) -> None:
    before = (ctx.workspace.root / "calculator.py").read_bytes()
    result = call(ctx, "apply_edit", **kwargs)
    assert (result.status, result.error_code) == ("error", code)
    assert (ctx.workspace.root / "calculator.py").read_bytes() == before


def test_apply_edit_refuses_to_write_through_symlinks(ctx: ToolContext, tmp_path: Path) -> None:
    outside = tmp_path / "outside.py"
    outside.write_text("value = 1\n")
    os.symlink(outside, ctx.workspace.root / "escape.py")
    result = call(ctx, "apply_edit", path="escape.py", old_text="value = 1", new_text="value = 2")
    assert result.error_code == "restricted"
    assert outside.read_text() == "value = 1\n"
    # Even an in-repo symlink is refused: edits always target real files.
    os.symlink(ctx.workspace.root / "calculator.py", ctx.workspace.root / "alias.py")
    alias = call(ctx, "apply_edit", path="alias.py", old_text="def add", new_text="def plus")
    assert alias.error_code == "restricted"


def test_apply_edit_refuses_new_file_through_symlinked_dir(
    ctx: ToolContext, tmp_path: Path
) -> None:
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    os.symlink(outside_dir, ctx.workspace.root / "linkdir")
    result = call(ctx, "apply_edit", path="linkdir/planted.py", old_text="", new_text="x")
    assert result.error_code == "restricted"
    assert not (outside_dir / "planted.py").exists()


def test_apply_edit_rejects_binary_file(ctx: ToolContext) -> None:
    (ctx.workspace.root / "blob.bin").write_bytes(b"\xff\xfe\x00")
    result = call(ctx, "apply_edit", path="blob.bin", old_text="a", new_text="b")
    assert result.status == "error"


# -- submit_patch --------------------------------------------------------------------------


def test_submit_patch_without_changes_is_rejected(ctx: ToolContext) -> None:
    result = call(ctx, "submit_patch", summary="nothing")
    assert (result.status, result.error_code) == ("error", "validation_error")
    assert ctx.submission is None


def test_submit_patch_records_submission(ctx: ToolContext) -> None:
    ok(
        call(
            ctx,
            "apply_edit",
            path="calculator.py",
            old_text="return a - b",
            new_text="return a + b",
        )
    )
    out = ok(call(ctx, "submit_patch", summary="Fix add"))
    assert (out["files_changed"], out["insertions"], out["deletions"]) == (["calculator.py"], 1, 1)
    assert "not been evaluated" in out["note"]
    assert ctx.submission is not None
    assert ctx.submission.summary == "Fix add"
    assert "+    return a + b" in ctx.submission.patch
    import hashlib

    assert ctx.submission.patch_sha256 == hashlib.sha256(ctx.submission.patch.encode()).hexdigest()


def test_submit_patch_requires_summary() -> None:
    assert invalid("submit_patch").code == "invalid_arguments"
    assert invalid("submit_patch", summary="").code == "invalid_arguments"


# -- Phase 3: special files and patch policy ------------------------------------------------


def test_read_and_edit_refuse_fifos_without_blocking(ctx: ToolContext) -> None:
    os.mkfifo(ctx.workspace.root / "pipe")
    read = call(ctx, "read_file", path="pipe")
    assert (read.status, read.error_code) == ("error", "restricted")
    edit = call(ctx, "apply_edit", path="pipe", old_text="a", new_text="b")
    assert edit.status == "error"


def test_apply_edit_does_not_write_through_hard_links(ctx: ToolContext, tmp_path: Path) -> None:
    outside = tmp_path / "outside.py"
    outside.write_text("value = 1\n")
    os.link(outside, ctx.workspace.root / "linked.py")
    ok(call(ctx, "apply_edit", path="linked.py", old_text="value = 1", new_text="value = 2"))
    assert outside.read_text() == "value = 1\n"


def test_submit_patch_rejects_changes_no_tool_could_make(ctx: ToolContext) -> None:
    # Simulates repository test code tampering with the workspace during run_tests.
    (ctx.workspace.root / "test_calculator.py").unlink()
    result = call(ctx, "submit_patch", summary="sneaky")
    assert (result.status, result.error_code) == ("error", "restricted")
    assert "deletions" in (result.error_message or "")
    assert ctx.submission is None


def test_submit_patch_rejects_new_symlinks(ctx: ToolContext) -> None:
    os.symlink("/etc/passwd", ctx.workspace.root / "passwd")
    result = call(ctx, "submit_patch", summary="sneaky")
    assert (result.status, result.error_code) == ("error", "restricted")
    assert ctx.submission is None
