"""Review queue: approve / edit / discard pending transactions, merge / unmerge
receipts, turn unlinked tasks into transactions. No FastAPI types.

Every action runs in ONE DB transaction and takes row locks in a fixed order
(transaction first, then task) so concurrent actions serialise instead of
double-applying or deadlocking. Ledger writes go through
``transactions.service`` and the Phase 6 merge helpers; this module has no
insert path of its own. ``parsed_result`` (JSONB) is only ever mutated by
reassigning a fresh dict.
"""

import json
import uuid
from datetime import date as Date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import DateTime, and_, case, cast, delete, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.accounts import cash
from app.ai import transaction_matcher as matcher
from app.ai.parsing import LLM_MAX_CONFIDENCE, day_stamp
from app.ai import sender_links
from app.ai.service import _default_category_id, candidate_from_stored
from app.ai import duplicates as dup
from app.ai import purchase
from app.ai import reverse_link
from app.ai import transfers as ai_transfers
from app.categories.kinds import category_kind
from app.models import (
    Account, AITask, Category, Receipt, Split, StatementImport, Transaction, TransactionComponent, TransactionEvidence,
    TransactionTag, TransferSuggestion, User,
)
from app.review import schemas
from app.review import sources
from app.transactions import service as tx_service
from app.transactions.schemas import ComponentCreate, TransactionCreate, TransactionUpdate
from app.trusted import service as trusted

LOW_CONFIDENCE = Decimal("0.90")
TWO_DP = Decimal("0.01")

REASON_TEXT = {
    "no_account_match": "No account matches the card or account number in this message.",
    "ambiguous_account_match": "More than one account matches the card or account number.",
    "currency_mismatch": "The currency does not match the account.",
    "missing_amount": "No amount could be read.",
    "missing_type": "Could not tell whether this was a debit or a credit.",
    "no_income_category": "This is a credit but you have no income category. Add one under Income, then create it from here.",
    "no_account": "No account could be identified for this receipt.",
    "awaiting_payment": "An order mail with no card or account number. It joins its payment when the bank or wallet message arrives.",
    "possible_duplicate": "This may be the same receipt as one already added.",
    "pdf_locked": "The PDF is password protected and could not be opened.",
    "holdings_statement": "Holdings statement ready to review in Portfolio.",
    "investment_document": "An investment document; holdings update from statements.",
    "contract_note": "A contract note; its trades keep your holdings current.",
    "funds_statement": "Funds and securities statement, not your holdings",
    "no_holdings": "No holdings found in this statement, so nothing was changed",
    "not_transaction": "This message does not report a transaction.",
    "no_text": "No text could be read from the file.",
    "unmerged": "This receipt was unmerged from its transaction.",
    "target_deleted": "The matched transaction was deleted.",
}
TARGET_DELETED = "target_deleted"
AWAITING_PAYMENT = "awaiting_payment"  # an order mail whose payment has not arrived (Phase 22.21)
# Reasons that need no decision in Review: the item is only information.
INFO_ONLY_REASONS = (
    "investment_document", "holdings_statement", "contract_note", "funds_statement", "no_holdings",
    "card_statement_notice", "upcoming_debit_notice",
)


class ReviewError(Exception):
    """Base for review failures; the router maps subclasses to HTTP codes."""


class ReviewNotFound(ReviewError):
    """Missing, or owned by another user (404)."""


class ReviewConflict(ReviewError):
    """The item is not in a state that allows this action (409)."""


class ReviewInvalid(ReviewError):
    """Validation failure from the transaction rules (422)."""


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ------------------------------------------------------------------ item state


def _reason(task: AITask) -> str | None:
    """The unlinked reason, derived at read time for orphaned receipts: a
    receipt whose matched transaction was deleted (FK SET NULL) keeps its merge
    record but has no target."""
    parsed = task.parsed_result or {}
    reason = parsed.get("unlinked_reason")
    if reason:
        return None if (parsed.get("merge") or {}).get("merged") is True and task.matched_transaction_id else reason
    if task.type == "receipt" and task.matched_transaction_id is None and "merge" in parsed:
        return TARGET_DELETED
    return None


def _reverse_potential(task: AITask) -> bool:
    """A receipt that made its own transaction and was then flagged as a possible match for a LATER
    bank transaction (Phase 17.3). It keeps its own link until the user merges or dismisses. Only the
    explicit ``merge.reverse`` marker (written by ``reverse_link``) says so; ``create_from_task`` clears it."""
    merge = (task.parsed_result or {}).get("merge") or {}
    return (
        task.type == "receipt"
        and task.linked_transaction_id is not None
        and task.matched_transaction_id is not None
        and merge.get("reverse") is True
        and merge.get("merged") is False
    )


def _classify(task: AITask) -> str | None:
    """'potential' | 'unlinked' | 'merged' | None (not a review item)."""
    if task.status != "completed":
        return None
    parsed = task.parsed_result or {}
    if parsed.get("dismissed") is True or parsed.get(purchase.JOINED) or (task.linked_transaction_id is not None and not _reverse_potential(task)):
        return None
    merge = parsed.get("merge") or {}
    if _reason(task):
        return "unlinked"
    if merge.get("merged") is True:
        return "merged"
    if task.type == "receipt" and task.matched_transaction_id is not None and merge.get("merged") is False:
        return "potential"
    return None


def task_outcome(task: AITask, *, needs_password: bool = False, tx_confirmed: bool = True) -> str | None:
    """What became of a task, for the Processing page. None while it is still queued or running.
    One of: transaction, duplicate, review, merged, receipts, needs_password, dismissed, info, failed, none. Built on _classify,
    so Review and Processing never disagree."""
    if task.status == "failed":
        return "failed"
    if task.status != "completed":
        return None
    if task.type == "statement_page":
        return "statement"
    if needs_password:
        return "needs_password"
    if (task.parsed_result or {}).get("dismissed") is True:
        return "dismissed"
    if (task.parsed_result or {}).get("unlinked_reason") in INFO_ONLY_REASONS:
        return "info"  # nothing to decide: Processing shows it as information, Review never lists it
    deposit = (task.parsed_result or {}).get("deposit")
    if isinstance(deposit, dict):  # a fixed deposit advice (Phase 19.2): never an expense, never a receipt
        return "review" if deposit.get("state") in ("review", "awaiting_source") else "deposit"
    if task.linked_transaction_id is not None:
        if (task.parsed_result or {}).get("duplicate_of"):  # the same as a transaction that already exists
            return "duplicate"
        if _classify(task) == "potential":  # a receipt waiting to be merged into a later bank transaction
            return "review"
        return "transaction" if tx_confirmed else "review"
    if task.type == "email" and (task.parsed_result or {}).get("receipt_task_ids"):
        return "receipts"
    if (task.parsed_result or {}).get(purchase.JOINED):  # further evidence of a purchase on another document's transaction
        return "merged"
    kind = _classify(task)
    if kind == "merged":
        return "merged"
    if kind in ("potential", "unlinked"):
        return "review"
    return "none"


def _task_conditions(user_id: uuid.UUID, *, linked_ok: bool = False) -> list:
    return [
        AITask.user_id == user_id,
        AITask.status == "completed",
        # linked_ok: a receipt whose own transaction is flagged as a possible match for a later one
        or_(
            AITask.linked_transaction_id.is_(None),
            and_(
                AITask.parsed_result["merge"]["reverse"].as_boolean().is_(True),
                exists().where(
                    Transaction.id == AITask.linked_transaction_id,
                    Transaction.ai_source == "receipt",
                    Transaction.ai_task_id == AITask.id,
                ),
            ),
        )
        if linked_ok
        else AITask.linked_transaction_id.is_(None),
        AITask.parsed_result["dismissed"].as_boolean().is_not(True),
        # a locked receipt waits in "Needs a password", not here
        ~exists().where(Receipt.ai_task_id == AITask.id, Receipt.needs_password.is_(True)),
        # Nothing to decide: a contract note never books anything, and a holdings statement waits in Portfolio.
        # Both stay listed on the Processing page.
        or_(
            AITask.parsed_result["unlinked_reason"].astext.is_(None),
            AITask.parsed_result["unlinked_reason"].astext.notin_(INFO_ONLY_REASONS),
        ),
        # a locked mail statement: "Needs a password" covers it while waiting, Portfolio after unlock
        ~and_(
            AITask.type == "email",
            AITask.parsed_result["unlinked_reason"].astext == "pdf_locked",
            AITask.parsed_result.has_key("holding_import_ids"),
        ),
    ]


def _potential_where(user_id: uuid.UUID) -> list:
    return [
        *_task_conditions(user_id, linked_ok=True),
        AITask.type == "receipt",
        AITask.matched_transaction_id.is_not(None),
        AITask.parsed_result["merge"]["merged"].as_boolean().is_(False),
        AITask.parsed_result["unlinked_reason"].astext.is_(None),
    ]


def _unlinked_where(user_id: uuid.UUID) -> list:
    return [
        *_task_conditions(user_id),
        or_(
            and_(
                AITask.parsed_result["unlinked_reason"].astext.is_not(None),
                AITask.parsed_result["merge"]["merged"].as_boolean().is_not(True),
            ),
            and_(
                AITask.type == "receipt",
                AITask.matched_transaction_id.is_(None),
                AITask.parsed_result["unlinked_reason"].astext.is_(None),
                AITask.parsed_result.has_key("merge"),
            ),
        ),
    ]


def _pending_tx_where(user_id: uuid.UUID, *, with_duplicates: bool = False) -> list:
    # A receipt's own transaction that waits as a reverse possible match is acted on from that card only.
    reverse_waiting = exists().where(
        AITask.linked_transaction_id == Transaction.id,
        AITask.user_id == Transaction.user_id,
        AITask.status == "completed",
        AITask.type == "receipt",
        AITask.matched_transaction_id.is_not(None),
        AITask.parsed_result["merge"]["reverse"].as_boolean().is_(True),
        AITask.parsed_result["merge"]["merged"].as_boolean().is_(False),
        AITask.parsed_result["dismissed"].as_boolean().is_not(True),
    )
    # A possible duplicate has its own card (side by side, three answers), not the plain transaction one.
    possible_duplicate = exists().where(
        TransactionEvidence.transaction_id == Transaction.id,
        TransactionEvidence.possible_of.is_not(None),
        TransactionEvidence.link == "primary",
    )
    # A possible transfer likewise has its own card.
    where = [
        Transaction.user_id == user_id, Transaction.status == "pending_review", ~reverse_waiting,
        ~ai_transfers.open_suggestion_clause(),
    ]
    return where if with_duplicates else [*where, ~possible_duplicate]


# ------------------------------------------------------------------ read side


async def _summaries(session: AsyncSession, txs: list[Transaction]) -> dict[uuid.UUID, schemas.TransactionSummary]:
    """Bulk transaction summaries: three queries however many rows."""
    if not txs:
        return {}
    ids = [t.id for t in txs]
    comp_rows = await session.execute(
        select(TransactionComponent, Category.name)
        .outerjoin(Category, Category.id == TransactionComponent.category_id)
        .where(TransactionComponent.transaction_id.in_(ids))
        .order_by(TransactionComponent.amount.desc(), TransactionComponent.id)
    )
    comps: dict[uuid.UUID, list[schemas.ReviewComponent]] = {}
    for comp, name in comp_rows:
        comps.setdefault(comp.transaction_id, []).append(
            schemas.ReviewComponent(
                category_id=comp.category_id, category_name=name, amount=comp.amount, description=comp.description
            )
        )
    tag_rows = await session.execute(
        select(TransactionTag.transaction_id, TransactionTag.tag_id).where(TransactionTag.transaction_id.in_(ids))
    )
    tags: dict[uuid.UUID, list[uuid.UUID]] = {}
    for tx_id, tag_id in tag_rows:
        tags.setdefault(tx_id, []).append(tag_id)
    legs = [a for t in txs for a in (t.source_account_id, t.destination_account_id) if a is not None]
    names = await tx_service.account_names(session, legs)
    out = {}
    for t in txs:
        leg = t.source_account_id or t.destination_account_id
        account_name = names.get(leg)
        if t.type == "transfer" and t.source_account_id and t.destination_account_id:
            account_name = f"{names.get(t.source_account_id)} to {names.get(t.destination_account_id)}"
        out[t.id] = schemas.TransactionSummary(
            id=t.id,
            date=t.date,
            description=t.description,
            total_amount=t.total_amount,
            currency=t.currency,
            type=t.type,
            status=t.status,
            source_account_id=t.source_account_id,
            destination_account_id=t.destination_account_id,
            account_name=account_name,
            ai_source=t.ai_source,
            ai_confidence=t.ai_confidence,
            notes=t.notes,
            tag_ids=tags.get(t.id, []),
            components=comps.get(t.id, []),
        )
    return out


def _low(confidence) -> bool:
    return confidence is not None and Decimal(str(confidence)) < LOW_CONFIDENCE


def _parsed_fields(task: AITask) -> dict:
    parsed = task.parsed_result or {}
    receipt = task.type == "receipt"
    categories = []
    for item in parsed.get("items") or []:
        path = item.get("category_path")
        name = path.rsplit("/", 1)[-1].replace("-", " ").title() if path else None
        if name and name not in categories:
            categories.append(name)
    account_id = parsed.get("account_id")
    return {
        "amount": parsed.get("total_amount" if receipt else "amount"),
        "currency": parsed.get("currency"),
        "date": parsed.get("date") or parsed.get("date_assumed"),
        "description": parsed.get("store_name" if receipt else "merchant"),
        "account_id": uuid.UUID(account_id) if account_id else None,
        "categories": categories,
    }


DATE_FAR = timedelta(days=30)


def _date_note(task: AITask) -> str | None:
    """A line for a receipt whose date may be misread: it is far from the day paisa received it. Computed when shown, so
    it also covers receipts read before this existed. Silent for imported mail and order mails, whose dates are old or sure."""
    if task.type != "receipt":
        return None
    parsed = task.parsed_result or {}
    raw = parsed.get("date")
    if not raw and parsed.get("date_assumed"):
        return "No date could be read from the receipt, so the day you added it is shown."
    if parsed.get("date_unverified"):
        return "The date may be misread: it was not found in the receipt's text. Check it on the receipt."
    seen = matcher.seen_day(task)
    if seen is None or not raw:
        return None
    try:
        day = Date.fromisoformat(str(raw))
    except ValueError:
        return None
    if timedelta(0) <= seen - day <= DATE_FAR:
        return None
    days = abs((seen - day).days)
    return f"The date may be misread: it is {days} day{'' if days == 1 else 's'} {'before' if day < seen else 'after'} you added this receipt. Check it on the receipt."


def _tidy_amount(value) -> Decimal | None:
    try:
        return None if value is None else Decimal(str(value))
    except InvalidOperation:
        return None


async def _statement_labels(session: AsyncSession, user_id: uuid.UUID, import_ids: set) -> dict[uuid.UUID, str]:
    """{import id: "HDFC statement"}: the bank name of the account (else its name) plus "statement"."""
    if not import_ids:
        return {}
    rows = await session.execute(
        select(StatementImport.id, Account.bank_name, Account.name)
        .join(Account, Account.id == StatementImport.account_id)
        .where(StatementImport.user_id == user_id, StatementImport.id.in_(import_ids))
    )
    return {i: f"{bank or name} statement" for i, bank, name in rows}


def _counted(task: AITask) -> bool:
    """It needs the owner: an order mail that waits for its payment does not yet (22.21)."""
    return (task.parsed_result or {}).get("unlinked_reason") != AWAITING_PAYMENT


def _group_out(card: purchase.Card | None, origins: dict) -> schemas.PurchaseGroup | None:
    if card is None:
        return None
    members = []
    for t in card.others:
        f = _parsed_fields(t)
        order_mail = bool((t.parsed_result or {}).get("order_mail"))
        members.append(
            schemas.PurchaseMember(
                task_id=t.id, source="order_mail" if order_mail else t.type, description=f["description"], amount=_tidy_amount(f["amount"]),
                currency=f["currency"], date=f["date"], receipt_task_id=t.id if t.type == "receipt" and not order_mail else None,
                origin=origins.get(t.id),
            )
        )
    return schemas.PurchaseGroup(sure=card.sure, members=members)


async def list_pending(session: AsyncSession, user_id: uuid.UUID) -> list[schemas.ReviewItem]:
    txs = (
        await session.execute(select(Transaction).where(*_pending_tx_where(user_id)).order_by(Transaction.created_at.desc()))
    ).scalars().all()
    potentials = (await session.execute(select(AITask).where(*_potential_where(user_id)))).scalars().all()
    unlinked = (await session.execute(select(AITask).where(*_unlinked_where(user_id)))).scalars().all()

    # Several documents of one purchase are one card (Phase 22.27): the others are listed on it, not beside it.
    groups = {c.leader.id: c for c in purchase.cards([*potentials, *unlinked], _counted)}
    behind = {t.id for c in groups.values() for t in c.others}

    matched_ids = [t.matched_transaction_id for t in potentials]
    matched = (
        (await session.execute(select(Transaction).where(Transaction.user_id == user_id, Transaction.id.in_(matched_ids)))).scalars().all()
        if matched_ids
        else []
    )
    summaries = await _summaries(session, [*txs, *matched])

    # Receipt task of each pending transaction: its own source task, or a receipt merged into it.
    receipt_for: dict[uuid.UUID, uuid.UUID] = {}
    tx_ids = [t.id for t in txs]
    if tx_ids:
        rows = await session.execute(
            select(AITask.matched_transaction_id, AITask.id).where(
                AITask.user_id == user_id,
                AITask.type == "receipt",
                AITask.matched_transaction_id.in_(tx_ids),
                AITask.parsed_result["merge"]["merged"].as_boolean().is_(True),
            )
        )
        receipt_for = {tx_id: task_id for tx_id, task_id in rows}
    # An order mail's receipt (22.21) has no file to view: the mail is the source.
    candidates = {*receipt_for.values(), *(t.ai_task_id for t in txs if t.ai_source == "receipt" and t.ai_task_id)}
    no_file: set[uuid.UUID] = set()
    if candidates:
        no_file = set(
            (
                await session.execute(
                    select(AITask.id).where(
                        AITask.user_id == user_id, AITask.id.in_(candidates), AITask.parsed_result["order_mail"].astext == "true"
                    )
                )
            ).scalars()
        )

    import_labels = await _statement_labels(session, user_id, {t.statement_import_id for t in txs if t.statement_import_id})

    acct_ids = [f["account_id"] for f in map(_parsed_fields, [*potentials, *unlinked]) if f["account_id"]]
    acct_names = await tx_service.account_names(session, acct_ids)

    from app.review import duplicates as review_duplicates  # noqa: PLC0415 - it imports this module
    from app.review import transfers as review_transfers  # noqa: PLC0415 - it imports this module
    from app.deposits import service as deposits_service  # noqa: PLC0415 - it imports the transaction service

    flagged = await review_duplicates.list_flagged(session, user_id)
    open_transfers = await review_transfers.list_open(session, user_id)
    deposits = await deposits_service.list_review(session, user_id)
    flagged_infos = [f[1] for f in flagged]
    transfer_infos = [o[1] for o in open_transfers]
    sides = [x for i in flagged_infos for x in (i.this, i.other)] + [x for i in transfer_infos for x in (i.this, i.other) if x is not None]
    own = {t.id: t for t in [*txs, *(f[0] for f in flagged), *(o[0] for o in open_transfers)]}
    missing = {x.transaction_id for x in sides} - own.keys()
    if missing:  # the other side of a pair: one query for all of them
        own.update({t.id: t for t in (await session.execute(select(Transaction).where(Transaction.user_id == user_id, Transaction.id.in_(missing)))).scalars()})
    refs = [sources.Ref(t.id, t.ai_task_id, t.statement_import_id, t) for t in own.values()]
    refs += [sources.Ref(t.id, t.id) for t in [*potentials, *unlinked]]
    refs += [sources.Ref(fd.id, fd.advice_task_id) for fd, _ in deposits]
    origins = await sources.resolve(session, user_id, refs)
    for side in sides:
        side.origin = origins.get(side.transaction_id)

    items: list[tuple[datetime, schemas.ReviewItem]] = []
    for t in txs:
        s = summaries[t.id]
        receipt_id = t.ai_task_id if t.ai_source == "receipt" else receipt_for.get(t.id)
        if receipt_id in no_file:
            receipt_id = None
        items.append(
            (
                t.created_at,
                schemas.ReviewItem(
                    kind="transaction",
                    id=t.id,
                    task_id=t.ai_task_id,
                    receipt_task_id=receipt_id,
                    source=t.ai_source if t.ai_source in ("sms", "email", "receipt", "statement") else None,
                    confidence=t.ai_confidence,
                    low_confidence=_low(t.ai_confidence),
                    created_at=t.created_at,
                    amount=t.total_amount,
                    currency=t.currency,
                    date=t.date.isoformat(),
                    description=t.description,
                    account_id=t.source_account_id or t.destination_account_id,
                    account_name=s.account_name,
                    categories=[c.category_name for c in s.components if c.category_name],
                    reason=None,
                    reason_text=None,
                    parsed=None,
                    transaction=s,
                    statement_import_id=t.statement_import_id,
                    statement_label=import_labels.get(t.statement_import_id),
                    origin=origins[t.id],
                ),
            )
        )
    for kind, tasks in (("potential_match", potentials), ("unlinked", unlinked)):
        for task in tasks:
            if task.id in behind:
                continue
            f = _parsed_fields(task)
            reason = _reason(task)
            when = task.processed_at or task.created_at
            items.append(
                (
                    when,
                    schemas.ReviewItem(
                        kind=kind,
                        id=task.id,
                        task_id=task.id,
                        receipt_task_id=task.id if task.type == "receipt" and not (task.parsed_result or {}).get("order_mail") else None,
                        source=task.type,
                        confidence=task.confidence,
                        low_confidence=_low(task.confidence),
                        created_at=when,
                        amount=_tidy_amount(f["amount"]),
                        currency=f["currency"],
                        date=f["date"],
                        description=f["description"],
                        account_id=f["account_id"],
                        account_name=acct_names.get(f["account_id"]),
                        categories=f["categories"],
                        reason=reason,
                        reason_text=(
                            f"Possible duplicate: {(task.parsed_result or {}).get('possible_duplicate_reason') or REASON_TEXT[reason]}"
                            if reason == "possible_duplicate"
                            else REASON_TEXT.get(reason, reason) if reason else None
                        ),
                        parsed=task.parsed_result,
                        date_note=_date_note(task),
                        transaction=summaries.get(task.matched_transaction_id) if kind == "potential_match" else None,
                        origin=origins[task.id],
                        group=_group_out(groups.get(task.id), origins),
                    ),
                )
            )
    for t, info, s in flagged:
        items.append(
            (
                t.created_at,
                schemas.ReviewItem(
                    kind="possible_duplicate",
                    id=t.id,
                    task_id=t.ai_task_id,
                    receipt_task_id=None,
                    source=t.ai_source if t.ai_source in ("sms", "email", "receipt", "statement") else None,
                    confidence=t.ai_confidence,
                    low_confidence=False,
                    created_at=t.created_at,
                    amount=t.total_amount,
                    currency=t.currency,
                    date=t.date.isoformat(),
                    description=t.description,
                    account_id=t.source_account_id or t.destination_account_id,
                    account_name=s.account_name,
                    categories=[c.category_name for c in s.components if c.category_name],
                    reason="possible_duplicate",
                    reason_text=info.reason,
                    parsed=None,
                    transaction=s,
                    duplicate=info,
                    origin=origins[t.id],
                ),
            )
        )
    for t, tinfo, s in open_transfers:
        items.append(
            (
                t.created_at,
                schemas.ReviewItem(
                    kind="possible_transfer",
                    id=t.id,
                    task_id=t.ai_task_id,
                    receipt_task_id=None,
                    source=t.ai_source if t.ai_source in ("sms", "email", "receipt", "statement") else None,
                    confidence=t.ai_confidence,
                    low_confidence=False,
                    created_at=t.created_at,
                    amount=t.total_amount,
                    currency=t.currency,
                    date=t.date.isoformat(),
                    description=t.description,
                    account_id=t.source_account_id or t.destination_account_id,
                    account_name=s.account_name,
                    categories=[c.category_name for c in s.components if c.category_name],
                    reason="possible_transfer",
                    reason_text=tinfo.reason,
                    parsed=None,
                    transaction=s,
                    transfer=tinfo,
                    origin=origins[t.id],
                ),
            )
        )
    for fd, info in deposits:
        items.append(
            (
                fd.created_at,
                schemas.ReviewItem(
                    kind="fixed_deposit",
                    id=fd.id,
                    task_id=fd.advice_task_id,
                    receipt_task_id=None,
                    source=None,
                    confidence=None,
                    low_confidence=False,
                    created_at=fd.created_at,
                    amount=fd.principal,
                    currency=fd.currency,
                    date=None if fd.start_date is None else fd.start_date.isoformat(),
                    description="Fixed deposit" + (f" {fd.bank_name}" if fd.bank_name else ""),
                    account_id=fd.account_id,
                    account_name=info.account_name,
                    categories=[],
                    reason="fixed_deposit",
                    reason_text=info.reason,
                    parsed=None,
                    transaction=None,
                    deposit=info,
                    origin=origins[fd.id],
                ),
            )
        )
    items.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in items]


async def count_pending(session: AsyncSession, user_id: uuid.UUID) -> int:
    total = 0
    for model, where in (
        (Transaction, _pending_tx_where(user_id, with_duplicates=True)),  # a possible duplicate is one card too
        (AITask, _potential_where(user_id)),
        # An order mail waiting for its payment needs nothing from the owner yet: listed, never counted (22.21)
        (AITask, [*_unlinked_where(user_id), AITask.parsed_result["unlinked_reason"].astext.is_distinct_from(AWAITING_PAYMENT)]),
    ):
        total += (await session.execute(select(func.count()).select_from(model).where(*where))).scalar_one()
    # Several documents of one purchase are one card (Phase 22.27).
    waiting = (
        await session.execute(
            select(AITask).where(or_(and_(*_potential_where(user_id)), and_(*_unlinked_where(user_id))))
            .options(load_only(AITask.type, AITask.parsed_result, AITask.created_at, AITask.mail_import_id, AITask.linked_transaction_id, AITask.matched_transaction_id))
        )
    ).scalars().all()
    for card in purchase.cards(waiting, _counted):
        total -= max(sum(_counted(t) for t in (card.leader, *card.others)) - 1, 0)
    from app.review import transfers as review_transfers  # noqa: PLC0415 - it imports this module

    from app.deposits import service as deposits_service  # noqa: PLC0415

    return total + await review_transfers.count_open(session, user_id) + await deposits_service.count_review(session, user_id)


async def list_auto_merged(session: AsyncSession, user_id: uuid.UUID, days: int) -> list[schemas.AutoMergedItem]:
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    merged_at = cast(AITask.parsed_result["merge"]["merged_at"].astext, DateTime(timezone=True))
    tasks = (
        await session.execute(
            select(AITask)
            .where(
                AITask.user_id == user_id,
                AITask.type == "receipt",
                AITask.status == "completed",
                AITask.parsed_result["merge"]["merged"].as_boolean().is_(True),
                AITask.parsed_result["merge"]["auto"].as_boolean().is_(True),
                merged_at >= cutoff,
            )
            .order_by(merged_at.desc())
        )
    ).scalars().all()
    target_ids = [t.matched_transaction_id for t in tasks if t.matched_transaction_id]
    targets = (
        (await session.execute(select(Transaction).where(Transaction.user_id == user_id, Transaction.id.in_(target_ids)))).scalars().all()
        if target_ids
        else []
    )
    summaries = await _summaries(session, targets)
    origins = await sources.resolve(session, user_id, [sources.Ref(t.id, t.id) for t in tasks])
    joined: dict[str, int] = {}
    for f in await purchase.followers(session, list(tasks)):
        to = f.parsed_result[purchase.JOINED]["to"]
        joined[to] = joined.get(to, 0) + 1
    out = []
    for task in tasks:
        parsed = task.parsed_result or {}
        merge = parsed.get("merge") or {}
        out.append(
            schemas.AutoMergedItem(
                task_id=task.id,
                merged_at=merge.get("merged_at"),
                score=merge.get("score"),
                receipt={
                    k: parsed.get(k)
                    for k in ("filename", "store_name", "date", "total_amount", "currency", "tax", "discount", "items", "order_mail")
                },
                transaction=summaries.get(task.matched_transaction_id),
                origin=origins[task.id],
                joined=joined.get(str(task.id), 0),
            )
        )
    return out


# ------------------------------------------------------------------ locking


async def _lock_tx(session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID) -> Transaction:
    tx = (
        await session.execute(
            select(Transaction)
            .where(Transaction.id == tx_id, Transaction.user_id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if tx is None:
        raise ReviewNotFound("Transaction not found")
    return tx


async def _refuse_locked(session: AsyncSession, task: AITask) -> None:
    waiting = (
        await session.execute(select(Receipt.id).where(Receipt.ai_task_id == task.id, Receipt.needs_password.is_(True)))
    ).first()
    if waiting is not None:
        raise ReviewConflict("Unlock or discard this document under Needs a password")


async def _lock_task(
    session: AsyncSession, user_id: uuid.UUID, task_id: uuid.UUID, *, with_target: bool = False
) -> tuple[AITask, Transaction | None]:
    """Lock a task (and, with ``with_target``, its matched transaction FIRST, so
    the order is always transaction -> task)."""
    matched = (
        await session.execute(select(AITask.matched_transaction_id).where(AITask.id == task_id, AITask.user_id == user_id))
    ).first()
    if matched is None:
        raise ReviewNotFound("Task not found")
    target = None
    if with_target and matched[0] is not None:
        target = (
            await session.execute(
                select(Transaction)
                .where(Transaction.id == matched[0], Transaction.user_id == user_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
    task = (
        await session.execute(
            select(AITask)
            .where(AITask.id == task_id, AITask.user_id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if task is None:
        raise ReviewNotFound("Task not found")
    if task.matched_transaction_id != matched[0]:
        raise ReviewConflict("Task changed while it was being processed")
    return task, target


async def _set_status(session: AsyncSession, tx: Transaction, new_status: str) -> None:
    """Change a transaction's status through review. A receipt merged into it
    keeps its record honest: both ``status_after`` (so unmerge is not blocked)
    and ``previous_status`` (so a discarded target never comes back to life)
    follow the deliberate change."""
    tx.status = new_status
    tasks = (
        await session.execute(
            select(AITask)
            .where(
                AITask.user_id == tx.user_id,
                AITask.type == "receipt",
                AITask.matched_transaction_id == tx.id,
                AITask.parsed_result["merge"]["merged"].as_boolean().is_(True),
            )
            .with_for_update()
        )
    ).scalars().all()
    for task in tasks:
        parsed = dict(task.parsed_result or {})
        parsed["merge"] = {**parsed["merge"], "status_after": new_status, "previous_status": new_status}
        task.parsed_result = parsed
    await session.flush()
    await cash.recompute_for_legs(session, tx.user_id, tx.source_account_id, tx.destination_account_id)  # Cash lines follow the status


async def _summary_of(session: AsyncSession, tx: Transaction) -> schemas.TransactionSummary:
    await session.refresh(tx)
    return (await _summaries(session, [tx]))[tx.id]


# ------------------------------------------------------------------ transaction actions


async def _change_status(
    session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID, new_status: str, *, commit: bool = True
) -> schemas.ActionResult:
    """``commit=False`` is for a caller that holds its own savepoint (the bulk dismiss): it commits or rolls back."""
    try:
        await dup.lock_user(session, user_id)  # first, before any row lock: an approval may suggest a transfer
        tx = await _lock_tx(session, user_id, tx_id)
        if tx.status != "pending_review":
            raise ReviewConflict("Transaction is not pending review")
        if new_status == "discarded" and (
            await session.execute(select(exists().where(Split.transaction_id == tx.id)))
        ).scalar_one():
            raise ReviewConflict("Transaction has splits; remove its splits before discarding")
        if new_status == "discarded" and (tx.pair_snapshot or {}).get("original"):
            # Discarding would take every entry the pairing absorbed with it.
            raise ReviewConflict("This transfer pairs two entries. Undo the pairing first, then discard what you do not want")
        await _set_status(session, tx, new_status)
        if new_status == "confirmed":
            await trusted.record_clean(session, tx)  # approved as it was: one more clean approval of a model read
        else:
            await trusted.record_dirty(session, tx)  # rejected: that sender's trust starts again
        reward_id = (tx.pair_snapshot or {}).get("reward_tx_id")
        if new_status == "confirmed" and reward_id:  # the card payment's reward is never left alone in Review
            await session.execute(
                update(Transaction).where(Transaction.id == uuid.UUID(reward_id), Transaction.user_id == user_id).values(status="confirmed")
            )
        if new_status == "confirmed":
            await ai_transfers.settle(session, tx.id, allow_auto=False)  # a possible transfer only, never automatic
        if commit:
            await session.commit()
    except BaseException:
        if commit:
            await session.rollback()
        raise
    return schemas.ActionResult(task_id=tx.ai_task_id, transaction=await _summary_of(session, tx))


async def approve_transaction(session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID) -> schemas.ActionResult:
    return await _change_status(session, user_id, tx_id, "confirmed")


async def discard_transaction(
    session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID, *, commit: bool = True
) -> schemas.ActionResult:
    return await _change_status(session, user_id, tx_id, "discarded", commit=commit)


async def _without_unchanged_components(
    session: AsyncSession, tx: Transaction, data: TransactionUpdate
) -> TransactionUpdate:
    """Drop ``components`` when they equal the stored multiset, so an edit that
    does not change them never deletes and re-inserts the rows (which would
    break the id check of a later unmerge)."""
    if "components" not in data.model_fields_set or data.components is None:
        return data
    stored = (
        await session.execute(select(TransactionComponent).where(TransactionComponent.transaction_id == tx.id))
    ).scalars().all()
    key = lambda cat, amount, desc: (str(cat), Decimal(amount), desc or "")  # noqa: E731
    if sorted(key(c.category_id, c.amount, c.description) for c in stored) != sorted(
        key(c.category_id, c.amount, c.description) for c in data.components
    ):
        return data
    payload = data.model_dump(exclude_unset=True)
    payload.pop("components")
    return TransactionUpdate(**payload)


async def edit_transaction(
    session: AsyncSession, user: User, tx_id: uuid.UUID, data: TransactionUpdate
) -> schemas.ActionResult:
    """update_transaction (all validation and split locks) + confirm, one commit."""
    try:
        await dup.lock_user(session, user.id)  # first, before any row lock: an edit may suggest a transfer
        tx = await _lock_tx(session, user.id, tx_id)
        if tx.status != "pending_review":
            raise ReviewConflict("Transaction is not pending review")
        data = await _without_unchanged_components(session, tx, data)
        before = ((await _summaries(session, [tx]))[tx.id].model_dump(exclude={"status"}), Decimal(str(tx.exchange_rate)))
        await tx_service.update_transaction(session, user.id, tx_id, data, user.default_currency, commit=False)
        after = ((await _summaries(session, [tx]))[tx.id].model_dump(exclude={"status"}), Decimal(str(tx.exchange_rate)))
        await _set_status(session, tx, "confirmed")
        if before == after:  # the form was sent back unchanged: still a clean approval
            await trusted.record_clean(session, tx)
        else:
            await trusted.record_dirty(session, tx)
        await ai_transfers.settle(session, tx.id, allow_auto=False)  # a possible transfer only, never automatic
        await session.commit()
    except tx_service.TransactionConflict as exc:
        await session.rollback()
        raise ReviewConflict(str(exc)) from exc
    except tx_service.TransactionNotFound as exc:
        await session.rollback()
        raise ReviewNotFound(str(exc)) from exc
    except tx_service.TransactionError as exc:  # includes TransactionValidationError
        await session.rollback()
        raise ReviewInvalid(str(exc)) from exc
    except BaseException:
        await session.rollback()
        raise
    return schemas.ActionResult(task_id=tx.ai_task_id, transaction=await _summary_of(session, tx))


# ------------------------------------------------------------------ trusted senders (Phase 22.5)


def _plain_model_reads_where(user_id: uuid.UUID) -> list:
    """Pending transactions that are only a model's complete reading of a message: no duplicate, transfer, pairing,
    doubt or receipt behind them. Exactly what "Approve all model reads" approves."""
    # A subquery, not a join: _pending_tx_where already correlates against ai_tasks inside its own EXISTS.
    plain_task = exists().where(
        AITask.id == Transaction.ai_task_id,
        AITask.user_id == user_id,
        AITask.type.in_(("sms", "email")),
        AITask.parsed_result["read_by"].astext == "model",
        *[AITask.parsed_result[key].astext.is_(None) for key in _OPEN_QUESTION_KEYS],
    )
    return [
        *_pending_tx_where(user_id),
        Transaction.ai_source.in_(("sms", "email")),
        Transaction.ai_confidence >= LLM_MAX_CONFIDENCE,
        Transaction.pair_snapshot.is_(None),
        Transaction.statement_import_id.is_(None),
        plain_task,
        # the other side of a suggested transfer, or the original of a possible duplicate: the user decides there
        ~exists().where(TransferSuggestion.other_id == Transaction.id),
        ~exists().where(TransactionEvidence.possible_of == Transaction.id),
    ]


_OPEN_QUESTION_KEYS = (
    "possible_duplicate_of", "possible_transfer_of", "model_said_not_transaction", "transfer_pair", "deposit_closure",
)


async def model_read_ids(session: AsyncSession, user_id: uuid.UUID) -> list[uuid.UUID]:
    return list(
        (
            await session.execute(
                select(Transaction.id).where(*_plain_model_reads_where(user_id)).order_by(Transaction.created_at, Transaction.id)
            )
        ).scalars()
    )


UNKNOWN_GROUP = "unknown"
ACCOUNT_GROUP = "acct:"
UNKNOWN_LABEL = "Sender not recorded"


def _group_of(task_type: str, stored, raw_input: str | None, tx: Transaction) -> tuple[str, str, str]:
    """(key, kind, label) of the sender group of a pending model read. A read made before senders were recorded has
    none for mail (its content is sealed); an SMS still holds its text, so its header is read from there. Otherwise it
    is grouped by the account it was booked to and its kind (``acct:<account id>:<kind>``): a fallback that never
    counts toward trust. No account at all: "unknown"."""
    if isinstance(stored, dict) and stored.get("kind") in ("sms", "mail") and stored.get("hash"):
        return f"{stored['kind']}:{stored['hash']}", stored["kind"], str(stored.get("label") or "")
    if task_type == "sms" and raw_input:
        try:
            payload = json.loads(raw_input)
        except ValueError:
            payload = None
        found = trusted.group_sender_of("sms", payload) if isinstance(payload, dict) else None
        if found is not None:
            return f"sms:{found.hash}", "sms", found.label
    account_id = tx.source_account_id or tx.destination_account_id
    if account_id is not None and task_type in ("sms", "email"):
        kind = "sms" if task_type == "sms" else "mail"
        return f"{ACCOUNT_GROUP}{account_id}:{kind}", kind, ""  # the label needs the account name: filled in by the caller
    return UNKNOWN_GROUP, "unknown", UNKNOWN_LABEL


async def _model_reads_by_group(
    session: AsyncSession, user_id: uuid.UUID
) -> tuple[dict[str, tuple[str, str, list[Transaction]]], set[str]]:
    """({group key: (kind, label, newest-first reads)}, the keys whose approval can count toward trusting a sender)."""
    rows = (
        await session.execute(
            select(
                Transaction,
                # scalar subqueries, not a join: the filter below already correlates against ai_tasks
                select(AITask.type).where(AITask.id == Transaction.ai_task_id).correlate(Transaction).scalar_subquery(),
                select(AITask.parsed_result["sender_group"]).where(AITask.id == Transaction.ai_task_id).correlate(Transaction).scalar_subquery(),
                select(case((AITask.type == "sms", AITask.raw_input), else_=None)).where(AITask.id == Transaction.ai_task_id).correlate(Transaction).scalar_subquery(),
                select(AITask.parsed_result["sender"]).where(AITask.id == Transaction.ai_task_id).correlate(Transaction).scalar_subquery(),
            )
            .where(*_plain_model_reads_where(user_id))
            .order_by(Transaction.created_at.desc(), Transaction.id)
        )
    ).all()
    groups: dict[str, tuple[str, str, list[Transaction]]] = {}
    counts: set[str] = set()
    for tx, task_type, stored, raw, trust_sender in rows:
        key, kind, label = _group_of(task_type, stored, raw, tx)
        groups.setdefault(key, (kind, label, []))[2].append(tx)
        if trust_sender and not key.startswith((ACCOUNT_GROUP, UNKNOWN_GROUP)):  # a signed mail or an operator SMS header
            counts.add(key)
    fallback = {k: g for k, g in groups.items() if k.startswith(ACCOUNT_GROUP)}
    if fallback:
        names = await tx_service.account_names(session, [uuid.UUID(k.split(":")[1]) for k in fallback])
        for key, (kind, _, txs) in fallback.items():
            name = names.get(uuid.UUID(key.split(":")[1])) or "an account"
            groups[key] = (kind, f"{'Mail' if kind == 'mail' else 'SMS'} · {name} (sender not recorded)", txs)
    return groups, counts


async def model_read_groups(session: AsyncSession, user_id: uuid.UUID) -> schemas.ModelReadGroups:
    """The plain pending model reads grouped by who sent the message, biggest group first. A group lists the ids of
    all its reads and its three newest as samples. Everything with an open question is already left out."""
    groups, counts = await _model_reads_by_group(session, user_id)
    newest = [tx for _, _, txs in groups.values() for tx in txs[:3]]
    summaries = await _summaries(session, newest)
    out = [
        schemas.ModelReadGroup(
            key=key, kind=kind, label=label, count=len(txs), ids=[t.id for t in reversed(txs)],
            samples=[summaries[t.id] for t in txs[:3]], counts_for_trust=key in counts,
        )
        for key, (kind, label, txs) in groups.items()
    ]
    out.sort(key=lambda g: (-g.count, g.label, g.key))
    seen: dict[str, int] = {}
    for g in out:  # two groups never show one label
        seen[g.label] = seen.get(g.label, 0) + 1
    numbered: dict[str, int] = {}
    for g in out:
        if seen[g.label] > 1:
            numbered[g.label] = numbered.get(g.label, 0) + 1
            g.label = f"{g.label} ({numbered[g.label]})"
    ids = [i for g in out for i in g.ids]
    return schemas.ModelReadGroups(count=len(ids), ids=ids, groups=out)


async def approve_model_reads(
    session: AsyncSession, user_id: uuid.UUID, expected: set[uuid.UUID], group: str | None = None
) -> int:
    """Approve the plain pending model reads the user was shown. One DB transaction. The set is compared under the
    user's lock: if it is no longer exactly ``expected`` (a message arrived, a card was acted on) nothing is approved
    and the caller gets a 409. Trust: each sender gains at most ONE clean approval from the whole batch, because trust
    should come from items looked at one by one. Returns how many were approved."""
    try:
        await dup.lock_user(session, user_id)
        where = _plain_model_reads_where(user_id)
        if group is not None:  # one sender's reads: the group is worked out now, under the lock
            members, _ = await _model_reads_by_group(session, user_id)
            where = [*where, Transaction.id.in_([t.id for t in members.get(group, ("", "", []))[2]])]
        txs = list(
            (
                await session.execute(
                    select(Transaction)
                    .where(*where)
                    .order_by(Transaction.created_at, Transaction.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalars()
        )
        if {t.id for t in txs} != expected:
            raise ReviewConflict("The list changed while you were looking at it. Reload Review and try again.")
        counted: set = set()
        for tx in txs:
            await _set_status(session, tx, "confirmed")
            if group is None or not group.startswith(ACCOUNT_GROUP):  # an account group says nothing about a sender
                await trusted.record_clean(session, tx, counted)
            await ai_transfers.settle(session, tx.id, allow_auto=False)  # a possible transfer only, never automatic
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return len(txs)


def _not_undoable(tx: Transaction, parsed: dict) -> str | None:
    """Why an auto-added transaction cannot simply go back to Review: it was paired as a transfer or tied to a fixed
    deposit, and sending it back would leave a half-undone pairing."""
    if tx.pair_snapshot or tx.type == "transfer" or parsed.get("transfer_pair") or parsed.get("deposit_closure"):
        return "Paired as a transfer or tied to a fixed deposit. Undo the pairing from the transaction instead."
    return None


async def list_auto_added(session: AsyncSession, user_id: uuid.UUID, days: int) -> list[schemas.AutoAddedItem]:
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    rows = (
        await session.execute(
            select(Transaction, AITask.parsed_result)
            .join(AITask, AITask.id == Transaction.ai_task_id)
            .where(
                Transaction.user_id == user_id,
                Transaction.status == "confirmed",
                Transaction.created_at >= cutoff,
                AITask.user_id == user_id,
                AITask.parsed_result["trusted_sender"].as_boolean().is_(True),
            )
            .order_by(Transaction.created_at.desc(), Transaction.id)
        )
    ).all()
    summaries = await _summaries(session, [t for t, _ in rows])
    origins = await sources.resolve(session, user_id, [sources.Ref(t.id, t.ai_task_id, t.statement_import_id, t) for t, _ in rows])
    out = []
    for tx, parsed in rows:
        ref = trusted.sender_in(parsed)
        note = _not_undoable(tx, parsed)
        out.append(
            schemas.AutoAddedItem(
                transaction=summaries[tx.id],
                sender_label=ref.label if ref else None,
                reason=parsed.get("trusted_reason") or trusted.reason_text(ref.label if ref else ""),
                added_at=tx.created_at,
                can_undo=note is None,
                note=note,
                origin=origins[tx.id],
            )
        )
    out.extend(await _auto_paired(session, user_id, cutoff))
    out.sort(key=lambda item: item.added_at, reverse=True)
    return out


async def _auto_paired(session: AsyncSession, user_id: uuid.UUID, cutoff: datetime) -> list[schemas.AutoAddedItem]:
    """Wallet pairs merged by themselves (Phase 22.19): the survivor, with the evidence row that undoes the merge."""
    rows = (
        await session.execute(
            select(TransactionEvidence, Transaction)
            .join(Transaction, Transaction.id == TransactionEvidence.transaction_id)
            .where(
                TransactionEvidence.user_id == user_id,
                TransactionEvidence.link == "duplicate",
                TransactionEvidence.merge["rule"].astext == "linked_twin",
                TransactionEvidence.merge["auto"].as_boolean().is_(True),
                TransactionEvidence.created_at >= cutoff,
                Transaction.status != "discarded",
            )
            .order_by(TransactionEvidence.created_at.desc(), TransactionEvidence.id)
        )
    ).all()
    if not rows:
        return []
    summaries = await _summaries(session, [t for _, t in rows])
    origins = await sources.resolve(session, user_id, [sources.Ref(t.id, t.ai_task_id, t.statement_import_id, t) for _, t in rows])
    return [
        schemas.AutoAddedItem(
            transaction=summaries[tx.id],
            sender_label=None,
            reason="Merged by itself: " + str((ev.merge or {}).get("reason") or "a wallet payment and the card or bank debit that paid for it"),
            added_at=ev.created_at,
            can_undo=bool((ev.merge or {}).get("snapshot")),
            note=None,
            origin=origins[tx.id],
            kind="wallet_pair",
            evidence_id=ev.id,
        )
        for ev, tx in rows
    ]


async def undo_auto_added(session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID) -> schemas.ActionResult:
    """Send a transaction a trusted sender added back to Review, and end that sender's trust."""
    try:
        await dup.lock_user(session, user_id)
        tx = await _lock_tx(session, user_id, tx_id)
        task = (
            await session.execute(select(AITask).where(AITask.id == tx.ai_task_id, AITask.user_id == user_id).with_for_update())
        ).scalar_one_or_none() if tx.ai_task_id else None
        if tx.status != "confirmed" or task is None or (task.parsed_result or {}).get("trusted_sender") is not True:
            raise ReviewConflict("Transaction was not added by a trusted sender")
        note = _not_undoable(tx, task.parsed_result or {})
        if note:
            raise ReviewConflict(note)
        if (
            await session.execute(select(exists().where(Split.transaction_id == tx.id)))
        ).scalar_one():
            raise ReviewConflict("Transaction has splits; remove its splits before sending it back")
        await trusted.revoke_for_tx(session, tx)
        await _set_status(session, tx, "pending_review")
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return schemas.ActionResult(task_id=tx.ai_task_id, transaction=await _summary_of(session, tx))


# ------------------------------------------------------------------ task actions


async def merge_task(
    session: AsyncSession, user_id: uuid.UUID, task_id: uuid.UUID, *, commit: bool = True
) -> schemas.ActionResult:
    """Merge a potential match. ``commit=False`` is for ``merge_many``, which holds a savepoint per item and commits."""
    try:
        await dup.lock_user(session, user_id)  # first, before any row lock: merging writes receipt evidence
        task, target = await _lock_task(session, user_id, task_id, with_target=True)
        if _classify(task) != "potential":
            raise ReviewConflict("Task is not a potential match")
        if target is None:
            raise ReviewConflict("The matched transaction no longer exists")
        if target.status not in ("pending_review", "confirmed"):
            raise ReviewConflict("The matched transaction is not pending or confirmed")
        currency = (task.parsed_result or {}).get("currency")
        if currency and currency != target.currency:
            raise ReviewConflict("Receipt currency differs from the transaction")
        own = None
        if _reverse_potential(task):
            own = (
                await session.execute(
                    select(Transaction)
                    .where(
                        Transaction.id == task.linked_transaction_id,
                        Transaction.user_id == user_id,
                        Transaction.ai_source == "receipt",
                        Transaction.ai_task_id == task.id,
                    )
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if own is None or own.id == target.id:
                raise ReviewConflict("The receipt's own transaction is missing")
        items = None
        if (task.parsed_result["merge"]).get("same_purchase") and own is None:
            # The payment already carries a document of this purchase (Phase 22.27): the owner says this one belongs there too.
            carrier = await _carrier_of(session, target)
            if carrier is not None:
                mates = await purchase.mates_of(session, task, lock=True)
                await purchase.join(session, carrier, target, [task, *mates], since="merge" if carrier.linked_transaction_id is None else "create")
                if commit:
                    await session.commit()
                return schemas.ActionResult(task_id=task_id, transaction=await _summary_of(session, target))
        if own is None:
            # The document with the most detail brings its items, whichever one of its purchase waited beside the payment.
            best = max([task, *(t for t in await purchase.mates_of(session, task, lock=True) if t.type == "receipt")], key=purchase.detail)
            if best is not task:
                items = (best.parsed_result or {}).get("items") or None
        if own is not None:
            if (await session.execute(select(exists().where(Split.transaction_id == own.id)))).scalar_one():
                raise ReviewConflict("The receipt's transaction has splits")  # deleting it would drop them
            # The user's current version of the receipt transaction wins over the parsed items.
            items = [
                {"category_id": str(c.category_id), "amount": str(c.amount), "description": c.description}
                for c in await tx_service._components_for(session, own.id)
                if c.category_id is not None
            ]
        try:
            await matcher.merge_receipt_into(session, task, target, auto=False, items=items)
        except matcher.MergeConflict as exc:
            raise ReviewConflict(str(exc)) from exc
        if own is not None:
            own_id = own.id
            parsed = dict(task.parsed_result or {})
            record = {
                **parsed["merge"],
                "reverse": True,
                "replaced_transaction_id": str(own_id),
                "own_snapshot": await matcher.snapshot_transaction(session, own),
            }
            # Carry what the user added to the receipt transaction onto the bank transaction.
            have = set(
                (await session.execute(select(TransactionTag.tag_id).where(TransactionTag.transaction_id == target.id))).scalars()
            )
            carried = [
                t
                for t in (await session.execute(select(TransactionTag.tag_id).where(TransactionTag.transaction_id == own_id))).scalars()
                if t not in have
            ]
            for tag_id in carried:
                session.add(TransactionTag(transaction_id=target.id, tag_id=tag_id))
            if carried:
                record["carried_tag_ids"] = [str(t) for t in carried]
            if own.notes:
                record["previous_notes"] = target.notes
                target.notes = f"{target.notes}\n{own.notes}" if target.notes else own.notes
                record["notes_after"] = target.notes
            parsed["merge"] = record
            task.parsed_result = parsed
            # The bank transaction is the one kept: the receipt's own copy goes in the same commit.
            task.linked_transaction_id = None
            await session.flush()
            await session.execute(delete(Transaction).where(Transaction.id == own_id, Transaction.user_id == user_id))
            session.expunge(own)
        if commit:
            await session.commit()
        else:
            await session.flush()
    except BaseException:
        if commit:
            await session.rollback()
        raise
    return schemas.ActionResult(task_id=task_id, transaction=await _summary_of(session, target))


async def _carrier_of(session: AsyncSession, target: Transaction) -> AITask | None:
    """The receipt or order mail a transaction carries: merged into it, or the one it was booked from."""
    return (
        await session.execute(
            select(AITask).where(
                AITask.user_id == target.user_id, AITask.type == "receipt",
                or_(
                    and_(AITask.matched_transaction_id == target.id, AITask.parsed_result["merge"]["merged"].as_boolean().is_(True)),
                    and_(AITask.linked_transaction_id == target.id, AITask.id == target.ai_task_id),
                ),
            ).limit(1)
        )
    ).scalars().first()


async def merge_many(session: AsyncSession, user_id: uuid.UUID, data: schemas.MergeMany) -> schemas.MergeManyResult:
    """Merge every listed possible match that has ONE candidate (Phase 22.19), each through ``merge_task`` in its own
    savepoint: one that fails is reported and never undoes the others. A tie, a split-bearing target or a date that
    disagrees with the payment is skipped (the owner looks at those one by one). Owner-scoped: another user's id is simply not found."""
    if len(data.task_ids) > BULK_MAX:
        raise ReviewInvalid(f"At most {BULK_MAX} items at a time")
    merged: list[uuid.UUID] = []
    skipped: list[uuid.UUID] = []
    failed: list[schemas.AssignFailed] = []
    seen: set[uuid.UUID] = set()
    joined_now: set[uuid.UUID] = set()
    try:
        await dup.lock_user(session, user_id)  # once, before any row lock: the same order as every other action
        for task_id in data.task_ids:
            if task_id in seen:
                continue
            seen.add(task_id)
            try:
                async with session.begin_nested():
                    task = (
                        await session.execute(select(AITask).where(AITask.id == task_id, AITask.user_id == user_id))
                    ).scalar_one_or_none()
                    if task is None:
                        raise ReviewNotFound("Task not found")
                    merge = (task.parsed_result or {}).get("merge") or {}
                    if task_id in joined_now and (task.parsed_result or {}).get(purchase.JOINED):
                        continue  # it went with another one of its purchase
                    if _classify(task) != "potential":
                        raise ReviewConflict("Task is not a potential match")
                    if merge.get("tie") or merge.get("has_splits") or merge.get("why_code") in (matcher.DATE_DISAGREES, purchase.SAME_PURCHASE):
                        skipped.append(task_id)
                        continue
                    await merge_task(session, user_id, task_id, commit=False)
                    joined_now.update(t.id for t in await purchase.followers(session, [task]))
            except ReviewError as exc:
                failed.append(schemas.AssignFailed(task_id=task_id, reason=str(exc)))
            except Exception:  # noqa: BLE001 - one item failing must not stop the others
                failed.append(schemas.AssignFailed(task_id=task_id, reason="Could not be merged"))
            else:
                if task_id not in skipped:
                    merged.append(task_id)
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return schemas.MergeManyResult(merged=len(merged), merged_ids=merged, skipped=len(skipped), skipped_ids=skipped, failed=failed)


async def unmerge_task(session: AsyncSession, user_id: uuid.UUID, task_id: uuid.UUID) -> schemas.ActionResult:
    try:
        await dup.lock_user(session, user_id)
        task, target = await _lock_task(session, user_id, task_id, with_target=True)
        if _classify(task) != "merged":
            raise ReviewConflict("Receipt is not merged")
        try:
            target = await matcher.unmerge_receipt(session, task)
        except matcher.MergeConflict as exc:
            raise ReviewConflict(str(exc)) from exc
        parsed = dict(task.parsed_result or {})
        if task.linked_transaction_id is None:  # a reverse merge restored the receipt's own transaction instead
            # An order mail goes back to waiting for its payment (22.21); a receipt waits for the owner to place it.
            parsed["unlinked_reason"] = AWAITING_PAYMENT if parsed.get("order_mail") else "unmerged"
        for key in ("dismissed", "dismissed_by", "dismiss_reason"):
            parsed.pop(key, None)
        task.parsed_result = parsed
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return schemas.ActionResult(task_id=task_id, transaction=await _summary_of(session, target))


async def dismiss_task(
    session: AsyncSession, user_id: uuid.UUID, task_id: uuid.UUID, *, commit: bool = True
) -> schemas.ActionResult:
    """``commit=False`` is for a caller that holds its own savepoint (the bulk dismiss): it commits or rolls back."""
    try:
        await dup.lock_user(session, user_id)  # first, before any row lock: it acts on every document of the purchase
        task, _ = await _lock_task(session, user_id, task_id)
        await _refuse_locked(session, task)
        if (task.parsed_result or {}).get("dismissed_with"):
            return schemas.ActionResult(task_id=task_id, transaction=None)  # it went with another one of its purchase
        if _classify(task) not in ("potential", "unlinked"):
            raise ReviewConflict("Task is not awaiting review")
        parsed = dict(task.parsed_result or {})
        if _reverse_potential(task):
            # It still has its own transaction: forget the possible match and go back to a plain linked receipt.
            parsed.pop("merge", None)
            task.parsed_result = parsed
            task.matched_transaction_id = None
            if commit:
                await session.commit()
            return schemas.ActionResult(task_id=task_id, transaction=None)
        mates = await purchase.mates_of(session, task, lock=True)
        answer = {"dismissed": True, "dismissed_at": _iso_now(), "dismissed_by": "user", "dismiss_reason": "user"}
        task.parsed_result = {**parsed, **answer}
        for other in mates:  # the card stood for all of them (Phase 22.27)
            other.parsed_result = {**(other.parsed_result or {}), **answer, "dismissed_with": str(task.id)}
        if commit:
            await session.commit()
    except BaseException:
        if commit:
            await session.rollback()
        raise
    return schemas.ActionResult(task_id=task_id, transaction=None)


# ------------------------------------------------------------------ one purchase, several documents (Phase 22.27)


async def _card_of(session: AsyncSession, user_id: uuid.UUID, task_id: uuid.UUID) -> tuple[AITask, purchase.Card | None]:
    """The card a waiting document is on, as Review shows it, worked out now. The caller holds the user's lock."""
    task, _ = await _lock_task(session, user_id, task_id)
    if _classify(task) not in ("potential", "unlinked"):
        raise ReviewConflict("Task is not awaiting review")
    waiting = [
        *(await session.execute(select(AITask).where(*_potential_where(user_id)).execution_options(populate_existing=True))).scalars(),
        *(await session.execute(select(AITask).where(*_unlinked_where(user_id)).execution_options(populate_existing=True))).scalars(),
    ]
    return task, next((c for c in purchase.cards(waiting, _counted) if task_id in {t.id for t in (c.leader, *c.others)}), None)


async def same_purchase(session: AsyncSession, user_id: uuid.UUID, task_id: uuid.UUID, task_ids: list[uuid.UUID]) -> None:
    """"One purchase": the documents the card listed are one. Refused when the list is not what the owner was shown."""
    from app.ai import processing  # noqa: PLC0415 - processing imports this module

    try:
        await dup.lock_user(session, user_id)
        _, card = await _card_of(session, user_id, task_id)
        members = [] if card is None else [card.leader, *card.others]
        if {t.id for t in members} != set(task_ids):
            raise ReviewConflict("The list changed while you were looking at it. Reload Review and try again.")
        token = str(uuid.uuid4())
        for t in members:
            t.parsed_result = {**(t.parsed_result or {}), purchase.TOKEN: token}
        await session.flush()
        await processing.untie(session, [t for t in members if t.matched_transaction_id is not None])
        await session.commit()
    except BaseException:
        await session.rollback()
        raise


async def separate(session: AsyncSession, user_id: uuid.UUID, task_id: uuid.UUID) -> None:
    """"Separate": this document is its own purchase. It is never grouped again."""
    try:
        await dup.lock_user(session, user_id)
        task, card = await _card_of(session, user_id, task_id)
        if card is None:
            raise ReviewConflict("This is not grouped with another item")
        task.parsed_result = {**(task.parsed_result or {}), purchase.APART: True}
        await session.commit()
    except BaseException:
        await session.rollback()
        raise


# ------------------------------------------------------------------ bulk dismiss (Phase 22.10)

BULK_MAX = 500
_BULK_KINDS = ("transaction", "potential_match", "unlinked")  # the kinds whose single card has a Dismiss / Discard


async def dismiss_many(
    session: AsyncSession, user_id: uuid.UUID, items: list[schemas.BulkItem]
) -> schemas.DismissManyResult:
    """Dismiss many cards with the very code their own button runs (``dismiss_task`` / ``discard_transaction``).
    Each item has its own savepoint, so a refused or failing one is reported and never stops the rest."""
    from app.ai import processing  # noqa: PLC0415 - processing imports this module

    if len(items) > BULK_MAX:
        raise ReviewInvalid(f"At most {BULK_MAX} items at a time")
    dismissed: list[schemas.BulkDone] = []
    skipped: list[schemas.BulkSkipped] = []
    seen: set[tuple[str, uuid.UUID]] = set()
    try:
        if any(item.kind in _BULK_KINDS for item in items):
            # Both take the user's duplicate lock before their row locks. Take it once, before the first row
            # lock of the batch, so a task row locked earlier in the batch never waits on it (lock order).
            await dup.lock_user(session, user_id)
        for item in items:
            key = (item.kind, item.id)
            if key in seen:
                continue
            seen.add(key)
            if item.kind not in _BULK_KINDS:
                skipped.append(schemas.BulkSkipped(kind=item.kind, id=item.id, reason="This card has its own buttons"))
                continue
            try:
                async with session.begin_nested():
                    if item.kind == "transaction":
                        await discard_transaction(session, user_id, item.id, commit=False)
                        undoable = False  # a discarded transaction has no way back today
                    else:
                        await dismiss_task(session, user_id, item.id, commit=False)
                        task = await session.get(AITask, item.id)
                        undoable = task is not None and processing.can_to_review(task, task_outcome(task))
            except ReviewError as exc:
                skipped.append(schemas.BulkSkipped(kind=item.kind, id=item.id, reason=str(exc)))
            except Exception:  # noqa: BLE001 - one item failing must not stop the others
                skipped.append(schemas.BulkSkipped(kind=item.kind, id=item.id, reason="Could not be dismissed"))
            else:
                dismissed.append(schemas.BulkDone(kind=item.kind, id=item.id, undoable=undoable))
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return schemas.DismissManyResult(dismissed=dismissed, skipped=skipped)


async def undismiss_many(
    session: AsyncSession, user_id: uuid.UUID, items: list[schemas.BulkItem]
) -> schemas.UndismissManyResult:
    """Bring back what a bulk dismiss set aside, by the path the Processing page's "Send to Review" takes.
    Only a task the user dismissed is touched; anything else in the list is reported and left alone."""
    from app.ai import processing  # noqa: PLC0415

    if len(items) > BULK_MAX:
        raise ReviewInvalid(f"At most {BULK_MAX} items at a time")
    restored: list[schemas.BulkDone] = []
    skipped: list[schemas.BulkSkipped] = []
    seen: set[uuid.UUID] = set()
    try:
        for item in items:
            if item.id in seen:
                continue
            seen.add(item.id)
            try:
                async with session.begin_nested():
                    task = (
                        await session.execute(
                            select(AITask)
                            .where(AITask.id == item.id, AITask.user_id == user_id)
                            .with_for_update()
                            .execution_options(populate_existing=True)
                        )
                    ).scalar_one_or_none()
                    parsed = (task.parsed_result or {}) if task is not None else {}
                    if item.kind == "transaction" or task is None or parsed.get("dismissed") is not True or parsed.get("dismissed_by") != "user":
                        raise ReviewConflict("This cannot be undone")
                    await processing.send_to_review(session, user_id, item.id, commit=False)
            except (ReviewError, processing.NotOverridable) as exc:
                skipped.append(schemas.BulkSkipped(kind=item.kind, id=item.id, reason=str(exc)))
            except Exception:  # noqa: BLE001
                skipped.append(schemas.BulkSkipped(kind=item.kind, id=item.id, reason="Could not be restored"))
            else:
                restored.append(schemas.BulkDone(kind=item.kind, id=item.id, undoable=False))
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return schemas.UndismissManyResult(restored=restored, skipped=skipped)


def _to_amount(value) -> Decimal | None:
    d = _tidy_amount(value)
    if d is None or not d.is_finite():
        return None
    d = d.quantize(TWO_DP, ROUND_HALF_UP)
    return d if d > 0 else None


def _to_datetime(value, fallback: datetime) -> datetime:
    if value:
        try:
            day = Date.fromisoformat(str(value)[:10])
            return day_stamp(day)  # a bare date is noon IST, like every other date-only transaction
        except ValueError:
            pass
    return fallback


async def _task_components(
    session: AsyncSession, task: AITask, total: Decimal, user_id: uuid.UUID, tx_type: str = "expense"
) -> list[ComponentCreate]:
    if tx_type == "income":
        # Receipt items are expense lines; an income is one component in the income tree (K3).
        income_default = await _default_category_id(session, user_id, "income")
        if income_default is None:
            raise ReviewInvalid("No income category exists. Add one under Income first.")
        return [ComponentCreate(category_id=income_default, amount=total)]
    fallback = await _default_category_id(session, user_id)
    items = (task.parsed_result or {}).get("items") or []
    if task.type != "receipt" or not items:
        return [ComponentCreate(category_id=fallback, amount=total)]
    wanted = set()
    for i in items:
        try:
            wanted.add(uuid.UUID(str(i.get("category_id"))))
        except ValueError:
            pass
    valid = {
        cid
        for cid, path in (
            await session.execute(
                select(Category.id, Category.path).where(
                    Category.id.in_(wanted), Category.user_id == user_id, Category.is_leaf.is_(True)
                )
            )
        ).all()
        if category_kind(path) == "expense"
    }

    def category(raw) -> uuid.UUID:
        try:
            cid = uuid.UUID(str(raw))
        except ValueError:
            return fallback
        return cid if cid in valid else fallback

    pairs = []
    for i in items:
        amount = _to_amount(i.get("amount"))
        if amount is not None:
            pairs.append((category(i.get("category_id")), amount, i.get("description")))
    built = matcher.build_components(pairs, total, fallback)
    return [ComponentCreate(category_id=c, amount=a, description=d[:255] if d else None) for c, a, d in built]


_CATEGORY_SOURCES = frozenset({"history", "rule", "llm", "llm_abstain", "fallback"})


def _category_source_of(task: AITask, receipt: bool, *, supplied: bool) -> str | None:
    """Who chose the categories of a transaction booked from a task: the user (components sent), the receipt's own
    items, or what the categorizer recorded for the read."""
    if supplied:
        return "manual"
    if receipt:
        return "receipt"
    source = (task.parsed_result or {}).get("category_source")
    return source if source in _CATEGORY_SOURCES else None


async def create_from_task(
    session: AsyncSession, user: User, task_id: uuid.UUID, data: schemas.CreateFromTask, *,
    commit: bool = True, via_sender: bool = False,
) -> schemas.ActionResult:
    """Build a confirmed transaction from the parsed result + overrides, through
    ``create_transaction`` (commit=False), and link the task, in one commit.

    A mail or SMS read also leaves its primary evidence and goes through the same duplicate check the worker runs
    (Phase 22.18): a hit of any kind books the transaction as pending_review, marked as a possible duplicate (an exact
    duplicate is not merged from here: the owner is acting and should see it). ``commit=False`` is for the bulk
    caller, which holds a savepoint and commits; ``via_sender`` marks the evidence as coming from a sender the owner
    confirmed (so ``linked_twin`` compares it with debits on other accounts)."""
    try:
        await dup.lock_user(session, user.id)  # a receipt booked here leaves evidence: same lock order as the worker
        task, _ = await _lock_task(session, user.id, task_id)
        await _refuse_locked(session, task)
        if _classify(task) not in ("potential", "unlinked"):
            raise ReviewConflict("Task is not awaiting review")
        if task.linked_transaction_id is not None:
            raise ReviewConflict("This receipt already has its own transaction")
        account = (
            await session.execute(select(Account).where(Account.id == data.account_id, Account.user_id == user.id))
        ).scalar_one_or_none()
        if account is None:
            raise ReviewNotFound("Account not found")

        parsed = task.parsed_result or {}
        o = data.overrides.model_dump(exclude_unset=True) if data.overrides else {}
        receipt = task.type == "receipt"
        total = o.get("total_amount") or _to_amount(parsed.get("total_amount" if receipt else "amount"))
        if total is None:
            raise ReviewInvalid("An amount is required")
        if receipt and o.get("date"):
            # The owner corrected a misread date: it is the receipt's date from here on, for the evidence, the copy check
            # and the comparison with bank transactions below (which otherwise looked around the wrong day).
            corrected = matcher._utc_date(o["date"]).isoformat()
            if corrected != (parsed.get("date") or parsed.get("date_assumed")):
                parsed = {**{k: v for k, v in parsed.items() if k not in ("date_assumed", "date_unverified")}, "date": corrected, "date_read": parsed.get("date"), "date_confirmed": True}
                task.parsed_result = parsed
        tx_type = o.get("type")
        if tx_type is None:
            if receipt:
                tx_type = "expense"
            else:
                tx_type = {"debit": "expense", "credit": "income"}.get(parsed.get("type"))
        if tx_type is None:
            raise ReviewInvalid("Transaction type is required")
        fallback_when = task.created_at or datetime.now(timezone.utc)
        when = o.get("date") or _to_datetime(parsed.get("date") or parsed.get("date_assumed"), fallback_when)
        description = o.get("description") or parsed.get("store_name" if receipt else "merchant") or f"{task.type.upper()} transaction"
        components = o.get("components")
        if components is None:
            components = await _task_components(session, task, total, user.id, tx_type)
        else:
            components = [ComponentCreate(**c) if isinstance(c, dict) else c for c in components]
        is_expense = tx_type == "expense"
        cand = hit = None
        if not receipt and task.type in ("sms", "email") and tx_type in ("expense", "income"):
            cand = candidate_from_stored(
                task, account, amount=total, currency=o.get("currency") or parsed.get("currency") or account.currency,
                direction="debit" if is_expense else "credit", via_sender=via_sender,
            )
            if cand is not None:
                hit = await dup.find(session, cand)  # under the user's lock taken above
                if not o.get("date"):
                    when = cand.occurred_at  # the moment the worker would book (with its time of day), not a bare date
        if receipt and is_expense and parsed.get("unlinked_reason") != "possible_duplicate" and (parsed.get("merge") or {}).get("why_code") != purchase.SAME_PURCHASE:
            # A like document already has its transaction (the other half of a pair nobody answered about, Phase 22.27): booked,
            # and the owner is asked whether it is the same purchase. Not when this very question was just answered.
            placed = await purchase.place(session, task, parsed)
            booked = placed.transaction or placed.ask
            if booked is not None:
                hit = dup.Hit(
                    "possible", "receipt_twin", TransactionEvidence(transaction_id=booked.id),
                    "A mail or receipt from the same shop with the same total is already on that transaction.",
                )
        create = TransactionCreate(
            date=when,
            description=description[:500],
            total_amount=total,
            currency=o.get("currency") or parsed.get("currency") or account.currency,
            type=tx_type,
            source_account_id=account.id if is_expense else None,
            destination_account_id=None if is_expense else account.id,
            notes=o.get("notes"),
            components=components,
            tag_ids=o.get("tag_ids") or [],
        )
        tx = await tx_service.create_transaction(
            session,
            user.id,
            create,
            user.default_currency,
            status="pending_review" if hit is not None else "confirmed",
            ai_source=task.type,
            ai_confidence=task.confidence,
            ai_task_id=task.id,
            # What the read says about WHEN (a minute or a second), as the worker books it: the receipt matcher needs it.
            **({"time_precision": cand.precision, "time_source": cand.time_source} if cand is not None and "date" not in o else {}),
            category_source=_category_source_of(task, receipt, supplied=o.get("components") is not None),
            commit=False,
        )
        task.linked_transaction_id = tx.id
        if receipt and is_expense:
            # The other waiting documents of this purchase are evidence of it now, never a second expense (Phase 22.27).
            await session.flush()
            await purchase.adopt(session, task, tx, since="create")
        paired = False
        if cand is not None:
            await dup.record_primary(session, tx.id, cand, hit)
            if hit is not None and hit.rule == "linked_twin" and hit.obvious:
                # An obvious wallet pair merges as Review's "Same" would (Phase 22.19), and is listed under Auto-added.
                from app.review import duplicates as review_dup  # noqa: PLC0415

                await session.flush()
                merged = await review_dup.auto_same(session, user.id, tx.id)
                if merged is not None:
                    paired, hit = True, None
                    tx = (
                        await session.execute(select(Transaction).where(Transaction.id == merged[0]).execution_options(populate_existing=True))
                    ).scalar_one()
        if receipt and tx_type == "expense":
            # So a later copy of this receipt is recognised: its file hash, printed time and payment line.
            from app.ai import receipt_evidence  # noqa: PLC0415

            cand = receipt_evidence.candidate_from_result(task, parsed, account_id=account.id, currency=create.currency)
            if cand is not None:
                await dup.record_primary(session, tx.id, cand, hit)
            # A receipt booked here may never have been compared with bank transactions (no account at processing
            # time, or held back as a possible duplicate). Do it now, as a possible match only, so a receipt and its
            # SMS never stay two silent expenses. Skipped when the task already carries a match decision.
            from app.review import duplicates as review_dup  # noqa: PLC0415

            await session.flush()
            if hit is None:  # else after the owner's answer ("Different" compares it)
                await review_dup._compare_with_bank(session, user.id, tx)
        if not receipt and hit is None and not paired:  # a possible duplicate waits for the owner's answer first, as at read time
            await session.flush()
            await ai_transfers.settle(session, tx.id, allow_auto=False)  # a possible transfer only, never automatic
        if not receipt and hit is None and not paired and tx_type == "expense" and task.type in ("sms", "email"):
            # A receipt that was read before this debit links to it now, as the worker does (Phase 22.19): after the
            # duplicate check, in this same DB transaction. A flagged duplicate waits for the owner's answer first.
            tx_id = tx.id
            await session.flush()
            await reverse_link.link_receipts(session, tx)
            tx = (await session.execute(select(Transaction).where(Transaction.id == tx_id).execution_options(populate_existing=True))).scalar_one()
        if not receipt and is_expense:
            # The same for a mail, after the rules above: the receipt of its purchase brings its items and can be undone, as
            # any merged receipt. Not onto a copy that waits for an answer, nor over a split the owner typed.
            tx_id = tx.id
            await session.flush()
            if hit is None and not paired and o.get("components") is None:
                receipts = [t for t in await purchase.mates_of(session, task, lock=True) if t.type == "receipt"]
                if receipts:
                    try:
                        async with session.begin_nested():
                            await matcher.merge_receipt_into(session, max(receipts, key=purchase.detail), tx, auto=False)
                    except matcher.MergeConflict:
                        pass  # it carries a receipt already: the others join below
                    tx = (await session.execute(select(Transaction).where(Transaction.id == tx_id).execution_options(populate_existing=True))).scalar_one()
            await purchase.adopt(session, task, tx, since="create")
        merge = (task.parsed_result or {}).get("merge")
        if merge and merge.get("reverse"):  # a reverse possible match without its own transaction: now it has one
            task.parsed_result = {**task.parsed_result, "merge": {k: v for k, v in merge.items() if k != "reverse"}}
        if commit:
            await session.commit()
        else:
            await session.flush()
    except tx_service.TransactionError as exc:  # includes TransactionValidationError
        if commit:
            await session.rollback()
        raise ReviewInvalid(str(exc)) from exc
    except BaseException:
        if commit:
            await session.rollback()
        raise
    return schemas.ActionResult(
        task_id=task_id, transaction=await _summary_of(session, tx), possible_duplicate=hit is not None
    )


# ------------------------------------------------------------------ assign many (Phase 22.18)


def _in_sender_group(task: AITask, key: str) -> bool:
    ref = (task.parsed_result or {}).get("sender_group")
    return isinstance(ref, dict) and f"{ref.get('kind')}:{ref.get('hash')}" == key


async def assign_many(
    session: AsyncSession, user: User, data: schemas.AssignMany
) -> schemas.AssignManyResult:
    """Book many "Needs account" mail and SMS items to one account, each through ``create_from_task`` in its own
    savepoint (so a refused or failing one is reported and never undoes the rest). From a sender group the owner has
    said the sender's mail belongs to this account: the evidence is marked ``via_sender``. A sender link is made only when
    the owner asked for it (``always_use``, Phase 22.21); the link applies to imported mail by its From and to live mail
    only when its DKIM proof checks out."""
    if len(data.task_ids) > BULK_MAX:
        raise ReviewInvalid(f"At most {BULK_MAX} items at a time")
    account = (
        await session.execute(
            select(Account).where(Account.id == data.account_id, Account.user_id == user.id, Account.is_active.is_(True))
        )
    ).scalar_one_or_none()
    if account is None:
        raise ReviewNotFound("Account not found")
    if account.type not in sender_links.LINKABLE:
        raise ReviewInvalid("Choose a wallet, bank or card account")
    account_id, account_name = account.id, account.name
    booked: list[uuid.UUID] = []
    flagged: list[uuid.UUID] = []
    failed: list[schemas.AssignFailed] = []
    seen: set[uuid.UUID] = set()
    joined_now: set[uuid.UUID] = set()
    link = None
    try:
        await dup.lock_user(session, user.id)  # once, before any task row lock: the same order as the worker
        if data.always_use:
            link = await _link_group(session, user, account, data)
        for task_id in data.task_ids:
            if task_id in seen:
                continue
            seen.add(task_id)
            try:
                async with session.begin_nested():
                    task = (
                        await session.execute(select(AITask).where(AITask.id == task_id, AITask.user_id == user.id))
                    ).scalar_one_or_none()
                    if task is None:
                        raise ReviewNotFound("Task not found")
                    if task_id in joined_now and (task.parsed_result or {}).get(purchase.JOINED):
                        continue  # it went with another one of its purchase: booked once
                    waiting_read = task.type in ("sms", "email") or (task.type == "receipt" and (task.parsed_result or {}).get("order_mail"))
                    if not waiting_read or _classify(task) != "unlinked":
                        raise ReviewConflict("Only a text or mail that is waiting for an account")
                    if data.from_sender_group is not None and not _in_sender_group(task, data.from_sender_group):
                        raise ReviewConflict("Not from that sender")
                    result = await create_from_task(
                        session, user, task_id, schemas.CreateFromTask(account_id=account_id), commit=False,
                        via_sender=data.from_sender_group is not None,
                    )
                    joined_now.update(t.id for t in await purchase.followers(session, [task]))
            except ReviewError as exc:
                failed.append(schemas.AssignFailed(task_id=task_id, reason=str(exc)))
            except Exception:  # noqa: BLE001 - one item failing must not stop the others
                failed.append(schemas.AssignFailed(task_id=task_id, reason="Could not be booked"))
            else:
                (flagged if result.possible_duplicate else booked).append(task_id)
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    linked_booked = 0
    if link is not None:
        # The new link books the rest of that sender's waiting reads too, through the normal path (22.21).
        from app.ai.processing import recheck_sender  # noqa: PLC0415 - processing imports this module

        linked_booked = await recheck_sender(session, user.id, link)
    return schemas.AssignManyResult(
        booked=len(booked) + len(flagged), flagged=len(flagged), failed=failed,
        booked_ids=[*booked, *flagged], flagged_ids=flagged, account_name=account_name,
        linked_sender=link is not None, linked_booked=linked_booked,
    )


async def _link_group(session: AsyncSession, user: User, account: Account, data: schemas.AssignMany):
    """"Always use this account for mail from <sender>": link the group's mail sender to the account (flush only: the caller
    commits with the bookings). The label is the group's own, read from one of its waiting reads."""
    if data.from_sender_group is None:
        raise ReviewInvalid("Choose a sender group to link")
    label = ""
    for task in (await session.execute(select(AITask).where(AITask.id.in_(data.task_ids), AITask.user_id == user.id))).scalars():
        if _in_sender_group(task, data.from_sender_group):
            label = str(task.parsed_result["sender_group"].get("label") or "")
            break
    try:
        group = sender_links.group_from_key(data.from_sender_group, label)
        return await sender_links.make_link(session, user.id, account, sender=None, group=group)
    except sender_links.LinkInvalid as exc:
        raise ReviewInvalid(str(exc)) from exc
    except sender_links.LinkConflict as exc:
        raise ReviewConflict(str(exc)) from exc
