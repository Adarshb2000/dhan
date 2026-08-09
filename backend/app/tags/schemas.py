"""Tag schemas — read-only in Phase 2 (NEXT_TASK.md §D)."""

import uuid

from pydantic import BaseModel, ConfigDict


class TagOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    color: str
