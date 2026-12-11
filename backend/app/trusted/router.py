import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_active_user
from app.models import User
from app.trusted import service
from app.trusted.schemas import TrustedSenderOut, TrustedSendersOut

router = APIRouter()


@router.get("", response_model=TrustedSendersOut)
async def list_trusted(current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    rows = await service.list_senders(session, current_user.id)
    return TrustedSendersOut(
        trust_after=service.TRUST_AFTER, rule=service.RULE_TEXT, senders=[TrustedSenderOut.model_validate(r) for r in rows]
    )


@router.post("/{sender_id}/stop", response_model=TrustedSenderOut)
async def stop(sender_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)):
    row = await service.stop_trusting(session, current_user.id, sender_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sender not found")
    return TrustedSenderOut.model_validate(row)
