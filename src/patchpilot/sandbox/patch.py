"""Patch validation and fingerprinting.

A patch is treated as untrusted text, both when the agent submits it and again
when a human exports it. `validate_patch` parses it with a strict grammar and a
narrow policy: it accepts only what PatchPilot's own tools can produce.

Allowed:
  - text changes to an existing regular file (mode 100644 or 100755, unchanged);
  - creation of a new regular file with mode 100644.
Refused:
  - deletions, renames, copies and mode changes (no tool can make them);
  - symlinks (120000) and submodules (160000);
  - binary patches;
  - paths that are absolute, contain '..', touch .git, contain control
    characters, or are quoted by git (unusual characters);
  - malformed headers or hunks whose line counts do not match;
  - patches larger than MAX_PATCH_BYTES or touching more than MAX_FILES files.

The fingerprint is the SHA-256 of the patch's exact UTF-8 bytes. The workspace
produces the patch deterministically (see `Workspace.diff`), so the same
changes always give the same fingerprint; any change to the patch text, even
one byte, gives a different one. Approvals are tied to this fingerprint.
"""

from __future__ import annotations

import hashlib
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict

from patchpilot.sandbox.paths import PathViolation, normalize_relative

MAX_PATCH_BYTES = 2 * 1024 * 1024
MAX_FILES = 200
_HEX40 = "[0-9a-f]{40}"
_INDEX_MODIFIED = re.compile(rf"^index {_HEX40}\.\.{_HEX40} (100644|100755)$")
_INDEX_ADDED = re.compile(rf"^index 0{{40}}\.\.{_HEX40}$")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?$")
_REFUSED_HEADERS = {
    "deleted file mode": "file deletions are not allowed",
    "old mode": "file mode changes are not allowed",
    "new mode": "file mode changes are not allowed",
    "rename from": "renames are not allowed",
    "rename to": "renames are not allowed",
    "copy from": "copies are not allowed",
    "copy to": "copies are not allowed",
    "similarity index": "renames and copies are not allowed",
    "dissimilarity index": "rewrites are not allowed",
    "GIT binary patch": "binary patches are not allowed",
    "Binary files": "binary patches are not allowed",
}


class PatchPolicyError(ValueError):
    """The patch is malformed or violates the patch policy."""


class PatchFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str
    change: Literal["modified", "added"]
    additions: int
    deletions: int


class ValidatedPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    fingerprint: str
    files: list[PatchFile]

    @property
    def paths(self) -> list[str]:
        return [f.path for f in self.files]


def patch_fingerprint(patch: str) -> str:
    return hashlib.sha256(patch.encode("utf-8")).hexdigest()


def validate_patch(patch: str) -> ValidatedPatch:
    if not patch:
        raise PatchPolicyError("the patch is empty")
    if len(patch.encode("utf-8")) > MAX_PATCH_BYTES:
        raise PatchPolicyError(f"the patch is larger than {MAX_PATCH_BYTES} bytes")
    if not patch.endswith("\n"):
        raise PatchPolicyError("the patch does not end with a newline (truncated?)")
    lines = patch[:-1].split("\n")
    files: list[PatchFile] = []
    index = 0
    while index < len(lines):
        if not lines[index].startswith("diff --git "):
            raise PatchPolicyError(
                f"line {index + 1}: expected 'diff --git', got {lines[index]!r:.80}"
            )
        parsed, index = _parse_file(lines, index)
        if any(f.path == parsed.path for f in files):
            raise PatchPolicyError(f"{parsed.path}: appears twice in the patch")
        files.append(parsed)
        if len(files) > MAX_FILES:
            raise PatchPolicyError(f"the patch touches more than {MAX_FILES} files")
    return ValidatedPatch(fingerprint=patch_fingerprint(patch), files=files)


def _check_path(raw: str) -> str:
    if raw.startswith('"'):
        raise PatchPolicyError(f"quoted path (unusual characters) is not allowed: {raw:.80}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise PatchPolicyError("path contains control characters")
    try:
        normalize_relative(raw)
    except PathViolation as exc:
        raise PatchPolicyError(f"unsafe path {raw!r:.80}: {exc}") from exc
    if raw in ("", ".") or raw.endswith("/"):
        raise PatchPolicyError(f"invalid file path {raw!r:.80}")
    return raw


def _side(line: str, prefix: str) -> str:
    # git appends a TAB after names containing spaces, for compatibility with patch(1).
    return line[len(prefix) :].removesuffix("\t")


def _parse_file(lines: list[str], start: int) -> tuple[PatchFile, int]:
    header = lines[start]
    index = start + 1
    change: Literal["modified", "added"] = "modified"
    index_line: str | None = None
    while index < len(lines) and not lines[index].startswith(("--- ", "diff --git ")):
        line = lines[index]
        for refused, reason in _REFUSED_HEADERS.items():
            if line.startswith(refused):
                raise PatchPolicyError(f"{header[11:]:.80}: {reason}")
        if line.startswith("new file mode "):
            if line != "new file mode 100644":
                raise PatchPolicyError(f"{header[11:]:.80}: new files must have mode 100644")
            change = "added"
        elif line.startswith("index "):
            index_line = line
        else:
            raise PatchPolicyError(f"line {index + 1}: unexpected header line {line!r:.80}")
        index += 1
    pattern = _INDEX_ADDED if change == "added" else _INDEX_MODIFIED
    if index_line is None or not pattern.match(index_line):
        raise PatchPolicyError(f"{header[11:]:.80}: missing or unsupported 'index' line")
    if index + 1 >= len(lines) or not lines[index].startswith("--- "):
        raise PatchPolicyError(f"{header[11:]:.80}: missing '---'/'+++' lines (no content change)")
    old, new = lines[index], lines[index + 1]
    if new.startswith('+++ "'):
        _check_path(new[4:])  # raises: git quoted the name
    if not new.startswith("+++ b/"):
        raise PatchPolicyError(f"line {index + 2}: expected '+++ b/<path>'")
    path = _check_path(_side(new, "+++ b/"))
    expected_old = "--- /dev/null" if change == "added" else f"--- a/{path}"
    if old.removesuffix("\t") != expected_old:
        raise PatchPolicyError(f"{path}: '---' line does not match the file")
    if header != f"diff --git a/{path} b/{path}":
        raise PatchPolicyError(f"{path}: 'diff --git' header does not match the file")
    index += 2
    additions = deletions = hunks = 0
    while index < len(lines) and not lines[index].startswith("diff --git "):
        added, removed, index = _parse_hunk(lines, index, path)
        additions, deletions, hunks = additions + added, deletions + removed, hunks + 1
    if hunks == 0:
        raise PatchPolicyError(f"{path}: no hunks")
    return PatchFile(path=path, change=change, additions=additions, deletions=deletions), index


def _parse_hunk(lines: list[str], start: int, path: str) -> tuple[int, int, int]:
    match = _HUNK.match(lines[start])
    if match is None:
        raise PatchPolicyError(f"{path}: line {start + 1}: malformed hunk header")
    old_left = int(match.group(2)) if match.group(2) is not None else 1
    new_left = int(match.group(4)) if match.group(4) is not None else 1
    added = removed = 0
    index = start + 1
    while old_left > 0 or new_left > 0:
        if index >= len(lines):
            raise PatchPolicyError(f"{path}: hunk at line {start + 1} is truncated")
        line = lines[index]
        kind = line[:1]
        if kind == " ":
            old_left, new_left = old_left - 1, new_left - 1
        elif kind == "-":
            old_left, removed = old_left - 1, removed + 1
        elif kind == "+":
            new_left, added = new_left - 1, added + 1
        elif kind != "\\":
            raise PatchPolicyError(f"{path}: line {index + 1}: unexpected line in hunk")
        if old_left < 0 or new_left < 0:
            raise PatchPolicyError(f"{path}: hunk at line {start + 1} has wrong line counts")
        index += 1
    while index < len(lines) and lines[index].startswith("\\"):
        index += 1  # "\ No newline at end of file" after the last line
    return added, removed, index
