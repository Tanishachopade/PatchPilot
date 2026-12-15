"""Retry wrapper for any `LLMProvider`.

This is the decorator pattern: `RetryingProvider` implements the same interface
as the provider it wraps and adds retries around `complete`. Retrying here,
rather than inside each SDK, gives one policy for every provider, deterministic
tests (sleep and randomness are injected), and an observable attempt count that
is recorded on the response. The Anthropic adapter therefore disables the SDK's
own retries (`max_retries=0`) so attempts are never hidden or double-counted.
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable

from patchpilot.config import RetryConfig
from patchpilot.llm.base import LLMProvider
from patchpilot.llm.errors import RetriesExhaustedError, RetryableLLMError
from patchpilot.llm.types import LLMRequest, LLMResponse
from patchpilot.observability.tracing import current_span, span

logger = logging.getLogger(__name__)


def backoff_delay(attempt: int, policy: RetryConfig, rng: random.Random) -> float:
    """Delay before retry number `attempt` (1-based), using "full jitter".

    The exponential ceiling is initial * multiplier**(attempt-1), capped at
    max_backoff_s. Full jitter picks uniformly in [0, ceiling], which spreads out
    clients that failed at the same moment instead of having them retry in lockstep.
    """
    ceiling = min(
        policy.max_backoff_s, policy.initial_backoff_s * policy.multiplier ** (attempt - 1)
    )
    return rng.uniform(0.0, ceiling)


class RetryingProvider:
    def __init__(
        self,
        inner: LLMProvider,
        policy: RetryConfig,
        *,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self._inner = inner
        self._policy = policy
        self._sleep = sleep
        self._rng = rng if rng is not None else random.Random()

    @property
    def name(self) -> str:
        return self._inner.name

    def complete(self, request: LLMRequest) -> LLMResponse:
        attempt = 1
        while True:
            try:
                with span("patchpilot.llm.attempt", {"patchpilot.llm.attempt": attempt}):
                    response = self._inner.complete(request)
            except RetryableLLMError as exc:
                if attempt > self._policy.max_retries:
                    current_span().event(
                        "patchpilot.llm.retries_exhausted",
                        {"patchpilot.llm.attempts": attempt, "error.type": exc.error_type},
                    )
                    raise RetriesExhaustedError(attempt, exc) from exc
                delay = backoff_delay(attempt, self._policy, self._rng)
                if exc.retry_after_s is not None:
                    # Honour the server's hint, but never wait longer than the policy cap.
                    delay = min(max(delay, exc.retry_after_s), self._policy.max_backoff_s)
                logger.warning(
                    "LLM call failed (%s, attempt %d/%d); retrying in %.2fs",
                    exc.error_type,
                    attempt,
                    self._policy.max_retries + 1,
                    delay,
                )
                current_span().event(
                    "patchpilot.llm.retry",
                    {
                        "patchpilot.llm.attempt": attempt,
                        "error.type": exc.error_type,
                        "patchpilot.llm.retry_delay_s": round(delay, 3),
                    },
                )
                self._sleep(delay)
                attempt += 1
                continue
            return response.model_copy(update={"attempts": attempt})
