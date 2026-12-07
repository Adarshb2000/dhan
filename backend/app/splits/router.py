"""Split endpoints (NEXT_TASK.md §B7–§B12). Thin layer — logic lives in service.py.

One router with no prefix: it serves both /transactions/{id}/splits and
/splits/... . The literal route /splits/summary is declared BEFORE
/splits/{split_id} so it is not swallowed by the UUID path parameter.
"""

import uuid
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status as http_status
from sqlalchemy.ext.asyncio import AsyncSession

from app.currency.service import RateUnavailable
from app.database import get_db
from app.dependencies import get_current_user
from app.models import Split, User
from app.splits import service
from app.splits.schemas import (
    PersonSummaryOut,
    SettleOut,
    SettleRequest,
    SplitCreate,
    SplitListOut,
    SplitOut,
    SplitSummaryOut,
)

router = APIRouter()

ZERO = Decimal("0.00")


def _split_out(split: Split) -> SplitOut:
    return SplitOut(
        id=split.id,
        transaction_id=split.transaction_id,
        component_id=split.component_id,
        person_name=split.person_name,
        amount=split.amount,
        type=split.type,
        is_settled=split.is_settled,
        settled_date=split.settled_date,
        notes=split.notes,
    )


def _raise_for(exc: Exception) -> None:
    if isinstance(exc, service.SplitNotFound):
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    if isinstance(exc, service.SplitConflict):
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    raise HTTPException(status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.post(
    "/transactions/{transaction_id}/splits",
    status_code=http_status.HTTP_201_CREATED,
    response_model=SplitOut,
)
async def create_split(
    transaction_id: uuid.UUID,
    data: SplitCreate,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> SplitOut:
    try:
        split = await service.create_split(session, current_user.id, transaction_id, data)
    except service.SplitError as exc:
        _raise_for(exc)
    return _split_out(split)


@router.get("/transactions/{transaction_id}/splits", response_model=list[SplitOut])
async def list_transaction_splits(
    transaction_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> list[SplitOut]:
    try:
        splits = await service.list_for_transaction(session, current_user.id, transaction_id)
    except service.SplitError as exc:
        _raise_for(exc)
    return [_split_out(s) for s in splits]


@router.get("/splits/summary", response_model=SplitSummaryOut)
async def split_summary(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> SplitSummaryOut:
    rows = await service.summary(session, current_user.id)
    people = [
        PersonSummaryOut(
            person_name=row["person_name"],
            owed_to_me=row["owed_to_me"],
            i_owe=row["i_owe"],
            net=row["owed_to_me"] - row["i_owe"],
            split_count=row["split_count"],
        )
        for row in rows
    ]
    total_owed_to_me = sum((p.owed_to_me for p in people), ZERO)
    total_i_owe = sum((p.i_owe for p in people), ZERO)
    return SplitSummaryOut(
        people=people,
        total_owed_to_me=total_owed_to_me,
        total_i_owe=total_i_owe,
        net=total_owed_to_me - total_i_owe,
    )


@router.get("/splits", response_model=list[SplitListOut])
async def list_splits(
    person_name: str | None = Query(default=None, max_length=100),
    is_settled: bool | None = Query(default=None),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> list[SplitListOut]:
    rows = await service.list_splits(
        session, current_user.id, person_name=person_name, is_settled=is_settled
    )
    return [
        SplitListOut(
            **(_split_out(split).model_dump()),
            transaction_description=description,
            transaction_date=tx_date,
            currency=currency,
        )
        for split, description, tx_date, currency in rows
    ]


@router.post("/splits/{split_id}/settle", response_model=SettleOut)
async def settle_split(
    split_id: uuid.UUID,
    data: SettleRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> SettleOut:
    try:
        split, transaction_id = await service.settle(
            session, current_user.id, split_id, data
        )
    except RateUnavailable as exc:
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Exchange rate unavailable — try again later",
        ) from exc
    except service.SplitError as exc:
        _raise_for(exc)
    return SettleOut(split=_split_out(split), transaction_id=transaction_id)


@router.delete("/splits/{split_id}", status_code=http_status.HTTP_204_NO_CONTENT)
async def delete_split(
    split_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> None:
    try:
        await service.delete_split(session, current_user.id, split_id)
    except service.SplitError as exc:
        _raise_for(exc)
