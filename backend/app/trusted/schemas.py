import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict


class TrustedSenderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: str
    label: str
    clean_approvals: int
    trusted: bool
    trusted_at: datetime | None


class TrustedSendersOut(BaseModel):
    trust_after: int
    rule: str
    senders: list[TrustedSenderOut]
