"""Admin user-management schemas."""

import uuid
from datetime import date, datetime

from pydantic import BaseModel, EmailStr, Field, field_validator

from app.auth.usernames import normalize_username


class AdminUserOut(BaseModel):
    id: uuid.UUID
    username: str
    name: str
    email: EmailStr | None
    is_admin: bool
    disabled: bool
    must_change_password: bool
    created_at: datetime


class AdminUserCreate(BaseModel):
    username: str
    name: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=8, max_length=128)
    email: EmailStr | None = None
    is_admin: bool = False
    default_currency: str = Field(default="INR", min_length=3, max_length=3, pattern="^[A-Za-z]{3}$")
    date_of_birth: date | None = None

    @field_validator("username")
    @classmethod
    def _username(cls, value: str) -> str:
        return normalize_username(value)


class AdminUserPatch(BaseModel):
    is_admin: bool | None = None
    disabled: bool | None = None
    name: str | None = Field(default=None, min_length=1, max_length=100)

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value: str | None) -> str | None:
        if value is not None:
            value = value.strip()
            if not value:
                raise ValueError("name must not be blank")
        return value


class ResetPasswordRequest(BaseModel):
    password: str = Field(min_length=8, max_length=128)


class DeleteUserRequest(BaseModel):
    confirm_username: str
