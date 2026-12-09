"""Dashboard endpoints (R2). Thin layer — logic lives in service.py."""

from datetime import date, datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status as http_status
from sqlalchemy.ext.asyncio import AsyncSession

from app.budgets.schemas import BudgetProgressOut
from app.dashboard import service
from app.dashboard.schemas import (
    AccountBalancesOut,
    SpendingByCategoryOut,
    SummaryOut,
    TopMerchant,
    TrendPoint,
)
from app.categories.service import CategoryValidationError, check_date_bounds
from app.database import get_db
from app.dependencies import get_active_user
from app.models import User
from app.timeutil import today_ist
from app.transactions.schemas import TransactionOut

router = APIRouter()


def _today() -> date:
    return today_ist()


def _range(date_from: date | None, date_to: date | None) -> tuple[date, date]:
    """Default to the current calendar month; reject inverted ranges."""
    if date_from is None and date_to is None:
        return service.period_bounds("monthly", _today())
    try:
        check_date_bounds(date_from, date_to)
    except CategoryValidationError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    start = date_from or date_to
    end = date_to or date_from
    if start > end:
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="'from' must not be after 'to'",
        )
    return start, end


@router.get("/summary", response_model=SummaryOut)
async def summary(
    period: Literal["monthly", "weekly", "yearly"] = "monthly",
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    return await service.get_summary(
        session, current_user.id, current_user.default_currency, period, _today()
    )


@router.get("/spending-by-category", response_model=SpendingByCategoryOut)
async def spending_by_category(
    date_from: date | None = Query(default=None, alias="from"),
    date_to: date | None = Query(default=None, alias="to"),
    depth: int = Query(default=1, ge=1, le=5),
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    start, end = _range(date_from, date_to)
    return await service.spending_by_category(
        session, current_user.id, current_user.default_currency, start, end, depth
    )


@router.get("/spending-trend", response_model=list[TrendPoint])
async def spending_trend(
    months: int = Query(default=6, ge=1, le=24),
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> list[dict]:
    return await service.spending_trend(session, current_user.id, months, _today())


@router.get("/budget-progress", response_model=list[BudgetProgressOut])
async def budget_progress(
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> list[dict]:
    return await service.budget_progress(session, current_user.id, _today())


@router.get("/recent", response_model=list[TransactionOut])
async def recent(
    limit: int = Query(default=10, ge=1, le=50),
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> list:
    return await service.recent_transactions(session, current_user.id, limit)


@router.get("/account-balances", response_model=AccountBalancesOut)
async def account_balances(
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    return await service.account_balances(session, current_user.id, current_user.default_currency)


@router.get("/top-merchants", response_model=list[TopMerchant])
async def top_merchants(
    date_from: date | None = Query(default=None, alias="from"),
    date_to: date | None = Query(default=None, alias="to"),
    limit: int = Query(default=5, ge=1, le=50),
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> list[dict]:
    start, end = _range(date_from, date_to)
    return await service.top_merchants(session, current_user.id, start, end, limit)
