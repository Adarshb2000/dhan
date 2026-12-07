"""Review-queue endpoints. Thin layer — logic lives in service.py."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.models import User
from app.review import service
from app.review.schemas import ActionResult, AutoMergedItem, CreateFromTask, ReviewCount, ReviewItem
from app.transactions.schemas import TransactionUpdate

router = APIRouter()


async def _run(coro):
    try:
        return await coro
    except service.ReviewNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except service.ReviewConflict as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except service.ReviewInvalid as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.get("/pending", response_model=list[ReviewItem])
async def pending(current_user: User = Depends(get_current_user), session: AsyncSession = Depends(get_db)):
    return await service.list_pending(session, current_user.id)


@router.get("/count", response_model=ReviewCount)
async def count(current_user: User = Depends(get_current_user), session: AsyncSession = Depends(get_db)):
    return ReviewCount(pending=await service.count_pending(session, current_user.id))


@router.get("/auto-merged", response_model=list[AutoMergedItem])
async def auto_merged(
    days: int = Query(default=30, ge=1, le=365),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    return await service.list_auto_merged(session, current_user.id, days)


@router.post("/transactions/{tx_id}/approve", response_model=ActionResult)
async def approve(tx_id: uuid.UUID, current_user: User = Depends(get_current_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.approve_transaction(session, current_user.id, tx_id))


@router.post("/transactions/{tx_id}/discard", response_model=ActionResult)
async def discard(tx_id: uuid.UUID, current_user: User = Depends(get_current_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.discard_transaction(session, current_user.id, tx_id))


@router.post("/transactions/{tx_id}/edit", response_model=ActionResult)
async def edit(
    tx_id: uuid.UUID,
    data: TransactionUpdate,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    return await _run(service.edit_transaction(session, current_user, tx_id, data))


@router.post("/tasks/{task_id}/merge", response_model=ActionResult)
async def merge(task_id: uuid.UUID, current_user: User = Depends(get_current_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.merge_task(session, current_user.id, task_id))


@router.post("/tasks/{task_id}/unmerge", response_model=ActionResult)
async def unmerge(task_id: uuid.UUID, current_user: User = Depends(get_current_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.unmerge_task(session, current_user.id, task_id))


@router.post("/tasks/{task_id}/dismiss", response_model=ActionResult)
async def dismiss(task_id: uuid.UUID, current_user: User = Depends(get_current_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.dismiss_task(session, current_user.id, task_id))


@router.post("/tasks/{task_id}/create", response_model=ActionResult, status_code=status.HTTP_201_CREATED)
async def create(
    task_id: uuid.UUID,
    data: CreateFromTask,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    return await _run(service.create_from_task(session, current_user, task_id, data))
