"""Tag endpoints (NEXT_TASK.md §D). GET is Phase 2 read-only and untouched;
POST/PUT/DELETE are Phase 3."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, status as http_status
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.models import User
from app.tags import service
from app.tags.schemas import TagCreate, TagOut, TagUpdate

router = APIRouter()


@router.get("", response_model=list[TagOut])
async def list_tags(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> list[TagOut]:
    tags = await service.list_tags(session, current_user.id)
    return [TagOut.model_validate(tag) for tag in tags]


@router.post("", status_code=http_status.HTTP_201_CREATED, response_model=TagOut)
async def create_tag(
    data: TagCreate,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> TagOut:
    try:
        tag = await service.create_tag(session, current_user.id, data)
    except service.TagConflict as exc:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return TagOut.model_validate(tag)


@router.put("/{tag_id}", response_model=TagOut)
async def update_tag(
    tag_id: uuid.UUID,
    data: TagUpdate,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> TagOut:
    try:
        tag = await service.update_tag(session, current_user.id, tag_id, data)
    except service.TagNotFound as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except service.TagConflict as exc:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return TagOut.model_validate(tag)


@router.delete("/{tag_id}", status_code=http_status.HTTP_204_NO_CONTENT)
async def delete_tag(
    tag_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> None:
    try:
        await service.delete_tag(session, current_user.id, tag_id)
    except service.TagNotFound as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
