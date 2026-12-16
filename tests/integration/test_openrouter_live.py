"""Optional live check against OpenRouter, with YOUR key and the free model.

Skipped unless PATCHPILOT_OPENROUTER_TESTS=1 and OPENROUTER_API_KEY are both set.
It makes two small requests to the model configured in
configs/web/openrouter-free.toml (a ":free" model, so no charge) and counts against
OpenRouter's free-model rate limits. Run it by hand:

    PATCHPILOT_OPENROUTER_TESTS=1 OPENROUTER_API_KEY=... uv run pytest -m openrouter
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from patchpilot.config import load_config
from patchpilot.llm.factory import create_provider
from patchpilot.llm.openrouter_provider import is_free_model
from patchpilot.llm.pricing import estimate_cost_usd, load_price_table
from patchpilot.llm.types import LLMRequest, Message, TextBlock, ToolResultBlock, ToolSpec

ROOT = Path(__file__).resolve().parents[2]
PROFILE = ROOT / "configs" / "web" / "openrouter-free.toml"
TOOL = ToolSpec(
    name="report_status",
    description="Report that tool calling works. Call it with status 'ok'.",
    input_schema={
        "type": "object",
        "properties": {"status": {"type": "string", "enum": ["ok"]}},
        "required": ["status"],
        "additionalProperties": False,
    },
)


@pytest.mark.openrouter
def test_free_model_calls_a_tool_and_accepts_its_result(real_network: None) -> None:
    if os.environ.get("PATCHPILOT_OPENROUTER_TESTS") != "1":
        pytest.skip("set PATCHPILOT_OPENROUTER_TESTS=1 (and OPENROUTER_API_KEY) to call OpenRouter")
    if not os.environ.get("OPENROUTER_API_KEY", "").strip():
        pytest.skip("OPENROUTER_API_KEY is not set")
    cfg = load_config(PROFILE)
    assert is_free_model(cfg.llm.model), "the live test only ever uses a free model"
    llm = cfg.llm.model_copy(update={"max_output_tokens": 2048})
    provider = create_provider(llm)

    first = Message(role="user", content=[TextBlock(text="Call report_status with status 'ok'.")])
    request = LLMRequest(system="Answer only by calling the tool.", messages=[first], tools=[TOOL])
    response = provider.complete(request)
    calls = [c for c in response.tool_calls if c.name == "report_status"]
    assert calls, f"the model did not call the tool (stop_reason={response.stop_reason})"
    assert response.usage.input_tokens is not None
    table = load_price_table(ROOT / "configs" / "pricing.toml")
    assert estimate_cost_usd(response.usage, response.model, table) == 0.0

    # Second turn: the tool result goes back (with any reasoning the model returned).
    results = Message(
        role="user",
        content=[ToolResultBlock(tool_call_id=c.id, content='{"recorded": true}') for c in calls],
    )
    follow_up = LLMRequest(
        system="Answer only by calling the tool, then confirm in one word.",
        messages=[first, response.as_assistant_message(), results],
        tools=[TOOL],
    )
    second = provider.complete(follow_up)
    assert second.content, "the model returned an empty second turn"
