"""Investments business logic. No FastAPI types here.

Holdings are snapshots (what is held now). Prices are global end-of-day rows.
Every query on user data is scoped by user_id. Money is Decimal throughout and
is quantised only at the output.
"""

import asyncio
import hashlib
import logging
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts import numbers
from app.currency.service import RateUnavailable, get_rate
from app.config import settings
from app.investments import contract_note, parsing, prices, statement_parser, trades
from app.models import Account, AITask, Holding, HoldingImport, HoldingTrade, JobRun, SecurityPrice
from app.secrets import crypto as secrets_crypto
from app.secrets import service as secrets_service

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")
HOLDINGS_CURRENCY = "INR"
STALE_AFTER_DAYS = 5
TWO_DP = Decimal("0.01")
ZERO = Decimal(0)


class InvestmentError(Exception):
    pass


class NotFound(InvestmentError):
    """Mapped to 404."""


class ValidationError(InvestmentError):
    """Mapped to 422."""


class Conflict(InvestmentError):
    """Mapped to 409."""


class RateLimited(InvestmentError):
    """Mapped to 429."""


def today_ist(now: datetime | None = None) -> date:
    return (now or datetime.now(timezone.utc)).astimezone(IST).date()


def _q2(value: Decimal) -> Decimal:
    return value.quantize(TWO_DP, rounding=ROUND_HALF_UP)


# --- guards ---------------------------------------------------------------


async def get_brokerage_account(session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID) -> Account:
    """404 if not the caller's; 422 if it is not an active brokerage account."""
    account = (
        await session.execute(select(Account).where(Account.id == account_id, Account.user_id == user_id))
    ).scalar_one_or_none()
    if account is None:
        raise NotFound("Account not found")
    if account.type != "brokerage":
        raise ValidationError("Holdings can only be attached to a brokerage account")
    if not account.is_active:
        raise ValidationError("Account is not active")
    return account


# --- imports ----------------------------------------------------------------


async def _current_holdings(session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID) -> list[Holding]:
    result = await session.execute(
        select(Holding).where(Holding.user_id == user_id, Holding.account_id == account_id).order_by(Holding.name, Holding.isin)
    )
    return list(result.scalars().all())


def _dec(value) -> Decimal | None:
    return None if value is None else Decimal(value)


def compute_diff(current: list[Holding], rows: list[dict]) -> dict:
    now_by_isin = {h.isin: h for h in current}
    snapshot = {r["isin"]: r for r in rows}
    added, changed = [], []
    for isin, row in snapshot.items():
        held = now_by_isin.get(isin)
        if held is None:
            added.append(row)
            continue
        new_qty, new_cost = Decimal(row["quantity"]), _dec(row["avg_cost"])
        kept = new_cost is None and held.avg_cost is not None  # a row without a cost keeps the stored one
        if kept:
            new_cost = held.avg_cost
        if held.quantity != new_qty or held.avg_cost != new_cost:
            changed.append(
                {
                    "isin": isin,
                    "symbol": row.get("symbol") or held.symbol,
                    "name": row["name"],
                    "old_quantity": held.quantity,
                    "new_quantity": new_qty,
                    "old_avg_cost": held.avg_cost,
                    "new_avg_cost": new_cost,
                    "avg_cost_kept": kept,
                }
            )
    removed = [
        {"isin": h.isin, "symbol": h.symbol, "name": h.name, "quantity": h.quantity, "avg_cost": h.avg_cost}
        for isin, h in now_by_isin.items()
        if isin not in snapshot
    ]
    return {"added": added, "changed": changed, "removed": removed}


async def import_view(session: AsyncSession, imp: HoldingImport, remembered: bool | None = None) -> dict:
    current = await _current_holdings(session, imp.user_id, imp.account_id) if imp.account_id else []
    return {
        **_summary(imp),
        "remembered": remembered,
        "diff": compute_diff(current, imp.rows),
    }


def _summary(imp: HoldingImport) -> dict:
    return {
        "id": imp.id,
        "account_id": imp.account_id,
        "source": imp.source,
        "filename": imp.filename,
        "as_of": imp.as_of,
        "status": imp.status,
        "created_at": imp.created_at,
        "applied_at": imp.applied_at,
        "row_count": len(imp.rows),
        "warnings": imp.warnings,
        "email_subject": imp.email_subject,
        "section_label": imp.section_label,
    }


async def list_imports(
    session: AsyncSession, user_id: uuid.UUID, status: str | None = None, limit: int = 50
) -> list[dict]:
    stmt = select(HoldingImport).where(HoldingImport.user_id == user_id)
    if status:
        if status not in ("pending_review", "applied", "discarded", "needs_password"):
            raise ValidationError("Unknown status")
        stmt = stmt.where(HoldingImport.status == status)
    stmt = stmt.order_by(HoldingImport.created_at.desc(), HoldingImport.id.desc()).limit(min(limit, 50))
    return [_summary(i) for i in (await session.execute(stmt)).scalars().all()]


async def _keep_held_unresolved(
    session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID, result: parsing.ParseResult
) -> None:
    """A symbol no list could place that matches a holding already in the account keeps that holding
    unchanged: it must not look like a sale just because a download failed."""
    by_symbol: dict[str, Holding] = {}
    for h in await _current_holdings(session, user_id, account_id):
        if h.symbol:
            ident = h.symbol.strip().upper()
            by_symbol.setdefault(ident, h)
            by_symbol.setdefault(parsing.KITE_SUFFIX.sub("", ident), h)
    present = {r.isin for r in result.rows}
    for p in result.unresolved:
        ident = (p.symbol or p.name).strip().upper()
        h = by_symbol.get(ident) or by_symbol.get(parsing.KITE_SUFFIX.sub("", ident))
        if h is None or h.isin in present:
            continue
        present.add(h.isin)
        result.rows.append(
            parsing.ParsedRow(
                isin=h.isin,
                symbol=h.symbol or "",
                name=h.name,
                asset_class=h.asset_class,
                quantity=h.quantity,
                avg_cost=h.avg_cost,
            )
        )
        result.warnings.append(f"{p.label}: not resolved, your existing holding is kept unchanged")


async def create_import(
    session: AsyncSession,
    user_id: uuid.UUID,
    account_id: uuid.UUID,
    filename: str,
    content: bytes,
    as_of: date | None,
) -> HoldingImport:
    account_client_id = (await get_brokerage_account(session, user_id, account_id)).client_id
    if len(content) > parsing.MAX_FILE_BYTES:
        raise ValidationError("File is larger than 5 MB")
    today = today_ist()
    as_of = as_of or today
    if as_of > today:
        raise ValidationError("as_of cannot be in the future")
    try:
        raw = parsing.read_holdings_file(filename, content)
        maps = None
        if raw.pending:
            await session.commit()  # end the read transaction before the slow downloads
            maps = await prices.symbol_maps(today)
        result = parsing.finalize_holdings(raw, maps)
    except parsing.ParseError as exc:
        raise ValidationError(str(exc)) from exc
    if result.unresolved:
        await _keep_held_unresolved(session, user_id, account_id, result)
    if result.client_id and account_client_id and result.client_id != account_client_id:
        result.warnings.append(
            f"The file names client ID {result.client_id}, but this account is {account_client_id}. Check the account."
        )
    imp = HoldingImport(
        user_id=user_id,
        account_id=account_id,
        source=result.source,
        filename=(filename or "upload")[:255],
        as_of=as_of,
        status="pending_review",
        rows=[r.as_json() for r in result.rows],
        warnings=result.warnings[:200],
    )
    session.add(imp)
    await session.commit()
    await session.refresh(imp)
    return imp


async def get_import(session: AsyncSession, user_id: uuid.UUID, import_id: uuid.UUID, *, lock: bool = False) -> HoldingImport:
    stmt = select(HoldingImport).where(HoldingImport.id == import_id, HoldingImport.user_id == user_id)
    if lock:
        stmt = stmt.with_for_update()
    imp = (await session.execute(stmt)).scalar_one_or_none()
    if imp is None:
        raise NotFound("Import not found")
    return imp


async def apply_import(
    session: AsyncSession,
    user_id: uuid.UUID,
    import_id: uuid.UUID,
    force: bool = False,
    account_id: uuid.UUID | None = None,
) -> HoldingImport:
    """Replace the account's holdings with the snapshot, in one transaction. A statement section
    that matched no account needs ``account_id`` (an active brokerage account of the user)."""
    imp = await get_import(session, user_id, import_id, lock=True)
    if imp.status != "pending_review":
        raise Conflict(f"Import is already {imp.status}")
    target = account_id or imp.account_id
    if target is None:
        raise ValidationError("Choose the brokerage account to apply this statement to")
    await get_brokerage_account(session, user_id, target)
    imp.account_id = target
    if not imp.rows:  # never, not even with force: an empty snapshot would remove every holding
        raise ValidationError("This statement has no holdings; applying it would empty the account")
    await trades.lock_account(session, imp.account_id)
    snapshot = await trades.latest_snapshot(session, user_id, imp.account_id)
    newest = snapshot.as_of if snapshot is not None else None
    if newest is not None and imp.as_of < newest and not force:
        raise Conflict(f"Import is older than the current holdings ({newest.isoformat()}); use force to apply anyway")
    isins = [r["isin"] for r in imp.rows]
    await session.execute(
        delete(Holding).where(
            Holding.user_id == user_id, Holding.account_id == imp.account_id, Holding.isin.notin_(isins)
        )
    )
    if imp.rows:
        stmt = pg_insert(Holding).values(
            [
                {
                    "id": uuid.uuid4(),
                    "user_id": user_id,
                    "account_id": imp.account_id,
                    "isin": r["isin"],
                    "symbol": r["symbol"],
                    "name": r["name"],
                    "asset_class": r["asset_class"],
                    "quantity": Decimal(r["quantity"]),
                    "avg_cost": _dec(r["avg_cost"]),
                    "as_of": imp.as_of,
                    "import_id": imp.id,
                }
                for r in imp.rows
            ]
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["account_id", "isin"],
            set_={
                # A statement row without a name carries the bare ISIN: keep the stored name/symbol.
                "symbol": func.coalesce(func.nullif(stmt.excluded.symbol, stmt.excluded.isin), Holding.symbol),
                "name": func.coalesce(func.nullif(stmt.excluded.name, stmt.excluded.isin), Holding.name),
                "asset_class": stmt.excluded.asset_class,
                "quantity": stmt.excluded.quantity,
                # A row without a cost (a statement) must not erase the cost already held.
                "avg_cost": func.coalesce(stmt.excluded.avg_cost, Holding.avg_cost),
                "as_of": stmt.excluded.as_of,
                "import_id": stmt.excluded.import_id,
                "updated_at": func.now(),
            },
        )
        await session.execute(stmt)
    imp.status = "applied"
    imp.applied_at = datetime.now(timezone.utc)
    await session.flush()
    # The snapshot replaced the holdings: the contract-note trades dated after it are applied on top again.
    await trades.reapply_after_snapshot(session, user_id, imp.account_id, imp.as_of)
    await session.commit()
    await session.refresh(imp)
    return imp


async def discard_import(session: AsyncSession, user_id: uuid.UUID, import_id: uuid.UUID) -> HoldingImport:
    imp = await get_import(session, user_id, import_id, lock=True)
    if imp.status not in ("pending_review", "needs_password"):
        raise Conflict(f"Import is already {imp.status}")
    imp.status = "discarded"
    stored, imp.file_path = imp.file_path, None  # a locked statement's file is not kept after discard
    await session.commit()
    if stored:
        await remove_file(stored)
    await session.refresh(imp)
    return imp


# --- statements from email (S4) -------------------------------------------------------


def _receipts_root() -> Path:
    return Path(settings.data_dir) / "receipts"


async def match_section_account(
    session: AsyncSession,
    user_id: uuid.UUID,
    last4: str | None,
    broker: str | None,
    client_id: str | None = None,
) -> uuid.UUID | None:
    """The single active brokerage account whose client ID equals the one in the statement (exact,
    case-insensitive); else the one whose last_four_digits equals the section's; else the single
    active brokerage account whose name contains the section's broker name; else None."""
    accounts = list(
        (
            await session.execute(
                select(Account).where(Account.user_id == user_id, Account.type == "brokerage", Account.is_active.is_(True))
            )
        ).scalars().all()
    )
    if client_id:
        hits = [a for a in accounts if a.client_id and a.client_id.upper() == client_id.upper()]
        if len(hits) == 1:
            return hits[0].id
    if last4:
        hits = [a for a in accounts if numbers.has_last_four(a, last4)]
        if len(hits) == 1:
            return hits[0].id
    if broker:
        names = BROKER_ALIASES.get(broker, (broker,))
        hits = [a for a in accounts if any(n in a.name.lower() for n in names)]
        if len(hits) == 1:
            return hits[0].id
    return None


def _apply_section(imp: HoldingImport, section, account_id, as_of: date) -> None:
    imp.account_id = account_id
    imp.rows = [r.as_json() for r in section.rows]
    imp.warnings = section.warnings[:200]
    imp.as_of = as_of
    imp.section_label = section.label
    imp.status = "pending_review"


async def create_statement_imports(
    session: AsyncSession,
    user_id: uuid.UUID,
    parsed: "statement_parser.StatementResult",
    *,
    source: str,
    filename: str,
    subject: str,
    file_path: str | None,
    fallback_as_of: date,
    sender_domain: str | None = None,
    existing: HoldingImport | None = None,
) -> list[HoldingImport]:
    """One pending_review import per parsed section. ``existing`` (an unlocked needs_password
    import) is reused for the first section; the rest become siblings. Flushes, never commits."""
    as_of = min(parsed.as_of or fallback_as_of, today_ist())
    out: list[HoldingImport] = []
    for i, section in enumerate(parsed.sections):
        account_id = await match_section_account(
            session, user_id, section.last4, section.broker, parsed.client_id if len(parsed.sections) == 1 else None
        )
        if i == 0 and existing is not None:
            imp = existing
        else:
            imp = HoldingImport(
                user_id=user_id,
                source=source,
                filename=(filename or "statement.pdf")[:255],
                email_subject=(subject or None) and subject[:255],
                file_path=file_path,
                sender_domain=sender_domain,
                rows=[],
                warnings=[],
                as_of=as_of,
            )
            session.add(imp)
        _apply_section(imp, section, account_id, as_of)
        out.append(imp)
    await session.flush()
    return out


async def create_locked_import(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    source: str,
    filename: str,
    subject: str,
    file_path: str,
    as_of: date,
    sender_domain: str | None = None,
) -> HoldingImport:
    imp = HoldingImport(
        user_id=user_id,
        account_id=None,
        source=source,
        filename=(filename or "statement.pdf")[:255],
        email_subject=(subject or None) and subject[:255],
        file_path=file_path,
        sender_domain=sender_domain,
        as_of=as_of,
        status="needs_password",
        rows=[],
        warnings=[],
    )
    session.add(imp)
    await session.flush()
    return imp


BROKER_ALIASES = {"nextbillion": ("groww", "nextbillion"), "groww": ("groww", "nextbillion")}
async def remove_file(path: Path | str) -> None:
    """Best effort: delete a stored statement, only a regular file inside the receipts directory.
    Logs the error class only."""
    try:
        target = Path(path).resolve()
        if not target.is_relative_to(_receipts_root().resolve()) or not await asyncio.to_thread(target.is_file):
            return
        await asyncio.to_thread(target.unlink, True)
    except OSError as exc:
        logger.warning("could not delete stored statement (%s)", exc.__class__.__name__)


UNLOCK_LIMIT = 10
UNLOCK_WINDOW = timedelta(hours=1)


async def _unlock_gate(session: AsyncSession, user_id: uuid.UUID, now: datetime) -> None:
    used = (
        await session.execute(
            select(func.count())
            .select_from(JobRun)
            .where(JobRun.name.like(f"unlock:{user_id}:%"), JobRun.last_run_at > now - UNLOCK_WINDOW)
        )
    ).scalar_one()
    if used >= UNLOCK_LIMIT:
        raise RateLimited("Too many wrong passwords. Try again later.")


async def _record_unlock_failure(session: AsyncSession, user_id: uuid.UUID, now: datetime) -> None:
    """Sliding window of UNLOCK_LIMIT failures per hour: each failure takes one expired slot. One
    commit at the end, so the caller's advisory lock is held until the failure is visible."""
    not_after = now - UNLOCK_WINDOW
    for slot in range(UNLOCK_LIMIT):
        stmt = pg_insert(JobRun).values(name=f"unlock:{user_id}:{slot}", last_run_at=now)
        stmt = stmt.on_conflict_do_update(
            index_elements=["name"], set_={"last_run_at": stmt.excluded.last_run_at}, where=JobRun.last_run_at < not_after
        ).returning(JobRun.name)
        if (await session.execute(stmt)).first() is not None:
            break
    await session.commit()


async def unlock_import(
    session: AsyncSession, user_id: uuid.UUID, import_id: uuid.UUID, password: str, remember: bool
) -> tuple[HoldingImport, bool]:
    """Open a needs_password import with the given password. The password is only ever used in
    memory here; it is persisted (encrypted) only when ``remember`` is set and storing is enabled."""
    now = datetime.now(timezone.utc)
    # Serialise this user's attempts so concurrent wrong guesses cannot exceed the limit.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('unlock:' || :uid))"), {"uid": str(user_id)}
    )
    await _unlock_gate(session, user_id, now)
    imp = await get_import(session, user_id, import_id, lock=True)
    if imp.status != "needs_password":
        raise Conflict(f"Import is already {imp.status}")
    path = Path(imp.file_path).resolve() if imp.file_path else None
    if path is None or not path.is_relative_to(_receipts_root().resolve()) or not await asyncio.to_thread(path.is_file):
        raise ValidationError("The statement file is no longer available")
    # Exactly what was typed. Only a value shaped like a PAN is upper-cased (PANs are upper case).
    attempt = password or ""
    if secrets_crypto.PAN_PATTERN.match(attempt.upper()):
        attempt = attempt.upper()
    try:
        parsed = await read_locked(imp, path, [("entered", attempt)])
    except Exception as exc:  # noqa: BLE001 — corrupt or unsupported PDF
        logger.warning("unlock of import %s: statement unreadable (%s)", import_id, exc.__class__.__name__)
        raise ValidationError("The statement could not be read") from None
    if parsed.locked:
        await _record_unlock_failure(session, user_id, now)  # commits; also releases the locks
        raise ValidationError("Wrong password")
    await finish_open(session, imp, parsed)
    imp.file_path = None  # the parsed rows live in the DB; the stored file (protected by its own PDF password) is deleted below
    remembered = False
    if remember and parsed.protected and parsed.password:
        value = parsed.password
        kind = "pan" if secrets_crypto.PAN_PATTERN.match(value) else "pdf_password"
        try:
            remembered = await secrets_service.upsert_secret(
                session, user_id, kind, (imp.sender_domain or "statement")[:60], value
            )
        except secrets_service.SecretError:
            remembered = False
    await session.commit()
    await remove_file(path)
    await session.refresh(imp)
    return imp, remembered


async def read_locked(imp: HoldingImport, path: Path, candidates: list[tuple[str, str]]):
    """Open a stored locked PDF with ``candidates``: a contract note or a statement, by the import's source."""
    reader = contract_note.parse_contract_note_pdf if imp.source == trades.SOURCE else statement_parser.parse_statement_pdf
    return await asyncio.to_thread(reader, str(path), candidates)


async def _task_for_import(session: AsyncSession, user_id: uuid.UUID, import_id: uuid.UUID) -> AITask | None:
    return (
        await session.execute(
            select(AITask)
            .where(AITask.user_id == user_id, AITask.parsed_result["holding_import_ids"].contains([str(import_id)]))
            .limit(1)
        )
    ).scalar_one_or_none()


async def _note_task(session: AsyncSession, imp: HoldingImport, reason: str, extra: dict) -> None:
    """A document that was locked is now read: its mail's Processing note says what came of it."""
    task = await _task_for_import(session, imp.user_id, imp.id)
    if task is not None:  # a locked file keeps its import, so the mail's task still lists it
        task.parsed_result = {**(task.parsed_result or {}), "unlinked_reason": reason, **extra}


async def finish_open(session: AsyncSession, imp: HoldingImport, parsed) -> None:
    """``imp`` was waiting for a password and ``parsed`` is its opened file. Statements become pending imports (one per
    section); a funds statement or an empty one is set aside; a contract note books its trades. Never commits."""
    if imp.source == trades.SOURCE:
        task = await _task_for_import(session, imp.user_id, imp.id)
        summary = await ingest_contract_note(
            session, imp.user_id, parsed, task_id=task.id if task else None,
            broker_hint=statement_parser._broker_in(imp.sender_domain or ""),
        )
        imp.rows, imp.warnings, imp.section_label = [], [], "Contract note"
        imp.status = "applied" if summary["state"] != "unreadable" else "discarded"
        imp.applied_at = datetime.now(timezone.utc)
        imp.file_path = None
        await _note_task(session, imp, "contract_note", {"contract_note": [summary]})
        return
    if parsed.funds_statement:
        imp.rows, imp.warnings, imp.status, imp.file_path = [], ["funds_statement"], "discarded", None
        await _note_task(session, imp, "funds_statement", {})
        return
    if not any(section.rows for section in parsed.sections):
        imp.rows, imp.warnings, imp.status, imp.file_path = [], ["no_holdings_found"], "discarded", None
        await _note_task(session, imp, "no_holdings", {})
        return
    await create_statement_imports(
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


def _content_key(note: "contract_note.ContractNote") -> str:
    """A note whose number could not be read is keyed by what it says (date, client code, trades), so the same note
    mailed twice still books once."""
    parts = [str(note.trade_date), note.client_code or ""]
    parts += sorted(f"{t.isin or t.symbol}|{t.side}|{t.quantity}|{t.price}" for t in note.trades)
    return "auto-" + hashlib.sha256("\n".join(parts).encode()).hexdigest()[:32]


async def ingest_contract_note(
    session: AsyncSession,
    user_id: uuid.UUID,
    note: "contract_note.ContractNote",
    *,
    task_id: uuid.UUID | None,
    broker_hint: str | None,
) -> dict:
    """Book the trades of one parsed contract note (already netted per security). Returns the summary the Processing
    page shows. Never commits. A note mailed twice books once (the unique index), and a trade dated on or before the
    account's latest snapshot is already in it."""
    summary: dict = {
        "state": "read", "trade_date": None, "account": None, "applied": 0, "held": 0, "superseded": 0,
        "duplicate": 0, "ignored": note.ignored_rows, "held_reasons": [],
    }
    if note.trades and note.trade_date is None:
        summary["state"] = "unreadable"
        return summary
    if not note.trades:
        summary["state"] = "no_trades"
        summary["trade_date"] = note.trade_date.isoformat() if note.trade_date else None
        return summary
    today = today_ist()
    summary["trade_date"] = note.trade_date.isoformat()
    note_no = (note.note_no or _content_key(note))[:60]
    maps = None
    if any(t.isin is None for t in note.trades):  # before the account lock: the symbol lists may be downloaded
        maps = await prices.symbol_maps(today)
    account_id = await match_section_account(session, user_id, None, note.broker or broker_hint, note.client_code)
    account = None
    snapshot_as_of: date | None = None
    if account_id is not None:
        account = (await session.execute(select(Account).where(Account.id == account_id))).scalar_one()
        if note.client_code and account.client_id and account.client_id.upper() != note.client_code.upper():
            account_id, account = None, None  # the broker's only account belongs to another client: ask, never guess
    if account_id is not None and account is not None:
        summary["account"] = account.name
        await trades.lock_account(session, account_id)
        snap = await trades.latest_snapshot(session, user_id, account_id)
        snapshot_as_of = snap.as_of if snap else None
    reasons: list[str] = []
    for t in note.trades:
        isin, name = t.isin, t.name
        if isin is None and maps is not None:
            hit = maps.nse.get(t.symbol) or maps.nse.get(parsing.KITE_SUFFIX.sub("", t.symbol))
            if hit:
                isin, name = hit[0], hit[1] or t.name
        row = HoldingTrade(
            user_id=user_id, account_id=account_id, isin=isin, symbol=t.symbol[:100], name=(name or t.symbol)[:255],
            trade_date=note.trade_date, side=t.side, quantity=t.quantity, price=t.price, contract_note_no=note_no,
            client_code=note.client_code, task_id=task_id, status="held",
        )
        try:
            async with session.begin_nested():
                session.add(row)
                await session.flush()
        except IntegrityError:
            summary["duplicate"] += 1
            continue
        status = await trades.place(session, row, snapshot_as_of)
        summary[status if status in ("applied", "held", "superseded") else "held"] += 1
        if status == "held" and row.reason not in reasons:
            reasons.append(row.reason or "")
    summary["held_reasons"] = reasons
    await session.flush()
    return summary


async def sweep_empty_imports(session: AsyncSession) -> int:
    """Once: discard every pending import with no rows (before 22.22 an empty statement could be offered for apply).
    Returns how many. One statement, no per-row work; the marker is claimed first so a restart never repeats it."""
    now = datetime.now(timezone.utc)
    if not await try_mark_run(session, "sweep_empty_imports:22.22", now, now - timedelta(days=36500)):
        return 0
    result = await session.execute(
        text(
            "UPDATE holding_imports SET status = 'discarded' "
            "WHERE status = 'pending_review' AND jsonb_array_length(rows) = 0"
        )
    )
    await session.commit()
    count = result.rowcount or 0
    logger.info("discarded %d empty pending holdings imports", count)
    return count


async def account_has_holdings(session: AsyncSession, account_id: uuid.UUID) -> bool:
    return (
        await session.execute(select(func.count()).select_from(Holding).where(Holding.account_id == account_id))
    ).scalar_one() > 0


# --- valuation --------------------------------------------------------------


async def _latest_prices(session: AsyncSession, isins: set[str]) -> dict[str, SecurityPrice]:
    if not isins:
        return {}
    stmt = (
        select(SecurityPrice)
        .where(SecurityPrice.isin.in_(isins))
        .distinct(SecurityPrice.isin)
        .order_by(SecurityPrice.isin, SecurityPrice.price_date.desc())
    )
    return {p.isin: p for p in (await session.execute(stmt)).scalars().all()}


class _Acc:
    def __init__(self) -> None:
        self.value = ZERO
        self.invested = ZERO
        self.gain = ZERO
        self.gain_basis = ZERO
        self.unpriced = 0

    def add(self, value, invested, gain) -> None:
        if value is None:
            self.unpriced += 1
        else:
            self.value += value
        if invested is not None:
            self.invested += invested
        if gain is not None:
            self.gain += gain
            self.gain_basis += invested

    def totals(self, rate: Decimal = Decimal(1)) -> dict:
        return {
            "value": _q2(self.value * rate),
            "invested": _q2(self.invested * rate),
            "gain": _q2(self.gain * rate),
            "gain_pct": _q2(self.gain / self.gain_basis * 100) if self.gain_basis > 0 else None,
            "unpriced": self.unpriced,
        }


def _value_holding(h: Holding, price: SecurityPrice | None, today: date) -> tuple[dict, Decimal | None, Decimal | None, Decimal | None]:
    invested = None if h.avg_cost is None else h.quantity * h.avg_cost
    value = None if price is None else h.quantity * price.close
    gain = value - invested if value is not None and invested is not None else None
    stale = price is None or (today - price.price_date).days > STALE_AFTER_DAYS
    out = {
        "id": h.id,
        "account_id": h.account_id,
        "isin": h.isin,
        "symbol": h.symbol,
        "name": h.name,
        "asset_class": h.asset_class,
        "quantity": h.quantity,
        "avg_cost": h.avg_cost,
        "invested": None if invested is None else _q2(invested),
        "price": None if price is None else price.close,
        "price_date": None if price is None else price.price_date,
        "value": None if value is None else _q2(value),
        "gain": None if gain is None else _q2(gain),
        "gain_pct": _q2(gain / invested * 100) if gain is not None and invested > 0 else None,
        "stale": stale,
    }
    return out, value, invested, gain


async def portfolio(
    session: AsyncSession,
    user_id: uuid.UUID,
    account_id: uuid.UUID | None = None,
    default_currency: str = HOLDINGS_CURRENCY,
    today: date | None = None,
) -> dict:
    today = today or today_ist()
    acc_stmt = select(Account).where(Account.user_id == user_id, Account.type == "brokerage", Account.is_active.is_(True))
    if account_id is not None:
        await get_brokerage_account(session, user_id, account_id)
        acc_stmt = acc_stmt.where(Account.id == account_id)
    accounts = list((await session.execute(acc_stmt.order_by(Account.created_at, Account.id))).scalars().all())
    holdings: list[Holding] = []
    if accounts:
        holdings = list(
            (
                await session.execute(
                    select(Holding)
                    .where(Holding.user_id == user_id, Holding.account_id.in_([a.id for a in accounts]))
                    .order_by(Holding.name, Holding.isin)
                )
            ).scalars().all()
        )
    prices = await _latest_prices(session, {h.isin for h in holdings})
    overall = _Acc()
    per_account: list[dict] = []
    trade_lists = await trades.portfolio_trades(session, user_id, [a.id for a in accounts])
    for account in accounts:
        acc = _Acc()
        rows = []
        as_of = None
        for h in (h for h in holdings if h.account_id == account.id):
            out, value, invested, gain = _value_holding(h, prices.get(h.isin), today)
            rows.append(out)
            acc.add(value, invested, gain)
            overall.add(value, invested, gain)
            as_of = h.as_of if as_of is None else max(as_of, h.as_of)
        extra = trade_lists[account.id]
        snapshot = extra["last_snapshot"]
        per_account.append(
            {
                "account_id": account.id,
                "account_name": account.name,
                "snapshot_as_of": snapshot["as_of"] if snapshot else as_of,
                "holdings": rows,
                "totals": acc.totals(),
                **extra,
            }
        )
    rate, currency, converted = Decimal(1), HOLDINGS_CURRENCY, False
    if default_currency.upper() != HOLDINGS_CURRENCY:
        try:
            rate = await get_rate(session, HOLDINGS_CURRENCY, default_currency)
            currency, converted = default_currency.upper(), True
        except RateUnavailable:
            rate = Decimal(1)  # graceful: report in INR rather than fail
    return {
        "holdings_currency": HOLDINGS_CURRENCY,
        "currency": currency,
        "converted": converted,
        "totals": overall.totals(rate),
        "accounts": per_account,
        "unassigned_trades": trade_lists["unassigned"],
    }


async def account_holdings_values(
    session: AsyncSession, user_id: uuid.UUID, account_ids: list[uuid.UUID]
) -> dict[uuid.UUID, Decimal]:
    """Priced holdings value per brokerage account (holdings currency). One pair of queries."""
    if not account_ids:
        return {}
    holdings = list(
        (
            await session.execute(
                select(Holding).where(Holding.user_id == user_id, Holding.account_id.in_(account_ids))
            )
        ).scalars().all()
    )
    prices = await _latest_prices(session, {h.isin for h in holdings})
    totals: dict[uuid.UUID, Decimal] = {a: ZERO for a in account_ids}
    for h in holdings:
        price = prices.get(h.isin)
        if price is not None:
            totals[h.account_id] += h.quantity * price.close
    return {a: _q2(v) for a, v in totals.items()}


# --- run markers / rate limit ---------------------------------------------------


async def try_mark_run(session: AsyncSession, name: str, now: datetime, not_after: datetime) -> bool:
    """Atomically record a run at ``now`` if the last run was before ``not_after``
    (or never). Commits. Returns whether this caller won the run."""
    stmt = pg_insert(JobRun).values(name=name, last_run_at=now)
    stmt = stmt.on_conflict_do_update(
        index_elements=["name"], set_={"last_run_at": stmt.excluded.last_run_at}, where=JobRun.last_run_at < not_after
    ).returning(JobRun.name)
    won = (await session.execute(stmt)).first() is not None
    await session.commit()
    return won


async def manual_refresh_gate(session: AsyncSession, user_id: uuid.UUID, now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc)
    if not await try_mark_run(session, f"prices_manual:{user_id}", now, now - timedelta(minutes=10)):
        raise RateLimited("Prices were refreshed recently. Try again in a few minutes.")
