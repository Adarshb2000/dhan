"""Review-queue endpoints. Thin layer — logic lives in service.py."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_active_user
from app.models import User
from app.review import duplicates as duplicates_service
from app.review import service
from app.review import transfers as transfers_service
from app.review.schemas import ActionResult, AssignMany, AssignManyResult, MergeMany, MergeManyResult, BulkItems, DismissManyResult, UndismissManyResult, ApproveAllResult, ApproveModelReads, AutoAddedItem, AutoMergedItem, ModelReadGroups, ModelReads, EvidenceOut, CreateFromTask, PairInfo, PickCard, RecheckResult, ReviewCount, ReviewItem, SamePurchase
from app.transactions.schemas import TransactionUpdate

router = APIRouter()


async def _run(coro):
    try:
        return await coro
    except service.ReviewNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except service.ReviewConflict as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except service.ReviewInvalid as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.get("/pending", response_model=list[ReviewItem])
async def pending(current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await service.list_pending(session, current_user.id)


@router.get("/count", response_model=ReviewCount)
async def count(current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return ReviewCount(pending=await service.count_pending(session, current_user.id))


@router.post("/recheck", response_model=RecheckResult)
async def recheck(current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    """"Check Review again": every waiting item that found no account is matched again from its stored fields."""
    from app.ai.processing import recheck_review  # noqa: PLC0415 - processing imports review.service

    return RecheckResult(matched=await recheck_review(session, current_user.id))


@router.get("/model-reads", response_model=ModelReads)
async def model_reads(current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    ids = await service.model_read_ids(session, current_user.id)
    return ModelReads(count=len(ids), ids=ids)


@router.get("/model-reads/groups", response_model=ModelReadGroups)
async def model_read_groups(current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await service.model_read_groups(session, current_user.id)


@router.post("/model-reads/approve", response_model=ApproveAllResult)
async def approve_model_reads(
    data: ApproveModelReads, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
):
    return ApproveAllResult(approved=await _run(service.approve_model_reads(session, current_user.id, set(data.ids), data.group)))


@router.get("/auto-added", response_model=list[AutoAddedItem])
async def auto_added(
    days: int = Query(default=30, ge=1, le=365),
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
):
    return await service.list_auto_added(session, current_user.id, days)


@router.post("/auto-added/{tx_id}/undo", response_model=ActionResult)
async def undo_auto_added(tx_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.undo_auto_added(session, current_user.id, tx_id))


@router.get("/auto-merged", response_model=list[AutoMergedItem])
async def auto_merged(
    days: int = Query(default=30, ge=1, le=365),
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
):
    return await service.list_auto_merged(session, current_user.id, days)


@router.post("/transactions/{tx_id}/approve", response_model=ActionResult)
async def approve(tx_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.approve_transaction(session, current_user.id, tx_id))


@router.post("/transactions/{tx_id}/discard", response_model=ActionResult)
async def discard(tx_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.discard_transaction(session, current_user.id, tx_id))


@router.post("/transactions/{tx_id}/edit", response_model=ActionResult)
async def edit(
    tx_id: uuid.UUID,
    data: TransactionUpdate,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
):
    return await _run(service.edit_transaction(session, current_user, tx_id, data))


@router.post("/tasks/{task_id}/merge", response_model=ActionResult)
async def merge(task_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.merge_task(session, current_user.id, task_id))


@router.post("/tasks/{task_id}/unmerge", response_model=ActionResult)
async def unmerge(task_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.unmerge_task(session, current_user.id, task_id))


@router.post("/tasks/{task_id}/dismiss", response_model=ActionResult)
async def dismiss(task_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.dismiss_task(session, current_user.id, task_id))


@router.post("/tasks/{task_id}/same-purchase", status_code=status.HTTP_204_NO_CONTENT)
async def same_purchase(
    task_id: uuid.UUID, data: SamePurchase, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
):
    """The owner says the documents a card lists are one purchase (Phase 22.27)."""
    await _run(service.same_purchase(session, current_user.id, task_id, data.task_ids))


@router.post("/tasks/{task_id}/separate", status_code=status.HTTP_204_NO_CONTENT)
async def separate(task_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    """Take one document out of its group: it is its own purchase."""
    await _run(service.separate(session, current_user.id, task_id))


@router.post("/dismiss-many", response_model=DismissManyResult)
async def dismiss_many(data: BulkItems, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.dismiss_many(session, current_user.id, data.items))


@router.post("/assign-many", response_model=AssignManyResult)
async def assign_many(data: AssignMany, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.assign_many(session, current_user, data))


@router.post("/merge-many", response_model=MergeManyResult)
async def merge_many(data: MergeMany, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.merge_many(session, current_user.id, data))


@router.post("/undismiss-many", response_model=UndismissManyResult)
async def undismiss_many(data: BulkItems, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(service.undismiss_many(session, current_user.id, data.items))


@router.post("/tasks/{task_id}/create", response_model=ActionResult, status_code=status.HTTP_201_CREATED)
async def create(
    task_id: uuid.UUID,
    data: CreateFromTask,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
):
    return await _run(service.create_from_task(session, current_user, task_id, data))


@router.get("/duplicates/evidence/{tx_id}", response_model=list[EvidenceOut])
async def transaction_evidence(tx_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await duplicates_service.list_evidence(session, current_user.id, tx_id)


@router.post("/duplicates/{tx_id}/same", response_model=ActionResult)
async def duplicate_same(tx_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(duplicates_service.same(session, current_user.id, tx_id))


@router.post("/duplicates/{tx_id}/different", response_model=ActionResult)
async def duplicate_different(tx_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(duplicates_service.different(session, current_user.id, tx_id))


@router.post("/duplicates/{tx_id}/not-a-purchase", response_model=ActionResult)
async def duplicate_not_a_purchase(tx_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(duplicates_service.not_a_purchase(session, current_user.id, tx_id))


@router.post("/duplicates/{evidence_id}/undo", response_model=ActionResult)
async def duplicate_undo(evidence_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(duplicates_service.undo(session, current_user.id, evidence_id))


@router.get("/transfers/{tx_id}", response_model=PairInfo | None)
async def transfer_info(tx_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await transfers_service.pair_info(session, current_user.id, tx_id)


@router.post("/transfers/{tx_id}/pair", response_model=ActionResult)
async def transfer_pair(tx_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(transfers_service.accept(session, current_user.id, tx_id))


@router.post("/transfers/{tx_id}/not-a-transfer", response_model=ActionResult)
async def transfer_decline(tx_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(transfers_service.decline(session, current_user.id, tx_id))


@router.post("/transfers/{tx_id}/to-card", response_model=ActionResult)
async def transfer_to_card(
    tx_id: uuid.UUID, data: PickCard, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
):
    return await _run(transfers_service.pick_card(session, current_user.id, tx_id, data.card_account_id))


@router.post("/transfers/{tx_id}/undo", response_model=ActionResult)
async def transfer_undo(tx_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    return await _run(transfers_service.undo(session, current_user.id, tx_id))
