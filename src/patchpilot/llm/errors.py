"""Provider-independent LLM error hierarchy.

Adapters translate SDK exceptions into these classes, so retry logic and the
agent never depend on a specific SDK. The key split is retryable (transient:
the same request may succeed later) versus fatal (retrying cannot help).
"""

from __future__ import annotations


class LLMError(Exception):
    """Base class for all LLM provider errors."""

    error_type: str = "llm_error"


class RetryableLLMError(LLMError):
    """A transient failure. `retry_after_s` is the server's suggested wait, if given."""

    error_type = "retryable"

    def __init__(self, message: str, *, retry_after_s: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class RateLimitError(RetryableLLMError):
    error_type = "rate_limit"


class OverloadedError(RetryableLLMError):
    error_type = "overloaded"


class ServerError(RetryableLLMError):
    error_type = "server"


class LLMTimeoutError(RetryableLLMError):
    error_type = "timeout"


class LLMConnectionError(RetryableLLMError):
    error_type = "connection"


class FatalLLMError(LLMError):
    """A failure that retrying the same request cannot fix."""

    error_type = "fatal"


class AuthenticationError(FatalLLMError):
    error_type = "authentication"


class PermissionDeniedError(FatalLLMError):
    error_type = "permission_denied"


class BadRequestError(FatalLLMError):
    error_type = "bad_request"


class NotFoundError(FatalLLMError):
    error_type = "not_found"


class QuotaExceededError(FatalLLMError):
    """A rate limit or quota that resets too late for retries within one run to help
    (for example a daily cap on free models)."""

    error_type = "quota_exceeded"


class UnexpectedChargeError(FatalLLMError):
    """The provider reported a charge for a model configured as free."""

    error_type = "unexpected_charge"


class RetriesExhaustedError(FatalLLMError):
    """Every retry of a transient failure also failed."""

    error_type = "retries_exhausted"

    def __init__(self, attempts: int, last_error: RetryableLLMError) -> None:
        super().__init__(f"Gave up after {attempts} attempts; last error: {last_error}")
        self.attempts = attempts
        self.last_error = last_error


class ReplayExhaustedError(FatalLLMError):
    """The replay script has no more steps; the caller made more calls than scripted."""

    error_type = "replay_exhausted"


class ReplayMismatchError(FatalLLMError):
    """A request did not match the expectation recorded in the replay script."""

    error_type = "replay_mismatch"
