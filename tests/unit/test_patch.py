"""Patch validation (untrusted text) and deterministic fingerprints."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from patchpilot.sandbox import patch as patch_mod
from patchpilot.sandbox.patch import PatchPolicyError, patch_fingerprint, validate_patch
from patchpilot.sandbox.workspace import Workspace


def _edit(ws: Workspace) -> None:
    calc = ws.root / "calculator.py"
    calc.write_text(calc.read_text().replace("return a - b", "return a + b"))


# -- accepted -------------------------------------------------------------------------------


def test_accepts_modifications_and_new_files(workspace: Workspace) -> None:
    _edit(workspace)
    (workspace.root / "pkg").mkdir()
    (workspace.root / "pkg" / "new module.py").write_text("X = 1\nY = 2\n")
    (workspace.root / "pkg" / "new module.py").chmod(0o644)
    checked = validate_patch(workspace.diff())
    assert [(f.path, f.change, f.additions, f.deletions) for f in checked.files] == [
        ("calculator.py", "modified", 1, 1),
        ("pkg/new module.py", "added", 2, 0),
    ]


def test_accepts_crlf_and_missing_final_newline(workspace: Workspace) -> None:
    (workspace.root / "win.py").write_bytes(b"a = 1\r\nb = 2")
    checked = validate_patch(workspace.diff())
    assert checked.paths == ["win.py"]


def test_accepts_edits_to_executable_files_with_unchanged_mode(source_repo: Path) -> None:
    (source_repo / "run.py").write_text("print(1)\n")
    (source_repo / "run.py").chmod(0o755)
    ws = Workspace.create(source_repo)
    try:
        (ws.root / "run.py").write_text("print(2)\n")
        assert validate_patch(ws.diff()).paths == ["run.py"]
    finally:
        ws.cleanup()


# -- refused: real git output for changes no PatchPilot tool can make -------------------------


def test_refuses_deletion(workspace: Workspace) -> None:
    (workspace.root / "test_calculator.py").unlink()
    with pytest.raises(PatchPolicyError, match="deletions"):
        validate_patch(workspace.diff())


def test_refuses_mode_change(workspace: Workspace) -> None:
    (workspace.root / "calculator.py").chmod(0o755)
    with pytest.raises(PatchPolicyError, match="mode"):
        validate_patch(workspace.diff())


def test_refuses_new_symlink(workspace: Workspace) -> None:
    os.symlink("/etc/passwd", workspace.root / "link")
    with pytest.raises(PatchPolicyError, match="100644"):
        validate_patch(workspace.diff())


def test_refuses_new_executable_file(workspace: Workspace) -> None:
    (workspace.root / "evil.sh").write_text("#!/bin/sh\n")
    (workspace.root / "evil.sh").chmod(0o755)
    with pytest.raises(PatchPolicyError, match="100644"):
        validate_patch(workspace.diff())


def test_refuses_binary_patch(workspace: Workspace) -> None:
    (workspace.root / "blob.bin").write_bytes(bytes(range(256)))
    with pytest.raises(PatchPolicyError, match="binary"):
        validate_patch(workspace.diff())


def test_refuses_quoted_paths(workspace: Workspace) -> None:
    (workspace.root / 'odd"name.py').write_text("x = 1\n")
    with pytest.raises(PatchPolicyError, match="quoted"):
        validate_patch(workspace.diff())


# -- refused: hand-crafted malicious or malformed patches ------------------------------------

H = "0" * 40
A = "a" * 40
B = "b" * 40


def _modify(path: str, body: str = "@@ -1 +1 @@\n-old\n+new\n") -> str:
    return (
        f"diff --git a/{path} b/{path}\nindex {A}..{B} 100644\n--- a/{path}\n+++ b/{path}\n{body}"
    )


def test_hand_written_valid_patch_is_accepted() -> None:
    assert validate_patch(_modify("src/x.py")).paths == ["src/x.py"]


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        (_modify("../outside.py"), "unsafe path"),
        (_modify("a/../../etc/passwd"), "unsafe path"),
        (_modify("/etc/passwd"), r"unsafe path|header"),
        (_modify(".git/hooks/pre-commit"), "unsafe path"),
        (_modify("src/.git/config"), "unsafe path"),
        (_modify("bad\x01name.py"), "control"),
        (_modify("dir\\file.py"), "unsafe path"),
        (_modify("x.py", "@@ -1 +1 @@\n-old\n"), "truncated"),
        (_modify("x.py", "@@ -1 +1 @@\n-old\n+new\n+extra\n"), "hunk header|unexpected"),
        (_modify("x.py", "@@ -1,2 +1 @@\n-old\n+new\n"), "truncated|unexpected"),
        (_modify("x.py", "@@ garbage @@\n-old\n+new\n"), "malformed hunk"),
        (_modify("x.py", "@@ -1 +1 @@\n-old\n+new\n$(rm -rf /)\n"), "malformed hunk"),
        (_modify("x.py", ""), "no hunks"),
        (_modify("x.py") + _modify("x.py"), "twice"),
        (_modify("x.py").replace("diff --git a/x.py b/x.py", "diff --git a/y.py b/x.py"), "header"),
        (_modify("x.py").replace("--- a/x.py", "--- a/other.py"), "'---'"),
        (_modify("x.py").replace(f"index {A}..{B} 100644", f"index {A}..{B} 120000"), "index"),
        (_modify("x.py").replace(f"index {A}..{B} 100644\n", ""), "index"),
        (_modify("x.py").replace(f"index {A}..{B} 100644", "index abc..def 100644"), "index"),
        (_modify("x.py").replace("index", "old mode 100644\nnew mode 100755\nindex"), "mode"),
        (
            "diff --git a/old.py b/new.py\nsimilarity index 100%\nrename from old.py\n"
            "rename to new.py\n",
            "renames",
        ),
        (
            f"diff --git a/sub b/sub\nnew file mode 160000\nindex {H}..{A}\n--- /dev/null\n"
            "+++ b/sub\n@@ -0,0 +1 @@\n+Subproject commit abc\n",
            "100644",
        ),
        (
            f"diff --git a/x.bin b/x.bin\nindex {A}..{B} 100644\nGIT binary patch\nliteral 1\n",
            "binary",
        ),
        (
            f"diff --git a/x.py b/x.py\nindex {A}..{B} 100644\n"
            "Binary files a/x.py and b/x.py differ\n",
            "binary",
        ),
        (f"diff --git a/x.py b/x.py\nnew file mode 100644\nindex {H}..{A}\n", "missing '---'"),
        ("just some text\n", "expected 'diff --git'"),
        ("From abc Mon Sep 17 00:00:00 2001\n" + _modify("x.py"), "expected 'diff --git'"),
        (_modify("x.py").rstrip("\n"), "newline"),
        ("", "empty"),
    ],
)
def test_refuses_unsafe_or_malformed_patches(text: str, reason: str) -> None:
    with pytest.raises(PatchPolicyError, match=reason):
        validate_patch(text)


def test_refuses_oversized_patch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(patch_mod, "MAX_PATCH_BYTES", 100)
    with pytest.raises(PatchPolicyError, match="larger"):
        validate_patch(_modify("x.py", "@@ -1 +1 @@\n-" + "o" * 200 + "\n+new\n"))


def test_refuses_too_many_files(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(patch_mod, "MAX_FILES", 2)
    with pytest.raises(PatchPolicyError, match="more than 2"):
        validate_patch(_modify("a.py") + _modify("b.py") + _modify("c.py"))


# -- fingerprints ----------------------------------------------------------------------------


def test_fingerprint_is_deterministic_across_workspaces(source_repo: Path) -> None:
    patches = []
    for _ in range(2):
        ws = Workspace.create(source_repo)
        try:
            _edit(ws)
            (ws.root / "notes.py").write_text("NOTE = 1\n")
            patches.append(ws.diff())
        finally:
            ws.cleanup()
    assert patches[0] == patches[1]
    assert patch_fingerprint(patches[0]) == patch_fingerprint(patches[1])
    assert validate_patch(patches[0]).fingerprint == patch_fingerprint(patches[0])


def test_any_change_changes_the_fingerprint(workspace: Workspace) -> None:
    _edit(workspace)
    patch = workspace.diff()
    tweaked = patch.replace("return a + b", "return a + b ")
    assert patch_fingerprint(patch) != patch_fingerprint(tweaked)
    assert len(patch_fingerprint(patch)) == 64
