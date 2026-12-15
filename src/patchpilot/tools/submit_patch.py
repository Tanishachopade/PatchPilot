"""Record the final patch for human review. Submitting does NOT mean resolved:
only later evaluation and review decide that."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field

from patchpilot.observability.tracing import span
from patchpilot.sandbox.patch import PatchPolicyError, ValidatedPatch, validate_patch
from patchpilot.sandbox.paths import PathViolation, resolve_inside
from patchpilot.sandbox.workspace import Workspace, WorkspaceError
from patchpilot.tools.base import (
    Submission,
    Tool,
    ToolContext,
    ToolError,
    ToolErrorCode,
    ToolInput,
    ToolOutput,
)


class SubmitPatchInput(ToolInput):
    summary: str = Field(min_length=1, max_length=2000, description="What changed and why.")


class SubmitPatchOutput(ToolOutput):
    files_changed: list[str]
    insertions: int
    deletions: int
    patch_sha256: str
    note: str


class SubmitPatchTool(Tool[SubmitPatchInput, SubmitPatchOutput]):
    name = "submit_patch"
    description = (
        "Finish the task: record all changes made so far as a patch for human review. "
        "Call this once, when you are done. It fails if nothing has been changed."
    )
    input_model = SubmitPatchInput

    def run(self, args: SubmitPatchInput, ctx: ToolContext) -> SubmitPatchOutput:
        # Patch text is never traced: only its fingerprint and size.
        with span("patchpilot.patch.submit") as patch_span:
            output = self._submit(args, ctx)
            patch_span.set(
                {
                    "patchpilot.patch.sha256": output.patch_sha256,
                    "patchpilot.patch.files_changed": len(output.files_changed),
                    "patchpilot.patch.insertions": output.insertions,
                    "patchpilot.patch.deletions": output.deletions,
                }
            )
            return output

    def _submit(self, args: SubmitPatchInput, ctx: ToolContext) -> SubmitPatchOutput:
        try:
            stats = ctx.workspace.diff_stats()
            if not stats.files_changed:
                raise ToolError(ToolErrorCode.VALIDATION, "There are no changes to submit")
            patch = ctx.workspace.diff()
        except WorkspaceError as exc:
            raise ToolError(ToolErrorCode.ENVIRONMENT, str(exc), fatal=True) from exc
        try:
            checked = validate_patch(patch)
            _check_against_workspace(checked, ctx.workspace, stats.files_changed)
        except PatchPolicyError as exc:
            raise ToolError(ToolErrorCode.RESTRICTED, f"Patch rejected: {exc}") from exc
        digest = checked.fingerprint
        ctx.submission = Submission(
            summary=args.summary, patch=patch, patch_sha256=digest, stats=stats
        )
        return SubmitPatchOutput(
            files_changed=stats.files_changed,
            insertions=stats.insertions,
            deletions=stats.deletions,
            patch_sha256=digest,
            note="Patch recorded for human review. It has not been evaluated.",
        )


def _check_against_workspace(
    checked: ValidatedPatch, workspace: Workspace, changed: list[str]
) -> None:
    """The patch must name exactly the changed files, each a real (non-symlink)
    regular file inside the workspace."""
    if sorted(checked.paths) != sorted(changed):
        raise PatchPolicyError("the patch does not match the files changed in the workspace")
    root = workspace.root.resolve()
    for name in checked.paths:
        try:
            resolved = resolve_inside(root, name)
        except PathViolation as exc:
            raise PatchPolicyError(f"{name}: {exc}") from exc
        if resolved != root / Path(name) or not resolved.is_file() or resolved.is_symlink():
            raise PatchPolicyError(f"{name}: not a regular file in the workspace")
