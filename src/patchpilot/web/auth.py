"""Access token for the web UI (decision D1) and the UI process's secret-free check.

`patchpilot web` creates a random token for each start (256 bits), prints the
sign-in URL once in the terminal, and passes only the token's SHA-256 to the UI
process, in its environment (never on the command line, which other users can read
with `ps`). The UI compares hashes in constant time. A browser session that has not
presented the token sees only the sign-in form: no page, no job and no patch.

The token protects against other local web pages and programs that can reach
127.0.0.1 (Streamlit accepts WebSocket connections from any localhost origin, on
any port). It does not protect against processes running as the same OS user, which
can read the UI's environment and the jobs directory anyway.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from collections.abc import Mapping

TOKEN_HASH_ENV = "PATCHPILOT_WEB_TOKEN_SHA256"
MAX_TOKEN_CHARS = 200
_HASH = re.compile(r"[0-9a-f]{64}")
# Names of variables that must never reach the UI process (checked on start).
_SECRET_NAME = re.compile(r"(API_?KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL)", re.IGNORECASE)


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def expected_hash(env: Mapping[str, str]) -> str | None:
    value = env.get(TOKEN_HASH_ENV, "")
    return value if _HASH.fullmatch(value) else None


def check_token(candidate: str | None, expected: str) -> bool:
    if not candidate or len(candidate) > MAX_TOKEN_CHARS:
        return False
    return hmac.compare_digest(token_hash(candidate.strip()), expected)


def secret_names(env: Mapping[str, str]) -> list[str]:
    """Non-empty environment variables that look like credentials (our own token hash
    aside). Empty ones hold nothing: Streamlit itself sets MAPBOX_API_KEY to ""."""
    return sorted(n for n, v in env.items() if v and n != TOKEN_HASH_ENV and _SECRET_NAME.search(n))
