"""Category endpoints (NEXT_TASK.md §B). Thin layer — logic lives in service.py.

The flat GET "" is Phase 2 read-only and keeps its exact key set; the
tree / CRUD / reparent / delete endpoints below are Phase 3.
"""

import uuid
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, status as http_status
from sqlalchemy.ext.asyncio import AsyncSession

from app.categories import service
from app.categories.schemas import (
    AggregatedCategoryNodeOut,
    CategoryCreate,
    CategoryMove,
    CategoryNodeOut,
    CategoryOut,
    CategoryUpdate,
)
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


@router.get("/tree", response_model=list[CategoryNodeOut])
async def get_category_tree(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> list[dict]:
    categories = await service.list_categories(session, current_user.id)
    return service.build_tree(categories)


@router.get("/tree/aggregated", response_model=list[AggregatedCategoryNodeOut])
async def get_aggregated_tree(
    from_: date | None = Query(default=None, alias="from"),
    to: date | None = Query(default=None),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> list[dict]:
    """Nested tree with net spend rolled up per node.

    One aggregation query for the whole tree; parent figures are a pure
    Python rollup over descendant leaves (NEXT_TASK.md §10, Invariant 2).
    """
    try:
        service.check_date_bounds(from_, to)
    except service.CategoryValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    categories = await service.list_categories(session, current_user.id)
    totals = await service.aggregate_net_by_category(session, current_user.id, from_, to)
    return service.aggregate_tree(categories, totals)


@router.post("", status_code=http_status.HTTP_201_CREATED, response_model=CategoryNodeOut)
async def create_category(
    data: CategoryCreate,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        category = await service.create_category(session, current_user.id, data)
    except service.CategoryNotFound as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except service.CategoryConflict as exc:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except service.CategoryValidationError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    return service.category_node(category)


@router.put("/{category_id}", response_model=CategoryNodeOut)
async def update_category(
    category_id: uuid.UUID,
    data: CategoryUpdate,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        category = await service.update_category(session, current_user.id, category_id, data)
    except service.CategoryNotFound as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except service.CategoryValidationError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    return service.category_node(category)


@router.post("/{category_id}/move", response_model=CategoryNodeOut)
async def move_category(
    category_id: uuid.UUID,
    data: CategoryMove,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        category = await service.move_category(session, current_user.id, category_id, data)
    except service.CategoryNotFound as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except service.CategoryConflict as exc:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except service.CategoryValidationError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    return service.category_node(category)


@router.delete("/{category_id}", status_code=http_status.HTTP_204_NO_CONTENT)
async def delete_category(
    category_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> None:
    try:
        await service.delete_category(session, current_user.id, category_id)
    except service.CategoryNotFound as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except service.CategoryConflict as exc:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from exc
