"""Passkey endpoints under /auth/passkeys. Thin layer: logic lives in passkeys.py."""

import base64
import binascii
import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import devices, passkeys, ratelimit, service
from app.auth.router import _token_out
from app.auth.schemas import (
    PasskeyLoginIn,
    PasskeyOut,
    PasskeyRegisterIn,
    PasskeyRegisterOptionsOut,
    PasskeyRenameIn,
    PasskeySignInOut,
    PasskeyTokenOut,
    PasswordIn,
    PasskeyWrapIn,
)
from app.config import settings
from app.database import get_db
from app.dependencies import get_active_user
from app.models import Passkey, User

router = APIRouter()


def _need_passkeys() -> None:
    if not settings.passkeys_enabled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Passkeys are not set up on this server")


def _ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _wait(ip: str, key: str) -> None:
    if ratelimit.should_limit(ip) and (wait := ratelimit.retry_after(ip, key)):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed attempts. Try again later.",
            headers={"Retry-After": str(wait)},
        )


def _check_password(request: Request, user: User, password: str) -> None:
    """The password is checked and rate-limited like a login, on the user's own counter."""
    ip = _ip(request)
    _wait(ip, user.username)
    if not service.verify_password(password, user.password_hash):
        if ratelimit.should_limit(ip):
            ratelimit.record_failure(ip, user.username)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Password is incorrect")
    ratelimit.reset(ip, user.username)


def _out(passkey: Passkey, user: User) -> PasskeyOut:
    return PasskeyOut(
        id=passkey.id, name=passkey.name, created_at=passkey.created_at, last_used_at=passkey.last_used_at,
        opens_inbox=passkeys.opens_inbox(passkey, user),
    )


def _bytes(value: str) -> bytes:
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Not valid base64") from exc


@router.get("", response_model=list[PasskeyOut])
async def list_passkeys(user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)) -> list[PasskeyOut]:
    return [_out(p, user) for p in await passkeys.list_for(session, user)]


@router.post("/register/options", response_model=PasskeyRegisterOptionsOut)
async def register_options(
    data: PasswordIn, request: Request, user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> PasskeyRegisterOptionsOut:
    _need_passkeys()
    _check_password(request, user, data.password)
    try:
        options, salt = await passkeys.registration_options(session, user)
    except passkeys.PasskeyError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return PasskeyRegisterOptionsOut(options=options, prf_salt=passkeys.b64(salt))


@router.post("/register/verify", response_model=PasskeyOut, status_code=status.HTTP_201_CREATED)
async def register_verify(
    data: PasskeyRegisterIn,
    request: Request,
    background: BackgroundTasks,
    user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> PasskeyOut:
    _need_passkeys()
    wrapped = _bytes(data.mail_key_wrapped) if data.mail_key_wrapped else None
    if (wrapped is None) != (data.mail_key_id is None):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Send the wrap and its key id together")
    try:
        passkey = await passkeys.register(
            session, user, data.credential, name=data.name, user_agent=request.headers.get("user-agent"),
            mail_key_id=data.mail_key_id, mail_key_wrapped=wrapped,
        )
    except passkeys.PasskeyError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if settings.email_enabled and user.email:
        background.add_task(passkeys.send_added_email, user.email, user.name, passkey.name)
    return _out(passkey, user)


# Every call of an unauthenticated visitor stores a row, so each IP gets a ceiling. High enough for a login page that
# asks on every load (autofill) and for retries; a failed sign-in has its own, lower limit.
OPTIONS_PER_WINDOW = 120
OPTIONS_WINDOW_SECONDS = 15 * 60


@router.post("/login/options")
async def login_options(request: Request, session: AsyncSession = Depends(get_db)) -> dict:
    _need_passkeys()
    ip = _ip(request)
    if ratelimit.should_limit(ip) and ratelimit.too_many_calls(ip, "passkey:options", OPTIONS_PER_WINDOW, OPTIONS_WINDOW_SECONDS):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many requests. Try again later.",
            headers={"Retry-After": str(OPTIONS_WINDOW_SECONDS)},
        )
    try:
        return await passkeys.login_options(session)
    except passkeys.TooManyWaiting as exc:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)) from exc


@router.post("/login/verify", response_model=PasskeyTokenOut)
async def login_verify(
    data: PasskeyLoginIn, request: Request, background: BackgroundTasks, session: AsyncSession = Depends(get_db)
) -> PasskeyTokenOut:
    _need_passkeys()
    ip = _ip(request)
    key = "passkey:login"  # holds ":", which no username does: never touches a login's counter
    _wait(ip, key)
    try:
        user, passkey = await passkeys.login(session, data.credential)
    except passkeys.SignInFailed as exc:
        if ratelimit.should_limit(ip):
            ratelimit.record_failure(ip, key)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    ratelimit.reset(ip, key)
    opens = passkeys.opens_inbox(passkey, user)
    out = _token_out(user)
    alert = await devices.record(session, user, data.device_id, request.headers.get("user-agent"))
    if alert is not None:
        background.add_task(devices.send_alert, alert)
    return PasskeyTokenOut(
        **out.model_dump(),
        passkey=PasskeySignInOut(
            id=passkey.id,
            prf_salt=passkeys.b64(passkey.prf_salt),
            mail_key_id=str(passkey.mail_key_id) if opens else None,
            mail_key_wrapped=passkeys.b64(passkey.mail_key_wrapped) if opens else None,
        ),
    )


async def _own(session: AsyncSession, user: User, passkey_id: uuid.UUID) -> Passkey:
    passkey = await passkeys.get_own(session, user, passkey_id)
    if passkey is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Passkey not found")
    return passkey


@router.patch("/{passkey_id}", response_model=PasskeyOut)
async def rename_passkey(
    passkey_id: uuid.UUID, data: PasskeyRenameIn, user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> PasskeyOut:
    passkey = await _own(session, user, passkey_id)
    if not data.name.strip():
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Name cannot be empty")
    return _out(await passkeys.rename(session, passkey, data.name), user)


@router.put("/{passkey_id}/wrap", response_model=PasskeyOut)
async def set_wrap(
    passkey_id: uuid.UUID, data: PasskeyWrapIn, user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> PasskeyOut:
    """The browser re-wraps the mail key for this passkey after the user unlocked the Inbox with the password."""
    passkey = await _own(session, user, passkey_id)
    if not await passkeys.set_wrap(session, user, passkey, data.mail_key_id, _bytes(data.mail_key_wrapped)):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="That is not your current mail key")
    return _out(passkey, user)


@router.delete("/{passkey_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_passkey(
    passkey_id: uuid.UUID,
    data: PasswordIn,
    request: Request,
    user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> None:
    _check_password(request, user, data.password)
    await passkeys.remove(session, await _own(session, user, passkey_id))
