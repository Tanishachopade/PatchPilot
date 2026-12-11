"""The human approval gate.

Rules (safe by default: anything unexpected refuses):

1. A patch can be approved or rejected only by naming its exact fingerprint
   (SHA-256 of the patch bytes). The reviewer must therefore have the patch in
   front of them; a fingerprint for any other patch is refused.
2. The patch file must still be the one the agent submitted (its fingerprint
   equals the manifest's). If it changed, it cannot be approved or exported.
3. Only the LATEST approve/reject decision counts. An approval for a different
   fingerprint than the current patch is stale and does not count.
4. Export requires: the latest decision approves the current fingerprint, the
   patch passes `validate_patch` again, and it still applies cleanly to a
   fresh copy of the original repository.
5. Export only writes the patch to a new file the human chose. It refuses to
   overwrite anything, to follow a symlink, or to write inside the original
   repository. It never applies the patch, commits, pushes or opens a pull
   request; PatchPilot has no code that could.

The patch is read once; the bytes that are hashed and validated are the bytes
written, so the patch cannot change between the checks and the export.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from patchpilot.review.store import ReviewDecision, ReviewError, RunStore
from patchpilot.sandbox.patch import (
    PatchPolicyError,
    ValidatedPatch,
    patch_fingerprint,
    validate_patch,
)
from patchpilot.sandbox.workspace import Workspace, WorkspaceError

Clock = Callable[[], datetime]
_EXPORT_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


def _utc_now() -> datetime:
    return datetime.now(UTC)


Status = Literal["pending", "approved", "rejected", "stale", "modified"]


class ReviewState(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Status
    current_fingerprint: str
    submitted_fingerprint: str
    latest: ReviewDecision | None
    exports: int


def review_state(store: RunStore) -> ReviewState:
    manifest = store.manifest()
    current = patch_fingerprint(store.patch_text())
    decisions = store.decisions()
    verdicts = [d for d in decisions if d.action in ("approved", "rejected")]
    latest = verdicts[-1] if verdicts else None
    status: Status
    if current != manifest.patch_sha256:
        status = "modified"
    elif latest is None:
        status = "pending"
    elif latest.patch_sha256 != current:
        status = "stale"
    else:
        status = "approved" if latest.action == "approved" else "rejected"
    return ReviewState(
        status=status,
        current_fingerprint=current,
        submitted_fingerprint=manifest.patch_sha256,
        latest=latest,
        exports=sum(1 for d in decisions if d.action == "exported"),
    )


def _check_fingerprint(store: RunStore, fingerprint: str) -> tuple[str, ValidatedPatch]:
    patch = store.patch_text()
    state = review_state(store)
    if state.status == "modified":
        raise ReviewError(
            "patch.diff no longer matches the patch the agent submitted; it cannot be reviewed"
        )
    if fingerprint.strip().lower() != state.current_fingerprint:
        raise ReviewError(
            "The fingerprint does not match the current patch. Review the patch again and "
            f"use its fingerprint: {state.current_fingerprint}"
        )
    try:
        checked = validate_patch(patch)
    except PatchPolicyError as exc:
        raise ReviewError(f"The patch fails validation: {exc}") from exc
    return patch, checked


def approve(
    store: RunStore, *, fingerprint: str, reviewer: str, note: str = "", now: Clock = _utc_now
) -> ReviewDecision:
    _, checked = _check_fingerprint(store, fingerprint)
    decision = ReviewDecision(
        action="approved", patch_sha256=checked.fingerprint, reviewer=reviewer, note=note, at=now()
    )
    store.append_decision(decision)
    return decision


def reject(
    store: RunStore, *, fingerprint: str, reviewer: str, reason: str, now: Clock = _utc_now
) -> ReviewDecision:
    if not reason.strip():
        raise ReviewError("A rejection needs a reason")
    _, checked = _check_fingerprint(store, fingerprint)
    decision = ReviewDecision(
        action="rejected",
        patch_sha256=checked.fingerprint,
        reviewer=reviewer,
        note=reason,
        at=now(),
    )
    store.append_decision(decision)
    return decision


class ExportReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str
    fingerprint: str
    files: list[str]
    approved_by: str


def export_patch(store: RunStore, out: Path, *, now: Clock = _utc_now) -> ExportReport:
    manifest = store.manifest()
    patch = store.patch_text()  # read once: these exact bytes are checked and written
    fingerprint = patch_fingerprint(patch)
    if fingerprint != manifest.patch_sha256:
        raise ReviewError("patch.diff no longer matches the patch the agent submitted")
    verdicts = [d for d in store.decisions() if d.action in ("approved", "rejected")]
    if not verdicts:
        raise ReviewError("The patch has not been approved")
    latest = verdicts[-1]
    if latest.patch_sha256 != fingerprint:
        raise ReviewError("The latest decision is for a different patch; approval is not valid")
    if latest.action != "approved":
        raise ReviewError(f"The patch was rejected by {latest.reviewer}: {latest.note}")
    try:
        checked = validate_patch(patch)
    except PatchPolicyError as exc:
        raise ReviewError(f"The patch fails validation: {exc}") from exc

    source = Path(manifest.source_repo)
    target = _check_export_path(out, source)
    _check_applies(patch, source)
    try:
        fd = os.open(target, _EXPORT_FLAGS, 0o644)
    except FileExistsError as exc:
        raise ReviewError(f"{target} already exists; refusing to overwrite it") from exc
    except OSError as exc:
        raise ReviewError(f"Cannot create {target}: {exc.strerror}") from exc
    with os.fdopen(fd, "wb") as handle:
        handle.write(patch.encode("utf-8"))
    store.append_decision(
        ReviewDecision(
            action="exported", patch_sha256=fingerprint, reviewer=latest.reviewer,
            note="exported after approval", at=now(), export_path=str(target),
        )
    )  # fmt: skip
    return ExportReport(
        path=str(target), fingerprint=fingerprint, files=checked.paths, approved_by=latest.reviewer
    )


def _check_export_path(out: Path, source: Path) -> Path:
    parent = out.parent.resolve(strict=False)
    if not parent.is_dir():
        raise ReviewError(f"The directory for the export does not exist: {out.parent}")
    target = parent / out.name
    if out.name in ("", ".", ".."):
        raise ReviewError("The export path must name a file")
    real_source = source.resolve(strict=False)
    if target == real_source or target.is_relative_to(real_source):
        raise ReviewError("Refusing to write inside the original repository; it is never modified")
    return target


def _check_applies(patch: str, source: Path) -> None:
    try:
        fresh = Workspace.create(source)
    except (OSError, WorkspaceError) as exc:
        raise ReviewError(f"The original repository cannot be read: {exc}") from exc
    try:
        ok, detail = fresh.patch_applies(patch)
    finally:
        fresh.cleanup()
    if not ok:
        raise ReviewError(f"The patch no longer applies to the original repository: {detail}")
