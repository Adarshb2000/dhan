"""Tag endpoints — read-only in Phase 2 (NEXT_TASK.md §D)."""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.models import User
from app.tags import service
from app.tags.schemas import TagOut

router = APIRouter()


@router.get("", response_model=list[TagOut])
async def list_tags(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> list[TagOut]:
    tags = await service.list_tags(session, current_user.id)
    return [TagOut.model_validate(tag) for tag in tags]
