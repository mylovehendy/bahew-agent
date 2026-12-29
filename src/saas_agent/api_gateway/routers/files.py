"""App- and User-Isolated File Upload, Metadata, Download, and Deletion REST API."""

from __future__ import annotations

from datetime import datetime
import hashlib
import json
from pathlib import Path
from typing import Any, Optional
import uuid

from fastapi import APIRouter, Depends, File, Form, Query, Request, Response, UploadFile, status
from pydantic import BaseModel
from sqlalchemy import desc, select

from saas_agent.agent_runtime.artifact_service import create_blob_store
from saas_agent.api_gateway.auth import PrincipalContext, get_current_principal
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError, ResourceNotFoundError
from saas_agent.domain.models import FileObjectModel

router = APIRouter(prefix="/v1/files", tags=["files"])


class FileMetadataResponse(BaseModel):
    id: uuid.UUID
    app_id: uuid.UUID
    user_id: uuid.UUID
    filename: str
    content_type: str
    size_bytes: int
    sha256: str
    storage_backend: str
    purpose: str
    metadata: dict[str, Any]
    created_at: datetime

    @classmethod
    def from_orm_model(cls, f: FileObjectModel) -> FileMetadataResponse:
        return cls(
            id=f.id,
            app_id=f.app_id,
            user_id=f.user_id,
            filename=f.filename,
            content_type=f.content_type,
            size_bytes=f.size_bytes,
            sha256=f.sha256,
            storage_backend=f.storage_backend,
            purpose=f.purpose,
            metadata=f.metadata_json or {},
            created_at=f.created_at,
        )


def _safe_filename(name: Optional[str]) -> str:
    raw = Path(name or "upload.bin").name.strip()
    return raw[:255] if raw else "upload.bin"


def _get_blob_store(request: Request, settings: Settings):
    if hasattr(request.app.state, "file_blob_store"):
        return request.app.state.file_blob_store
    return create_blob_store(settings)


async def _read_upload_bounded(
    file: UploadFile,
    max_bytes: int,
    chunk_size: int = 65536,
) -> bytes:
    """Read an UploadFile in chunks and abort immediately once `max_bytes` is exceeded."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise DomainError(
                f"Uploaded file exceeds max_upload_bytes ({total} > {max_bytes})"
            )
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("", response_model=FileMetadataResponse, status_code=status.HTTP_201_CREATED)
async def upload_file(
    request: Request,
    file: UploadFile = File(...),
    purpose: str = Form(default="attachment"),
    metadata_json: Optional[str] = Form(default=None),
    principal: PrincipalContext = Depends(get_current_principal),
) -> FileMetadataResponse:
    """Upload a file into the caller's `(app_id, user_id)` isolated file store."""
    settings: Settings = request.app.state.settings
    data = await _read_upload_bounded(file, settings.max_upload_bytes)
    if not data:
        raise DomainError("Uploaded file must not be empty")

    parsed_meta: dict[str, Any] = {}
    if metadata_json:
        try:
            loaded = json.loads(metadata_json)
            if isinstance(loaded, dict):
                parsed_meta = loaded
        except json.JSONDecodeError as exc:
            raise DomainError("metadata_json must be a valid JSON object") from exc

    file_id = uuid.uuid4()
    safe_name = _safe_filename(file.filename)
    content_type = (file.content_type or "application/octet-stream").strip()
    sha256 = hashlib.sha256(data).hexdigest()

    db_manager = request.app.state.db_manager
    rate_limiter = getattr(request.app.state, "rate_limiter", None)
    if rate_limiter is not None:
        # Fast fail before pushing payload to external blob store
        async with db_manager.session(app_id=principal.app_id) as db_session:
            await rate_limiter.verify_storage_quota(
                db_session,
                app_id=principal.app_id,
                incoming_bytes=len(data),
                default_quota_bytes=settings.default_storage_quota_bytes,
                lock_app=False,
            )

    blob_store = _get_blob_store(request, settings)
    backend = (
        settings.artifact_storage_backend.strip().lower()
        if blob_store is not None
        else "postgres"
    )
    storage_key: Optional[str] = None
    db_bytes: Optional[bytes] = None
    if blob_store is not None:
        storage_key = f"files/{principal.app_id.hex}/{file_id.hex}/{safe_name}"
        await blob_store.put_bytes(key=storage_key, data=data, mime_type=content_type)
    else:
        db_bytes = data

    try:
        async with db_manager.session(app_id=principal.app_id) as db_session:
            if rate_limiter is not None:
                # Re-verify under `apps FOR UPDATE` row lock in the insert transaction
                await rate_limiter.verify_storage_quota(
                    db_session,
                    app_id=principal.app_id,
                    incoming_bytes=len(data),
                    default_quota_bytes=settings.default_storage_quota_bytes,
                    lock_app=True,
                )
            rec = FileObjectModel(
                id=file_id,
                app_id=principal.app_id,
                user_id=principal.user_id,
                filename=safe_name,
                content_type=content_type,
                size_bytes=len(data),
                sha256=sha256,
                storage_backend=backend,
                storage_key=storage_key,
                content_bytes=db_bytes,
                purpose=(purpose or "attachment").strip()[:64],
                metadata_json=parsed_meta,
            )
            db_session.add(rec)
            await db_session.flush()
            return FileMetadataResponse.from_orm_model(rec)
    except Exception:
        if blob_store is not None and storage_key:
            await blob_store.delete_bytes(key=storage_key)
        raise


@router.get("", response_model=list[FileMetadataResponse])
async def list_files(
    request: Request,
    purpose: Optional[str] = Query(default=None),
    user_id: Optional[uuid.UUID] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    principal: PrincipalContext = Depends(get_current_principal),
) -> list[FileMetadataResponse]:
    """List files scoped to `app_id` (end users only see their own files)."""
    db_manager = request.app.state.db_manager
    target_user_id: Optional[uuid.UUID] = (
        user_id if principal.is_app_client else principal.user_id
    )
    async with db_manager.session(app_id=principal.app_id) as db_session:
        stmt = (
            select(FileObjectModel)
            .where(FileObjectModel.app_id == principal.app_id)
            .order_by(desc(FileObjectModel.created_at))
            .limit(limit)
            .offset(offset)
        )
        if target_user_id is not None:
            stmt = stmt.where(FileObjectModel.user_id == target_user_id)
        if purpose:
            stmt = stmt.where(FileObjectModel.purpose == purpose)
        rows = (await db_session.scalars(stmt)).all()
        return [FileMetadataResponse.from_orm_model(r) for r in rows]


async def _load_owned_file(
    request: Request,
    *,
    principal: PrincipalContext,
    file_id: uuid.UUID,
) -> FileObjectModel:
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        stmt = select(FileObjectModel).where(
            FileObjectModel.id == file_id,
            FileObjectModel.app_id == principal.app_id,
        )
        if not principal.is_app_client:
            stmt = stmt.where(FileObjectModel.user_id == principal.user_id)
        rec = await db_session.scalar(stmt)
        if rec is None:
            raise ResourceNotFoundError("File", str(file_id))
        return rec


@router.get("/{file_id}", response_model=FileMetadataResponse)
async def get_file_metadata(
    file_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> FileMetadataResponse:
    rec = await _load_owned_file(request, principal=principal, file_id=file_id)
    return FileMetadataResponse.from_orm_model(rec)


@router.get("/{file_id}/content")
async def download_file_content(
    file_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> Response:
    rec = await _load_owned_file(request, principal=principal, file_id=file_id)
    settings: Settings = request.app.state.settings
    payload: Optional[bytes] = None
    if rec.storage_backend == "postgres":
        payload = rec.content_bytes
    elif rec.storage_key:
        blob_store = _get_blob_store(request, settings)
        if blob_store is not None:
            payload = await blob_store.get_bytes(key=rec.storage_key)

    if payload is None:
        raise ResourceNotFoundError("FileContent", str(file_id))

    safe_disp = rec.filename.replace('"', "")
    return Response(
        content=payload,
        media_type=rec.content_type,
        headers={
            "Content-Disposition": f'attachment; filename="{safe_disp}"',
            "X-File-SHA256": rec.sha256,
        },
    )


@router.delete("/{file_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_file(
    file_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> None:
    db_manager = request.app.state.db_manager
    settings: Settings = request.app.state.settings
    storage_key: Optional[str] = None
    storage_backend = "postgres"

    async with db_manager.session(app_id=principal.app_id) as db_session:
        stmt = select(FileObjectModel).where(
            FileObjectModel.id == file_id,
            FileObjectModel.app_id == principal.app_id,
        )
        if not principal.is_app_client:
            stmt = stmt.where(FileObjectModel.user_id == principal.user_id)
        rec = await db_session.scalar(stmt)
        if rec is None:
            raise ResourceNotFoundError("File", str(file_id))
        storage_key = rec.storage_key
        storage_backend = rec.storage_backend
        await db_session.delete(rec)
        await db_session.flush()

    if storage_backend != "postgres" and storage_key:
        blob_store = _get_blob_store(request, settings)
        if blob_store is not None:
            await blob_store.delete_bytes(key=storage_key)
