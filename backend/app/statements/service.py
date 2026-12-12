"""Bank statement import logic. No FastAPI types here.

A file is read into cells, a mapping turns the cells into normalised rows (``parser``), the rows are checked
against the account's existing transactions (duplicates), and apply writes the new ones as ``pending_review``
transactions that Review groups by import. Every query is scoped by user_id.

Imported rows go straight into ``transactions`` in one batch: they never pass through the SMS/email pipeline,
and nothing here fires a budget alert or a notification (the app has no such hook on transaction creation;
this module must keep it that way). Statement contents (descriptions, amounts) are never logged.
"""

import asyncio
import errno
import hashlib
import re
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from sqlalchemy import delete, func, inspect as sa_inspect, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import undefer
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts import numbers
from app.ai import deposits
from app.ai import duplicates as dup
from app.ai import reverse_link
from app.ai import service as ai_service
from app.accounts import cash
from app.ai import transfers
from app.ai.categorizer import load_leaf_paths
from app.ai.parsing import day_stamp, extract_rrn
from app.ai.receipt_processor import password_candidates
from app.ai.merchant_rules import income_rule_category, known_category, non_spend_reason, rule_category
from app.ai.service import _default_category_id
from app.investments import service as inv_service
from app.models import Account, AITask, StatementImport, StatementLayout, Transaction, TransactionComponent, TransactionEvidence, User
from app.secrets import service as secrets_service
from app.statements import pages as model_pages
from app.statements import parser, pdf
from app.transactions import service as tx_service

DUPLICATE_DAYS = 1
CARD_PAYMENT_DAYS = 2  # a payment into a credit card posts a day or two after the transfer
PREVIEW_ROWS = 50
DUPLICATES_LISTED = 200
SKIPPED_LISTED = 100
HISTORY_LOOKUPS = 60  # distinct merchants whose history is consulted per apply; the rest use the keyword rules
IMPORT_ACCOUNT_TYPES = ("bank", "credit_card", "wallet")
FALLBACK_DESCRIPTION = "Bank transaction"


class StatementImportError(Exception):
    pass


class NotFound(StatementImportError):
    """Mapped to 404."""


class ValidationError(StatementImportError):
    """Mapped to 422."""


class Conflict(StatementImportError):
    """Mapped to 409."""


class UnsupportedMediaType(StatementImportError):
    """Mapped to 415."""


class TooLarge(StatementImportError):
    """Mapped to 413."""


# ------------------------------------------------------------------ guards


async def get_account(session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID) -> Account:
    account = (
        await session.execute(select(Account).where(Account.id == account_id, Account.user_id == user_id))
    ).scalar_one_or_none()
    if account is None:
        raise NotFound("Account not found")
    if account.type not in IMPORT_ACCOUNT_TYPES:
        raise ValidationError("Statements can be imported into a bank, credit card or wallet account")
    if not account.is_active:
        raise ValidationError("Account is not active")
    return account


def _loaded(stmt):
    return stmt.options(undefer(StatementImport.cells), undefer(StatementImport.rows))


async def get_import(
    session: AsyncSession, user_id: uuid.UUID, import_id: uuid.UUID, *, lock: bool = False, load: bool = True
) -> StatementImport:
    """``load=False`` leaves the big JSONB columns (cells, rows) unread, for callers that never touch them."""
    stmt = select(StatementImport).where(StatementImport.id == import_id, StatementImport.user_id == user_id)
    if load:
        stmt = _loaded(stmt)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)  # a stale copy must not survive the wait
    imp = (await session.execute(stmt)).scalar_one_or_none()
    if imp is None:
        raise NotFound("Import not found")
    return imp


# ------------------------------------------------------------------ duplicates

_ALNUM = re.compile(r"[^a-z0-9]+")
_TOKEN = re.compile(r"[a-z0-9]+")
_HANDLE_DOMAIN = re.compile(r"@[a-z0-9.\-]+")  # "paytmqr@paytm": the local part names the payee, the domain only the app
_IFSC = re.compile(r"\b[a-z]{4}0[a-z0-9]{6}\b")
# Words every bank narration has, and 4-letter bank codes: they say nothing about who was paid.
_GENERIC = frozenset(
    "upi imps neft rtgs pos ach nach ecs atm int bil mmt ib mob tpt payment pay paid transfer trf txn tran transaction "
    "bank to from by for via the and ltd pvt private limited india com ref no mr mrs ms dr cr debit credit purchase "
    "online ecom wdl withdrawal deposit cash chq cheque clearing".split()
)
_BANK_CODES = frozenset(
    "hdfc icic sbin utib yesb kkbk punb barb canb ubin idib indb fdrl ibkl mahb cnrb bkid ykbl pytm airp".split()
)


def _compact(text: str | None) -> str:
    return _ALNUM.sub("", (text or "").lower())


def _tokens(text: str | None) -> set[str]:
    """The meaningful words of a narration or merchant: handles' domains, IFSC codes, channel words, bank codes,
    numbers and reference-like tokens are dropped."""
    lowered = _IFSC.sub(" ", _HANDLE_DOMAIN.sub(" ", (text or "").lower()))
    return {
        t
        for t in _TOKEN.findall(lowered)
        if len(t) >= 3 and sum(c.isdigit() for c in t) < 4 and t not in _GENERIC and t not in _BANK_CODES
    }


def description_overlap(row_description: str | None, existing: str | None) -> int:
    """How strongly a statement narration and an existing description name the same payee, 0 for not at all.
    Two shared meaningful words count. One shared word counts only when it leads the payee (the first word of the
    narration's payee or of the existing description): a shared surname ("Kumar") is not the same person."""
    shared = _tokens(row_description) & _tokens(existing)
    if len(shared) >= 2:
        return len(shared)
    if not shared:
        return 0
    (word,) = shared
    leading = (_first_word(_merchant_segment(row_description or "") or ""), _first_word(existing or ""))
    return 1 if word in leading else 0


def _first_word(text: str) -> str | None:
    words = [t for t in _TOKEN.findall(_HANDLE_DOMAIN.sub(" ", text.lower())) if t not in _GENERIC and t not in _BANK_CODES and len(t) >= 3]
    return words[0] if words else None


_LONG_NUMBER = re.compile(r"\d{8,}")


def row_references(reference: str | None, description: str | None) -> list[str]:
    """What identifies a statement row: its reference column (banks pad it with zeros) and the long numbers inside
    the narration (the UPI reference). Under six characters is too short: it collides with amounts and dates."""
    found = [_compact(reference).lstrip("0")] + [n.lstrip("0") for n in _LONG_NUMBER.findall(description or "")]
    return [r for r in dict.fromkeys(found) if len(r) >= 6]


def reference_matches(references: list[str], *texts: str | None) -> bool:
    haystacks = [_compact(t) for t in texts if t]
    return any(ref in h for ref in references for h in haystacks)


def _tx_day(value: datetime) -> date:
    """The day a transaction belongs to. The SMS and email pipelines store a bare date as UTC midnight; a real
    timestamp is a moment, and the bank statement's day is the Indian one."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    value = value.astimezone(timezone.utc)
    if value.time() == datetime.min.time():
        return value.date()
    return value.astimezone(inv_service.IST).date()


async def find_duplicates(session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID, rows: list[dict]) -> dict[int, uuid.UUID]:
    """{line: id of the existing transaction} for rows that are already in the account.

    A row is a duplicate when a non-discarded transaction on the same account has the same amount and direction
    within one day AND either carries the same reference (in its description, notes, or the SMS / email it came
    from) or names the same payee. Each existing transaction matches one row only, so two real purchases of the
    same amount on one day are not collapsed into one. Matching runs in global passes so a weak match never takes
    a transaction a stronger one needed: references first, then descriptions, the closest dates first.

    On a credit card, a credit also matches an existing transfer into the card with the same amount within two
    days whatever it is called: the payment shows on the card statement under the card's own wording.
    """
    todo = [r for r in rows if r["skip"] is None]
    if not todo:
        return {}
    account_type = (await session.execute(select(Account.type).where(Account.id == account_id))).scalar_one_or_none()
    days = [date.fromisoformat(r["date"]) for r in todo]
    pad = timedelta(days=CARD_PAYMENT_DAYS + 1)  # + 1 for the UTC / IST day shift, the real test is _tx_day below
    start = datetime.combine(min(days) - pad, datetime.min.time(), tzinfo=timezone.utc)
    end = datetime.combine(max(days) + pad + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
    text_of = func.substr(AITask.raw_input, 1, 2000)
    existing = (
        await session.execute(
            select(
                Transaction.id, Transaction.date, Transaction.total_amount, Transaction.type, Transaction.source_account_id,
                Transaction.destination_account_id, Transaction.description, Transaction.notes, text_of,
            )
            .outerjoin(AITask, (AITask.id == Transaction.ai_task_id) & (AITask.type.in_(("sms", "email"))))
            .where(
                Transaction.user_id == user_id,
                Transaction.status.in_(("confirmed", "pending_review")),
                (Transaction.source_account_id == account_id) | (Transaction.destination_account_id == account_id),
                Transaction.date >= start,
                Transaction.date < end,
            )
            .order_by(Transaction.date, Transaction.created_at, Transaction.id)
        )
    ).all()
    # The UPI references the transactions' evidence carries (the mail text itself is erased once it is processed).
    refs: dict[uuid.UUID, list[str]] = defaultdict(list)
    if existing:
        for tx_id, rrn in (
            await session.execute(
                select(TransactionEvidence.transaction_id, TransactionEvidence.rrn).where(
                    TransactionEvidence.user_id == user_id,
                    TransactionEvidence.transaction_id.in_([e[0] for e in existing]),
                    TransactionEvidence.rrn.is_not(None),
                )
            )
        ).all():
            refs[tx_id].append(rrn)
    pool: dict[tuple[str, Decimal], list[tuple]] = defaultdict(list)
    for tx_id, when, amount, kind, source, destination, description, notes, raw in existing:
        raw = " ".join([raw or "", *refs[tx_id]]) if tx_id in refs else raw
        entry = (tx_id, _tx_day(when), kind, description, notes, raw)
        amount = Decimal(amount).quantize(Decimal("0.01"))
        if source == account_id:
            pool[("debit", amount)].append(entry)
        if destination == account_id:
            pool[("credit", amount)].append(entry)

    # A message already paired as a transfer lives on as evidence of it (an SMS "payment received" of 10,000 behind a
    # transfer of 9,985): a statement row with that amount is the same movement, whatever the transfer's own amount.
    for tx_id, direction, amount, when, description, notes in (
        await session.execute(
            select(
                TransactionEvidence.transaction_id, TransactionEvidence.direction, TransactionEvidence.amount,
                TransactionEvidence.occurred_at, Transaction.description, Transaction.notes,
            )
            .join(Transaction, Transaction.id == TransactionEvidence.transaction_id)
            .where(
                TransactionEvidence.user_id == user_id,
                # the absorbed message, or the survivor's own (a card credit that became the transfer keeps its 10,000)
                (TransactionEvidence.link == "transfer_leg") | ((TransactionEvidence.link == "primary") & (Transaction.type == "transfer")),
                TransactionEvidence.account_id == account_id,
                Transaction.status.in_(("confirmed", "pending_review")),
                TransactionEvidence.occurred_at >= start,
                TransactionEvidence.occurred_at < end,
            )
        )
    ).all():
        pool[(direction, Decimal(amount).quantize(Decimal("0.01")))].append((tx_id, _tx_day(when), "transfer", description, notes, None))

    # Every (row, transaction) pair that could match, scored once.
    by_reference, by_description, by_payment = [], [], []
    for position, row in enumerate(todo):
        day = date.fromisoformat(row["date"])
        references = row_references(row["reference"], row["description"])
        for tx_id, tx_day, kind, description, notes, raw in pool.get((row["direction"], Decimal(row["amount"])), []):
            gap = abs((tx_day - day).days)
            if gap <= DUPLICATE_DAYS:
                if reference_matches(references, description, notes, raw):
                    by_reference.append((gap, position, tx_id))
                else:
                    overlap = description_overlap(row["description"], description)
                    if overlap:
                        by_description.append((gap, -overlap, position, tx_id))
            if (
                account_type == "credit_card" and row["direction"] == "credit" and kind == "transfer"
                and gap <= CARD_PAYMENT_DAYS
            ):
                by_payment.append((gap, position, tx_id))
    found: dict[int, uuid.UUID] = {}
    taken: set[uuid.UUID] = set()
    for candidates in (sorted(by_reference), sorted(by_description), sorted(by_payment)):
        for *_, position, tx_id in candidates:
            line = todo[position]["line"]
            if line in found or tx_id in taken:
                continue
            found[line] = tx_id
            taken.add(tx_id)
    return found


# ------------------------------------------------------------------ creating and reading imports


def _usable_count(rows: list[dict]) -> int:
    return sum(1 for r in rows if r["skip"] is None)


def _row_limit_check(rows: list[dict]) -> None:
    if len(rows) > parser.MAX_ROWS:
        raise ValidationError(f"This file has more than {parser.MAX_ROWS} rows. Split it by month and import each part.")


def default_unsigned(account: Account) -> str:
    """What an unsigned amount means when the file gives no hint: a card statement lists charges."""
    return "debit" if account.type == "credit_card" else "credit"


def _read(filename: str, content: bytes, unsigned: str) -> tuple[str, list[list[str]], dict, list[dict]]:
    try:
        kind, cells = parser.read_cells(filename, content)
    except parser.UnsupportedType as exc:
        raise UnsupportedMediaType(str(exc)) from exc
    except parser.StatementError as exc:
        raise ValidationError(str(exc)) from exc
    mapping = parser.detect_mapping(cells, unsigned)
    rows = parser.parse_rows(cells, mapping)
    _row_limit_check(rows)
    return kind, cells, mapping, rows


def _empty_mapping() -> dict:
    return {"header_row": None, **{f: None for f in parser.MAPPING_FIELDS}, "unsigned_as": None}


def _with_unsigned(cells: list[list[str]], mapping: dict, account: Account) -> dict:
    """A validated mapping with ``unsigned_as`` settled: only meaningful for one amount column, else inferred."""
    if mapping["amount"] is None:
        mapping["unsigned_as"] = None
    elif mapping["unsigned_as"] is None:
        mapping["unsigned_as"] = parser.infer_unsigned(cells, mapping, default_unsigned(account))
    return mapping


async def _columns_for(
    session: AsyncSession, account: Account, cells: list[list[str]], mapping: dict, rows: list[dict]
) -> tuple[dict, list[dict], str | None, str]:
    """(mapping, rows, layout signature, mapping source) for a freshly read file. When the account has a saved
    layout for this file's header it pre-fills the columns (source "saved"); it is only ever a starting point, since
    nothing is added before the user presses Add. A saved mapping that does not fit this file is ignored."""
    signature = parser.layout_signature(cells, mapping.get("header_row"))
    saved = dict(
        (
            await session.execute(
                select(StatementLayout.signature, StatementLayout.mapping).where(
                    StatementLayout.user_id == account.user_id, StatementLayout.account_id == account.id
                )
            )
        ).all()
    )
    if not saved:
        return mapping, rows, signature, "detected"
    if signature is not None:
        candidates = [(signature, {**saved[signature], "header_row": mapping["header_row"]})] if signature in saved else []
    else:  # no header row found: a saved layout whose own header row, in this file, reads the same
        candidates = [(sig, m) for sig, m in saved.items() if parser.layout_signature(cells, m.get("header_row")) == sig]
    for sig, layout in candidates:
        try:
            chosen = _with_unsigned(cells, parser.validate_mapping(layout, parser.table_width(cells), len(cells)), account)
        except parser.StatementError:
            continue
        fresh = parser.parse_rows(cells, chosen)
        if len(fresh) > parser.MAX_ROWS:
            continue
        return chosen, fresh + [r for r in rows if r.get("model") or r.get("fixed")], sig, "saved"
    return mapping, rows, signature, "detected"


async def _write_pdf(user_id: uuid.UUID, content: bytes) -> Path:
    """The upload, stored like a receipt (``receipts/{user}/{uuid}.pdf``) until the import is applied or discarded."""
    path = inv_service._receipts_root() / str(user_id) / f"{uuid.uuid4()}.pdf"
    try:
        await asyncio.to_thread(ai_service._write_receipt_file, path, content)
    except OSError as exc:
        await asyncio.to_thread(path.unlink, True)
        raise ValidationError("Out of storage space" if exc.errno == errno.ENOSPC else "The file could not be stored") from exc
    return path


async def _read_pdf(path: Path, candidates: list[tuple[str, str]]) -> pdf.PdfRead:
    try:
        return await asyncio.to_thread(pdf.read_pdf, str(path), candidates)
    except parser.StatementError as exc:
        raise ValidationError(str(exc)) from exc


def _model_skip(page: int, reason: str) -> dict:
    return {
        "line": model_pages.MODEL_LINE_BASE + page * 10000 + 9999, "date": None, "description": f"Page {page}", "reference": None,
        "amount": None, "direction": None, "balance": None, "skip": reason, "model": True, "page": page,
    }


async def _fill_pdf(session: AsyncSession, imp: StatementImport, account: Account, read: pdf.PdfRead) -> None:
    """Cells, mapping and rows from the pages the tables covered, one ``statement_page`` task for every page
    the model has to read. The import waits as ``processing`` until they are all done. Not committed."""
    plan = await asyncio.to_thread(pdf.plan, read.pages, default_unsigned(account))
    _row_limit_check(plan.rows)
    mapping, found, signature, source = await _columns_for(session, account, plan.cells, plan.mapping, plan.rows)
    rows = found + [_model_skip(n, "Not read: a statement is limited to 50 pages read by the model") for n in plan.skipped_pages]
    imp.file_type, imp.cells, imp.mapping, imp.rows = "pdf", plan.cells, mapping, rows
    imp.layout_signature, imp.mapping_source = signature, source
    imp.row_count = _usable_count(rows)
    imp.status = "processing" if plan.model_pages else "pending_review"
    await session.flush()  # the tasks reference the import
    session.add_all(
        AITask(
            user_id=imp.user_id,
            type="statement_page",
            status="queued",
            model="text" if page.text is not None else "ocr",
            raw_input=page.text,
            parsed_result={"import_id": str(imp.id), "page": page.number},
            statement_import_id=imp.id,
        )
        for page in plan.model_pages
    )


async def fill_unlocked(session: AsyncSession, imp: StatementImport, copy_path: Path) -> None:
    """A locked import whose password was found: ``copy_path`` is the unprotected copy. Reads it and fills the
    import. Raises StatementImportError. Not committed; the caller owns the files."""
    account = await get_account(session, imp.user_id, imp.account_id)
    read = await _read_pdf(copy_path, [("empty", "")])
    await _fill_pdf(session, imp, account, read)
    imp.file_path = str(copy_path)


async def _open_pdf_import(
    session: AsyncSession, imp: StatementImport, user: User, account: Account, path: Path
) -> list[Path]:
    """Try the saved passwords on a new upload. Locked: the import waits as needs_password. Opened: an unprotected
    copy replaces the file. Returns the files to delete if the caller does not commit."""
    stored = await secrets_service.stored_candidates(session, user.id)
    candidates = password_candidates(user.name, user.date_of_birth, [(pattern, pw) for pattern, pw, _ in stored])
    read = await _read_pdf(path, candidates)
    if read.locked:
        imp.file_type, imp.cells, imp.mapping, imp.rows, imp.row_count = "pdf", [], _empty_mapping(), [], 0
        imp.layout_signature, imp.mapping_source = None, "detected"
        imp.status, imp.file_path = "needs_password", str(path)
        return [path]
    files = [path]
    final = path
    if read.protected:
        from app.documents import service as documents  # noqa: PLC0415 - documents imports this module

        final = documents._copy_path(path)
        files = [path, final]
        try:
            outcome = await asyncio.to_thread(documents._open_copy, str(path), str(final), read.password or "")
        except Exception as exc:  # noqa: BLE001 - corrupt or unsupported PDF
            raise ValidationError("Could not read this PDF.") from exc
        if outcome != documents._OPENED:
            raise ValidationError("Could not read this PDF.")
        used = next((sid for _, pw, sid in stored if pw == read.password), None)
        if used is not None:
            await secrets_service.touch_used(session, user.id, used)
    await _fill_pdf(session, imp, account, read)
    imp.file_path = str(final)
    if final != path:
        await inv_service.remove_file(path)  # the original is protected by its own password; nothing points at it
        files = [final]
    return files


async def _create_pdf_import(
    session: AsyncSession, user_id: uuid.UUID, account: Account, filename: str, content: bytes, sha: str,
    existing: StatementImport | None, lookup, batch_id: uuid.UUID | None,
) -> tuple[StatementImport, bool]:
    if not content.startswith(b"%PDF-"):
        raise ValidationError("This file is not a PDF.")
    user = (await session.execute(select(User).where(User.id == user_id))).scalar_one()
    path = await _write_pdf(user_id, content)
    files = [path]
    imp = existing
    created = existing is None
    try:
        if imp is None:
            imp = StatementImport(
                user_id=user_id, account_id=account.id, filename=(filename or "statement")[:255], file_type="pdf", file_sha256=sha,
                status="pending_review", cells=[], mapping=_empty_mapping(), rows=[], row_count=0,
                batch_id=batch_id,
            )
            session.add(imp)
            await session.flush()
        else:  # a discarded import is read again
            await session.execute(delete(AITask).where(AITask.statement_import_id == imp.id))
            imp.filename = (filename or "statement")[:255]
            imp.result, imp.applied_at, imp.batch_id = None, None, batch_id
        files = await _open_pdf_import(session, imp, user, account, path)
        await session.commit()
    except IntegrityError:  # the same file arrived twice at once
        await session.rollback()
        await asyncio.gather(*(inv_service.remove_file(f) for f in files))
        return (await session.execute(_loaded(lookup))).scalar_one(), False
    except BaseException:
        await session.rollback()
        await asyncio.gather(*(inv_service.remove_file(f) for f in files))
        raise
    return imp, created


async def create_import(
    session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID, filename: str, content: bytes,
    batch_id: uuid.UUID | None = None,
) -> tuple[StatementImport, bool]:
    """(import, created). The same file for the same account returns the existing import (one still waiting joins
    ``batch_id``); a discarded one is read again and reopened."""
    account = await get_account(session, user_id, account_id)
    if len(content) > parser.MAX_FILE_BYTES:
        raise TooLarge("File is larger than 10 MB")
    try:
        is_pdf = parser.file_kind(filename) == "pdf"
    except parser.UnsupportedType as exc:
        raise UnsupportedMediaType(str(exc)) from exc
    sha = hashlib.sha256(content).hexdigest()
    lookup = select(StatementImport).where(
        StatementImport.user_id == user_id, StatementImport.account_id == account_id, StatementImport.file_sha256 == sha
    )
    existing = (await session.execute(_loaded(lookup).with_for_update())).scalar_one_or_none()
    if existing is not None and existing.status != "discarded":
        if batch_id is not None and existing.status != "applied":
            existing.batch_id = batch_id
        await session.commit()  # releases the row lock
        return existing, False
    if is_pdf:
        imp, created = await _create_pdf_import(session, user_id, account, filename, content, sha, existing, lookup, batch_id)
        return imp, created and existing is None
    kind, cells, mapping, rows = _read(filename, content, default_unsigned(account))
    mapping, rows, signature, source = await _columns_for(session, account, cells, mapping, rows)
    if existing is not None:  # reopen a discarded import
        existing.filename = (filename or "statement")[:255]
        existing.file_type, existing.cells, existing.mapping, existing.rows = kind, cells, mapping, rows
        existing.layout_signature, existing.mapping_source, existing.batch_id = signature, source, batch_id
        existing.row_count = _usable_count(rows)
        existing.status, existing.result, existing.applied_at = "pending_review", None, None
        await session.commit()
        return existing, False
    imp = StatementImport(
        user_id=user_id,
        account_id=account_id,
        filename=(filename or "statement")[:255],
        file_type=kind,
        file_sha256=sha,
        status="pending_review",
        cells=cells,
        mapping=mapping,
        rows=rows,
        row_count=_usable_count(rows),
        batch_id=batch_id,
        layout_signature=signature,
        mapping_source=source,
    )
    session.add(imp)
    try:
        await session.commit()
    except IntegrityError:  # the same file arrived twice at once
        await session.rollback()
        return (await session.execute(_loaded(lookup))).scalar_one(), False
    return imp, True


# ------------------------------------------------------------------ pages read by the model


async def _clear_page_text(session: AsyncSession, import_id: uuid.UUID) -> None:
    await session.execute(update(AITask).where(AITask.statement_import_id == import_id).values(raw_input=None))


def _failed_reason(error: str | None) -> str:
    """Short words for a skipped note; the full reason is on the task in Processing."""
    return "invalid output" if (error or "").startswith("StatementPageError") else "the model did not answer"


async def refresh_processing(session: AsyncSession, user_id: uuid.UUID, import_id: uuid.UUID) -> StatementImport:
    """The import, with the rows of finished model pages collected into it. While a page task is still queued or
    running the import stays ``processing``; once none is, it becomes ``pending_review``. A page that failed
    leaves one skipped row naming the reason, and is replaced if the page is retried and read."""
    imp = await get_import(session, user_id, import_id)
    if imp.status != "processing":
        return imp
    open_tasks = (
        await session.execute(
            select(func.count()).select_from(AITask).where(
                AITask.statement_import_id == import_id, AITask.status.in_(("queued", "processing"))
            )
        )
    ).scalar_one()
    if open_tasks:
        return imp
    imp = await get_import(session, user_id, import_id, lock=True)
    if imp.status != "processing":
        await session.commit()
        return imp
    tasks = (
        await session.execute(
            select(AITask)
            .where(AITask.statement_import_id == import_id, AITask.user_id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    if any(t.status in ("queued", "processing") for t in tasks):  # a retry slipped in
        await session.commit()
        return imp
    fresh: dict[int, list[dict]] = {}
    for task in tasks:
        parsed = dict(task.parsed_result or {})
        page = parsed.get("page")
        if not isinstance(page, int):
            continue
        if task.status == "failed":
            fresh[page] = [_model_skip(page, f"The model could not read this page ({_failed_reason(task.error_message)}).")]
        elif isinstance(parsed.get("rows"), list):
            fresh[page] = parsed.pop("rows")
            parsed["row_count"] = len(fresh[page])
            lost = int(parsed.get("dropped") or 0) + (1 if parsed.get("truncated") else 0)
            if lost:
                fresh[page].append(_model_skip(page, f"Page {page}: {lost} {'row' if lost == 1 else 'rows'} could not be read"))
            task.parsed_result = parsed  # the rows now live on the import only
    kept = [r for r in imp.rows if not (r.get("model") and r.get("page") in fresh)]
    imp.rows = kept + [row for page in sorted(fresh) for row in fresh[page]]
    imp.row_count = _usable_count(imp.rows)
    imp.status = "pending_review"
    await session.commit()
    return imp


async def _page_progress(session: AsyncSession, import_id: uuid.UUID) -> dict | None:
    counts = dict(
        (
            await session.execute(
                select(AITask.status, func.count()).where(AITask.statement_import_id == import_id).group_by(AITask.status)
            )
        ).all()
    )
    total = sum(counts.values())
    return None if not total else {"total": total, "done": counts.get("completed", 0), "failed": counts.get("failed", 0)}


def set_mapping(imp: StatementImport, account: Account, data: dict) -> None:
    """The user's columns for one pending import: validated, rows read again, the layout signature taken from the
    new header row. Not committed (the batch path changes many imports in one transaction)."""
    if imp.status != "pending_review":
        raise Conflict(f"Import is already {imp.status}")
    try:
        mapping = _with_unsigned(imp.cells, parser.validate_mapping(data, parser.table_width(imp.cells), len(imp.cells)), account)
    except parser.StatementError as exc:
        raise ValidationError(str(exc)) from exc
    rows = parser.parse_rows(imp.cells, mapping)
    _row_limit_check(rows)
    rows += [r for r in imp.rows if r.get("model") or r.get("fixed")]  # rows the model read, and pages with their own columns, do not come from this mapping
    imp.mapping, imp.rows, imp.row_count = mapping, rows, _usable_count(rows)
    imp.layout_signature, imp.mapping_source = parser.layout_signature(imp.cells, mapping["header_row"]), "user"


async def update_mapping(session: AsyncSession, user_id: uuid.UUID, import_id: uuid.UUID, data: dict) -> StatementImport:
    imp = await get_import(session, user_id, import_id, lock=True)
    set_mapping(imp, await get_account(session, user_id, imp.account_id), data)
    await session.commit()
    return imp


async def discard_import(session: AsyncSession, user_id: uuid.UUID, import_id: uuid.UUID) -> StatementImport:
    imp = await get_import(session, user_id, import_id, lock=True)
    if imp.status == "applied":
        raise Conflict("Import is already applied; discard its rows in Review instead")
    imp.status = "discarded"
    imp.cells = []  # a reopened import is read again from the file the user uploads again
    stored, imp.file_path = imp.file_path, None
    await _clear_page_text(session, imp.id)
    await session.commit()
    if stored:
        await inv_service.remove_file(stored)
    return imp


async def list_imports(session: AsyncSession, user_id: uuid.UUID) -> list[dict]:
    waiting = (
        await session.execute(
            select(StatementImport.id).where(StatementImport.user_id == user_id, StatementImport.status == "processing")
        )
    ).scalars().all()
    for import_id in waiting:
        await refresh_processing(session, user_id, import_id)
    rows = (
        await session.execute(
            select(StatementImport, Account.name)
            .join(Account, Account.id == StatementImport.account_id)
            .where(StatementImport.user_id == user_id)
            .order_by(StatementImport.created_at.desc())
            .limit(100)
        )
    ).all()
    return [
        {
            "id": imp.id,
            "account_id": imp.account_id,
            "account_name": name,
            "filename": imp.filename,
            "status": imp.status,
            "created_at": imp.created_at,
            "rows": imp.row_count,
            "added": (imp.result or {}).get("created"),
        }
        for imp, name in rows
    ]


def _money(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)


async def existing_duplicates(session: AsyncSession, imp: StatementImport) -> dict[int, uuid.UUID]:
    """{line: transaction} of the rows the account already has: remembered once applied, checked live before."""
    if imp.status == "applied" and imp.result is not None:
        return {int(line): uuid.UUID(tx) for line, tx in imp.result["duplicate_of"].items()}
    return await find_duplicates(session, imp.user_id, imp.account_id, imp.rows)


async def import_view(
    session: AsyncSession, imp: StatementImport, *, duplicates: dict[int, uuid.UUID] | None = None,
    internal: dict[int, dict] | None = None, account_name: str | None = None,
) -> dict:
    """The preview of one import. A batch passes what it already worked out: ``duplicates`` (rows the account has),
    ``internal`` ({line: {import_id, line}} rows an earlier file of the batch has) and the account's name."""
    if account_name is None:
        account_name = (await session.execute(select(Account.name).where(Account.id == imp.account_id))).scalar_one_or_none()
    applied = imp.status == "applied" and imp.result is not None
    if duplicates is None:
        duplicates = await existing_duplicates(session, imp)
    internal = internal or {}
    usable = [r for r in imp.rows if r["skip"] is None]
    skipped = [r for r in imp.rows if r["skip"] is not None]
    def shown(r: dict) -> dict:
        return {
            "line": r["line"],
            "date": r["date"],
            "description": r["description"],
            "reference": r["reference"],
            "amount": Decimal(r["amount"]),
            "direction": r["direction"],
            "balance": _money(r["balance"]),
            "state": "duplicate" if r["line"] in duplicates or r["line"] in internal else ("added" if applied else "new"),
            "duplicate_of": duplicates.get(r["line"]),
            "duplicate_in": internal.get(r["line"]),
            "low_confidence": bool(r.get("model")),
        }

    repeated = duplicates.keys() | internal.keys()
    preview = [shown(r) for r in usable if r["line"] not in repeated][:PREVIEW_ROWS]
    duplicate_rows = [shown(r) for r in usable if r["line"] in repeated][:DUPLICATES_LISTED]
    mapping = imp.mapping
    message = None
    if imp.status == "needs_password":
        message = "This PDF is locked. Enter its password under Review, Needs a password."
    elif imp.status == "pending_review" and not usable:
        message = (
            "Could not find the table in this file. Pick the header row and the columns."
            if mapping.get("header_row") is None
            else "No transactions were found with these columns."
        )
    dates = sorted(r["date"] for r in usable)
    return {
        "id": imp.id,
        "account_id": imp.account_id,
        "account_name": account_name,
        "filename": imp.filename,
        "file_type": imp.file_type,
        "batch_id": imp.batch_id,
        "mapping_source": imp.mapping_source,
        "status": imp.status,
        "created_at": imp.created_at,
        "applied_at": imp.applied_at,
        "mapping": mapping,
        "columns": parser.column_labels(imp.cells, mapping.get("header_row")) if imp.cells else [],
        "counts": {"new": len(usable) - len(repeated), "duplicate": len(duplicates), "skipped": len(skipped)},
        "repeated": len(internal),
        "model_rows": sum(1 for r in usable if r.get("model") and r["line"] not in repeated),
        "pages": await _page_progress(session, imp.id),
        "preview": preview,
        "duplicates": duplicate_rows,
        "skipped": [{"line": r["line"], "text": r["description"], "reason": r["skip"]} for r in skipped[:SKIPPED_LISTED]],
        "date_from": dates[0] if dates else None,
        "date_to": dates[-1] if dates else None,
        "message": message,
        "added": imp.result["created"] if applied else None,
        "deposits": imp.result.get("deposits", 0) if applied else 0,
    }


# ------------------------------------------------------------------ apply

_SEGMENT_SPLIT = re.compile(r"[-/|*:]+")


def _merchant_segment(description: str) -> str | None:
    """The payee out of a bank narration ("UPI-SWIGGY-swiggy@icici-ICIC0000001-430211111111-Order" is
    "SWIGGY"): the first segment that is not channel words, a number, an IFSC or a UPI handle. None when there
    is no such segment."""
    for raw in _SEGMENT_SPLIT.split(description or ""):
        segment = raw.strip()
        lower = segment.lower()
        if len(segment) < 3 or "@" in segment or _IFSC.fullmatch(lower) or sum(c.isdigit() for c in segment) >= max(4, len(segment) // 2):
            continue
        words = _TOKEN.findall(lower)
        if not words or all(w in _GENERIC or w in _BANK_CODES for w in words):
            continue
        return segment[:60]
    return None


def merchant_of(description: str) -> str:
    return _merchant_segment(description) or " ".join((description or "").split())[:60]


async def _categories(
    session: AsyncSession, user_id: uuid.UUID, rows: list[dict]
) -> tuple[dict[int, uuid.UUID], uuid.UUID | None, uuid.UUID, dict[int, str]]:
    """(category per line, income fallback, expense fallback, source per line). Rules and the user's history only,
    no model. A source is history | rule | fallback."""
    all_leaves = await load_leaf_paths(session, user_id)
    try:
        expense_default = await _default_category_id(session, user_id, "expense")
    except RuntimeError as exc:
        raise ValidationError("The Miscellaneous / Other category is missing. Restore it under Categories first.") from exc
    income_default = await _default_category_id(session, user_id, "income")
    chosen: dict[int, uuid.UUID] = {}
    sources: dict[int, str] = {}
    history_budget = HISTORY_LOOKUPS
    by_merchant: dict[str, tuple[uuid.UUID | None, str]] = {}
    for row in rows:
        description = row["description"]
        if row["direction"] == "credit":
            path = income_rule_category(all_leaves, description)
            chosen[row["line"]] = all_leaves.get(path, income_default) if path else income_default
            sources[row["line"]] = "rule" if path and path in all_leaves else "fallback"
            continue
        merchant = merchant_of(description)
        if non_spend_reason(merchant, description):
            chosen[row["line"]] = expense_default
            sources[row["line"]] = "rule"
            continue
        key = merchant.lower()
        if key not in by_merchant:
            if history_budget > 0:
                history_budget -= 1
                known = await known_category(session, user_id, all_leaves, merchant, description)
            else:
                path = rule_category(all_leaves, merchant, description)
                known = (path, "rule") if path else None
            by_merchant[key] = (all_leaves.get(known[0]), known[1]) if known and known[0] in all_leaves else (None, "fallback")
        found, how = by_merchant[key]
        chosen[row["line"]] = found or expense_default
        sources[row["line"]] = how if found else "fallback"
    return chosen, income_default, expense_default, sources


def _notes(row: dict) -> str | None:
    """The bank's own words, kept whole: the narration, then the reference."""
    parts = [row["description"], f"Ref {row['reference']}" if row["reference"] else None]
    return "\n".join(p for p in parts if p)[:2000] or None


_BARE_RRN = re.compile(r"\d{12}")
_STANDALONE_RRN = re.compile(r"(?<![\d.])\d{12}(?![\d.@A-Za-z])")


def row_rrn(row: dict) -> str | None:
    """The UPI reference of a statement row: a 12-digit reference column, else one labelled in the narration."""
    reference = (row.get("reference") or "").strip()
    if _BARE_RRN.fullmatch(reference):
        return reference
    narration = f"{row.get('description') or ''} {reference}"
    labelled = extract_rrn(narration)
    if labelled:
        return labelled
    # Bank narrations bury the reference between other fields ("UPI-SWIGGY-swiggy@ybl-YESB0YBL-430544444444-PAY"):
    # one standalone 12-digit number is the reference; two or more are ambiguous, so none is taken.
    numbers = set(_STANDALONE_RRN.findall(narration))
    return next(iter(numbers)) if len(numbers) == 1 else None


async def _record_row(
    session: AsyncSession, user_id: uuid.UUID, account: Account, import_id: uuid.UUID, row: dict,
    tx_id: uuid.UUID, link: str,
) -> None:
    """One evidence row for a statement row that created ``tx_id`` (primary) or matched it (duplicate)."""
    cand = dup.Candidate(
        user_id=user_id, kind="statement_row", amount=Decimal(row["amount"]), currency=account.currency,
        direction=row["direction"], account_id=account.id, occurred_at=day_stamp(date.fromisoformat(row["date"])),
        precision="day", time_source="statement", merchant=(row.get("description") or None), rrn=row_rrn(row),
        statement_import_id=import_id,
    )
    cand.pay_marker, cand.named_last_four = transfers.read_markers(
        f"{row.get('description') or ''} {row.get('reference') or ''}", row.get("description"), row["direction"],
        numbers.last_fours(account), whole=True,
    )
    if link == "primary":
        await dup.record_primary(session, tx_id, cand)
    else:
        session.add(dup.evidence_row(cand, tx_id, "duplicate"))
        await session.flush()


def check_appliable(imp: StatementImport) -> None:
    if imp.status == "processing":
        raise Conflict("Still reading the pages. Try again when it is done.")
    if imp.status == "needs_password":
        raise Conflict("This PDF needs its password first.")
    if imp.status != "pending_review":
        raise Conflict(f"Import is already {imp.status}")


async def _remember_layout(session: AsyncSession, imp: StatementImport) -> None:
    """The columns of an import the user added: the next upload with this header starts from them. Positions only."""
    if imp.layout_signature and parser._usable(imp.mapping):
        stmt = pg_insert(StatementLayout).values(
            user_id=imp.user_id, account_id=imp.account_id, signature=imp.layout_signature, mapping=imp.mapping
        )
        await session.execute(
            stmt.on_conflict_do_update(
                constraint="uq_statement_layouts_account_signature", set_={"mapping": stmt.excluded.mapping, "updated_at": func.now()}
            )
        )


async def _apply_one(session: AsyncSession, user: User, imp: StatementImport, account: Account) -> Path | None:
    """Create one pending_review transaction per new row of a pending import. The caller holds the user's duplicate
    lock and the import's row lock, and commits (or rolls back) afterwards. Returns the stored PDF to remove once
    the commit has happened."""
    duplicates = await find_duplicates(session, user.id, imp.account_id, imp.rows)
    fresh = [r for r in imp.rows if r["skip"] is None and r["line"] not in duplicates]
    paired = 0
    funded = 0
    if fresh:
        categories, income_default, _, category_sources = await _categories(session, user.id, fresh)
        if income_default is None and any(r["direction"] == "credit" for r in fresh):
            raise ValidationError("This statement has credits but you have no income category. Add one under Income first.")
        try:
            rate = await tx_service._resolve_exchange_rate(session, account.currency, user.default_currency, None)
        except tx_service.TransactionError as exc:
            raise ValidationError(str(exc)) from exc
        transactions, components = [], []
        for row in fresh:
            debit = row["direction"] == "debit"
            amount = Decimal(row["amount"])
            when = date.fromisoformat(row["date"])
            tx_id = uuid.uuid4()
            transactions.append(
                Transaction(
                    id=tx_id,
                    user_id=user.id,
                    date=day_stamp(when),
                    time_precision="day",
                    time_source="statement",
                    description=(merchant_of(row["description"]) or FALLBACK_DESCRIPTION)[:500],
                    total_amount=amount,
                    currency=account.currency,
                    exchange_rate=rate,
                    type="expense" if debit else "income",
                    source_account_id=account.id if debit else None,
                    destination_account_id=None if debit else account.id,
                    status="pending_review",
                    ai_source="statement",
                    statement_import_id=imp.id,
                    ai_confidence=model_pages.LOW_TRANSACTION_CONFIDENCE if row.get("model") else None,
                    category_source=category_sources[row["line"]],
                    notes=_notes(row),
                )
            )
            components.append(TransactionComponent(transaction_id=tx_id, category_id=categories[row["line"]], amount=amount))
        session.add_all(transactions)
        await session.flush()  # parents first: components reference them
        session.add_all(components)
        await session.flush()
        for row, tx in zip(fresh, transactions):
            tx_id = tx.id
            await _record_row(session, user.id, account, imp.id, row, tx_id, "primary")
            # Under the lock taken above: the other side of a move between the user's own accounts?
            settled = await transfers.settle(session, tx_id, text=f"{row['description']} {row['reference'] or ''}")
            if settled is not None and settled.record is not None:
                if settled.record.get("rule") != transfers.ATM_RULE:
                    paired += 1  # an ATM row is moved to Cash but stays a transaction of its own: it still counts as added
                continue  # absorbed into the transaction it was paired with, or now a transfer: nothing of its own to link
            if sa_inspect(tx).expired_attributes:  # an earlier failed lookup rolled its savepoint back
                await session.refresh(tx)
            # Not a move between two of the user's accounts: a fixed deposit's funding or payout (Phase 22.7)?
            link = deposits.link_debit if row["direction"] == "debit" else deposits.link_credit
            record = await link(session, tx, f"{row['description']} {row['reference'] or ''}")
            if record is not None and "closure_of" not in record:
                funded += 1
                continue  # the same transaction, now a deposit transfer
            if row["direction"] == "debit":
                if sa_inspect(tx).expired_attributes:
                    await session.refresh(tx)
                # A receipt that was read before this statement links to the row now (same DB transaction).
                await reverse_link.link_receipts(session, tx)
    swept = await deposits.sweep_awaiting(session, user.id)  # a deposit booked before this statement finds its debit
    if swept:  # counted here only when the funding row is one of this import's
        funded += (
            await session.execute(
                select(func.count()).select_from(Transaction).where(Transaction.id.in_(swept), Transaction.statement_import_id == imp.id)
            )
        ).scalar_one()
    by_line = {r["line"]: r for r in imp.rows}
    for line, tx_id in duplicates.items():  # a row the account already has: its evidence joins that transaction
        await _record_row(session, user.id, account, imp.id, by_line[line], tx_id, "duplicate")
    await _remember_layout(session, imp)
    imp.status = "applied"
    imp.cells = []
    stored, imp.file_path = imp.file_path, None
    await _clear_page_text(session, imp.id)
    imp.applied_at = datetime.now(timezone.utc)
    imp.result = {
        "created": len(fresh) - paired,
        "paired": paired,
        "deposits": funded,
        "duplicates": len(duplicates),
        "skipped": sum(1 for r in imp.rows if r["skip"] is not None),
        "duplicate_of": {str(line): str(tx) for line, tx in duplicates.items()},
    }
    return Path(stored) if stored else None


async def apply_import(session: AsyncSession, user: User, import_id: uuid.UUID) -> StatementImport:
    """Create one pending_review transaction per new row, in one DB transaction. Calling it again returns the
    applied import unchanged."""
    await refresh_processing(session, user.id, import_id)  # a last page may have finished since the preview
    # The user's duplicate lock FIRST, before the import row lock: a data reset takes the same lock and then deletes
    # this import, so the other order could deadlock. It also serialises with the worker, which books messages too.
    await dup.lock_user(session, user.id)
    imp = await get_import(session, user.id, import_id, lock=True)
    if imp.status == "applied":
        return imp
    check_appliable(imp)
    stored = await _apply_one(session, user, imp, await get_account(session, user.id, imp.account_id))
    await session.commit()
    if stored:
        await inv_service.remove_file(stored)
    return imp


# ------------------------------------------------------------------ approve all


async def approve_all(session: AsyncSession, user_id: uuid.UUID, import_id: uuid.UUID) -> int:
    """Confirm every still-pending transaction of this import (and only this import). Returns how many."""
    await get_import(session, user_id, import_id, lock=True, load=False)  # serialises with apply and a second approve-all
    return await approve_imports(session, user_id, [import_id])


async def approve_imports(session: AsyncSession, user_id: uuid.UUID, import_ids: list[uuid.UUID]) -> int:
    """Confirm the pending transactions of these imports (the caller has locked them). Commits. Returns how many."""
    ids = (
        await session.execute(
            select(Transaction.id)
            .where(
                Transaction.user_id == user_id,
                Transaction.statement_import_id.in_(import_ids),
                Transaction.status == "pending_review",
            )
            .with_for_update()
        )
    ).scalars().all()
    if ids:
        # A receipt merged into one of these keeps its record in step with the status change (as review does).
        tasks = (
            await session.execute(
                select(AITask)
                .where(
                    AITask.user_id == user_id,
                    AITask.type == "receipt",
                    AITask.matched_transaction_id.in_(ids),
                    AITask.parsed_result["merge"]["merged"].as_boolean().is_(True),
                )
                .with_for_update()
            )
        ).scalars().all()
        for task in tasks:
            parsed = dict(task.parsed_result or {})
            parsed["merge"] = {**parsed["merge"], "status_after": "confirmed", "previous_status": "confirmed"}
            task.parsed_result = parsed
        await session.execute(update(Transaction).where(Transaction.id.in_(ids)).values(status="confirmed"))
        # A pairing's own income (a deposit's interest, a card payment's reward) is never left alone in Review.
        snapshots = (
            await session.execute(select(Transaction.pair_snapshot).where(Transaction.id.in_(ids), Transaction.pair_snapshot.is_not(None)))
        ).scalars().all()
        rewards = [uuid.UUID(s["reward_tx_id"]) for s in snapshots if isinstance(s, dict) and s.get("reward_tx_id")]
        if rewards:
            await session.execute(
                update(Transaction).where(Transaction.id.in_(rewards), Transaction.user_id == user_id, Transaction.status == "pending_review")
                .values(status="confirmed")
            )
        await cash.recompute_user(session, user_id)  # an ATM row moved to Cash counts once the statement is approved
    await session.commit()
    return len(ids)
