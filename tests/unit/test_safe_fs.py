"""Race-free file access: symlink swaps, special files, hard links, atomic writes."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from patchpilot.sandbox.paths import PathViolation, resolve_inside
from patchpilot.sandbox.safe_fs import (
    FileTooLargeError,
    NotRegularFileError,
    read_regular_file,
    write_regular_file,
)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "mod.py").write_text("inside\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "mod.py").write_text("SECRET\n")
    return repo.resolve()


def _swap_dir_for_symlink(root: Path) -> None:
    """Simulate an attacker replacing a checked directory with a symlink (TOCTOU)."""
    (root / "pkg" / "mod.py").unlink()
    (root / "pkg").rmdir()
    os.symlink(root.parent / "outside", root / "pkg")


def test_read_refuses_directory_swapped_for_symlink_after_check(root: Path) -> None:
    checked = resolve_inside(root, "pkg/mod.py")  # passes: pkg is a real directory
    _swap_dir_for_symlink(root)
    with pytest.raises(PathViolation, match="symlink"):
        read_regular_file(root, checked, 1000)


def test_write_refuses_directory_swapped_for_symlink_after_check(root: Path) -> None:
    checked = resolve_inside(root, "pkg/mod.py")
    _swap_dir_for_symlink(root)
    with pytest.raises(PathViolation, match="symlink"):
        write_regular_file(root, checked, b"pwned\n", mode=0o644, create_new=False)
    assert (root.parent / "outside" / "mod.py").read_text() == "SECRET\n"


def test_create_refuses_symlinked_parent(root: Path) -> None:
    target = root / "pkg" / "new" / "file.py"
    os.symlink(root.parent / "outside", root / "pkg" / "new")
    with pytest.raises(PathViolation):
        write_regular_file(root, target, b"x", mode=0o644, create_new=True)
    assert not (root.parent / "outside" / "file.py").exists()


def test_final_symlink_is_refused(root: Path) -> None:
    os.symlink(root / "pkg" / "mod.py", root / "alias.py")
    with pytest.raises(NotRegularFileError, match="symlink"):
        read_regular_file(root, root / "alias.py", 1000)
    with pytest.raises(NotRegularFileError, match="symlink"):
        write_regular_file(root, root / "alias.py", b"x", mode=0o644, create_new=False)


def test_fifo_is_refused_without_blocking(root: Path) -> None:
    os.mkfifo(root / "pipe")
    with pytest.raises(NotRegularFileError, match="fifo"):
        read_regular_file(root, root / "pipe", 1000)
    with pytest.raises(NotRegularFileError, match="fifo"):
        write_regular_file(root, root / "pipe", b"x", mode=0o644, create_new=False)


def test_directory_and_root_are_not_files(root: Path) -> None:
    with pytest.raises(NotRegularFileError, match="directory"):
        read_regular_file(root, root / "pkg", 1000)
    with pytest.raises(NotRegularFileError, match="directory"):
        read_regular_file(root, root, 1000)


def test_paths_outside_root_are_refused(root: Path) -> None:
    with pytest.raises(PathViolation):
        read_regular_file(root, root.parent / "outside" / "mod.py", 1000)
    with pytest.raises(PathViolation):
        read_regular_file(root, Path("pkg/mod.py"), 1000)


def test_size_cap(root: Path) -> None:
    with pytest.raises(FileTooLargeError):
        read_regular_file(root, root / "pkg" / "mod.py", 3)


def test_write_never_goes_through_a_hard_link(root: Path) -> None:
    outside = root.parent / "outside" / "mod.py"
    os.link(outside, root / "hard.py")  # same inode as a file outside the workspace
    write_regular_file(root, root / "hard.py", b"changed\n", mode=0o644, create_new=False)
    assert outside.read_text() == "SECRET\n"
    assert (root / "hard.py").read_text() == "changed\n"


def test_write_is_atomic_and_leaves_no_temp_files(root: Path) -> None:
    write_regular_file(root, root / "pkg" / "mod.py", b"new\n", mode=0o644, create_new=False)
    assert sorted(p.name for p in (root / "pkg").iterdir()) == ["mod.py"]
    with pytest.raises(FileExistsError):
        write_regular_file(root, root / "pkg" / "mod.py", b"x", mode=0o644, create_new=True)
    with pytest.raises(FileNotFoundError):
        write_regular_file(root, root / "pkg" / "nope.py", b"x", mode=0o644, create_new=False)
    assert sorted(p.name for p in (root / "pkg").iterdir()) == ["mod.py"]


def test_mode_is_limited_to_permission_bits(root: Path) -> None:
    write_regular_file(root, root / "s.py", b"x", mode=0o4755, create_new=True)
    assert stat.S_IMODE((root / "s.py").stat().st_mode) == 0o755  # no setuid
    data = read_regular_file(root, root / "s.py", 10)
    assert (data.data, data.mode) == (b"x", 0o755)
