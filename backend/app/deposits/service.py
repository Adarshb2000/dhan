"""Fixed deposit actions (Phase 19.2): the Review answers, renew and close, and undo of a funding or maturity.

No FastAPI types. Every action takes the per-user duplicate lock first (``dup.lock_user``), then the rows, as the
worker does. A deposit's money lives on its own ``deposit`` account; nothing here stores a balance.
"""

import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts import service as account_service
from app.ai import deposit_advice as advice_rules
from app.ai import deposits as ai_deposits
from app.ai import duplicates as dup
from app.ai import transfers
from app.ai.parsing import day_stamp
from app.deposits import schemas
from app.models import Account, AITask, FixedDeposit, Transaction, TransactionEvidence, User
from app.timeutil import today_ist
from app.transactions import service as tx_service
from app.transactions.schemas import TransactionCreate


class DepositError(Exception):
    pass


class DepositNotFound(DepositError):
    """Missing, or owned by another user (404)."""


class DepositConflict(DepositError):
    """The deposit is not in a state that allows this (409)."""


class DepositInvalid(DepositError):
    """A value does not pass the checks (422)."""


# ------------------------------------------------------------------ reading


async def get(session: AsyncSession, user_id: uuid.UUID, fd_id: uuid.UUID, *, lock: bool = False) -> FixedDeposit:
    stmt = select(FixedDeposit).where(FixedDeposit.id == fd_id, FixedDeposit.user_id == user_id)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    fd = (await session.execute(stmt)).scalar_one_or_none()
    if fd is None:
        raise DepositNotFound("Fixed deposit not found")
    return fd


def _out(fd: FixedDeposit, source_name: str | None, funding_pending: bool = False, keys: dict[uuid.UUID, str] | None = None) -> schemas.DepositOut:
    keys = keys or {}
    days = (fd.maturity_date - today_ist()).days if fd.status == "open" and fd.maturity_date is not None else None
    return schemas.DepositOut(
        id=fd.id, account_id=fd.account_id, status=fd.status, bank_name=fd.bank_name, number_last4=fd.number_last4,
        principal=fd.principal, start_date=fd.start_date, maturity_date=fd.maturity_date, maturity_amount=fd.maturity_amount,
        rate=fd.rate, period_text=fd.period_text, maturity_instruction=fd.maturity_instruction, renew=fd.renew,
        matures_in_days=days, source_account_id=fd.source_account_id, source_account_name=source_name,
        funding_tx_id=fd.funding_tx_id, closure_pending=fd.closure_tx_id is not None, interest_payout=fd.interest_payout,
        can_undo_renew=fd.status == "open" and bool((fd.undo_state or {}).get("renews")),
        can_reopen=fd.status == "closed" and fd.maturity_tx_id is None and bool((fd.undo_state or {}).get("closed")),
        funding_pending=funding_pending,
        funding_review_key=keys.get(fd.funding_tx_id) if funding_pending else None,
        # The closure question is asked on the deposit's own Review card (see _review_where), whatever the credit's status.
        closure_review_key=f"fixed_deposit:{fd.id}" if fd.closure_tx_id is not None and fd.status in ("open", "closed") else None,
    )


async def _pending_funding(session: AsyncSession, fds) -> set[uuid.UUID]:
    """The funding debits, among these deposits', that are not confirmed yet."""
    ids = [f.funding_tx_id for f in fds if f.status == "open" and f.funding_tx_id is not None]
    if not ids:
        return set()
    return set(
        (await session.execute(select(Transaction.id).where(Transaction.id.in_(ids), Transaction.status != "confirmed"))).scalars()
    )


async def _review_keys(session: AsyncSession, user_id: uuid.UUID, fds) -> dict[uuid.UUID, str]:
    """{transaction id: "<kind>:<id>"} of the Review card that holds each of these deposits' funding debit.

    A pending transaction sits in exactly one card: a possible duplicate, a possible transfer, or the plain one. A
    transaction not waiting in Review (or waiting only as a receipt's reverse match) has no entry.
    """
    from app.review import duplicates as review_dup  # noqa: PLC0415 - the review modules import this one
    from app.review import service as review_service  # noqa: PLC0415

    ids = {f.funding_tx_id for f in fds if f.funding_tx_id is not None}
    if not ids:
        return {}
    keys: dict[uuid.UUID, str] = {}
    flagged = set(
        (await session.execute(select(Transaction.id).where(*review_dup.flagged_where(user_id), Transaction.id.in_(ids)))).scalars()
    )
    keys.update({i: f"possible_duplicate:{i}" for i in flagged})
    plain = set(
        (await session.execute(select(Transaction.id).where(*review_service._pending_tx_where(user_id), Transaction.id.in_(ids)))).scalars()
    )
    keys.update({i: f"transaction:{i}" for i in plain})
    rest = ids - keys.keys()
    if rest:
        pair = set(
            (
                await session.execute(
                    select(Transaction.id).where(
                        Transaction.user_id == user_id, Transaction.status == "pending_review", Transaction.id.in_(rest),
                        transfers.open_suggestion_clause(), transfers.pairable_clause(Transaction),
                    )
                )
            ).scalars()
        )
        keys.update({i: f"possible_transfer:{i}" for i in pair})
    return keys


async def deposits_by_account(session: AsyncSession, user_id: uuid.UUID, account_ids: list[uuid.UUID]) -> dict[uuid.UUID, schemas.DepositOut]:
    if not account_ids:
        return {}
    fds = (
        await session.execute(select(FixedDeposit).where(FixedDeposit.user_id == user_id, FixedDeposit.account_id.in_(account_ids)))
    ).scalars().all()
    names = await tx_service.account_names(session, [f.source_account_id for f in fds if f.source_account_id])
    pending = await _pending_funding(session, fds)
    keys = await _review_keys(session, user_id, fds)
    return {f.account_id: _out(f, names.get(f.source_account_id), f.funding_tx_id in pending, keys) for f in fds}


async def get_out(session: AsyncSession, user_id: uuid.UUID, fd_id: uuid.UUID) -> schemas.DepositOut:
    fd = await get(session, user_id, fd_id)
    names = await tx_service.account_names(session, [fd.source_account_id] if fd.source_account_id else [])
    return _out(fd, names.get(fd.source_account_id), bool(await _pending_funding(session, [fd])), await _review_keys(session, user_id, [fd]))


def _positive(value: Decimal | None) -> Decimal | None:
    """A stored amount or rate that is not above zero is shown as missing, so one bad advice never breaks Review."""
    return value if value is not None and value > 0 else None


def _fields(fd: FixedDeposit) -> schemas.DepositFields:
    return schemas.DepositFields(
        principal=_positive(fd.principal), start_date=fd.start_date, maturity_date=fd.maturity_date,
        maturity_amount=_positive(fd.maturity_amount), rate=_positive(fd.rate), period_text=fd.period_text, number_last4=fd.number_last4, bank_name=fd.bank_name,
        maturity_instruction=fd.maturity_instruction, interest_payout=fd.interest_payout,
    )


def _candidate(tx: Transaction, account_name: str | None) -> schemas.DepositCandidate:
    return schemas.DepositCandidate(
        transaction_id=tx.id, description=tx.description, amount=tx.total_amount, currency=tx.currency, date=tx.date,
        account_name=account_name, status=tx.status,
    )


def _review_where(user_id: uuid.UUID):
    return (
        FixedDeposit.user_id == user_id,
        (FixedDeposit.status.in_(("review", "awaiting_source")))
        | (FixedDeposit.closure_tx_id.is_not(None) & FixedDeposit.status.in_(("open", "closed"))),
    )


async def count_review(session: AsyncSession, user_id: uuid.UUID) -> int:
    return (await session.execute(select(func.count()).select_from(FixedDeposit).where(*_review_where(user_id)))).scalar_one()


async def list_review(session: AsyncSession, user_id: uuid.UUID) -> list[tuple[FixedDeposit, schemas.ReviewDeposit]]:
    fds = (await session.execute(select(FixedDeposit).where(*_review_where(user_id)).order_by(FixedDeposit.created_at.desc(), FixedDeposit.id))).scalars().all()
    if not fds:
        return []
    accounts = (
        await session.execute(
            select(Account).where(
                Account.user_id == user_id, Account.type.in_(("bank", "wallet", "cash")), Account.is_active.is_(True)
            ).order_by(Account.name, Account.id)
        )
    ).scalars().all()
    out = []
    for fd in fds:
        names = await tx_service.account_names(session, [fd.account_id] if fd.account_id else [])
        account_name = names.get(fd.account_id)
        if fd.status == "review" and fd.is_renewal:
            out.append((fd, await _renewal_card(session, user_id, fd)))
        elif fd.status == "review":
            out.append((fd, schemas.ReviewDeposit(id=fd.id, state="check", reason=fd.review_reason, fields=_fields(fd), account_name=None, candidates=[], sources=[], closure=None)))
        elif fd.status == "awaiting_source":
            found = await ai_deposits.candidate_debits(session, fd, confirmed_only=False, include_declined=True)
            out.append((
                fd,
                schemas.ReviewDeposit(
                    id=fd.id, state="funding", reason=fd.review_reason or "Which account paid for this deposit?", fields=_fields(fd),
                    account_name=account_name, candidates=[_candidate(t, a.name) for t, a in found],
                    sources=[schemas.DepositSource(id=a.id, name=a.name, type=a.type) for a in accounts if a.currency == fd.currency],
                    closure=None, suggested_source_id=fd.source_account_id,
                ),
            ))
        else:
            tx = (await session.execute(select(Transaction).where(Transaction.id == fd.closure_tx_id, Transaction.user_id == user_id))).scalar_one()
            bank = (await tx_service.account_names(session, [tx.destination_account_id])).get(tx.destination_account_id)
            out.append((
                fd,
                schemas.ReviewDeposit(
                    id=fd.id, state="closure",
                    reason=(
                        f"A credit of {transfers._money(tx.total_amount, tx.currency)} may be this deposit paying out, but it does not match "
                        f"the maturity amount {transfers._money(fd.maturity_amount, fd.currency)} due on the maturity date. "
                        "If it is, the principal goes back as a transfer and the rest is interest income."
                    ),
                    fields=_fields(fd), account_name=account_name, candidates=[], sources=[], closure=_candidate(tx, bank),
                ),
            ))
    return out


async def _choice(session: AsyncSession, f: FixedDeposit) -> schemas.DepositChoice:
    name = (await tx_service.account_names(session, [f.account_id])).get(f.account_id) if f.account_id else None
    return schemas.DepositChoice(id=f.id, name=name or "Fixed deposit", maturity_date=f.maturity_date, maturity_amount=f.maturity_amount)


async def _renewal_card(session: AsyncSession, user_id: uuid.UUID, fd: FixedDeposit) -> schemas.ReviewDeposit:
    target = None
    if fd.renewal_of is not None:
        found = (await session.execute(select(FixedDeposit).where(FixedDeposit.id == fd.renewal_of, FixedDeposit.user_id == user_id))).scalar_one_or_none()
        target = await _choice(session, found) if found is not None else None
    choices = []
    if target is None:
        rows = (await session.execute(select(FixedDeposit).where(
            FixedDeposit.user_id == user_id, FixedDeposit.status == "open", FixedDeposit.is_renewal.is_(False)).order_by(FixedDeposit.maturity_date))).scalars().all()
        choices = [await _choice(session, f) for f in rows]
    return schemas.ReviewDeposit(
        id=fd.id, state="renewal", reason=fd.review_reason, fields=_fields(fd), account_name=None, candidates=[], sources=[],
        closure=None, renewal_target=target, renewal_choices=choices,
    )


# ------------------------------------------------------------------ checks


def _check_terms(principal: Decimal, start, maturity, maturity_amount: Decimal, rate: Decimal, payout: bool = False) -> None:
    if maturity_amount < principal or (maturity_amount == principal and not payout):
        raise DepositInvalid("The maturity amount must be larger than the deposit amount (equal only when the interest is paid out during the term)")
    if start >= maturity:
        raise DepositInvalid("The start date must be before the maturity date")
    if not Decimal("0") < rate <= advice_rules.MAX_RATE:
        raise DepositInvalid("The interest rate must be between 0 and 15 percent")


async def _sync(session: AsyncSession, fd: FixedDeposit) -> None:
    fd.updated_at = datetime.now(timezone.utc)
    await session.flush()
    await ai_deposits.sync_task(session, fd)


# ------------------------------------------------------------------ Review answers


async def confirm(session: AsyncSession, user_id: uuid.UUID, fd_id: uuid.UUID, data: schemas.ConfirmIn) -> schemas.DepositOut:
    """The user checked (and maybe corrected) the amounts of an advice that failed a check: the deposit account is made
    and the funding is looked for, with the narration marker required (the amounts were not checked by the advice)."""
    try:
        await dup.lock_user(session, user_id)
        fd = await get(session, user_id, fd_id, lock=True)
        if fd.status != "review":
            raise DepositConflict("This deposit was already confirmed")
        if fd.is_renewal:
            raise DepositConflict("This is a renewal: apply it to the deposit it renews")
        _check_terms(data.principal, data.start_date, data.maturity_date, data.maturity_amount, data.rate, data.interest_payout)
        fd.interest_payout = data.interest_payout
        fd.principal, fd.start_date, fd.maturity_date = data.principal, data.start_date, data.maturity_date
        fd.maturity_amount, fd.rate = data.maturity_amount, data.rate
        fd.period_text, fd.number_last4, fd.bank_name = data.period_text, data.number_last4, (data.bank_name or None)
        fd.maturity_instruction = data.maturity_instruction
        fd.renew = bool(data.maturity_instruction and "renew" in data.maturity_instruction.lower())
        fd.status, fd.validated_by, fd.review_reason = "awaiting_source", "user", None
        await ai_deposits.create_account(session, fd)
        await session.flush()
        try:
            async with session.begin_nested():
                await ai_deposits.try_fund_existing_debit(session, fd)
        except ai_deposits.DepositRefused:
            pass
        await _sync(session, fd)
        out = await get_out(session, user_id, fd.id)
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return out


async def find_debit(session: AsyncSession, user_id: uuid.UUID, fd_id: uuid.UUID) -> schemas.FindDebitOut:
    """Look for the funding debit of a waiting deposit again (the same single-candidate rule as the automatic link)."""
    try:
        await dup.lock_user(session, user_id)
        fd = await get(session, user_id, fd_id, lock=True)
        if fd.status != "awaiting_source":
            raise DepositConflict("This deposit is not waiting for a source")
        found = False
        reason = None
        if fd.validated_by == "unsure":
            reason = "Choose the debit yourself: the advice could be a renewal."
        else:
            try:
                async with session.begin_nested():
                    found = await ai_deposits.try_fund_existing_debit(session, fd) is not None
            except ai_deposits.DepositRefused as exc:
                reason = str(exc)
            if not found and reason is None:
                several = len(await ai_deposits.candidate_debits(session, fd, confirmed_only=False)) > 1 or await ai_deposits._competing(session, fd)
                reason = (
                    "More than one debit or deposit of this amount fits. Choose the debit that paid for this deposit."
                    if several else "No single debit fits yet: none of this amount near the start date. Import the statement, then look again."
                )
        out = await get_out(session, user_id, fd.id)
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return schemas.FindDebitOut(funded=found, reason=None if found else reason, deposit=out)


async def fund(session: AsyncSession, user_id: uuid.UUID, fd_id: uuid.UUID, data: schemas.FundIn) -> schemas.DepositOut:
    """The user says what paid for the deposit: an existing debit (converted into the transfer) or an account (a new transfer)."""
    try:
        await dup.lock_user(session, user_id)
        fd = await get(session, user_id, fd_id, lock=True)
        if fd.status != "awaiting_source":
            raise DepositConflict("This deposit is not waiting for a source")
        try:
            if data.transaction_id is not None:
                await ai_deposits.fund_from_debit(
                    session, fd, data.transaction_id, auto=False, reason="You said this debit paid for the deposit", check_candidates=False
                )
            else:
                await ai_deposits.fund_from_account(session, fd, data.account_id, reason="You said this account paid for the deposit")
        except ai_deposits.DepositRefused as exc:
            raise DepositConflict(str(exc)) from exc
        out = await get_out(session, user_id, fd.id)
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return out


async def dismiss(session: AsyncSession, user_id: uuid.UUID, fd_id: uuid.UUID) -> None:
    """"Not a fixed deposit" (or "I do not want it"): an unfunded deposit and its account go away. Nothing is booked."""
    try:
        await dup.lock_user(session, user_id)
        fd = await get(session, user_id, fd_id, lock=True)
        if fd.status not in ("review", "awaiting_source") or fd.funding_tx_id is not None:
            raise DepositConflict("Only a deposit that is not funded yet can be dismissed")
        if fd.account_id is not None:
            used = (
                await session.execute(
                    select(func.count()).select_from(Transaction).where(
                        (Transaction.source_account_id == fd.account_id) | (Transaction.destination_account_id == fd.account_id)
                    )
                )
            ).scalar_one()
            if used:
                raise DepositConflict("The deposit account already has transactions")
        if fd.advice_task_id is not None:
            task = (await session.execute(select(AITask).where(AITask.id == fd.advice_task_id, AITask.user_id == user_id).with_for_update())).scalar_one_or_none()
            if task is not None:
                try:
                    await _put_back(session, user_id, task, "not_renewal" if fd.is_renewal else "skip_deposit", fd)
                except _KeepRow:  # sealed mail: the row stays, as a plain card to check
                    await _sync(session, fd)
                    await session.commit()
                    return
        account_id = fd.account_id
        await session.delete(fd)
        await session.flush()
        if account_id is not None:
            await session.execute(delete(Account).where(Account.id == account_id, Account.user_id == user_id, Account.type == "deposit"))
        await session.commit()
    except BaseException:
        await session.rollback()
        raise


async def _put_back(session: AsyncSession, user_id: uuid.UUID, task: AITask, flag: str, fd: FixedDeposit) -> None:
    """"Not a fixed deposit" (flag ``skip_deposit``) or "Not a renewal" (``not_renewal``): the document goes back through
    the pipeline with that one rule switched off for it, so it is never left dismissed and lost:
      * not a deposit: a receipt becomes a receipt, a typed mail a message. The wrongly booked receipt expense that
        "Process again" set aside STAYS aside: the receipt path books its own, so there is never a second live one.
      * not a renewal: read again as the new deposit it is, through the normal booking path, never as a receipt.
    "Process again" later clears the flag. Sealed Inbox mail has no input left to read again: "not a renewal" then
    becomes a Review card with the amounts to check; "not a deposit" is dismissed and the set-aside expense comes back."""
    from app.ai import service as ai_service  # noqa: PLC0415
    from app.models import Receipt  # noqa: PLC0415

    values = dict(status="queued", model="text", parsed_result=None, confidence=None, error_message=None, claimed_by=None,
                  processed_at=None, ocr_text=None, linked_transaction_id=None, matched_transaction_id=None, queued_at=func.now())
    if task.type == "receipt":
        receipt = (await session.execute(select(Receipt).where(Receipt.ai_task_id == task.id))).scalar_one_or_none()
        if receipt is not None and receipt.ocr_text:
            values["ocr_text"] = receipt.ocr_text
        else:
            values["model"] = "ocr"
        values["raw_input"] = json.dumps({**ai_service.stored_flags(task.raw_input), flag: True})  # keeps the other override
    elif task.type == "email" and task.raw_input and not ai_service.is_mail_origin(task):
        raw = ai_service.load_raw_input(task.raw_input)
        raw[flag] = True
        values["raw_input"] = json.dumps(raw)
    elif flag == "not_renewal":
        fd.is_renewal, fd.renewal_of = False, None
        fd.review_reason = "You said this is not a renewal. Check the amounts and add it as a deposit."
        parsed = dict(task.parsed_result or {})
        task.parsed_result = parsed
        raise _KeepRow()
    else:
        removed = ((task.parsed_result or {}).get("deposit") or {}).get("removed_expense")
        if removed and not removed.get("restored"):
            tx = (await session.execute(select(Transaction).where(Transaction.id == uuid.UUID(removed["transaction_id"]), Transaction.user_id == user_id).with_for_update())).scalar_one_or_none()
            if tx is not None and tx.status == "discarded":
                tx.status = removed.get("status_before") or "pending_review"
        parsed = dict(task.parsed_result or {})
        parsed["dismissed"], parsed["dismissed_by"] = True, "user"
        parsed["dismissed_at"] = datetime.now(timezone.utc).isoformat()
        parsed["dismiss_reason"] = "not_deposit"
        task.parsed_result = parsed
        return
    for key, value in values.items():
        setattr(task, key, value)


class _KeepRow(Exception):
    """The row stays (it becomes a plain Review card): nothing was put back."""


async def closure(session: AsyncSession, user_id: uuid.UUID, fd_id: uuid.UUID, accept: bool) -> schemas.DepositOut:
    """The credit that looks like the deposit paying out: "yes" books the principal back as a transfer and the rest as
    interest; "no" only forgets the question."""
    try:
        await dup.lock_user(session, user_id)
        fd = await get(session, user_id, fd_id, lock=True)
        if fd.closure_tx_id is None or fd.status != "open":
            raise DepositConflict("There is no credit waiting for this deposit")
        if accept:
            try:
                await ai_deposits.mature_with_credit(
                    session, fd, fd.closure_tx_id, auto=False, reason="You said this credit was the deposit paying out"
                )
            except ai_deposits.DepositRefused as exc:
                raise DepositConflict(str(exc)) from exc
        else:
            fd.closure_tx_id = None
            await _sync(session, fd)
        out = await get_out(session, user_id, fd.id)
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return out


# ------------------------------------------------------------------ renew and close


async def _renew_core(session: AsyncSession, user_id: uuid.UUID, fd: FixedDeposit, maturity_date, maturity_amount: Decimal, rate: Decimal | None) -> None:
    """Book the interest earned so far into the deposit and replace the terms. Keeps what undo needs."""
    if fd.status != "open" or fd.account_id is None or fd.funding_tx_id is None or fd.is_renewal:
        raise DepositConflict("Only a funded, open deposit can be renewed")
    balance = await account_service.get_account_balance(session, fd.account_id)
    new_principal = Decimal(fd.maturity_amount)
    _check_terms(new_principal, fd.maturity_date, maturity_date, maturity_amount, rate or fd.rate, fd.interest_payout)
    interest = new_principal - Decimal(balance)
    interest_tx_id = None
    if interest > 0:
        category_id = await ai_deposits._interest_category(session, user_id)
        if category_id is None:
            raise DepositConflict("There is no income category for the interest")
        user = (await session.execute(select(User).where(User.id == user_id))).scalar_one()
        tx = await tx_service.create_transaction(
            session, user_id,
            TransactionCreate(
                date=day_stamp(fd.maturity_date), description="Interest added when the deposit was renewed", total_amount=interest,
                currency=fd.currency, type="income", destination_account_id=fd.account_id,
                components=[{"category_id": category_id, "amount": interest}],
            ),
            user.default_currency, status="confirmed", ai_source="manual",
            category_source="rule",  # paisa picked the interest category, not the user
            commit=False,
        )
        interest_tx_id = str(tx.id)
    state = dict(fd.undo_state or {})
    # A stack: every renewal keeps the terms it replaced and the interest it booked; undo takes the top one off.
    state["renews"] = [*(state.get("renews") or []), {
        "principal": str(fd.principal), "start_date": fd.start_date.isoformat(), "maturity_date": fd.maturity_date.isoformat(),
        "maturity_amount": str(fd.maturity_amount), "rate": str(fd.rate), "renew": fd.renew, "interest_tx_id": interest_tx_id,
    }]
    fd.undo_state = state
    fd.start_date, fd.principal = fd.maturity_date, new_principal
    fd.maturity_date, fd.maturity_amount = maturity_date, maturity_amount
    if rate is not None:
        fd.rate = rate
    fd.renew, fd.closure_tx_id = True, None
    fd.renewals = len(state["renews"])


async def renew(session: AsyncSession, user_id: uuid.UUID, fd_id: uuid.UUID, data: schemas.RenewIn) -> schemas.DepositOut:
    """The deposit was renewed with its interest: the interest earned so far (the old maturity amount minus what the
    account holds) is booked as income INTO the deposit, and the new terms replace the old ones. Undo: ``undo_renew``."""
    try:
        await dup.lock_user(session, user_id)
        fd = await get(session, user_id, fd_id, lock=True)
        await _renew_core(session, user_id, fd, data.maturity_date, data.maturity_amount, data.rate)
        await _sync(session, fd)
        out = await get_out(session, user_id, fd.id)
        await session.commit()
    except tx_service.TransactionError as exc:
        await session.rollback()
        raise DepositInvalid(str(exc)) from exc
    except BaseException:
        await session.rollback()
        raise
    return out


async def undo_renew(session: AsyncSession, user_id: uuid.UUID, fd_id: uuid.UUID) -> schemas.DepositOut:
    """Take the last renewal back: the old terms return and the interest income it booked into the deposit is removed."""
    try:
        await dup.lock_user(session, user_id)
        fd = await get(session, user_id, fd_id, lock=True)
        state = dict(fd.undo_state or {})
        stack = list(state.get("renews") or [])
        if fd.status != "open" or not stack:
            raise DepositConflict("There is no renewal to undo")
        old = stack.pop()
        if old.get("interest_tx_id"):
            await session.execute(delete(Transaction).where(Transaction.id == uuid.UUID(old["interest_tx_id"]), Transaction.user_id == user_id))
        from datetime import date as _date  # noqa: PLC0415

        fd.principal, fd.maturity_amount, fd.rate = Decimal(old["principal"]), Decimal(old["maturity_amount"]), Decimal(old["rate"])
        fd.start_date, fd.maturity_date = _date.fromisoformat(old["start_date"]), _date.fromisoformat(old["maturity_date"])
        fd.renew = bool(old.get("renew"))
        if old.get("hash_copied"):
            fd.number_hash = None
            if old.get("last4_copied"):
                fd.number_last4 = None
        fd.renewals = len(stack)
        state["renews"] = stack
        if not stack:
            state.pop("renews")
        fd.undo_state = state or None
        await _sync(session, fd)
        out = await get_out(session, user_id, fd.id)
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return out


async def apply_renewal(session: AsyncSession, user_id: uuid.UUID, fd_id: uuid.UUID, target_id: uuid.UUID | None) -> schemas.DepositOut:
    """A renewal advice, answered "yes, renew that deposit": the terms of the advice replace the deposit's and the interest
    so far is booked into it. No transfer, no new deposit; the advice row goes away. Undo: ``undo_renew`` on the deposit."""
    try:
        await dup.lock_user(session, user_id)
        row = await get(session, user_id, fd_id, lock=True)
        if not row.is_renewal or row.status != "review":
            raise DepositConflict("This is not a renewal waiting for an answer")
        tid = target_id or row.renewal_of
        if tid is None:
            raise DepositConflict("Say which deposit this renews")
        target = await get(session, user_id, tid, lock=True)
        if target.id == row.id or target.is_renewal:
            raise DepositConflict("Pick the deposit that is being renewed")
        if None in (row.principal, row.maturity_date, row.maturity_amount) or Decimal(row.principal) != Decimal(target.maturity_amount or 0):
            raise DepositConflict("The renewal's amount is not the deposit's maturity amount: renew it by hand from the account page")
        await _renew_core(session, user_id, target, row.maturity_date, Decimal(row.maturity_amount), row.rate)
        if target.number_hash is None and row.number_hash and row.number_last4 and target.number_last4 in (None, row.number_last4):
            # The advice printed the whole number of this deposit: later advices match it exactly. Undo takes it back.
            last4_copied = target.number_last4 is None
            target.number_hash = row.number_hash
            target.number_last4 = row.number_last4
            state = dict(target.undo_state or {})
            top = dict(state["renews"][-1])
            top["hash_copied"], top["last4_copied"] = True, last4_copied
            state["renews"] = [*state["renews"][:-1], top]
            target.undo_state = state
        task_id = row.advice_task_id
        await session.delete(row)
        await session.flush()
        if task_id is not None:
            task = (await session.execute(select(AITask).where(AITask.id == task_id, AITask.user_id == user_id).with_for_update())).scalar_one_or_none()
            if task is not None:
                parsed = dict(task.parsed_result or {})
                old = dict(parsed.get("deposit") or {})
                parsed["deposit"] = {**old, "state": "renewed", "reason": "Applied as the renewal of an open deposit: no money moved and no new deposit was made.", "fd_id": str(target.id), "account_id": None if target.account_id is None else str(target.account_id)}
                task.parsed_result = parsed
        await _sync(session, target)
        out = await get_out(session, user_id, target.id)
        await session.commit()
    except tx_service.TransactionError as exc:
        await session.rollback()
        raise DepositInvalid(str(exc)) from exc
    except BaseException:
        await session.rollback()
        raise
    return out


async def close(session: AsyncSession, user_id: uuid.UUID, fd_id: uuid.UUID) -> schemas.DepositOut:
    """The user closed the deposit by hand: no money is moved here. A closed deposit that still holds money still takes
    its payout credit when it arrives (it is not counted twice), and can be reopened."""
    try:
        await dup.lock_user(session, user_id)
        fd = await get(session, user_id, fd_id, lock=True)
        if fd.status not in ("open", "awaiting_source") or fd.is_renewal:
            raise DepositConflict("This deposit is not open")
        state = dict(fd.undo_state or {})
        state["closed"] = {"from": fd.status}
        fd.undo_state = state
        fd.status = "closed"
        await _sync(session, fd)
        out = await get_out(session, user_id, fd.id)
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return out


async def reopen(session: AsyncSession, user_id: uuid.UUID, fd_id: uuid.UUID) -> schemas.DepositOut:
    """Undo of Close: a deposit closed by hand (and not paid out since) is as it was."""
    try:
        await dup.lock_user(session, user_id)
        fd = await get(session, user_id, fd_id, lock=True)
        state = dict(fd.undo_state or {})
        if fd.status != "closed" or fd.maturity_tx_id is not None or not state.get("closed"):
            raise DepositConflict("This deposit was not closed by hand")
        fd.status = state["closed"].get("from") or "open"
        state.pop("closed", None)
        fd.undo_state = state or None
        await _sync(session, fd)
        out = await get_out(session, user_id, fd.id)
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return out


# ------------------------------------------------------------------ the receipt expense that was set aside


async def restore_expense(session: AsyncSession, user_id: uuid.UUID, task_id: uuid.UUID) -> schemas.RestoreOut:
    """Bring back the receipt expense an advice was set aside from (Process again discarded it)."""
    try:
        await dup.lock_user(session, user_id)
        task = (await session.execute(select(AITask).where(AITask.id == task_id, AITask.user_id == user_id).with_for_update())).scalar_one_or_none()
        removed = ((task.parsed_result or {}).get("deposit") or {}).get("removed_expense") if task is not None else None
        if not removed or removed.get("restored"):
            raise DepositNotFound("Nothing to restore")
        tx = (
            await session.execute(
                select(Transaction).where(Transaction.id == uuid.UUID(removed["transaction_id"]), Transaction.user_id == user_id)
                .with_for_update().execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if tx is None or tx.status != "discarded":
            raise DepositConflict("That expense is gone or was changed since")
        tx.status = removed.get("status_before") or "pending_review"
        parsed = dict(task.parsed_result)
        deposit = dict(parsed["deposit"])
        deposit["removed_expense"] = {**removed, "restored": True}
        parsed["deposit"] = deposit
        task.parsed_result = parsed
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return schemas.RestoreOut(transaction_id=tx.id, status=tx.status)


# ------------------------------------------------------------------ undo of a funding or a maturity


async def undo(session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID) -> uuid.UUID | None:
    """Undo the pairing a deposit made on ``tx_id``: the funding (the original expense is restored, or, for a transfer
    the user made from an account, it is deleted) or the maturity (the original credit is restored and the interest
    income removed). Returns the restored transaction's id (None when it was deleted). Takes the lock first; the
    caller (``app.review.transfers.undo``) commits."""
    from app.review import transfers as review_transfers  # noqa: PLC0415 - it imports this package lazily too

    keep = (
        await session.execute(
            select(Transaction).where(Transaction.id == tx_id, Transaction.user_id == user_id)
            .with_for_update().execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    snap = dict(keep.pair_snapshot or {}) if keep is not None else {}
    if keep is None or not snap.get("fd_id"):
        raise DepositNotFound("Nothing to undo")
    fd = await get(session, user_id, uuid.UUID(snap["fd_id"]), lock=True)
    funding = snap.get("rule") == "deposit_funding"
    if funding and (fd.status != "open" or fd.maturity_tx_id is not None or (fd.renewals or 0) > 0):
        raise DepositConflict("Undo the payout or the renewal first, and reopen a closed deposit")
    if not funding and fd.status != "matured":
        raise DepositConflict("This payout was already undone")
    original = snap.get("original")
    result_id: uuid.UUID | None = keep.id
    keep_task_id = keep.ai_task_id
    now = datetime.now(timezone.utc)
    if original:
        try:
            await review_transfers._revert(session, user_id, keep, original)
        except review_transfers.ReviewConflict as exc:
            raise DepositConflict(str(exc)) from exc
        await ai_deposits_drop_reward(session, keep, snap)
        keep.pair_snapshot = {"declined": True}  # restored: never paired again on its own
    else:
        await session.execute(delete(Transaction).where(Transaction.id == keep.id, Transaction.user_id == user_id))
        result_id = None
    if funding:
        await session.execute(
            delete(TransactionEvidence).where(
                TransactionEvidence.user_id == user_id, TransactionEvidence.merge["deposit_advice"].as_boolean().is_(True),
                TransactionEvidence.merge["fd"].astext == str(fd.id),
            )
        )
        fd.status, fd.funding_tx_id, fd.source_account_id = "awaiting_source", None, None
    else:
        fd.status, fd.maturity_tx_id = snap.get("fd_status_before") or "open", None
    fd.updated_at = now
    await session.flush()
    for task_id in {keep_task_id, fd.advice_task_id}:
        if task_id is None:
            continue
        task = (await session.execute(select(AITask).where(AITask.id == task_id, AITask.user_id == user_id).with_for_update())).scalar_one_or_none()
        if task is None:
            continue
        parsed = dict(task.parsed_result or {})
        parsed.pop("transfer_pair", None)
        parsed["transfer_undone"] = True
        deposit = parsed.get("deposit")
        if isinstance(deposit, dict):
            deposit = dict(deposit)
            deposit.pop("funding", None)
            parsed["deposit"] = deposit
        task.parsed_result = parsed
        if result_id is None and task.linked_transaction_id == tx_id:
            task.linked_transaction_id = None
    await ai_deposits.sync_task(session, fd)
    await session.flush()
    return result_id


async def ai_deposits_drop_reward(session: AsyncSession, tx: Transaction, snap: dict) -> None:
    rid = snap.get("reward_tx_id")
    if rid:
        await session.execute(delete(Transaction).where(Transaction.id == uuid.UUID(rid), Transaction.user_id == tx.user_id))
