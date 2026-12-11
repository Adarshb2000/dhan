"""Bulk statement upload (Phase 22). No FastAPI types here.

A batch is the statement imports that share a ``batch_id`` (no batch table): one user, one account. Each file is an
ordinary import (``service``), so a file can still be opened on its own page. What a batch adds is one combined
preview (rows grouped by file, repeated rows across the files of the upload marked), one column editor per group of
files with the same header, and one "Add all" that applies every pending import in ONE database transaction.

Applying goes through ``service._apply_one``, the same function the single-file path uses. Every query is scoped by
user_id; a batch id of another user finds nothing (404). File names, cell contents and passwords are never logged.
"""

import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import date
from decimal import Decimal
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import duplicates as dup
from app.investments import service as inv_service
from app.models import Account, StatementImport, User
from app.statements import parser, service

MAX_FILES = 24

Reader = Callable[[int], Awaitable[bytes]]  # reads at most that many bytes of one upload


async def _imports(session: AsyncSession, user_id: uuid.UUID, batch_id: uuid.UUID, *, lock: bool = False) -> list[StatementImport]:
    stmt = service._loaded(
        select(StatementImport).where(StatementImport.user_id == user_id, StatementImport.batch_id == batch_id)
    ).order_by(StatementImport.id)
    if lock:  # in id order, so two requests on one batch cannot wait for each other
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return list((await session.execute(stmt)).scalars().all())


def _first_day(imp: StatementImport) -> str:
    """The earliest row date of an import: files are added oldest statement first."""
    return min((r["date"] for r in imp.rows if r["skip"] is None), default="9999-12-31")


def _in_order(imports: list[StatementImport]) -> list[StatementImport]:
    return sorted(imports, key=lambda i: (_first_day(i), i.created_at, i.id))


# ------------------------------------------------------------------ creating


def _problem(filename: str, error: str, *, import_id: uuid.UUID | None = None, already_added: bool = False) -> dict:
    return {"id": import_id, "filename": (filename or "statement")[:255], "error": error, "already_added": already_added}


async def create_batch(
    session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID, uploads: list[tuple[str, Reader]]
) -> dict:
    """One import per usable file, all with a new batch id. A file that cannot be taken (type, size, unreadable) is
    listed with its error and does not fail the others. Two files with the same content make one import. A file
    already added for this account is listed as such; one still waiting joins this batch. At least one usable file,
    else ValidationError."""
    if not 1 <= len(uploads) <= MAX_FILES:
        raise service.ValidationError(f"Choose between 1 and {MAX_FILES} files.")
    await service.get_account(session, user_id, account_id)  # a bad account fails the whole request
    batch_id = uuid.uuid4()
    taken: set[uuid.UUID] = set()
    problems: list[dict] = []
    for filename, read in uploads:
        content = await read(parser.MAX_FILE_BYTES + 1)  # one file in memory at a time
        try:
            imp, _ = await service.create_import(session, user_id, account_id, filename, content, batch_id)
            import_id, in_batch = imp.id, imp.batch_id == batch_id
        except service.StatementImportError as exc:
            await session.rollback()
            problems.append(_problem(filename, str(exc)))
            continue
        if import_id in taken:
            problems.append(_problem(filename, "The same file is in this upload twice."))
        elif not in_batch:
            problems.append(_problem(filename, "Already added.", import_id=import_id, already_added=True))
        else:
            taken.add(import_id)
    if not taken:
        if problems and all(p["already_added"] for p in problems):
            raise service.ValidationError("These statements are already added.")
        raise service.ValidationError("None of these files could be read. Use CSV, Excel or PDF files of up to 10 MB.")
    return await batch_view(session, user_id, batch_id, extra=problems)


# ------------------------------------------------------------------ the combined preview


def _repeats_of_earlier_files(ordered: list[tuple[StatementImport, dict[int, uuid.UUID]]]) -> dict[uuid.UUID, dict[int, dict]]:
    """{import id: {line: {import_id, line}}}: rows that repeat a row an earlier file of the batch will add (the same
    amount and direction, a day within one, and the same reference or the same payee: the rules ``find_duplicates``
    applies to the account's own transactions). Each earlier row matches one later row only, references first."""
    pool: dict[tuple[str, Decimal], list[tuple[uuid.UUID, dict, date]]] = defaultdict(list)  # rows that will be added
    found: dict[uuid.UUID, dict[int, dict]] = {}
    for imp, existing in ordered:
        todo = [r for r in imp.rows if r["skip"] is None and r["line"] not in existing]
        by_reference, by_description = [], []
        for position, row in enumerate(todo):
            day = date.fromisoformat(row["date"])
            references = service.row_references(row["reference"], row["description"])
            key = (row["direction"], Decimal(row["amount"]))
            for index, (_, earlier, earlier_day) in enumerate(pool.get(key, [])):
                gap = abs((earlier_day - day).days)
                if gap > service.DUPLICATE_DAYS:
                    continue
                payee = service.merchant_of(earlier["description"])  # what the transaction made from that row is called
                if service.reference_matches(references, payee, service._notes(earlier)):
                    by_reference.append((gap, position, key, index))
                else:
                    overlap = service.description_overlap(row["description"], payee)
                    if overlap:
                        by_description.append((gap, -overlap, position, key, index))
        mine: dict[int, dict] = {}
        used: set[tuple] = set()
        for candidates in (sorted(by_reference), sorted(by_description)):
            for *_, position, key, index in candidates:
                line = todo[position]["line"]
                if line in mine or (key, index) in used:
                    continue
                earlier_import, earlier_row, _ = pool[key][index]
                mine[line] = {"import_id": earlier_import, "line": earlier_row["line"]}
                used.add((key, index))
        found[imp.id] = mine
        for row in todo:
            if row["line"] not in mine:
                pool[(row["direction"], Decimal(row["amount"]))].append((imp.id, row, date.fromisoformat(row["date"])))
    return found


def _group_key(imp: StatementImport) -> object:
    """Files share a column editor when their header reads the same AND sits on the same row: the mapping carries
    the header row, so files with a different number of lines above the header cannot share one. No header
    row found (no signature): the file is its own group."""
    return (imp.layout_signature, imp.mapping.get("header_row")) if imp.layout_signature else imp.id


def _group_source(members: list[StatementImport]) -> str:
    sources = {m.mapping_source for m in members}
    return "user" if "user" in sources else ("saved" if "saved" in sources else "detected")


async def batch_view(session: AsyncSession, user_id: uuid.UUID, batch_id: uuid.UUID, *, extra: list[dict] | None = None) -> dict:
    """The whole batch. Processing PDFs are refreshed first (as the single page does)."""
    imports = await _imports(session, user_id, batch_id)
    if not imports:
        raise service.NotFound("Batch not found")
    account_id = imports[0].account_id
    for imp in imports:
        if imp.status == "processing":
            await service.refresh_processing(session, user_id, imp.id)
    imports = _in_order([i for i in await _imports(session, user_id, batch_id) if i.status != "discarded"])
    account_name = (await session.execute(select(Account.name).where(Account.id == account_id))).scalar_one_or_none()
    existing = {imp.id: await service.existing_duplicates(session, imp) for imp in imports}
    repeats = _repeats_of_earlier_files([(i, existing[i.id]) for i in imports if i.status == "pending_review"])
    views = {
        imp.id: await service.import_view(
            session, imp, duplicates=existing[imp.id], internal=repeats.get(imp.id), account_name=account_name
        )
        for imp in imports
    }
    files = [
        {
            "id": imp.id,
            "filename": imp.filename,
            "file_type": imp.file_type,
            "status": imp.status,
            "row_count": imp.row_count,
            "mapping_source": imp.mapping_source,
            "pages": views[imp.id]["pages"],
            "error": None,
            "already_added": False,
            **{k: views[imp.id][k] for k in ("counts", "model_rows", "repeated", "preview", "duplicates", "skipped", "date_from", "date_to", "message", "added")},
        }
        for imp in imports
    ] + list(extra or [])
    groups: dict[object, list[StatementImport]] = {}
    for imp in imports:
        if imp.status == "pending_review" and imp.cells:
            groups.setdefault(_group_key(imp), []).append(imp)
    layouts = [
        {
            "signature": members[0].layout_signature,
            "columns": views[members[0].id]["columns"],
            "mapping": members[0].mapping,
            "mapping_source": _group_source(members),
            "import_ids": [m.id for m in members],
        }
        for members in groups.values()
    ]
    pending = [i for i in imports if i.status == "pending_review"]
    applied = [i for i in imports if i.status == "applied"]
    counted = [views[i.id]["counts"] for i in pending + applied]
    return {
        "batch_id": batch_id,
        "account_id": account_id,
        "account_name": account_name,
        "files": files,
        "layouts": layouts,
        "totals": {
            "files": len(imports),
            "pending": len(pending),
            "applied": len(applied),
            "new": sum(c["new"] for c in counted),
            "duplicate": sum(c["duplicate"] for c in counted),
            "repeated": sum(views[i.id]["repeated"] for i in pending + applied),
            "skipped": sum(c["skipped"] for c in counted),
            "added": sum(views[i.id]["added"] or 0 for i in applied),
            "deposits": sum(views[i.id]["deposits"] for i in applied),
        },
        "blocked": [
            {"id": i.id, "filename": i.filename, "reason": i.status} for i in imports if i.status in ("processing", "needs_password")
        ],
    }


# ------------------------------------------------------------------ changing the batch


async def update_batch_mapping(
    session: AsyncSession, user_id: uuid.UUID, batch_id: uuid.UUID, signature: str | None, import_id: uuid.UUID | None, data: dict
) -> None:
    """The same columns for every pending import of one group. One import failing validation fails the call and
    changes nothing. Commits."""
    imports = await _imports(session, user_id, batch_id, lock=True)
    if not imports:
        raise service.NotFound("Batch not found")
    pending = _in_order([i for i in imports if i.status == "pending_review"])  # the order the page lists them in
    if import_id is not None:
        target = next((i for i in imports if i.id == import_id), None)
        if target is None:
            raise service.NotFound("Import not found")
        group = [i for i in pending if _group_key(i) == _group_key(target)] if target in pending else [target]
    elif signature:
        matching = [i for i in pending if i.layout_signature == signature]
        if not matching:
            raise service.NotFound("Columns not found")
        if len({_group_key(i) for i in matching}) > 1:
            raise service.ValidationError("These columns fit more than one group of files: say which file they are for.")
        group = matching
    else:
        raise service.ValidationError("Say which files these columns are for.")
    account = await service.get_account(session, user_id, group[0].account_id)
    shown = group[0].mapping.get("unsigned_as")  # what the editor showed for the group
    for imp in group:
        # Each file keeps the Dr/Cr reading it was given unless the user changed that setting.
        own = {**data, "unsigned_as": imp.mapping.get("unsigned_as")} if data.get("unsigned_as") == shown else data
        try:
            service.set_mapping(imp, account, own)
        except service.StatementImportError as exc:
            raise type(exc)(f"{imp.filename}: {exc}") from exc
    await session.commit()


async def discard_file(session: AsyncSession, user_id: uuid.UUID, batch_id: uuid.UUID, import_id: uuid.UUID) -> None:
    found = (
        await session.execute(
            select(StatementImport.id).where(
                StatementImport.id == import_id, StatementImport.user_id == user_id, StatementImport.batch_id == batch_id
            )
        )
    ).scalar_one_or_none()
    if found is None:
        raise service.NotFound("Import not found")
    await service.discard_import(session, user_id, import_id)


async def require_batch(session: AsyncSession, user_id: uuid.UUID, batch_id: uuid.UUID) -> None:
    """NotFound unless this user has imports in the batch (another user's batch id finds nothing)."""
    count = (
        await session.execute(
            select(func.count()).select_from(StatementImport).where(StatementImport.user_id == user_id, StatementImport.batch_id == batch_id)
        )
    ).scalar_one()
    if not count:
        raise service.NotFound("Batch not found")


async def apply_batch(session: AsyncSession, user: User, batch_id: uuid.UUID) -> None:
    """Add every pending file, oldest statement first, in ONE database transaction: all of them or none. Refused
    (409, naming the files) while a file is still being read or needs its password. Calling it again once everything
    is applied changes nothing. Commits."""
    await require_batch(session, user.id, batch_id)
    for imp_id in (
        await session.execute(
            select(StatementImport.id).where(
                StatementImport.user_id == user.id, StatementImport.batch_id == batch_id, StatementImport.status == "processing"
            )
        )
    ).scalars().all():
        await service.refresh_processing(session, user.id, imp_id)  # a last page may have finished since the preview
    await dup.lock_user(session, user.id)  # before any import row lock, like the single path
    imports = [i for i in await _imports(session, user.id, batch_id, lock=True) if i.status != "discarded"]
    waiting = [i for i in imports if i.status in ("processing", "needs_password")]
    if waiting:
        names = ", ".join(i.filename for i in _in_order(waiting))
        raise service.Conflict(
            f"These files are still being read or need their password: {names}. Unlock them, or remove them, then add."
        )
    pending = _in_order([i for i in imports if i.status == "pending_review"])
    stored: list[Path] = []
    if pending:
        account = await service.get_account(session, user.id, pending[0].account_id)
        for imp in pending:
            try:
                path = await service._apply_one(session, user, imp, account)
            except service.StatementImportError as exc:
                raise type(exc)(f"{imp.filename}: {exc}") from exc
            if path:
                stored.append(path)
    await session.commit()
    for path in stored:
        await inv_service.remove_file(path)


async def approve_batch(session: AsyncSession, user_id: uuid.UUID, batch_id: uuid.UUID) -> int:
    """Confirm every pending transaction of the batch's imports (and only theirs)."""
    imports = await _imports(session, user_id, batch_id, lock=True)
    if not imports:
        raise service.NotFound("Batch not found")
    return await service.approve_imports(session, user_id, [i.id for i in imports])
