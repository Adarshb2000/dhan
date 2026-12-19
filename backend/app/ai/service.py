"""AI task service: enqueue (backend side) and process_task (worker side).

Attachment metadata (R9) is stored inside ``raw_input`` JSON under
``attachments`` ([{filename, path, size, content_type}]) at enqueue time, so
the worker can find the files; the worker echoes it into ``parsed_result``.
"""

import asyncio
import base64
import binascii
import errno
import json
import logging
import re
import shutil
import uuid
from email.utils import parseaddr
from datetime import datetime, timezone
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts import numbers
from app.ai.categorizer import (
    DEFAULT_CATEGORY_PATH,
    categorize_message,
    income_fallback_path,
    load_leaf_paths,
)
from app.ai.email_parser import is_receipt_attachment, parse_email, strip_html
from app.ai.merchant_rules import CLEARING, account_matches_broker, broker_for_message
from app.ai.llm.base import LLMProvider
from app.ai.ocr.base import OCRProvider
from app.ai import card_statement, debit_notice, deposit_advice, reward_credit, sender_links
from app.ai import deposits
from app.ai import duplicates as dup
from app.ai import order_mail
from app.ai import purchase
from app.ai import reverse_link
from app.ai import transfers
from app.ai.parsing import ParsedTxn, day_stamp, llm_confidence, number_printed, resolve_when
from app.ai.receipt_processor import StageDone, detect_file_type, password_candidates, process_receipt
from app.ai.schemas import EmailIn, SmsIn
from app.ai.sms_parser import parse_sms, regex_parse
from app.config import settings
from app.investments import service as inv_service
from app.investments import contract_note, statement_parser, trades
from app.models import Account, AITask, Category, HoldingImport, Receipt, Transaction, User
from app.secrets import crypto as secrets_crypto
from app.secrets import service as secrets_service
from app.timeutil import IST
from app.transactions import service as tx_service
from app.trusted import service as trusted
from app.transactions.schemas import ComponentCreate, TransactionCreate

CONFIRM_THRESHOLD = Decimal("0.97")
TWO_DP = Decimal("0.01")
logger = logging.getLogger(__name__)


class AIError(Exception):
    """Base for ai module failures; router maps subclasses to HTTP codes."""


class AITaskNotFound(AIError):
    """Task missing or owned by another user (404)."""


class AttachmentTooLarge(AIError):
    """Decoded attachments exceed MAX_ATTACHMENT_BYTES (413)."""


class InvalidAttachment(AIError):
    """Attachment is not valid base64, or cannot be stored as given (422)."""


class UnsupportedFileType(AIError):
    """Upload is not a PDF / JPEG / PNG / HEIC by magic bytes (415)."""


class StorageFull(AIError):
    """The data volume is out of space (507)."""


MAX_NAME_LEN = 150


# --------------------------------------------------------------------------- enqueue


def safe_filename(name: str) -> str:
    """Basename with anything outside [A-Za-z0-9._-] replaced; never empty/dots-only."""
    base = re.split(r"[\\/]", name.replace("\x00", ""))[-1]
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    if not cleaned.strip("."):
        return "attachment"
    if len(cleaned) > MAX_NAME_LEN:  # truncate the stem, keep the extension
        stem, dot, ext = cleaned.rpartition(".")
        if dot and 0 < len(ext) <= 20 and stem:
            cleaned = stem[: MAX_NAME_LEN - len(ext) - 1] + "." + ext
        else:
            cleaned = cleaned[:MAX_NAME_LEN]
        if not cleaned.strip("."):  # truncation can leave only dots
            return "attachment"
    return cleaned


def _sniff_content_type(filename: str, content: bytes) -> str:
    if content.startswith(b"%PDF"):
        return "application/pdf"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    import mimetypes

    return mimetypes.guess_type(filename)[0] or "application/octet-stream"


def _decode_attachments(items) -> list[tuple[str, bytes]]:
    limit = settings.max_attachment_bytes
    # Cheap pre-check on the encoded size before allocating decoded bytes.
    encoded = sum(len(i.content_base64) - i.content_base64.count("\n") - i.content_base64.count("\r") for i in items)
    if encoded * 3 // 4 > limit + 3 * len(items):
        raise AttachmentTooLarge(f"Attachments exceed {limit} bytes")
    decoded: list[tuple[str, bytes]] = []
    total = 0
    for item in items:
        try:
            # MIME-wrapped base64 (RFC 2045) has line breaks; strip only CR/LF.
            content = base64.b64decode(
                item.content_base64.replace("\r", "").replace("\n", ""), validate=True
            )
        except (binascii.Error, ValueError) as exc:
            raise InvalidAttachment(f"Attachment '{safe_filename(item.filename)}' is not valid base64") from exc
        total += len(content)
        if total > limit:
            raise AttachmentTooLarge(f"Attachments exceed {limit} bytes")
        decoded.append((item.filename, content))
    return decoded


def _write_files(directory: Path, files: list[tuple[str, bytes]]) -> list[dict]:
    """Blocking. Run via asyncio.to_thread. Returns attachment metadata."""
    directory.mkdir(parents=True, exist_ok=True)
    root = directory.resolve()
    saved: list[dict] = []
    used: set[str] = set()
    for original, content in files:
        name = safe_filename(original)
        stem, dot, ext = name.partition(".")
        candidate, n = name, 1
        while candidate in used:  # same name twice in one email
            n += 1
            candidate = f"{stem}_{n}{dot}{ext}"
        used.add(candidate)
        target = (root / candidate).resolve()
        if target.parent != root:  # defence in depth; safe_filename already prevents this
            raise InvalidAttachment("Invalid attachment filename")
        target.write_bytes(content)
        saved.append(
            {
                "filename": candidate,
                "path": str(target),
                "size": len(content),
                "content_type": _sniff_content_type(candidate, content),
            }
        )
    return saved


async def _insert_task(session: AsyncSession, task: AITask) -> AITask:
    session.add(task)
    await session.commit()
    await session.refresh(task)
    return task


async def enqueue_sms(session: AsyncSession, user_id: uuid.UUID, data: SmsIn) -> AITask:
    raw = {"sender": data.sender, "body": data.body, "received_at": data.received_at.isoformat()}
    return await _insert_task(
        session, AITask(user_id=user_id, type="sms", status="queued", model="text", raw_input=json.dumps(raw))
    )


# A mail-origin task keeps its raw_input Fernet-encrypted until it completes (then it is erased).
ENCRYPTED_PREFIX = "enc:v1:"


def stored_flags(raw: str | None) -> dict:
    """The override flags ("skip_deposit", "not_renewal", "skip_card_statement") a receipt task holds in raw_input."""
    try:
        found = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def load_raw_input(raw: str | None) -> dict:
    """The task's input JSON, transparently decrypting mail-origin tasks."""
    text = raw or "{}"
    if text.startswith(ENCRYPTED_PREFIX):
        text = secrets_crypto.decrypt(text[len(ENCRYPTED_PREFIX):].encode("ascii"))
    return json.loads(text)


def email_task_directory(task_id: uuid.UUID) -> Path:
    return Path(settings.data_dir) / "receipts" / str(task_id)


async def build_email_task(
    user_id: uuid.UUID,
    from_: str,
    subject: str,
    body: str,
    decoded: list[tuple[str, bytes]],
    *,
    encrypt: bool = False,
    received_at: datetime | None = None,
    sent_at: datetime | None = None,
    priority: int = 0,
    dkim_domain: str | None = None,
    mail_import_id: uuid.UUID | None = None,
) -> AITask:
    """Write the decoded attachments to disk and return a queued email AITask (not yet added to a session).

    ``received_at`` (imported mail) is the date the transaction gets when the mail names none; without it
    the task's creation time is used. ``sent_at`` is the mail's own Date header (clamped), the time of day of a
    transaction the mail names no time for.

    ``dkim_domain`` is the signing domain of a valid DKIM signature aligned with the From domain (checked by the
    mail ingest on the raw bytes), else None. It is the only thing trusted senders rely on for mail.

    On failure it removes whatever it wrote and raises StorageFull / InvalidAttachment for disk errors.
    The caller owns the directory once this returns: it must remove it if it then fails to commit.
    """
    task_id = uuid.uuid4()
    directory = email_task_directory(task_id)
    try:
        attachments: list[dict] = []
        if decoded:
            attachments = await asyncio.to_thread(_write_files, directory, decoded)
        payload = {"from": from_, "subject": subject, "body": body, "attachments": attachments}
        if received_at is not None:
            payload["received_at"] = received_at.isoformat()
        if sent_at is not None:
            payload["sent_at"] = sent_at.isoformat()
        payload["dkim_aligned"] = dkim_domain is not None
        if dkim_domain is not None:
            payload["dkim_d"] = dkim_domain
        raw = json.dumps(payload)
        if encrypt:
            raw = ENCRYPTED_PREFIX + secrets_crypto.encrypt(raw).decode("ascii")
        return AITask(id=task_id, user_id=user_id, type="email", status="queued", model="text", raw_input=raw, priority=priority,
                      mail_import_id=mail_import_id)
    except Exception as exc:
        await discard_email_files(task_id)
        _raise_storage_error(exc)


def _raise_storage_error(exc: Exception) -> None:
    """Re-raise ``exc``, mapping disk errors to StorageFull / InvalidAttachment."""
    if isinstance(exc, OSError):
        if exc.errno == errno.ENOSPC:
            raise StorageFull("Out of storage space") from exc
        raise InvalidAttachment(f"Attachment could not be stored: {exc.strerror or exc}") from exc
    raise exc


async def discard_email_files(task_id: uuid.UUID) -> None:
    """Remove an email task's attachment directory (never leave an orphan behind)."""
    await asyncio.to_thread(shutil.rmtree, email_task_directory(task_id), True)


def is_mail_origin(task: AITask) -> bool:
    return (task.raw_input or "").startswith(ENCRYPTED_PREFIX)


def _remove_unreferenced(directory: Path, referenced: set[str]) -> None:
    """Blocking. Delete the files in ``directory`` that no row points at, then the directory if empty."""
    if not directory.is_dir():
        return
    for item in directory.iterdir():
        if item.is_file() and str(item.resolve()) not in referenced:
            item.unlink(missing_ok=True)
    try:
        directory.rmdir()  # only succeeds when nothing is left
    except OSError:
        pass


async def cleanup_mail_attachments(session: AsyncSession, task_id: uuid.UUID) -> None:
    """After a mail-origin task completed: delete its attachment files unless a Receipt or a
    HoldingImport row (a locked statement waiting for its password) still points at them."""
    directory = email_task_directory(task_id).resolve()
    prefix = str(directory) + "/"
    referenced: set[str] = set()
    for column in (Receipt.file_path, HoldingImport.file_path):
        rows = await session.execute(select(column).where(column.startswith(prefix, autoescape=True)))
        referenced.update(str(Path(p).resolve()) for p in rows.scalars() if p)
    await asyncio.to_thread(_remove_unreferenced, directory, referenced)


async def enqueue_email(session: AsyncSession, user_id: uuid.UUID, data: EmailIn) -> AITask:
    decoded = _decode_attachments(data.attachments)
    task = await build_email_task(user_id, data.from_, data.subject, data.body, decoded)
    try:
        return await _insert_task(session, task)
    except Exception as exc:
        await session.rollback()
        await discard_email_files(task.id)
        _raise_storage_error(exc)


# --------------------------------------------------------------------------- receipts


_MEDIA_TYPES = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".png": "image/png", ".heic": "image/heic"}


def _receipts_root() -> Path:
    return Path(settings.data_dir) / "receipts"


def _display_name(name: str | None) -> str:
    """Basename of the client-supplied name, control chars removed, for display only."""
    base = re.split(r"[\\/]", name or "")[-1]
    base = "".join(ch for ch in base if ch.isprintable()).strip()
    return (base or "receipt")[:255]


def new_receipt_rows(
    user_id: uuid.UUID, file_path: str, file_type: str, original_filename: str, priority: int = 0
) -> tuple[AITask, Receipt]:
    task = AITask(id=uuid.uuid4(), user_id=user_id, type="receipt", status="queued", model="ocr", priority=priority)
    receipt = Receipt(
        ai_task_id=task.id, file_path=file_path, file_type=file_type, original_filename=_display_name(original_filename)
    )
    return task, receipt


def _write_receipt_file(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


async def upload_receipt(
    session: AsyncSession, user_id: uuid.UUID, filename: str | None, content: bytes, *, paid_in_cash: bool = False
) -> AITask:
    """Validate by magic bytes + size, store under receipts/{user_id}/{uuid}.{ext}, and
    create the receipt task + row in ONE DB transaction (file removed if it fails). ``paid_in_cash``: the
    receipt's account is the user's Cash account (Phase 22.9)."""
    if len(content) > settings.max_attachment_bytes:
        raise AttachmentTooLarge(f"File exceeds {settings.max_attachment_bytes} bytes")
    detected = detect_file_type(content[:16])
    if detected is None:
        raise UnsupportedFileType("Only PDF, JPEG, PNG and HEIC files are accepted")
    ext, file_type = detected
    path = _receipts_root() / str(user_id) / f"{uuid.uuid4()}.{ext}"
    try:
        await asyncio.to_thread(_write_receipt_file, path, content)
    except OSError as exc:
        await asyncio.to_thread(path.unlink, True)
        if exc.errno == errno.ENOSPC:
            raise StorageFull("Out of storage space") from exc
        raise InvalidAttachment(f"File could not be stored: {exc.strerror or exc}") from exc
    try:
        task, receipt = new_receipt_rows(user_id, str(path), file_type, filename or "")
        if paid_in_cash:
            task.raw_input = json.dumps({"paid_in_cash": True})
        session.add(task)
        await session.flush()  # task row first: receipts.ai_task_id FK
        session.add(receipt)
        await session.commit()
    except BaseException:
        await session.rollback()
        await asyncio.to_thread(path.unlink, True)
        raise
    await session.refresh(task)
    return task


async def get_receipt_file(session: AsyncSession, user_id: uuid.UUID, task_id: uuid.UUID) -> tuple[Path, str]:
    """(path, media_type) of the stored file, only for its owner. Anything else -> 404."""
    receipt = (
        await session.execute(
            select(Receipt)
            .join(AITask, AITask.id == Receipt.ai_task_id)
            .where(AITask.id == task_id, AITask.user_id == user_id)
        )
    ).scalar_one_or_none()
    if receipt is None or not receipt.file_path:
        raise AITaskNotFound("Receipt not found")
    path = Path(receipt.file_path).resolve()
    if not path.is_relative_to(_receipts_root().resolve()) or not await asyncio.to_thread(path.is_file):
        raise AITaskNotFound("Receipt not found")
    return path, _MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")


def _copy_receipt_file(src: Path, dst: Path) -> tuple[str, str] | None:
    """Blocking. Copy an email attachment into the receipts/{user_id} layout.
    Returns (new path, receipts.file_type), or None if unsupported/missing."""
    try:
        with src.open("rb") as fh:
            detected = detect_file_type(fh.read(16))
    except FileNotFoundError:
        return None
    if detected is None:
        return None
    dst = dst.with_suffix("." + detected[0])
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    return str(dst), detected[1]


async def _chain_receipts(session: AsyncSession, task: AITask, attachments: list[dict]) -> list[str]:
    """Enqueue each PDF/image email attachment as its own receipt task (same user).

    Rows are only added to the session: they commit atomically with the email
    task, after the email's own transaction was flushed. Destination names are
    deterministic (uuid5), so a retried task overwrites instead of leaking files."""
    task_root = (_receipts_root() / str(task.id)).resolve()
    created: list[str] = []
    for att in attachments:
        if not is_receipt_attachment(att) or not att.get("path"):
            continue
        src = Path(att["path"]).resolve()
        if src.parent != task_root:  # only files the enqueue step stored for THIS task
            logger.warning("email task %s: attachment path outside its directory skipped", task.id)
            continue
        dst = _receipts_root() / str(task.user_id) / str(uuid.uuid5(task.id, src.name))
        try:
            copied = await asyncio.to_thread(_copy_receipt_file, src, dst)
        except OSError:
            # Names are private for mail-origin tasks: log the position and the error class only.
            logger.error(
                "email task %s: could not copy attachment #%d (%s)", task.id, attachments.index(att), "OSError"
            )
            continue
        if copied is None:
            continue
        path, file_type = copied
        receipt_task, receipt = new_receipt_rows(
            task.user_id, path, file_type, att.get("filename") or src.name, priority=task.priority
        )
        receipt_task.mail_import_id = task.mail_import_id  # the receipts of an imported mail stay in its batch
        # The only stage that adds rows without the user's lock: take it (and re-check the task row, which a reset of
        # the user's data may have removed) before the first row is added. Re-entrant after the duplicate check.
        await dup.lock_task(session, task)
        session.add(receipt_task)
        await session.flush()
        session.add(receipt)
        created.append(str(receipt_task.id))
    await session.flush()
    return created


async def list_tasks(
    session: AsyncSession,
    user_id: uuid.UUID,
    status: str | None,
    task_type: str | None,
    limit: int,
    offset: int,
    conditions: tuple = (),
    cursor: tuple[datetime, uuid.UUID] | None = None,
) -> list[AITask]:
    """Newest first. ``conditions`` are extra WHERE clauses (stage, batch); ``cursor`` is the (created_at, id) of
    the last item of the previous page."""
    stmt = select(AITask).where(AITask.user_id == user_id)
    if status:
        stmt = stmt.where(AITask.status == status)
    if task_type:
        stmt = stmt.where(AITask.type == task_type)
    for condition in conditions:
        stmt = stmt.where(condition)
    if cursor is not None:
        stmt = stmt.where(tuple_(AITask.created_at, AITask.id) < tuple_(cursor[0], cursor[1]))
    stmt = stmt.order_by(AITask.created_at.desc(), AITask.id.desc()).limit(limit).offset(offset)
    return list((await session.execute(stmt)).scalars().all())


async def get_task(session: AsyncSession, user_id: uuid.UUID, task_id: uuid.UUID) -> AITask:
    task = (
        await session.execute(select(AITask).where(AITask.id == task_id, AITask.user_id == user_id))
    ).scalar_one_or_none()
    if task is None:
        raise AITaskNotFound("Task not found")
    return task


# --------------------------------------------------------------------------- process


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _status_for(confidence: float) -> str:
    return "confirmed" if Decimal(str(confidence)) >= CONFIRM_THRESHOLD else "pending_review"


async def _match_account(session: AsyncSession, user_id: uuid.UUID, last_four: str | None):
    """Returns (account | None, unlinked_reason | None)."""
    if not last_four:
        return None, "no_account_match"
    accounts = (
        await session.execute(
            select(Account).where(
                Account.user_id == user_id,
                Account.type.notin_(("splits", "deposit")),  # a deposit's number is not a card or account number
                Account.is_active.is_(True),
                numbers.matches_last_four(last_four),
            )
        )
    ).scalars().all()
    if not accounts:
        return None, "no_account_match"
    if len(accounts) > 1:
        return None, "ambiguous_account_match"
    return accounts[0], None


async def _default_category_id(session: AsyncSession, user_id: uuid.UUID, kind: str = "expense") -> uuid.UUID | None:
    """The fallback leaf for a kind. Expense: ``expenses/miscellaneous/other`` (raises if the
    user lost it). Income: ``income/other-income``, else any income leaf, else None."""
    if kind == "income":
        leaves = await load_leaf_paths(session, user_id, "income")
        path = income_fallback_path(leaves)
        return leaves[path] if path else None
    category_id = (
        await session.execute(
            select(Category.id).where(
                Category.user_id == user_id,
                Category.path == DEFAULT_CATEGORY_PATH,
                Category.is_leaf.is_(True),
            )
        )
    ).scalar_one_or_none()
    if category_id is None:
        raise RuntimeError(f"Default category '{DEFAULT_CATEGORY_PATH}' not found for user")
    return category_id


async def _broker_account(
    session: AsyncSession, user_id: uuid.UUID, account: Account, merchant: str | None, description: str
) -> Account | None:
    """The user's single active brokerage account a bank message points at, or None (no broker word,
    no account, or more than one candidate: the message then follows the normal pipeline).
    The merchant, its UPI handle or the message's payee segment decide; never the whole body."""
    if account.type == "brokerage":
        return None
    key = broker_for_message(merchant, description)
    if key is None:
        return None
    brokerage = (
        await session.execute(
            select(Account).where(
                Account.user_id == user_id, Account.type == "brokerage", Account.is_active.is_(True)
            )
        )
    ).scalars().all()
    candidates = list(brokerage) if key == CLEARING else [a for a in brokerage if account_matches_broker(a.name, key)]
    return candidates[0] if len(candidates) == 1 else None


async def _broker_transfer(
    session, task, parsed, result, confidence, model_says_no, bank, broker, amount, currency, is_debit,
    fallback_description, moment, cand,
) -> tuple[dict, float, uuid.UUID]:
    """Bank debit to a broker -> transfer bank to brokerage; credit (payout) -> the other way.
    Always pending_review. Transfers carry no components."""
    user = (await session.execute(select(User).where(User.id == task.user_id))).scalar_one()
    data = TransactionCreate(
        date=moment[0],
        description=(parsed.merchant or fallback_description)[:500],
        total_amount=amount,
        currency=currency,
        type="transfer",
        source_account_id=bank.id if is_debit else broker.id,
        destination_account_id=broker.id if is_debit else bank.id,
        components=[],
    )
    cand.tx_type, cand.source_account_id, cand.destination_account_id = "transfer", data.source_account_id, data.destination_account_id
    cand.description = data.description
    hit = await _settle_duplicate(session, task, cand)
    if hit is not None and hit.kind == "duplicate":
        return await _absorb_duplicate(session, task, cand, hit, result, confidence, model_says_no)
    tx = await tx_service.create_transaction(
        session,
        task.user_id,
        data,
        user.default_currency,
        status="pending_review",
        ai_source=task.type,
        ai_confidence=Decimal(str(confidence)),
        ai_task_id=task.id,
        time_precision=moment[1],
        time_source=moment[2],
        commit=False,
    )
    await dup.record_primary(session, tx.id, cand, hit)
    result["category_source"] = "broker_transfer"
    result["account_id"] = str(bank.id)
    result["broker_account_id"] = str(broker.id)
    if model_says_no:
        result["model_said_not_transaction"] = True
    return result, confidence, tx.id


async def _settle_duplicate(session: AsyncSession, task: AITask, cand: dup.Candidate) -> dup.Hit | None:
    """The authoritative duplicate check: under the user's duplicate lock, which is held until the task's DB
    transaction ends, so a copy booked at the same moment by an API import cannot slip between check and insert."""
    if task.status != "completed":  # a re-read from Review (Phase 22.9) holds the user's lock already
        await dup.lock_task(session, task)
    return await dup.find(session, cand)


async def _absorb_duplicate(
    session: AsyncSession, task: AITask, cand: dup.Candidate, hit: dup.Hit, result: dict, confidence: float,
    model_says_no: bool,
) -> tuple[dict, float, uuid.UUID]:
    """The message is the same as an existing transaction: no new transaction, the message becomes evidence on it."""
    record = await dup.absorb(session, cand, hit)
    result["duplicate_of"] = record
    result["account_id"] = str(cand.account_id)
    if model_says_no:
        result["model_said_not_transaction"] = True
    return result, confidence, uuid.UUID(record["transaction_id"])


async def process_task(
    session: AsyncSession, task: AITask, llm: LLMProvider, ocr: OCRProvider | None = None
) -> tuple[dict, float, uuid.UUID | None] | StageDone:
    """Parse the task input and, when unambiguous, create the transaction.

    Does NOT commit: a created transaction is only flushed, so the caller's
    ``complete()`` commits it atomically with the task row (and a failure
    anywhere rolls the whole thing back). Returns (parsed_result, confidence,
    linked_transaction_id). A receipt that matched an existing transaction sets
    ``task.matched_transaction_id`` on the ORM row (the worker passes it to
    ``queue.complete``). A receipt's OCR stage returns StageDone instead: the worker requeues the task for
    the text model (``queue.requeue_for_model``) rather than completing it.
    """
    if task.type == "receipt":
        return await process_receipt(session, task, llm, ocr)
    if task.type == "statement_page":
        from app.statements.pages import process_statement_page  # noqa: PLC0415 - statements imports this module

        return await process_statement_page(session, task, llm, ocr)
    result, confidence, linked = await _process_message(session, task, llm)
    if (
        task.type == "email"
        and result.get("attachments")
        and not result.get("investment_document")
        and not result.get("duplicate_of")  # a copy of a mail already booked: its attachments were chained with the first
    ):
        # After the email's own transaction was flushed, so the receipt can match it.
        chained = await _chain_receipts(session, task, result["attachments"])
        if chained:
            result["receipt_task_ids"] = [*result.get("receipt_task_ids", []), *chained]
    if is_mail_origin(task) and result.get("attachments"):
        # Names and disk paths of forwarded attachments are private; the sealed Inbox meta keeps them.
        result["attachments"] = [
            {k: v for k, v in att.items() if k not in ("filename", "path")} for att in result["attachments"]
        ]
    return result, confidence, linked


# --------------------------------------------------------------------------- investment emails (S3 / S4)

_HOLDINGS_SUBJECT = re.compile(r"statement|holding|\bCAS\b|consolidated account", re.IGNORECASE)
_CAS_SUBJECT = re.compile(r"\bCAS\b|consolidated account", re.IGNORECASE)
_CONTRACT_NOTE = re.compile(r"contract note", re.IGNORECASE)


def is_investment_sender(from_addr: str | None) -> bool:
    """True when the sender's domain equals or ends with a configured investment domain at a dot
    boundary (``mail.zerodha.com`` yes, ``evilzerodha.com`` no)."""
    address = parseaddr(from_addr or "")[1].lower()
    domain = address.rpartition("@")[2].strip().rstrip(".")
    if not domain or "@" not in address:
        return False
    return any(domain == d or domain.endswith("." + d) for d in settings.investment_sender_domains)


def _is_pdf(attachment: dict) -> bool:
    return (attachment.get("content_type") or "").lower() == "application/pdf" or str(
        attachment.get("filename") or ""
    ).lower().endswith(".pdf")


def _sender_label(from_addr: str | None) -> str:
    address = parseaddr(from_addr or "")[1].lower()
    return (address.rpartition("@")[2] or "statement")[:40]


async def _investment_email(
    session: AsyncSession, task: AITask, payload: dict, received_at: datetime
) -> dict | None:
    """Result dict for an investment document, or None to continue down the normal pipeline."""
    if not is_investment_sender(payload.get("from")):
        return None
    subject = payload.get("subject") or ""
    attachments = payload.get("attachments") or []
    pdfs = [a for a in attachments if _is_pdf(a)]

    def base(reason: str) -> dict:
        parsed = ParsedTxn(is_transaction=False, source="rule")
        parsed.attachments = attachments
        parsed.has_receipt_attachment = False
        result = parsed.to_dict()
        result["investment_document"] = True
        result["unlinked_reason"] = reason
        return result

    if _CONTRACT_NOTE.search(subject):  # first: "Contract note and statement" is still a contract note
        if pdfs:  # its trades keep the holdings current; it is never a transaction
            return await _import_contract_notes(session, task, payload, pdfs, base, received_at)
        return base("investment_document")
    if _HOLDINGS_SUBJECT.search(subject) and pdfs:
        return await _import_statements(session, task, payload, pdfs, base, received_at)
    return None


async def _import_statements(session, task, payload, pdfs, base, received_at) -> dict:
    user = (await session.execute(select(User).where(User.id == task.user_id))).scalar_one()
    stored = await secrets_service.stored_candidates(session, task.user_id)
    candidates = password_candidates(user.name, user.date_of_birth, [(p, pw) for p, pw, _ in stored])
    subject = (payload.get("subject") or "")[:255]
    task_root = (_receipts_root() / str(task.id)).resolve()
    fallback_as_of = min(received_at.date(), inv_service.today_ist())
    sender = _sender_label(payload.get("from"))
    await dup.lock_task(session, task)  # a reset of the user's data may have removed this task: write nothing then
    import_ids: list[str] = []
    delete_after_commit: list[str] = []  # removed by the worker only once the task row is committed
    locked = 0
    funds = empty = 0
    for att in pdfs:
        raw_path = att.get("path")
        if not raw_path:
            continue
        path = Path(raw_path).resolve()
        if path.parent != task_root:  # only files the enqueue step stored for THIS task
            logger.warning("email task %s: attachment path outside its directory skipped", task.id)
            continue
        if not path.is_file():
            continue
        filename = str(att.get("filename") or path.name)
        source = "email_cas" if _CAS_SUBJECT.search(subject) or _CAS_SUBJECT.search(filename) else "email_statement"
        try:
            parsed = await asyncio.to_thread(statement_parser.parse_statement_pdf, str(path), candidates)
        except Exception as exc:  # noqa: BLE001 — a corrupt/unsupported PDF must not stop the other attachments
            logger.warning(
                "email task %s: statement #%d unreadable (%s)", task.id, pdfs.index(att), exc.__class__.__name__
            )
            parsed = statement_parser.StatementResult(
                sections=[statement_parser.Section(kind="statement", warnings=["unreadable_pdf"])], as_of=None
            )
        if parsed.locked:
            locked += 1
            imp = await inv_service.create_locked_import(
                session, task.user_id, source=source, filename=filename, subject=subject, file_path=str(path),
                as_of=fallback_as_of, sender_domain=sender,
            )
            import_ids.append(str(imp.id))
            continue
        if parsed.protected and parsed.password:
            secret_id = next((sid for _, pw, sid in stored if pw == parsed.password), None)
            if secret_id is not None:
                await secrets_service.touch_used(session, task.user_id, secret_id)
        if parsed.funds_statement:  # the broker's funds-and-securities statement is not the holdings: set aside
            funds += 1
            delete_after_commit.append(str(path))
            continue
        if not any(section.rows for section in parsed.sections):  # nothing to apply: an empty snapshot would clear the account
            empty += 1
            delete_after_commit.append(str(path))
            continue
        imports = await inv_service.create_statement_imports(
            session, task.user_id, parsed, source=source, filename=filename, subject=subject,
            file_path=str(path), fallback_as_of=fallback_as_of, sender_domain=sender,
        )
        import_ids.extend(str(i.id) for i in imports)
        for imp in imports:
            imp.file_path = None  # parsed: the rows are in the DB, the original is not kept
        delete_after_commit.append(str(path))
    task.post_commit_delete = delete_after_commit  # plain attribute, not a column
    if not import_ids:
        if funds:
            return base("funds_statement")
        if empty:
            return base("no_holdings")
        return base("investment_document")
    reason = "holdings_statement" if locked < len(import_ids) else "pdf_locked"
    result = base(reason)
    result["holding_import_ids"] = import_ids
    return result


async def _import_contract_notes(session, task, payload, pdfs, base, received_at) -> dict:
    """A contract note's trades keep the account's holdings current (Phase 22.22). Locked notes wait for the password
    exactly like a statement; the others are read now and their trades booked. Nothing here creates a transaction."""
    user = (await session.execute(select(User).where(User.id == task.user_id))).scalar_one()
    stored = await secrets_service.stored_candidates(session, task.user_id)
    candidates = password_candidates(user.name, user.date_of_birth, [(p, pw) for p, pw, _ in stored])
    subject = (payload.get("subject") or "")[:255]
    task_root = (_receipts_root() / str(task.id)).resolve()
    fallback_as_of = min(received_at.date(), inv_service.today_ist())
    sender = _sender_label(payload.get("from"))
    broker_hint = statement_parser._broker_in(sender)
    await dup.lock_task(session, task)  # a reset of the user's data may have removed this task: write nothing then
    import_ids: list[str] = []
    summaries: list[dict] = []
    delete_after_commit: list[str] = []
    for index, att in enumerate(pdfs):
        raw_path = att.get("path")
        if not raw_path:
            continue
        path = Path(raw_path).resolve()
        if path.parent != task_root:
            logger.warning("email task %s: attachment path outside its directory skipped", task.id)
            continue
        if not path.is_file():
            continue
        filename = str(att.get("filename") or path.name)
        try:
            note = await asyncio.to_thread(contract_note.parse_contract_note_pdf, str(path), candidates)
        except Exception as exc:  # noqa: BLE001 — a corrupt/unsupported PDF must not stop the other attachments
            logger.warning("email task %s: contract note #%d unreadable (%s)", task.id, index, exc.__class__.__name__)
            summaries.append({"state": "unreadable"})
            delete_after_commit.append(str(path))
            continue
        if note.locked:
            imp = await inv_service.create_locked_import(
                session, task.user_id, source=trades.SOURCE, filename=filename, subject=subject, file_path=str(path),
                as_of=fallback_as_of, sender_domain=sender,
            )
            import_ids.append(str(imp.id))
            continue
        if note.protected and note.password:
            secret_id = next((sid for _, pw, sid in stored if pw == note.password), None)
            if secret_id is not None:
                await secrets_service.touch_used(session, task.user_id, secret_id)
        delete_after_commit.append(str(path))  # the trades are in the DB; the original is not kept
        if not note.recognised:
            continue  # not a contract note at all (a statement mailed under that subject)
        summaries.append(
            await inv_service.ingest_contract_note(
                session, task.user_id, note, task_id=task.id, broker_hint=broker_hint,
            )
        )
    task.post_commit_delete = delete_after_commit  # plain attribute, not a column
    if not summaries and not import_ids:
        return base("investment_document")
    result = base("contract_note" if summaries else "pdf_locked")
    if summaries:
        result["contract_note"] = summaries
    if import_ids:
        result["holding_import_ids"] = import_ids
    return result


# A balance or limit figure in a bank text: it changes with every purchase, so two texts that carry one differ.
# The label alone proves nothing ("For Avl Bal give a missed call"): a number must follow it.
_FIGURE = re.compile(
    # The figure must look like money (a currency sign, or an amount with paise), so a helpline
    # number after the label ("for bal 18002700") never counts.
    r"\b(?:(?:avl|available)\.?\s*)?(?:bal(?:ance)?|lmt|limit)\b\.?[:\s]*(?:is\s*)?"
    r"(?:(?:rs\.?|inr|\u20b9)\s*\d|\d[\d,]*\.\d{2}\b)",
    re.IGNORECASE,
)

# A strict OTP statement ("482913 is your OTP", "OTP: 482913"); bounded whitespace, linear.
# A helpline number next to a "never share OTP" footer is NOT an OTP statement.
_OTP_PHRASE = r"(?:otp|one[\s-]?time[\s-]?password|verification[ \t]{1,5}code)"
_OTP_SHAPE = re.compile(
    rf"\b\d{{4,8}}[ \t]{{1,5}}is[ \t]{{1,5}}(?:your[ \t]{{1,5}})?{_OTP_PHRASE}\b"
    rf"|\b{_OTP_PHRASE}[ \t]{{0,3}}(?:is|:)[ \t]{{0,3}}\d{{4,8}}\b",
    re.IGNORECASE,
)
# A completed money movement. Bank alerts that merely warn "never share OTP" carry these.
# Not "transaction of" / "txn of" alone: card OTP mails say "OTP for the online transaction of Rs".
_MONEY_MOVED = re.compile(
    r"\b(?:debited|deducted|charged|debit|credited|spent|sent|paid|withdrawn|transferred|received|"
    r"purchase|used|placed|payment of|thank you for using)\b",
    re.IGNORECASE,
)


# A currency amount ("Rs 1,499", "INR 500", "\u20b9 99"): a message with one is never dismissed
# without the model's say-so, because a real transaction alert may mention an OTP.
_AMOUNT = re.compile(r"(?:\b(?:rs\.?|inr)|\u20b9)[ \t]{0,5}\d[\d,]*(?:\.\d+)?", re.IGNORECASE)


def is_otp_message(text: str) -> bool:
    """True only for a real, amount-free OTP / verification message: an OTP statement, no
    word saying money already moved, and no currency amount. Anything else goes through
    the normal pipeline (and the model-false fail-safe)."""
    return (
        _OTP_SHAPE.search(text) is not None
        and _MONEY_MOVED.search(text) is None
        and _AMOUNT.search(text) is None
    )


def moved_money(text: str) -> bool:
    """A currency amount AND a word saying money moved. Such a message is never dismissed automatically."""
    return _AMOUNT.search(text) is not None and _MONEY_MOVED.search(text) is not None


def _dismiss(result: dict, reason: str) -> None:
    """Auto-dismiss: the task completes as not_transaction and never reaches Review.
    ``reason`` (otp | not_transaction) and ``dismissed_by`` tell the Processing page who and why."""
    result["unlinked_reason"] = "not_transaction"
    result["dismissed"] = True
    result["dismissed_at"] = datetime.now(timezone.utc).isoformat()
    result["dismissed_by"] = "auto"
    result["dismiss_reason"] = reason


async def _process_message(
    session: AsyncSession, task: AITask, llm: LLMProvider
) -> tuple[dict, float, uuid.UUID | None]:
    payload = load_raw_input(task.raw_input)

    if task.type == "sms":
        received_at = _aware(datetime.fromisoformat(payload["received_at"]))
        received_source, body_source = "sms_received", "sms_body"
        fallback_description = f"SMS: {payload['sender']}"[:500]
        raw_description = payload["body"]
    elif task.type == "email":
        sent = payload.get("received_at") or payload.get("sent_at")  # imported mail carries its own date; live mail its Date header
        received_at = _aware(datetime.fromisoformat(sent)) if sent else _aware(task.created_at)
        received_source, body_source = ("mail_date" if sent else "mail_received"), "mail_body"
        fallback_description = (payload.get("subject") or f"Email: {payload.get('from', '')}")[:500]
        raw_description = f"{payload.get('subject', '')}\n{payload.get('body', '')}"
    else:  # pragma: no cover — enum prevents this
        raise ValueError(f"Unknown task type {task.type!r}")

    if task.type == "email":
        investment = await _investment_email(session, task, payload, received_at)
        if investment is not None:
            return investment, 0.0, None

    if task.type == "email" and not payload.get("skip_deposit"):
        # A mail that announces a fixed deposit: the same fixed text rules as an advice PDF, on the body. Never an expense.
        # A bank's maturity or interest NOTICE ("has matured", "interest credited") is not an advice: it is booked as the
        # credit it is (the deposit's payout rules take it from there). A mail that opens a deposit is an advice even
        # when it says the money was debited.
        attachments = payload.get("attachments", [])
        body_text = f"{payload.get('subject', '')}\n{strip_html(payload.get('body', ''))}"
        booked = None if deposit_advice.is_payout_notice(body_text) else await deposits.process_text(
            session, task, body_text, llm, source_hash=deposits.text_hash(body_text), not_renewal=bool(payload.get("not_renewal")),
            extra={
                "source": "rule", "is_transaction": False, "attachments": attachments,
                "has_receipt_attachment": any(is_receipt_attachment(a) for a in attachments),
            },
        )
        if booked is not None:
            return booked.result, booked.confidence, booked.linked

    known_alert = task.type == "sms" and regex_parse(raw_description) is not None  # never an OTP
    if not known_alert and is_otp_message(raw_description):
        # Deterministic: an OTP / verification message means no money has moved. No LLM call.
        parsed = ParsedTxn(is_transaction=False, source="rule")
        if task.type == "email":
            attachments = payload.get("attachments", [])
            parsed.attachments = attachments
            parsed.has_receipt_attachment = any(is_receipt_attachment(a) for a in attachments)
        result = parsed.to_dict()
        _dismiss(result, "otp")
        return result, 0.0, None

    if task.type == "sms":
        parsed = await parse_sms(payload["sender"], payload["body"], received_at, llm)
    else:
        parsed = await parse_email(
            payload.get("subject", ""), payload.get("body", ""), payload.get("attachments", []), llm, received_at
        )

    origin = _Origin(
        subject=payload.get("subject", "") if task.type == "email" else None,
        received_at=received_at, received_source=received_source, body_source=body_source,
        fallback_description=fallback_description, raw_description=raw_description,
        content_hash=(
            dup.sms_hash(payload["sender"], payload["body"]) if task.type == "sms"
            else dup.mail_hash(payload.get("subject", ""), strip_html(payload.get("body", "")))
        ),
        text=_text_of(task, payload),
    )
    return await _book_read(session, task, llm, parsed, origin, sender_payload=payload)


def _text_of(task: AITask, payload: dict) -> str:
    body = str(payload.get("body") or "")
    return body if task.type == "sms" else f"{payload.get('subject') or ''}\n{strip_html(body)}"


@dataclass
class _Origin:
    """What the booking step needs to know about the message it was read from."""

    subject: str | None  # an email's subject: income rules scan it, never a footer
    received_at: datetime
    received_source: str
    body_source: str
    fallback_description: str
    raw_description: str
    content_hash: str | None
    text: str | None = None  # the message's own text, when it is at hand: does it print the number the model read?


async def _file_order_mail(
    session: AsyncSession, task: AITask, llm: LLMProvider | None, parsed: ParsedTxn, origin: "_Origin", result: dict,
    confidence: float, amount: Decimal, *, stored: dict | None, received_at: datetime, received_source: str, body_source: str,
    raw_description: str, fallback_description: str, doubted_number: str | None = None,
) -> tuple[dict, float, None] | None:
    """An order mail (a debit that names no number and found no account) is filed as a receipt-like child task and matched
    with the 22.19 rules (``app.ai.order_mail``). The mail itself ends as ``receipts`` work: no transaction, no Review item
    of its own. None when it cannot be filed (the caller keeps the old ``no_account_match``). ``doubted_number``: see
    ``order_mail.file``."""
    user = (await session.execute(select(User).where(User.id == task.user_id))).scalar_one()
    currency = parsed.currency or user.default_currency
    moment = resolve_when(
        parsed.date, (parsed.time, parsed.time_precision) if parsed.time is not None else None,
        received_at, received_source, body_source,
    )
    if stored is not None:  # a re-check from stored fields: an imported mail keeps only its day
        moment = _stored_moment(task, moment, received_source)
    default_id = await _default_category_id(session, task.user_id, "expense")
    if default_id is None:
        return None
    leaf_paths = await load_leaf_paths(session, task.user_id)
    path, source = await categorize_message(
        session, llm, task.user_id, leaf_paths, "debit", parsed.merchant, raw_description, use_llm=True, rule_text=origin.subject,
    )
    category_id = leaf_paths.get(path)
    if category_id is None:
        path, category_id, source = DEFAULT_CATEGORY_PATH, default_id, "fallback"
    store = (parsed.merchant or fallback_description or "Order")
    result["category_source"] = source
    filed = await order_mail.file(
        session, task, result, store=store, amount=amount, currency=currency, moment=moment[0], precision=moment[1],
        rrn=parsed.rrn, category_path=path, category_id=category_id, category_source=source, confidence=confidence,
        shop_known=bool(parsed.merchant), doubted_number=doubted_number,
    )
    if filed is None:
        return None
    result.update(filed)
    result["occurred_at"] = moment[0].isoformat()
    result["time_precision"], result["time_source"] = moment[1], moment[2]
    result.pop("unlinked_reason", None)
    return result, confidence, None


async def _book_read(
    session: AsyncSession, task: AITask, llm: LLMProvider | None, parsed: ParsedTxn, origin: "_Origin", *,
    sender_payload: dict | None = None, stored: dict | None = None,
) -> tuple[dict, float, uuid.UUID | None]:
    """Everything after a message was read: account, duplicates, category, trust, the transaction, transfers and
    deposits. ``stored`` is a re-read of a message that waits in Review (Phase 22.9): the same steps run on the stored
    fields, with no model (``llm`` None), no message text and no new dismissal."""
    received_at, received_source, body_source = origin.received_at, origin.received_source, origin.body_source
    fallback_description, raw_description = origin.fallback_description, origin.raw_description
    rematch = stored is not None
    result = parsed.to_dict()
    confidence = parsed.confidence
    model_says_no = parsed.is_transaction is False
    if rematch:
        for key in ("sender", "sender_group", purchase.REFS, purchase.APART, purchase.TOKEN):
            if stored.get(key):
                result[key] = stored[key]
        sender = trusted.Sender(**stored["sender"]) if stored.get("sender") else None
        group = trusted.sender_in({"sender": stored.get("sender_group")})
    else:
        sender = trusted.sender_of(task.type, sender_payload) if parsed.source == "llm" else None
        if sender is not None:
            result["sender"] = sender.as_dict()  # keyed hash and label only; learning (Review) reads it back
        group = trusted.group_sender_of(task.type, sender_payload or {})  # who it came from, for a link as well as for Review
        if group is not None and parsed.source == "llm":
            result["sender_group"] = group.as_dict()  # keyed hash, label and the part before the "@"; Review groups model reads by it
        if task.type == "email" and parsed.source == "llm" and (refs := purchase.references(origin.text)):
            result[purchase.REFS] = refs  # order and invoice numbers: they tell one purchase from another (22.27)
    number_read = bool(parsed.last_four)  # what the model said, even when the text does not bear it out below

    def unlinked(reason: str) -> tuple[dict, float, None]:
        if not rematch and model_says_no and reason in ("missing_amount", "no_account_match", "ambiguous_account_match"):
            # Fail safe: the model's "not a transaction" only dismisses when there is nothing to book AND the
            # text does not say money moved against a card or account (an amount, a word like "spent" AND a
            # last four digits). A promo ("Rs 500 cashback credited") has no card reference. Such a message goes to
            # Review with its real reason, so the user decides; the model's doubt is recorded.
            if not (moved_money(raw_description) and number_read):
                _dismiss(result, "not_transaction")
                return result, confidence, None
        if model_says_no:
            result["model_said_not_transaction"] = True
        result["unlinked_reason"] = reason
        return result, confidence, None

    # A reward or gift-card credit is money in, whatever the model read (22.17). The flag and the type go into the
    # stored result too: a read that waits in Review (no account yet) is booked later by a re-check from stored fields
    # only, with no message text, and must still be a credit filed under Refunds & Cashback.
    if rematch:
        reward = bool(stored.get(reward_credit.FLAG))
    else:
        reward = reward_credit.is_reward_credit(strip_html(raw_description) if task.type == "email" else raw_description)
    if reward:
        parsed.type = result["type"] = "credit"
        result[reward_credit.FLAG] = True
    if not rematch:
        # A card statement notice is not a purchase (Phase 22.11): the same text rule a statement PDF meets, on the body.
        text = strip_html(raw_description) if task.type == "email" else raw_description
        if parsed.type != "credit" and card_statement.is_card_notice(text):  # a notice is never a credit
            result["unlinked_reason"] = card_statement.NOTICE
            return result, confidence, None
        if parsed.type != "credit" and debit_notice.is_upcoming_debit_notice(text):  # a reminder of a future debit is no spend (22.15)
            result["unlinked_reason"] = debit_notice.REASON
            return result, confidence, None

    amount = parsed.amount.quantize(TWO_DP, ROUND_HALF_UP) if parsed.amount is not None else None
    if amount is None or amount <= 0:
        return unlinked("missing_amount")
    if parsed.type is None:
        return unlinked("missing_type")
    # The verified sender (a DKIM-checked mail address, an operator-prefixed SMS ID): kept as a keyed hash for Review to offer
    # "always use this account", and used to find a linked account when the read has no number at all.
    if rematch:
        verified = trusted.sender_in({"sender": stored.get("verified_sender")})
    else:
        verified = trusted.sender_of(task.type, sender_payload or {})
    account, reason = await _match_account(session, task.user_id, parsed.last_four)
    doubted_number = None
    if account is None and reason == "no_account_match" and parsed.last_four and parsed.source == "llm" and not (stored or {}).get("number_printed"):
        # The model returns four digits of an order or invoice number when a mail names no card (22.27). A number no account
        # has counts only when the text prints it as a card or account number.
        if origin.text is None:
            doubted_number = parsed.last_four  # an old read whose text is sealed: nobody can tell any more
        elif number_printed(origin.text, parsed.last_four):
            result["number_printed"] = True
        else:
            parsed.last_four = result["last_four"] = None
            confidence = parsed.confidence = result["confidence"] = llm_confidence(parsed)
    if verified is not None and not parsed.last_four:
        result["verified_sender"] = verified.as_dict()
    via_link = False
    if account is None and not parsed.last_four:  # a number always wins; a link is for a read that has none
        # A live mail needs its DKIM proof; an imported one (the owner's own mailbox export) is looked up by its From (22.21).
        account = await sender_links.account_for(
            session, task.user_id, verified, group, imported=task.type == "email" and task.mail_import_id is not None
        )
        if account is not None:
            reason, via_link = None, True
            result["linked_by_sender"] = True
    if account is None:
        reward_read = bool(result.get(reward_credit.FLAG))
        if order_mail.is_order_read(
            task_type=task.type, direction=parsed.type, last_four=None if doubted_number else parsed.last_four, reason=reason, model_says_no=model_says_no,
            reward=reward_read, has_receipt_attachment=parsed.has_receipt_attachment,
        ):
            # An order mail names no account: it is the story of a payment some bank or wallet message reports (22.21).
            filed = await _file_order_mail(
                session, task, llm, parsed, origin, result, confidence, amount, stored=stored, received_at=received_at,
                received_source=received_source, body_source=body_source, raw_description=raw_description,
                fallback_description=fallback_description, doubted_number=doubted_number,
            )
            if filed is not None:
                return filed
        if task.type == "email" and parsed.type == "debit" and not model_says_no and not reward_read:
            # The mail that carried an invoice, or one that names an unknown card: the purchase may have its payment already.
            if task.status != "completed":
                await dup.lock_task(session, task)
            waits = {**(stored or {}), **result, "unlinked_reason": reason}
            if await purchase.join_settled(session, task, waits, await purchase.place(session, task, waits), free_payment=True):
                return dict(task.parsed_result), confidence, None
        return unlinked(reason)
    currency = parsed.currency or account.currency
    if currency != account.currency:
        return unlinked("currency_mismatch")

    is_debit = parsed.type == "debit"
    # Dates are Indian calendar days: a date with a time is that moment in IST; a bare date is noon IST.
    moment = resolve_when(
        parsed.date, (parsed.time, parsed.time_precision) if parsed.time is not None else None,
        received_at, received_source, body_source,
    )
    if rematch:  # a re-check from stored fields: its arrival may be only the task's creation time
        moment = _stored_moment(task, moment, received_source)
    result["occurred_at"] = moment[0].isoformat()
    result["time_precision"], result["time_source"] = moment[1], moment[2]
    content_hash = origin.content_hash
    await dup.forget_task(session, task.id)  # processed again: the copy-evidence of an earlier run goes
    cand = dup.Candidate(
        user_id=task.user_id,
        kind=task.type,
        amount=amount,
        currency=currency,
        direction=parsed.type,
        account_id=account.id,
        occurred_at=moment[0],
        precision=moment[1],
        time_source=moment[2],
        last_four=parsed.last_four,
        received_at=received_at if task.type == "sms" else None,
        merchant=parsed.merchant,
        rrn=parsed.rrn,
        content_hash=content_hash,
        via_sender=via_link,
        task_id=task.id,
        tx_type="expense" if is_debit else "income",
        source_account_id=account.id if is_debit else None,
        destination_account_id=None if is_debit else account.id,
        description=(parsed.merchant or fallback_description)[:500],
        ai_confidence=Decimal(str(confidence)),
        distinguished=bool(
            parsed.rrn
            or (parsed.time is not None and parsed.time_precision == "second")
            or (parsed.balance_after is not None and parsed.source == "regex")  # a model's reading is never a key
            or _FIGURE.search(raw_description)
        ),
    )
    cand.pay_marker, cand.named_last_four = transfers.read_markers(
        raw_description, parsed.merchant, parsed.type, numbers.last_fours(account)
    )
    broker_account = await _broker_account(session, task.user_id, account, parsed.merchant, raw_description)
    if broker_account is not None and broker_account.currency == currency:
        return await _broker_transfer(
            session, task, parsed, result, confidence, model_says_no, account, broker_account, amount, currency,
            is_debit, fallback_description, moment, cand,
        )
    # A first look without the lock: a message that is plainly a copy skips the model call.
    hit = await dup.find(session, cand)
    if hit is not None and hit.kind == "duplicate":
        hit = await _settle_duplicate(session, task, cand)
        if hit is not None and hit.kind == "duplicate":
            return await _absorb_duplicate(session, task, cand, hit, result, confidence, model_says_no)
    category_id = await _default_category_id(session, task.user_id, "expense" if is_debit else "income")
    if category_id is None:
        # K3: an income needs an income category and the guard is never bypassed.
        return unlinked("no_income_category")
    user = (await session.execute(select(User).where(User.id == task.user_id))).scalar_one()
    result["category_source"] = "fallback"
    use_llm = bool(parsed.merchant or parsed.source == "llm" or task.type == "email") and not reward
    if use_llm or not is_debit:  # credits always get the keyword rules (salary, interest, refunds)
        leaf_paths = await load_leaf_paths(session, task.user_id)
        path, source = await categorize_message(
            session, llm, task.user_id, leaf_paths, parsed.type, parsed.merchant, raw_description, use_llm=use_llm,
            rule_text=origin.subject,
        )
        category_id = leaf_paths.get(path, category_id)
        result["category_source"] = source if path in leaf_paths else "fallback"
        if reward and reward_credit.CATEGORY_PATH in leaf_paths:
            category_id = leaf_paths[reward_credit.CATEGORY_PATH]
            result["category_source"] = reward_credit.SOURCE
    hit = await _settle_duplicate(session, task, cand)  # the authoritative check, under the lock
    if hit is not None and hit.kind == "duplicate":
        return await _absorb_duplicate(session, task, cand, hit, result, confidence, model_says_no)
    status = _status_for(confidence)
    if hit is not None:  # a bank twin with nothing to tell the two apart: the user decides
        status = "pending_review"
        result["possible_duplicate_of"] = str(hit.evidence.transaction_id)
    if model_says_no:
        status = "pending_review"  # never auto-confirm what the model doubted
        result["model_said_not_transaction"] = True
    if (
        status == "pending_review"
        and hit is None
        and not model_says_no
        and sender is not None
        and trusted.is_complete_model_read(confidence)
        and await trusted.is_trusted(session, task.user_id, sender)
    ):
        # Only the confidence gate is replaced: a duplicate, a model doubt or anything above already decided otherwise.
        status = "confirmed"
        result["trusted_sender"] = True
        result["trusted_reason"] = trusted.reason_text(sender.label)
    data = TransactionCreate(
        date=moment[0],
        description=(parsed.merchant or fallback_description)[:500],
        total_amount=amount,
        currency=currency,
        type="expense" if is_debit else "income",
        source_account_id=account.id if is_debit else None,
        destination_account_id=None if is_debit else account.id,
        components=[ComponentCreate(category_id=category_id, amount=amount)],
    )
    tx = await tx_service.create_transaction(
        session,
        task.user_id,
        data,
        user.default_currency,
        status=status,
        ai_source=task.type,
        ai_confidence=Decimal(str(confidence)),
        ai_task_id=task.id,
        time_precision=moment[1],
        time_source=moment[2],
        category_source=result["category_source"],
        commit=False,
    )
    result["account_id"] = str(account.id)
    tx_id = tx.id  # read before the lookup: a failed attempt expires loaded objects
    tx_status = status
    await dup.record_primary(session, tx_id, cand, hit)
    if hit is not None and hit.rule == "linked_twin" and hit.obvious:
        # An obvious wallet pair (one counterpart that day, timed, within 10 minutes): merged as Review's "Same" would,
        # recorded so it can be undone from Sources and listed under Review's Auto-added (Phase 22.19).
        from app.review import duplicates as review_dup  # noqa: PLC0415 - it imports the review service

        merged = await review_dup.auto_same(session, task.user_id, tx_id)
        if merged is not None:
            keep_id, record = merged
            result.pop("possible_duplicate_of", None)
            if keep_id != tx_id:  # this read was the wallet's copy: it now lives on the card or bank debit
                result["duplicate_of"] = record
                return result, confidence, keep_id
            # The wallet's read came first and yielded: this read's own transaction is the survivor, not a copy (the
            # wallet's task carries the duplicate_of record). It is booked as itself; receipts may still link to it.
            await session.refresh(tx)  # the merge renamed it (the wallet's merchant)
            if is_debit:
                merged_receipt = await reverse_link.link_receipts(session, tx)
                if merged_receipt is not None:
                    result["receipt_merged_task_id"] = str(merged_receipt)
            return result, confidence, tx_id
    if hit is None:
        # Under the same lock: is this the other side of a move between the user's own accounts?
        settled = await transfers.settle(session, tx_id, text=raw_description)
        if settled is not None and settled.record is not None:
            result["transfer_pair"] = settled.record
            return result, confidence, settled.transaction_id  # the existing transaction, now a transfer
        if settled is not None and settled.suggested is not None:
            if result.pop("trusted_sender", None):  # a possible transfer is for the user to decide
                result.pop("trusted_reason", None)
                tx.status = tx_status = "pending_review"
            result["possible_transfer_of"] = (
                str(settled.suggested.other.id) if settled.suggested.other is not None else None
            )
            result["possible_transfer_reason"] = settled.suggested.reason
        if settled is None and tx_status == "confirmed":
            # Not a move between two of the user's accounts: is it a fixed deposit's funding or payout (Phase 19.2)?
            await session.refresh(tx)
            record = await (deposits.link_debit if is_debit else deposits.link_credit)(session, tx, raw_description)
            if record is not None and "closure_of" in record:
                result["deposit_closure"] = record
            elif record is not None:
                result["transfer_pair"] = record
                return result, confidence, tx_id  # the same transaction, now a transfer
    if is_debit:
        # A receipt that arrived before this message links to it now, in this same DB transaction.
        merged = await reverse_link.link_receipts(session, tx)
        if merged is not None:
            result["receipt_merged_task_id"] = str(merged)
    return result, confidence, tx_id


# --------------------------------------------------------------------------- Review re-check (Phase 22.9)


def _parsed_from_stored(stored: dict) -> ParsedTxn | None:
    """The reading a task kept in ``parsed_result``, as a ParsedTxn again. None when it is not a usable reading."""
    try:
        return ParsedTxn(
            amount=Decimal(stored["amount"]) if stored.get("amount") is not None else None,
            type=stored.get("type"),
            last_four=stored.get("last_four"),
            merchant=stored.get("merchant"),
            date=datetime.fromisoformat(stored["date"]).date() if stored.get("date") else None,
            currency=stored.get("currency"),
            balance_after=Decimal(stored["balance_after"]) if stored.get("balance_after") is not None else None,
            confidence=float(stored.get("confidence") or 0.0),
            source=stored.get("source") or "llm",
            is_transaction=stored.get("is_transaction"),
            has_receipt_attachment=bool(stored.get("has_receipt_attachment")),
            attachments=list(stored.get("attachments") or []),
            time=datetime.fromisoformat(f"2000-01-01T{stored['time']}").time() if stored.get("time") else None,
            time_precision=stored.get("time_precision"),
            rrn=stored.get("rrn"),
        )
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return None


def _stored_arrival(task: AITask) -> tuple[datetime, str]:
    """When the message arrived: from its input while that is still stored, else when the task was created."""
    source = "sms_received" if task.type == "sms" else "mail_received"
    if task.raw_input and not is_mail_origin(task):
        try:
            payload = load_raw_input(task.raw_input)
            value = payload.get("received_at") or payload.get("sent_at")
            if value:
                return _aware(datetime.fromisoformat(value)), source if task.type == "sms" else "mail_date"
        except (ValueError, TypeError):
            pass
    return _aware(task.created_at), source


def _stored_moment(task: AITask, moment: tuple[datetime, str, str], received_source: str) -> tuple[datetime, str, str]:
    """A moment worked out from a stored read (``_stored_arrival``), made safe for imported mail. Its own Date went with
    the erased input, and the task's creation time is when it was IMPORTED, not when it arrived. Every mail of one
    import shares that minute, so a time taken from it would make unrelated same-amount reads look like twins. Only the
    day is kept: a day-precision moment never twins. Live mail keeps its minute (the task was made when it arrived)."""
    if task.mail_import_id is not None and moment[2] == received_source:
        return day_stamp(moment[0].astimezone(IST).date()), "day", moment[2]
    return moment


def candidate_from_stored(
    task: AITask, account: Account, *, amount: Decimal, currency: str, direction: str, via_sender: bool = False,
) -> dup.Candidate | None:
    """The duplicate Candidate of a mail or SMS read that waits in Review and is booked there (Phase 22.18), built from
    what the task kept: its stored reading (date, time, precision, rrn, last four, merchant) and when it arrived.
    A read without an account has no ``occurred_at`` stored, so the moment is worked out again exactly as the worker does
    (``resolve_when``). Missing once the raw input is erased: the content hash (kept only while an SMS or non-mail
    input is still stored), the text-derived figures (``distinguished`` falls back to a reference or a to-the-second
    time) and the pay marker / named last four. None when the stored reading is not usable."""
    stored = dict(task.parsed_result or {})
    parsed = _parsed_from_stored(stored)
    if parsed is None or task.type not in ("sms", "email"):
        return None
    received_at, received_source = _stored_arrival(task)
    moment = resolve_when(
        parsed.date, (parsed.time, parsed.time_precision) if parsed.time is not None else None,
        received_at, received_source, "sms_body" if task.type == "sms" else "mail_body",
    )
    moment = _stored_moment(task, moment, received_source)
    content_hash = None
    if task.raw_input and not is_mail_origin(task):
        try:
            payload = load_raw_input(task.raw_input)
            content_hash = (
                dup.sms_hash(payload["sender"], payload["body"]) if task.type == "sms"
                else dup.mail_hash(payload.get("subject", ""), strip_html(payload.get("body", "")))
            )
        except (KeyError, TypeError, ValueError):
            content_hash = None
    return dup.Candidate(
        user_id=task.user_id,
        kind=task.type,
        amount=amount,
        currency=currency,
        direction=direction,
        account_id=account.id,
        occurred_at=moment[0],
        precision=moment[1],
        time_source=moment[2],
        last_four=parsed.last_four,
        received_at=received_at if task.type == "sms" else None,
        merchant=parsed.merchant,
        rrn=parsed.rrn,
        content_hash=content_hash,
        via_sender=via_sender,
        task_id=task.id,
        tx_type="expense" if direction == "debit" else "income",
        source_account_id=account.id if direction == "debit" else None,
        destination_account_id=None if direction == "debit" else account.id,
        description=(parsed.merchant or ("SMS" if task.type == "sms" else "Email"))[:500],
        ai_confidence=None if task.confidence is None else Decimal(str(task.confidence)),
        distinguished=bool(parsed.rrn or (parsed.time is not None and parsed.time_precision == "second")),
    )


def _kept_text(task: AITask) -> str | None:
    """The message's text while its input is still stored in the clear; None for sealed mail."""
    if not task.raw_input or is_mail_origin(task):
        return None
    try:
        return _text_of(task, load_raw_input(task.raw_input))
    except (TypeError, ValueError):
        return None


async def rematch_task(session: AsyncSession, task: AITask) -> tuple[dict, uuid.UUID | None] | str | None:
    """Book a completed SMS/email that waits in Review without an account, from its stored fields (no message text,
    no model). The same steps as a fresh read run (``_book_read``): account resolution, currency, duplicates,
    category rules, confidence and trusted-sender status, the transaction, transfers and deposits. The caller holds
    the user's duplicate lock and a savepoint, and commits.

    Returns (new parsed_result, transaction id) when it was booked ((new parsed_result, None) for an order mail that was filed
    as a receipt and matched or waits, Phase 22.21), the reason it still is not booked (the account
    still does not resolve, or another reason applies), or None when the stored reading is not usable."""
    stored = dict(task.parsed_result or {})
    parsed = _parsed_from_stored(stored)
    if parsed is None:
        return None
    received_at, received_source = _stored_arrival(task)
    origin = _Origin(
        subject=None, received_at=received_at, received_source=received_source,
        body_source="sms_body" if task.type == "sms" else "mail_body",
        fallback_description="SMS" if task.type == "sms" else "Email",
        raw_description=parsed.merchant or "", content_hash=None, text=_kept_text(task),
    )
    result, _confidence, linked = await _book_read(session, task, None, parsed, origin, stored=stored)
    if linked is None and (result.get(order_mail.CHILD) or result.get(purchase.JOINED)):
        # An order mail (22.21): no transaction, filed as a receipt that matched, waits as a possible match or waits for its
        # payment. Or (22.27) more evidence of a purchase that already has its transaction.
        merged = {k: v for k, v in stored.items() if k not in ("unlinked_reason", "model_said_not_transaction")}
        merged.update(result)
        return merged, None
    if linked is None:
        return result.get("unlinked_reason") or "not_transaction"
    merged = {k: v for k, v in stored.items() if k not in ("unlinked_reason", "model_said_not_transaction")}
    merged.update(result)
    if parsed.type == "debit" and (tx := await session.get(Transaction, linked)) is not None and tx.ai_task_id == task.id:
        # Another waiting mail about this purchase must not be booked next to it. Its receipts were compared as it booked.
        await purchase.adopt(session, task, tx, since="create", types=("email",))
    return merged, linked
