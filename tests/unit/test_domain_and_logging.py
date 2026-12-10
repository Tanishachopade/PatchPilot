import logging
import socket
import sys

import pytest

from patchpilot.domain import Outcome, TerminationReason
from patchpilot.log import REDACTED, SecretRedactionFilter, configure_logging
from tests.conftest import NetworkAccessError


def test_termination_reasons_cover_the_agreed_set() -> None:
    assert {r.value for r in TerminationReason} == {
        "patch_submitted",
        "max_steps_reached",
        "max_retries_reached",
        "execution_timeout",
        "token_budget_exceeded",
        "tool_error",
        "model_error",
        "invalid_output",
    }


def test_resolution_is_an_outcome_not_a_termination_reason() -> None:
    # D3: the agent loop can never claim it resolved a task.
    assert "resolved" not in {r.value for r in TerminationReason}
    assert {o.value for o in Outcome} == {
        "resolved",
        "unresolved",
        "not_evaluated",
        "user_rejected",
    }


def _record(msg: str, *args: object) -> logging.LogRecord:
    return logging.LogRecord("patchpilot.test", logging.INFO, __file__, 1, msg, args, None)


def test_redacts_key_shaped_strings_and_known_secrets() -> None:
    redactor = SecretRedactionFilter(secrets=["hunter2-secret"])
    record = _record("key=%s other=%s", "sk-ant-api03-AbC_d-123", "hunter2-secret")
    redactor.filter(record)
    assert record.getMessage() == f"key={REDACTED} other={REDACTED}"


def test_redacts_exception_text() -> None:
    redactor = SecretRedactionFilter()
    try:
        raise ValueError("bad key sk-ant-leaked-in-exception")
    except ValueError:
        record = logging.LogRecord(
            "patchpilot.test", logging.ERROR, __file__, 1, "failed", None, sys.exc_info()
        )
    redactor.filter(record)
    assert record.exc_text is not None
    assert "sk-ant-leaked" not in record.exc_text
    assert REDACTED in record.exc_text


def test_configured_logger_writes_redacted_output(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", secrets=["plain-secret"])
    logging.getLogger("patchpilot.llm").info("using plain-secret and sk-ant-xyz")
    err = capsys.readouterr().err
    assert "plain-secret" not in err
    assert "sk-ant-xyz" not in err
    assert err.count(REDACTED) == 2


def test_network_guard_is_active() -> None:
    # Confirms the autouse fixture in conftest really blocks outbound connections.
    with pytest.raises(NetworkAccessError):
        socket.create_connection(("example.com", 443), timeout=1)
