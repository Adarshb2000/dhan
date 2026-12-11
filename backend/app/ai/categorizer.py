"""Pass 2: map receipt items to the user's LEAF category paths (R5).

The model's answer is untrusted: any path that is not one of the user's leaf
categories becomes the fallback ``expenses/miscellaneous/other``.
"""

import json
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.llm.base import LLMInvalidJSON, LLMProvider
from app.ai.merchant_rules import FALLBACK_PATH, income_rule_category, known_category, non_spend_reason
from app.categories.kinds import INCOME_FALLBACK_PATH, category_kind
from app.models import Category

DEFAULT_CATEGORY_PATH = FALLBACK_PATH
MAX_PATHS_IN_PROMPT = 300

_SYSTEM = "You assign shopping receipt line items to expense categories."


async def load_leaf_paths(
    session: AsyncSession, user_id: uuid.UUID, kind: str | None = None
) -> dict[str, uuid.UUID]:
    """The user's leaf categories {path: id}; ``kind`` ("expense" | "income") restricts the tree."""
    rows = await session.execute(
        select(Category.path, Category.id).where(Category.user_id == user_id, Category.is_leaf.is_(True))
    )
    return {path: cid for path, cid in rows.all() if kind is None or category_kind(path) == kind}


def income_fallback_path(leaf_paths: dict[str, uuid.UUID]) -> str | None:
    """``income/other-income``; else ``income/salary``, else the first income leaf by path that is
    neither dividends nor interest (a fallback must not mislabel); else any income leaf; else None."""
    if INCOME_FALLBACK_PATH in leaf_paths:
        return INCOME_FALLBACK_PATH
    income = sorted(p for p in leaf_paths if category_kind(p) == "income")
    if "income/salary" in income:
        return "income/salary"
    neutral = [p for p in income if p not in ("income/dividends", "income/interest")]
    if neutral:
        return neutral[0]
    return income[0] if income else None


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


async def categorize_items(
    llm: LLMProvider,
    names: list[str],
    leaf_paths: dict[str, uuid.UUID],
    fallback: str = DEFAULT_CATEGORY_PATH,
    context: str | None = None,
    default_path: str | None = None,
) -> list[str]:
    """One category path per item name (always a key of ``leaf_paths`` or ``fallback``).

    ``leaf_paths`` is the CANDIDATE list the model may choose from. ``context`` (store
    name plus a short line of receipt text) tells the model where the items were bought."""
    if not names:
        return []
    paths = sorted(leaf_paths)[:MAX_PATHS_IN_PROMPT]
    prompt = (
        "Categorize each receipt item. Reply as JSON "
        '{"categories": [<category path for item 1>, <for item 2>, ...]} with exactly '
        f"{len(names)} entries, in order. Each entry must be one of the allowed paths.\n\n"
        f"Allowed category paths:\n{json.dumps(paths)}\n\n"
        + (
            f"Receipt context: {context}\n"
            + (f"Default category for this store: {default_path}\n" if default_path else "")
            +
            "Use the store to understand the items: dishes and drinks from a restaurant, cafe or "
            "food-delivery order belong to the food categories.\n\n"
            if context
            else ""
        )
        + f"Items:\n{json.dumps(names)}"
    )
    try:
        raw = await llm.generate_json(prompt, system=_SYSTEM)
    except LLMInvalidJSON:
        raw = None  # malformed output is not fatal: everything falls back
    result = []
    for answer in _answers(raw, len(names)):
        path = _normalise(answer)
        result.append(path if path in leaf_paths else fallback)
    return result


_MESSAGE_SYSTEM = "You categorise one bank or card transaction by what the money was spent on."
MESSAGE_DESCRIPTION_LIMIT = 200
ABSTAIN = "<none>"  # the model answered "none": a deliberate fallback, not a failure
_NONE_WORDS = {"none", "n/a", "unknown"}

# Shared by every message prompt: the merchant decides the category, the bank never does.
_MESSAGE_RULES = (
    "Categorise what the money was spent on at the merchant or payee. The bank or card "
    "issuer is only the payment channel and never decides the category. Choose a bank-fee, "
    "charge or interest category only when the text explicitly says fee, charge, interest, "
    "penalty or GST on charges. "
)


async def load_expense_groups(session: AsyncSession, user_id: uuid.UUID) -> dict[str, str]:
    """Top-level expense groups: {path: name}, e.g. {"expenses/essentials": "Essentials"}."""
    rows = await session.execute(
        select(Category.path, Category.name).where(
            Category.user_id == user_id, Category.level == 1, Category.path.like("expenses/%")
        )
    )
    return {path: name for path, name in rows.all()}


def _answer(raw, *keys):
    if not isinstance(raw, dict):
        return None
    for key in keys:
        if key in raw:
            return raw[key]
    return None


async def _ask(llm: LLMProvider, prompt: str):
    try:
        return await llm.generate_json(prompt, system=_MESSAGE_SYSTEM)
    except Exception:  # noqa: BLE001 — a categorisation failure must never fail the task
        return None


def _context(tx_type: str, merchant: str | None, raw_description: str | None) -> str:
    description = " ".join((raw_description or "").split())[:MESSAGE_DESCRIPTION_LIMIT]
    return f"Type: {tx_type}\nMerchant: {merchant or 'unknown'}\nDescription: {description}"


async def _single_stage(
    llm, candidates: dict[str, uuid.UUID], tx_type, merchant, raw_description, allow_none: bool = False
) -> str | None:
    reply = '"<one allowed path, or none>"' if allow_none else '"<one allowed path>"'
    prompt = (
        f"{_MESSAGE_RULES}"
        + ("If you are not confident, answer none. " if allow_none else "")
        + f'Reply as JSON {{"category": {reply}}}.\n\n'
        f"Allowed category paths:\n{json.dumps(sorted(candidates)[:MAX_PATHS_IN_PROMPT], separators=(',', ':'))}\n\n"
        + _context(tx_type, merchant, raw_description)
    )
    answer = _answer(await _ask(llm, prompt), "category", "category_path", "path")
    if allow_none and isinstance(answer, str) and answer.strip().lower() in _NONE_WORDS:
        return ABSTAIN
    path = _normalise(answer)
    return path if path in candidates else None


async def _two_stage(llm, groups: dict[str, str], leaves: dict[str, uuid.UUID], tx_type, merchant, raw_description):
    """Stage 1 picks a top-level group, stage 2 a leaf inside it; each answer is validated."""
    names = {name.strip().lower(): path for path, name in groups.items()}
    prompt1 = (
        f"{_MESSAGE_RULES}"
        "First choose the expense group. If the merchant is a general marketplace (Amazon, Flipkart), "
        "a person, a cash withdrawal, or you are not confident, answer none. "
        'Reply as JSON {"group": "<one allowed group, or none>"}.\n\n'
        f"Allowed groups:\n{json.dumps(sorted(groups.values()), separators=(',', ':'))}\n\n"
        + _context(tx_type, merchant, raw_description)
    )
    group = _answer(await _ask(llm, prompt1), "group", "group_name", "name")
    if isinstance(group, str) and group.strip().lower() in _NONE_WORDS:
        return ABSTAIN
    group_path = names.get(group.strip().lower()) if isinstance(group, str) else None
    if group_path is None:
        return None
    inside = {p: i for p, i in leaves.items() if p.startswith(group_path + "/")}
    if not inside:
        return None
    return await _single_stage(llm, inside, tx_type, merchant, raw_description, allow_none=True)


async def categorize_message(
    session: AsyncSession,
    llm: LLMProvider | None,
    user_id: uuid.UUID,
    leaf_paths: dict[str, uuid.UUID],
    tx_type: str,
    merchant: str | None,
    raw_description: str | None,
    use_llm: bool = True,
    rule_text: str | None = None,
) -> tuple[str, str]:
    """(category path, source) for one SMS / email transaction. Never raises.

    The result is always of the transaction's kind: a debit gets an expense path, a credit an
    income path (K3). ``leaf_paths`` may hold both trees; each branch filters its own.
    debit: the user's own history for the merchant, then built-in keyword rules, then a
    two-stage LLM (group, then leaf), else ``expenses/miscellaneous/other``. Every
    candidate must be one of the user's current expense leaves, else the next step runs.
    credit: built-in income rules, then (``use_llm``) a single LLM stage over the income leaves,
    else ``income/other-income`` (any income leaf if the user deleted it). The caller guarantees
    an income leaf exists before asking for a credit. Income rules scan the merchant plus ``rule_text``
    (an email's subject, so footers never decide); without it they scan the description (SMS).
    ``source`` is ``history`` | ``rule`` | ``llm`` | ``llm_abstain`` | ``fallback``.
    """
    # Only the LLM calls swallow errors (inside _ask); a database error must propagate
    # (on asyncpg it aborts the transaction, and hiding it breaks the next statement).
    if tx_type == "debit":
        expense = {p: i for p, i in leaf_paths.items() if category_kind(p) == "expense"}
        known = await known_category(session, user_id, expense, merchant, raw_description_limited(raw_description))
        if known is not None:
            return known[0], known[1]
        if non_spend_reason(merchant, raw_description_limited(raw_description)):
            return DEFAULT_CATEGORY_PATH, "rule"  # cash / person-to-person: no spend category fits
        expense_leaves = {p: i for p, i in expense.items() if p.startswith("expenses/")}
        groups = await load_expense_groups(session, user_id)
        path = await _two_stage(llm, groups, expense_leaves, tx_type, merchant, raw_description) if groups and llm is not None else None
        if path == ABSTAIN:
            return DEFAULT_CATEGORY_PATH, "llm_abstain"
        return (path, "llm") if path else (DEFAULT_CATEGORY_PATH, "fallback")
    income = {p: i for p, i in leaf_paths.items() if category_kind(p) == "income"}
    fallback = income_fallback_path(income) or INCOME_FALLBACK_PATH
    rule = income_rule_category(
        income, merchant, rule_text if rule_text is not None else raw_description_limited(raw_description)
    )
    if rule is not None:
        return rule, "rule"
    if not income or not use_llm or llm is None:  # no model: a re-read of a stored reading (Phase 22.9)
        return fallback, "fallback"
    path = await _single_stage(llm, income, tx_type, merchant, raw_description, allow_none=True)
    if path == ABSTAIN:
        return fallback, "llm_abstain"
    return (path, "llm") if path else (fallback, "fallback")


def raw_description_limited(text: str | None) -> str:
    return " ".join((text or "").split())[:MESSAGE_DESCRIPTION_LIMIT]


async def store_default_category(
    session: AsyncSession, user_id: uuid.UUID, leaf_paths: dict[str, uuid.UUID], store_name: str | None
) -> str | None:
    """History-then-rules default category for a receipt's store, or None."""
    known = await known_category(session, user_id, leaf_paths, store_name)
    return known[0] if known else None
