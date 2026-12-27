"""Admin user-management schemas."""

import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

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
    """Either a temporary password, or ``send_email`` (an emailed set-password link; no password is given)."""

    password: str | None = Field(default=None, min_length=8, max_length=128)
    send_email: bool = False

    @model_validator(mode="after")
    def _one_way(self) -> "ResetPasswordRequest":
        if self.send_email == (self.password is not None):
            raise ValueError("Give either a password or send_email")
        return self


class PendingLinkOut(BaseModel):
    """An emailed set-password link that has not been used or expired."""

    user_id: uuid.UUID
    purpose: Literal["welcome", "reset"]
    link_until: datetime


class SendLinkRequest(BaseModel):
    """``purpose`` is kept from the user's pending link when there is one; otherwise it defaults to a reset."""

    purpose: Literal["welcome", "reset"] | None = None


class EmailOutcome(BaseModel):
    """What happened to the email, when one was asked for. ``link`` is set only when sending failed."""

    emailed: bool = False
    email_error: str | None = None
    link: str | None = None
    link_until: datetime | None = None


class SendLinkOut(EmailOutcome):
    user_id: uuid.UUID
    username: str
    name: str
    email: str | None
    purpose: Literal["welcome", "reset"]


class ResetUserOut(AdminUserOut, EmailOutcome):
    pass


class DeleteUserRequest(BaseModel):
    confirm_username: str


class AccessRequestOut(BaseModel):
    id: uuid.UUID
    kind: Literal["access", "password_reset"]
    email: str | None  # access: as typed
    name: str | None
    message: str | None
    identifier: str | None  # password_reset: what was typed
    username: str | None  # password_reset: the matched account
    can_email: bool  # an email link can be sent: email is on and the account (or the typed address) has an address
    created_at: datetime


class HandledRequestOut(EmailOutcome):
    """What the admin sends to the person. ``password`` is returned this once and stored only as a hash; it is None when
    a link was emailed instead."""

    user_id: uuid.UUID
    username: str
    name: str
    email: str | None  # the address stored on the account, never one typed in a reset request
    password: str | None = None
    purpose: Literal["welcome", "reset"]
