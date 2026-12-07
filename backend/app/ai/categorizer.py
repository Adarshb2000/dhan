"""Pass 2: map receipt items to the user's LEAF category paths (R5).

The model's answer is untrusted: any path that is not one of the user's leaf
categories becomes the fallback ``expenses/miscellaneous/other``.
"""

import json
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.llm.base import LLMInvalidJSON, LLMProvider
from app.models import Category

DEFAULT_CATEGORY_PATH = "expenses/miscellaneous/other"
MAX_PATHS_IN_PROMPT = 300

_SYSTEM = "You assign shopping receipt line items to expense categories."


async def load_leaf_paths(session: AsyncSession, user_id: uuid.UUID) -> dict[str, uuid.UUID]:
    rows = await session.execute(
        select(Category.path, Category.id).where(Category.user_id == user_id, Category.is_leaf.is_(True))
    )
    return {path: cid for path, cid in rows.all()}


def _normalise(value) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip().strip("/").lower() or None


def _answers(raw, count: int) -> list:
    """Pull a per-item list of category values out of whatever the model returned."""
    if not isinstance(raw, dict):
        return [None] * count
    entries = raw.get("categories")
    if entries is None:
        entries = raw.get("items")
    if not isinstance(entries, list):
        return [None] * count
    out = []
    for entry in entries[:count]:
        if isinstance(entry, dict):
            entry = entry.get("category", entry.get("category_path", entry.get("path")))
        out.append(entry)
    return out + [None] * (count - len(out))


async def categorize_items(llm: LLMProvider, names: list[str], leaf_paths: dict[str, uuid.UUID]) -> list[str]:
    """One category path per item name (always a key of ``leaf_paths`` or the fallback)."""
    if not names:
        return []
    paths = sorted(leaf_paths)[:MAX_PATHS_IN_PROMPT]
    prompt = (
        "Categorize each receipt item. Reply as JSON "
        '{"categories": [<category path for item 1>, <for item 2>, ...]} with exactly '
        f"{len(names)} entries, in order. Each entry must be one of the allowed paths.\n\n"
        f"Allowed category paths:\n{json.dumps(paths)}\n\nItems:\n{json.dumps(names)}"
    )
    try:
        raw = await llm.generate_json(prompt, system=_SYSTEM)
    except LLMInvalidJSON:
        raw = None  # malformed output is not fatal: everything falls back
    result = []
    for answer in _answers(raw, len(names)):
        path = _normalise(answer)
        result.append(path if path in leaf_paths else DEFAULT_CATEGORY_PATH)
    return result
