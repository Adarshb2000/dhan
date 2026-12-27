"""Admin user-management endpoints (admins only)."""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from pydantic import BaseModel
from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import requests, service
from app.admin.schemas import (
    AccessRequestOut,
    AdminUserCreate,
    AdminUserOut,
    AdminUserPatch,
    DeleteUserRequest,
    EmailOutcome,
    HandledRequestOut,
    PendingLinkOut,
    ResetPasswordRequest,
    ResetUserOut,
    SendLinkOut,
    SendLinkRequest,
)
from app.auth import links
from app.auth.service import DuplicateUser
from app.config import settings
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


@router.get("/links", response_model=list[PendingLinkOut])
async def list_links(session: AsyncSession = Depends(get_db)) -> list[PendingLinkOut]:
    """Users with an emailed set-password link that still works."""
    return [
        PendingLinkOut(user_id=uid, purpose=purpose, link_until=until)
        for uid, (until, purpose) in (await links.pending(session)).items()
    ]


@router.post("", status_code=status.HTTP_201_CREATED, response_model=AdminUserOut)
@router.post("/", status_code=status.HTTP_201_CREATED, response_model=AdminUserOut, include_in_schema=False)
async def create_user(data: AdminUserCreate, session: AsyncSession = Depends(get_db)) -> AdminUserOut:
    try:
        return _out(await service.create_user(session, data))
    except DuplicateUser as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.get("/requests", response_model=list[AccessRequestOut])
async def list_requests(session: AsyncSession = Depends(get_db)) -> list[AccessRequestOut]:
    return [
        AccessRequestOut(
            id=req.id,
            kind=req.kind,
            email=req.email,
            name=req.name,
            message=req.message,
            identifier=req.identifier,
            username=username,
            can_email=settings.email_enabled and bool(req.email if req.kind == "access" else account_email),
            created_at=req.created_at,
        )
        for req, username, account_email in await requests.list_pending(session)
    ]


@asynccontextmanager
async def _request_errors(session: AsyncSession) -> AsyncIterator[None]:
    """On a refusal, roll back: the request stays pending."""
    try:
        yield
    except requests.RequestNotFound as exc:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Request not found") from exc
    except (requests.RequestConflict, DuplicateUser) as exc:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


class HandleRequestIn(BaseModel):
    """Body of create-account and reset-password on a request. No body means a temporary password, as before."""

    send_email: bool = False


def _need_email_on(send_email: bool) -> None:
    if send_email and not settings.email_enabled:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email is not set up on this server")


def _outcome(sent: links.Sent | None) -> dict:
    if sent is None:
        return {}
    return {"emailed": sent.emailed, "email_error": sent.reason, "link": sent.link, "link_until": sent.expires_at}


async def _handled_out(
    session: AsyncSession, admin: User, user: User, password: str | None, purpose: str, response: Response
) -> HandledRequestOut:
    """Email the link when no password is shown. Done after the account is saved: a failed email rolls nothing back."""
    response.headers["Cache-Control"] = "no-store"
    sent = None
    if password is None:
        sent = await links.send_new(session, user, purpose, admin)
    return HandledRequestOut(
        user_id=user.id,
        username=user.username,
        name=user.name,
        email=user.email,
        password=password,
        purpose=purpose,
        **_outcome(sent),
    )


@router.post("/requests/{request_id}/create-account", response_model=HandledRequestOut)
async def create_requested_account(
    request_id: uuid.UUID,
    response: Response,
    data: HandleRequestIn | None = None,
    admin: User = Depends(get_admin_user),
    session: AsyncSession = Depends(get_db),
) -> HandledRequestOut:
    send_email = bool(data and data.send_email)
    _need_email_on(send_email)
    async with _request_errors(session):
        user, password = await requests.create_account(session, admin, request_id, send_email=send_email)
    return await _handled_out(session, admin, user, password, "welcome", response)


@router.post("/requests/{request_id}/reset-password", response_model=HandledRequestOut)
async def reset_requested_password(
    request_id: uuid.UUID,
    response: Response,
    data: HandleRequestIn | None = None,
    admin: User = Depends(get_admin_user),
    session: AsyncSession = Depends(get_db),
) -> HandledRequestOut:
    send_email = bool(data and data.send_email)
    _need_email_on(send_email)
    async with _request_errors(session):
        user, password = await requests.reset_password(session, admin, request_id, send_email=send_email)
    return await _handled_out(session, admin, user, password, "reset", response)


@router.post("/requests/{request_id}/dismiss", status_code=status.HTTP_204_NO_CONTENT)
async def dismiss_request(
    request_id: uuid.UUID,
    admin: User = Depends(get_admin_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    async with _request_errors(session):
        await requests.dismiss(session, admin, request_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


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


@router.post("/{user_id}/reset-password", response_model=ResetUserOut)
async def reset_password(
    user_id: uuid.UUID,
    data: ResetPasswordRequest,
    response: Response,
    admin: User = Depends(get_admin_user),
    session: AsyncSession = Depends(get_db),
) -> ResetUserOut:
    response.headers["Cache-Control"] = "no-store"
    _need_email_on(data.send_email)
    try:
        if data.send_email:
            target = await session.get(User, user_id)
            if target is None:
                raise service.UserNotFound()
            if not target.email:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This account has no email address")
            password = requests._temporary_password()
        else:
            password = data.password
        user = await service.reset_password(session, user_id, password)
    except service.UserNotFound as exc:
        raise _not_found() from exc
    sent = await links.send_new(session, user, "reset", admin) if data.send_email else None
    return ResetUserOut(**{**_out(user).model_dump(), **_outcome(sent)})


@router.post("/{user_id}/password-link", response_model=SendLinkOut)
async def send_password_link(
    user_id: uuid.UUID,
    data: SendLinkRequest,
    response: Response,
    admin: User = Depends(get_admin_user),
    session: AsyncSession = Depends(get_db),
) -> SendLinkOut:
    response.headers["Cache-Control"] = "no-store"
    """Email a new set-password link (it cancels the earlier one). Used for Send again and Try again."""
    _need_email_on(True)
    user = await session.get(User, user_id)
    if user is None:
        raise _not_found()
    if not user.email:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This account has no email address")
    if user.disabled_at is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This account is disabled")
    purpose = data.purpose or (await links.pending(session)).get(user.id, (None, "reset"))[1]
    sent = await links.send_new(session, user, purpose, admin)
    return SendLinkOut(
        user_id=user.id, username=user.username, name=user.name, email=user.email, purpose=purpose, **_outcome(sent)
    )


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
