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


def slugify_username(email: str) -> str:
    """Email local part reduced to the username pattern (padded to 3+ chars with '-user')."""
    local = email.split("@", 1)[0].lower()
    slug = re.sub(r"[^a-z0-9._-]+", "-", local).strip("-._")
    if not slug:
        slug = "user"
    if len(slug) < 3:
        slug = slug + "-user"
    return slug[:USERNAME_MAX]


def assign_usernames(emails: list[str]) -> list[str]:
    """One username per email, in order; collisions get -2, -3... suffixes (staying within 32 chars).

    The migration f5a7b9c1d3e4 keeps a frozen copy of this logic.
    """
    taken: set[str] = set()
    result = []
    for email in emails:
        base = slugify_username(email)
        candidate, n = base, 1
        while candidate in taken:
            n += 1
            suffix = f"-{n}"
            candidate = base[: USERNAME_MAX - len(suffix)] + suffix
        taken.add(candidate)
        result.append(candidate)
    return result
