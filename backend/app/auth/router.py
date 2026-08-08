"""Auth endpoints. Thin layer — logic lives in service.py."""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import service
from app.auth.schemas import LoginRequest, RegisterRequest, TokenOut, UserOut
from app.database import get_db
from app.dependencies import get_current_user
from app.models import User

router = APIRouter()


@router.post("/register", status_code=status.HTTP_201_CREATED, response_model=TokenOut)
async def register(data: RegisterRequest, session: AsyncSession = Depends(get_db)) -> TokenOut:
    try:
        user = await service.register_user(session, data)
    except service.AuthError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    token = service.create_access_token(user.id)
    return TokenOut(access_token=token, user=UserOut.model_validate(user))


@router.post("/login", response_model=TokenOut)
async def login(data: LoginRequest, session: AsyncSession = Depends(get_db)) -> TokenOut:
    try:
        user = await service.authenticate_user(session, data)
    except service.AuthError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)
        ) from exc
    token = service.create_access_token(user.id)
    return TokenOut(access_token=token, user=UserOut.model_validate(user))


@router.get("/me", response_model=UserOut)
async def me(current_user: User = Depends(get_current_user)) -> UserOut:
    return UserOut.model_validate(current_user)
