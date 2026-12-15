"""Investments endpoints. Thin layer — logic lives in service.py."""

import asyncio
import logging
import uuid
from datetime import date

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.database import get_db
from app.dependencies import get_active_user
from app.investments import parsing, prices, service, trades
from app.investments.schemas import (
    ApplyIn,
    ImportOut,
    ImportSummary,
    PortfolioOut,
    PriceRefreshOut,
    TradeAccountIn,
    TradeActionOut,
    UnlockIn,
)
from app.models import User

router = APIRouter()
logger = logging.getLogger(__name__)

MANUAL_REFRESH_WAIT = 60.0
# Strong references to in-flight manual refreshes (one at a time, process-wide).
_refresh_tasks: set[asyncio.Task] = set()

_STATUS = {
    service.NotFound: status.HTTP_404_NOT_FOUND,
    service.ValidationError: status.HTTP_422_UNPROCESSABLE_ENTITY,
    service.Conflict: status.HTTP_409_CONFLICT,
    service.RateLimited: status.HTTP_429_TOO_MANY_REQUESTS,
    trades.TradeNotFound: status.HTTP_404_NOT_FOUND,
    trades.TradeConflict: status.HTTP_409_CONFLICT,
}


def _http(exc: Exception) -> HTTPException:
    return HTTPException(status_code=_STATUS.get(type(exc), status.HTTP_400_BAD_REQUEST), detail=str(exc))


async def _read_capped(file: UploadFile) -> bytes:
    data = await file.read(parsing.MAX_FILE_BYTES + 1)
    if len(data) > parsing.MAX_FILE_BYTES:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="File is larger than 5 MB")
    return data


@router.post("/imports", status_code=status.HTTP_201_CREATED, response_model=ImportOut)
async def create_import(
    account_id: uuid.UUID = Form(...),
    file: UploadFile = File(...),
    as_of: date | None = Form(default=None),
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    content = await _read_capped(file)
    try:
        imp = await service.create_import(session, current_user.id, account_id, file.filename or "upload", content, as_of)
        return await service.import_view(session, imp)
    except service.InvestmentError as exc:
        raise _http(exc) from exc


@router.get("/imports", response_model=list[ImportSummary])
async def list_imports(
    status_filter: str | None = Query(default=None, alias="status"),
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> list[dict]:
    try:
        return await service.list_imports(session, current_user.id, status_filter)
    except service.InvestmentError as exc:
        raise _http(exc) from exc


@router.post("/imports/{import_id}/unlock", response_model=ImportOut)
async def unlock_import(
    import_id: uuid.UUID,
    data: UnlockIn,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        imp, remembered = await service.unlock_import(session, current_user.id, import_id, data.password, data.remember)
        return await service.import_view(session, imp, remembered)
    except service.InvestmentError as exc:
        await session.rollback()
        raise _http(exc) from exc


@router.get("/imports/{import_id}", response_model=ImportOut)
async def get_import(
    import_id: uuid.UUID,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        imp = await service.get_import(session, current_user.id, import_id)
        return await service.import_view(session, imp)
    except service.InvestmentError as exc:
        raise _http(exc) from exc


@router.post("/imports/{import_id}/apply", response_model=ImportOut)
async def apply_import(
    import_id: uuid.UUID,
    data: ApplyIn | None = None,
    force: bool = False,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        imp = await service.apply_import(
            session, current_user.id, import_id, force, data.account_id if data else None
        )
        return await service.import_view(session, imp)
    except service.InvestmentError as exc:
        await session.rollback()
        raise _http(exc) from exc


@router.post("/imports/{import_id}/discard", response_model=ImportOut)
async def discard_import(
    import_id: uuid.UUID,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        imp = await service.discard_import(session, current_user.id, import_id)
        return await service.import_view(session, imp)
    except service.InvestmentError as exc:
        await session.rollback()
        raise _http(exc) from exc


@router.get("/portfolio", response_model=PortfolioOut)
async def portfolio(
    account_id: uuid.UUID | None = None,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        result = await service.portfolio(session, current_user.id, account_id, current_user.default_currency)
    except service.InvestmentError as exc:
        raise _http(exc) from exc
    await session.commit()  # persist any FX rate fetched while converting
    return result


@router.post("/trades/{trade_id}/undo", response_model=TradeActionOut)
async def undo_trade(
    trade_id: uuid.UUID,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    """Undo the contract note this trade came from (all its applied trades, or none), or dismiss a held trade."""
    try:
        result = await trades.undo(session, current_user.id, trade_id)
        await session.commit()
        return result
    except trades.TradeError as exc:
        await session.rollback()
        raise _http(exc) from exc


@router.post("/trades/{trade_id}/account", response_model=TradeActionOut)
async def assign_trade_account(
    trade_id: uuid.UUID,
    data: TradeAccountIn,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    """Give a held note (no account matched) its brokerage account; its trades are then booked."""
    try:
        await service.get_brokerage_account(session, current_user.id, data.account_id)
        result = await trades.assign_account(session, current_user.id, trade_id, data.account_id)
        await session.commit()
        return result
    except (service.InvestmentError, trades.TradeError) as exc:
        await session.rollback()
        raise _http(exc) from exc


def _log_task_error(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.error("background price refresh failed", exc_info=task.exception())


async def _run_refresh(maker: async_sessionmaker[AsyncSession]) -> dict:
    async with maker() as session:
        return await prices.refresh_prices(session, service.today_ist())


@router.post("/prices/refresh", response_model=PriceRefreshOut, responses={202: {"description": "Still running"}})
async def refresh_prices(
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
):
    running = JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content={"status": "running", "detail": "Refresh still running; prices will update shortly."},
    )
    if _refresh_tasks:  # one is already running: do not stack fetches, and do not use up the user's slot
        return running
    try:
        await service.manual_refresh_gate(session, current_user.id)
    except service.InvestmentError as exc:
        raise _http(exc) from exc
    # The work runs in its own session so it can outlive this request; waiting is capped.
    task = asyncio.create_task(_run_refresh(async_sessionmaker(session.bind, expire_on_commit=False)))
    _refresh_tasks.add(task)
    task.add_done_callback(_refresh_tasks.discard)
    task.add_done_callback(_log_task_error)
    done, _ = await asyncio.wait({task}, timeout=MANUAL_REFRESH_WAIT)
    if not done:
        return running
    return task.result()
