"""Span attributes for PatchPilot's own records.

Pure functions that turn existing records (LLM responses, agent results, test
results) into span attributes. Keeping them here means every span describes a
record the same way, and the "unavailable is not zero" rule lives in one place:
a value that was not measured is returned as `None`, which `SpanHandle.set` drops.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from patchpilot.observability.tracing import FILTERED, AttributeValue

if TYPE_CHECKING:  # type-only imports: the sandbox and agent modules import this one
    from patchpilot.agent.result import AgentResult
    from patchpilot.llm.types import LLMResponse
    from patchpilot.sandbox.docker_runner import TestRunResult

Attrs = dict[str, AttributeValue | None]

# A model name comes from configuration (any string) or from the provider's
# response, so it is exported only if it has the shape of a model identifier, such
# as `claude-opus-5-5`, `claude-sonnet-4-5-20250929`, `us.anthropic.claude-opus-4-1-v1:0`
# or `replay`: lowercase, starting with a letter, separator-delimited segments of at
# most 12 characters, where a segment mixing letters and digits (`v1`, `4o`) has at
# most 4. This rejects the shapes credentials and random IDs usually have (upper or
# mixed case, long alphanumeric runs). Everything else is exported as `FILTERED`.
_MODEL_SHAPE = re.compile(r"[a-z][a-z0-9]*(?:[-._:@][a-z0-9]+)*")
_MODEL_SEGMENT = re.compile(r"[-._:@]")
MAX_MODEL_CHARS = 64


def model_identifier(value: str | None) -> str | None:
    """`value` if it looks like a model identifier, `FILTERED` if it does not, and
    `None` (unavailable) if there is no model name at all."""
    if not value:
        return None
    if len(value) > MAX_MODEL_CHARS or not _MODEL_SHAPE.fullmatch(value):
        return FILTERED
    for segment in _MODEL_SEGMENT.split(value):
        mixed = any(c.isalpha() for c in segment) and any(c.isdigit() for c in segment)
        if len(segment) > 12 or (mixed and len(segment) > 4):
            return FILTERED
    return value


def llm_response_attributes(response: LLMResponse, cost_usd: float | None) -> Attrs:
    usage = response.usage
    return {
        "patchpilot.llm.model": model_identifier(response.model),
        "patchpilot.llm.stop_reason": response.stop_reason.value,
        "patchpilot.llm.attempts": response.attempts,
        # Each token attribute is present only if the provider reported it.
        "patchpilot.llm.usage.input_tokens": usage.input_tokens,
        "patchpilot.llm.usage.output_tokens": usage.output_tokens,
        "patchpilot.llm.usage.cache_creation_input_tokens": usage.cache_creation_input_tokens,
        "patchpilot.llm.usage.cache_read_input_tokens": usage.cache_read_input_tokens,
        "patchpilot.llm.usage.reported": usage.input_tokens is not None
        and usage.output_tokens is not None,
        "patchpilot.llm.cost_usd": cost_usd,
    }


def agent_result_attributes(result: AgentResult) -> Attrs:
    m = result.metrics
    # Run totals are only meaningful when every call reported usage; otherwise the
    # sum would silently undercount, so the totals are left unavailable.
    usage_complete = m.steps > 0 and m.calls_without_usage == 0
    attrs: Attrs = {
        "patchpilot.llm.model": model_identifier(result.model),
        "patchpilot.termination_reason": result.termination_reason.value,
        "patchpilot.outcome": result.outcome.value,
        "patchpilot.metrics.steps": m.steps,
        "patchpilot.metrics.tool_calls": m.tool_calls,
        "patchpilot.metrics.valid_tool_calls": m.valid_tool_calls,
        "patchpilot.metrics.invalid_tool_calls": m.invalid_tool_calls,
        "patchpilot.metrics.tool_errors": m.tool_errors,
        "patchpilot.metrics.test_runs": m.test_runs,
        "patchpilot.metrics.wall_time_s": m.wall_time_s,
        "patchpilot.metrics.calls_without_usage": m.calls_without_usage,
        "patchpilot.metrics.input_tokens": m.input_tokens if usage_complete else None,
        "patchpilot.metrics.output_tokens": m.output_tokens if usage_complete else None,
        "patchpilot.metrics.total_tokens": m.total_tokens if usage_complete else None,
        "patchpilot.metrics.cost_usd": m.estimated_cost_usd if m.steps > 0 else None,
        "patchpilot.patch.submitted": result.submission is not None,
    }
    if result.submission is not None:
        attrs["patchpilot.patch.sha256"] = result.submission.patch_sha256
        attrs["patchpilot.patch.files_changed"] = len(result.submission.stats.files_changed)
    return attrs


def test_result_attributes(result: TestRunResult) -> Attrs:
    counts = result.counts
    return {
        "patchpilot.tests.status": result.status.value,
        "patchpilot.tests.exit_code": result.exit_code,
        "patchpilot.tests.duration_s": result.duration_s,
        # Counts come from the JUnit report; absent when there was no usable report.
        "patchpilot.tests.total": counts.total if counts else None,
        "patchpilot.tests.passed": counts.passed if counts else None,
        "patchpilot.tests.failed": counts.failed if counts else None,
        "patchpilot.tests.errors": counts.errors if counts else None,
        "patchpilot.tests.skipped": counts.skipped if counts else None,
        "patchpilot.tests.output_truncated": result.output_truncated,
    }
