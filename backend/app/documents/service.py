"""Documents waiting for a PDF password: locked receipts and locked holdings statements.

No FastAPI types here. Every query is scoped by user_id. A typed password lives only in local
variables: it is never logged, returned, or put into an exception message. A PDF that opens
with it is rewritten as an unprotected copy (the original, protected by its own password, is
deleted after the commit), so the normal pipeline runs on it without asking again.
"""

import asyncio
import logging
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.ext.asyncio import AsyncSession

from app.investments import service as inv
from app.investments import statement_parser
from app.models import AITask, HoldingImport, InboxMessage, Receipt, StatementImport, User
from app.secrets import crypto as secrets_crypto
from app.secrets import service as secrets_service
from app.statements import service as statements_service

logger = logging.getLogger(__name__)

RETRY_CAP = 100  # waiting documents tried per saved password


class DocumentError(Exception):
    pass


class NotFound(DocumentError):
    """404."""


class Conflict(DocumentError):
    """409."""


class Invalid(DocumentError):
    """422."""


class RateLimited(DocumentError):
    """429."""


def _wrap(exc: inv.InvestmentError) -> DocumentError:
    kinds = {inv.NotFound: NotFound, inv.Conflict: Conflict, inv.ValidationError: Invalid, inv.RateLimited: RateLimited}
    return kinds.get(type(exc), DocumentError)(str(exc))


def _attempt_of(password: str) -> str:
    """Exactly what was typed; only a PAN-shaped value is upper-cased (PANs are upper case)."""
    attempt = password or ""
    return attempt.upper() if secrets_crypto.PAN_PATTERN.match(attempt.upper()) else attempt


def _kind_of(password: str) -> str:
    return "pan" if secrets_crypto.PAN_PATTERN.match(password) else "pdf_password"


# ------------------------------------------------------------------ the PDF itself (blocking)

_WRONG = "wrong"
_OPENED = "opened"


def _open_copy(src: str, dst: str, password: str) -> str:
    """Try ``password`` on ``src``. On success write an unprotected copy at ``dst`` (temp file in
    the same directory, then an atomic rename). Returns _OPENED or _WRONG; raises on a corrupt file."""
    import pdfplumber  # noqa: PLC0415
    import pypdfium2  # noqa: PLC0415
    from pdfminer.pdfdocument import PDFPasswordIncorrect  # noqa: PLC0415

    try:
        pdfplumber.open(src, password=password).close()
    except PDFPasswordIncorrect:
        return _WRONG
    tmp = dst + ".tmp"
    source = pypdfium2.PdfDocument(src, password=password or None)
    try:
        copy = pypdfium2.PdfDocument.new()
        try:
            copy.import_pages(source)
            copy.save(tmp)
        finally:
            copy.close()
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    finally:
        source.close()
    os.replace(tmp, dst)
    return _OPENED


def _copy_path(src: Path) -> Path:
    return src.with_name(src.stem + "-open.pdf")


def _inside_receipts(path: Path) -> bool:
    return path.is_relative_to(inv._receipts_root().resolve())


# ------------------------------------------------------------------ listing


async def _mail_links(
    session: AsyncSession, user_id: uuid.UUID, receipt_task_ids: list[uuid.UUID], import_ids: list[uuid.UUID]
) -> dict[str, uuid.UUID | None]:
    """Receipt task ids and holdings import ids chained from a mail -> the Inbox message id, or None when that
    message is gone or sealed to an old mail key. Two queries for any number of items, scoped to the user."""
    wanted = [str(i) for i in (*receipt_task_ids, *import_ids)]
    if not wanted:
        return {}
    conditions = []
    if receipt_task_ids:
        conditions.append(AITask.parsed_result["receipt_task_ids"].has_any(array([str(i) for i in receipt_task_ids])))
    if import_ids:
        conditions.append(AITask.parsed_result["holding_import_ids"].has_any(array([str(i) for i in import_ids])))
    rows = await session.execute(
        select(
            AITask.parsed_result["receipt_task_ids"],
            AITask.parsed_result["holding_import_ids"],
            InboxMessage.id,
            InboxMessage.key_id,
        )
        .select_from(AITask)
        .outerjoin(InboxMessage, and_(InboxMessage.ai_task_id == AITask.id, InboxMessage.user_id == user_id))
        .where(AITask.user_id == user_id, AITask.type == "email", or_(*conditions))
    )
    mail_key_id = (await session.execute(select(User.mail_key_id).where(User.id == user_id))).scalar_one_or_none()
    links: dict[str, uuid.UUID | None] = {}
    for receipts, imports, message_id, key_id in rows.all():
        usable = message_id if message_id is not None and mail_key_id is not None and key_id == mail_key_id else None
        for i in (*(receipts or []), *(imports or [])):
            if str(i) in wanted and links.get(str(i)) is None:
                links[str(i)] = usable
    return links


async def list_locked(session: AsyncSession, user_id: uuid.UUID) -> list[dict]:
    receipts = (
        await session.execute(
            select(Receipt, AITask)
            .join(AITask, AITask.id == Receipt.ai_task_id)
            .where(
                AITask.user_id == user_id,
                Receipt.needs_password.is_(True),
                Receipt.file_path.is_not(None),
                AITask.parsed_result["dismissed"].as_boolean().is_not(True),
            )
            .order_by(AITask.created_at.desc())
            .limit(RETRY_CAP)
        )
    ).all()
    statements = (
        await session.execute(
            select(HoldingImport)
            .where(HoldingImport.user_id == user_id, HoldingImport.status == "needs_password")
            .order_by(HoldingImport.created_at.desc())
            .limit(RETRY_CAP)
        )
    ).scalars().all()
    bank_statements = (
        await session.execute(
            select(StatementImport)
            .where(StatementImport.user_id == user_id, StatementImport.status == "needs_password")
            .order_by(StatementImport.created_at.desc())
            .limit(RETRY_CAP)
        )
    ).scalars().all()
    links = await _mail_links(
        session,
        user_id,
        [t.id for _, t in receipts],
        [i.id for i in statements if i.source.startswith("email")],
    )
    items = [
        {
            "kind": "receipt",
            "id": task.id,
            "title": receipt.original_filename,
            "source": "mail" if str(task.id) in links else "upload",
            "inbox_message_id": links.get(str(task.id)),
            "sender_domain": None,
            "received_at": task.created_at,
        }
        for receipt, task in receipts
    ]
    items += [
        {
            "kind": "statement",
            "id": imp.id,
            "title": imp.email_subject or imp.filename,
            "source": "mail" if imp.source.startswith("email") else "upload",
            "inbox_message_id": links.get(str(imp.id)),
            "sender_domain": imp.sender_domain,
            "received_at": imp.created_at,
        }
        for imp in statements
    ]
    items += [
        {
            "kind": "statement_import",
            "id": imp.id,
            "title": imp.filename,
            "source": "upload",
            "inbox_message_id": None,
            "sender_domain": None,
            "received_at": imp.created_at,
        }
        for imp in bank_statements
    ]
    items.sort(key=lambda i: i["received_at"], reverse=True)
    return items[:RETRY_CAP]


async def count_locked(session: AsyncSession, user_id: uuid.UUID) -> int:
    return len(await list_locked(session, user_id))


# ------------------------------------------------------------------ receipts


async def _locked_receipt(
    session: AsyncSession, user_id: uuid.UUID, task_id: uuid.UUID, *, skip_locked: bool = False
) -> tuple[Receipt, AITask] | None:
    stmt = (
        select(Receipt, AITask)
        .join(AITask, AITask.id == Receipt.ai_task_id)
        .where(AITask.id == task_id, AITask.user_id == user_id, Receipt.needs_password.is_(True))
        .with_for_update(of=Receipt, skip_locked=skip_locked)
    )
    row = (await session.execute(stmt)).first()
    return None if row is None else (row[0], row[1])


async def _open_receipt(session: AsyncSession, receipt: Receipt, task: AITask, attempt: str) -> Path | None:
    """Try ``attempt`` on a locked receipt. On success: unprotected copy written, rows rewired and
    the task re-queued (nothing committed). Returns the old protected file to delete after the
    commit, or None when the password is wrong."""
    src = Path(receipt.file_path).resolve() if receipt.file_path else None
    if src is None or not _inside_receipts(src) or not await asyncio.to_thread(src.is_file):
        raise Invalid("The file is no longer available")
    dst = _copy_path(src)
    try:
        outcome = await asyncio.to_thread(_open_copy, str(src), str(dst), attempt)
    except Exception as exc:  # noqa: BLE001 - corrupt or unsupported PDF
        logger.warning("locked receipt %s: unreadable (%s)", task.id, exc.__class__.__name__)
        raise Invalid("The PDF could not be read") from None
    if outcome != _OPENED:
        return None
    receipt.file_path = str(dst)
    receipt.needs_password = False
    receipt.is_password_protected = True
    receipt.password_used = "entered"
    # Fresh start: the worker processes the unprotected copy like any new receipt.
    task.parsed_result = None
    task.status = "queued"
    task.model, task.ocr_text, task.queued_at = "ocr", None, func.now()  # the DB clock, as claim_next uses
    task.confidence = None
    task.error_message = None
    task.claimed_by = None
    task.processed_at = None
    task.matched_transaction_id = None
    return src


async def _drop_copy(copy: Path | None) -> None:
    if copy is not None:
        await asyncio.to_thread(copy.unlink, True)


async def unlock_receipt(
    session: AsyncSession, user_id: uuid.UUID, task_id: uuid.UUID, password: str, remember: bool
) -> bool:
    """Returns ``remembered``. A wrong password counts toward the shared hourly limit."""
    now = datetime.now(timezone.utc)
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtext('unlock:' || :uid))"), {"uid": str(user_id)})
    try:
        await inv._unlock_gate(session, user_id, now)
    except inv.InvestmentError as exc:
        raise _wrap(exc) from None
    found = await _locked_receipt(session, user_id, task_id)
    if found is None:
        raise NotFound("Document not found")
    receipt, task = found
    attempt = _attempt_of(password)
    copy = _copy_path(Path(receipt.file_path).resolve()) if receipt.file_path else None
    try:
        old = await _open_receipt(session, receipt, task, attempt)
        if old is None:
            await inv._record_unlock_failure(session, user_id, now)  # commits; releases the locks
            raise Invalid("Wrong password")
        remembered = False
        if remember:
            try:
                remembered = await secrets_service.upsert_secret(session, user_id, _kind_of(attempt), "receipt", attempt)
            except secrets_service.SecretError:
                remembered = False
        await session.commit()
    except BaseException:
        await _drop_copy(copy)  # never leave an unprotected copy no row points at
        raise
    await inv.remove_file(old)
    return remembered


async def discard_receipt(session: AsyncSession, user_id: uuid.UUID, task_id: uuid.UUID) -> None:
    found = await _locked_receipt(session, user_id, task_id)
    if found is None:
        raise NotFound("Document not found")
    receipt, task = found
    stored, receipt.file_path = receipt.file_path, None
    receipt.needs_password = False
    task.parsed_result = {
        **(task.parsed_result or {}),
        "dismissed": True,
        "dismissed_at": datetime.now(timezone.utc).isoformat(),
        "dismissed_by": "user",
        "dismiss_reason": "user",
    }
    await session.commit()
    if stored:
        await inv.remove_file(stored)


# ------------------------------------------------------------------ bank statement imports


async def _locked_statement_import(
    session: AsyncSession, user_id: uuid.UUID, import_id: uuid.UUID, *, skip_locked: bool = False
) -> StatementImport | None:
    return (
        await session.execute(
            select(StatementImport)
            .where(
                StatementImport.id == import_id, StatementImport.user_id == user_id, StatementImport.status == "needs_password"
            )
            .with_for_update(skip_locked=skip_locked)
        )
    ).scalar_one_or_none()


async def _open_statement_import(session: AsyncSession, imp: StatementImport, attempt: str) -> Path | None:
    """Try ``attempt`` on a locked bank statement. On success the unprotected copy is written and the import is
    filled from it (its page tasks queued); nothing committed. Returns the old protected file to delete after
    the commit, or None when the password is wrong."""
    src = Path(imp.file_path).resolve() if imp.file_path else None
    if src is None or not _inside_receipts(src) or not await asyncio.to_thread(src.is_file):
        raise Invalid("The file is no longer available")
    dst = _copy_path(src)
    try:
        outcome = await asyncio.to_thread(_open_copy, str(src), str(dst), attempt)
    except Exception as exc:  # noqa: BLE001 - corrupt or unsupported PDF
        logger.warning("locked statement import %s: unreadable (%s)", imp.id, exc.__class__.__name__)
        raise Invalid("The PDF could not be read") from None
    if outcome != _OPENED:
        return None
    try:
        await statements_service.fill_unlocked(session, imp, dst)
    except statements_service.StatementImportError as exc:
        await _drop_copy(dst)
        raise Invalid(str(exc)) from None
    except BaseException:
        await _drop_copy(dst)
        raise
    return src


async def unlock_statement_import(
    session: AsyncSession, user_id: uuid.UUID, import_id: uuid.UUID, password: str, remember: bool
) -> tuple[bool, str]:
    """(remembered, the import's status). A wrong password counts toward the shared hourly limit."""
    now = datetime.now(timezone.utc)
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtext('unlock:' || :uid))"), {"uid": str(user_id)})
    try:
        await inv._unlock_gate(session, user_id, now)
    except inv.InvestmentError as exc:
        raise _wrap(exc) from exc
    imp = await _locked_statement_import(session, user_id, import_id)
    if imp is None:
        raise NotFound("Document not found")
    attempt = _attempt_of(password)
    copy = _copy_path(Path(imp.file_path).resolve()) if imp.file_path else None
    try:
        old = await _open_statement_import(session, imp, attempt)
        if old is None:
            await inv._record_unlock_failure(session, user_id, now)  # commits; releases the locks
            raise Invalid("Wrong password")
        remembered = False
        if remember:
            try:
                remembered = await secrets_service.upsert_secret(session, user_id, _kind_of(attempt), "statement", attempt)
            except secrets_service.SecretError:
                remembered = False
        state = imp.status
        await session.commit()
    except BaseException:
        await _drop_copy(copy)  # never leave an unprotected copy no row points at
        raise
    await inv.remove_file(old)
    return remembered, state


async def unlock_statement_batch(
    session: AsyncSession, user_id: uuid.UUID, batch_id: uuid.UUID, password: str, remember: bool
) -> dict:
    """Try one password on every locked PDF of a statement batch. Counts as ONE attempt toward the hourly limit,
    and only when it opens none of them (a password that fits some files was right). Files it does not open stay
    locked. One transaction: a file that cannot be read is left out, the others still open."""
    now = datetime.now(timezone.utc)
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtext('unlock:' || :uid))"), {"uid": str(user_id)})
    try:
        await inv._unlock_gate(session, user_id, now)
    except inv.InvestmentError as exc:
        raise _wrap(exc) from exc
    known = (
        await session.execute(
            select(StatementImport.id, StatementImport.status).where(
                StatementImport.user_id == user_id, StatementImport.batch_id == batch_id
            )
        )
    ).all()
    if not known:
        raise NotFound("Batch not found")
    waiting = sorted(i for i, state in known if state == "needs_password")
    attempt = _attempt_of(password)
    opened: list[uuid.UUID] = []
    locked: list[uuid.UUID] = []
    olds: list[Path] = []
    copies: list[Path | None] = []
    wrong = 0
    try:
        for import_id in waiting:
            imp = await _locked_statement_import(session, user_id, import_id)
            if imp is None:
                continue
            copy = _copy_path(Path(imp.file_path).resolve()) if imp.file_path else None
            try:
                async with session.begin_nested():  # a file that fails leaves no half-filled import behind
                    old = await _open_statement_import(session, imp, attempt)
            except DocumentError:
                await _drop_copy(copy)
                locked.append(import_id)
                continue
            if old is None:
                wrong += 1
                locked.append(import_id)
                continue
            opened.append(import_id)
            olds.append(old)
            copies.append(copy)
        if waiting and not opened:
            if wrong:
                await inv._record_unlock_failure(session, user_id, now)  # one attempt for the call; commits
                raise Invalid("Wrong password")
            raise Invalid("The PDFs could not be read")
        remembered = False
        if remember and opened:
            try:
                remembered = await secrets_service.upsert_secret(session, user_id, _kind_of(attempt), "statement", attempt)
            except secrets_service.SecretError:
                remembered = False
        await session.commit()
    except BaseException:
        for copy in copies:
            await _drop_copy(copy)  # never leave an unprotected copy no row points at
        raise
    for old in olds:
        await inv.remove_file(old)
    return {"opened": opened, "locked": locked, "remembered": remembered}


async def discard_statement_import(session: AsyncSession, user_id: uuid.UUID, import_id: uuid.UUID) -> None:
    if await _locked_statement_import(session, user_id, import_id) is None:
        raise NotFound("Document not found")
    try:
        await statements_service.discard_import(session, user_id, import_id)
    except statements_service.NotFound:
        raise NotFound("Document not found") from None
    except statements_service.StatementImportError as exc:
        raise Conflict(str(exc)) from None


# ------------------------------------------------------------------ statements


async def _open_statement(session: AsyncSession, imp: HoldingImport, attempt: str) -> Path | None:
    """Try ``attempt`` on a locked statement; same success path as ``unlock_import`` (nothing
    committed). Returns the stored file to delete after the commit, or None when it stays locked."""
    path = Path(imp.file_path).resolve() if imp.file_path else None
    if path is None or not _inside_receipts(path) or not await asyncio.to_thread(path.is_file):
        return None
    try:
        parsed = await asyncio.to_thread(statement_parser.parse_statement_pdf, str(path), [("entered", attempt)])
    except Exception as exc:  # noqa: BLE001
        logger.warning("locked statement %s: unreadable (%s)", imp.id, exc.__class__.__name__)
        return None
    if parsed.locked:
        return None
    await inv.create_statement_imports(
        session,
        imp.user_id,
        parsed,
        source=imp.source,
        filename=imp.filename,
        subject=imp.email_subject or "",
        file_path=None,
        fallback_as_of=imp.as_of,
        sender_domain=imp.sender_domain,
        existing=imp,
    )
    imp.file_path = None
    return path


# ------------------------------------------------------------------ the two endpoints' entry points


async def unlock(
    session: AsyncSession, user_id: uuid.UUID, kind: str, doc_id: uuid.UUID, password: str, remember: bool
) -> dict:
    if kind == "statement":
        try:
            imp, remembered = await inv.unlock_import(session, user_id, doc_id, password, remember)
        except inv.InvestmentError as exc:
            raise _wrap(exc) from None
        state = imp.status
    elif kind == "receipt":
        remembered = await unlock_receipt(session, user_id, doc_id, password, remember)
        state = "queued"
    elif kind == "statement_import":
        remembered, state = await unlock_statement_import(session, user_id, doc_id, password, remember)
    else:
        raise NotFound("Document not found")
    also = 0
    if remember:
        also = await retry_waiting(session, user_id, _attempt_of(password))
    return {"kind": kind, "id": doc_id, "status": state, "remembered": remembered, "also_unlocked": also}


async def discard(session: AsyncSession, user_id: uuid.UUID, kind: str, doc_id: uuid.UUID) -> None:
    if kind == "statement":
        try:
            await inv.discard_import(session, user_id, doc_id)
        except inv.InvestmentError as exc:
            raise _wrap(exc) from None
    elif kind == "receipt":
        await discard_receipt(session, user_id, doc_id)
    elif kind == "statement_import":
        await discard_statement_import(session, user_id, doc_id)
    else:
        raise NotFound("Document not found")


# ------------------------------------------------------------------ retry on a saved password


async def retry_waiting(session: AsyncSession, user_id: uuid.UUID, password: str) -> int:
    """Try one new password against every document of this user still waiting (at most RETRY_CAP).
    Those that open go through the normal pipeline. These tries never count as failures. Logs
    counts only. Never raises: the password is already saved by the time this runs."""
    if not password:
        return 0
    opened = 0
    try:
        waiting = await list_locked(session, user_id)
        for item in waiting[:RETRY_CAP]:
            if item["kind"] == "receipt":
                found = await _locked_receipt(session, user_id, item["id"], skip_locked=True)
                if found is None:
                    continue
                copy = _copy_path(Path(found[0].file_path).resolve()) if found[0].file_path else None
                try:
                    old = await _open_receipt(session, found[0], found[1], password)
                    if old is not None:
                        await session.commit()
                        await inv.remove_file(old)
                        opened += 1
                except DocumentError:
                    await session.rollback()
                except BaseException:
                    await session.rollback()
                    await _drop_copy(copy)
                    raise
                else:
                    if old is None:
                        await session.rollback()
                continue
            elif item["kind"] == "statement_import":
                locked = await _locked_statement_import(session, user_id, item["id"], skip_locked=True)
                if locked is None:
                    continue
                try:
                    old = await _open_statement_import(session, locked, password)
                except DocumentError:
                    await session.rollback()
                    continue
            else:
                imp = (
                    await session.execute(
                        select(HoldingImport)
                        .where(HoldingImport.id == item["id"], HoldingImport.user_id == user_id)
                        .where(HoldingImport.status == "needs_password")
                        .with_for_update(skip_locked=True)
                    )
                ).scalar_one_or_none()
                if imp is None:
                    continue
                old = await _open_statement(session, imp, password)
            if old is None:
                await session.rollback()  # releases the row lock
                continue
            await session.commit()
            await inv.remove_file(old)
            opened += 1
    except Exception as exc:  # noqa: BLE001
        await session.rollback()
        logger.warning("retry of waiting documents stopped (%s)", exc.__class__.__name__)
    logger.info("saved password retried against waiting documents: %d opened", opened)
    return opened
