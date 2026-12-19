"""Phase 17.3: link a receipt to its bank transaction when the receipt arrived FIRST.

The forward path (``receipt_processor.process_receipt``) matches a receipt against bank
transactions that already exist. This is the mirror: a new bank transaction (SMS, email or
statement row) looks for receipts that were processed before it. The scoring and the
auto-merge / potential / tie decision are the forward path's (``judge`` / ``decide``: the same amount band
and day tolerance, the same time gate, the same payment-line conflicts), and the merge is ``merge_receipt_into``, so undo works as
it always has.

It runs on the caller's session, in the caller's DB transaction (flushes only; the caller commits
with the bank transaction). Candidate rows are locked ``FOR UPDATE SKIP LOCKED``: a receipt another
worker or a review action holds right now is left alone, so two completions never double-merge.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import date as Date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import Numeric, and_, cast, delete, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts import numbers
from app.ai import purchase
from app.ai import transaction_matcher as matcher
from app.ai.parsing import IST
from app.models import Account, AITask, Split, Transaction, TransactionTag

logger = logging.getLogger(__name__)

# A receipt that completed without a transaction, with its total known. ``awaiting_payment`` is an order mail (22.21): a
# receipt-like read that names no account and waits for the bank or wallet message of its payment.
UNLINKED_REASONS = ("no_account", "currency_mismatch", "possible_duplicate", "awaiting_payment")


@dataclass
class _Candidate:
    task: AITask
    own: Transaction | None  # the receipt's own pending/confirmed transaction, if it made one
    total: Decimal
    day: Date
    touched: bool = False  # the user confirmed or edited the receipt's own transaction
    flagged: bool = False  # waits as a possible duplicate of another receipt


def _window(day: Date) -> tuple[datetime, datetime]:
    start = datetime.combine(day - timedelta(days=matcher.DAY_TOLERANCE), time.min, tzinfo=IST)
    end = datetime.combine(day + timedelta(days=matcher.DAY_TOLERANCE + 1), time.min, tzinfo=IST)
    return start, end


def _is_standing(task: AITask) -> bool:
    """It waits next to a payment that only fits if the receipt's date is wrong, or one that already carries a like document
    (Phase 22.27): the payment of its own, when that arrives, replaces it (the same shop may be paid the same amount again)."""
    merge = (task.parsed_result or {}).get("merge") or {}
    return task.matched_transaction_id is not None and merge.get("merged") is False and (
        merge.get("date_disagrees") is True or merge.get("same_purchase") is True
    )


def _is_open(task: AITask) -> bool:
    """Not dismissed and not already merged / flagged as a potential match (but for ``_is_standing``)."""
    parsed = task.parsed_result or {}
    if parsed.get("dismissed") is True:
        return False
    return _is_standing(task) or (task.matched_transaction_id is None and "merge" not in parsed)


def _is_flagged(task: AITask) -> bool:
    """The receipt waits as a possible duplicate of another: it still counts as a candidate (a second receipt
    for one payment is a tie), but it is never merged on the quiet, at most a possible match."""
    parsed = task.parsed_result or {}
    return bool(
        parsed.get("possible_duplicate_of") or parsed.get("possible_duplicate_task") or parsed.get("unlinked_reason") == "possible_duplicate"
    )


async def _candidates(session: AsyncSession, tx: Transaction) -> tuple[list[_Candidate], bool]:
    """(candidates, skipped): ``skipped`` is True when a fitting receipt was locked by someone else."""
    tx_day = matcher._utc_date(tx.date)
    tx_total = Decimal(tx.total_amount)
    start, end = _window(tx_day)
    seen_start = datetime.combine(tx_day - matcher.SEEN_BEFORE, time.min, tzinfo=IST)
    seen_end = datetime.combine(tx_day + matcher.SEEN_AFTER + timedelta(days=1), time.min, tzinfo=IST)
    # Every receipt whose total could put this payment inside its amount band (a generous superset: ``judge`` decides
    # exactly). The band is max(Rs 10, 5% of the RECEIPT total), so a little more than 5% of the payment is enough.
    slack = max(matcher.BAND_ABS, matcher._q(tx_total) * Decimal("0.06"))
    low, high = matcher._q(tx_total) - slack, matcher._q(tx_total) + slack
    found: list[_Candidate] = []
    skipped = False

    # 1. Receipts that made their own transaction (transaction row first, then task: the review lock order).
    own_where = (
        Transaction.user_id == tx.user_id,
        Transaction.id != tx.id,
        Transaction.type == "expense",
        Transaction.ai_source == "receipt",
        Transaction.status.in_(("pending_review", "confirmed")),
        Transaction.ai_task_id.is_not(None),
        Transaction.currency == tx.currency,
        Transaction.source_account_id == tx.source_account_id,
        Transaction.total_amount >= low,
        Transaction.total_amount <= high,
        or_(
            and_(Transaction.date >= start, Transaction.date < end),
            # or received around this payment with the same amount: its date may be misread (``judge`` decides)
            and_(
                Transaction.created_at >= seen_start, Transaction.created_at < seen_end,
                Transaction.total_amount > matcher._q(tx_total) - matcher.ROUNDING,
                Transaction.total_amount < matcher._q(tx_total) + matcher.ROUNDING,
            ),
        ),
        ~exists().where(Split.transaction_id == Transaction.id),
    )
    owns = (
        (
            await session.execute(
                select(Transaction).where(*own_where).with_for_update(skip_locked=True).execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    all_own = (await session.execute(select(func.count()).select_from(Transaction).where(*own_where))).scalar_one()
    skipped = all_own > len(owns)
    if owns:
        tagged = set(
            (
                await session.execute(
                    select(TransactionTag.transaction_id).where(TransactionTag.transaction_id.in_([o.id for o in owns]))
                )
            ).scalars()
        )
        tasks = {
            t.id: t
            for t in (
                await session.execute(
                    select(AITask)
                    .where(
                        AITask.id.in_([o.ai_task_id for o in owns]),
                        AITask.user_id == tx.user_id,
                        AITask.type == "receipt",
                        AITask.status == "completed",
                    )
                    .with_for_update(skip_locked=True)
                    .execution_options(populate_existing=True)
                )
            ).scalars()
        }
        for own in owns:
            task = tasks.get(own.ai_task_id)
            if task is None:
                skipped = True  # its task row is locked elsewhere
                continue
            if task.linked_transaction_id == own.id and _is_open(task):
                touched = (
                    own.status == "confirmed"
                    or own.updated_at > own.created_at
                    or own.notes is not None
                    or own.id in tagged
                )
                found.append(_Candidate(task, own, Decimal(own.total_amount), matcher._utc_date(own.date), touched, _is_flagged(task)))

    # 2. Receipts that completed with a total but no transaction.
    total_text = AITask.parsed_result["total_amount"].astext
    unlinked_where = (
        AITask.user_id == tx.user_id,
        AITask.type == "receipt",
        AITask.status == "completed",
        AITask.linked_transaction_id.is_(None),
        or_(
            and_(AITask.matched_transaction_id.is_(None), AITask.parsed_result["unlinked_reason"].astext.in_(UNLINKED_REASONS)),
            and_(  # ``_is_standing``
                AITask.matched_transaction_id.is_not(None),
                AITask.parsed_result["merge"]["merged"].as_boolean().is_(False),
                or_(
                    AITask.parsed_result["merge"]["date_disagrees"].as_boolean().is_(True),
                    AITask.parsed_result["merge"]["same_purchase"].as_boolean().is_(True),
                ),
            ),
        ),
        total_text.op("~")(r"^[0-9]+(\.[0-9]+)?$"),  # guards the cast below
        cast(total_text, Numeric(15, 2)) >= low,
        cast(total_text, Numeric(15, 2)) <= high,
    )
    unlinked = (
        (
            await session.execute(
                select(AITask).where(*unlinked_where).with_for_update(skip_locked=True).execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    all_unlinked = (await session.execute(select(func.count()).select_from(AITask).where(*unlinked_where))).scalar_one()
    skipped = skipped or all_unlinked > len(unlinked)
    for task in unlinked:
        parsed = task.parsed_result or {}
        if not _is_open(task):
            continue
        try:
            total = Decimal(str(parsed["total_amount"]))
            day = Date.fromisoformat(str(parsed.get("date") or parsed.get("date_assumed")))
        except (InvalidOperation, ValueError, KeyError):
            continue
        if parsed.get("currency") and parsed["currency"] != tx.currency:
            continue
        if parsed.get("account_id") and parsed["account_id"] != str(tx.source_account_id):
            continue
        found.append(_Candidate(task, None, total, day, flagged=_is_flagged(task)))
    return found, skipped


async def _here(session: AsyncSession, tx: Transaction) -> matcher.MatchCandidate:
    """The bank transaction as the matcher sees it: its time precision, its account's last four, its references."""
    row = (
        await session.execute(select(Account.last_four_digits, Account.other_last_fours).where(Account.id == tx.source_account_id))
    ).one_or_none()
    last_fours = numbers.combine(*row) if row is not None else ()
    refs = await matcher.bank_references(session, [tx.id])
    return matcher.MatchCandidate(
        tx.id, Decimal(tx.total_amount), tx.date, False, tx.time_precision, last_fours, refs.get(tx.id, frozenset()), tx.description
    )


def _flag_potential(
    c: _Candidate, score: Decimal, tie: bool, tx_id: uuid.UUID, code: str | None = None, why: str | None = None,
    diff: Decimal | None = None, day_gap: int | None = None, date_disagrees: bool = False,
) -> None:
    # The shape the forward path writes, so the Review "possible match" card needs nothing new.
    parsed = dict(c.task.parsed_result or {})
    parsed["merge"] = {
        "merged": False,
        "score": str(score),
        "tie": tie,
        "candidate_ids": [str(tx_id)] if tie else [],
        "has_splits": False,
        "reverse": True,
    }
    if code:
        parsed["merge"]["why_code"], parsed["merge"]["why"] = code, why
    if diff is not None:
        parsed["merge"]["diff"], parsed["merge"]["day_gap"] = str(diff), day_gap
    if date_disagrees:
        parsed["merge"]["date_disagrees"] = True
    if c.own is None or parsed.get("unlinked_reason") in UNLINKED_REASONS:
        # It now waits as a possible match, not as unlinked. A receipt booked by hand keeps its old reason, which would
        # hide this card: the purchase would then count twice with nobody asked (Phase 22.27).
        parsed.pop("unlinked_reason", None)
    c.task.parsed_result = parsed
    c.task.matched_transaction_id = tx_id


async def _auto_merge(session: AsyncSession, c: _Candidate, tx: Transaction, score: Decimal, code: str | None, why: str | None) -> None:
    # Raises MergeConflict before writing anything, so the caller can fall back to a possible match.
    snapshot = await matcher.snapshot_transaction(session, c.own) if c.own is not None else None
    await matcher.merge_receipt_into(session, c.task, tx, auto=True, score=score)
    parsed = dict(c.task.parsed_result or {})
    parsed.pop("unlinked_reason", None)
    record = {**parsed["merge"], "reverse": True}
    if code:
        record["why_code"], record["why"] = code, why
    if c.own is not None:
        record["replaced_transaction_id"] = str(c.own.id)
        record["own_snapshot"] = snapshot  # so undo can bring the receipt's own transaction back
    parsed["merge"] = record
    c.task.parsed_result = parsed
    if c.own is not None:
        # The bank transaction is the one kept; the receipt's own copy goes away in the same DB transaction.
        c.task.linked_transaction_id = None
        await session.flush()
        await session.execute(delete(Transaction).where(Transaction.id == c.own.id))
        session.expunge(c.own)
    await session.flush()


async def _one_per_purchase(
    session: AsyncSession, tx: Transaction, here: matcher.MatchCandidate, scored: list[tuple[_Candidate, matcher.MatchDecision]]
) -> list[tuple[_Candidate, matcher.MatchDecision]]:
    """Waiting documents of one purchase count as one candidate (Phase 22.27): the one with the most detail, judged alone by
    the rules above. The others only hold it back: when one of them says cash or another card, may be a copy, or is not one
    of the candidates, the owner decides. They join it when it merges (``merge_receipt_into``)."""
    nodes = [n for c, _ in scored if c.own is None and (n := purchase.node_of(c.task)) is not None]
    others = await purchase.waiting_near(session, tx.user_id, nodes, skip=[tx.ai_task_id])  # never the mail this payment is booked from
    by_id = {t.id: t for t in [*others, *(c.task for c, _ in scored if c.own is None)]}
    out = {c.task.id: (c, d) for c, d in scored}
    for ids in purchase.group([n for t in by_id.values() if (n := purchase.node_of(t)) is not None]).sure:
        inside = [out[i] for i in ids if i in out]
        if not inside:
            continue
        members = [by_id[i] for i in ids]
        for c, _ in inside:
            del out[c.task.id]
        if any(t.type == "receipt" and not _is_open(t) for t in members):
            continue  # one of them already waits beside a payment (or was taken off one): the purchase is the owner's to answer
        c, d = max(inside, key=lambda p: purchase.detail(p[0].task))
        if d.action == "auto_merge":
            why = None
            if c.task is not max(members, key=purchase.detail):
                why = ("group_waits", "another document of this purchase says more about it")
            elif any(purchase.contradicts(t, here.last_fours) for t in members):
                why = ("other_card", "another document of this purchase shows cash or another card")
            elif any(other.flagged for other, _ in inside):
                why = ("possible_duplicate", "the receipt may be a copy of another")
            if why is not None:
                d = matcher.only_possible(d, *why)
        out[c.task.id] = (c, d)
    return list(out.values())


async def link_receipts(session: AsyncSession, tx: Transaction) -> uuid.UUID | None:
    """Link a receipt that arrived before ``tx`` to it. Returns the merged receipt task id, if any.

    ``tx`` must already be flushed with its components. Only expenses carry a receipt. A linking
    problem never raises: the bank transaction must still be created (the savepoint undoes the attempt).
    Callers read ``tx.id`` BEFORE calling, as a rolled-back savepoint expires loaded objects.
    """
    if tx.type != "expense" or tx.ai_source == "receipt" or tx.status == "discarded" or tx.source_account_id is None:
        return None
    tx_id = tx.id
    try:
        async with session.begin_nested():
            return await _link(session, tx)
    except Exception:  # noqa: BLE001
        logger.warning("reverse receipt link failed for transaction %s", tx_id, exc_info=True)
        return None


async def _link(session: AsyncSession, tx: Transaction) -> uuid.UUID | None:
    candidates, skipped = await _candidates(session, tx)
    if not candidates:
        return None
    here = await _here(session, tx)
    scored = []
    for c in candidates:
        decision = matcher.decide(matcher.facts_from_result(c.task.parsed_result or {}, c.total, c.day, matcher.seen_day(c.task)), [here])
        if decision.action == "auto_merge" and c.flagged:  # a possible duplicate is never merged on the quiet
            decision = matcher.MatchDecision(
                "potential", decision.candidate, matcher.SCORE_POTENTIAL, code="possible_duplicate", why="the receipt may be a copy of another",
                diff=decision.diff, day_gap=decision.day_gap,
            )
        if decision.date_disagrees and _is_standing(c.task):
            continue  # no better than the payment it already waits next to
        if decision.action != "none":
            scored.append((c, decision))
    if not scored:
        return None
    scored = await _one_per_purchase(session, tx, here, scored)
    if not scored:
        return None
    # A receipt dated near this payment always wins over one that only fits if its date is wrong.
    scored = [p for p in scored if p[1].code != matcher.DATE_DISAGREES] or scored
    # A receipt that names this very payment (its reference equals the bank's) is the one, if only one does.
    by_reference = [p for p in scored if p[1].code == "same_reference"]
    if len(by_reference) == 1:
        scored = by_reference
    scored.sort(key=lambda p: (str(p[0].task.id),))
    if len(scored) > 1:  # several receipts fit one bank transaction: never guess, whatever the time says
        for c, d in scored:
            _flag_potential(c, d.score, True, tx.id, "tie", "more than one receipt fits", d.diff, d.day_gap, d.date_disagrees)
        await session.flush()
        return None
    c, d = scored[0]
    # Never auto-merge a receipt transaction the user confirmed or edited (status, edit time, notes, tags), nor
    # when a fitting receipt was locked by someone else (it might be a tie partner we cannot see).
    if d.action == "auto_merge" and not c.touched and not skipped:
        try:
            await _auto_merge(session, c, tx, d.score, d.code, d.why)
            return c.task.id
        except matcher.MergeConflict:
            pass  # fall back to a possible match
    _flag_potential(c, d.score, False, tx.id, d.code, d.why, d.diff, d.day_gap, d.date_disagrees)
    await session.flush()
    return None
