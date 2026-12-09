"""Receipt <-> transaction matching (R6) and merge bookkeeping (R7).

Scoring is a pure function; candidate selection is ONE query. Merge is
reversible without a schema change: the receipt's ``ai_tasks`` row is the merge
record (``parsed_result["merge"]``) and ``unmerge_receipt`` restores the target
exactly from it.
"""

import uuid
from dataclasses import dataclass, field
from datetime import date as Date, datetime, time, timedelta, timezone
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal

from sqlalchemy import and_, delete, exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.categorizer import DEFAULT_CATEGORY_PATH
from app.ai.parsing import IST
from app.categories.kinds import category_kind
from app.models import Account, AITask, Category, Split, Tag, Transaction, TransactionComponent, TransactionTag

TWO_DP = Decimal("0.01")
AMOUNT_TOLERANCE = Decimal("0.05")
DATE_TOLERANCE_DAYS = 3
SCORE_EXACT_SAME_DAY = Decimal("0.99")
SCORE_EXACT_ONE_DAY = Decimal("0.95")
SCORE_WINDOW = Decimal("0.85")
AUTO_MERGE_THRESHOLD = Decimal("0.97")
POTENTIAL_THRESHOLD = Decimal("0.90")
BALANCING_DESCRIPTION = "Tax/fees/rounding"


class MergeConflict(Exception):
    """The target cannot be merged into / unmerged (Phase 7 maps this to 409)."""


# ------------------------------------------------------------------ scoring


def _q(value: Decimal) -> Decimal:
    return value.quantize(TWO_DP, ROUND_HALF_UP)


def _utc_date(value: datetime) -> Date:
    """The Indian calendar day of a transaction moment (the name stays: callers predate the IST fix). A bare date
    stored at 00:00 UTC is 05:30 IST the same day, a day-only date is noon IST, and a bank's real time lands on
    the day the bank printed."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(IST).date()


def score_match(receipt_total: Decimal, receipt_date: Date, tx_total: Decimal, tx_date: datetime) -> Decimal | None:
    """Score one candidate, or None when it is outside the amount/date window.

    Bounds are inclusive. "Exact" means equal after 2 dp quantisation.
    """
    receipt_total, tx_total = Decimal(receipt_total), Decimal(tx_total)
    if abs(tx_total - receipt_total) > receipt_total * AMOUNT_TOLERANCE:
        return None
    days = abs((_utc_date(tx_date) - receipt_date).days)
    if days > DATE_TOLERANCE_DAYS:
        return None
    if _q(tx_total) == _q(receipt_total):
        if days == 0:
            return SCORE_EXACT_SAME_DAY
        if days == 1:
            return SCORE_EXACT_ONE_DAY
    return SCORE_WINDOW


@dataclass(frozen=True)
class MatchCandidate:
    transaction_id: uuid.UUID
    total_amount: Decimal
    date: datetime
    has_splits: bool


@dataclass
class MatchDecision:
    action: str  # "auto_merge" | "potential" | "none"
    candidate: MatchCandidate | None = None
    score: Decimal | None = None
    tied_ids: list[uuid.UUID] = field(default_factory=list)


def decide(receipt_total: Decimal, receipt_date: Date, candidates: list[MatchCandidate]) -> MatchDecision:
    """Pick the outcome from scored candidates.

    Best score wins. A tie for the best score never auto-merges (review);
    a split-bearing best candidate never auto-merges either (splits FK its
    components). Below 0.90 nothing matches.
    """
    scored = []
    for c in candidates:
        s = score_match(receipt_total, receipt_date, c.total_amount, c.date)
        if s is not None:
            scored.append((c, s))
    if not scored:
        return MatchDecision("none")
    best = max(s for _, s in scored)
    top = sorted(
        (c for c, s in scored if s == best),
        key=lambda c: (abs(Decimal(c.total_amount) - receipt_total), abs((_utc_date(c.date) - receipt_date).days), str(c.transaction_id)),
    )
    if best < POTENTIAL_THRESHOLD:
        return MatchDecision("none", score=best)
    tie = len(top) > 1
    chosen = top[0]
    tied_ids = [c.transaction_id for c in top] if tie else []
    if best >= AUTO_MERGE_THRESHOLD and not tie and not chosen.has_splits:
        return MatchDecision("auto_merge", chosen, best)
    return MatchDecision("potential", chosen, best, tied_ids)


async def find_candidates(
    session: AsyncSession,
    user_id: uuid.UUID,
    receipt_total: Decimal,
    receipt_date: Date,
    *,
    currency: str | None = None,
    account_id: uuid.UUID | None = None,
) -> list[MatchCandidate]:
    """The single candidate query: the user's expenses inside the amount/date window,
    not already carrying a receipt."""
    start = datetime.combine(receipt_date - timedelta(days=DATE_TOLERANCE_DAYS), time.min, tzinfo=IST)
    end = datetime.combine(receipt_date + timedelta(days=DATE_TOLERANCE_DAYS + 1), time.min, tzinfo=IST)
    merged_elsewhere = exists().where(
        and_(
            AITask.type == "receipt",
            AITask.matched_transaction_id == Transaction.id,
            AITask.parsed_result["merge"]["merged"].as_boolean().is_(True),
        )
    )
    has_splits = exists().where(Split.transaction_id == Transaction.id)
    stmt = select(Transaction.id, Transaction.total_amount, Transaction.date, has_splits).where(
        Transaction.user_id == user_id,
        Transaction.type == "expense",
        Transaction.status.in_(("confirmed", "pending_review")),
        Transaction.ai_source != "receipt",  # created from a receipt: already carries its items
        Transaction.total_amount >= receipt_total * (1 - AMOUNT_TOLERANCE),
        Transaction.total_amount <= receipt_total * (1 + AMOUNT_TOLERANCE),
        Transaction.date >= start,
        Transaction.date < end,
        ~merged_elsewhere,
    )
    if currency:
        stmt = stmt.where(Transaction.currency == currency)
    if account_id is not None:
        stmt = stmt.where(Transaction.source_account_id == account_id)
    rows = (await session.execute(stmt)).all()
    return [MatchCandidate(r[0], Decimal(r[1]), r[2], bool(r[3])) for r in rows]


# ------------------------------------------------------------------ component math


def build_components(items: list[tuple[uuid.UUID, Decimal, str | None]], total: Decimal, fallback_category_id: uuid.UUID):
    """Return [(category_id, amount, description)] summing EXACTLY to ``total``.

    Below total: a balancing "Tax/fees/rounding" component is added. Above:
    items scale down proportionally (Decimal, rounded down) and the last item
    absorbs the remainder. All amounts > 0.
    """
    total = _q(Decimal(total))
    items = [(cid, _q(Decimal(a)), d) for cid, a, d in items if _q(Decimal(a)) > 0]
    gross = sum((a for _, a, _ in items), Decimal("0"))
    if not items:
        return [(fallback_category_id, total, BALANCING_DESCRIPTION)]
    if gross == total:
        return list(items)
    if gross < total:
        return [*items, (fallback_category_id, total - gross, BALANCING_DESCRIPTION)]
    scaled = [(cid, (a * total / gross).quantize(TWO_DP, ROUND_DOWN), d) for cid, a, d in items[:-1]]
    cid, _, d = items[-1]
    last = total - sum((a for _, a, _ in scaled), Decimal("0"))
    result = [*scaled, (cid, last, d)]
    return [c for c in result if c[1] > 0]  # tiny items can scale to 0.00; the sum is unchanged


# ------------------------------------------------------------------ merge / unmerge


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


async def merge_receipt_into(
    session: AsyncSession,
    task: AITask,
    target: Transaction,
    *,
    auto: bool = False,
    score: Decimal | None = None,
    fallback_category_id: uuid.UUID | None = None,
    items: list[dict] | None = None,
) -> dict:
    """Replace ``target``'s components with the receipt's categorized items.

    Reads ``task.parsed_result["items"]`` ([{description, category_id, amount}]).
    ``target.total_amount`` (the bank amount) is never changed. Flushes only;
    the caller commits (atomically with the task). ``auto`` also sets the target
    ``confirmed``. Writes the merge record into ``task.parsed_result["merge"]``
    and sets ``task.matched_transaction_id``. ``fallback_category_id`` (default: the
    user's expenses/miscellaneous/other leaf) holds the balancing component. Raises MergeConflict if the target
    has splits, is not a live expense of the task's user, or already carries a
    receipt.
    """
    await session.refresh(target, with_for_update=True)
    if target.user_id != task.user_id or target.type != "expense" or target.status == "discarded":
        raise MergeConflict("Target is not a mergeable expense")
    has_splits = (await session.execute(select(exists().where(Split.transaction_id == target.id)))).scalar_one()
    if has_splits:
        raise MergeConflict("Transaction has splits and cannot be merged")
    other = await session.execute(
        select(AITask.id).where(
            AITask.type == "receipt",
            AITask.matched_transaction_id == target.id,
            AITask.id != task.id,
            AITask.parsed_result["merge"]["merged"].as_boolean().is_(True),
        )
    )
    if other.first() is not None:
        raise MergeConflict("Transaction already carries a receipt")

    if fallback_category_id is None:
        fallback_category_id = (
            await session.execute(
                select(Category.id).where(
                    Category.user_id == task.user_id, Category.path == DEFAULT_CATEGORY_PATH, Category.is_leaf.is_(True)
                )
            )
        ).scalar_one()
    parsed = dict(task.parsed_result or {})
    # ``items`` overrides the parsed items (Phase 17.3: the receipt's own, possibly edited, components).
    raw_items = items if items is not None else parsed.get("items", [])
    wanted = set()
    for i in raw_items:
        try:
            wanted.add(uuid.UUID(str(i.get("category_id"))))
        except ValueError:
            pass
    valid = {
        cid
        for cid, path in (
            await session.execute(
                select(Category.id, Category.path).where(
                    Category.id.in_(wanted), Category.user_id == task.user_id, Category.is_leaf.is_(True)
                )
            )
        ).all()
        if category_kind(path) == "expense"  # the target is an expense (K3)
    }

    def _category(raw) -> uuid.UUID:
        try:
            cid = uuid.UUID(str(raw))
        except ValueError:
            return fallback_category_id
        return cid if cid in valid else fallback_category_id

    items = [(_category(i.get("category_id")), Decimal(i["amount"]), i.get("description")) for i in raw_items]
    new_components = build_components(items, Decimal(target.total_amount), fallback_category_id)

    old = (
        await session.execute(select(TransactionComponent).where(TransactionComponent.transaction_id == target.id))
    ).scalars().all()
    previous = [
        {"category_id": None if c.category_id is None else str(c.category_id), "amount": str(c.amount), "description": c.description}
        for c in old
    ]
    previous_status = target.status
    await session.execute(delete(TransactionComponent).where(TransactionComponent.transaction_id == target.id))
    added = []
    for category_id, amount, description in new_components:
        row = TransactionComponent(
            transaction_id=target.id, category_id=category_id, amount=amount, description=description[:255] if description else None
        )
        session.add(row)
        added.append(row)
    if auto:
        target.status = "confirmed"
    await session.flush()

    record = {
        "merged": True,
        "auto": auto,
        "merged_at": _iso_now(),
        "previous_components": previous,
        "previous_status": previous_status,
        "status_after": target.status,
        "added_component_ids": [str(r.id) for r in added],
    }
    if score is not None:
        record["score"] = str(score)
    parsed["merge"] = record
    task.parsed_result = parsed
    task.matched_transaction_id = target.id
    await session.flush()
    return record


async def snapshot_transaction(session: AsyncSession, tx: Transaction) -> dict:
    """Everything needed to make a receipt's own transaction exist again (Phase 17.3 undo of a reverse merge)."""
    comps = (
        await session.execute(
            select(TransactionComponent).where(TransactionComponent.transaction_id == tx.id).order_by(TransactionComponent.id)
        )
    ).scalars().all()
    tags = (await session.execute(select(TransactionTag.tag_id).where(TransactionTag.transaction_id == tx.id))).scalars().all()
    return {
        "components": [
            {"category_id": None if c.category_id is None else str(c.category_id), "amount": str(c.amount), "description": c.description}
            for c in comps
        ],
        "tag_ids": [str(t) for t in tags],
        "notes": tx.notes,
        "status": tx.status,
        "date": tx.date.isoformat(),
        "description": tx.description,
        "total_amount": str(tx.total_amount),
        "currency": tx.currency,
        "exchange_rate": str(tx.exchange_rate),
        "type": tx.type,
        "source_account_id": None if tx.source_account_id is None else str(tx.source_account_id),
        "ai_confidence": None if tx.ai_confidence is None else str(tx.ai_confidence),
    }


async def _restore_own_transaction(session: AsyncSession, task: AITask, snap: dict) -> Transaction | None:
    """Recreate the receipt's own transaction from ``snap`` (new id). None when its account is gone,
    inactive or in another currency: create_transaction would refuse those too."""
    account_id = uuid.UUID(snap["source_account_id"]) if snap.get("source_account_id") else None
    if account_id is None or (
        await session.execute(select(Account.id).where(
            Account.id == account_id, Account.user_id == task.user_id, Account.is_active.is_(True),
            Account.currency == snap["currency"],
        ))
    ).first() is None:
        return None
    fallback = (
        await session.execute(
            select(Category.id).where(
                Category.user_id == task.user_id, Category.path == DEFAULT_CATEGORY_PATH, Category.is_leaf.is_(True)
            )
        )
    ).scalar_one_or_none()
    wanted = {uuid.UUID(c["category_id"]) for c in snap["components"] if c["category_id"]}
    valid = {
        cid
        for cid, path in (
            await session.execute(
                select(Category.id, Category.path).where(
                    Category.id.in_(wanted), Category.user_id == task.user_id, Category.is_leaf.is_(True)
                )
            )
        ).all()
        if category_kind(path) == "expense"
    }
    tx = Transaction(
        user_id=task.user_id,
        date=datetime.fromisoformat(snap["date"]),
        description=snap["description"],
        total_amount=Decimal(snap["total_amount"]),
        currency=snap["currency"],
        exchange_rate=Decimal(snap["exchange_rate"]),
        type=snap["type"],
        source_account_id=account_id,
        notes=snap.get("notes"),
        status=snap["status"],
        ai_source="receipt",
        ai_confidence=None if snap.get("ai_confidence") is None else Decimal(snap["ai_confidence"]),
        ai_task_id=task.id,
    )
    session.add(tx)
    await session.flush()
    for c in snap["components"]:
        cid = uuid.UUID(c["category_id"]) if c["category_id"] else None
        session.add(
            TransactionComponent(
                transaction_id=tx.id,
                category_id=cid if cid in valid else fallback,  # a leaf deleted since: the same fallback a merge uses
                amount=Decimal(c["amount"]),
                description=c["description"],
            )
        )
    wanted_tags = {uuid.UUID(t) for t in snap.get("tag_ids", [])}
    if wanted_tags:
        live = (
            await session.execute(select(Tag.id).where(Tag.id.in_(wanted_tags), Tag.user_id == task.user_id))
        ).scalars().all()
        for tag_id in live:  # tags deleted since are skipped
            session.add(TransactionTag(transaction_id=tx.id, tag_id=tag_id))
    await session.flush()
    return tx


async def unmerge_receipt(session: AsyncSession, task: AITask) -> Transaction:
    """Undo ``merge_receipt_into`` exactly: previous components and status are
    restored (component ids are new; the content is identical). Flushes only.
    Raises MergeConflict if the task is not merged, the target is gone, or the
    target gained splits / was re-edited since the merge."""
    parsed = dict(task.parsed_result or {})
    record = parsed.get("merge") or {}
    if not record.get("merged"):
        raise MergeConflict("Receipt is not merged")
    if task.matched_transaction_id is None:
        raise MergeConflict("Merged transaction no longer exists")
    target = (
        await session.execute(
            select(Transaction)
            .where(Transaction.id == task.matched_transaction_id, Transaction.user_id == task.user_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if target is None:
        raise MergeConflict("Merged transaction no longer exists")
    if (await session.execute(select(exists().where(Split.transaction_id == target.id)))).scalar_one():
        raise MergeConflict("Transaction has splits and cannot be unmerged")
    status_after = record.get("status_after")
    if status_after is not None and target.status != status_after:
        raise MergeConflict("Transaction status changed after the merge")
    current = {
        str(i)
        for i in (
            await session.execute(select(TransactionComponent.id).where(TransactionComponent.transaction_id == target.id))
        ).scalars()
    }
    if current != set(record.get("added_component_ids", [])):
        raise MergeConflict("Transaction components changed after the merge")
    # A reverse manual merge carried the receipt transaction's notes and tags over; take them back off.
    carried = [uuid.UUID(t) for t in record.get("carried_tag_ids", [])]
    if carried:
        await session.execute(
            delete(TransactionTag).where(TransactionTag.transaction_id == target.id, TransactionTag.tag_id.in_(carried))
        )
    if "previous_notes" in record and target.notes == record.get("notes_after"):
        target.notes = record["previous_notes"]

    await session.execute(delete(TransactionComponent).where(TransactionComponent.transaction_id == target.id))
    for c in record["previous_components"]:
        session.add(
            TransactionComponent(
                transaction_id=target.id,
                category_id=None if c["category_id"] is None else uuid.UUID(c["category_id"]),
                amount=Decimal(c["amount"]),
                description=c["description"],
            )
        )
    target.status = record["previous_status"]
    restored = None
    if record.get("reverse") and record.get("own_snapshot"):
        restored = await _restore_own_transaction(session, task, record["own_snapshot"])
    if restored is not None:
        # A true undo: the receipt is its own pending/confirmed transaction again, with no match.
        parsed.pop("merge", None)
        task.linked_transaction_id = restored.id
        task.matched_transaction_id = None
    else:
        parsed["merge"] = {"merged": False, "auto": record.get("auto"), "unmerged_at": _iso_now()}
    task.parsed_result = parsed
    await session.flush()
    return target
