"""Budget endpoints (NEXT_TASK.md §C). Thin layer — logic lives in service.py."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, status as http_status
from sqlalchemy.ext.asyncio import AsyncSession

from app.budgets import service
from app.budgets.schemas import (
    BudgetCreate,
    BudgetDetailOut,
    BudgetOut,
    BudgetProgressOut,
    BudgetUpdate,
)
from app.database import get_db
from app.dependencies import get_current_user
from app.models import User

router = APIRouter()


@router.post("", status_code=http_status.HTTP_201_CREATED, response_model=BudgetOut)
async def create_budget(
    data: BudgetCreate,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        return await service.create_budget(session, current_user.id, data)
    except service.BudgetNotFound as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except service.BudgetValidationError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc


@router.get("", response_model=list[BudgetProgressOut])
async def list_budgets(
    include_inactive: bool = False,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> list[dict]:
    return await service.list_budgets(session, current_user.id, include_inactive)


@router.get("/{budget_id}", response_model=BudgetDetailOut)
async def get_budget(
    budget_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        return await service.get_budget(session, current_user.id, budget_id)
    except service.BudgetNotFound as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.put("/{budget_id}", response_model=BudgetOut)
async def update_budget(
    budget_id: uuid.UUID,
    data: BudgetUpdate,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        return await service.update_budget(session, current_user.id, budget_id, data)
    except service.BudgetNotFound as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except service.BudgetValidationError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc


@router.delete("/{budget_id}", status_code=http_status.HTTP_204_NO_CONTENT)
async def delete_budget(
    budget_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> None:
    try:
        await service.delete_budget(session, current_user.id, budget_id)
    except service.BudgetNotFound as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
