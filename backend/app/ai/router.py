"""AI ingestion endpoints. Thin layer — logic lives in service.py."""

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import service
from app.config import settings
from app.ai.schemas import AITaskOut, EmailIn, SmsIn
from app.database import get_db
from app.dependencies import get_current_user
from app.models import User

router = APIRouter()


@router.post("/sms", status_code=status.HTTP_202_ACCEPTED, response_model=AITaskOut)
async def enqueue_sms(
    data: SmsIn,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> AITaskOut:
    return await service.enqueue_sms(session, current_user.id, data)


@router.post("/email", status_code=status.HTTP_202_ACCEPTED, response_model=AITaskOut)
async def enqueue_email(
    data: EmailIn,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> AITaskOut:
    try:
        return await service.enqueue_email(session, current_user.id, data)
    except service.AttachmentTooLarge as exc:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail=str(exc)) from exc
    except service.StorageFull as exc:
        raise HTTPException(status_code=status.HTTP_507_INSUFFICIENT_STORAGE, detail=str(exc)) from exc
    except service.InvalidAttachment as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.post("/receipt", status_code=status.HTTP_202_ACCEPTED, response_model=AITaskOut)
async def upload_receipt(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> AITaskOut:
    # Read at most cap+1 bytes: an oversized body is detected without buffering all of it.
    content = await file.read(settings.max_attachment_bytes + 1)
    try:
        return await service.upload_receipt(session, current_user.id, file.filename, content)
    except service.AttachmentTooLarge as exc:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail=str(exc)) from exc
    except service.UnsupportedFileType as exc:
        raise HTTPException(status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail=str(exc)) from exc
    except service.StorageFull as exc:
        raise HTTPException(status_code=status.HTTP_507_INSUFFICIENT_STORAGE, detail=str(exc)) from exc
    except service.InvalidAttachment as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.get("/receipts/{task_id}/file")
async def get_receipt_file(
    task_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> FileResponse:
    try:
        path, media_type = await service.get_receipt_file(session, current_user.id, task_id)
    except service.AITaskNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return FileResponse(path, media_type=media_type, headers={"X-Content-Type-Options": "nosniff"})


@router.get("/tasks", response_model=list[AITaskOut])
async def list_tasks(
    task_status: Literal["queued", "processing", "completed", "failed"] | None = Query(default=None, alias="status"),
    type: Literal["sms", "email", "receipt"] | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> list[AITaskOut]:
    return await service.list_tasks(session, current_user.id, task_status, type, limit, offset)


@router.get("/tasks/{task_id}", response_model=AITaskOut)
async def get_task(
    task_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> AITaskOut:
    try:
        return await service.get_task(session, current_user.id, task_id)
    except service.AITaskNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
