"""Deterministic merchant knowledge: key normalisation, built-in keyword rules and
the user's own history. No LLM, no network. Every candidate path returned here is
checked against the user's CURRENT leaf paths by the caller's helpers."""

import re
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Transaction, TransactionComponent

FALLBACK_PATH = "expenses/miscellaneous/other"  # never learned from: it is "unknown", not a category
HISTORY_LIMIT = 500  # most recent confirmed expenses scanned (bounded, one query)

_SUFFIXES = ("pvt ltd", "private limited", "private", "limited", "ltd", "india", "com")
_PUNCT = re.compile(r"[^a-z0-9]+")


def _light(text: str | None) -> str:
    """Lowercase, punctuation to single spaces."""
    return _PUNCT.sub(" ", (text or "").lower()).strip()


def normalise_merchant(text: str | None) -> str:
    """Merchant key: lowercase; drop a ``vpa `` prefix and anything from ``@`` on; strip
    punctuation; drop trailing company suffixes; collapse spaces."""
    value = (text or "").lower().strip()
    if value.startswith("vpa "):
        value = value[4:]
    value = value.split("@", 1)[0]
    tokens = _light(value).split()
    changed = True
    while changed and tokens:
        changed = False
        for suffix in _SUFFIXES:
            parts = suffix.split()
            if len(tokens) > len(parts) and tokens[-len(parts):] == parts:
                tokens = tokens[: -len(parts)]
                changed = True
    return " ".join(tokens)


# keyword (matched on token boundaries) -> leaf path
_RULE_GROUPS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("bigbasket", "blinkit", "zepto", "dmart", "more retail", "reliance fresh", "jiomart",
      "natures basket", "spencer"), "expenses/essentials/groceries"),
    (("swiggy", "zomato"), "expenses/food-and-dining/order-in-delivery"),
    (("uber", "ola", "rapido", "namma metro", "bmtc", "irctc"), "expenses/essentials/transportation"),
    (("netflix", "spotify", "hotstar", "prime video", "amazon prime", "youtube premium", "apple com bill"),
     "expenses/lifestyle/subscriptions"),
    (("bescom", "tata power", "airtel", "jio", "act fibernet", "vodafone", "vi recharge", "bwssb",
      "electricity"), "expenses/essentials/utilities"),
    (("apollo", "pharmeasy", "1mg", "netmeds", "pharmacy", "hospital"), "expenses/essentials/healthcare"),
    (("bookmyshow", "pvr", "inox"), "expenses/entertainment/movies-and-shows"),
    (("makemytrip", "indigo", "air india", "vistara", "goibibo"), "expenses/travel/flights"),
    (("cult fit", "cultfit"), "expenses/lifestyle/fitness-and-sports"),
    (("myntra", "ajio", "nykaa fashion"), "expenses/lifestyle/clothing-and-accessories"),
    (("nykaa",), "expenses/lifestyle/personal-care"),  # after "nykaa fashion": first match wins
)
# Most specific (most tokens) first: "nykaa fashion" before "nykaa", "amazon prime" before any "amazon".
RULES: tuple[tuple[str, str], ...] = tuple(
    sorted(
        ((_light(keyword), path) for keywords, path in _RULE_GROUPS for keyword in keywords),
        key=lambda rule: -len(rule[0].split()),
    )
)


def rule_category(leaf_paths: dict, *texts: str | None) -> str | None:
    """The first (most specific) built-in rule whose keyword appears as whole tokens in any
    text. If the user lacks that rule's leaf the answer is None: a less specific keyword
    must not take over ("nykaa fashion" never becomes personal-care)."""
    haystacks = [f" {_light(t)} " for t in texts if t]
    for keyword, path in RULES:
        needle = f" {keyword} "
        if any(needle in h for h in haystacks):
            return path if path in leaf_paths else None
    return None


# Credit (income) rules: token-boundary, linear patterns over the lowercased, punctuation-free text
# ("Int. Cr" reads "int cr"). First match wins (refunds before interest: "interest-free EMI" footers); the leaf must be one of the user's income leaves.
_INCOME_RULES: tuple[tuple[re.Pattern, str], ...] = (
    (re.compile(r"\b(?:salary|sal cr|payroll)\b"), "income/salary"),
    (re.compile(r"\b(?:refunds?|cashback|reversal)\b"), "income/refunds-and-cashback"),
    (re.compile(r"\b(?:interest|int cr|int pd)\b"), "income/interest"),
)


def income_rule_category(leaf_paths: dict, *texts: str | None) -> str | None:
    """Built-in keyword rule for a credit; None when nothing matches or the user lacks the leaf."""
    haystacks = [_light(t) for t in texts if t]
    for pattern, path in _INCOME_RULES:
        if any(pattern.search(h) for h in haystacks):
            return path if path in leaf_paths else None
    return None


async def history_category(
    session: AsyncSession, user_id: uuid.UUID, merchant: str | None, leaf_paths: dict[str, uuid.UUID]
) -> str | None:
    """Category of the user's most recent CONFIRMED expense with the same merchant key:
    its largest component. Rows the user booked by hand (ai_source 'manual') rank before
    AI-booked ones; a row whose winning category is the fallback (or no longer a leaf) is
    skipped and the scan continues. Two queries regardless of history size."""
    key = normalise_merchant(merchant)
    if not key:
        return None
    rows = (
        await session.execute(
            select(Transaction.id, Transaction.description, Transaction.ai_source)
            .where(
                Transaction.user_id == user_id,
                Transaction.status == "confirmed",
                Transaction.type == "expense",
            )
            .order_by(Transaction.date.desc(), Transaction.id.desc())
            .limit(HISTORY_LIMIT)
        )
    ).all()
    matches = [(i, source) for i, description, source in rows if normalise_merchant(description) == key]
    if not matches:
        return None
    ranked = [i for i, source in matches if source == "manual"] + [i for i, source in matches if source != "manual"]
    components = (
        await session.execute(
            select(TransactionComponent.transaction_id, TransactionComponent.category_id)
            .where(TransactionComponent.transaction_id.in_(ranked))
            .order_by(TransactionComponent.amount.desc(), TransactionComponent.id)
        )
    ).all()
    winner: dict[uuid.UUID, uuid.UUID] = {}
    for tx_id, category_id in components:
        winner.setdefault(tx_id, category_id)  # largest component first
    by_id = {cid: path for path, cid in leaf_paths.items()}
    for tx_id in ranked:
        path = by_id.get(winner.get(tx_id))
        if path is not None and path != FALLBACK_PATH:
            return path
    return None


async def known_category(
    session: AsyncSession,
    user_id: uuid.UUID,
    leaf_paths: dict[str, uuid.UUID],
    merchant: str | None,
    description: str | None = None,
) -> tuple[str, str] | None:
    """(path, 'history' | 'rule') for a merchant, or None. History wins over rules."""
    path = await history_category(session, user_id, merchant, leaf_paths)
    if path is not None:
        return path, "history"
    # The merchant decides; the description (footers, disclaimers) only when there is no merchant.
    texts = (normalise_merchant(merchant), merchant) if merchant else (description,)
    path = rule_category(leaf_paths, *texts)
    if path is not None:
        return path, "rule"
    return None


# --- deterministic "no single spend category" cases: cash withdrawals and marketplaces ---------------------------
# (Person-to-person transfers are NOT decided here: brands look like names, so the LLM
# stage-1 prompt handles them with its "none" option.)

_ATM_DESC = re.compile(
    r"\batm[ \t]+(?:withdrawal|wdl|cash)\b|\bcash[ \t]+withdrawal\b|\bwithdrawn[^\n]{0,40}?\batm\b",
    re.IGNORECASE,
)
_ATM_MERCHANT = re.compile(r"\batm\b|" + _ATM_DESC.pattern, re.IGNORECASE)


def is_cash_withdrawal(merchant: str | None, description: str | None) -> bool:
    """ATM / cash withdrawal. A bare "ATM" counts only as (part of) the merchant; in free
    text it must read "ATM withdrawal/wdl/cash", "cash withdrawal" or "withdrawn ... ATM"
    ("Never share your ATM PIN" is a footer, not a withdrawal)."""
    return (
        _ATM_MERCHANT.search((merchant or "")[:300]) is not None
        or _ATM_DESC.search((description or "")[:300]) is not None
    )


# General marketplaces sell everything, so no single category fits. Checked AFTER the keyword
# rules and history, so a specific rule (jiomart -> groceries, myntra -> clothing) wins.
MARKETPLACES = tuple(
    _light(k) for k in ("amazon", "amazon pay", "flipkart", "meesho", "snapdeal", "tata cliq")
)


def is_marketplace(merchant: str | None, description: str | None) -> bool:
    """Token-boundary match on the merchant (the description only without a merchant)."""
    texts = (normalise_merchant(merchant), merchant) if merchant else (description,)
    haystacks = [f" {_light(t)} " for t in texts if t]
    return any(f" {m} " in h for m in MARKETPLACES for h in haystacks)


def non_spend_reason(merchant: str | None, description: str | None) -> str | None:
    if is_cash_withdrawal(merchant, description):
        return "cash"
    if is_marketplace(merchant, description):
        return "marketplace"
    return None
