"""Single-pass baseline: context building, answer parsing and the one-call run."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from patchpilot.domain import TerminationReason
from patchpilot.evaluation.baseline import (
    BASELINE_PROMPT_VERSION,
    BaselineRunner,
    build_context,
    parse_answer,
)
from patchpilot.llm.replay import ReplayProvider, ReplayScript
from patchpilot.sandbox.workspace import Workspace
from tests.eval_helpers import loaded
from tests.helpers import make_context

SLUG = "syn-textkit-slugify-001"
GOOD_EDIT = {"path": "textkit/slug.py", "old_text": 'r"[^a-z0-9]")', "new_text": 'r"[^a-z0-9]+")'}


def _provider(*steps: dict[str, Any]) -> ReplayProvider:
    return ReplayProvider(ReplayScript.model_validate({"name": "t", "steps": list(steps)}))


def _answer(obj: object, *, fenced: bool = True) -> dict[str, Any]:
    body = json.dumps(obj)
    text = f"Here is the fix.\n```json\n{body}\n```" if fenced else body
    return {"kind": "response", "content": [{"type": "text", "text": text}]}


@pytest.fixture
def slug_ws() -> Iterator[Workspace]:
    ws = Workspace.create(loaded(SLUG).repo)
    yield ws
    ws.cleanup()


# -- context --------------------------------------------------------------------------


def test_context_is_deterministic_and_lists_the_tree(slug_ws: Workspace) -> None:
    issue = loaded(SLUG).issue
    first = build_context(slug_ws.root, issue)
    second = build_context(slug_ws.root, issue)
    assert first == second
    assert first.tree == ["tests/test_slug.py", "textkit/__init__.py", "textkit/slug.py"]
    assert first.included[0] == "textkit/slug.py"  # mentions the most issue identifiers
    assert "_NON_ALNUM" in first.text


def test_context_never_contains_hidden_tests(slug_ws: Workspace) -> None:
    task = loaded(SLUG)
    context = build_context(slug_ws.root, task.issue)
    for rel in task.hidden_files:
        assert rel not in context.text
        hidden_text = (task.hidden_dir / rel).read_text()
        assert hidden_text not in context.text


def test_context_respects_the_budget(slug_ws: Workspace) -> None:
    small = build_context(slug_ws.root, "slugify", budget_chars=450)
    assert small.included  # at least the best file fits
    assert small.omitted
    sections = small.text.split("</file_tree>", 1)[1]
    assert len(sections) <= 450 + 10


def test_context_accepts_a_relative_root(
    slug_ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(slug_ws.root.parent)
    relative = build_context(Path(slug_ws.root.name), "slugify")
    assert relative == build_context(slug_ws.root, "slugify")
    assert relative.included


def test_context_skips_git_and_binary_files(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("secret = 1\n")
    (tmp_path / "blob.bin").write_bytes(b"\xff\xfe\x00")
    (tmp_path / "a.py").write_text("x = 1\n")
    context = build_context(tmp_path, "x")
    assert ".git/config" not in context.tree
    assert "blob.bin" in context.tree and "blob.bin" not in context.included
    assert "secret" not in context.text


# -- parsing --------------------------------------------------------------------------


def test_parse_fenced_and_bare_json() -> None:
    obj = {"summary": "s", "edits": [GOOD_EDIT]}
    body = json.dumps(obj)
    for text in (f"```json\n{body}\n```", body, f"Sure: {body} ok"):
        answer = parse_answer(text)
        assert answer.edits[0].path == "textkit/slug.py"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("no json here", "no JSON object"),
        ("{not json}", "could not be parsed"),
        (json.dumps({"summary": "s", "edits": []}), "wrong shape"),
        (json.dumps({"summary": "s"}), "wrong shape"),
        (json.dumps({"summary": "s", "edits": [GOOD_EDIT], "extra": 1}), "wrong shape"),
        (json.dumps({"summary": "s", "edits": [{**GOOD_EDIT, "path": 3}]}), "wrong shape"),
    ],
)
def test_parse_rejects_bad_answers(text: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse_answer(text)


# -- running --------------------------------------------------------------------------


def test_single_call_with_no_tools(slug_ws: Workspace) -> None:
    provider = _provider(_answer({"summary": "collapse runs", "edits": [GOOD_EDIT]}))
    result = BaselineRunner(provider).run(SLUG, loaded(SLUG).issue, make_context(slug_ws))
    assert result.termination_reason is TerminationReason.PATCH_SUBMITTED
    assert result.prompt_version == BASELINE_PROMPT_VERSION
    assert result.submission is not None and "+_NON_ALNUM" in result.submission.patch
    assert len(provider.requests) == 1
    request = provider.requests[0]
    assert request.tools == []  # no tool use
    assert loaded(SLUG).issue.strip() in request.messages[0].content[0].text  # type: ignore[union-attr]
    # Edits are applied by PatchPilot, not counted as model tool calls.
    assert result.metrics.tool_calls == 0
    assert [c.tool for c in result.steps[0].tool_calls] == ["apply_edit", "submit_patch"]
    assert result.steps[0].latency_s is not None
    # Replay reports no usage: tokens and cost are unavailable, not zero.
    assert result.metrics.calls_without_usage == 1
    assert result.metrics.estimated_cost_usd is None


def test_request_never_contains_hidden_tests(slug_ws: Workspace) -> None:
    task = loaded(SLUG)
    provider = _provider(_answer({"summary": "s", "edits": [GOOD_EDIT]}))
    BaselineRunner(provider).run(SLUG, task.issue, make_context(slug_ws))
    sent = provider.requests[0].model_dump_json()
    for rel in task.hidden_files:
        for line in (task.hidden_dir / rel).read_text().splitlines():
            if line.strip().startswith("def test_"):
                assert line.strip() not in sent


def test_invalid_json_is_invalid_output(slug_ws: Workspace) -> None:
    provider = _provider({"kind": "response", "content": [{"type": "text", "text": "just do it"}]})
    result = BaselineRunner(provider).run(SLUG, "issue", make_context(slug_ws))
    assert result.termination_reason is TerminationReason.INVALID_OUTPUT
    assert result.submission is None


def test_provider_error_is_model_error(slug_ws: Workspace) -> None:
    provider = _provider({"kind": "error", "error": "authentication"})
    result = BaselineRunner(provider).run(SLUG, "issue", make_context(slug_ws))
    assert result.termination_reason is TerminationReason.MODEL_ERROR
    assert result.metrics.steps == 0
    assert result.submission is None


def test_refusal_is_model_error(slug_ws: Workspace) -> None:
    provider = _provider(
        {"kind": "response", "stop_reason": "refusal", "content": [{"type": "text", "text": "no"}]}
    )
    result = BaselineRunner(provider).run(SLUG, "issue", make_context(slug_ws))
    assert result.termination_reason is TerminationReason.MODEL_ERROR


def test_edit_that_does_not_match_is_a_tool_error(slug_ws: Workspace) -> None:
    bad = {**GOOD_EDIT, "old_text": "does not exist"}
    provider = _provider(_answer({"summary": "s", "edits": [GOOD_EDIT, bad]}))
    result = BaselineRunner(provider).run(SLUG, "issue", make_context(slug_ws))
    assert result.termination_reason is TerminationReason.TOOL_ERROR
    assert "edit 2" in result.termination_detail
    assert result.submission is None


def test_edit_outside_the_workspace_is_refused(slug_ws: Workspace) -> None:
    escape = {"path": "../escape.py", "old_text": "", "new_text": "x = 1\n"}
    provider = _provider(_answer({"summary": "s", "edits": [escape]}))
    result = BaselineRunner(provider).run(SLUG, "issue", make_context(slug_ws))
    assert result.termination_reason is TerminationReason.TOOL_ERROR
    assert not (slug_ws.root.parent / "escape.py").exists()


def test_usage_is_recorded_when_reported(slug_ws: Workspace) -> None:
    step = _answer({"summary": "s", "edits": [GOOD_EDIT]})
    step["usage"] = {"input_tokens": 100, "output_tokens": 20}
    result = BaselineRunner(_provider(step)).run(SLUG, "issue", make_context(slug_ws))
    assert result.metrics.input_tokens == 100
    assert result.metrics.output_tokens == 20
    assert result.metrics.calls_without_usage == 0
