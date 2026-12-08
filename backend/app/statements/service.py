"""Bank statement import logic. No FastAPI types here.

A file is read into cells, a mapping turns the cells into normalised rows (``parser``), the rows are checked
against the account's existing transactions (duplicates), and apply writes the new ones as ``pending_review``
transactions that Review groups by import. Every query is scoped by user_id.

Imported rows go straight into ``transactions`` in one batch: they never pass through the SMS/email pipeline,
and nothing here fires a budget alert or a notification (the app has no such hook on transaction creation;
this module must keep it that way). Statement contents (descriptions, amounts) are never logged.
"""

import hashlib
import re
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func, select, update
from sqlalchemy.orm import undefer
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.categorizer import load_leaf_paths
from app.ai.merchant_rules import income_rule_category, known_category, non_spend_reason, rule_category
from app.ai.service import _default_category_id
from app.investments import service as inv_service
from app.models import Account, AITask, StatementImport, Transaction, TransactionComponent, User
from app.statements import parser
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
        stmt = stmt.with_for_update()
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
    pool: dict[tuple[str, Decimal], list[tuple]] = defaultdict(list)
    for tx_id, when, amount, kind, source, destination, description, notes, raw in existing:
        entry = (tx_id, _tx_day(when), kind, description, notes, raw)
        amount = Decimal(amount).quantize(Decimal("0.01"))
        if source == account_id:
            pool[("debit", amount)].append(entry)
        if destination == account_id:
            pool[("credit", amount)].append(entry)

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


async def create_import(
    session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID, filename: str, content: bytes
) -> tuple[StatementImport, bool]:
    """(import, created). The same file for the same account returns the existing import; a discarded one
    is read again and reopened."""
    account = await get_account(session, user_id, account_id)
    if len(content) > parser.MAX_FILE_BYTES:
        raise TooLarge("File is larger than 10 MB")
    sha = hashlib.sha256(content).hexdigest()
    lookup = select(StatementImport).where(
        StatementImport.user_id == user_id, StatementImport.account_id == account_id, StatementImport.file_sha256 == sha
    )
    existing = (await session.execute(_loaded(lookup).with_for_update())).scalar_one_or_none()
    if existing is not None and existing.status != "discarded":
        return existing, False
    kind, cells, mapping, rows = _read(filename, content, default_unsigned(account))
    if existing is not None:  # reopen a discarded import
        existing.filename = (filename or "statement")[:255]
        existing.file_type, existing.cells, existing.mapping, existing.rows = kind, cells, mapping, rows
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
    )
    session.add(imp)
    try:
        await session.commit()
    except IntegrityError:  # the same file arrived twice at once
        await session.rollback()
        return (await session.execute(_loaded(lookup))).scalar_one(), False
    return imp, True


async def update_mapping(session: AsyncSession, user_id: uuid.UUID, import_id: uuid.UUID, data: dict) -> StatementImport:
    imp = await get_import(session, user_id, import_id, lock=True)
    if imp.status != "pending_review":
        raise Conflict(f"Import is already {imp.status}")
    account = await get_account(session, user_id, imp.account_id)
    try:
        mapping = parser.validate_mapping(data, parser.table_width(imp.cells), len(imp.cells))
    except parser.StatementError as exc:
        raise ValidationError(str(exc)) from exc
    if mapping["amount"] is None:
        mapping["unsigned_as"] = None  # only meaningful for one amount column
    elif mapping["unsigned_as"] is None:
        mapping["unsigned_as"] = parser.infer_unsigned(imp.cells, mapping, default_unsigned(account))
    rows = parser.parse_rows(imp.cells, mapping)
    _row_limit_check(rows)
    imp.mapping, imp.rows, imp.row_count = mapping, rows, _usable_count(rows)
    await session.commit()
    return imp


async def discard_import(session: AsyncSession, user_id: uuid.UUID, import_id: uuid.UUID) -> StatementImport:
    imp = await get_import(session, user_id, import_id, lock=True)
    if imp.status == "applied":
        raise Conflict("Import is already applied; discard its rows in Review instead")
    imp.status = "discarded"
    imp.cells = []  # a reopened import is read again from the file the user uploads again
    await session.commit()
    return imp


async def list_imports(session: AsyncSession, user_id: uuid.UUID) -> list[dict]:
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


async def import_view(session: AsyncSession, imp: StatementImport) -> dict:
    account_name = (await session.execute(select(Account.name).where(Account.id == imp.account_id))).scalar_one_or_none()
    applied = imp.status == "applied" and imp.result is not None
    if applied:
        duplicates = {int(line): uuid.UUID(tx) for line, tx in imp.result["duplicate_of"].items()}
    else:
        duplicates = await find_duplicates(session, imp.user_id, imp.account_id, imp.rows)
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
            "state": "duplicate" if r["line"] in duplicates else ("added" if applied else "new"),
            "duplicate_of": duplicates.get(r["line"]),
        }

    preview = [shown(r) for r in usable if r["line"] not in duplicates][:PREVIEW_ROWS]
    duplicate_rows = [shown(r) for r in usable if r["line"] in duplicates][:DUPLICATES_LISTED]
    mapping = imp.mapping
    message = None
    if imp.status == "pending_review" and not usable:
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
        "status": imp.status,
        "created_at": imp.created_at,
        "applied_at": imp.applied_at,
        "mapping": mapping,
        "columns": parser.column_labels(imp.cells, mapping.get("header_row")) if imp.cells else [],
        "counts": {"new": len(usable) - len(duplicates), "duplicate": len(duplicates), "skipped": len(skipped)},
        "preview": preview,
        "duplicates": duplicate_rows,
        "skipped": [{"line": r["line"], "text": r["description"], "reason": r["skip"]} for r in skipped[:SKIPPED_LISTED]],
        "date_from": dates[0] if dates else None,
        "date_to": dates[-1] if dates else None,
        "message": message,
        "added": imp.result["created"] if applied else None,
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
) -> tuple[dict[int, uuid.UUID], uuid.UUID | None, uuid.UUID]:
    """(category per line, income fallback, expense fallback). Rules and the user's history only, no model."""
    all_leaves = await load_leaf_paths(session, user_id)
    try:
        expense_default = await _default_category_id(session, user_id, "expense")
    except RuntimeError as exc:
        raise ValidationError("The Miscellaneous / Other category is missing. Restore it under Categories first.") from exc
    income_default = await _default_category_id(session, user_id, "income")
    chosen: dict[int, uuid.UUID] = {}
    history_budget = HISTORY_LOOKUPS
    by_merchant: dict[str, uuid.UUID | None] = {}
    for row in rows:
        description = row["description"]
        if row["direction"] == "credit":
            path = income_rule_category(all_leaves, description)
            chosen[row["line"]] = all_leaves.get(path, income_default) if path else income_default
            continue
        merchant = merchant_of(description)
        if non_spend_reason(merchant, description):
            chosen[row["line"]] = expense_default
            continue
        key = merchant.lower()
        if key not in by_merchant:
            if history_budget > 0:
                history_budget -= 1
                known = await known_category(session, user_id, all_leaves, merchant, description)
            else:
                path = rule_category(all_leaves, merchant, description)
                known = (path, "rule") if path else None
            by_merchant[key] = all_leaves.get(known[0]) if known else None
        chosen[row["line"]] = by_merchant[key] or expense_default
    return chosen, income_default, expense_default


def _notes(row: dict) -> str | None:
    """The bank's own words, kept whole: the narration, then the reference."""
    parts = [row["description"], f"Ref {row['reference']}" if row["reference"] else None]
    return "\n".join(p for p in parts if p)[:2000] or None


async def apply_import(session: AsyncSession, user: User, import_id: uuid.UUID) -> StatementImport:
    """Create one pending_review transaction per new row, in one DB transaction. Calling it again returns the
    applied import unchanged."""
    imp = await get_import(session, user.id, import_id, lock=True)
    if imp.status == "applied":
        return imp
    if imp.status != "pending_review":
        raise Conflict(f"Import is already {imp.status}")
    account = await get_account(session, user.id, imp.account_id)
    duplicates = await find_duplicates(session, user.id, imp.account_id, imp.rows)
    fresh = [r for r in imp.rows if r["skip"] is None and r["line"] not in duplicates]
    if fresh:
        categories, income_default, _ = await _categories(session, user.id, fresh)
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
                    date=datetime(when.year, when.month, when.day, tzinfo=timezone.utc),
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
                    notes=_notes(row),
                )
            )
            components.append(TransactionComponent(transaction_id=tx_id, category_id=categories[row["line"]], amount=amount))
        session.add_all(transactions)
        await session.flush()  # parents first: components reference them
        session.add_all(components)
    imp.status = "applied"
    imp.cells = []
    imp.applied_at = datetime.now(timezone.utc)
    imp.result = {
        "created": len(fresh),
        "duplicates": len(duplicates),
        "skipped": sum(1 for r in imp.rows if r["skip"] is not None),
        "duplicate_of": {str(line): str(tx) for line, tx in duplicates.items()},
    }
    await session.commit()
    return imp


# ------------------------------------------------------------------ approve all


async def approve_all(session: AsyncSession, user_id: uuid.UUID, import_id: uuid.UUID) -> int:
    """Confirm every still-pending transaction of this import (and only this import). Returns how many."""
    await get_import(session, user_id, import_id, lock=True, load=False)  # serialises with apply and a second approve-all
    ids = (
        await session.execute(
            select(Transaction.id)
            .where(
                Transaction.user_id == user_id,
                Transaction.statement_import_id == import_id,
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
    await session.commit()
    return len(ids)
