import random
from collections.abc import Mapping
from typing import Any

import pytest

from patchpilot.config import RetryConfig
from patchpilot.llm import errors
from patchpilot.llm.replay import ReplayProvider, ReplayScript
from patchpilot.llm.retry import RetryingProvider, backoff_delay
from patchpilot.llm.types import LLMRequest, Message, TextBlock

REQUEST = LLMRequest(messages=[Message(role="user", content=[TextBlock(text="hi")])])
OK = {"kind": "response", "content": [{"type": "text", "text": "ok"}]}
POLICY = RetryConfig(max_retries=3, initial_backoff_s=1.0, max_backoff_s=8.0, multiplier=2.0)


def _provider(
    *steps: Mapping[str, Any], policy: RetryConfig = POLICY
) -> tuple[RetryingProvider, ReplayProvider, list[float]]:
    sleeps: list[float] = []
    inner = ReplayProvider(ReplayScript.model_validate({"name": "t", "steps": list(steps)}))
    wrapped = RetryingProvider(inner, policy, sleep=sleeps.append, rng=random.Random(0))
    return wrapped, inner, sleeps


def test_success_without_errors_takes_one_attempt() -> None:
    provider, _, sleeps = _provider(OK)
    assert provider.complete(REQUEST).attempts == 1
    assert sleeps == []


def test_transient_errors_are_retried_and_counted() -> None:
    provider, inner, sleeps = _provider(
        {"kind": "error", "error": "rate_limit"}, {"kind": "error", "error": "overloaded"}, OK
    )
    response = provider.complete(REQUEST)
    assert response.text == "ok"
    assert response.attempts == 3
    assert len(sleeps) == 2
    assert inner.remaining == 0


def test_retries_are_bounded() -> None:
    provider, inner, sleeps = _provider(*[{"kind": "error", "error": "server"}] * 5)
    with pytest.raises(errors.RetriesExhaustedError) as info:
        provider.complete(REQUEST)
    assert info.value.attempts == 4  # one call plus max_retries=3
    assert isinstance(info.value.last_error, errors.ServerError)
    assert len(sleeps) == 3
    assert inner.remaining == 1


def test_fatal_errors_are_not_retried() -> None:
    provider, inner, sleeps = _provider({"kind": "error", "error": "authentication"}, OK)
    with pytest.raises(errors.AuthenticationError):
        provider.complete(REQUEST)
    assert sleeps == []
    assert inner.remaining == 1


def test_zero_retries_fails_immediately() -> None:
    provider, _, sleeps = _provider(
        {"kind": "error", "error": "timeout"}, OK, policy=RetryConfig(max_retries=0)
    )
    with pytest.raises(errors.RetriesExhaustedError):
        provider.complete(REQUEST)
    assert sleeps == []


def test_retry_after_is_honoured_but_capped() -> None:
    provider, _, sleeps = _provider(
        {"kind": "error", "error": "rate_limit", "retry_after_s": 5.0},
        {"kind": "error", "error": "rate_limit", "retry_after_s": 999.0},
        OK,
    )
    provider.complete(REQUEST)
    assert sleeps[0] >= 5.0
    assert sleeps[1] == POLICY.max_backoff_s


def test_backoff_uses_full_jitter_within_exponential_ceiling() -> None:
    rng = random.Random(42)
    for attempt, ceiling in [(1, 1.0), (2, 2.0), (3, 4.0), (4, 8.0), (10, 8.0)]:
        for _ in range(50):
            assert 0.0 <= backoff_delay(attempt, POLICY, rng) <= ceiling


def test_backoff_is_reproducible_with_a_seed() -> None:
    first = [backoff_delay(a, POLICY, random.Random(7)) for a in range(1, 5)]
    second = [backoff_delay(a, POLICY, random.Random(7)) for a in range(1, 5)]
    assert first == second


def test_wrapper_exposes_inner_name() -> None:
    provider, _, _ = _provider(OK)
    assert provider.name == "replay"
