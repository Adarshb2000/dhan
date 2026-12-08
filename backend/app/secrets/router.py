"""Secrets endpoints. Thin layer. There is deliberately no endpoint that returns a value."""

import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_active_user
from app.models import User
from app.secrets import crypto, service
from app.secrets.schemas import SecretCreate, SecretCreated, SecretList, SecretOut

logger = logging.getLogger(__name__)
router = APIRouter()

_STATUS = {
    service.NotFound: status.HTTP_404_NOT_FOUND,
    service.Disabled: status.HTTP_409_CONFLICT,
    service.Conflict: status.HTTP_409_CONFLICT,
    service.Invalid: status.HTTP_422_UNPROCESSABLE_ENTITY,
}


def _http(exc: service.SecretError) -> HTTPException:
    return HTTPException(status_code=_STATUS.get(type(exc), status.HTTP_400_BAD_REQUEST), detail=str(exc))


@router.get("", response_model=SecretList)
async def list_secrets(
    current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> SecretList:
    rows = await service.list_secrets(session, current_user.id)
    return SecretList(secrets_enabled=crypto.secrets_enabled(), items=[SecretOut.model_validate(r, from_attributes=True) for r in rows])


@router.post("", status_code=status.HTTP_201_CREATED, response_model=SecretCreated)
async def add_secret(
    data: SecretCreate, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> SecretCreated:
    try:
        row = await service.add_secret(session, current_user.id, data.kind, data.label, data.value)
        out = SecretCreated.model_validate(row, from_attributes=True)
        # The new password may open documents already waiting for one.
        from app.documents import service as documents  # noqa: PLC0415

        out.unlocked_documents = await documents.retry_waiting(
            session, current_user.id, service.normalise(data.kind, data.value)
        )
    except service.SecretError as exc:
        raise _http(exc) from exc
    return out


@router.delete("/{secret_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_secret(
    secret_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> Response:
    try:
        await service.delete_secret(session, current_user.id, secret_id)
    except service.SecretError as exc:
        raise _http(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)
