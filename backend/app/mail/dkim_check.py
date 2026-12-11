"""DKIM check of a received message (Phase 22.5), done by Paisa itself on the raw bytes.

Paisa's SMTP receiver takes mail from any peer and the Cloudflare worker forwards no verdict, so a From header alone
proves nothing. A mail counts as "from its sender" only when it carries a valid DKIM signature whose signing domain
(``d=``) is the From domain or a parent of it. The Authentication-Results header inside a message is never read: the
sender controls it.

The check runs in a worker thread with a short DNS timeout; any failure (DNS, parse, bad key, missing library) means
"not verified". Nothing is logged except that a check failed, never a domain or an address.
"""

import asyncio
import logging
import re
import threading
import time
from email import message_from_bytes, policy
from email.utils import parseaddr

import dkim

from app.config import settings

logger = logging.getLogger(__name__)

DNS_TIMEOUT = 5
MAX_SIGNATURES = 3  # a signature costs a DNS lookup: look at the first few only
# Mailboxes anyone can open or forward from: a mail from one of these says nothing about a bank.
_WEBMAIL = re.compile(
    r"(?:^|\.)(?:gmail\.com|googlemail\.com|outlook\.com|hotmail\.com|live\.com|icloud\.com|me\.com|yahoo\.[a-z.]+)$"
)


def from_domain(from_header: str | None) -> str | None:
    address = parseaddr(from_header or "")[1].strip().lower()
    local, at, domain = address.rpartition("@")
    domain = domain.strip().rstrip(".")
    return domain if at and local and domain else None


def is_webmail(domain: str) -> bool:
    return _WEBMAIL.search(domain) is not None


_lookup_txt = dkim.dnsplug.get_txt  # the network call; tests stand in for it
_CACHE_TTL = 300  # a key that was found
_CACHE_TTL_MISS = 60  # no key, or the lookup failed: remembered too, so a flood of mail cannot cost a lookup each
_CACHE_MAX = 1024
_cache: dict[bytes, tuple[float, bytes | None]] = {}
_cache_lock = threading.Lock()


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _cached_txt(name: bytes, timeout: int = DNS_TIMEOUT) -> bytes | None:
    """The DKIM key record for ``selector._domainkey.d`` (the name is that pair), cached for a few minutes, misses
    and failures included. Handed to dkimpy as its ``dnsfunc``."""
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(name)
        if hit is not None and hit[0] > now:
            return hit[1]
    try:
        value = _lookup_txt(name, timeout=timeout)
    except Exception:  # noqa: BLE001 - a failed lookup is a miss
        value = None
    with _cache_lock:
        if len(_cache) >= _CACHE_MAX:
            _cache.clear()
        _cache[name] = (now + (_CACHE_TTL if value else _CACHE_TTL_MISS), value)
    return value


def _verify_one(raw: bytes, index: int) -> bool:
    """One signature, checked against its key in DNS. Separate so tests can stand in for the network."""
    return bool(dkim.DKIM(raw, timeout=DNS_TIMEOUT).verify(index, dnsfunc=_cached_txt))


# A mail can pass DKIM while the text Paisa reads is not what was signed. These make it "not verified":
_ONCE_ONLY = ("from", "subject", "date", "content-type")  # a second copy can be prepended; the parser may read it
_MUST_BE_SIGNED = ("from", "subject")  # the model reads the subject: an unsigned one can be swapped
# ``l=`` signs only the first N bytes of the body: anything appended after them is unsigned.


def _tags(signature: str) -> dict[str, str]:
    out = {}
    for part in str(signature).split(";"):
        key, _, value = part.partition("=")
        if key.strip():
            out[key.strip().lower()] = "".join(value.split())
    return out


def _aligned_sync(raw: bytes, domain: str) -> str | None:
    try:
        message = message_from_bytes(raw, policy=policy.compat32)
        signatures = message.get_all("DKIM-Signature") or []
        if any(len(message.get_all(name) or []) > 1 for name in _ONCE_ONLY):
            return None
    except Exception:  # noqa: BLE001 - an unreadable message is simply unsigned
        return None
    for index, header in enumerate(signatures[:MAX_SIGNATURES]):
        tags = _tags(header)
        d = tags.get("d", "").lower().rstrip(".")
        if not d or not (domain == d or domain.endswith("." + d)):
            continue  # signed for someone else: not worth a lookup
        signed = {name.strip().lower() for name in tags.get("h", "").split(":")}
        if "l" in tags or not all(name in signed for name in _MUST_BE_SIGNED):
            continue
        try:
            if _verify_one(raw, index):
                return d
        except Exception as exc:  # noqa: BLE001 - DNS failure, bad key, malformed signature: not verified
            logger.info("dkim check failed (%s)", exc.__class__.__name__)
    return None


async def aligned_domain(raw: bytes, from_header: str | None) -> str | None:
    """The signing domain of a valid DKIM signature aligned with the From domain, else None."""
    domain = from_domain(from_header)
    if domain is None or is_webmail(domain) or domain == settings.mail_domain.strip().lower():  # the user's own address
        return None
    return await asyncio.to_thread(_aligned_sync, raw, domain)
