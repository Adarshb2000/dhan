"""Category endpoints — read-only in Phase 2 (NEXT_TASK.md §D)."""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.categories import service
from app.categories.schemas import CategoryOut
from app.database import get_db
from app.dependencies import get_current_user
from app.models import User

router = APIRouter()


@router.get("", response_model=list[CategoryOut])
async def list_categories(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> list[CategoryOut]:
    categories = await service.list_categories(session, current_user.id)
    return [CategoryOut.model_validate(category) for category in categories]
