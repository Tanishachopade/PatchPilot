"""Logging setup with secret redaction.

Named `log` rather than `logging` so it cannot shadow the standard library module.
"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Iterable

# Anthropic API keys start with "sk-ant-", OpenRouter keys with "sk-or-". Redacting by
# pattern also catches keys that reach a log line through an exception message rather
# than our own code.
_KEY_PATTERN = re.compile(r"sk-(?:ant|or)-[A-Za-z0-9_\-]+")
REDACTED = "[REDACTED]"
_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


class SecretRedactionFilter(logging.Filter):
    """Replace known secrets and API-key-shaped strings in log records."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets = [s for s in secrets if s]

    def redact(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, REDACTED)
        return _KEY_PATTERN.sub(REDACTED, text)

    def filter(self, record: logging.LogRecord) -> bool:
        # Render the message once (including %-args), redact it, and freeze it.
        record.msg = self.redact(record.getMessage())
        record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = self.redact(record.exc_text)
        return True


def configure_logging(level: str = "INFO", secrets: Iterable[str] = ()) -> None:
    """Configure the `patchpilot` logger to write redacted records to stderr."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    handler.addFilter(SecretRedactionFilter(secrets))

    logger = logging.getLogger("patchpilot")
    logger.handlers.clear()
    logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False
