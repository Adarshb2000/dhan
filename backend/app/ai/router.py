"""AI ingestion endpoints. Thin layer — logic lives in service.py."""

import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import pipeline, processing, service
from app.config import settings
from app.ai.schemas import AIStatusOut, AITaskItem, AITaskOut, EmailIn, PipelineSummary, SmsIn
from app.database import get_db
from app.dependencies import get_active_user
from app.models import User

router = APIRouter()


@router.post("/sms", status_code=status.HTTP_202_ACCEPTED, response_model=AITaskOut)
async def enqueue_sms(
    data: SmsIn,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> AITaskOut:
    return await service.enqueue_sms(session, current_user.id, data)


@router.post("/email", status_code=status.HTTP_202_ACCEPTED, response_model=AITaskOut)
async def enqueue_email(
    data: EmailIn,
    current_user: User = Depends(get_active_user),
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
    paid_in_cash: bool = Form(False),
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> AITaskOut:
    # Read at most cap+1 bytes: an oversized body is detected without buffering all of it.
    content = await file.read(settings.max_attachment_bytes + 1)
    try:
        return await service.upload_receipt(session, current_user.id, file.filename, content, paid_in_cash=paid_in_cash)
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
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> FileResponse:
    try:
        path, media_type = await service.get_receipt_file(session, current_user.id, task_id)
    except service.AITaskNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return FileResponse(path, media_type=media_type, headers={"X-Content-Type-Options": "nosniff"})


@router.get("/tasks", response_model=list[AITaskItem])
async def list_tasks(
    task_status: Literal["queued", "processing", "completed", "failed"] | None = Query(default=None, alias="status"),
    type: Literal["sms", "email", "receipt", "statement_page"] | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    stage: Literal["waiting", "reading", "booked", "review", "aside", "failed"] | None = None,
    batch: str | None = Query(default=None, max_length=80),
    cursor: str | None = Query(default=None, max_length=80, description="created_at,id of the last item of the previous page"),
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> list[dict]:
    after = None
    if cursor:
        try:
            when, ident = cursor.rsplit(",", 1)
            after = (datetime.fromisoformat(when), uuid.UUID(ident))
            if after[0].tzinfo is None:
                raise ValueError
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Bad cursor") from exc
    try:
        return await processing.list_items(session, current_user.id, task_status, type, limit, offset, stage, batch, after)
    except pipeline.BadBatch as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Bad batch") from exc


@router.get("/tasks/summary", response_model=PipelineSummary)
async def tasks_summary(
    batches: int = Query(default=pipeline.BATCH_LIMIT, ge=1, le=500, description="how many batches to list, running first"),
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    """Counts per pipeline stage, overall and per batch (one grouped query)."""
    return await pipeline.summary(session, current_user.id, batches)


@router.get("/tasks/{task_id}", response_model=AITaskItem)
async def get_task(
    task_id: uuid.UUID,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        return await processing.get_item(session, current_user.id, task_id)
    except service.AITaskNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/tasks/{task_id}/retry", response_model=AITaskItem)
async def retry_task(
    task_id: uuid.UUID,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        return await processing.retry_task(session, current_user.id, task_id)
    except service.AITaskNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except processing.NotRetryable as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except processing.RetryLimited as exc:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)) from exc


@router.post("/tasks/{task_id}/to-review", response_model=AITaskItem)
async def task_to_review(
    task_id: uuid.UUID,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        return await processing.send_to_review(session, current_user.id, task_id)
    except service.AITaskNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except processing.NotOverridable as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/tasks/{task_id}/find-payment", response_model=AITaskItem)
async def task_find_payment(
    task_id: uuid.UUID,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        return await processing.find_payment(session, current_user.id, task_id)
    except service.AITaskNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except processing.NotOverridable as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/tasks/{task_id}/reprocess", response_model=AITaskItem)
async def reprocess_task(
    task_id: uuid.UUID,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        return await processing.reprocess_task(session, current_user.id, task_id)
    except service.AITaskNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except processing.NotOverridable as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except processing.RetryLimited as exc:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)) from exc


@router.post("/tasks/{task_id}/not-statement", response_model=AITaskItem)
async def not_a_statement(
    task_id: uuid.UUID,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        return await processing.not_a_statement(session, current_user.id, task_id)
    except service.AITaskNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except processing.NotOverridable as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except processing.RetryLimited as exc:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)) from exc


@router.post("/tasks/{task_id}/undo-duplicate", response_model=AITaskItem)
async def undo_duplicate(
    task_id: uuid.UUID,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        return await processing.undo_duplicate(session, current_user.id, task_id)
    except service.AITaskNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except processing.NotOverridable as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/tasks/{task_id}/undo-transfer", response_model=AITaskItem)
async def undo_transfer(
    task_id: uuid.UUID,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        return await processing.undo_transfer(session, current_user.id, task_id)
    except service.AITaskNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except processing.NotOverridable as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.get("/status", response_model=AIStatusOut)
async def ai_status(
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    return await processing.get_status(session, current_user.id)
