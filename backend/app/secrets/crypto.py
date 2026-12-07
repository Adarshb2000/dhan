"""Fernet encryption for remembered document passwords. Pure functions: no DB, no FastAPI.

``SECRETS_KEY`` is a comma-separated list of Fernet keys: the first one encrypts, all of
them decrypt (key rotation). Plaintext must never be logged or put in an exception message.
"""

import logging
import re
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from app.config import settings

logger = logging.getLogger(__name__)

PAN_PATTERN = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
HINT_PREFIX = "••••"


class DecryptFailed(Exception):
    """The ciphertext cannot be opened with the configured keys."""


@lru_cache(maxsize=8)
def _build(raw: str) -> MultiFernet | None:
    keys = [k.strip() for k in (raw or "").split(",") if k.strip()]
    if not keys:
        return None
    try:
        return MultiFernet([Fernet(k.encode()) for k in keys])
    except (ValueError, TypeError):  # never echo the key
        logger.warning("SECRETS_KEY is set but is not a valid Fernet key list; remembering passwords is disabled")
        return None


def get_fernet(raw: str | None = None) -> MultiFernet | None:
    return _build(settings.secrets_key if raw is None else raw)


def secrets_enabled(raw: str | None = None) -> bool:
    return get_fernet(raw) is not None


def encrypt(value: str, raw: str | None = None) -> bytes:
    fernet = get_fernet(raw)
    if fernet is None:
        raise RuntimeError("secrets are disabled")
    return fernet.encrypt(value.encode("utf-8"))


def decrypt(ciphertext: bytes, raw: str | None = None) -> str:
    fernet = get_fernet(raw)
    if fernet is None:
        raise DecryptFailed("secrets are disabled")
    try:
        return fernet.decrypt(bytes(ciphertext)).decode("utf-8")
    except (InvalidToken, UnicodeDecodeError) as exc:
        raise DecryptFailed(exc.__class__.__name__) from None


def hint_for(value: str, kind: str = "pdf_password") -> str:
    """Masked display value. It must not reveal much: a PAN shows its last character only (the
    check letter); a PDF password shows nothing."""
    return HINT_PREFIX + (value[-1:] if kind == "pan" else "")
