"""Phase 18: Review of possible duplicates, and undo of duplicate merges. No FastAPI types.

A possible duplicate is a pending_review transaction whose primary evidence says ``possible_of`` another
transaction. The user answers with Same (this copy goes away, its evidence moves to the other), Different (kept,
remembered as a pair) or Not a purchase (discarded). Any merge of a copy, automatic or by the user, can be undone
from the snapshot kept on the copy's evidence row; the separated pair is remembered like a Different answer.
Every action is one DB transaction; the two transactions are locked in id order.
"""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import duplicates as dup
from app.ai import purchase, receipt_evidence
from app.ai import reverse_link
from app.ai import transaction_matcher as matcher
from app.ai.categorizer import DEFAULT_CATEGORY_PATH
from app.review import sources
from app.categories.kinds import category_kind
from app.models import (
    Account,
    AITask,
    Category,
    DuplicatePair,
    Split,
    Tag,
    Transaction,
    TransactionComponent,
    TransactionEvidence,
    TransactionTag,
)
from app.review import schemas
from app.review.service import (
    ReviewConflict,
    ReviewNotFound,
    _set_status,
    _summaries,
    _summary_of,
)
from app.transactions import service as tx_service

SAME_REASON = "You marked these as the same purchase"


# ------------------------------------------------------------------ read side


def flagged_where(user_id: uuid.UUID) -> list:
    """Pending transactions that wait as a possible duplicate (the other one still exists)."""
    return [
        Transaction.user_id == user_id,
        Transaction.status == "pending_review",
        exists().where(
            TransactionEvidence.transaction_id == Transaction.id,
            TransactionEvidence.possible_of.is_not(None),
            TransactionEvidence.link == "primary",
        ),
    ]


async def count_flagged(session: AsyncSession, user_id: uuid.UUID) -> int:
    return (await session.execute(select(func.count()).select_from(Transaction).where(*flagged_where(user_id)))).scalar_one()


def _side(tx: Transaction, ev: TransactionEvidence | None, names: dict, source_kind: str | None) -> schemas.DuplicateSide:
    leg = tx.source_account_id or tx.destination_account_id
    return schemas.DuplicateSide(
        transaction_id=tx.id,
        source=source_kind or (ev.kind if ev else tx.ai_source),
        amount=tx.total_amount,
        currency=tx.currency,
        date=tx.date,
        time_precision=ev.time_precision if ev else tx.time_precision,
        time_source=ev.time_source if ev else tx.time_source,
        account_name=names.get(leg),
        last_four=ev.last_four if ev else None,
        description=tx.description,
        merchant=ev.merchant if ev else None,
        reference=dup._masked(ev.rrn) if ev and ev.rrn else None,
    )


async def list_flagged(session: AsyncSession, user_id: uuid.UUID) -> list[tuple[Transaction, schemas.DuplicateInfo, schemas.TransactionSummary]]:
    """(transaction, side-by-side info, summary) for every possible duplicate, newest first."""
    txs = (
        await session.execute(select(Transaction).where(*flagged_where(user_id)).order_by(Transaction.created_at.desc()))
    ).scalars().all()
    if not txs:
        return []
    own_ev = {
        e.transaction_id: e
        for e in (
            await session.execute(
                select(TransactionEvidence).where(
                    TransactionEvidence.transaction_id.in_([t.id for t in txs]),
                    TransactionEvidence.possible_of.is_not(None),
                    TransactionEvidence.link == "primary",
                )
            )
        ).scalars()
    }
    other_ids = {e.possible_of for e in own_ev.values()}
    others = {
        t.id: t
        for t in (await session.execute(select(Transaction).where(Transaction.user_id == user_id, Transaction.id.in_(other_ids)))).scalars()
    }
    other_ev = {}
    for e in (
        await session.execute(
            select(TransactionEvidence)
            .where(TransactionEvidence.transaction_id.in_(other_ids), TransactionEvidence.link == "primary")
            .order_by(TransactionEvidence.created_at)
        )
    ).scalars():
        other_ev.setdefault(e.transaction_id, e)
    legs = [a for t in [*txs, *others.values()] for a in (t.source_account_id, t.destination_account_id) if a]
    names = await tx_service.account_names(session, legs)
    summaries = await _summaries(session, txs)
    out = []
    for t in txs:
        ev = own_ev[t.id]
        other = others.get(ev.possible_of)
        if other is None or await dup.pair_decided(session, user_id, t.id, other.id):
            continue  # the other one is gone, or the user already called this pair different
        info = schemas.DuplicateInfo(
            reason=ev.possible_reason or "Same account, amount and direction, close in time.",
            this=_side(t, ev, names, None),
            other=_side(other, other_ev.get(other.id), names, None),
        )
        out.append((t, info, summaries[t.id]))
    return out


async def list_evidence(session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID) -> list[schemas.EvidenceOut]:
    rows = (
        await session.execute(
            select(TransactionEvidence)
            .where(TransactionEvidence.transaction_id == tx_id, TransactionEvidence.user_id == user_id)
            .order_by(TransactionEvidence.link.desc(), TransactionEvidence.occurred_at, TransactionEvidence.id)
        )
    ).scalars().all()
    tx = (await session.execute(select(Transaction).where(Transaction.id == tx_id, Transaction.user_id == user_id))).scalar_one_or_none()
    origins = await sources.resolve(
        session,
        user_id,
        [
            sources.Ref(key=e.id, task_id=e.task_id, import_id=e.statement_import_id, tx=tx if e.kind == "statement_row" else None)
            for e in rows
        ],
    )
    kinds = {"sms": "sms", "email": "mail", "receipt": "receipt", "statement_row": "statement"}
    out = []
    for e in rows:
        origin = origins[e.id]
        if origin.kind == "manual":  # its task or import was deleted: say so instead of showing nothing
            origin = schemas.ReviewSource(kind=kinds.get(e.kind, "manual"), gone=True)
        out.append(
            schemas.EvidenceOut(
                id=e.id, kind=e.kind, link=e.link, occurred_at=e.occurred_at, time_precision=e.time_precision,
                time_source=e.time_source, reference=dup._masked(e.rrn) if e.rrn else None,
                reason=(e.merge or {}).get("reason"), undoable=e.link == "duplicate" and bool((e.merge or {}).get("snapshot")),
                origin=origin,
            )
        )
    return out


# ------------------------------------------------------------------ locking


async def _lock_pair(session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID) -> tuple[Transaction, TransactionEvidence, Transaction]:
    """(this transaction, its possible-duplicate evidence, the other transaction), both locked in id order."""
    ev = (
        await session.execute(
            select(TransactionEvidence).where(
                TransactionEvidence.transaction_id == tx_id,
                TransactionEvidence.user_id == user_id,
                TransactionEvidence.possible_of.is_not(None),
                TransactionEvidence.link == "primary",
            )
        )
    ).scalars().first()
    if ev is None:
        raise ReviewNotFound("This is not waiting as a possible duplicate")
    ids = sorted({tx_id, ev.possible_of})
    rows = {
        t.id: t
        for t in (
            await session.execute(
                select(Transaction)
                .where(Transaction.id.in_(ids), Transaction.user_id == user_id)
                .order_by(Transaction.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalars()
    }
    mine, other = rows.get(tx_id), rows.get(ev.possible_of)
    if mine is None or other is None:
        raise ReviewNotFound("The other transaction no longer exists")
    if mine.status != "pending_review":
        raise ReviewConflict("Transaction is not pending review")
    await session.refresh(ev)
    if ev.possible_of is None:
        raise ReviewConflict("Already decided")
    return mine, ev, other


async def _clear_flag(ev: TransactionEvidence) -> None:
    ev.possible_of = None
    ev.possible_reason = None


async def _remember_pair(session: AsyncSession, user_id: uuid.UUID, a: uuid.UUID, b: uuid.UUID) -> None:
    if not await dup.pair_decided(session, user_id, a, b):
        low, high = sorted((a, b))
        session.add(DuplicatePair(user_id=user_id, tx_low=low, tx_high=high))
        await session.flush()


# ------------------------------------------------------------------ actions on a possible duplicate


async def _compare_with_bank(session: AsyncSession, user_id: uuid.UUID, mine: Transaction) -> None:
    """A receipt the user called a separate purchase was never matched against bank transactions (a possible
    duplicate skips that). Do it now, but only ever as a possible match: the user already had to answer once."""
    if mine.ai_task_id is None or mine.source_account_id is None:
        return
    task = (
        await session.execute(select(AITask).where(AITask.id == mine.ai_task_id, AITask.user_id == user_id).with_for_update())
    ).scalar_one_or_none()
    parsed = dict(task.parsed_result or {}) if task is not None else {}
    if task is None or task.matched_transaction_id is not None or "merge" in parsed:
        return
    try:
        total = Decimal(str(parsed["total_amount"]))
        day = receipt_evidence._day_of(parsed)
    except (KeyError, ArithmeticError, ValueError):
        return
    if day is None:
        return
    candidates = await matcher.find_candidates(
        session, user_id, total, day, currency=mine.currency, account_id=mine.source_account_id, seen_on=matcher.seen_day(task)
    )
    decision = matcher.decide(matcher.facts_from_result(parsed, total, day, matcher.seen_day(task)), candidates)
    if decision.action == "none":
        return
    parsed["merge"] = {**matcher.potential_record(decision), "reverse": True}  # the receipt keeps its own transaction while it waits
    task.parsed_result = parsed
    task.matched_transaction_id = decision.candidate.transaction_id


async def different(session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID) -> schemas.ActionResult:
    """Two real purchases: remembered, this one is confirmed."""
    try:
        await dup.lock_user(session, user_id)
        mine, ev, other = await _lock_pair(session, user_id, tx_id)
        await _remember_pair(session, user_id, mine.id, other.id)
        await _clear_flag(ev)
        await _set_status(session, mine, "confirmed")
        task_id = mine.ai_task_id  # read first: a rolled-back savepoint in link_receipts expires loaded objects
        if mine.ai_source == "receipt":
            await _compare_with_bank(session, user_id, mine)
        else:
            # A debit held back as a possible duplicate never met the receipts and order mails waiting for it (Phases
            # 22.19, 22.21): now that it is its own purchase, they may link to it.
            await session.flush()
            await reverse_link.link_receipts(session, mine)
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return schemas.ActionResult(task_id=task_id, transaction=await _summary_of(session, mine))


async def not_a_purchase(session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID) -> schemas.ActionResult:
    try:
        await dup.lock_user(session, user_id)
        mine, ev, _other = await _lock_pair(session, user_id, tx_id)
        if (await session.execute(select(exists().where(Split.transaction_id == mine.id)))).scalar_one():
            raise ReviewConflict("Transaction has splits; remove its splits before discarding")
        await _clear_flag(ev)
        await _set_status(session, mine, "discarded")
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return schemas.ActionResult(task_id=mine.ai_task_id, transaction=await _summary_of(session, mine))


async def _items(session: AsyncSession, tx_id: uuid.UUID) -> int:
    """How many real items a transaction carries (not the balancing tax/fees line)."""
    return (
        await session.execute(
            select(func.count()).select_from(TransactionComponent).where(
                TransactionComponent.transaction_id == tx_id,
                func.coalesce(TransactionComponent.description, "") != matcher.BALANCING_DESCRIPTION,
            )
        )
    ).scalar_one()


async def _plain(session: AsyncSession, tx: Transaction) -> bool:
    """A pending transaction nobody has touched: no splits, tags or notes, never edited."""
    return (
        tx.status == "pending_review"
        and tx.notes is None
        and tx.updated_at <= tx.created_at
        and not (await session.execute(select(exists().where(Split.transaction_id == tx.id)))).scalar_one()
        and not (await session.execute(select(exists().where(TransactionTag.transaction_id == tx.id)))).scalar_one()
    )


async def _keeps_the_other(session: AsyncSession, mine: Transaction, other: Transaction) -> bool:
    """Two receipts of the same purchase: the one with more information survives. This copy (``mine``) wins only
    when both are receipts, it has strictly more items, and the other is a plain pending one nobody touched."""
    if mine.ai_source != "receipt" or other.ai_source != "receipt" or not await _plain(session, other):
        return False
    return await _items(session, mine.id) > await _items(session, other.id)


async def _via_sender(session: AsyncSession, tx_id: uuid.UUID) -> bool:
    """The transaction's own document took its account from a sender link (a wallet read, Phase 22.16)."""
    return (
        await session.execute(
            select(
                exists().where(
                    TransactionEvidence.transaction_id == tx_id,
                    TransactionEvidence.link == "primary",
                    TransactionEvidence.via_sender.is_(True),
                )
            )
        )
    ).scalar_one()


async def _wallet_yields(session: AsyncSession, mine: Transaction, other: Transaction) -> bool:
    """The same payment seen by a card or bank alert and by a wallet's own mail: the card or bank transaction survives (its
    account is the one that paid), whichever came first. ``mine`` is the copy under review: it is dropped by default, so this
    is True when ``mine`` is the card or bank side and ``other`` the wallet read. The dropped side's evidence moves to the
    survivor, so the mail's merchant, order and line items stay in its Sources."""
    return await _via_sender(session, other.id) and not await _via_sender(session, mine.id)


async def same(session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID) -> schemas.ActionResult:
    """The same purchase twice: one copy is removed and its evidence (and task) now belong to the survivor. Normally
    the copy under review goes; of two receipts, the one with fewer items goes."""
    try:
        await dup.lock_user(session, user_id)
        keep, undoable, ev, _record = await _merge_pair(session, user_id, tx_id)
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return schemas.ActionResult(task_id=(undoable or ev).task_id, transaction=await _summary_of(session, keep), evidence_id=(undoable or ev).id)


async def auto_same(session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID) -> tuple[uuid.UUID, dict] | None:
    """Phase 22.19: the same merge Review's "Same" does, for an obvious wallet pair, in the CALLER's DB transaction (the
    caller holds the user's duplicate lock and commits). ``tx_id`` is the transaction just booked, flagged as a possible
    duplicate of the other side. Returns (survivor id, the ``duplicate_of`` record for the task), or None when it could
    not be merged (it then stays a possible duplicate for the owner). Never raises for a conflict: a savepoint undoes it."""
    try:
        async with session.begin_nested():
            keep, _undoable, _ev, record = await _merge_pair(session, user_id, tx_id, auto=True)
            return keep.id, record
    except (ReviewConflict, ReviewNotFound):
        return None


async def _merge_pair(
    session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID, *, auto: bool = False
) -> tuple[Transaction, TransactionEvidence | None, TransactionEvidence, dict]:
    """Merge a possible duplicate with the transaction it is flagged against: (survivor, the undoable evidence row, this
    transaction's flagged evidence, the ``duplicate_of`` record). Flushes only; the caller commits. ``auto`` records it as the system's own merge."""
    mine, ev, other = await _lock_pair(session, user_id, tx_id)
    reason = ev.possible_reason or SAME_REASON
    drop, keep = mine, other
    if await _keeps_the_other(session, mine, other) or await _wallet_yields(session, mine, other):
        drop, keep = other, mine
        ev.possible_of = ev.possible_reason = None  # the flag belongs to the survivor now, and is answered
    if keep.status == "discarded":
        raise ReviewConflict("The other transaction was discarded")
    if (await session.execute(select(exists().where(Split.transaction_id == drop.id)))).scalar_one():
        raise ReviewConflict("This copy has splits; remove them first")
    if (
        await session.execute(
            select(
                exists().where(
                    AITask.matched_transaction_id == drop.id, AITask.user_id == user_id, AITask.parsed_result[purchase.JOINED].is_(None)
                )
            )
        )
    ).scalar_one():
        raise ReviewConflict("A receipt is attached to this copy; undo that first")
    snapshot = await matcher.snapshot_transaction(session, drop)
    snapshot.update(
        destination_account_id=None if drop.destination_account_id is None else str(drop.destination_account_id),
        ai_source=drop.ai_source,
        ai_task_id=None if drop.ai_task_id is None else str(drop.ai_task_id),
        statement_import_id=None if drop.statement_import_id is None else str(drop.statement_import_id),
        time_precision=drop.time_precision,
        time_source=drop.time_source,
    )
    rows = (
        await session.execute(select(TransactionEvidence).where(TransactionEvidence.transaction_id == drop.id).with_for_update())
    ).scalars().all()
    # A wallet read merged into the card or bank debit that paid for it: the card side often names only the wallet
    # ("AMAZON PAY INDIA"), the wallet's mail names the merchant. The survivor takes that merchant; undo puts it back.
    wallet_row = next((r for r in rows if r.link == "primary" and r.via_sender), None)
    renamed = None
    if wallet_row is not None and wallet_row.merchant and not await _via_sender(session, keep.id):
        merchant = wallet_row.merchant[:500]
        if merchant != keep.description:
            renamed = {"kept_description": keep.description, "merged_description": merchant}
            keep.description = merchant
    earlier_tasks = []
    undoable = None
    for row in rows:
        row.transaction_id = keep.id
        row.possible_of = row.possible_reason = None
        if row.link == "primary":
            undoable = undoable or row
            row.link = "duplicate"
            row.merge = {
                "duplicate_of": str(keep.id), "rule": "linked_twin" if auto else "user",
                "reason": reason if auto else SAME_REASON, "auto": auto, "snapshot": snapshot,
                **(renamed or {}),
            }
        else:
            # A copy that was merged into this one earlier keeps its own undo snapshot; it now points at the survivor.
            if row.merge and row.merge.get("duplicate_of"):
                row.merge = {**row.merge, "duplicate_of": str(keep.id)}
            if row.task_id is not None:
                earlier_tasks.append(row)
    await session.flush()
    for row in earlier_tasks:
        task = (
            await session.execute(select(AITask).where(AITask.id == row.task_id, AITask.user_id == user_id).with_for_update())
        ).scalar_one_or_none()
        if task is not None and (task.parsed_result or {}).get("duplicate_of"):
            old = task.parsed_result["duplicate_of"]
            task.linked_transaction_id = keep.id
            dup.mark_task(task, {**dup.duplicate_record(keep, old.get("rule", "user"), old.get("reason", ""), auto=bool(old.get("auto")), evidence_id=row.id)})
    record = dup.duplicate_record(keep, "linked_twin" if auto else "user", reason if auto else SAME_REASON, auto=auto, evidence_id=(undoable or ev).id)
    if drop.ai_task_id is not None:
        task = (
            await session.execute(
                select(AITask).where(AITask.id == drop.ai_task_id, AITask.user_id == user_id).with_for_update()
            )
        ).scalar_one_or_none()
        if task is not None:
            task.linked_transaction_id = keep.id
            dup.mark_task(task, record)
    await session.flush()
    await session.execute(  # further evidence of this copy's purchase (Phase 22.27); its rows moved above
        update(AITask).where(AITask.matched_transaction_id == drop.id, AITask.user_id == user_id).values(matched_transaction_id=keep.id)
    )
    await session.delete(drop)
    await session.flush()
    return keep, undoable, ev, record


# ------------------------------------------------------------------ undo


async def _restore(session: AsyncSession, user_id: uuid.UUID, snap: dict) -> Transaction:
    """The transaction a duplicate copy stood for, made again (new id), pending its owner's decision."""
    legs = {uuid.UUID(a) for a in (snap.get("source_account_id"), snap.get("destination_account_id")) if a}
    found = (
        await session.execute(
            select(Account.id, Account.currency).where(Account.id.in_(legs), Account.user_id == user_id, Account.is_active.is_(True))
        )
    ).all()
    # Both legs (a broker transfer has two) must still exist and be active; the money's currency must match each.
    if len(found) != len(legs) or any(cur != snap["currency"] for _, cur in found):
        raise ReviewConflict("The account of this copy is gone or changed, so it cannot be separated")
    fallback = (
        await session.execute(
            select(Category.id).where(Category.user_id == user_id, Category.path == DEFAULT_CATEGORY_PATH, Category.is_leaf.is_(True))
        )
    ).scalar_one_or_none()
    wanted = {uuid.UUID(c["category_id"]) for c in snap["components"] if c["category_id"]}
    kind = "income" if snap["type"] == "income" else "expense"
    valid = {
        cid
        for cid, path in (
            await session.execute(
                select(Category.id, Category.path).where(Category.id.in_(wanted), Category.user_id == user_id, Category.is_leaf.is_(True))
            )
        ).all()
        if category_kind(path) == kind
    }
    tx = Transaction(
        user_id=user_id,
        date=datetime.fromisoformat(snap["date"]),
        description=snap["description"],
        total_amount=Decimal(snap["total_amount"]),
        currency=snap["currency"],
        exchange_rate=Decimal(snap["exchange_rate"]),
        type=snap["type"],
        source_account_id=uuid.UUID(snap["source_account_id"]) if snap.get("source_account_id") else None,
        destination_account_id=uuid.UUID(snap["destination_account_id"]) if snap.get("destination_account_id") else None,
        notes=snap.get("notes"),
        status=snap.get("status") or "pending_review",
        ai_source=snap.get("ai_source") or "manual",
        ai_confidence=None if snap.get("ai_confidence") is None else Decimal(snap["ai_confidence"]),
        ai_task_id=uuid.UUID(snap["ai_task_id"]) if snap.get("ai_task_id") else None,
        statement_import_id=uuid.UUID(snap["statement_import_id"]) if snap.get("statement_import_id") else None,
        time_precision=snap.get("time_precision") or "day",
        time_source=snap.get("time_source"),
    )
    session.add(tx)
    await session.flush()
    for c in snap["components"]:
        cid = uuid.UUID(c["category_id"]) if c["category_id"] else None
        session.add(
            TransactionComponent(
                transaction_id=tx.id, category_id=cid if cid in valid else fallback, amount=Decimal(c["amount"]), description=c["description"]
            )
        )
    wanted_tags = {uuid.UUID(t) for t in snap.get("tag_ids", [])}
    if wanted_tags:
        live = (await session.execute(select(Tag.id).where(Tag.id.in_(wanted_tags), Tag.user_id == user_id))).scalars().all()
        for tag_id in live:
            session.add(TransactionTag(transaction_id=tx.id, tag_id=tag_id))
    await session.flush()
    return tx


async def undo(session: AsyncSession, user_id: uuid.UUID, evidence_id: uuid.UUID) -> schemas.ActionResult:
    """Separate a merged copy again: its transaction exists once more, and the pair is remembered as different."""
    try:
        await dup.lock_user(session, user_id)  # first, before any row lock: the worker takes it in the same order
        target_id = (
            await session.execute(
                select(TransactionEvidence.transaction_id).where(
                    TransactionEvidence.id == evidence_id, TransactionEvidence.user_id == user_id
                )
            )
        ).scalar_one_or_none()
        if target_id is None:
            raise ReviewNotFound("Nothing to undo")
        target = (  # the transaction first, then the evidence: the order every action here takes
            await session.execute(
                select(Transaction).where(Transaction.id == target_id, Transaction.user_id == user_id).with_for_update()
            )
        ).scalar_one_or_none()
        if target is None:
            raise ReviewConflict("The transaction this was merged into no longer exists")
        ev = (
            await session.execute(
                select(TransactionEvidence)
                .where(TransactionEvidence.id == evidence_id, TransactionEvidence.user_id == user_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if ev is None or ev.link != "duplicate" or ev.transaction_id != target.id:
            raise ReviewNotFound("Nothing to undo")
        merge = ev.merge or {}
        if not merge.get("snapshot"):
            raise ReviewConflict("This match cannot be undone")
        restored = await _restore(session, user_id, merge["snapshot"])
        # The survivor took the wallet mail's merchant on merge (Phase 22.16): give its own back, unless edited since.
        if "merged_description" in merge and target.description == merge["merged_description"]:
            target.description = merge["kept_description"]
        siblings = (
            await session.execute(
                select(TransactionEvidence).where(
                    TransactionEvidence.transaction_id == target.id,
                    TransactionEvidence.merge["moved_with"].astext == str(ev.id),
                )
            )
        ).scalars().all()
        for row in siblings:
            row.transaction_id = restored.id
            row.merge = None
        ev.transaction_id = restored.id
        ev.link = "primary"
        ev.separated = True  # it no longer takes part in key matching: the user pulled these apart
        ev.merge = None
        await _remember_pair(session, user_id, target.id, restored.id)
        if ev.task_id is not None:
            task = (
                await session.execute(select(AITask).where(AITask.id == ev.task_id, AITask.user_id == user_id).with_for_update())
            ).scalar_one_or_none()
            if task is not None:
                task.linked_transaction_id = restored.id
                dup.mark_task(task, None)
                parsed = dict(task.parsed_result or {})
                parsed["duplicate_undone"] = True
                task.parsed_result = parsed
                await session.flush()
                await purchase.follow(session, task, restored)  # the other documents of its purchase go back with it
        task_id = ev.task_id  # read first: a rolled-back savepoint in link_receipts expires loaded objects
        # The restored debit is its own purchase again: a receipt or order mail waiting for it may link to it (22.19, 22.21).
        await session.flush()
        await reverse_link.link_receipts(session, restored)
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return schemas.ActionResult(task_id=task_id, transaction=await _summary_of(session, restored))
