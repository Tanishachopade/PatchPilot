"""Core domain vocabulary shared by every layer.

`TerminationReason` and `Outcome` are deliberately separate (design decision D3):
the agent loop knows *why it stopped*, but only grading and human review know
whether the task was actually resolved.
"""

from enum import StrEnum


class TerminationReason(StrEnum):
    """Why the agent loop stopped."""

    PATCH_SUBMITTED = "patch_submitted"
    MAX_STEPS_REACHED = "max_steps_reached"
    MAX_RETRIES_REACHED = "max_retries_reached"
    EXECUTION_TIMEOUT = "execution_timeout"
    TOKEN_BUDGET_EXCEEDED = "token_budget_exceeded"
    TOOL_ERROR = "tool_error"
    MODEL_ERROR = "model_error"
    INVALID_OUTPUT = "invalid_output"


class Outcome(StrEnum):
    """Result of a run after evaluation and human review."""

    RESOLVED = "resolved"
    UNRESOLVED = "unresolved"
    NOT_EVALUATED = "not_evaluated"
    USER_REJECTED = "user_rejected"
