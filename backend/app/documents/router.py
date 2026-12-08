"""Locked-document endpoints. Thin layer: logic lives in service.py."""

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_active_user
from app.documents import service
from app.documents.schemas import DiscardOut, LockedItem, UnlockIn, UnlockOut
from app.models import User

router = APIRouter()

_STATUS = {
    service.NotFound: status.HTTP_404_NOT_FOUND,
    service.Conflict: status.HTTP_409_CONFLICT,
    service.Invalid: status.HTTP_422_UNPROCESSABLE_ENTITY,
    service.RateLimited: status.HTTP_429_TOO_MANY_REQUESTS,
}

Kind = Literal["receipt", "statement", "statement_import"]


def _http(exc: service.DocumentError) -> HTTPException:
    return HTTPException(status_code=_STATUS.get(type(exc), status.HTTP_400_BAD_REQUEST), detail=str(exc))


@router.get("/locked", response_model=list[LockedItem])
async def list_locked(
    current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> list[dict]:
    return await service.list_locked(session, current_user.id)


@router.post("/locked/{kind}/{doc_id}/unlock", response_model=UnlockOut)
async def unlock(
    kind: Kind,
    doc_id: uuid.UUID,
    data: UnlockIn,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        return await service.unlock(session, current_user.id, kind, doc_id, data.password, data.remember)
    except service.DocumentError as exc:
        await session.rollback()
        raise _http(exc) from exc


@router.post("/locked/{kind}/{doc_id}/discard", response_model=DiscardOut)
async def discard(
    kind: Kind,
    doc_id: uuid.UUID,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        await service.discard(session, current_user.id, kind, doc_id)
    except service.DocumentError as exc:
        await session.rollback()
        raise _http(exc) from exc
    return {"kind": kind, "id": doc_id}
