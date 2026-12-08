"""Admin user-management endpoints (admins only)."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import service
from app.admin.schemas import (
    AdminUserCreate,
    AdminUserOut,
    AdminUserPatch,
    DeleteUserRequest,
    ResetPasswordRequest,
)
from app.auth.service import DuplicateUser
from app.database import get_db
from app.dependencies import get_admin_user
from app.models import User

router = APIRouter(dependencies=[Depends(get_admin_user)])


def _out(user: User) -> AdminUserOut:
    return AdminUserOut(
        id=user.id,
        username=user.username,
        name=user.name,
        email=user.email,
        is_admin=user.is_admin,
        disabled=user.disabled_at is not None,
        must_change_password=user.must_change_password,
        created_at=user.created_at,
    )


def _not_found() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")


@router.get("", response_model=list[AdminUserOut])
@router.get("/", response_model=list[AdminUserOut], include_in_schema=False)
async def list_users(session: AsyncSession = Depends(get_db)) -> list[AdminUserOut]:
    return [_out(u) for u in await service.list_users(session)]


@router.post("", status_code=status.HTTP_201_CREATED, response_model=AdminUserOut)
@router.post("/", status_code=status.HTTP_201_CREATED, response_model=AdminUserOut, include_in_schema=False)
async def create_user(data: AdminUserCreate, session: AsyncSession = Depends(get_db)) -> AdminUserOut:
    try:
        return _out(await service.create_user(session, data))
    except DuplicateUser as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.patch("/{user_id}", response_model=AdminUserOut)
async def update_user(
    user_id: uuid.UUID,
    data: AdminUserPatch,
    admin: User = Depends(get_admin_user),
    session: AsyncSession = Depends(get_db),
) -> AdminUserOut:
    try:
        return _out(await service.update_user(session, admin, user_id, data))
    except service.UserNotFound as exc:
        raise _not_found() from exc
    except service.GuardError as exc:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/{user_id}/reset-password", response_model=AdminUserOut)
async def reset_password(
    user_id: uuid.UUID, data: ResetPasswordRequest, session: AsyncSession = Depends(get_db)
) -> AdminUserOut:
    try:
        return _out(await service.reset_password(session, user_id, data.password))
    except service.UserNotFound as exc:
        raise _not_found() from exc


@router.delete("/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_user(
    user_id: uuid.UUID,
    data: DeleteUserRequest,
    admin: User = Depends(get_admin_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    try:
        await service.delete_user(session, admin, user_id, data.confirm_username)
    except service.UserNotFound as exc:
        raise _not_found() from exc
    except service.ConfirmMismatch as exc:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except service.GuardError as exc:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)
