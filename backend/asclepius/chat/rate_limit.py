"""Per-user rate limit for ``POST /api/chat``.

Every chat request costs up to two calls to the configured LLM provider
(SQL generation, then the answer) plus one sandboxed SQL statement, so an
unthrottled client could burn the provider quota or keep the database busy.
Two sliding windows per user: a short burst cap and a daily cap. The daily
cap stands in for a token budget, which the providers do not report back
consistently.

In-memory and per-process, like the login limiter in ``auth/rate_limit.py``.
"""

from __future__ import annotations

import time
from collections import defaultdict, deque
from threading import Lock

PER_MINUTE = 10
PER_DAY = 300

_MINUTE = 60.0
_DAY = 86_400.0

_events: dict[int, deque[float]] = defaultdict(deque)
_lock = Lock()


def check_and_record(user_id: int) -> str | None:
    """Record one chat request for ``user_id``.

    Returns ``None`` when the request is allowed, else a short reason
    (``"minute"`` / ``"day"``) for the 429 response. Refused requests are not
    recorded, so a client that backs off recovers after the window.
    """
    now = time.monotonic()
    with _lock:
        bucket = _events[int(user_id)]
        while bucket and bucket[0] < now - _DAY:
            bucket.popleft()
        if len(bucket) >= PER_DAY:
            return "day"
        recent = sum(1 for t in bucket if t >= now - _MINUTE)
        if recent >= PER_MINUTE:
            return "minute"
        bucket.append(now)
        return None


def reset() -> None:
    """Forget all recorded requests (tests)."""
    with _lock:
        _events.clear()
