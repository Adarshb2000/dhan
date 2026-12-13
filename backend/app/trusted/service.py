"""Trusted senders (Phase 22.5): learn which senders' model reads the user always approves as they are.

A message read by the model never goes straight into the ledger: its confidence is capped below the confirm
threshold. After ``TRUST_AFTER`` approvals of one sender's reads with no edit, later reads from that sender are added
without Review. An edit, a rejection, or an edit or delete of an auto-added transaction takes the trust away again.

A sender is keyed, never stored plain.
* SMS: only a real operator-prefixed header counts, ``^[A-Z]{2}-[A-Z0-9]{6}(-[A-Z])?$`` (case-normalised); the key is
  the 6-character header (``VM-HDFCBK-S`` -> ``HDFCBK``). A bare ``HDFCBK`` or a phone number is not an operator
  header, anyone can send it, so it never counts and is never stored.
* Mail: the lower-cased From address, and only when the mail carries a valid DKIM signature aligned with the From
  domain (checked at ingest, see ``app.mail.dkim_check``). Paisa's receiver accepts any peer and checks no SPF, so a
  From header alone proves nothing. Mail from a webmail provider is never trusted.
Both are hashed with a key derived from SECRETS_KEY (the same family as the Message-ID hash). The label shown to the
user is the SMS header or the mail address's domain; the address itself is never written anywhere. No function here
logs a sender or any message text.

Rotating SECRETS_KEY (a new key first in the list) changes every hash: rows learned before stay marked "trusted" but
never match again, so each sender learns afresh. Nothing is migrated; "Stop trusting" in Settings clears the old rows.

Nothing here commits: the caller's DB transaction does. Counting only ever follows a model read (``read_by`` ==
"model" in the task's parsed result) of a message (sms or email) with a complete parse (confidence at the model cap).
A hand-uploaded receipt has no sender; a rule-based read (regex, confidence 0.99) is not a model read.
"""

import hashlib
import hmac
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from email.utils import parseaddr

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.parsing import LLM_MAX_CONFIDENCE
from app.config import settings
from app.mail import dkim_check
from app.models import AITask, Transaction, TrustedSender

TRUST_AFTER = 5
RULE_TEXT = (
    f"After you approve {TRUST_AFTER} readings from one sender one by one with no change, later readings from that "
    "sender are added without Review. Text messages count only from a sender ID with an operator prefix, such as "
    "VM-HDFCBK. Email senders are trusted only when the bank's own signature on the message checks out. Any change "
    "you make, or a rejection, ends the trust. You can check and undo what was added under Review."
)
_SMS_HEADER = re.compile(r"^[A-Z]{2}-([A-Z0-9]{6})(?:-[A-Z])?$")


@dataclass(frozen=True)
class Sender:
    kind: str  # "sms" | "mail"
    hash: str  # 64 hex chars, keyed
    label: str  # SMS sender ID, or mail domain
    local: str | None = None  # a Review group's mail address before the "@" (22.21), so two addresses of one domain read apart

    def as_dict(self) -> dict:
        out = {"kind": self.kind, "hash": self.hash, "label": self.label}
        if self.local:
            out["local"] = self.local
        return out


def _key() -> bytes:
    first = settings.secrets_key.split(",")[0].strip()
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"paisa-trusted-sender-v1").derive(first.encode())


def _hash(kind: str, value: str) -> str:
    return hmac.new(_key(), f"{kind}\0{value}".encode("utf-8", "replace"), hashlib.sha256).hexdigest()


def normalise_sms_id(raw: str | None) -> str | None:
    """``vm-hdfcbk`` and ``VM-HDFCBK-S`` -> ``HDFCBK``. A bare ID, a phone number or anything else -> None."""
    found = _SMS_HEADER.match((raw or "").strip().upper())
    return found.group(1) if found else None


def sms_sender(raw: str | None) -> Sender | None:
    sender_id = normalise_sms_id(raw)
    return None if sender_id is None else Sender("sms", _hash("sms", sender_id), sender_id)


def mail_sender(from_header: str | None) -> Sender | None:
    address = parseaddr(from_header or "")[1].strip().lower()
    domain = dkim_check.from_domain(from_header)
    if domain is None or dkim_check.is_webmail(domain):
        return None
    return Sender("mail", _hash("mail", address), domain[:100])


def sender_of(task_type: str, payload: dict) -> Sender | None:
    if task_type == "sms":
        return sms_sender(payload.get("sender"))
    if task_type == "email":
        if payload.get("dkim_aligned") is not True:  # no valid signature from the From domain: nothing to trust
            return None
        return mail_sender(payload.get("from"))
    return None


_BARE_SMS_ID = re.compile(r"^[A-Z][A-Z0-9-]{2,14}$")


def group_sender_of(task_type: str, payload: dict) -> Sender | None:
    """Who a message came from, for grouping Review (Phase 22.7). Unlike ``sender_of`` this needs no signature: it only
    groups, it never trusts. Imported mail has none. SMS: the operator-prefixed ID, else a bare letters ID
    (a phone number is never kept). Mail: the lower-cased From address, hashed; the label is its domain."""
    if task_type == "sms":
        raw = str(payload.get("sender") or "").strip().upper()
        sender_id = normalise_sms_id(raw) or (raw if _BARE_SMS_ID.match(raw) else None)
        return None if sender_id is None else Sender("sms", _hash("sms-group", sender_id), sender_id)
    if task_type == "email":
        address = parseaddr(str(payload.get("from") or ""))[1].strip().lower()
        domain = dkim_check.from_domain(payload.get("from"))
        if not address or domain is None:
            return None
        label = f"{domain} (one sender)" if dkim_check.is_webmail(domain) else domain  # a webmail domain is many people
        local = None if dkim_check.is_webmail(domain) else address.rpartition("@")[0][:60] or None
        return Sender("mail", _hash("mail-group", address), label[:100], local)
    return None


def sender_in(parsed_result: dict | None) -> Sender | None:
    ref = (parsed_result or {}).get("sender")
    if not isinstance(ref, dict) or ref.get("kind") not in ("sms", "mail") or not ref.get("hash"):
        return None
    return Sender(ref["kind"], str(ref["hash"]), str(ref.get("label") or ""))


def is_complete_model_read(confidence) -> bool:
    return confidence is not None and Decimal(str(confidence)) >= LLM_MAX_CONFIDENCE


# --------------------------------------------------------------------------- booking side


async def is_trusted(session: AsyncSession, user_id: uuid.UUID, sender: Sender | None) -> bool:
    if sender is None:
        return False
    found = (
        await session.execute(
            select(TrustedSender.trusted).where(
                TrustedSender.user_id == user_id,
                TrustedSender.kind == sender.kind,
                TrustedSender.sender_hash == sender.hash,
            )
        )
    ).scalar_one_or_none()
    return found is True


def reason_text(label: str) -> str:
    return f"Added: trusted sender {label}"


# --------------------------------------------------------------------------- learning side


async def _task_of(session: AsyncSession, tx: Transaction) -> AITask | None:
    if tx.ai_task_id is None or tx.ai_source not in ("sms", "email"):
        return None
    return (
        await session.execute(select(AITask).where(AITask.id == tx.ai_task_id, AITask.user_id == tx.user_id))
    ).scalar_one_or_none()


def _counts(task: AITask | None, tx: Transaction) -> Sender | None:
    """The sender whose count this transaction moves, or None when it moves nobody's."""
    if task is None or task.type not in ("sms", "email"):
        return None
    if (task.parsed_result or {}).get("read_by") != "model" or not is_complete_model_read(tx.ai_confidence):
        return None
    return sender_in(task.parsed_result)


async def _locked_row(session: AsyncSession, user_id: uuid.UUID, sender: Sender, *, create: bool) -> TrustedSender | None:
    if create:
        await session.execute(
            pg_insert(TrustedSender)
            .values(id=uuid.uuid4(), user_id=user_id, kind=sender.kind, sender_hash=sender.hash, label=sender.label[:100])
            .on_conflict_do_nothing(constraint="uq_trusted_senders_sender")
        )
    return (
        await session.execute(
            select(TrustedSender)
            .where(
                TrustedSender.user_id == user_id,
                TrustedSender.kind == sender.kind,
                TrustedSender.sender_hash == sender.hash,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


def _reset(row: TrustedSender) -> None:
    row.clean_approvals = 0
    row.trusted = False
    row.trusted_at = None


async def record_clean(session: AsyncSession, tx: Transaction, counted: set[Sender] | None = None) -> None:
    """The user approved this pending transaction exactly as it was. With ``counted`` (a bulk approval), a sender
    adds at most one approval per call: trust comes from items the user looked at one by one."""
    sender = _counts(await _task_of(session, tx), tx)
    if sender is None:
        return
    if counted is not None:
        if sender in counted:
            return
        counted.add(sender)
    row = await _locked_row(session, tx.user_id, sender, create=True)
    row.clean_approvals += 1
    if not row.trusted and row.clean_approvals >= TRUST_AFTER:
        row.trusted, row.trusted_at = True, datetime.now(timezone.utc)
    await session.flush()


async def record_dirty(session: AsyncSession, tx: Transaction) -> None:
    """The user edited it before approving, or rejected it."""
    sender = _counts(await _task_of(session, tx), tx)
    if sender is None:
        return
    row = await _locked_row(session, tx.user_id, sender, create=True)
    _reset(row)
    await session.flush()


async def revoke_for_tx(session: AsyncSession, tx: Transaction) -> None:
    """An edit or delete of a transaction that was added automatically: trust ends, and the transaction leaves the
    "added automatically" list (the user has looked at it)."""
    task = await _task_of(session, tx)
    parsed = (task.parsed_result or {}) if task is not None else {}
    if task is None or parsed.get("trusted_sender") is not True:
        return
    sender = sender_in(parsed)
    task.parsed_result = {**parsed, "trusted_sender": False}
    if sender is not None:
        row = await _locked_row(session, tx.user_id, sender, create=False)
        if row is not None:
            _reset(row)
    await session.flush()


# --------------------------------------------------------------------------- Settings


async def list_senders(session: AsyncSession, user_id: uuid.UUID) -> list[TrustedSender]:
    return list(
        (
            await session.execute(
                select(TrustedSender)
                .where(TrustedSender.user_id == user_id, (TrustedSender.clean_approvals > 0) | TrustedSender.trusted)
                .order_by(TrustedSender.trusted.desc(), TrustedSender.label, TrustedSender.id)
            )
        ).scalars()
    )


async def stop_trusting(session: AsyncSession, user_id: uuid.UUID, sender_id: uuid.UUID) -> TrustedSender | None:
    row = (
        await session.execute(
            select(TrustedSender).where(TrustedSender.id == sender_id, TrustedSender.user_id == user_id).with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    _reset(row)
    await session.commit()
    return row
