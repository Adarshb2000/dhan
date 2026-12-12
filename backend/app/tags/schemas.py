"""Tag schemas (NEXT_TASK.md §D15-D16). `TagOut` is unchanged from Phase 2."""

import uuid

from pydantic import BaseModel, ConfigDict, Field

from app.icons import Icon


class TagOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    color: str
    icon: str | None = None


class TagCreate(BaseModel):
    name: str = Field(min_length=1, max_length=50)
    color: str = Field(pattern=r"^#[0-9A-Fa-f]{6}$")
    icon: Icon = None


class TagUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=50)
    color: str | None = Field(default=None, pattern=r"^#[0-9A-Fa-f]{6}$")
    icon: Icon = None
