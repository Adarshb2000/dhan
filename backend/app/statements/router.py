"""Bank statement import endpoints. Thin layer — logic lives in service.py."""

import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_active_user
from app.documents import service as documents
from app.models import User
from app.statements import batch, parser, service
from app.statements.schemas import (
    ApproveAllOut,
    BatchMappingIn,
    BatchOut,
    BatchUnlockIn,
    BatchUnlockOut,
    ImportOut,
    ImportSummary,
    MappingIn,
)

router = APIRouter()

_STATUS = {
    service.NotFound: status.HTTP_404_NOT_FOUND,
    service.ValidationError: status.HTTP_422_UNPROCESSABLE_ENTITY,
    service.Conflict: status.HTTP_409_CONFLICT,
    service.UnsupportedMediaType: status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
    service.TooLarge: status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
}


def _http(exc: service.StatementImportError) -> HTTPException:
    return HTTPException(status_code=_STATUS.get(type(exc), status.HTTP_400_BAD_REQUEST), detail=str(exc))


@router.post("/imports", response_model=ImportOut, status_code=status.HTTP_201_CREATED)
async def create_import(
    response: Response,
    account_id: uuid.UUID = Form(...),
    file: UploadFile = File(...),
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    """201 for a new import; 200 when the same file was already uploaded for this account."""
    content = await file.read(parser.MAX_FILE_BYTES + 1)
    try:
        imp, created = await service.create_import(session, current_user.id, account_id, file.filename or "", content)
        if not created:
            response.status_code = status.HTTP_200_OK
        return await service.import_view(session, imp)
    except service.StatementImportError as exc:
        await session.rollback()
        raise _http(exc) from exc


@router.get("/imports", response_model=list[ImportSummary])
async def list_imports(current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)) -> list[dict]:
    return await service.list_imports(session, current_user.id)


@router.get("/imports/{import_id}", response_model=ImportOut)
async def get_import(
    import_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> dict:
    try:
        imp = await service.refresh_processing(session, current_user.id, import_id)
        return await service.import_view(session, imp)
    except service.StatementImportError as exc:
        raise _http(exc) from exc


@router.put("/imports/{import_id}/mapping", response_model=ImportOut)
async def update_mapping(
    import_id: uuid.UUID,
    data: MappingIn,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        imp = await service.update_mapping(session, current_user.id, import_id, data.model_dump())
        return await service.import_view(session, imp)
    except service.StatementImportError as exc:
        await session.rollback()
        raise _http(exc) from exc


@router.post("/imports/{import_id}/apply", response_model=ImportOut)
async def apply_import(
    import_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> dict:
    try:
        imp = await service.apply_import(session, current_user, import_id)
        return await service.import_view(session, imp)
    except service.StatementImportError as exc:
        await session.rollback()
        raise _http(exc) from exc
    except BaseException:
        await session.rollback()
        raise


@router.post("/imports/{import_id}/discard", response_model=ImportOut)
async def discard_import(
    import_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> dict:
    try:
        imp = await service.discard_import(session, current_user.id, import_id)
        return await service.import_view(session, imp)
    except service.StatementImportError as exc:
        await session.rollback()
        raise _http(exc) from exc


@router.post("/imports/{import_id}/approve-all", response_model=ApproveAllOut)
async def approve_all(
    import_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> dict:
    try:
        return {"approved": await service.approve_all(session, current_user.id, import_id)}
    except service.StatementImportError as exc:
        await session.rollback()
        raise _http(exc) from exc
    except BaseException:
        await session.rollback()
        raise


# ------------------------------------------------------------------ batches: many files, one combined preview
#
# The routes are declared with plain paths under /batches; the request body of a batch upload can be 24 x 10 MB
# (nginx raises its limit for POST /api/statements/batches only).

_DOCUMENT_STATUS = {
    documents.NotFound: status.HTTP_404_NOT_FOUND,
    documents.Conflict: status.HTTP_409_CONFLICT,
    documents.Invalid: status.HTTP_422_UNPROCESSABLE_ENTITY,
    documents.RateLimited: status.HTTP_429_TOO_MANY_REQUESTS,
}


@router.post("/batches", response_model=BatchOut, status_code=status.HTTP_201_CREATED)
async def create_batch(
    account_id: uuid.UUID = Form(...),
    files: list[UploadFile] = File(...),
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        return await batch.create_batch(
            session, current_user.id, account_id, [(f.filename or "", f.read) for f in files]
        )
    except service.StatementImportError as exc:
        await session.rollback()
        raise _http(exc) from exc


@router.get("/batches/{batch_id}", response_model=BatchOut)
async def get_batch(
    batch_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> dict:
    try:
        return await batch.batch_view(session, current_user.id, batch_id)
    except service.StatementImportError as exc:
        await session.rollback()
        raise _http(exc) from exc


@router.put("/batches/{batch_id}/mapping", response_model=BatchOut)
async def update_batch_mapping(
    batch_id: uuid.UUID,
    data: BatchMappingIn,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        await batch.update_batch_mapping(
            session, current_user.id, batch_id, data.signature, data.import_id, data.mapping.model_dump()
        )
        return await batch.batch_view(session, current_user.id, batch_id)
    except service.StatementImportError as exc:
        await session.rollback()
        raise _http(exc) from exc


@router.post("/batches/{batch_id}/unlock", response_model=BatchUnlockOut)
async def unlock_batch(
    batch_id: uuid.UUID,
    data: BatchUnlockIn,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        return await documents.unlock_statement_batch(session, current_user.id, batch_id, data.password, data.remember)
    except documents.DocumentError as exc:
        await session.rollback()
        raise HTTPException(status_code=_DOCUMENT_STATUS.get(type(exc), status.HTTP_400_BAD_REQUEST), detail=str(exc)) from exc


@router.post("/batches/{batch_id}/discard-file/{import_id}", response_model=BatchOut)
async def discard_batch_file(
    batch_id: uuid.UUID,
    import_id: uuid.UUID,
    current_user: User = Depends(get_active_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    try:
        await batch.discard_file(session, current_user.id, batch_id, import_id)
        return await batch.batch_view(session, current_user.id, batch_id)
    except service.StatementImportError as exc:
        await session.rollback()
        raise _http(exc) from exc


@router.post("/batches/{batch_id}/apply", response_model=BatchOut)
async def apply_batch(
    batch_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> dict:
    try:
        await batch.apply_batch(session, current_user, batch_id)
        return await batch.batch_view(session, current_user.id, batch_id)
    except service.StatementImportError as exc:
        await session.rollback()
        raise _http(exc) from exc
    except BaseException:
        await session.rollback()
        raise


@router.post("/batches/{batch_id}/approve-all", response_model=ApproveAllOut)
async def approve_batch(
    batch_id: uuid.UUID, current_user: User = Depends(get_active_user), session: AsyncSession = Depends(get_db)
) -> dict:
    try:
        return {"approved": await batch.approve_batch(session, current_user.id, batch_id)}
    except service.StatementImportError as exc:
        await session.rollback()
        raise _http(exc) from exc
    except BaseException:
        await session.rollback()
        raise
