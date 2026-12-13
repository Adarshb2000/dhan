"""Transaction endpoints. Thin layer — logic lives in service.py."""

import uuid
from datetime import date
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status as http_status
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import duplicates as dup
from app.ai import reverse_link
from app.ai import transfers as ai_transfers
from app.database import get_db
from app.dependencies import get_active_user
from app.models import User
from app.splits.schemas import SplitOut
from app.tags.schemas import TagOut
from app.transactions import service
from app.transactions.filters import TransactionFilters
from app.transactions.schemas import (
    ComponentOut,
    TransactionCreate,
    TransactionDetailOut,
    TransactionOut,
    TransactionPage,
    TransactionTagIds,
    TransactionUpdate,
    tx_out,
)

router = APIRouter()

ZERO = Decimal("0.00")


def _component_out(entry: dict) -> ComponentOut:
    return ComponentOut(
        id=entry["component"].id,
        category_id=entry["component"].category_id,
        amount=entry["component"].amount,
        net_amount=entry["net_amount"],
        description=entry["component"].description,
        category_name=entry["category_name"],
        category_path=entry["category_path"],
        category_icon=entry["category_icon"],
    )


async def _account_names_for(
    session: AsyncSession, tx
) -> tuple[str | None, str | None]:
    ids = [
        aid
        for aid in (tx.source_account_id, tx.destination_account_id)
        if aid is not None
    ]
    names = await service.account_names(session, ids)
    return names.get(tx.source_account_id), names.get(tx.destination_account_id)


async def _detail_out(session: AsyncSession, tx) -> TransactionDetailOut:
    """Detail response — components (largest first, net from the view) +
    tags + leg names + splits."""
    components = await service.components_with_categories(session, tx.id)
    nets = await service.net_amounts_for_transaction(session, tx.id)
    for entry in components:
        entry["net_amount"] = nets.get(entry["component"].id, entry["component"].amount)

    tags = await service.tags_for_transaction(session, tx.id)
    splits = await service.splits_for_transaction(session, tx.id)
    source_name, destination_name = await _account_names_for(session, tx)
    base = tx_out(
        tx,
        category_name=components[0]["category_name"] if components else None,
        category_icon=components[0]["category_icon"] if components else None,
        source_account_name=source_name,
        destination_account_name=destination_name,
    )
    # Component-less transactions (transfers) have nothing to net: net = gross.
    net_amount = (
        sum((entry["net_amount"] for entry in components), ZERO) if components else tx.total_amount
    )
    return TransactionDetailOut(
        **base.model_dump(),
        components=[_component_out(entry) for entry in components],
        tags=[TagOut.model_validate(tag) for tag in tags],
        splits=[SplitOut.model_validate(split) for split in splits],
        gross_amount=tx.total_amount,
        net_amount=net_amount,
    )


@router.post("", status_code=http_status.HTTP_201_CREATED, response_model=TransactionDetailOut)
async def create_transaction(
    data: TransactionCreate,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> TransactionDetailOut:
    try:
        await dup.lock_user(session, current_user.id)  # first: the entry may be the other side of a transfer
        tx = await service.create_transaction(
            session, current_user.id, data, current_user.default_currency, commit=False
        )
        if tx.type in ("expense", "income"):
            # A possible transfer between the user's own accounts is only ever suggested for a manual entry.
            await ai_transfers.settle(session, tx.id, allow_auto=False)
        if tx.type == "expense" and tx.source_account_id is not None:
            # A receipt read before this entry links to it now (a possible match: a typed entry has no time of day).
            await session.flush()
            await reverse_link.link_receipts(session, tx)
        await session.commit()
        await session.refresh(tx)
    except service.TransactionValidationError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    except service.TransactionError as exc:
        await session.rollback()
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except BaseException:
        await session.rollback()
        raise
    return await _detail_out(session, tx)


@router.get("", response_model=TransactionPage)
async def list_transactions(
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=50, ge=1, le=200),
    date_from: date | None = None,
    date_to: date | None = None,
    amount_min: Decimal | None = None,
    amount_max: Decimal | None = None,
    account_id: uuid.UUID | None = None,
    category_id: uuid.UUID | None = None,
    type: Literal["expense", "income", "transfer"] | None = None,
    status: Literal["confirmed", "pending_review", "discarded"] | None = None,
    search: str | None = Query(default=None, max_length=200),
    tag_ids: str | None = Query(default=None, description="Comma-separated tag ids"),
    sort_by: Literal["date", "amount"] = "date",
    sort_dir: Literal["asc", "desc"] = "desc",
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> TransactionPage:
    parsed_tag_ids: list[uuid.UUID] = []
    if tag_ids:
        for raw in tag_ids.split(","):
            try:
                parsed_tag_ids.append(uuid.UUID(raw))
            except ValueError as exc:
                raise HTTPException(
                    status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="tag_ids must be comma-separated UUIDs",
                ) from exc

    filters = TransactionFilters(
        page=page,
        per_page=per_page,
        date_from=date_from,
        date_to=date_to,
        amount_min=amount_min,
        amount_max=amount_max,
        account_id=account_id,
        category_id=category_id,
        type=type,
        status=status,
        search=search,
        tag_ids=parsed_tag_ids,
        sort_by=sort_by,
        sort_dir=sort_dir,
    )
    items, total = await service.list_transactions(session, current_user.id, filters)

    primary = await service.primary_categories(session, [tx.id for tx in items])
    leg_ids = [
        aid
        for tx in items
        for aid in (tx.source_account_id, tx.destination_account_id)
        if aid is not None
    ]
    names = await service.account_names(session, leg_ids)
    out_items = [
        tx_out(
            tx,
            category_name=primary[tx.id][0] if tx.id in primary else None,
            category_icon=primary[tx.id][1] if tx.id in primary else None,
            source_account_name=names.get(tx.source_account_id),
            destination_account_name=names.get(tx.destination_account_id),
        )
        for tx in items
    ]
    total_pages = (total + per_page - 1) // per_page
    return TransactionPage(
        items=out_items, page=page, per_page=per_page, total=total, total_pages=total_pages
    )


@router.get("/{transaction_id}", response_model=TransactionDetailOut)
async def get_transaction(
    transaction_id: uuid.UUID,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> TransactionDetailOut:
    try:
        tx = await service.get_owned(session, current_user.id, transaction_id)
    except service.TransactionNotFound as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return await _detail_out(session, tx)


@router.put("/{transaction_id}", response_model=TransactionDetailOut)
async def update_transaction(
    transaction_id: uuid.UUID,
    data: TransactionUpdate,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> TransactionDetailOut:
    try:
        tx = await service.update_transaction(
            session, current_user.id, transaction_id, data, current_user.default_currency
        )
    except service.TransactionNotFound as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except service.TransactionConflict as exc:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except service.TransactionValidationError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    except service.TransactionError as exc:
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return await _detail_out(session, tx)


@router.delete("/{transaction_id}", status_code=http_status.HTTP_204_NO_CONTENT)
async def delete_transaction(
    transaction_id: uuid.UUID,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> None:
    try:
        await service.delete_transaction(session, current_user.id, transaction_id)
    except service.TransactionNotFound as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except service.TransactionConflict as exc:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/{transaction_id}/tags", response_model=TransactionDetailOut)
async def add_transaction_tags(
    transaction_id: uuid.UUID,
    data: TransactionTagIds,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> TransactionDetailOut:
    try:
        tx = await service.add_tags_to_transaction(
            session, current_user.id, transaction_id, data.tag_ids
        )
    except service.TransactionNotFound as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return await _detail_out(session, tx)


@router.delete("/{transaction_id}/tags/{tag_id}", status_code=http_status.HTTP_204_NO_CONTENT)
async def remove_transaction_tag(
    transaction_id: uuid.UUID,
    tag_id: uuid.UUID,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> None:
    try:
        await service.remove_tag_from_transaction(session, current_user.id, transaction_id, tag_id)
    except service.TransactionNotFound as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
