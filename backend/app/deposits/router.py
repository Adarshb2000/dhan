"""Fixed deposit endpoints. Thin layer: logic lives in service.py. Phase 19.2."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_active_user
from app.deposits import schemas, service
from app.models import User

router = APIRouter()


async def _run(coro):
    try:
        return await coro
    except service.DepositNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except service.DepositConflict as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except service.DepositInvalid as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.get("/{fd_id}", response_model=schemas.DepositOut)
async def get_deposit(fd_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.get_out(session, current_user.id, fd_id))


@router.post("/{fd_id}/confirm", response_model=schemas.DepositOut)
async def confirm(fd_id: uuid.UUID, data: schemas.ConfirmIn, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.confirm(session, current_user.id, fd_id, data))


@router.post("/{fd_id}/fund", response_model=schemas.DepositOut)
async def fund(fd_id: uuid.UUID, data: schemas.FundIn, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.fund(session, current_user.id, fd_id, data))


@router.post("/{fd_id}/find-debit", response_model=schemas.FindDebitOut)
async def find_debit(fd_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.find_debit(session, current_user.id, fd_id))


@router.post("/{fd_id}/dismiss", status_code=status.HTTP_204_NO_CONTENT)
async def dismiss(fd_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    await _run(service.dismiss(session, current_user.id, fd_id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{fd_id}/closure", response_model=schemas.DepositOut)
async def closure(fd_id: uuid.UUID, data: schemas.ClosureIn, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.closure(session, current_user.id, fd_id, data.accept))


@router.post("/{fd_id}/renew", response_model=schemas.DepositOut)
async def renew(fd_id: uuid.UUID, data: schemas.RenewIn, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.renew(session, current_user.id, fd_id, data))


@router.post("/{fd_id}/apply-renewal", response_model=schemas.DepositOut)
async def apply_renewal(fd_id: uuid.UUID, data: schemas.ApplyRenewalIn, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.apply_renewal(session, current_user.id, fd_id, data.target_id))


@router.post("/{fd_id}/undo-renew", response_model=schemas.DepositOut)
async def undo_renew(fd_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.undo_renew(session, current_user.id, fd_id))


@router.post("/{fd_id}/reopen", response_model=schemas.DepositOut)
async def reopen(fd_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.reopen(session, current_user.id, fd_id))


@router.post("/{fd_id}/close", response_model=schemas.DepositOut)
async def close(fd_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.close(session, current_user.id, fd_id))


@router.post("/tasks/{task_id}/restore-expense", response_model=schemas.RestoreOut)
async def restore_expense(task_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.restore_expense(session, current_user.id, task_id))
