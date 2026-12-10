"""Path validation: traversal, absolute paths, .git and symlink escapes."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from patchpilot.sandbox.paths import PathViolation, normalize_relative, resolve_inside, to_display


@pytest.fixture
def root(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "mod.py").write_text("x = 1\n")
    (repo / ".git").mkdir()
    (tmp_path / "secret.txt").write_text("outside\n")
    return repo


@pytest.mark.parametrize(
    "bad",
    [
        "../secret.txt",
        "pkg/../../secret.txt",
        "pkg/..",
        "/etc/passwd",
        "C:/Windows",
        "pkg\\mod.py",
        "pkg/\x00mod.py",
        ".git/config",
        "pkg/.git",
        "a" * 1025,
    ],
)
def test_malformed_or_forbidden_paths_are_rejected(root: Path, bad: str) -> None:
    with pytest.raises(PathViolation):
        resolve_inside(root, bad)


def test_valid_paths_resolve_inside_root(root: Path) -> None:
    assert resolve_inside(root, "pkg/mod.py") == (root / "pkg" / "mod.py").resolve()
    assert resolve_inside(root, "") == root.resolve()
    assert resolve_inside(root, ".") == root.resolve()
    assert resolve_inside(root, "./pkg") == (root / "pkg").resolve()
    # Paths that do not exist yet are allowed (apply_edit creates files).
    assert resolve_inside(root, "pkg/new.py") == (root / "pkg" / "new.py").resolve()


def test_symlink_to_file_outside_is_rejected(root: Path, tmp_path: Path) -> None:
    os.symlink(tmp_path / "secret.txt", root / "link.txt")
    with pytest.raises(PathViolation, match="symlink escape"):
        resolve_inside(root, "link.txt")


def test_symlinked_directory_outside_is_rejected(root: Path, tmp_path: Path) -> None:
    os.symlink(tmp_path, root / "escape")
    with pytest.raises(PathViolation, match="symlink escape"):
        resolve_inside(root, "escape/secret.txt")


def test_symlink_into_git_is_rejected(root: Path) -> None:
    os.symlink(root / ".git", root / "innocent")
    with pytest.raises(PathViolation, match=r"\.git"):
        resolve_inside(root, "innocent")


def test_symlink_within_repo_is_allowed(root: Path) -> None:
    os.symlink(root / "pkg" / "mod.py", root / "alias.py")
    assert resolve_inside(root, "alias.py") == (root / "pkg" / "mod.py").resolve()


def test_normalize_and_display(root: Path) -> None:
    assert str(normalize_relative("pkg/mod.py")) == "pkg/mod.py"
    assert to_display(root, root.resolve()) == "."
    assert to_display(root, (root / "pkg" / "mod.py").resolve()) == "pkg/mod.py"
