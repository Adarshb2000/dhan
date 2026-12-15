"""Mail ingestion and the Inbox. No FastAPI types here.

A received message is parsed in memory, sealed to the user's public key (see app.mail.crypto)
and stored together with an AI task, in one transaction. Plaintext sender, subject, body and
attachment names exist only inside the sealed parts and the (encrypted) task input.
Logs name exception classes only; the content is private.
"""

import asyncio
import gzip
import hashlib
import hmac
import json
import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr, parsedate_to_datetime
from typing import Literal

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import delete, select, tuple_, update
from sqlalchemy.orm import defer
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import order_mail
from app.ai import service as ai_service
from app.config import settings
from app.mail import crypto, dkim_check, parsing
from app.models import AITask, HoldingImport, InboxMessage, MailAlias, Receipt, User
from app.review.service import REASON_TEXT
from app.secrets.crypto import secrets_enabled

logger = logging.getLogger(__name__)

ALIAS_LENGTH = 10
ALIAS_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"
MAX_AI_FROM = 500
MAX_AI_SUBJECT = 1000
MAX_AI_BODY = 500_000


class MailError(Exception):
    """Base for ingest refusals; the SMTP server and the inbound endpoint map them to replies."""


class MailDisabled(MailError):
    """MAIL_DOMAIN or SECRETS_KEY is not configured."""


class UnknownRecipient(MailError):
    """No active alias (of a user who has a mail key) matches the recipient."""


class TooLarge(MailError):
    """The raw message is larger than MAIL_MAX_BYTES."""


@dataclass(frozen=True)
class Recipient:
    alias_id: uuid.UUID
    user_id: uuid.UUID
    public_key: bytes
    key_id: uuid.UUID


@dataclass(frozen=True)
class IngestResult:
    duplicate: bool
    message_id: uuid.UUID | None = None
    kind: str | None = None


def mail_enabled() -> bool:
    return bool(settings.mail_domain.strip()) and secrets_enabled()


def _domain() -> str:
    return settings.mail_domain.strip().lower().rstrip(".")


# --------------------------------------------------------------------------- recipients


def split_recipient(rcpt: str) -> tuple[str, str]:
    """(local part without any +tag, domain), both lowercase. Empty strings when unparseable."""
    address = (parseaddr(rcpt)[1] or rcpt).strip().strip("<>").lower()
    local, _, domain = address.rpartition("@")
    return local.split("+", 1)[0], domain.rstrip(".")


async def resolve_recipient(session: AsyncSession, rcpt: str) -> Recipient:
    """The recipient's alias and key, or raise MailDisabled / UnknownRecipient. Never logs the address."""
    if not mail_enabled():
        raise MailDisabled()
    local, domain = split_recipient(rcpt)
    if not local or domain != _domain():
        raise UnknownRecipient()
    row = (
        await session.execute(
            select(MailAlias.id, User.id, User.mail_public_key, User.mail_key_id, User.disabled_at)
            .join(User, User.id == MailAlias.user_id)
            .where(MailAlias.local_part == local, MailAlias.revoked_at.is_(None))
        )
    ).first()
    if row is None or row[4] is not None:
        raise UnknownRecipient()
    if row[2] is None or row[3] is None:
        # Nothing to seal to. Every user gets a key at creation, so this is not expected.
        logger.info("mail for a user without a mail key was refused")
        raise UnknownRecipient()
    return Recipient(alias_id=row[0], user_id=row[1], public_key=bytes(row[2]), key_id=row[3])


# --------------------------------------------------------------------------- ingest


def _dedupe_hash(message_id: str) -> str:
    # Keyed from the FIRST SECRETS_KEY entry. Rotating it (putting a new key first) changes every
    # hash, so a sender's retry of mail stored before the rotation is no longer recognised as a duplicate.
    first = settings.secrets_key.split(",")[0].strip()
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"paisa-mail-msgid-v1").derive(first.encode())
    return hmac.new(key, message_id.strip().encode("utf-8", "replace"), hashlib.sha256).hexdigest()


def _seal_parts(public_key: bytes, message_id: uuid.UUID, meta: dict, raw: bytes) -> tuple[bytes, bytes]:
    meta_bytes = json.dumps(meta, ensure_ascii=False).encode("utf-8")
    return (
        crypto.seal(public_key, message_id, crypto.PART_META, meta_bytes),
        crypto.seal(public_key, message_id, crypto.PART_RAW, gzip.compress(raw)),
    )


async def ingest_raw(
    session: AsyncSession,
    rcpt: str,
    raw: bytes,
    *,
    source: Literal["smtp", "cloudflare"],
    transport_tls: str | None = None,
) -> IngestResult:
    """Store one received message for the recipient's user. Commits.

    Raises MailDisabled, UnknownRecipient or TooLarge. A message whose Message-ID the user
    already has returns ``IngestResult(duplicate=True)`` and stores nothing.
    """
    if not mail_enabled():
        raise MailDisabled()
    recipient = await resolve_recipient(session, rcpt)
    return await store_raw(session, recipient, raw, source=source, transport_tls=transport_tls)


_EARLIEST = datetime(2000, 1, 1, tzinfo=timezone.utc)


def received_from_date(date_header: str, now: datetime | None = None) -> datetime:
    """The message's Date header as an aware datetime, clamped to 2000-01-01 .. now; now when missing
    or unparseable. Used for imported mail, where "received" is when it was sent, not when it was imported."""
    now = now or datetime.now(timezone.utc)
    try:
        when = parsedate_to_datetime(date_header)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        when = when.astimezone(timezone.utc)
    except (TypeError, ValueError, IndexError, OverflowError, AttributeError):
        return now
    return max(_EARLIEST, min(when, now))


def sent_from_date(date_header: str, now: datetime | None = None) -> datetime | None:
    """The message's Date header as an aware UTC datetime, or None when it is missing, unreadable or not
    plausible (before 2000 or in the future): the time of day of a transaction the mail names no time for."""
    now = now or datetime.now(timezone.utc)
    try:
        when = parsedate_to_datetime(date_header)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        when = when.astimezone(timezone.utc)
    except (TypeError, ValueError, IndexError, OverflowError, AttributeError):
        return None
    return when if _EARLIEST <= when <= now + timedelta(minutes=5) else None


async def store_raw(
    session: AsyncSession,
    recipient: Recipient,
    raw: bytes,
    *,
    source: Literal["smtp", "cloudflare", "import"],
    transport_tls: str | None = None,
    use_message_date: bool = False,
    mail_import_id: uuid.UUID | None = None,
) -> IngestResult:
    """Seal and store one raw message for a resolved recipient (user, alias and mail key). Commits.

    Raises TooLarge. ``use_message_date`` (imports) dates the Inbox row and the email AI task from the
    message's Date header instead of the time of arrival. A message without a Message-ID gets a dedupe
    key from its own bytes in that case, so re-running an import never stores it twice."""
    if len(raw) > settings.mail_max_bytes:
        raise TooLarge()

    parsed = await asyncio.to_thread(parsing.parse_mail, raw, settings.max_attachment_bytes)
    received_at = received_from_date(parsed.date) if use_message_date else None
    if parsed.message_id:
        id_hash = _dedupe_hash(parsed.message_id)
    elif use_message_date:
        id_hash = _dedupe_hash("sha256:" + hashlib.sha256(raw).hexdigest())
    else:
        id_hash = None
    if id_hash is not None:
        seen = await session.execute(
            select(InboxMessage.id).where(InboxMessage.user_id == recipient.user_id, InboxMessage.message_id_hash == id_hash)
        )
        if seen.first() is not None:
            return IngestResult(duplicate=True)

    message_id = uuid.uuid4()
    confirmation = parsing.is_gmail_confirmation(parsed)
    meta = {
        "from": parsed.from_,
        "to": parsed.to,
        "subject": parsed.subject,
        "date": parsed.date,
        "snippet": parsing.snippet(parsed.body),
        "attachments": [{"name": n, "content_type": c, "size": len(b)} for n, c, b in parsed.attachments],
        "special": {"gmail_confirmation": parsing.gmail_confirmation(parsed)} if confirmation else None,
    }
    meta_sealed, raw_sealed = await asyncio.to_thread(_seal_parts, recipient.public_key, message_id, meta, raw)

    task: AITask | None = None
    if not confirmation:
        # Live mail only: an import (up to 100k messages, old keys long rotated) is never verified, so it never counts
        # towards trust and is never auto-added. The read transaction is closed first: no connection sits idle in a
        # transaction while DNS answers.
        dkim_d = None
        if source != "import":
            await session.commit()
            dkim_d = await dkim_check.aligned_domain(raw, parsed.from_)
        task = await ai_service.build_email_task(
            recipient.user_id,
            parsed.from_[:MAX_AI_FROM] or "unknown",
            parsed.subject[:MAX_AI_SUBJECT],
            parsed.body[:MAX_AI_BODY],
            [(name, data) for name, _ctype, data in parsed.attachments],
            encrypt=True,
            received_at=received_at,
            sent_at=sent_from_date(parsed.date),
            priority=1 if use_message_date else 0,  # imported mail waits behind live work
            dkim_domain=dkim_d,
            mail_import_id=mail_import_id,
        )
    inbox = InboxMessage(
        id=message_id,
        user_id=recipient.user_id,
        alias_id=recipient.alias_id,
        size_bytes=len(raw),
        key_id=recipient.key_id,
        kind="forwarding_confirmation" if confirmation else "mail",
        meta_sealed=meta_sealed,
        raw_sealed=raw_sealed,
        message_id_hash=id_hash,
        transport_tls=transport_tls,
        source=source,
        ai_task_id=task.id if task is not None else None,
        status="queued" if task is not None else "ignored",
    )
    if received_at is not None:
        inbox.received_at = received_at
    try:
        if task is not None:
            session.add(task)
            await session.flush()  # the task row first: inbox_messages.ai_task_id references it
        session.add(inbox)
        await session.commit()
    except IntegrityError:
        await session.rollback()
        if task is not None:
            await ai_service.discard_email_files(task.id)
        if id_hash is not None:  # lost a race against the same Message-ID arriving twice
            return IngestResult(duplicate=True)
        raise
    except BaseException:
        await session.rollback()
        if task is not None:
            await ai_service.discard_email_files(task.id)
        raise
    logger.info("mail stored via %s (%s, tls %s)", source, inbox.kind, transport_tls or "n/a")
    return IngestResult(duplicate=False, message_id=message_id, kind=inbox.kind)


# --------------------------------------------------------------------------- aliases


async def _lock_user(session: AsyncSession, user_id: uuid.UUID) -> None:
    await session.execute(select(User.id).where(User.id == user_id).with_for_update())


async def _active_alias(session: AsyncSession, user_id: uuid.UUID) -> MailAlias | None:
    return (
        await session.execute(select(MailAlias).where(MailAlias.user_id == user_id, MailAlias.revoked_at.is_(None)))
    ).scalar_one_or_none()


async def _insert_alias(session: AsyncSession, user_id: uuid.UUID) -> MailAlias:
    for _ in range(10):
        alias = MailAlias(
            user_id=user_id, local_part="".join(secrets.choice(ALIAS_ALPHABET) for _ in range(ALIAS_LENGTH))
        )
        try:
            async with session.begin_nested():
                session.add(alias)
                await session.flush()
        except IntegrityError:  # the random local part collided; draw another
            continue
        return alias
    raise RuntimeError("could not allocate a mail alias")


async def get_or_create_alias(session: AsyncSession, user_id: uuid.UUID) -> MailAlias:
    alias = await _active_alias(session, user_id)
    if alias is not None:
        return alias
    await _lock_user(session, user_id)  # two first requests must not both create one
    alias = await _active_alias(session, user_id)
    if alias is None:
        alias = await _insert_alias(session, user_id)
    await session.commit()
    return alias


async def rotate_alias(session: AsyncSession, user_id: uuid.UUID) -> MailAlias:
    """Revoke the active alias (mail to it is refused from now on) and issue a new one."""
    await _lock_user(session, user_id)
    await session.execute(
        update(MailAlias)
        .where(MailAlias.user_id == user_id, MailAlias.revoked_at.is_(None))
        .values(revoked_at=datetime.now(timezone.utc))
    )
    alias = await _insert_alias(session, user_id)
    await session.commit()
    return alias


# --------------------------------------------------------------------------- Inbox listing


class MessageNotFound(Exception):
    """Missing, or owned by another user (404)."""


class MessageLocked(Exception):
    """Sealed to a key the user no longer has (410)."""


_UNLINKED_SUMMARY = {
    "pdf_locked": "Needs a password",
    "no_account_match": "No matching account",
    "ambiguous_account_match": "No matching account",
    "no_account": "No matching account",
    "not_transaction": "Not a transaction",
    "holdings_statement": "Statement ready to review in Portfolio",
    "contract_note": "Contract note read",
    "funds_statement": "Funds and securities statement, not your holdings",
    "card_statement_notice": "A card statement notice",
    "upcoming_debit_notice": "An upcoming debit notice",
}


def _uuids(values) -> list[uuid.UUID]:
    out = []
    for v in values:
        try:
            out.append(uuid.UUID(str(v)))
        except ValueError:
            continue
    return out


async def locked_receipt_task_ids(session: AsyncSession, user_id: uuid.UUID, tasks: list[AITask | None]) -> set[str]:
    """Ids (receipt task ids and statement import ids) chained from these email tasks that still
    wait for a password. Two batched queries, scoped to the user."""
    receipts, imports = [], []
    for t in tasks:
        result = (t.parsed_result or {}) if t is not None else {}
        receipts += _uuids(result.get("receipt_task_ids", []))
        imports += _uuids(result.get("holding_import_ids", []))
    out: set[str] = set()
    if receipts:
        rows = await session.execute(
            select(Receipt.ai_task_id)
            .join(AITask, AITask.id == Receipt.ai_task_id)
            .where(AITask.user_id == user_id, Receipt.ai_task_id.in_(receipts), Receipt.needs_password.is_(True))
        )
        out |= {str(i) for i in rows.scalars()}
    if imports:
        rows = await session.execute(
            select(HoldingImport.id).where(
                HoldingImport.user_id == user_id, HoldingImport.id.in_(imports), HoldingImport.status == "needs_password"
            )
        )
        out |= {str(i) for i in rows.scalars()}
    return out


def _needs_password(task: AITask | None, locked: set[str] | None) -> bool:
    if task is None or not locked:
        return False
    result = task.parsed_result or {}
    return any(str(i) in locked for i in (*result.get("receipt_task_ids", []), *result.get("holding_import_ids", [])))


def outcome_of(task: AITask | None, locked: set[str] | None = None) -> dict | None:
    if task is None:
        return None
    result = task.parsed_result or {}
    return {
        "needs_password": _needs_password(task, locked),
        "task_status": task.status,
        "unlinked_reason": result.get("unlinked_reason"),
        "linked_transaction_id": task.linked_transaction_id,
        "matched_transaction_id": task.matched_transaction_id,
        "holding_import_ids": [str(i) for i in result.get("holding_import_ids", [])],
    }


def summary_of(
    kind: str, status: str, task: AITask | None, locked: set[str] | None = None, order_state: str | None = None
) -> str:
    if kind == "forwarding_confirmation":
        return "Gmail forwarding confirmation"
    if task is None:
        return "Stored"
    if task.status in ("queued", "processing"):
        return "Waiting to be processed" if task.status == "queued" else "Processing"
    if task.status == "failed":
        return "Processing failed"
    if _needs_password(task, locked):
        return "Needs a password"
    notice = (task.parsed_result or {}).get("unlinked_reason")
    if notice in ("card_statement_notice", "upcoming_debit_notice"):
        return _UNLINKED_SUMMARY[notice]  # a swept one keeps a link to its discarded transaction
    order_state = order_state or (task.parsed_result or {}).get("order_state")  # derived from its child (22.25)
    if order_state:  # an order mail (22.21) reads as what happened to its payment, not as "Processed"
        return order_mail.state_text(order_state)
    if task.linked_transaction_id is not None:
        return "Transaction created"
    if task.matched_transaction_id is not None:
        return "Matched to an existing transaction"
    reason = (task.parsed_result or {}).get("unlinked_reason")
    if reason:
        return _UNLINKED_SUMMARY.get(reason) or REASON_TEXT.get(reason, reason)
    return "Processed"


async def list_messages(
    session: AsyncSession, user: User, before: tuple[datetime, uuid.UUID] | None, limit: int
) -> tuple[list[tuple[InboxMessage, AITask | None]], tuple[datetime, uuid.UUID] | None]:
    """One page, newest first, plus the keyset cursor (received_at, id) of the next page or None.

    The (possibly 25 MiB) raw_sealed column is never loaded here."""
    limit = max(1, min(limit, 100))
    stmt = (
        select(InboxMessage, AITask)
        .options(defer(InboxMessage.raw_sealed))
        .outerjoin(AITask, AITask.id == InboxMessage.ai_task_id)
        .where(InboxMessage.user_id == user.id)
        .order_by(InboxMessage.received_at.desc(), InboxMessage.id.desc())
        .limit(limit + 1)
    )
    if before is not None:
        stmt = stmt.where(tuple_(InboxMessage.received_at, InboxMessage.id) < tuple_(*before))
    rows = [(m, t) for m, t in (await session.execute(stmt)).all()]
    has_more = len(rows) > limit
    rows = rows[:limit]
    cursor = (rows[-1][0].received_at, rows[-1][0].id) if has_more and rows else None
    return rows, cursor


async def get_message(session: AsyncSession, user: User, message_id: uuid.UUID) -> tuple[InboxMessage, AITask | None]:
    row = (
        await session.execute(
            select(InboxMessage, AITask)
            .options(defer(InboxMessage.raw_sealed))
            .outerjoin(AITask, AITask.id == InboxMessage.ai_task_id)
            .where(InboxMessage.id == message_id, InboxMessage.user_id == user.id)
        )
    ).first()
    if row is None:
        raise MessageNotFound()
    return row[0], row[1]


async def get_raw_sealed(session: AsyncSession, user: User, message_id: uuid.UUID) -> tuple[bytes, str | None]:
    """(sealed raw part, transport_tls)."""
    row = (
        await session.execute(
            select(InboxMessage.key_id, InboxMessage.raw_sealed, InboxMessage.transport_tls).where(
                InboxMessage.id == message_id, InboxMessage.user_id == user.id
            )
        )
    ).first()
    if row is None:
        raise MessageNotFound()
    if row[0] != user.mail_key_id:
        raise MessageLocked()
    return bytes(row[1]), row[2]


async def delete_message(session: AsyncSession, user: User, message_id: uuid.UUID) -> None:
    result = await session.execute(
        delete(InboxMessage).where(InboxMessage.id == message_id, InboxMessage.user_id == user.id)
    )
    await session.commit()
    if result.rowcount != 1:
        raise MessageNotFound()


async def delete_all_messages(session: AsyncSession, user: User) -> None:
    await session.execute(delete(InboxMessage).where(InboxMessage.user_id == user.id))
    await session.commit()
