"""Account endpoints. Thin layer — logic lives in service.py."""

import uuid
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts import service
from app.ai import atm_history, sender_links
from app.accounts.schemas import (
    AccountCreate,
    AccountDetailOut,
    AccountOut,
    AccountUpdate,
    TransactionSummary,
)
from app.database import get_db
from app.deposits.service import deposits_by_account
from app.investments.service import account_holdings_values
from app.dependencies import get_active_user
from app.models import Account, User
from app.transactions.schemas import display_title
from app.transactions.service import account_names

router = APIRouter()


async def _holdings(session: AsyncSession, user_id: uuid.UUID, accounts: list[Account]) -> dict[uuid.UUID, Decimal]:
    """Holdings value for the brokerage accounts only (None-valued for others via .get)."""
    return await account_holdings_values(session, user_id, [a.id for a in accounts if a.type == "brokerage"])


def _to_out(
    account: Account,
    balance: Decimal,
    balance_in_default: Decimal | None,
    holdings_value: Decimal | None = None,
    deposit=None,
) -> AccountOut:
    """Build the response — balances are computed, never read from a column."""
    return AccountOut(
        id=account.id,
        name=account.name,
        type=account.type,
        currency=account.currency,
        last_four_digits=account.last_four_digits,
        other_last_fours=list(account.other_last_fours or []),
        client_id=account.client_id,
        bank_name=account.bank_name,
        opening_balance=account.opening_balance,
        cash_kept=account.cash_kept,
        icon=account.icon,
        is_active=account.is_active,
        balance=balance,
        balance_in_default=balance_in_default,
        holdings_value=holdings_value,
        deposit=deposit,
    )


@router.post("", status_code=status.HTTP_201_CREATED, response_model=AccountOut)
async def create_account(
    data: AccountCreate,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> AccountOut:
    try:
        account = await service.create_account(session, current_user.id, data)
    except service.AccountValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    balance = await service.get_account_balance(session, account.id)
    in_default = await service.balances_in_default(
        session, [account], {account.id: balance}, current_user.default_currency
    )
    # Persist any FX rates fetched while resolving (reads must cache them).
    await session.commit()
    held = await _holdings(session, current_user.id, [account])
    return _to_out(account, balance, in_default[account.id], held.get(account.id))


@router.get("", response_model=list[AccountOut])
async def list_accounts(
    include_inactive: bool = False,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> list[AccountOut]:
    accounts = await service.list_accounts(session, current_user.id, include_inactive)
    balances = await service.get_balances(session, [a.id for a in accounts])
    in_default = await service.balances_in_default(
        session, accounts, balances, current_user.default_currency
    )
    # Persist any FX rates fetched while resolving (reads must cache them).
    await session.commit()
    held = await _holdings(session, current_user.id, accounts)
    deposits = await deposits_by_account(session, current_user.id, [a.id for a in accounts if a.type == "deposit"])
    return [
        _to_out(account, balances[account.id], in_default[account.id], held.get(account.id), deposits.get(account.id))
        for account in accounts
    ]


@router.get("/{account_id}", response_model=AccountDetailOut)
async def get_account(
    account_id: uuid.UUID,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> AccountDetailOut:
    try:
        account = await service.get_account(session, current_user.id, account_id)
    except service.AccountNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    balance = await service.get_account_balance(session, account.id)
    recent = await service.get_recent_transactions(session, current_user.id, account.id)
    in_default = await service.balances_in_default(
        session, [account], {account.id: balance}, current_user.default_currency
    )
    # Persist any FX rates fetched while resolving (reads must cache them).
    await session.commit()
    held = await _holdings(session, current_user.id, [account])
    deposits = await deposits_by_account(session, current_user.id, [account.id] if account.type == "deposit" else [])
    out = _to_out(account, balance, in_default[account.id], held.get(account.id), deposits.get(account.id))
    names = await account_names(session, [aid for tx in recent for aid in (tx.source_account_id, tx.destination_account_id) if aid])
    summaries = [
        TransactionSummary.model_validate(tx).model_copy(update={
            "title": display_title(tx, names.get(tx.source_account_id), names.get(tx.destination_account_id), account.id)
        })
        for tx in recent
    ]
    return AccountDetailOut(**out.model_dump(), recent_transactions=summaries)


@router.put("/{account_id}", response_model=AccountOut)
async def update_account(
    account_id: uuid.UUID,
    data: AccountUpdate,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> AccountOut:
    try:
        account = await service.update_account(session, current_user.id, account_id, data)
    except service.AccountNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except service.AccountValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    except service.AccountError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    balance = await service.get_account_balance(session, account.id)
    in_default = await service.balances_in_default(
        session, [account], {account.id: balance}, current_user.default_currency
    )
    # Persist any FX rates fetched while resolving (reads must cache them).
    await session.commit()
    held = await _holdings(session, current_user.id, [account])
    return _to_out(account, balance, in_default[account.id], held.get(account.id))


class AtmHistory(BaseModel):
    count: int  # past ATM withdrawals that would move into this Cash account


class AtmMoved(BaseModel):
    moved: int
    left: int


@router.get("/{account_id}/cash/atm-history", response_model=AtmHistory)
async def atm_history_preview(
    account_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> AtmHistory:
    try:
        return AtmHistory(count=await atm_history.preview(session, current_user.id, account_id))
    except atm_history.NotCashAccount as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/{account_id}/cash/atm-history", response_model=AtmMoved)
async def atm_history_convert(
    account_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> AtmMoved:
    try:
        return AtmMoved(**await atm_history.convert(session, current_user.id, account_id))
    except atm_history.NotCashAccount as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


class SenderOut(BaseModel):
    id: uuid.UUID
    kind: str
    label: str
    booked: int = 0  # the waiting reads this link booked when it was added (22.21)


class SenderLinkIn(BaseModel):
    task_id: uuid.UUID | None = None  # the Review item whose verified sender is linked, or
    address: str | None = Field(default=None, max_length=320)  # a mail address typed on the account page


_LINK_STATUS = {
    sender_links.LinkNotFound: status.HTTP_404_NOT_FOUND,
    sender_links.LinkInvalid: status.HTTP_422_UNPROCESSABLE_ENTITY,
    sender_links.LinkConflict: status.HTTP_409_CONFLICT,
}


def _link_error(exc: sender_links.LinkError) -> HTTPException:
    return HTTPException(status_code=_LINK_STATUS[type(exc)], detail=str(exc))


@router.get("/{account_id}/senders", response_model=list[SenderOut])
async def list_senders(
    account_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
):
    try:
        return await sender_links.list_links(session, current_user.id, account_id)
    except sender_links.LinkError as exc:
        raise _link_error(exc) from exc


@router.post("/{account_id}/senders", response_model=SenderOut, status_code=status.HTTP_201_CREATED)
async def add_sender(
    account_id: uuid.UUID,
    data: SenderLinkIn,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
):
    if (data.task_id is None) == (data.address is None):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Give a Review item or a mail address")
    try:
        if data.task_id is not None:
            link = await sender_links.add_link(session, current_user.id, account_id, data.task_id)
        else:
            link = await sender_links.add_address(session, current_user.id, account_id, data.address)
    except sender_links.LinkError as exc:
        raise _link_error(exc) from exc
    from app.ai.processing import recheck_sender  # noqa: PLC0415 - ai.processing imports review, which imports accounts

    out = SenderOut(id=link.id, kind=link.kind, label=link.label)
    out.booked = await recheck_sender(session, current_user.id, link)
    return out


@router.delete("/{account_id}/senders/{link_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_sender(
    account_id: uuid.UUID,
    link_id: uuid.UUID,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> None:
    try:
        await sender_links.remove_link(session, current_user.id, account_id, link_id)
    except sender_links.LinkError as exc:
        raise _link_error(exc) from exc


@router.delete("/{account_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_account(
    account_id: uuid.UUID,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> None:
    try:
        await service.soft_delete_account(session, current_user.id, account_id)
    except service.AccountNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except service.AccountError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


class SetBalanceIn(BaseModel):
    balance: Decimal  # signed as the account shows it: a card that owes 5,000 is -5,000


class SetBalanceOut(BaseModel):
    balance: Decimal
    pending_count: int  # items still waiting in Review for this account


@router.get("/{account_id}/set-balance", response_model=SetBalanceOut)
async def set_balance_preview(
    account_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> SetBalanceOut:
    try:
        account = await service.get_account(session, current_user.id, account_id)
    except service.AccountNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return SetBalanceOut(
        balance=await service.get_account_balance(session, account.id),
        pending_count=await service.pending_count(session, current_user.id, account.id),
    )


@router.post("/{account_id}/set-balance", response_model=SetBalanceOut)
async def set_balance(
    account_id: uuid.UUID,
    data: SetBalanceIn,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> SetBalanceOut:
    try:
        account, balance = await service.set_balance(session, current_user.id, account_id, data.balance)
    except service.AccountNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except service.AccountValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    return SetBalanceOut(balance=balance, pending_count=await service.pending_count(session, current_user.id, account.id))
