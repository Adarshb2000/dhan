"""In-memory login rate limiter.

At most MAX_FAILURES failed attempts per (client IP, lowercased identifier) inside
WINDOW_SECONDS. State lives in this process only: it resets on restart and is not
shared between workers, which is acceptable for a single-container self-hosted
deployment.
"""

import logging
import time
from collections import deque

from app.config import settings

logger = logging.getLogger(__name__)

MAX_FAILURES = 10
WINDOW_SECONDS = 15 * 60
# Memory bound: random identifiers must not grow the table forever. Past SWEEP_AT keys
# the expired ones are dropped; past MAX_KEYS the oldest keys go (even if still blocked).
SWEEP_AT = 10_000
MAX_KEYS = 50_000

_failures: dict[tuple[str, str], deque[float]] = {}


_warned_gateway = False


def should_limit(ip: str) -> bool:
    """False when the per-IP limit must be skipped for this resolved client address.

    With PROXY_MODE=none or caddy (the bundled Caddy publishes 80/443 itself), visitors
    on Docker Desktop and IPv6 visitors forwarded by docker-proxy all arrive as the
    paisa-network gateway. One shared bucket would let anyone lock everyone out, so
    that address is not limited (warned about once).
    """
    global _warned_gateway
    if settings.proxy_mode in ("none", "caddy") and ip == settings.docker_gateway_ip:
        if not _warned_gateway:
            _warned_gateway = True
            logger.warning(
                "Login rate limit skipped for clients that appear as the Docker gateway %s (PROXY_MODE=%s). "
                "See docs/selfhost for how to get real client addresses.",
                ip,
                settings.proxy_mode,
            )
        return False
    return True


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
        _calls.clear()
    else:
        _failures.pop(_key(ip or "", identifier or ""), None)


# Calls that are not failures but must not be free either (a visitor asking for passkey sign-in challenges).
_calls: dict[tuple[str, str], deque[float]] = {}


def too_many_calls(ip: str, kind: str, limit: int, window: float, now: float | None = None) -> bool:
    """Count one call; True when this IP already made ``limit`` calls of this kind inside ``window`` seconds (the
    refused call is not counted). Memory is bounded like the failure table. Reset by ``reset()`` with no arguments."""
    now = time.monotonic() if now is None else now
    key = (ip, kind)
    q = _calls.setdefault(key, deque())
    while q and now - q[0] >= window:
        q.popleft()
    if len(q) >= limit:
        return True
    q.append(now)
    while len(_calls) > MAX_KEYS:
        _calls.pop(next(iter(_calls)))
    return False
