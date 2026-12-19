"""Username rules and helpers. Pure functions, no DB."""

import re
import unicodedata
from collections.abc import Iterator

USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,31}$")
USERNAME_MAX = 32


def normalize_username(value: str) -> str:
    """Trim and lowercase, then require the username pattern."""
    value = value.strip().lower()
    if not USERNAME_RE.match(value):
        raise ValueError(
            "username must be 3-32 characters: lowercase letters, digits, '.', '_' or '-', "
            "starting with a letter or digit"
        )
    return value


def usernames_from_email(email: str) -> Iterator[str]:
    """Valid usernames for the person behind ``email``, best first and without end: "asha", "asha-2", "asha-3"...

    The part before "@" (and before a "+tag") is used, with accents dropped and anything else invalid turned into "-".
    """
    local = email.split("@", 1)[0].split("+", 1)[0].lower()
    ascii_local = unicodedata.normalize("NFKD", local).encode("ascii", "ignore").decode()
    base = re.sub(r"[^a-z0-9._-]+", "-", ascii_local).strip("._-")
    if len(base) < 3:
        base = f"user-{base}" if base else "user"
    base = base[:USERNAME_MAX]
    yield base
    n = 2
    while True:
        suffix = f"-{n}"
        yield base[: USERNAME_MAX - len(suffix)] + suffix
        n += 1
