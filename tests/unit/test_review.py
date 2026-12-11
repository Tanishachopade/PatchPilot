"""Human approval gate: approval is bound to the exact patch, and export needs it.

Runs are produced by the real CLI (`agent run --save-dir`) with the replay
provider and a fake test runner, so the stored records are the real format.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from patchpilot import cli
from patchpilot.review.gate import approve, export_patch, reject, review_state
from patchpilot.review.store import DECISIONS, MANIFEST, PATCH, ReviewError, RunStore
from patchpilot.sandbox import docker_runner as dr
from tests.helpers import SAMPLE_REPO, FakeTestRunner, fake_result

DEMO_SCRIPT = Path(__file__).parents[2] / "configs" / "replay" / "agent_demo.json"
runner = CliRunner()


@pytest.fixture(autouse=True)
def _fake_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    def make(_config: Any) -> FakeTestRunner:
        return FakeTestRunner(
            [fake_result(dr.TestStatus.FAILED, failing=["test_calculator::test_add"])],
            default=fake_result(dr.TestStatus.PASSED),
        )

    monkeypatch.setattr(cli, "DockerTestRunner", make)


def _tree_hash(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        digest.update(path.relative_to(root).as_posix().encode())
        if path.is_file() and not path.is_symlink():
            digest.update(path.read_bytes())
    return digest.hexdigest()


@pytest.fixture
def store(source_repo: Path, tmp_path: Path) -> RunStore:
    result = runner.invoke(
        cli.app,
        [
            "agent", "run", "--repo", str(source_repo),
            "--issue-file", str(SAMPLE_REPO / "ISSUE.md"),
            "--script", str(DEMO_SCRIPT), "--save-dir", str(tmp_path / "runs"),
        ],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    directory = Path(result.output.split("saved for review: ")[1].splitlines()[0])
    return RunStore(directory)


@pytest.fixture
def out_dir(tmp_path: Path) -> Path:
    path = tmp_path / "exports"
    path.mkdir()
    return path


def _fp(store: RunStore) -> str:
    return review_state(store).current_fingerprint


# -- saving ----------------------------------------------------------------------------------


def test_saved_run_is_private_and_pending(store: RunStore) -> None:
    assert (store.directory.stat().st_mode & 0o777) == 0o700
    for name in (MANIFEST, PATCH, "result.json"):
        assert ((store.directory / name).stat().st_mode & 0o777) == 0o600
    state = review_state(store)
    assert state.status == "pending"
    assert state.current_fingerprint == state.submitted_fingerprint
    assert state.current_fingerprint == hashlib.sha256(store.patch_text().encode()).hexdigest()


def test_save_refuses_existing_run_and_runs_without_a_patch(
    store: RunStore, source_repo: Path
) -> None:
    from patchpilot.agent.result import AgentResult

    result = AgentResult.model_validate_json((store.directory / "result.json").read_text())
    with pytest.raises(FileExistsError):
        RunStore.save(store.directory.parent, result, source_repo, datetime.now(UTC))
    with pytest.raises(ReviewError, match="submitted"):
        RunStore.save(
            store.directory.parent,
            result.model_copy(update={"submission": None}),
            source_repo,
            datetime.now(UTC),
        )


# -- export refusals (approval bypass attempts) ---------------------------------------------


def test_unapproved_patch_cannot_be_exported(store: RunStore, out_dir: Path) -> None:
    with pytest.raises(ReviewError, match="not been approved"):
        export_patch(store, out_dir / "fix.patch")
    assert not (out_dir / "fix.patch").exists()


def test_rejected_patch_cannot_be_exported(store: RunStore, out_dir: Path) -> None:
    reject(store, fingerprint=_fp(store), reviewer="ana", reason="wrong approach")
    assert review_state(store).status == "rejected"
    with pytest.raises(ReviewError, match="rejected by ana: wrong approach"):
        export_patch(store, out_dir / "fix.patch")


def test_latest_verdict_wins(store: RunStore, out_dir: Path) -> None:
    approve(store, fingerprint=_fp(store), reviewer="ana")
    reject(store, fingerprint=_fp(store), reviewer="ben", reason="second look: wrong")
    with pytest.raises(ReviewError, match="rejected"):
        export_patch(store, out_dir / "a.patch")
    approve(store, fingerprint=_fp(store), reviewer="ana", note="fixed my concern")
    assert export_patch(store, out_dir / "b.patch").approved_by == "ana"


@pytest.mark.parametrize("fingerprint", ["0" * 64, "", "abc", "not-a-hash"])
def test_approval_needs_the_exact_fingerprint(store: RunStore, fingerprint: str) -> None:
    with pytest.raises(ReviewError, match="does not match"):
        approve(store, fingerprint=fingerprint, reviewer="ana")
    assert store.decisions() == []


def test_rejection_needs_a_reason(store: RunStore) -> None:
    with pytest.raises(ReviewError, match="reason"):
        reject(store, fingerprint=_fp(store), reviewer="ana", reason="  ")


@pytest.mark.parametrize("reviewer", ["", "   ", "ana\napproved", "x" * 101])
def test_reviewer_must_be_printable(store: RunStore, reviewer: str) -> None:
    with pytest.raises(ValueError):
        approve(store, fingerprint=_fp(store), reviewer=reviewer)


# -- patch modified after approval ----------------------------------------------------------


def test_patch_modified_after_approval_invalidates_it(store: RunStore, out_dir: Path) -> None:
    approve(store, fingerprint=_fp(store), reviewer="ana")
    patch = store.directory / PATCH
    patch.write_text(patch.read_text() + _EVIL_FILE)
    state = review_state(store)
    assert state.status == "modified"
    with pytest.raises(ReviewError, match="no longer matches"):
        export_patch(store, out_dir / "fix.patch")
    with pytest.raises(ReviewError, match="no longer matches"):
        approve(store, fingerprint=state.current_fingerprint, reviewer="ana")


def test_forged_manifest_cannot_smuggle_an_unsafe_patch(store: RunStore, out_dir: Path) -> None:
    """Even with patch, manifest and approval all forged consistently, policy still applies."""
    evil = store.patch_text() + _DELETE_FILE
    fp = hashlib.sha256(evil.encode()).hexdigest()
    (store.directory / PATCH).write_text(evil)
    manifest = json.loads((store.directory / MANIFEST).read_text())
    manifest["patch_sha256"] = fp
    (store.directory / MANIFEST).write_text(json.dumps(manifest))
    with pytest.raises(ReviewError, match="fails validation"):
        approve(store, fingerprint=fp, reviewer="ana")
    _append_raw(store, {"action": "approved", "patch_sha256": fp, "reviewer": "x", "at": _NOW})
    with pytest.raises(ReviewError, match="fails validation"):
        export_patch(store, out_dir / "fix.patch")
    assert not (out_dir / "fix.patch").exists()


def test_approval_for_another_patch_does_not_count(store: RunStore, out_dir: Path) -> None:
    _append_raw(
        store, {"action": "approved", "patch_sha256": "a" * 64, "reviewer": "x", "at": _NOW}
    )
    assert review_state(store).status == "stale"
    with pytest.raises(ReviewError, match="different patch"):
        export_patch(store, out_dir / "fix.patch")


def test_an_export_record_is_not_an_approval(store: RunStore, out_dir: Path) -> None:
    _append_raw(
        store, {"action": "exported", "patch_sha256": _fp(store), "reviewer": "x", "at": _NOW}
    )
    with pytest.raises(ReviewError, match="not been approved"):
        export_patch(store, out_dir / "fix.patch")


# -- corrupted or tampered records fail closed -----------------------------------------------


@pytest.mark.parametrize(
    "garbage",
    ["not json\n", '{"action": "approved"}\n', '{"action": "approved", "patch_sha256": '],
)
def test_corrupt_decision_log_is_refused(store: RunStore, garbage: str) -> None:
    approve(store, fingerprint=_fp(store), reviewer="ana")
    with (store.directory / DECISIONS).open("a") as handle:
        handle.write(garbage)
    with pytest.raises(ReviewError):
        review_state(store)


def test_symlinked_records_are_refused(store: RunStore, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere.diff"
    elsewhere.write_text(store.patch_text())
    (store.directory / PATCH).unlink()
    os.symlink(elsewhere, store.directory / PATCH)
    with pytest.raises(ReviewError):
        store.patch_text()


def test_symlinked_decision_log_is_not_written_through(store: RunStore, tmp_path: Path) -> None:
    target = tmp_path / "target.jsonl"
    target.write_text("")
    os.symlink(target, store.directory / DECISIONS)
    with pytest.raises((ReviewError, OSError)):
        approve(store, fingerprint=_fp(store), reviewer="ana")
    assert target.read_text() == ""


# -- export destination ----------------------------------------------------------------------


def test_successful_export_writes_exact_bytes_and_records_it(
    store: RunStore, source_repo: Path, out_dir: Path
) -> None:
    before = _tree_hash(source_repo)
    approve(store, fingerprint=_fp(store), reviewer="ana")
    report = export_patch(store, out_dir / "fix.patch")
    assert Path(report.path).read_bytes() == (store.directory / PATCH).read_bytes()
    assert report.files == ["calculator.py"]
    assert store.decisions()[-1].action == "exported"
    assert review_state(store).exports == 1
    assert _tree_hash(source_repo) == before  # the original repository is never modified


def test_export_never_overwrites(store: RunStore, out_dir: Path) -> None:
    approve(store, fingerprint=_fp(store), reviewer="ana")
    (out_dir / "fix.patch").write_text("keep me")
    with pytest.raises(ReviewError, match="already exists"):
        export_patch(store, out_dir / "fix.patch")
    assert (out_dir / "fix.patch").read_text() == "keep me"


def test_export_does_not_follow_a_symlink_at_the_target(
    store: RunStore, out_dir: Path, tmp_path: Path
) -> None:
    approve(store, fingerprint=_fp(store), reviewer="ana")
    victim = tmp_path / "victim"
    os.symlink(victim, out_dir / "fix.patch")  # dangling link to a file that does not exist
    with pytest.raises(ReviewError, match="already exists"):
        export_patch(store, out_dir / "fix.patch")
    assert not victim.exists()


def test_export_refuses_to_write_inside_the_original_repository(
    store: RunStore, source_repo: Path, tmp_path: Path
) -> None:
    approve(store, fingerprint=_fp(store), reviewer="ana")
    before = _tree_hash(source_repo)
    with pytest.raises(ReviewError, match="original repository"):
        export_patch(store, source_repo / "fix.patch")
    alias = tmp_path / "alias"
    os.symlink(source_repo, alias)
    with pytest.raises(ReviewError, match="original repository"):
        export_patch(store, alias / "fix.patch")
    assert _tree_hash(source_repo) == before


def test_export_refuses_missing_directory(store: RunStore, tmp_path: Path) -> None:
    approve(store, fingerprint=_fp(store), reviewer="ana")
    with pytest.raises(ReviewError, match="does not exist"):
        export_patch(store, tmp_path / "missing" / "fix.patch")


def test_export_refuses_a_patch_that_no_longer_applies(
    store: RunStore, source_repo: Path, out_dir: Path
) -> None:
    approve(store, fingerprint=_fp(store), reviewer="ana")
    (source_repo / "calculator.py").write_text("# rewritten upstream\n")
    with pytest.raises(ReviewError, match="no longer applies"):
        export_patch(store, out_dir / "fix.patch")
    assert not (out_dir / "fix.patch").exists()


# -- CLI -------------------------------------------------------------------------------------


def test_cli_review_flow(store: RunStore, out_dir: Path) -> None:
    run_dir = str(store.directory)
    shown = runner.invoke(cli.app, ["review", "show", run_dir])
    assert shown.exit_code == 0, shown.output
    assert "status: pending" in shown.output and _fp(store) in shown.output

    early = runner.invoke(cli.app, ["review", "export", run_dir, "--out", str(out_dir / "a")])
    assert early.exit_code == 1 and "refused" in early.output

    wrong = runner.invoke(
        cli.app, ["review", "approve", run_dir, "--fingerprint", "0" * 64, "--reviewer", "ana"]
    )
    assert wrong.exit_code == 1 and "refused" in wrong.output

    good = runner.invoke(
        cli.app, ["review", "approve", run_dir, "--fingerprint", _fp(store), "--reviewer", "ana"]
    )
    assert good.exit_code == 0, good.output
    exported = runner.invoke(cli.app, ["review", "export", run_dir, "--out", str(out_dir / "b")])
    assert exported.exit_code == 0, exported.output
    assert (out_dir / "b").read_text() == store.patch_text()


def test_cli_reject_needs_reason_and_bad_run_dir_is_usage_error(
    store: RunStore, tmp_path: Path
) -> None:
    rejected = runner.invoke(
        cli.app,
        ["review", "reject", str(store.directory), "--fingerprint", _fp(store),
         "--reviewer", "ana", "--reason", "no"],
    )  # fmt: skip
    assert rejected.exit_code == 0, rejected.output
    assert review_state(store).status == "rejected"
    missing = runner.invoke(cli.app, ["review", "show", str(tmp_path / "nope")])
    assert missing.exit_code == 2


# -- helpers ---------------------------------------------------------------------------------

_NOW = "2026-01-01T00:00:00Z"
_EVIL_FILE = (
    "diff --git a/evil.py b/evil.py\nnew file mode 100644\n"
    f"index {'0' * 40}..{'1' * 40}\n--- /dev/null\n+++ b/evil.py\n@@ -0,0 +1 @@\n+import os\n"
)
_DELETE_FILE = (
    "diff --git a/test_calculator.py b/test_calculator.py\ndeleted file mode 100644\n"
    f"index {'1' * 40}..{'0' * 40}\n"
)


def _append_raw(store: RunStore, record: dict[str, str]) -> None:
    with (store.directory / DECISIONS).open("a") as handle:
        handle.write(json.dumps(record) + "\n")
