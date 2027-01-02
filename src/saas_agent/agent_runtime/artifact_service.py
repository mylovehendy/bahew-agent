"""PostgreSQL-backed App-Isolated ADK `BaseArtifactService`."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
import re
from typing import Any, Optional, Protocol
import uuid

from google.adk.artifacts import artifact_util
from google.adk.artifacts.base_artifact_service import (
    ArtifactVersion,
    BaseArtifactService,
    ensure_part,
)
from google.adk.errors.input_validation_error import InputValidationError
from google.genai import types
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError
from typing_extensions import override

from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError, PermissionDeniedError
from saas_agent.domain.models import AdkArtifactModel
from saas_agent.infra.database import DatabaseManager

_USER_SCOPE_SENTINEL = "__user__"


class ArtifactBlobStore(Protocol):
    """Pluggable external object store backend for binary artifact payloads."""

    async def put_bytes(self, *, key: str, data: bytes, mime_type: Optional[str]) -> str: ...
    async def get_bytes(self, *, key: str) -> Optional[bytes]: ...
    async def delete_bytes(self, *, key: str) -> None: ...


class FilesystemArtifactBlobStore:
    """Local filesystem `ArtifactBlobStore` enforcing strict path-traversal boundaries."""

    def __init__(self, root_dir: str | Path) -> None:
        self._root = Path(root_dir).resolve()
        self._root.mkdir(parents=True, exist_ok=True)

    def _resolve_key(self, key: str) -> Path:
        candidate = (self._root / key).resolve()
        if not candidate.is_relative_to(self._root):
            raise PermissionDeniedError(f"Artifact blob key '{key}' escapes storage root")
        return candidate

    async def put_bytes(self, *, key: str, data: bytes, mime_type: Optional[str]) -> str:
        del mime_type
        target = self._resolve_key(key)

        def _write() -> None:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)

        await asyncio.to_thread(_write)
        return target.as_uri()

    async def get_bytes(self, *, key: str) -> Optional[bytes]:
        target = self._resolve_key(key)

        def _read() -> Optional[bytes]:
            if not target.is_file():
                return None
            return target.read_bytes()

        return await asyncio.to_thread(_read)

    async def delete_bytes(self, *, key: str) -> None:
        target = self._resolve_key(key)

        def _unlink() -> None:
            target.unlink(missing_ok=True)

        await asyncio.to_thread(_unlink)


class S3ArtifactBlobStore:
    """S3-compatible `ArtifactBlobStore` using lazy-loaded `boto3`."""

    def __init__(
        self,
        *,
        bucket: str,
        prefix: str = "artifacts",
        endpoint_url: Optional[str] = None,
    ) -> None:
        try:
            import boto3  # type: ignore[import-not-found]
        except ImportError as exc:
            raise DomainError(
                "S3 artifact backend requires 'boto3' to be installed "
                "(pip install \"saas-agent-server[s3]\")."
            ) from exc

        self._bucket = bucket
        self._prefix = prefix.strip("/")
        self._client = boto3.client("s3", endpoint_url=endpoint_url or None)

    def _object_key(self, key: str) -> str:
        clean_key = key.lstrip("/")
        return f"{self._prefix}/{clean_key}" if self._prefix else clean_key

    async def put_bytes(self, *, key: str, data: bytes, mime_type: Optional[str]) -> str:
        obj_key = self._object_key(key)
        extra: dict[str, Any] = {}
        if mime_type:
            extra["ContentType"] = mime_type

        await asyncio.to_thread(
            self._client.put_object,
            Bucket=self._bucket,
            Key=obj_key,
            Body=data,
            **extra,
        )
        return f"s3://{self._bucket}/{obj_key}"

    async def get_bytes(self, *, key: str) -> Optional[bytes]:
        obj_key = self._object_key(key)

        def _fetch() -> Optional[bytes]:
            try:
                resp = self._client.get_object(Bucket=self._bucket, Key=obj_key)
                return resp["Body"].read()
            except Exception as exc:
                err_code = str(getattr(exc, "response", {}).get("Error", {}).get("Code", ""))
                if err_code in {"NoSuchKey", "404"}:
                    return None
                raise

        return await asyncio.to_thread(_fetch)

    async def delete_bytes(self, *, key: str) -> None:
        obj_key = self._object_key(key)
        await asyncio.to_thread(
            self._client.delete_object,
            Bucket=self._bucket,
            Key=obj_key,
        )


def _parse_adk_scope(app_name: str, user_id: str) -> tuple[uuid.UUID, uuid.UUID]:
    """Extract `(app_id, user_id)` from namespaced ADK `app_name` and `user_id`."""
    app_from_name: Optional[uuid.UUID] = None
    if app_name.startswith("app_") and "_a_" in app_name:
        a_part, _ = app_name[4:].split("_a_", 1)
        app_from_name = uuid.UUID(a_part)
    elif app_name.startswith("t_") and "_a_" in app_name:
        t_part, _ = app_name[2:].split("_a_", 1)
        app_from_name = uuid.UUID(t_part)
    elif app_name.startswith("t:") and ":a:" in app_name:
        parts = app_name.split(":")
        app_from_name = uuid.UUID(parts[1])

    if user_id.startswith("app_") and "_u_" in user_id:
        a_part, u_part = user_id[4:].split("_u_", 1)
        app_from_user = uuid.UUID(a_part)
        parsed_user_id = uuid.UUID(u_part)
    elif user_id.startswith("t_") and "_u_" in user_id:
        t_part, u_part = user_id[2:].split("_u_", 1)
        app_from_user = uuid.UUID(t_part)
        parsed_user_id = uuid.UUID(u_part)
    elif user_id.startswith("t:") and ":u:" in user_id:
        parts = user_id.split(":")
        app_from_user = uuid.UUID(parts[1])
        parsed_user_id = uuid.UUID(parts[3])
    else:
        raise PermissionDeniedError(
            f"Invalid un-namespaced ADK user_id '{user_id}' passed to ArtifactService"
        )

    if app_from_name is not None and app_from_name != app_from_user:
        raise PermissionDeniedError("Cross-app mismatch between app_name and user_id")

    return app_from_user, parsed_user_id


class PostgresArtifactService(BaseArtifactService):
    """Persistent, multi-app PostgreSQL metadata + optional external blob store implementation."""

    def __init__(
        self,
        db_manager: DatabaseManager,
        *,
        blob_store: Optional[ArtifactBlobStore] = None,
    ) -> None:
        self._db = db_manager
        self._blob_store = blob_store

    @staticmethod
    def _build_blob_key(
        *,
        app_id: uuid.UUID,
        app_name: str,
        user_id: str,
        session_scope: str,
        filename: str,
        version: int,
    ) -> str:
        safe_app = re.sub(r"[^a-zA-Z0-9._-]", "_", app_name)
        safe_user = re.sub(r"[^a-zA-Z0-9._-]", "_", user_id)
        safe_sess = re.sub(r"[^a-zA-Z0-9._-]", "_", session_scope)
        safe_file = re.sub(r"[^a-zA-Z0-9._-]", "_", filename)[:64] or "artifact"
        file_hash = hashlib.sha256(filename.encode("utf-8")).hexdigest()[:12]
        return f"{app_id}/{safe_app}/{safe_user}/{safe_sess}/{safe_file}_{file_hash}/v{version}.bin"

    @staticmethod
    def _validate_filename(filename: str) -> None:
        if not isinstance(filename, str) or not filename.strip():
            raise InputValidationError("Artifact filename must not be empty.")
        if "\x00" in filename:
            raise InputValidationError("Artifact filename must not contain null bytes.")
        if filename.startswith(("/", "\\")):
            raise InputValidationError("Artifact filename must not start with a path separator.")
        if "/versions/" in filename:
            raise InputValidationError("Artifact filename must not contain '/versions/'.")
        normalized = filename.replace("\\", "/")
        if ".." in normalized.split("/"):
            raise InputValidationError("Artifact filename must not contain '..' path segments.")
        if filename.startswith("user:") and not filename[len("user:") :].strip():
            raise InputValidationError("User-scoped artifact filename must not be empty.")

    @classmethod
    def _resolve_scope_and_filename(
        cls, filename: str, session_id: str | None
    ) -> tuple[str, str]:
        cls._validate_filename(filename)
        if filename.startswith("user:"):
            return _USER_SCOPE_SENTINEL, filename
        if session_id is None:
            return _USER_SCOPE_SENTINEL, f"user:{filename}"
        if session_id == _USER_SCOPE_SENTINEL:
            raise InputValidationError("Reserved session_id '__user__' is not allowed.")
        artifact_util.validate_path_segment(session_id, "session_id")
        return session_id, filename

    @override
    async def save_artifact(
        self,
        *,
        app_name: str,
        user_id: str,
        filename: str,
        artifact: types.Part | dict[str, Any],
        session_id: str | None = None,
        custom_metadata: dict[str, Any] | None = None,
    ) -> int:
        artifact_util.validate_path_segment(app_name, "app_name")
        artifact_util.validate_path_segment(user_id, "user_id")
        app_id, parsed_user_id = _parse_adk_scope(app_name, user_id)
        session_scope, normalized_filename = self._resolve_scope_and_filename(
            filename, session_id
        )
        part = ensure_part(artifact).model_copy(deep=True)

        mime_type: Optional[str] = None
        if part.inline_data is not None:
            if part.inline_data.data is None:
                raise InputValidationError("Artifact inline_data.data must not be None.")
            mime_type = part.inline_data.mime_type
        elif part.text is not None:
            mime_type = "text/plain"
        elif (file_data := part.file_data) is not None:
            if not (file_data.file_uri or "").strip():
                raise InputValidationError("Artifact file_data.file_uri must not be empty.")
            if artifact_util.is_artifact_ref(part):
                parsed_uri = artifact_util.parse_artifact_uri(file_data.file_uri or "")
                if not parsed_uri:
                    raise InputValidationError(
                        f"Invalid artifact reference URI: {file_data.file_uri}"
                    )
                artifact_util.validate_artifact_reference_scope(
                    app_name=app_name,
                    user_id=user_id,
                    session_id=session_id,
                    parsed_uri=parsed_uri,
                )
            else:
                mime_type = file_data.mime_type
        else:
            raise InputValidationError("Not supported artifact type.")

        lock_key = f"{app_id}:{app_name}:{user_id}:{session_scope}:{normalized_filename}"
        max_attempts = 3
        for attempt in range(max_attempts):
            blob_key: Optional[str] = None
            try:
                async with self._db.session(app_id=app_id) as db_session:
                    if (
                        db_session.bind is not None
                        and db_session.bind.dialect.name == "postgresql"
                    ):
                        await db_session.execute(
                            text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                            {"k": lock_key},
                        )
                    max_ver = await db_session.scalar(
                        select(func.max(AdkArtifactModel.version)).where(
                            AdkArtifactModel.app_id == app_id,
                            AdkArtifactModel.app_name == app_name,
                            AdkArtifactModel.adk_user_id == user_id,
                            AdkArtifactModel.session_scope == session_scope,
                            AdkArtifactModel.filename == normalized_filename,
                        )
                    )
                    next_version = 0 if max_ver is None else int(max_ver) + 1

                    if (
                        self._blob_store is not None
                        and part.inline_data is not None
                        and part.inline_data.data is not None
                    ):
                        blob_key = self._build_blob_key(
                            app_id=app_id,
                            app_name=app_name,
                            user_id=user_id,
                            session_scope=session_scope,
                            filename=normalized_filename,
                            version=next_version,
                        )
                        canonical_uri = await self._blob_store.put_bytes(
                            key=blob_key,
                            data=bytes(part.inline_data.data),
                            mime_type=mime_type,
                        )
                        part_payload = {
                            "_blob_store": True,
                            "blob_key": blob_key,
                            "mime_type": mime_type or "application/octet-stream",
                            "size_bytes": len(part.inline_data.data),
                        }
                        if part.inline_data.display_name is not None:
                            part_payload["display_name"] = part.inline_data.display_name
                    else:
                        part_payload = part.model_dump(mode="json", exclude_none=True)
                        if session_scope == _USER_SCOPE_SENTINEL:
                            canonical_uri = (
                                f"pg://apps/{app_name}/users/{user_id}/artifacts/"
                                f"{normalized_filename}/versions/{next_version}"
                            )
                        else:
                            canonical_uri = (
                                f"pg://apps/{app_name}/users/{user_id}/sessions/{session_scope}/"
                                f"artifacts/{normalized_filename}/versions/{next_version}"
                            )

                    row = AdkArtifactModel(
                        app_id=app_id,
                        user_id=parsed_user_id,
                        app_name=app_name,
                        adk_user_id=user_id,
                        session_scope=session_scope,
                        filename=normalized_filename,
                        version=next_version,
                        mime_type=mime_type,
                        canonical_uri=canonical_uri,
                        part_payload=part_payload,
                        custom_metadata=dict(custom_metadata or {}),
                    )
                    db_session.add(row)
                    await db_session.flush()
                    return next_version
            except IntegrityError:
                if blob_key is not None and self._blob_store is not None:
                    try:
                        await self._blob_store.delete_bytes(key=blob_key)
                    except Exception:
                        pass
                if attempt + 1 >= max_attempts:
                    raise
            except Exception:
                if blob_key is not None and self._blob_store is not None:
                    try:
                        await self._blob_store.delete_bytes(key=blob_key)
                    except Exception:
                        pass
                raise
        raise DomainError("Failed to save artifact after concurrent version retries.")

    @override
    async def load_artifact(
        self,
        *,
        app_name: str,
        user_id: str,
        filename: str,
        session_id: str | None = None,
        version: int | None = None,
    ) -> types.Part | None:
        return await self._load_artifact_impl(
            app_name=app_name,
            user_id=user_id,
            filename=filename,
            session_id=session_id,
            version=version,
            remaining_depth=artifact_util._MAX_ARTIFACT_REFERENCE_DEPTH,
        )

    async def _load_artifact_impl(
        self,
        *,
        app_name: str,
        user_id: str,
        filename: str,
        session_id: str | None = None,
        version: int | None = None,
        remaining_depth: int = artifact_util._MAX_ARTIFACT_REFERENCE_DEPTH,
    ) -> types.Part | None:
        app_id, _ = _parse_adk_scope(app_name, user_id)
        session_scope, normalized_filename = self._resolve_scope_and_filename(
            filename, session_id
        )

        async with self._db.session(app_id=app_id) as db_session:
            stmt = select(AdkArtifactModel).where(
                AdkArtifactModel.app_id == app_id,
                AdkArtifactModel.app_name == app_name,
                AdkArtifactModel.adk_user_id == user_id,
                AdkArtifactModel.session_scope == session_scope,
                AdkArtifactModel.filename == normalized_filename,
            )
            if version is not None:
                stmt = stmt.where(AdkArtifactModel.version == version)
            else:
                stmt = stmt.order_by(AdkArtifactModel.version.desc()).limit(1)
            row = await db_session.scalar(stmt)
            if row is None:
                return None
            payload = row.part_payload
            if isinstance(payload, dict) and payload.get("_blob_store"):
                if self._blob_store is None:
                    raise DomainError(
                        f"Artifact '{filename}' is stored in an external blob store but none is configured."
                    )
                blob_data = await self._blob_store.get_bytes(key=str(payload["blob_key"]))
                if blob_data is None:
                    raise DomainError(
                        f"Artifact blob '{payload['blob_key']}' not found in external store."
                    )
                part = types.Part(
                    inline_data=types.Blob(
                        data=blob_data,
                        mime_type=str(payload.get("mime_type") or "application/octet-stream"),
                        display_name=payload.get("display_name"),
                    )
                )
            else:
                part = types.Part.model_validate(payload)

        if artifact_util._is_rewind_tombstone(part):
            return None
        if artifact_util.is_artifact_ref(part):
            parsed = artifact_util.resolve_artifact_reference(
                file_uri=part.file_data.file_uri or "",
                app_name=app_name,
                user_id=user_id,
                session_id=session_id,
                remaining_depth=remaining_depth,
            )
            return await self._load_artifact_impl(
                app_name=parsed.app_name,
                user_id=parsed.user_id,
                filename=parsed.filename,
                session_id=parsed.session_id,
                version=parsed.version,
                remaining_depth=remaining_depth - 1,
            )
        return part

    @override
    async def list_artifact_keys(
        self,
        *,
        app_name: str,
        user_id: str,
        session_id: str | None = None,
    ) -> list[str]:
        artifact_util.validate_path_segment(app_name, "app_name")
        artifact_util.validate_path_segment(user_id, "user_id")
        app_id, _ = _parse_adk_scope(app_name, user_id)
        scopes = [_USER_SCOPE_SENTINEL]
        if session_id is not None:
            if session_id == _USER_SCOPE_SENTINEL:
                raise InputValidationError("Reserved session_id '__user__' is not allowed.")
            artifact_util.validate_path_segment(session_id, "session_id")
            scopes.append(session_id)

        async with self._db.session(app_id=app_id) as db_session:
            stmt = (
                select(AdkArtifactModel.filename)
                .distinct()
                .where(
                    AdkArtifactModel.app_id == app_id,
                    AdkArtifactModel.app_name == app_name,
                    AdkArtifactModel.adk_user_id == user_id,
                    AdkArtifactModel.session_scope.in_(scopes),
                )
                .order_by(AdkArtifactModel.filename.asc())
            )
            return list((await db_session.scalars(stmt)).all())

    @override
    async def delete_artifact(
        self,
        *,
        app_name: str,
        user_id: str,
        filename: str,
        session_id: str | None = None,
    ) -> None:
        app_id, _ = _parse_adk_scope(app_name, user_id)
        session_scope, normalized_filename = self._resolve_scope_and_filename(
            filename, session_id
        )

        blob_keys: list[str] = []
        async with self._db.session(app_id=app_id) as db_session:
            if self._blob_store is not None:
                rows = (
                    await db_session.scalars(
                        select(AdkArtifactModel).where(
                            AdkArtifactModel.app_id == app_id,
                            AdkArtifactModel.app_name == app_name,
                            AdkArtifactModel.adk_user_id == user_id,
                            AdkArtifactModel.session_scope == session_scope,
                            AdkArtifactModel.filename == normalized_filename,
                        )
                    )
                ).all()
                for row in rows:
                    if isinstance(row.part_payload, dict) and row.part_payload.get("_blob_store"):
                        bkey = row.part_payload.get("blob_key")
                        if bkey:
                            blob_keys.append(str(bkey))
            await db_session.execute(
                delete(AdkArtifactModel).where(
                    AdkArtifactModel.app_id == app_id,
                    AdkArtifactModel.app_name == app_name,
                    AdkArtifactModel.adk_user_id == user_id,
                    AdkArtifactModel.session_scope == session_scope,
                    AdkArtifactModel.filename == normalized_filename,
                )
            )
        if self._blob_store is not None:
            for bkey in blob_keys:
                await self._blob_store.delete_bytes(key=bkey)

    @override
    async def list_versions(
        self,
        *,
        app_name: str,
        user_id: str,
        filename: str,
        session_id: str | None = None,
    ) -> list[int]:
        app_id, _ = _parse_adk_scope(app_name, user_id)
        session_scope, normalized_filename = self._resolve_scope_and_filename(
            filename, session_id
        )

        async with self._db.session(app_id=app_id) as db_session:
            stmt = (
                select(AdkArtifactModel.version)
                .where(
                    AdkArtifactModel.app_id == app_id,
                    AdkArtifactModel.app_name == app_name,
                    AdkArtifactModel.adk_user_id == user_id,
                    AdkArtifactModel.session_scope == session_scope,
                    AdkArtifactModel.filename == normalized_filename,
                )
                .order_by(AdkArtifactModel.version.asc())
            )
            return list((await db_session.scalars(stmt)).all())

    @override
    async def list_artifact_versions(
        self,
        *,
        app_name: str,
        user_id: str,
        filename: str,
        session_id: str | None = None,
    ) -> list[ArtifactVersion]:
        app_id, _ = _parse_adk_scope(app_name, user_id)
        session_scope, normalized_filename = self._resolve_scope_and_filename(
            filename, session_id
        )

        async with self._db.session(app_id=app_id) as db_session:
            stmt = (
                select(AdkArtifactModel)
                .where(
                    AdkArtifactModel.app_id == app_id,
                    AdkArtifactModel.app_name == app_name,
                    AdkArtifactModel.adk_user_id == user_id,
                    AdkArtifactModel.session_scope == session_scope,
                    AdkArtifactModel.filename == normalized_filename,
                )
                .order_by(AdkArtifactModel.version.asc())
            )
            rows = (await db_session.scalars(stmt)).all()
            return [
                ArtifactVersion(
                    version=r.version,
                    canonical_uri=r.canonical_uri,
                    custom_metadata=dict(r.custom_metadata or {}),
                    create_time=r.created_at.timestamp(),
                    mime_type=r.mime_type,
                )
                for r in rows
            ]

    @override
    async def get_artifact_version(
        self,
        *,
        app_name: str,
        user_id: str,
        filename: str,
        session_id: str | None = None,
        version: int | None = None,
    ) -> ArtifactVersion | None:
        app_id, _ = _parse_adk_scope(app_name, user_id)
        session_scope, normalized_filename = self._resolve_scope_and_filename(
            filename, session_id
        )

        async with self._db.session(app_id=app_id) as db_session:
            stmt = select(AdkArtifactModel).where(
                AdkArtifactModel.app_id == app_id,
                AdkArtifactModel.app_name == app_name,
                AdkArtifactModel.adk_user_id == user_id,
                AdkArtifactModel.session_scope == session_scope,
                AdkArtifactModel.filename == normalized_filename,
            )
            if version is not None:
                stmt = stmt.where(AdkArtifactModel.version == version)
            else:
                stmt = stmt.order_by(AdkArtifactModel.version.desc()).limit(1)
            r = await db_session.scalar(stmt)
            if r is None:
                return None
            return ArtifactVersion(
                version=r.version,
                canonical_uri=r.canonical_uri,
                custom_metadata=dict(r.custom_metadata or {}),
                create_time=r.created_at.timestamp(),
                mime_type=r.mime_type,
            )


def create_blob_store(settings: Settings) -> Optional[ArtifactBlobStore]:
    """Instantiate configured external `ArtifactBlobStore` (`filesystem` or `s3`), or `None` for Postgres."""
    backend = (getattr(settings, "artifact_storage_backend", "postgres") or "postgres").strip().lower()
    if backend == "filesystem":
        root = getattr(settings, "artifact_filesystem_root", None)
        if not root:
            raise DomainError(
                "artifact_storage_backend='filesystem' requires SAAS_AGENT_ARTIFACT_FILESYSTEM_ROOT."
            )
        return FilesystemArtifactBlobStore(root)
    if backend == "s3":
        bucket = getattr(settings, "artifact_s3_bucket", None)
        if not bucket:
            raise DomainError(
                "artifact_storage_backend='s3' requires SAAS_AGENT_ARTIFACT_S3_BUCKET."
            )
        return S3ArtifactBlobStore(
            bucket=bucket,
            prefix=getattr(settings, "artifact_s3_prefix", "artifacts") or "artifacts",
            endpoint_url=getattr(settings, "artifact_s3_endpoint_url", None),
        )
    return None


def create_artifact_service(
    db_manager: DatabaseManager,
    settings: Settings,
) -> BaseArtifactService:
    """Instantiate the configured multi-app `BaseArtifactService` backend."""
    backend = (getattr(settings, "artifact_storage_backend", "postgres") or "postgres").strip().lower()
    if backend == "postgres":
        return PostgresArtifactService(db_manager)
    if backend in ("filesystem", "s3"):
        return PostgresArtifactService(db_manager, blob_store=create_blob_store(settings))
    if backend == "gcs":
        bucket = getattr(settings, "artifact_gcs_bucket", None)
        if not bucket:
            raise DomainError(
                "artifact_storage_backend='gcs' requires SAAS_AGENT_ARTIFACT_GCS_BUCKET."
            )
        try:
            from google.adk.artifacts.gcs_artifact_service import GcsArtifactService
        except ImportError as exc:
            raise DomainError(
                "GCS artifact backend requires 'google-cloud-storage' to be installed "
                "(pip install \"saas-agent-server[gcs]\")."
            ) from exc
        return GcsArtifactService(bucket_name=bucket)
    raise DomainError(f"Unsupported artifact_storage_backend: '{backend}'")
