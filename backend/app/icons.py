"""One emoji as an icon (Phase 22.13): accounts, categories and tags.

No third-party library: a value is one emoji "grapheme", that is, an emoji base (a pictograph, a flag made of two
regional indicators, a keycap) with optional skin tone, variation selector, and ZWJ-joined further emoji. Anything
else (text, digits, two emoji, a lone modifier) is refused. Empty means no icon."""

import re
from typing import Annotated

from pydantic import AfterValidator

MAX_LENGTH = 16  # the column: long enough for a family or a flag with a tag sequence

_ZWJ = "\u200d"
_VS16 = "\ufe0f"
_KEYCAP = "\u20e3"
_TONE = "[\U0001F3FB-\U0001F3FF]"
_TAGS = "[\U000E0020-\U000E007F]"  # a subdivision flag (England) is a black flag followed by tag letters
_PICTO = (
    "[\u00a9\u00ae\u203c\u2049\u2122\u2139\u2194-\u21aa\u231a-\u23ff\u24c2\u25aa-\u25fe\u2600-\u27bf"
    "\u2934\u2935\u2b05-\u2b55\u3030\u303d\u3297\u3299\U0001F000-\U0001F1E5\U0001F200-\U0001F3FA\U0001F400-\U0001FAFF]"
)
_ONE = rf"(?:{_PICTO}(?:{_TONE}|{_VS16})?(?:{_TAGS}+)?)"
_EMOJI = re.compile(rf"(?:[0-9#*]{_VS16}?{_KEYCAP}|[\U0001F1E6-\U0001F1FF]{{2}}|{_ONE}(?:{_ZWJ}{_ONE})*)")


def clean_icon(value: str | None) -> str | None:
    """The icon, or None for empty. Raises ValueError unless it is exactly one emoji."""
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    if len(value) > MAX_LENGTH or not _EMOJI.fullmatch(value):
        raise ValueError("Pick one emoji")
    return value


Icon = Annotated[str | None, AfterValidator(clean_icon)]
