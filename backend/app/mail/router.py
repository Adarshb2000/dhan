"""Mail endpoints. Thin layer: logic lives in service.py."""

import base64
import hmac
import logging
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.schemas import MailKeyOut
from app.config import settings
from app.database import get_db
from app.dependencies import get_active_user
from app.ai import limits, order_mail
from app.mail import importer, keys, service
from app.mail.schemas import AddressOut, CursorOut, ChunkOut, DeleteAllRequest, ImportLimitsOut, ImportOut, ImportStart, MessageOut, MessagePage, OutcomeOut, RawOut
from app.models import User

logger = logging.getLogger(__name__)
router = APIRouter()

# The Cloudflare Worker matches this text exactly to tell "no such user" (reject for good) from any other 404.
UNKNOWN_RECIPIENT_DETAIL = "Unknown recipient"


@router.get("/address", response_model=AddressOut)
async def address(user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)) -> AddressOut:
    if not service.mail_enabled():
        return AddressOut(enabled=False)
    return _address_out(await service.get_or_create_alias(session, user.id))


@router.get("/address/current", response_model=AddressOut)
async def current_address(user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)) -> AddressOut:
    """Read only: the active address, or ``address: null`` when there is none yet. Unlike GET /address it never
    creates one, so a page that only shows the status (Sync data) does not make an address by being opened."""
    if not service.mail_enabled():
        return AddressOut(enabled=False)
    alias = await service._active_alias(session, user.id)
    return _address_out(alias) if alias is not None else AddressOut(enabled=True)


@router.post("/address/rotate", response_model=AddressOut)
async def rotate_address(
    user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> AddressOut:
    if not service.mail_enabled():
        return AddressOut(enabled=False)
    return _address_out(await service.rotate_alias(session, user.id))


def _address_out(alias) -> AddressOut:
    domain = settings.mail_domain.strip().lower().rstrip(".")
    return AddressOut(enabled=True, address=f"{alias.local_part}@{domain}", local_part=alias.local_part, domain=domain)


@router.get("/key", response_model=MailKeyOut | None)
async def mail_key(user: User = Depends(get_active_user)) -> MailKeyOut | None:
    wrapped = keys.wrapped_form(user)
    return MailKeyOut(**wrapped) if wrapped else None


def _b64(data: bytes) -> str:
    return base64.b64encode(bytes(data)).decode()


def _message_out(msg, task, user: User, waiting: set[str], finding: set, order_states: dict) -> MessageOut:
    locked = msg.key_id != user.mail_key_id
    outcome = service.outcome_of(task, waiting)
    return MessageOut(
        id=msg.id,
        received_at=msg.received_at,
        size_bytes=msg.size_bytes,
        kind=msg.kind,
        status=msg.status,
        locked=locked,
        meta_sealed=None if locked else _b64(msg.meta_sealed),
        outcome=OutcomeOut(**outcome) if outcome else None,
        summary=service.summary_of(msg.kind, msg.status, task, waiting, order_states.get(task.id) if task is not None else None),
        transport_tls=msg.transport_tls,
        source=msg.source,
        task_id=task.id if task is not None else None,
        can_find_payment=task is not None and task.id in finding,
    )


@router.get("/messages/{message_id}", response_model=MessageOut)
async def get_message(
    message_id: uuid.UUID, user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> MessageOut:
    from app.ai import processing  # noqa: PLC0415

    try:
        msg, task = await service.get_message(session, user, message_id)
    except service.MessageNotFound:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Message not found") from None
    waiting = await service.locked_receipt_task_ids(session, user.id, [task])
    finding = await processing.find_payment_flags(session, user.id, [task]) if task is not None else set()
    order_states = await order_mail.states(session, user.id, [task]) if task is not None else {}
    return _message_out(msg, task, user, waiting, finding, order_states)


@router.get("/messages", response_model=MessagePage)
async def list_messages(
    before: datetime | None = None,
    before_id: uuid.UUID | None = None,
    limit: int = Query(default=50, ge=1, le=100),
    user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> MessagePage:
    if (before is None) != (before_id is None):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="before and before_id go together"
        )
    rows, cursor = await service.list_messages(
        session, user, (before, before_id) if before is not None else None, limit
    )
    waiting = await service.locked_receipt_task_ids(session, user.id, [t for _, t in rows])
    from app.ai import processing  # noqa: PLC0415  (processing imports the mail service)

    tasks = [t for _, t in rows if t is not None]
    finding = await processing.find_payment_flags(session, user.id, tasks) if tasks else set()
    order_states = await order_mail.states(session, user.id, tasks)
    items = [_message_out(msg, task, user, waiting, finding, order_states) for msg, task in rows]
    return MessagePage(
        items=items, next_cursor=CursorOut(before=cursor[0], before_id=cursor[1]) if cursor else None
    )


@router.get("/messages/{message_id}/raw", response_model=RawOut)
async def raw_message(
    message_id: uuid.UUID, user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> RawOut:
    try:
        sealed, transport_tls = await service.get_raw_sealed(session, user, message_id)
        return RawOut(raw_sealed=_b64(sealed), transport_tls=transport_tls)
    except service.MessageNotFound:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Message not found") from None
    except service.MessageLocked:
        raise HTTPException(
            status_code=status.HTTP_410_GONE, detail="This message was sealed to a key that was replaced"
        ) from None


@router.delete("/messages/{message_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_message(
    message_id: uuid.UUID, user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> Response:
    try:
        await service.delete_message(session, user, message_id)
    except service.MessageNotFound:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Message not found") from None
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/messages", status_code=status.HTTP_204_NO_CONTENT)
async def delete_all_messages(
    data: DeleteAllRequest, user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> Response:
    await service.delete_all_messages(session, user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --------------------------------------------------------------------------- import old mail


def _import_out(row) -> ImportOut:
    out = ImportOut.model_validate(row)
    out.uploaded_bytes = importer.uploaded_bytes(row)
    return out


@router.get("/imports/limits", response_model=ImportLimitsOut)
async def import_limits(user: User = Depends(get_active_user)) -> ImportLimitsOut:
    """What one import may hold, for the page to check the chosen files before sending."""
    return ImportLimitsOut(
        max_bytes=limits.mail_import_max_bytes(),
        max_messages=limits.mail_import_max_messages(),
        max_mbox_files=importer.MAX_MBOX_FILES,
        max_eml_files=importer.MAX_EML_FILES,
    )


@router.post("/imports", response_model=ImportOut, status_code=status.HTTP_201_CREATED)
async def start_import(
    data: ImportStart, user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> ImportOut:
    """Declare an upload (up to 50 .mbox files, one .zip, or up to 500 .eml files, with their sizes). The files follow in chunks
    (PUT .../files/{n}) and POST .../complete queues the job."""
    if not service.mail_enabled():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Mail is not enabled")
    try:
        row = await importer.start_import(
            session, user, data.kind, [f.size for f in data.files], data.total_bytes, limits.mail_import_max_bytes()
        )
    except importer.NoMailKey:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Open Inbox, Connect email first") from None
    except importer.ImportBusy:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="An import is already running") from None
    except importer.BadUpload as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.reason) from None
    except importer.NotEnoughDisk as exc:
        raise HTTPException(
            status_code=status.HTTP_507_INSUFFICIENT_STORAGE,
            detail=f"Not enough free disk space: the import needs about {importer.fmt_bytes(exc.needed)} free",
        ) from None
    except importer.UploadTooLarge as exc:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"The files add up to {importer.fmt_bytes(exc.total or 0)}; the limit is "
            f"{importer.fmt_bytes(exc.limit or 0)} (MAIL_IMPORT_MAX_BYTES)",
        ) from None
    return _import_out(row)


@router.put("/imports/{import_id}/files/{n}", response_model=ChunkOut)
async def put_chunk(
    import_id: uuid.UUID,
    n: int,
    request: Request,
    offset: int = Query(ge=0),
    user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
):
    """One chunk (at most 16 MiB) of file n, appended at ``offset``. A wrong offset is 409 with the size
    the server has, so the client can carry on from there."""
    limit = limits.MAIL_IMPORT_CHUNK_MAX
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="Chunk too large")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="Chunk too large")
        chunks.append(chunk)
    try:
        stored = await importer.append_chunk(session, user.id, import_id, n, offset, b"".join(chunks))
    except importer.ImportNotFound:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Import not found") from None
    except importer.WrongState:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This import is not accepting files") from None
    except importer.UploadTooLarge:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="More data than declared") from None
    except importer.OffsetMismatch as exc:
        return JSONResponse({"detail": "Wrong offset", "size": exc.size}, status_code=status.HTTP_409_CONFLICT)
    return ChunkOut(size=stored)


@router.post("/imports/{import_id}/complete", response_model=ImportOut, status_code=status.HTTP_202_ACCEPTED)
async def complete_import(
    import_id: uuid.UUID, user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> ImportOut:
    try:
        return _import_out(await importer.complete_import(session, user.id, import_id))
    except importer.ImportNotFound:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Import not found") from None
    except importer.WrongState:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This import is not accepting files") from None
    except importer.BadUpload:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="The upload is not complete") from None


@router.get("/imports", response_model=list[ImportOut])
async def list_imports(user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)) -> list[ImportOut]:
    return [_import_out(r) for r in await importer.list_imports(session, user.id)]


@router.get("/imports/{import_id}", response_model=ImportOut)
async def get_import(
    import_id: uuid.UUID, user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> ImportOut:
    try:
        return _import_out(await importer.get_import(session, user.id, import_id))
    except importer.ImportNotFound:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Import not found") from None


@router.post("/imports/{import_id}/cancel", response_model=ImportOut)
async def cancel_import(
    import_id: uuid.UUID, user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> ImportOut:
    try:
        return _import_out(await importer.cancel_import(session, user.id, import_id))
    except importer.ImportNotFound:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Import not found") from None
    except importer.NotCancellable:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This import has already finished") from None


# --------------------------------------------------------------------------- Cloudflare inbound


@router.post("/inbound", include_in_schema=False)
async def inbound(
    request: Request,
    rcpt_query: str | None = Query(default=None, alias="rcpt"),
    rcpt_header: str | None = Header(default=None, alias="rcpt"),
    token: str | None = Header(default=None, alias="X-Paisa-Inbound-Token"),
    session: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Raw RFC 822 bytes from a Cloudflare Email Worker. Authenticated by a shared token, not a user."""
    expected = settings.mail_inbound_token
    if not expected:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Inbound mail is not configured")
    if not token or not hmac.compare_digest(token.encode(), expected.encode()):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    rcpt = rcpt_query or rcpt_header
    if not rcpt:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="rcpt is required")

    limit = settings.mail_max_bytes
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="Message too large")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="Message too large")
        chunks.append(chunk)
    try:
        result = await service.ingest_raw(session, rcpt, b"".join(chunks), source="cloudflare")
    except service.MailDisabled:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Mail is not enabled") from None
    except service.UnknownRecipient:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=UNKNOWN_RECIPIENT_DETAIL) from None
    except service.TooLarge:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="Message too large") from None
    if result.duplicate:
        return JSONResponse({"status": "duplicate"}, status_code=status.HTTP_200_OK)
    return JSONResponse({"status": "accepted"}, status_code=status.HTTP_202_ACCEPTED)
