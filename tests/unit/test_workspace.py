"""Workspace isolation and patch generation."""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
from pathlib import Path

import pytest

from patchpilot.sandbox.patch import PatchPolicyError, validate_patch
from patchpilot.sandbox.workspace import Workspace, WorkspaceError


def _tree_hash(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        digest.update(rel.encode())
        if path.is_symlink():
            digest.update(b"L" + os.readlink(path).encode())
        elif path.is_file():
            digest.update(path.read_bytes())
    return digest.hexdigest()


def test_workspace_is_a_separate_copy_and_original_is_unchanged(source_repo: Path) -> None:
    before = _tree_hash(source_repo)
    ws = Workspace.create(source_repo)
    try:
        assert ws.root.resolve() != source_repo.resolve()
        assert not ws.root.resolve().is_relative_to(source_repo.resolve())
        (ws.root / "calculator.py").write_text("changed\n")
        (ws.root / "new_file.py").write_text("new\n")
        assert _tree_hash(source_repo) == before
    finally:
        ws.cleanup()
    assert not ws.root.exists()
    assert _tree_hash(source_repo) == before


def test_private_parent_is_not_accessible_to_others(workspace: Workspace) -> None:
    mode = stat.S_IMODE(workspace.root.parent.stat().st_mode)
    assert mode == 0o700


def test_source_git_directory_is_not_copied(source_repo: Path) -> None:
    (source_repo / ".git").mkdir()
    (source_repo / ".git" / "config").write_text("[credential]\nhelper = secret\n")
    ws = Workspace.create(source_repo)
    try:
        assert "secret" not in (ws.root / ".git" / "config").read_text()
    finally:
        ws.cleanup()


def test_symlinks_are_copied_as_links_not_followed(source_repo: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("host data\n")
    os.symlink(outside, source_repo / "link.txt")
    ws = Workspace.create(source_repo)
    try:
        assert (ws.root / "link.txt").is_symlink()
        assert os.readlink(ws.root / "link.txt") == str(outside)
    finally:
        ws.cleanup()


def test_missing_source_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        Workspace.create(tmp_path / "missing")


def test_file_source_raises(tmp_path: Path) -> None:
    file = tmp_path / "file.txt"
    file.write_text("x")
    with pytest.raises(WorkspaceError):
        Workspace.create(file)


def test_diff_is_empty_initially_and_covers_edits_and_new_files(workspace: Workspace) -> None:
    assert workspace.diff() == ""
    calc = workspace.root / "calculator.py"
    calc.write_text(calc.read_text().replace("return a - b", "return a + b"))
    (workspace.root / "notes.txt").write_text("hello\n")
    diff = workspace.diff()
    assert "-    return a - b" in diff
    assert "+    return a + b" in diff
    assert "+++ b/notes.txt" in diff
    stats = workspace.diff_stats()
    assert (stats.files_changed, stats.insertions, stats.deletions) == (
        ["calculator.py", "notes.txt"],
        2,
        1,
    )


def test_diff_ignores_python_caches(workspace: Workspace) -> None:
    cache = workspace.root / "__pycache__"
    cache.mkdir()
    (cache / "calculator.cpython-312.pyc").write_bytes(b"\x00\x01")
    (workspace.root / ".pytest_cache").mkdir()
    assert workspace.diff() == ""


def test_diff_includes_deletions(workspace: Workspace) -> None:
    (workspace.root / "test_calculator.py").unlink()
    assert "deleted file mode" in workspace.diff()


def test_diff_applies_cleanly_to_a_fresh_copy(workspace: Workspace, source_repo: Path) -> None:
    import subprocess

    calc = workspace.root / "calculator.py"
    calc.write_text(calc.read_text().replace("return a - b", "return a + b"))
    patch = workspace.diff()
    fresh = Workspace.create(source_repo)
    try:
        subprocess.run(["git", "apply", "-"], input=patch, text=True, cwd=fresh.root, check=True)
        assert "return a + b" in (fresh.root / "calculator.py").read_text()
    finally:
        fresh.cleanup()


# -- Phase 3: patch fidelity and unexpected file types ---------------------------------------


def test_special_files_in_the_source_are_refused(source_repo: Path) -> None:
    os.mkfifo(source_repo / "pipe")
    with pytest.raises(WorkspaceError, match="fifo"):
        Workspace.create(source_repo)


def test_crlf_bytes_survive_the_patch_round_trip(workspace: Workspace, source_repo: Path) -> None:
    (workspace.root / "win.py").write_bytes(b"a = 1\r\nb = 2\r\n")
    patch = workspace.diff()
    fresh = Workspace.create(source_repo)
    try:
        import subprocess

        subprocess.run(["git", "apply", "-"], input=patch.encode(), cwd=fresh.root, check=True)
        assert (fresh.root / "win.py").read_bytes() == b"a = 1\r\nb = 2\r\n"
    finally:
        fresh.cleanup()


def test_edits_to_gitignored_files_are_in_the_patch(source_repo: Path) -> None:
    (source_repo / ".gitignore").write_text("generated.py\n")
    (source_repo / "generated.py").write_text("X = 1\n")
    ws = Workspace.create(source_repo)
    try:
        (ws.root / "generated.py").write_text("X = 2\n")
        patch = ws.diff()
        assert "-X = 1\n+X = 2\n" in patch
        assert "new file mode" not in patch  # in the baseline, so a modification
    finally:
        ws.cleanup()


def test_repository_gitattributes_cannot_rewrite_the_patch(source_repo: Path) -> None:
    # A hostile .gitattributes could hide changes (binary/-diff) or run filters.
    (source_repo / ".gitattributes").write_text(
        "*.py -diff eol=crlf filter=evil working-tree-encoding=UTF-16\n"
    )
    ws = Workspace.create(source_repo)
    try:
        calc = ws.root / "calculator.py"
        calc.write_text(calc.read_text().replace("return a - b", "return a + b"))
        patch = ws.diff()
        assert "+    return a + b" in patch
        assert "GIT binary patch" not in patch and "Binary files" not in patch
    finally:
        ws.cleanup()


def test_diff_uses_full_object_ids(workspace: Workspace) -> None:
    calc = workspace.root / "calculator.py"
    calc.write_text(calc.read_text().replace("return a - b", "return a + b"))
    index = next(line for line in workspace.diff().splitlines() if line.startswith("index "))
    old, new = index.split()[1].split("..")
    assert len(old) == len(new) == 40


def test_patch_applies_detects_stale_patches(workspace: Workspace, source_repo: Path) -> None:
    calc = workspace.root / "calculator.py"
    calc.write_text(calc.read_text().replace("return a - b", "return a + b"))
    patch = workspace.diff()
    fresh = Workspace.create(source_repo)
    try:
        assert fresh.patch_applies(patch) == (True, "")
        (fresh.root / "calculator.py").write_text("changed underneath\n")
        applies, detail = fresh.patch_applies(patch)
        assert not applies and detail
    finally:
        fresh.cleanup()


# -- file modes: trust git's record, not the source filesystem (WSL DrvFS regression) --------


def _src_git(repo: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", ""), "HOME": str(repo.parent),
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "LC_ALL": "C",
    }  # fmt: skip
    argv = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args]
    return subprocess.run(
        argv, cwd=repo, env=env, check=True, capture_output=True, text=True
    ).stdout


def _drvfs_like_repo(source_repo: Path) -> Path:
    """A git repository whose filesystem reports every file as 0777 (as DrvFS does)
    while the git index records the real modes."""
    (source_repo / "run.sh").write_text("#!/bin/sh\necho hi\n")
    _src_git(source_repo, "init", "-q")
    _src_git(source_repo, "config", "core.fileMode", "false")  # what git sets on DrvFS
    _src_git(source_repo, "add", ".")
    _src_git(source_repo, "update-index", "--chmod=+x", "run.sh")
    _src_git(source_repo, "commit", "-q", "-m", "base")
    for path in source_repo.rglob("*"):
        if ".git" not in path.parts and path.is_file():
            path.chmod(0o777)
    return source_repo


def _baseline_modes(ws: Workspace) -> dict[str, str]:
    out = subprocess.run(
        ["git", "ls-files", "-s"], cwd=ws.root, capture_output=True, text=True, check=True
    ).stdout
    return {line.split("\t")[1]: line.split()[0] for line in out.splitlines()}


def test_tracked_644_file_reported_as_777_stays_644(source_repo: Path) -> None:
    repo = _drvfs_like_repo(source_repo)
    assert stat.S_IMODE((repo / "calculator.py").stat().st_mode) == 0o777
    ws = Workspace.create(repo)
    try:
        assert stat.S_IMODE((ws.root / "calculator.py").stat().st_mode) == 0o644
        assert _baseline_modes(ws)["calculator.py"] == "100644"
        assert ws.diff() == ""
    finally:
        ws.cleanup()


def test_tracked_executable_keeps_100755(source_repo: Path) -> None:
    repo = _drvfs_like_repo(source_repo)
    (repo / "run.sh").chmod(0o644)  # the filesystem may say anything; git's record wins
    ws = Workspace.create(repo)
    try:
        assert stat.S_IMODE((ws.root / "run.sh").stat().st_mode) == 0o755
        assert _baseline_modes(ws)["run.sh"] == "100755"
        (ws.root / "run.sh").write_text("#!/bin/sh\necho bye\n")
        patch = ws.diff()
        assert "old mode" not in patch and "new mode" not in patch
        assert validate_patch(patch).paths == ["run.sh"]
    finally:
        ws.cleanup()


@pytest.mark.parametrize(("name", "new_mode"), [("calculator.py", 0o755), ("run.sh", 0o644)])
def test_real_mode_change_after_creation_is_detected_and_refused(
    source_repo: Path, name: str, new_mode: int
) -> None:
    ws = Workspace.create(_drvfs_like_repo(source_repo))
    try:
        (ws.root / name).chmod(new_mode)
        patch = ws.diff()
        assert "old mode" in patch and "new mode" in patch
        with pytest.raises(PatchPolicyError, match="mode"):
            validate_patch(patch)
    finally:
        ws.cleanup()


def test_untracked_files_never_become_executable(source_repo: Path) -> None:
    repo = _drvfs_like_repo(source_repo)
    (repo / "untracked.sh").write_text("#!/bin/sh\n")
    (repo / "untracked.sh").chmod(0o4777)  # executable, setuid and world-writable on disk
    (repo / "sub").mkdir()
    (repo / "sub").chmod(0o777)
    ws = Workspace.create(repo)
    try:
        assert stat.S_IMODE((ws.root / "untracked.sh").stat().st_mode) == 0o644
        assert stat.S_IMODE((ws.root / "sub").stat().st_mode) == 0o755
        assert _baseline_modes(ws)["untracked.sh"] == "100644"
    finally:
        ws.cleanup()


def test_non_git_source_gets_0644_files(source_repo: Path) -> None:
    for path in source_repo.iterdir():
        path.chmod(0o777)
    ws = Workspace.create(source_repo)  # the fixture copy is not a git repository
    try:
        modes = {p.name: stat.S_IMODE(p.stat().st_mode) for p in ws.root.iterdir() if p.is_file()}
        assert set(modes.values()) == {0o644}
        assert set(_baseline_modes(ws).values()) == {"100644"}
        (ws.root / "calculator.py").chmod(0o755)
        with pytest.raises(PatchPolicyError, match="mode"):
            validate_patch(ws.diff())
    finally:
        ws.cleanup()


def test_reading_source_modes_does_not_change_or_trust_the_source(source_repo: Path) -> None:
    repo = _drvfs_like_repo(source_repo)
    marker = repo.parent / "fsmonitor-ran"
    _src_git(repo, "config", "core.fsmonitor", f"touch {marker}")  # hostile repository config
    index_before = (repo / ".git" / "index").read_bytes()
    ws = Workspace.create(repo)
    ws.cleanup()
    assert not marker.exists()
    assert (repo / ".git" / "index").read_bytes() == index_before


# -- Phase 4: applying a patch to a fresh copy (evaluator) ----------------------------


def test_apply_patch_reproduces_the_change(source_repo: Path) -> None:
    first = Workspace.create(source_repo)
    second = Workspace.create(source_repo)
    try:
        target = first.root / "calculator.py"
        target.write_text(target.read_text().replace("return a - b", "return a + b"))
        patch = first.diff()
        second.apply_patch(patch)
        assert second.diff() == patch
        assert "return a - b" in (source_repo / "calculator.py").read_text()  # original intact
    finally:
        first.cleanup()
        second.cleanup()


@pytest.mark.parametrize(
    "patch",
    [
        "not a patch\n",
        "diff --git a/calculator.py b/calculator.py\n--- a/calculator.py\n+++ b/calculator.py\n"
        "@@ -1 +1 @@\n-this line does not exist\n+x\n",
        "diff --git a/../escape.py b/../escape.py\nnew file mode 100644\n--- /dev/null\n"
        "+++ b/../escape.py\n@@ -0,0 +1 @@\n+x = 1\n",
    ],
)
def test_apply_patch_refuses_bad_patches(workspace: Workspace, patch: str) -> None:
    with pytest.raises(WorkspaceError):
        workspace.apply_patch(patch)
    assert workspace.diff() == ""
    assert not (workspace.root.parent / "escape.py").exists()
