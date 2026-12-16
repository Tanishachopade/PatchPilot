"""Links from a PatchPilot run to its trace in the Jaeger UI.

No trace id is stored anywhere (no database migration). Instead the link is a
Jaeger *tag search* for the run id that every trace already carries:
`patchpilot.run_id` on standalone agent runs and `patchpilot.eval.run_id` on
evaluation runs. A time window around the run keeps the search fast.

Every input is validated, and the query string is built with `urlencode`, so a
value can never inject extra parameters or markup into the link.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from enum import StrEnum
from urllib.parse import urlencode, urlsplit, urlunsplit

RUN_ID = re.compile(r"[0-9a-f]{32}")
SERVICE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
# Spans are recorded around the stored timestamps; allow for clock skew and for
# runs whose record timestamps bracket the trace only loosely.
WINDOW_MARGIN = timedelta(minutes=10)
FALLBACK_LOOKBACK = "7d"  # when the run's times are unknown


class RunKind(StrEnum):
    AGENT = "patchpilot.run_id"  # `patchpilot agent run`
    EVAL = "patchpilot.eval.run_id"  # one run of an evaluation experiment


def normalise_base_url(url: str) -> str | None:
    """The Jaeger UI base URL without a trailing slash, or None if it is not a plain
    http(s) URL (no credentials, query or fragment)."""
    try:
        parts = urlsplit(url.strip())
        parts.port  # noqa: B018 - raises ValueError for an invalid port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if parts.query or parts.fragment:
        return None
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))


def trace_search_params(
    kind: RunKind,
    run_id: str,
    service: str,
    started: datetime | None = None,
    finished: datetime | None = None,
) -> dict[str, str] | None:
    """Jaeger search parameters that find exactly this run's trace, or None if an
    input is not valid. The same parameters work for the UI (`/search`) and the
    query API (`/api/traces`)."""
    if not RUN_ID.fullmatch(run_id) or not SERVICE.fullmatch(service):
        return None
    params = {"service": service, "tags": json.dumps({kind.value: run_id}), "limit": "20"}
    if started is not None and started.tzinfo is not None:
        end = finished if finished is not None and finished.tzinfo is not None else started
        params["lookback"] = "custom"
        params["start"] = str(_micros(started - WINDOW_MARGIN))
        params["end"] = str(_micros(max(end, started) + WINDOW_MARGIN))
    else:
        params["lookback"] = FALLBACK_LOOKBACK
    return params


def trace_search_url(
    base_url: str,
    kind: RunKind,
    run_id: str,
    service: str,
    started: datetime | None = None,
    finished: datetime | None = None,
) -> str | None:
    """A Jaeger UI link to this run's trace, or None when no valid link exists."""
    base = normalise_base_url(base_url)
    params = trace_search_params(kind, run_id, service, started, finished)
    if base is None or params is None:
        return None
    return f"{base}/search?{urlencode(params)}"


def parse_timestamp(value: str | None) -> datetime | None:
    """A timezone-aware datetime from a stored ISO timestamp, or None."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _micros(moment: datetime) -> int:
    return int(moment.timestamp() * 1_000_000)
