"""In-memory login rate limiter.

At most MAX_FAILURES failed attempts per (client IP, lowercased identifier) inside
WINDOW_SECONDS. State lives in this process only: it resets on restart and is not
shared between workers, which is acceptable for a single-container self-hosted
deployment.
"""

import time
from collections import deque

MAX_FAILURES = 10
WINDOW_SECONDS = 15 * 60
# Memory bound: random identifiers must not grow the table forever. Past SWEEP_AT keys
# the expired ones are dropped; past MAX_KEYS the oldest keys go (even if still blocked).
SWEEP_AT = 10_000
MAX_KEYS = 50_000

_failures: dict[tuple[str, str], deque[float]] = {}


def _key(ip: str, identifier: str) -> tuple[str, str]:
    return (ip, identifier.strip().lower())


def _prune(key: tuple[str, str], now: float) -> deque[float]:
    q = _failures.get(key)
    if q is None:
        return deque()
    while q and now - q[0] >= WINDOW_SECONDS:
        q.popleft()
    if not q:
        _failures.pop(key, None)
    return q


def retry_after(ip: str, identifier: str, now: float | None = None) -> int:
    """Seconds until another attempt is allowed; 0 when the key is not blocked."""
    now = time.monotonic() if now is None else now
    q = _prune(_key(ip, identifier), now)
    if len(q) < MAX_FAILURES:
        return 0
    return max(1, int(WINDOW_SECONDS - (now - q[0])) + 1)


def _shrink(now: float) -> None:
    if len(_failures) > SWEEP_AT:
        for k in list(_failures):
            _prune(k, now)
    # Dicts keep insertion order, so the first keys are the oldest.
    while len(_failures) > MAX_KEYS:
        _failures.pop(next(iter(_failures)))


def record_failure(ip: str, identifier: str, now: float | None = None) -> None:
    now = time.monotonic() if now is None else now
    key = _key(ip, identifier)
    _prune(key, now)
    _failures.setdefault(key, deque()).append(now)
    _shrink(now)


def reset(ip: str | None = None, identifier: str | None = None) -> None:
    """Forget failures: for one key after a successful login, or everything (tests)."""
    if ip is None and identifier is None:
        _failures.clear()
    else:
        _failures.pop(_key(ip or "", identifier or ""), None)
