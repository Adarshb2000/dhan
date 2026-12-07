"""Currency endpoints. Thin layer — logic lives in service.py.

The service flushes but never commits (it is also called mid-transaction by
other services); these endpoints commit so the day's cache survives.
"""

from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status as http_status
from sqlalchemy.ext.asyncio import AsyncSession

from app.currency import service
from app.currency.schemas import ConvertOut, RatesOut
from app.database import get_db
from app.dependencies import get_current_user
from app.models import User

router = APIRouter()


@router.get("/rates", response_model=RatesOut)
async def get_rates(
    base: str | None = Query(default=None, min_length=3, max_length=3),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> RatesOut:
    base = (base or current_user.default_currency).upper()
    try:
        rates, fetched_at, stale = await service.rates_for_base(session, base)
    except service.RateUnavailable as exc:
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    await session.commit()
    return RatesOut(base=base, date=fetched_at.date(), rates=rates, stale=stale)


@router.get("/convert", response_model=ConvertOut)
async def convert_currency(
    amount: Decimal,
    from_currency: str = Query(alias="from", min_length=3, max_length=3),
    to: str = Query(min_length=3, max_length=3),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> ConvertOut:
    from_currency = from_currency.upper()
    to = to.upper()
    try:
        rate = await service.get_rate(session, from_currency, to)
        converted = await service.convert(session, amount, from_currency, to)
    except service.RateUnavailable as exc:
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    await session.commit()
    return ConvertOut(
        amount=amount, from_currency=from_currency, to=to, rate=rate, converted=converted
    )
