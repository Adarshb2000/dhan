"""Auth endpoints. Thin layer — logic lives in service.py."""

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import ratelimit, reset, service
from app.auth.schemas import (
    AuthConfig,
    ChangeCredentialsRequest,
    LoginRequest,
    ProfileUpdate,
    RegisterRequest,
    ResetDataOut,
    ResetDataRequest,
    MailKeyOut,
    TokenOut,
    UserOut,
)
from app.config import settings
from app.database import get_db
from app.mail import keys as mail_keys
from app.mail.service import mail_enabled
from app.dependencies import get_active_user, get_current_user
from app.models import User

router = APIRouter()


def _token_out(user: User) -> TokenOut:
    wrapped = mail_keys.wrapped_form(user)
    return TokenOut(
        access_token=service.create_access_token(user),
        user=UserOut.model_validate(user),
        mail_key=MailKeyOut(**wrapped) if wrapped else None,
    )


@router.get("/config", response_model=AuthConfig)
async def auth_config() -> AuthConfig:
    return AuthConfig(allow_signup=settings.allow_signup, mail_enabled=mail_enabled())


@router.post("/register", status_code=status.HTTP_201_CREATED, response_model=TokenOut)
async def register(data: RegisterRequest, session: AsyncSession = Depends(get_db)) -> TokenOut:
    if not settings.allow_signup:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sign-up is disabled")
    try:
        user = await service.register_user(session, data)
    except service.AuthError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return _token_out(user)


@router.post("/login", response_model=TokenOut)
async def login(data: LoginRequest, request: Request, session: AsyncSession = Depends(get_db)) -> TokenOut:
    ip = request.client.host if request.client else "unknown"
    limited = ratelimit.should_limit(ip)
    wait = ratelimit.retry_after(ip, data.username) if limited else 0
    if wait:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed attempts. Try again later.",
            headers={"Retry-After": str(wait)},
        )
    try:
        user = await service.authenticate_user(session, data)
    except service.AuthError as exc:
        if limited:
            ratelimit.record_failure(ip, data.username)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    ratelimit.reset(ip, data.username)
    return _token_out(user)


# GET /me stays reachable while a password change is pending: the client needs it
# to learn that. Everything else here (and in every other router) needs get_active_user.
@router.get("/me", response_model=UserOut)
async def me(current_user: User = Depends(get_current_user)) -> UserOut:
    return UserOut.model_validate(current_user)


@router.patch("/me", response_model=UserOut)
async def update_me(
    data: ProfileUpdate,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> UserOut:
    try:
        user = await service.update_profile(session, current_user, data)
    except service.ProfileValidationError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    return UserOut.model_validate(user)


@router.post("/me/setup-complete", response_model=UserOut)
async def setup_complete(
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> UserOut:
    if current_user.setup_completed_at is None:
        current_user.setup_completed_at = datetime.now(timezone.utc)
        await session.commit()
        await session.refresh(current_user)
    return UserOut.model_validate(current_user)


@router.post("/change-credentials", response_model=TokenOut)
async def change_credentials(
    data: ChangeCredentialsRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> TokenOut:
    try:
        user = await service.change_credentials(
            session, current_user, data.current_password, data.new_password, data.new_username
        )
    except service.WrongPassword as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except service.DuplicateUser as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except service.CredentialsError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    return _token_out(user)


@router.post("/reset-data", response_model=ResetDataOut)
async def reset_data(
    data: ResetDataRequest,
    request: Request,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> ResetDataOut:
    """Clear this user's data (not the account). The password is checked and rate-limited like a login."""
    ip = request.client.host if request.client else "unknown"
    limited = ratelimit.should_limit(ip)
    wait = ratelimit.retry_after(ip, current_user.username) if limited else 0
    if wait:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed attempts. Try again later.",
            headers={"Retry-After": str(wait)},
        )
    if not service.verify_password(data.password, current_user.password_hash):
        if limited:
            ratelimit.record_failure(ip, current_user.username)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Password is incorrect")
    ratelimit.reset(ip, current_user.username)
    return ResetDataOut(deleted=await reset.reset_data(session, current_user))
