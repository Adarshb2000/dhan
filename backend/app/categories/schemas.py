"""Category schemas — read-only in Phase 2 (NEXT_TASK.md §D).

Exactly these fields, no extras: the flat tree is serialized with the
materialized path only (tests assert the exact key set).
"""

import uuid

from pydantic import BaseModel, ConfigDict


class CategoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    parent_id: uuid.UUID | None
    path: str
    level: int
    sort_order: int
    is_leaf: bool
