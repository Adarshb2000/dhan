"""Phase 19.1: Review of possible transfers between the user's own accounts, and undo of a pairing. No FastAPI types.

A possible transfer is a ``TransferSuggestion``: this transaction and another one may be the two legs of one move
(or this debit may be a card bill payment, which card?). The user answers "Transfer between my accounts" (they
are paired), "Not a transfer" (remembered, never asked again) or, for a card bill, picks the card. Any pairing,
automatic or by the user, is undone from the snapshot kept on the transfer. Every action takes the per-user lock
first, then the rows in id order, as the worker does.
"""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.accounts import cash, numbers
from app.ai import duplicates as dup
from app.ai import transfers
from app.ai import transfers as ai_transfers
from app.ai.categorizer import DEFAULT_CATEGORY_PATH
from app.categories.kinds import category_kind
from app.models import Account, AITask, Category, Transaction, TransactionComponent, TransactionEvidence, TransferSuggestion
from app.review import duplicates as review_dup
from app.review import schemas
from app.review.service import ReviewConflict, ReviewNotFound, _summaries, _summary_of
from app.transactions import service as tx_service


def _shown_four(card: Account, ev: TransactionEvidence | None) -> str | None:
    """The card's main number, or the other number the payment named when it is one of the card's others."""
    named = ev.named_last_four if ev is not None else None
    return named if named is not None and named != card.last_four_digits and numbers.has_last_four(card, named) else card.last_four_digits


def _valid_where(user_id: uuid.UUID, this, other):
    return [
        TransferSuggestion.user_id == user_id,
        transfers.pairable_clause(this),
        (TransferSuggestion.other_id.is_(None)) | transfers.pairable_clause(other),
    ]


async def count_open(session: AsyncSession, user_id: uuid.UUID) -> int:
    this, other = aliased(Transaction), aliased(Transaction)
    return (
        await session.execute(
            select(func.count())
            .select_from(TransferSuggestion)
            .join(this, this.id == TransferSuggestion.tx_id)
            .outerjoin(other, other.id == TransferSuggestion.other_id)
            .where(*_valid_where(user_id, this, other))
        )
    ).scalar_one()


async def list_open(session: AsyncSession, user_id: uuid.UUID) -> list[tuple[Transaction, schemas.TransferInfo, schemas.TransactionSummary]]:
    this, other = aliased(Transaction), aliased(Transaction)
    rows = (
        await session.execute(
            select(TransferSuggestion, this, other)
            .join(this, this.id == TransferSuggestion.tx_id)
            .outerjoin(other, other.id == TransferSuggestion.other_id)
            .where(*_valid_where(user_id, this, other))
            .order_by(this.created_at.desc(), TransferSuggestion.id)
        )
    ).all()
    if not rows:
        return []
    txs = [t for _, t, _ in rows] + [o for _, _, o in rows if o is not None]
    evidence = await transfers._primary_evidence(session, [t.id for t in txs])
    legs = [a for t in txs for a in (t.source_account_id, t.destination_account_id) if a]
    names = await tx_service.account_names(session, legs)
    summaries = await _summaries(session, [t for _, t, _ in rows])
    targets = list(
        (
            await session.execute(
                select(Account)
                .where(Account.user_id == user_id, Account.type.in_(("credit_card", "cash")), Account.is_active.is_(True))
                .order_by(Account.name, Account.id)
            )
        ).scalars()
    )
    out = []
    for sug, t, o in rows:
        info = schemas.TransferInfo(
            reason=sug.reason,
            rule=sug.rule,
            reward_amount=sug.reward_amount,
            this=review_dup._side(t, evidence.get(t.id), names, None),
            other=review_dup._side(o, evidence.get(o.id), names, None) if o is not None else None,
            cards=[
                schemas.TransferCard(id=c.id, name=c.name, last_four=_shown_four(c, evidence.get(t.id)))
                for c in targets
                if o is None and c.currency == t.currency and c.id != t.source_account_id
                and c.type == ("cash" if sug.rule == transfers.ATM_RULE else "credit_card")
            ],
        )
        out.append((t, info, summaries[t.id]))
    return out


async def _suggestion(session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID) -> TransferSuggestion:
    sug = (
        await session.execute(
            select(TransferSuggestion).where(TransferSuggestion.tx_id == tx_id, TransferSuggestion.user_id == user_id).with_for_update()
        )
    ).scalars().first()
    if sug is None:
        raise ReviewNotFound("This is not waiting as a possible transfer")
    return sug


async def _commit_result(session: AsyncSession, tx_id: uuid.UUID, task_id=None) -> schemas.ActionResult:
    tx = (await session.execute(select(Transaction).where(Transaction.id == tx_id))).scalar_one()
    return schemas.ActionResult(task_id=task_id, transaction=await _summary_of(session, tx))


async def accept(session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID) -> schemas.ActionResult:
    """"Transfer between my accounts": pair this transaction with the other one."""
    try:
        await dup.lock_user(session, user_id)
        sug = await _suggestion(session, user_id, tx_id)
        if sug.other_id is None and sug.rule != transfers.ATM_RULE:
            raise ReviewConflict("Pick the card this payment was for")
        tx = (await session.execute(select(Transaction).where(Transaction.id == tx_id, Transaction.user_id == user_id))).scalar_one()
        if sug.other_id is None:  # a cash withdrawal: to the one Cash account (or a new one); several need pick_card
            hit = transfers.Hit("possible", sug.rule, sug.reason)
            try:
                survivor, record = await transfers.apply(session, user_id, tx, hit, auto=False)
            except transfers.PairRefused as exc:
                raise ReviewConflict(str(exc)) from exc
            task_id = tx.ai_task_id
            await session.commit()
            return await _commit_result(session, survivor.id, task_id)
        other = (await session.execute(select(Transaction).where(Transaction.id == sug.other_id, Transaction.user_id == user_id))).scalar_one_or_none()
        if other is None:
            raise ReviewNotFound("The other transaction no longer exists")
        hit = transfers.Hit("possible", sug.rule, sug.reason, other=other)
        try:
            survivor, record = await transfers.apply(session, user_id, tx, hit, auto=False)
        except transfers.PairRefused as exc:
            raise ReviewConflict(f"These cannot be paired any more: {exc}") from exc
        task_id = tx.ai_task_id
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return await _commit_result(session, survivor.id, task_id)


async def pick_card(session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID, card_id: uuid.UUID) -> schemas.ActionResult:
    """A card bill payment whose card was not named: the user says which card."""
    try:
        await dup.lock_user(session, user_id)
        sug = await _suggestion(session, user_id, tx_id)
        if sug.other_id is not None:
            raise ReviewConflict("This one is paired with another transaction, not a card")
        tx = (await session.execute(select(Transaction).where(Transaction.id == tx_id, Transaction.user_id == user_id))).scalar_one()
        card = (
            await session.execute(select(Account).where(Account.id == card_id, Account.user_id == user_id, Account.is_active.is_(True)))
        ).scalar_one_or_none()
        if card is None or card.type != ("cash" if sug.rule == transfers.ATM_RULE else "credit_card"):
            raise ReviewConflict("Pick one of your Cash accounts" if sug.rule == transfers.ATM_RULE else "Pick one of your credit cards")
        hit = transfers.Hit("possible", sug.rule, sug.reason, card=card)
        try:
            survivor, record = await transfers.apply(session, user_id, tx, hit, auto=False)
        except transfers.PairRefused as exc:
            raise ReviewConflict(f"This cannot be a payment to that card: {exc}") from exc
        task_id = tx.ai_task_id
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return await _commit_result(session, survivor.id, task_id)


async def decline(session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID) -> schemas.ActionResult:
    """"Not a transfer": remembered, so this pair (or this card payment) is never asked about again."""
    try:
        await dup.lock_user(session, user_id)
        sug = await _suggestion(session, user_id, tx_id)
        tx = (
            await session.execute(
                select(Transaction).where(Transaction.id == tx_id, Transaction.user_id == user_id).with_for_update().execution_options(populate_existing=True)
            )
        ).scalar_one()
        if sug.other_id is not None:
            await review_dup._remember_pair(session, user_id, tx.id, sug.other_id)
        elif tx.pair_snapshot is None:
            tx.pair_snapshot = {"declined": True}  # a card bill word that was not a card bill: never suggested again
        await session.execute(delete(TransferSuggestion).where(TransferSuggestion.id == sug.id))
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return await _commit_result(session, tx_id, tx.ai_task_id)


# ------------------------------------------------------------------ undo


async def _components(session: AsyncSession, user_id: uuid.UUID, snap: dict) -> list[tuple[uuid.UUID | None, Decimal, str | None]]:
    """The components of a snapshot, a category that is gone or no longer fits replaced by the default one."""
    fallback = (
        await session.execute(
            select(Category.id).where(Category.user_id == user_id, Category.path == DEFAULT_CATEGORY_PATH, Category.is_leaf.is_(True))
        )
    ).scalar_one_or_none()
    kind = "income" if snap["type"] == "income" else "expense"
    wanted = {uuid.UUID(c["category_id"]) for c in snap["components"] if c["category_id"]}
    valid = {
        cid
        for cid, path in (
            await session.execute(
                select(Category.id, Category.path).where(Category.id.in_(wanted), Category.user_id == user_id, Category.is_leaf.is_(True))
            )
        ).all()
        if category_kind(path) == kind
    }
    out = []
    for c in snap["components"]:
        cid = uuid.UUID(c["category_id"]) if c["category_id"] else None
        out.append((cid if cid in valid else fallback, Decimal(c["amount"]), c["description"]))
    return out


async def _revert(session: AsyncSession, user_id: uuid.UUID, tx: Transaction, original: dict) -> None:
    """The transaction as it was before it was made a transfer (its status stays what the user made it since)."""
    components = await _components(session, user_id, original)
    legs = {uuid.UUID(a) for a in (original.get("source_account_id"), original.get("destination_account_id")) if a}
    found = (
        await session.execute(select(Account.id, Account.currency).where(Account.id.in_(legs), Account.user_id == user_id, Account.is_active.is_(True)))
    ).all()
    if len(found) != len(legs) or any(cur != original["currency"] for _, cur in found):
        raise ReviewConflict("The account of this transaction is gone or changed, so it cannot be separated")
    tx.type = original["type"]
    tx.source_account_id = uuid.UUID(original["source_account_id"]) if original.get("source_account_id") else None
    tx.destination_account_id = uuid.UUID(original["destination_account_id"]) if original.get("destination_account_id") else None
    tx.total_amount = Decimal(original["total_amount"])
    tx.description = original["description"]
    tx.date = datetime.fromisoformat(original["date"])
    tx.time_precision = original.get("time_precision") or "day"
    tx.time_source = original.get("time_source")
    await session.flush()
    await session.execute(delete(TransactionComponent).where(TransactionComponent.transaction_id == tx.id))
    for cid, amount, description in components:
        session.add(TransactionComponent(transaction_id=tx.id, category_id=cid, amount=amount, description=description))
    await session.flush()


async def undo(session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID) -> schemas.ActionResult:
    """Bring the transactions a pairing replaced back. The pair is remembered as "not a transfer"."""
    try:
        await dup.lock_user(session, user_id)
        keep = (
            await session.execute(
                select(Transaction).where(Transaction.id == tx_id, Transaction.user_id == user_id).with_for_update().execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        snap = dict(keep.pair_snapshot or {}) if keep is not None else {}
        if keep is not None and snap.get("fd_id"):  # a fixed deposit's funding or maturity (Phase 19.2)
            undone_task_id = keep.ai_task_id
            from app.deposits import service as deposits_service  # noqa: PLC0415

            try:
                restored = await deposits_service.undo(session, user_id, tx_id)
            except deposits_service.DepositNotFound as exc:
                raise ReviewNotFound(str(exc)) from exc
            except deposits_service.DepositConflict as exc:
                raise ReviewConflict(str(exc)) from exc
            await session.commit()
            if restored is None:
                return schemas.ActionResult(task_id=None, transaction=None)
            return await _commit_result(session, restored, undone_task_id)
        if keep is None or not snap.get("original"):
            raise ReviewNotFound("Nothing to undo")
        gone = snap.get("gone")
        restored_id = None
        task_id = None
        if gone:
            restored = await review_dup._restore(session, user_id, gone)
            restored_id = restored.id
            evidence_ids = [uuid.UUID(i) for i in [snap.get("gone_evidence_id"), *snap.get("moved_evidence_ids", [])] if i]
            rows = (
                await session.execute(select(TransactionEvidence).where(TransactionEvidence.id.in_(evidence_ids), TransactionEvidence.user_id == user_id).with_for_update())
            ).scalars().all()
            gone_ev = next((r for r in rows if str(r.id) == snap.get("gone_evidence_id")), None)
            if gone_ev is not None:  # copies of the absorbed message that arrived after the pairing go back with it
                late = (
                    await session.execute(
                        select(TransactionEvidence).where(
                            TransactionEvidence.transaction_id == keep.id,
                            TransactionEvidence.user_id == user_id,
                            TransactionEvidence.link == "duplicate",
                            TransactionEvidence.direction == gone_ev.direction,
                            TransactionEvidence.account_id == gone_ev.account_id,
                            TransactionEvidence.id.not_in(evidence_ids),
                        ).with_for_update()
                    )
                ).scalars().all()
                rows = [*rows, *late]
            for row in rows:
                row.transaction_id = restored.id
                if str(row.id) == snap.get("gone_evidence_id"):
                    # Stays in key matching: a later copy of this message is a copy of the restored transaction.
                    row.link, row.merge = "primary", None
                else:
                    if row.merge and row.merge.get("duplicate_of"):
                        row.merge = {**row.merge, "duplicate_of": str(restored.id)}
                    if row.task_id is not None:  # a copy that was merged into the absorbed one follows it back
                        copy_task = (
                            await session.execute(select(AITask).where(AITask.id == row.task_id, AITask.user_id == user_id).with_for_update())
                        ).scalar_one_or_none()
                        if copy_task is not None:
                            copy_task.linked_transaction_id = restored.id
                            copied = dict(copy_task.parsed_result or {})
                            if isinstance(copied.get("duplicate_of"), dict):
                                copied["duplicate_of"] = {**copied["duplicate_of"], "transaction_id": str(restored.id)}
                                copy_task.parsed_result = copied
            if snap.get("reward_tx_id"):
                reward = (
                    await session.execute(select(Transaction).where(Transaction.id == uuid.UUID(snap["reward_tx_id"]), Transaction.user_id == user_id))
                ).scalar_one_or_none()
                if reward is not None:
                    await session.delete(reward)
            await review_dup._remember_pair(session, user_id, keep.id, restored.id)
            if gone.get("ai_task_id"):
                task = (
                    await session.execute(select(AITask).where(AITask.id == uuid.UUID(gone["ai_task_id"]), AITask.user_id == user_id).with_for_update())
                ).scalar_one_or_none()
                if task is not None:
                    task.linked_transaction_id = restored.id
                    parsed = dict(task.parsed_result or {})
                    parsed.pop("transfer_pair", None)
                    parsed["transfer_undone"] = True
                    task.parsed_result = parsed
                    task_id = task.id
        if gone and snap.get("one_sided"):
            # Only the card's own message goes back; the payment to the card stays as the user first had it.
            started = snap.get("started") or {}
            keep.pair_snapshot = {
                **{k: v for k, v in snap.items() if k not in ("gone", "gone_evidence_id", "moved_evidence_ids", "reward_tx_id", "reward", "other_description", "completed_at", "with_label")},
                **{k: started[k] for k in ("rule", "reason", "auto") if k in started},
            }
            result_id = keep.id
        else:
            await _revert(session, user_id, keep, snap["original"])
            await ai_transfers.drop_reward(session, keep)
            await cash.recompute_user(session, user_id)
            keep.pair_snapshot = {"declined": True} if not gone else None  # a payment with no card side, undone: never auto again
            result_id = keep.id
            if not gone and keep.ai_task_id is not None:  # nothing was absorbed: the message that made it says so no more
                own = (
                    await session.execute(select(AITask).where(AITask.id == keep.ai_task_id, AITask.user_id == user_id).with_for_update())
                ).scalar_one_or_none()
                if own is not None:
                    parsed = dict(own.parsed_result or {})
                    parsed.pop("transfer_pair", None)
                    parsed["transfer_undone"] = True
                    own.parsed_result = parsed
                    task_id = own.id
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return await _commit_result(session, restored_id or result_id, task_id)


async def pair_info(session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID) -> schemas.PairInfo | None:
    tx = (await session.execute(select(Transaction).where(Transaction.id == tx_id, Transaction.user_id == user_id))).scalar_one_or_none()
    snap = (tx.pair_snapshot or {}) if tx is not None else {}
    if not snap.get("original") and not snap.get("fd_id"):
        return None
    return schemas.PairInfo(
        rule=snap["rule"], reason=snap["reason"], auto=bool(snap.get("auto")),
        with_label=snap.get("with_label") or snap.get("with"),
        reward=None if snap.get("reward") is None else Decimal(snap["reward"]),
        one_sided=bool(snap.get("one_sided")), completed=bool(snap.get("one_sided") and snap.get("gone")),
    )
