"""Record the final patch for human review. Submitting does NOT mean resolved:
only later evaluation and review decide that."""

from __future__ import annotations

import hashlib

from pydantic import Field

from patchpilot.sandbox.workspace import WorkspaceError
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
        try:
            stats = ctx.workspace.diff_stats()
            if not stats.files_changed:
                raise ToolError(ToolErrorCode.VALIDATION, "There are no changes to submit")
            patch = ctx.workspace.diff()
        except WorkspaceError as exc:
            raise ToolError(ToolErrorCode.ENVIRONMENT, str(exc), fatal=True) from exc
        digest = hashlib.sha256(patch.encode("utf-8")).hexdigest()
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
