"""Import old mail from an uploaded export (an .mbox file, or up to 500 .eml files).

The upload endpoint stores the files and a ``mail_imports`` row; the ai-worker runs the job (see
run_pending). Every message goes through ``service.store_raw`` exactly like forwarded mail: sealed to
the user's current mail key, deduplicated by Message-ID, and read by the email AI task.

Nothing here logs mail content, addresses, subjects or file names.
"""

import asyncio
import fcntl
import logging
import mailbox
import os
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai import duplicates as dup
from app.ai.service import InvalidAttachment, StorageFull
from app.config import settings
from app.mail import service
from app.models import AITask, MailAlias, MailImport, User

logger = logging.getLogger("ai-worker.mail-import")

MAX_MESSAGES = 20_000
FLUSH_EVERY = 25
MBOX_NAME = "mail.mbox"
STALE_AFTER = timedelta(minutes=10)  # a running import not touched for this long is requeued (idle sweep)

REASON_TOO_LARGE = "Larger than the mail size limit"
REASON_UNREADABLE = "Could not be read"
REASON_LIMIT = "Over the 20,000 message limit"
ACTIVE = ("queued", "running")
PENDING = ("uploading",) + ACTIVE  # an import that still counts as "the one import at a time"
UPLOAD_IDLE = timedelta(hours=24)
BACKLOG_LIMIT = 50  # queued import tasks per user before the job waits for the AI worker
BACKPRESSURE_SLEEP = 5.0
REASON_KEY_CHANGED = "Your mail key changed; import again"
REASON_NO_KEY = "Connect email first, then import again"


def import_dir(user_id: uuid.UUID, import_id: uuid.UUID) -> Path:
    return Path(settings.data_dir) / "mail-imports" / str(user_id) / str(import_id)


def remove_files(user_id: uuid.UUID, import_id: uuid.UUID) -> None:
    """Blocking. Delete the import's files; drop the user's folder when it is empty."""
    directory = import_dir(user_id, import_id)
    shutil.rmtree(directory, ignore_errors=True)
    try:
        directory.parent.rmdir()
    except OSError:
        pass


# --------------------------------------------------------------------------- upload and status


class MailImportError(Exception):
    """Base for refusals the endpoint maps to a status code."""


class NoMailKey(MailImportError):
    """The user has no mail key yet (409)."""


class ImportBusy(MailImportError):
    """The user already has an upload, queued or running import (409)."""


class BadUpload(MailImportError):
    """The files are not one .mbox or up to 500 .eml, or the upload does not match what was declared (422)."""


class UploadTooLarge(MailImportError):
    """Over the total size cap, or a chunk past the declared file size (413)."""


class NotCancellable(MailImportError):
    """Already finished (409)."""


class ImportNotFound(MailImportError):
    """Missing, or owned by another user (404)."""


class WrongState(MailImportError):
    """The import is not in the uploading state (409)."""


class OffsetMismatch(MailImportError):
    """The chunk does not start where the stored file ends (409). ``size`` is where it ends."""

    def __init__(self, size: int) -> None:
        super().__init__(size)
        self.size = size


MAX_EML_FILES = 500
CHUNK_MAX = 16 * 1024 * 1024


def _private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def _file_path(user_id: uuid.UUID, import_id: uuid.UUID, kind: str, n: int) -> Path:
    return import_dir(user_id, import_id) / (MBOX_NAME if kind == "mbox" else f"{n:04d}.eml")


def uploaded_bytes(row: MailImport) -> list[int] | None:
    """Bytes stored so far per file, while the import is uploading; otherwise None."""
    if row.status != "uploading":
        return None
    out = []
    for n in range(len(row.file_sizes or [])):
        try:
            out.append(_file_path(row.user_id, row.id, row.kind, n).stat().st_size)
        except OSError:
            out.append(0)
    return out


async def _pending_import(session: AsyncSession, user_id: uuid.UUID) -> MailImport | None:
    return (
        await session.execute(select(MailImport).where(MailImport.user_id == user_id, MailImport.status.in_(PENDING)).limit(1))
    ).scalar_one_or_none()


async def start_import(session: AsyncSession, user: User, kind: str, sizes: list[int], total_bytes: int, max_bytes: int) -> MailImport:
    """Declare an upload: one .mbox, or up to 500 .eml files, with their sizes. Commits. No bytes yet."""
    if user.mail_public_key is None or user.mail_key_id is None:
        raise NoMailKey()
    if kind not in ("mbox", "eml"):
        raise BadUpload()
    if not sizes or any(n <= 0 for n in sizes) or sum(sizes) != total_bytes:
        raise BadUpload()
    if (kind == "mbox" and len(sizes) != 1) or len(sizes) > MAX_EML_FILES:
        raise BadUpload()
    if total_bytes > max_bytes:
        raise UploadTooLarge()
    await session.execute(select(User.id).where(User.id == user.id).with_for_update())  # one import at a time
    if await _pending_import(session, user.id) is not None:
        await session.rollback()
        raise ImportBusy()
    row = MailImport(
        id=uuid.uuid4(), user_id=user.id, status="uploading", kind=kind, file_sizes=sizes, total=len(sizes) if kind == "eml" else 0
    )
    session.add(row)
    await session.commit()
    try:
        await asyncio.to_thread(_private_dir, import_dir(user.id, row.id).parent.parent)
        await asyncio.to_thread(_private_dir, import_dir(user.id, row.id).parent)
        await asyncio.to_thread(_private_dir, import_dir(user.id, row.id))
    except OSError:
        await session.execute(update(MailImport).where(MailImport.id == row.id).values(status="failed", error="Could not store the upload", finished_at=datetime.now(timezone.utc)))
        await session.commit()
        raise
    return row


def _append(path: Path, offset: int, data: bytes) -> int:
    """Blocking. Append ``data`` if the file is exactly ``offset`` bytes long (under an exclusive lock, so
    two requests for the same offset cannot both write). Returns the new size; raises OffsetMismatch."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        size = os.fstat(fd).st_size
        if size != offset:
            raise OffsetMismatch(size)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        return size + len(data)
    finally:
        os.close(fd)  # also drops the lock


async def append_chunk(session: AsyncSession, user_id: uuid.UUID, import_id: uuid.UUID, n: int, offset: int, data: bytes) -> int:
    """Store one chunk of file ``n`` at ``offset``. Returns the file's new size."""
    row = await get_import(session, user_id, import_id)
    if row.status != "uploading":
        raise WrongState()
    if not 0 <= n < len(row.file_sizes):
        raise ImportNotFound()
    path = _file_path(user_id, import_id, row.kind, n)
    if offset < 0:
        raise OffsetMismatch(path.stat().st_size if path.exists() else 0)
    if offset + len(data) > row.file_sizes[n]:
        raise UploadTooLarge()
    try:
        size = await asyncio.to_thread(_append, path, offset, data)
    except FileNotFoundError:  # a cancel removed the folder while this chunk was on its way
        raise WrongState() from None
    except OSError as exc:
        if exc.errno == 28:  # ENOSPC
            raise UploadTooLarge() from None
        raise
    await session.execute(update(MailImport).where(MailImport.id == import_id).values(updated_at=datetime.now(timezone.utc)))
    await session.commit()
    return size


async def complete_import(session: AsyncSession, user_id: uuid.UUID, import_id: uuid.UUID) -> MailImport:
    """Check every file has all its declared bytes, then queue the job. Commits."""
    row = await get_import(session, user_id, import_id)
    if row.status != "uploading":
        raise WrongState()
    if uploaded_bytes(row) != list(row.file_sizes):
        raise BadUpload()
    row.status = "queued"
    row.updated_at = datetime.now(timezone.utc)
    await session.commit()
    return row


async def list_imports(session: AsyncSession, user_id: uuid.UUID) -> list[MailImport]:
    rows = await session.execute(
        select(MailImport).where(MailImport.user_id == user_id).order_by(MailImport.created_at.desc(), MailImport.id.desc()).limit(50)
    )
    return list(rows.scalars())


async def get_import(session: AsyncSession, user_id: uuid.UUID, import_id: uuid.UUID) -> MailImport:
    row = (
        await session.execute(select(MailImport).where(MailImport.id == import_id, MailImport.user_id == user_id))
    ).scalar_one_or_none()
    if row is None:
        raise ImportNotFound()
    return row


async def cancel_import(session: AsyncSession, user_id: uuid.UUID, import_id: uuid.UUID) -> MailImport:
    """Uploading or queued: cancelled and its files deleted here. Running: marked cancelled; the job stops
    after the message it is on and deletes the files."""
    row = await get_import(session, user_id, import_id)
    if row.status == "cancelled":
        return row
    if row.status not in PENDING:
        raise NotCancellable()
    not_started = row.status != "running"
    result = await session.execute(
        update(MailImport)
        .where(MailImport.id == import_id, MailImport.status.in_(PENDING))
        .values(status="cancelled", finished_at=datetime.now(timezone.utc))
    )
    await session.commit()
    if result.rowcount != 1:
        raise NotCancellable()
    await session.refresh(row)
    if not_started:
        await asyncio.to_thread(remove_files, user_id, import_id)
    return row


# --------------------------------------------------------------------------- reading messages


def _iter_files(directory: Path) -> list[Path]:
    return sorted(p for p in directory.iterdir() if p.is_file() and p.suffix == ".eml")


class _Source:
    """The messages of one import, read one at a time. ``count`` is the number of messages; ``read(i)``
    returns the raw bytes of message i, or None when it is larger than the limit."""

    def __init__(self, directory: Path) -> None:
        self.mbox: mailbox.mbox | None = None
        self.files: list[Path] = []
        self.keys: list = []
        mbox_path = directory / MBOX_NAME
        if mbox_path.is_file():
            self.mbox = mailbox.mbox(str(mbox_path), create=False)
            self.keys = list(self.mbox.iterkeys())  # offsets only; no message is loaded
        else:
            self.files = _iter_files(directory)

    @property
    def count(self) -> int:
        return len(self.keys) if self.mbox is not None else len(self.files)

    def read(self, index: int) -> bytes | None:
        limit = settings.mail_max_bytes
        if self.mbox is not None:
            key = self.keys[index]
            span = getattr(self.mbox, "_toc", {}).get(key)
            if span is not None and span[1] - span[0] > limit * 2:  # cheap check before reading it
                return None
            raw = self.mbox.get_bytes(key)
        else:
            path = self.files[index]
            if path.stat().st_size > limit:
                return None
            raw = path.read_bytes()
        return raw if len(raw) <= limit else None

    def close(self) -> None:
        if self.mbox is not None:
            self.mbox.close()


# --------------------------------------------------------------------------- the job


async def _flush(session: AsyncSession, import_id: uuid.UUID, c: dict, position: int, total: int | None = None) -> str:
    """Write the counters; return the import's current status (so a cancel is seen)."""
    values = {
        "stored": c["stored"],
        "duplicate": c["duplicate"],
        "skipped": c["skipped"],
        "skipped_reasons": dict(c["reasons"]),
        "position": position,
        "updated_at": datetime.now(timezone.utc),
    }
    if total is not None:
        values["total"] = total
    await session.execute(update(MailImport).where(MailImport.id == import_id, MailImport.status == "running").values(**values))
    await session.commit()
    # A row that is gone (the user reset their data) reads as cancelled: the job stops and drops its files.
    return (await session.execute(select(MailImport.status).where(MailImport.id == import_id))).scalar_one_or_none() or "cancelled"


async def _finish(session_maker, imp_id: uuid.UUID, user_id: uuid.UUID, status: str, error: str | None = None) -> None:
    async with session_maker() as session:
        await session.execute(
            update(MailImport)
            .where(MailImport.id == imp_id, MailImport.status == "running")
            .values(status=status, error=error, finished_at=datetime.now(timezone.utc))
        )
        await session.commit()
    await asyncio.to_thread(remove_files, user_id, imp_id)


async def _recipient(session: AsyncSession, user_id: uuid.UUID) -> service.Recipient | None:
    """The user's mail key with their newest alias (revoked or not: the alias only labels the rows).
    None when there is no key or no alias; an import never creates either."""
    user = (await session.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if user is None or user.disabled_at is not None or user.mail_public_key is None or user.mail_key_id is None:
        return None
    alias = (
        await session.execute(select(MailAlias).where(MailAlias.user_id == user_id).order_by(MailAlias.created_at.desc()).limit(1))
    ).scalar_one_or_none()
    if alias is None:
        return None
    return service.Recipient(alias_id=alias.id, user_id=user_id, public_key=bytes(user.mail_public_key), key_id=user.mail_key_id)


async def _advance(session: AsyncSession, import_id: uuid.UUID, position: int) -> str:
    """Save the position after a message; returns the import's status (so a cancel is seen)."""
    status = (
        await session.execute(
            update(MailImport)
            .where(MailImport.id == import_id, MailImport.status == "running")
            .values(position=position, updated_at=datetime.now(timezone.utc))
            .returning(MailImport.status)
        )
    ).scalar_one_or_none()
    await session.commit()
    if status is not None:
        return status
    # A row that is gone (the user reset their data) reads as cancelled: the job stops and drops its files.
    return (await session.execute(select(MailImport.status).where(MailImport.id == import_id))).scalar_one_or_none() or "cancelled"


async def _wait_for_worker(session: AsyncSession, import_id: uuid.UUID, user_id: uuid.UUID) -> bool:
    """While the user has BACKLOG_LIMIT or more queued import tasks, wait (so a big import does not bury the
    AI queue). Returns False when the import was cancelled meanwhile."""
    while True:
        queued = (
            await session.execute(
                select(func.count()).select_from(AITask).where(AITask.user_id == user_id, AITask.status == "queued", AITask.priority > 0)
            )
        ).scalar_one()
        await session.rollback()
        if queued < BACKLOG_LIMIT:
            return True
        await asyncio.sleep(BACKPRESSURE_SLEEP)
        # Touch the row so a long wait is not mistaken for a dead worker by the stale sweep; the status
        # comes back with it (a cancel, or a requeue, ends the wait).
        current = (
            await session.execute(
                update(MailImport)
                .where(MailImport.id == import_id, MailImport.status == "running")
                .values(updated_at=datetime.now(timezone.utc))
                .returning(MailImport.status)
            )
        ).scalar_one_or_none()
        await session.commit()
        if current != "running":
            return False


async def process_import(session_maker: async_sessionmaker[AsyncSession], imp_id: uuid.UUID, user_id: uuid.UUID) -> None:
    """Run one claimed (running) import to the end. Resumes at the saved position, so a restart repeats
    at most FLUSH_EVERY messages (stored ones are skipped as duplicates). Deletes the files in every outcome."""
    directory = import_dir(user_id, imp_id)
    source = None
    try:
        async with session_maker() as session:
            row = (await session.execute(select(MailImport).where(MailImport.id == imp_id))).scalar_one()
            c = {"stored": row.stored, "duplicate": row.duplicate, "skipped": row.skipped, "reasons": dict(row.skipped_reasons or {})}
            start = row.position
            recipient = await _recipient(session, user_id)
            if recipient is None:
                return await _finish(session_maker, imp_id, user_id, "failed", REASON_NO_KEY)
            if not directory.is_dir():
                return await _finish(session_maker, imp_id, user_id, "failed", "The uploaded files are gone")
            source = await asyncio.to_thread(_Source, directory)
            total = source.count
            await _flush(session, imp_id, c, start, total)

            def skip(reason: str) -> None:
                c["skipped"] += 1
                c["reasons"][reason] = c["reasons"].get(reason, 0) + 1

            done = start
            for index in range(start, total):
                if index >= MAX_MESSAGES:  # everything past the cap is counted, not read
                    over = total - index
                    c["skipped"] += over
                    c["reasons"][REASON_LIMIT] = c["reasons"].get(REASON_LIMIT, 0) + over
                    done = total
                    break
                try:
                    raw = await asyncio.to_thread(source.read, index)
                except Exception:  # noqa: BLE001 — a broken message must not stop the import
                    skip(REASON_UNREADABLE)
                else:
                    if raw is None:
                        skip(REASON_TOO_LARGE)
                    elif not await _wait_for_worker(session, imp_id, user_id):
                        break
                    else:
                        # The user's duplicate lock, then a check that this job still exists and runs: a reset of the
                        # user's data deletes the job (and the Inbox) under the same lock, so nothing is stored after it.
                        await dup.lock_user(session, user_id)
                        state = (await session.execute(select(MailImport.status).where(MailImport.id == imp_id))).scalar_one_or_none()
                        if state != "running":
                            await session.rollback()
                            break
                        try:
                            result = await service.store_raw(
                                session, recipient, raw, source="import", use_message_date=True
                            )
                        except service.TooLarge:
                            skip(REASON_TOO_LARGE)
                        except (StorageFull, InvalidAttachment) as exc:
                            await session.rollback()
                            if isinstance(exc, StorageFull):
                                await _flush(session, imp_id, c, index)
                                return await _finish(session_maker, imp_id, user_id, "failed", "Out of storage space")
                            skip(REASON_UNREADABLE)
                        except Exception as exc:  # noqa: BLE001 — class name only; the content is private
                            logger.warning("import message could not be stored: %s", exc.__class__.__name__)
                            await session.rollback()
                            skip(REASON_UNREADABLE)
                        else:
                            c["duplicate" if result.duplicate else "stored"] += 1
                done = index + 1
                if done % FLUSH_EVERY == 0:
                    current = await _flush(session, imp_id, c, done)
                    key = (await session.execute(select(User.mail_key_id).where(User.id == user_id))).scalar_one_or_none()
                    await session.rollback()
                    if current == "running" and key != recipient.key_id:  # sealed to a key that is gone now
                        return await _finish(session_maker, imp_id, user_id, "failed", REASON_KEY_CHANGED)
                else:  # position after every message; a cancel stops the import after the message just handled
                    current = await _advance(session, imp_id, done)
                if current != "running":
                    break
            status = await _flush(session, imp_id, c, done)
            if status != "running":
                if status == "cancelled":  # drop the files, keep the counters
                    await asyncio.to_thread(remove_files, user_id, imp_id)
                return  # requeued or taken over: the row keeps its files for the next run
        await _finish(session_maker, imp_id, user_id, "done")
    except Exception as exc:  # noqa: BLE001 — never lose the worker; class name only
        logger.error("mail import failed: %s", exc.__class__.__name__)
        try:
            await _finish(session_maker, imp_id, user_id, "failed", "The import stopped unexpectedly")
        except Exception:  # noqa: BLE001
            logger.error("mail import could not be marked failed")
    finally:
        if source is not None:
            source.close()


async def _claim(session: AsyncSession) -> tuple[uuid.UUID, uuid.UUID] | None:
    row = (
        await session.execute(
            select(MailImport)
            .where(MailImport.status == "queued")
            .order_by(MailImport.created_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    ids = (row.id, row.user_id)
    row.status = "running"
    row.updated_at = datetime.now(timezone.utc)
    await session.commit()
    return ids


async def requeue_running(session_maker: async_sessionmaker[AsyncSession], *, stale_only: bool) -> int:
    """Running imports whose worker is gone go back to queued. At startup (single worker) all of them;
    in the idle sweep only those not touched for STALE_AFTER."""
    stmt = update(MailImport).where(MailImport.status == "running")
    if stale_only:
        stmt = stmt.where(MailImport.updated_at < datetime.now(timezone.utc) - STALE_AFTER)
    async with session_maker() as session:
        result = await session.execute(stmt.values(status="queued", updated_at=datetime.now(timezone.utc)))
        await session.commit()
    return result.rowcount or 0


async def sweep_files(session_maker: async_sessionmaker[AsyncSession]) -> None:
    """Housekeeping: mark uploads idle for UPLOAD_IDLE as failed; delete the files of imports that are
    over (cancelled while the worker was away, failed, done) and any import folder without a row (for
    example a deleted user)."""
    now = datetime.now(timezone.utc)
    async with session_maker() as session:
        stale = (
            await session.execute(
                select(MailImport.id, MailImport.user_id).where(MailImport.status == "uploading", MailImport.updated_at < now - UPLOAD_IDLE)
            )
        ).all()
        for imp_id, user_id in stale:
            await session.execute(
                update(MailImport)
                .where(MailImport.id == imp_id, MailImport.status == "uploading")
                .values(status="failed", error="Upload not finished", finished_at=now)
            )
        await session.commit()
        rows = (await session.execute(select(MailImport.id, MailImport.user_id, MailImport.status))).all()
    keep = {(str(i), str(u)) for i, u, st in rows if st in PENDING}
    root = Path(settings.data_dir) / "mail-imports"
    if not root.is_dir():
        return
    for user_dir in [d for d in root.iterdir() if d.is_dir()]:
        for imp_dir in [d for d in user_dir.iterdir() if d.is_dir()]:
            if (imp_dir.name, user_dir.name) not in keep:  # over, or no row at all
                await asyncio.to_thread(shutil.rmtree, imp_dir, True)
        try:
            user_dir.rmdir()
        except OSError:
            pass


async def run_pending(session_maker: async_sessionmaker[AsyncSession]) -> int:
    """Claim and run queued imports one after another. Never raises (except task cancellation)."""
    ran = 0
    try:
        while True:
            async with session_maker() as session:
                claimed = await _claim(session)
            if claimed is None:
                return ran
            await process_import(session_maker, *claimed)
            ran += 1
    except Exception as exc:  # noqa: BLE001 — the scheduler must never die
        logger.error("mail import scheduling failed: %s", exc.__class__.__name__)
        return ran
