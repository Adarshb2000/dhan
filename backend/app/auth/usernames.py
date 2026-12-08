"""Username rules and helpers. Pure functions, no DB."""

import re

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

