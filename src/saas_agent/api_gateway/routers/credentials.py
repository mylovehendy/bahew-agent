"""App BYOK (Bring Your Own Key) encrypted LLM credentials management."""

from __future__ import annotations

from datetime import datetime
import re
import time
from typing import Any, Literal, Optional
import uuid

from fastapi import APIRouter, Depends, Request, status
from google.adk.auth.auth_credential import (
    AuthCredential,
    AuthCredentialTypes,
    HttpAuth,
    HttpCredentials,
    OAuth2Auth,
)
from google.adk.auth.oauth2_credential_util import _credential_without_client_secret
import httpx
from pydantic import BaseModel, Field
from sqlalchemy import delete, select

from saas_agent.agent_runtime.mcp_skills import async_validate_remote_url
from saas_agent.agent_runtime.model_router import (
    normalize_api_base,
    normalize_provider_name,
)
from saas_agent.api_gateway.auth import (
    PrincipalContext,
    get_current_principal,
    require_app_client,
)
from saas_agent.domain.crypto import CredentialVault
from saas_agent.domain.exceptions import DomainError, PermissionDeniedError, ResourceNotFoundError
from saas_agent.domain.models import AdkToolCredentialModel, AppCredentialModel, utcnow
from saas_agent.domain.repositories import AuditLogRepository

router = APIRouter(prefix="/v1/credentials", tags=["byok credentials"])
user_router = APIRouter(prefix="/v1/user-credentials", tags=["user tool credentials"])
_USER_CREDENTIAL_KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,255}$")


class UpsertCredentialRequest(BaseModel):
    id: Optional[uuid.UUID] = None
    provider: str = Field(..., min_length=2, max_length=64)
    name: Optional[str] = Field(default=None, max_length=80)
    priority: int = Field(default=100, ge=1)
    model_map: dict[str, str] = Field(default_factory=dict)
    api_key: Optional[str] = Field(default=None, min_length=4)
    api_base: Optional[str] = None
    allowed_models: list[str] = Field(default_factory=list)
    is_active: bool = True


class ProbeCredentialRequest(BaseModel):
    credential_id: Optional[uuid.UUID] = None
    provider: str = Field(..., min_length=2, max_length=64)
    api_key: Optional[str] = None
    api_base: Optional[str] = None
    timeout_seconds: float = Field(default=6.0, ge=1.0, le=20.0)


class ProbeCredentialResponse(BaseModel):
    ok: bool
    provider: str
    api_base: Optional[str] = None
    probe_url: str
    status_code: Optional[int] = None
    latency_ms: int
    discovered_models: list[str] = Field(default_factory=list)
    error_type: Optional[str] = None
    error: Optional[str] = None


class CredentialResponse(BaseModel):
    id: uuid.UUID
    app_id: uuid.UUID
    provider: str
    name: Optional[str] = None
    priority: int = 100
    model_map: dict[str, str] = Field(default_factory=dict)
    masked_api_key: str
    api_base: Optional[str]
    allowed_models: list[str]
    is_active: bool
    health: Optional[dict[str, Any]] = None
    created_at: datetime
    updated_at: datetime


def _clean_model_map(raw: Optional[dict[str, Any]]) -> dict[str, str]:
    if not raw:
        return {}
    if not isinstance(raw, dict):
        raise DomainError("model_map must be a JSON object")
    cleaned: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise DomainError("model_map keys and values must be strings")
        ck = k.strip()
        cv = v.strip()
        if ck and cv:
            cleaned[ck] = cv
    return cleaned


def _get_llm_health_tracker(request: Request):
    tracker = getattr(request.app.state, "llm_gateway_health", None)
    if tracker is None:
        from saas_agent.agent_runtime.llm_gateway_health import get_llm_health_tracker

        tracker = get_llm_health_tracker(request.app.state.settings)
    return tracker


def _clean_allowed_models(raw: list[str]) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in raw:
        val = str(item).strip()
        if val and val not in seen:
            seen.add(val)
            cleaned.append(val)
    return cleaned


async def _normalize_and_validate_api_base(
    raw_base: Optional[str],
    request: Request,
) -> Optional[str]:
    cleaned = normalize_api_base(raw_base)
    if cleaned is None:
        return None
    settings = request.app.state.settings
    allow_private = bool(settings.allow_private_mcp_urls or not settings.is_production)
    return await async_validate_remote_url(cleaned, allow_private=allow_private)


def _build_probe_request(
    *,
    provider: str,
    api_key: Optional[str],
    api_base: Optional[str],
) -> tuple[str, dict[str, str]]:
    if provider in ("gemini", "gemma"):
        base = api_base or "https://generativelanguage.googleapis.com"
        probe_url = (
            f"{base}/models"
            if base.endswith(("/v1", "/v1beta", "/v1alpha"))
            else f"{base}/v1beta/models"
        )
        headers: dict[str, str] = {}
        if api_key:
            headers["x-goog-api-key"] = api_key
        return probe_url, headers
    if provider in ("anthropic", "anthropic_native", "claude"):
        base = api_base or "https://api.anthropic.com"
        probe_url = f"{base}/models" if base.endswith("/v1") else f"{base}/v1/models"
        headers = {"anthropic-version": "2023-06-01"}
        if api_key:
            headers["x-api-key"] = api_key
        return probe_url, headers
    if provider in ("openai_async_videos", "apimart_video", "apimart"):
        if not api_base:
            raise DomainError(f"Provider '{provider}' requires an explicit api_base URL")
        base = api_base
        probe_url = f"{base}/models"
        headers = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return probe_url, headers
    if provider == "openai_videos":
        base = api_base or "https://api.openai.com/v1"
        probe_url = f"{base}/models"
        headers = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return probe_url, headers
    if provider == "e2b":
        base = api_base or "https://api.e2b.dev"
        probe_url = f"{base}/sandboxes"
        headers = {}
        if api_key:
            headers["X-API-Key"] = api_key
        return probe_url, headers
    base = api_base or (
        "https://api.deepseek.com/v1"
        if provider == "deepseek"
        else "https://api.openai.com/v1"
    )
    probe_url = f"{base}/models"
    headers = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return probe_url, headers


def _format_probe_exception(
    exc: Exception,
    *,
    timeout_seconds: float,
    secret: Optional[str] = None,
) -> tuple[str, str]:
    exc_name = type(exc).__name__
    detail = str(exc).strip()
    if not detail and exc.__cause__ is not None:
        detail = str(exc.__cause__).strip() or type(exc.__cause__).__name__
    if isinstance(exc, httpx.ConnectTimeout):
        if detail:
            msg = f"ConnectTimeout: {detail} (timeout={timeout_seconds:g}s)"
        else:
            msg = (
                f"ConnectTimeout: timed out after {timeout_seconds:g}s "
                "connecting to upstream gateway"
            )
    elif isinstance(exc, httpx.ReadTimeout):
        if detail:
            msg = f"ReadTimeout: {detail} (timeout={timeout_seconds:g}s)"
        else:
            msg = (
                f"ReadTimeout: timed out after {timeout_seconds:g}s "
                "waiting for upstream response"
            )
    elif isinstance(exc, httpx.TimeoutException):
        if detail:
            msg = f"{exc_name}: {detail} (timeout={timeout_seconds:g}s)"
        else:
            msg = f"{exc_name}: timed out after {timeout_seconds:g}s"
    elif detail:
        msg = detail if detail.startswith(f"{exc_name}:") else f"{exc_name}: {detail}"
    else:
        msg = exc_name
    if secret:
        msg = msg.replace(secret, "***")
    return exc_name, msg[:300]


def _format_probe_http_error(resp: httpx.Response, parsed_body: Any) -> str:
    if isinstance(parsed_body, dict):
        raw_err = parsed_body.get("error")
        if isinstance(raw_err, dict):
            msg = str(raw_err.get("message") or "").strip()
            if msg:
                return msg[:300]
        elif isinstance(raw_err, str) and raw_err.strip():
            return raw_err.strip()[:300]
        for key in ("message", "detail"):
            val = parsed_body.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:300]
    headers = getattr(resp, "headers", None)
    location = headers.get("location") if headers is not None else None
    if getattr(resp, "is_redirect", False) and location:
        return f"HTTP {resp.status_code} redirect -> {location}"[:300]
    body_snippet = (getattr(resp, "text", "") or "").strip()[:200]
    if body_snippet:
        return f"HTTP {resp.status_code}: {body_snippet}"[:300]
    reason = (getattr(resp, "reason_phrase", "") or "").strip()
    if reason:
        return f"HTTP {resp.status_code} {reason}"[:300]
    return f"HTTP {resp.status_code}"


def _extract_discovered_models(body: Any) -> list[str]:
    if not isinstance(body, dict):
        return []
    models: list[str] = []
    seen: set[str] = set()
    data_list = body.get("data")
    if isinstance(data_list, list):
        for item in data_list:
            mid = item.get("id") if isinstance(item, dict) else None
            if isinstance(mid, str) and mid.strip() and mid.strip() not in seen:
                seen.add(mid.strip())
                models.append(mid.strip())
    gemini_list = body.get("models")
    if isinstance(gemini_list, list):
        for item in gemini_list:
            raw_name = item.get("name") if isinstance(item, dict) else None
            if isinstance(raw_name, str) and raw_name.strip():
                short = raw_name.strip().removeprefix("models/")
                if short and short not in seen:
                    seen.add(short)
                    models.append(short)
    return models[:50]


@router.post("", response_model=CredentialResponse, status_code=status.HTTP_201_CREATED)
async def upsert_app_credential(
    payload: UpsertCredentialRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> CredentialResponse:
    db_manager = request.app.state.db_manager
    vault: CredentialVault = request.app.state.credential_vault
    provider_clean = normalize_provider_name(payload.provider)
    if len(provider_clean) < 2:
        raise DomainError("provider must be at least 2 characters")
    clean_base = await _normalize_and_validate_api_base(payload.api_base, request)
    clean_models = _clean_allowed_models(payload.allowed_models)
    clean_name = payload.name.strip() if payload.name and payload.name.strip() else None
    clean_map = _clean_model_map(payload.model_map)

    async with db_manager.session(app_id=principal.app_id) as db_session:
        if payload.id is not None:
            existing = await db_session.scalar(
                select(AppCredentialModel).where(
                    AppCredentialModel.id == payload.id,
                    AppCredentialModel.app_id == principal.app_id,
                )
            )
            if existing is None:
                raise ResourceNotFoundError("AppCredential", str(payload.id))
        else:
            existing = await db_session.scalar(
                select(AppCredentialModel).where(
                    AppCredentialModel.app_id == principal.app_id,
                    AppCredentialModel.provider == provider_clean,
                    (
                        AppCredentialModel.api_base == clean_base
                        if clean_base is not None
                        else AppCredentialModel.api_base.is_(None)
                    ),
                    (
                        AppCredentialModel.name == clean_name
                        if clean_name is not None
                        else AppCredentialModel.name.is_(None)
                    ),
                )
            )
        if existing is not None:
            if payload.api_key is not None and payload.api_key.strip():
                plain_key = payload.api_key.strip()
                existing.encrypted_api_key = vault.encrypt_secret(plain_key)
                masked = vault.mask_secret(plain_key)
            else:
                plain_key = vault.decrypt_secret(existing.encrypted_api_key)
                masked = vault.mask_secret(plain_key)
            existing.provider = provider_clean
            existing.name = clean_name
            existing.priority = int(payload.priority)
            existing.model_map = clean_map
            existing.api_base = clean_base
            existing.allowed_models = clean_models
            existing.is_active = bool(payload.is_active)
            existing.updated_at = utcnow()
            await db_session.flush()
            record = existing
        else:
            if not payload.api_key or not payload.api_key.strip():
                raise DomainError(
                    "api_key is required when creating a new BYOK credential"
                )
            plain_key = payload.api_key.strip()
            encrypted = vault.encrypt_secret(plain_key)
            masked = vault.mask_secret(plain_key)
            record = AppCredentialModel(
                app_id=principal.app_id,
                provider=provider_clean,
                name=clean_name,
                priority=int(payload.priority),
                model_map=clean_map,
                encrypted_api_key=encrypted,
                api_base=clean_base,
                allowed_models=clean_models,
                is_active=bool(payload.is_active),
            )
            db_session.add(record)
            await db_session.flush()

        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="credential.upsert",
            resource_type="app_credential",
            resource_id=str(record.id),
            details={
                "provider": provider_clean,
                "name": clean_name,
                "priority": int(record.priority),
                "has_api_base": bool(clean_base),
                "is_active": record.is_active,
            },
            ip_address=request.client.host if request.client else None,
        )

    tracker = _get_llm_health_tracker(request)
    channel_id = f"app_cred:{record.id}"
    await tracker.reset_health(channel_id=channel_id)
    health_map = await tracker.get_channels_health([channel_id])
    return CredentialResponse(
        id=record.id,
        app_id=record.app_id,
        provider=record.provider,
        name=record.name,
        priority=int(record.priority or 100),
        model_map=dict(record.model_map or {}),
        masked_api_key=masked,
        api_base=record.api_base,
        allowed_models=record.allowed_models,
        is_active=record.is_active,
        health=health_map.get(channel_id),
        created_at=record.created_at,
        updated_at=record.updated_at,
    )


@router.post("/probe", response_model=ProbeCredentialResponse)
async def probe_app_credential_gateway(
    payload: ProbeCredentialRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> ProbeCredentialResponse:
    """Verify BYOK custom model gateway connectivity and discover upstream models."""
    db_manager = request.app.state.db_manager
    vault: CredentialVault = request.app.state.credential_vault
    provider_clean = normalize_provider_name(payload.provider)
    raw_key = payload.api_key.strip() if payload.api_key else None
    raw_base = payload.api_base

    if not raw_key or raw_base is None:
        async with db_manager.session(app_id=principal.app_id) as db_session:
            if payload.credential_id is not None:
                existing = await db_session.scalar(
                    select(AppCredentialModel).where(
                        AppCredentialModel.id == payload.credential_id,
                        AppCredentialModel.app_id == principal.app_id,
                    )
                )
            else:
                existing = await db_session.scalar(
                    select(AppCredentialModel)
                    .where(
                        AppCredentialModel.app_id == principal.app_id,
                        AppCredentialModel.provider == provider_clean,
                    )
                    .order_by(AppCredentialModel.priority.asc(), AppCredentialModel.updated_at.desc())
                    .limit(1)
                )
            if existing is not None:
                if not raw_key:
                    raw_key = vault.decrypt_secret(existing.encrypted_api_key)
                if raw_base is None:
                    raw_base = existing.api_base

    clean_base = await _normalize_and_validate_api_base(raw_base, request)
    probe_url, headers = _build_probe_request(
        provider=provider_clean,
        api_key=raw_key,
        api_base=clean_base,
    )
    settings = request.app.state.settings
    allow_private = bool(settings.allow_private_mcp_urls or not settings.is_production)
    safe_probe_url = await async_validate_remote_url(
        probe_url, allow_private=allow_private
    )

    started = time.monotonic()
    try:
        async with httpx.AsyncClient(
            timeout=payload.timeout_seconds,
            follow_redirects=False,
        ) as client:
            resp = await client.get(safe_probe_url, headers=headers)
        latency_ms = int((time.monotonic() - started) * 1000)
        parsed_body: Any = None
        try:
            parsed_body = resp.json()
        except Exception:
            parsed_body = None
        discovered = _extract_discovered_models(parsed_body) if resp.is_success else []
        err_type: Optional[str] = None
        err_msg: Optional[str] = None
        if not resp.is_success:
            err_type = "http_error"
            err_msg = _format_probe_http_error(resp, parsed_body)
        return ProbeCredentialResponse(
            ok=resp.is_success,
            provider=provider_clean,
            api_base=clean_base,
            probe_url=safe_probe_url,
            status_code=resp.status_code,
            latency_ms=latency_ms,
            discovered_models=discovered,
            error_type=err_type,
            error=err_msg,
        )
    except Exception as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        err_type, err_msg = _format_probe_exception(
            exc,
            timeout_seconds=payload.timeout_seconds,
            secret=raw_key,
        )
        return ProbeCredentialResponse(
            ok=False,
            provider=provider_clean,
            api_base=clean_base,
            probe_url=safe_probe_url,
            status_code=None,
            latency_ms=latency_ms,
            discovered_models=[],
            error_type=err_type,
            error=err_msg,
        )


@router.get("", response_model=list[CredentialResponse])
async def list_app_credentials(
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> list[CredentialResponse]:
    db_manager = request.app.state.db_manager
    vault: CredentialVault = request.app.state.credential_vault
    async with db_manager.session(app_id=principal.app_id) as db_session:
        rows = (
            await db_session.scalars(
                select(AppCredentialModel)
                .where(AppCredentialModel.app_id == principal.app_id)
                .order_by(
                    AppCredentialModel.provider.asc(),
                    AppCredentialModel.priority.asc(),
                    AppCredentialModel.created_at.asc(),
                )
            )
        ).all()
    tracker = _get_llm_health_tracker(request)
    health_map = await tracker.get_channels_health([f"app_cred:{r.id}" for r in rows])
    out: list[CredentialResponse] = []
    for r in rows:
        plain = vault.decrypt_secret(r.encrypted_api_key)
        out.append(
            CredentialResponse(
                id=r.id,
                app_id=r.app_id,
                provider=r.provider,
                name=r.name,
                priority=int(r.priority or 100),
                model_map=dict(r.model_map or {}),
                masked_api_key=vault.mask_secret(plain),
                api_base=r.api_base,
                allowed_models=r.allowed_models,
                is_active=r.is_active,
                health=health_map.get(f"app_cred:{r.id}"),
                created_at=r.created_at,
                updated_at=r.updated_at,
            )
        )
    return out


@router.post("/{credential_id}/reset-health")
async def reset_app_credential_health(
    credential_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> dict[str, Any]:
    """Reset Redis cooldown state for an App-owned BYOK credential."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        row = await db_session.scalar(
            select(AppCredentialModel).where(
                AppCredentialModel.id == credential_id,
                AppCredentialModel.app_id == principal.app_id,
            )
        )
        if row is None:
            raise ResourceNotFoundError("AppCredential", str(credential_id))
    tracker = _get_llm_health_tracker(request)
    channel_id = f"app_cred:{credential_id}"
    cleared = await tracker.reset_health(channel_id=channel_id)
    health_map = await tracker.get_channels_health([channel_id])
    return {
        "credential_id": str(credential_id),
        "cleared_count": cleared,
        "health": health_map.get(channel_id),
    }


@router.delete("/{provider_or_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_app_credential(
    provider_or_id: str,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> None:
    db_manager = request.app.state.db_manager
    cred_uuid: Optional[uuid.UUID] = None
    try:
        cred_uuid = uuid.UUID(provider_or_id)
    except ValueError:
        cred_uuid = None

    deleted_channel_ids: list[str] = []
    async with db_manager.session(app_id=principal.app_id) as db_session:
        if cred_uuid is not None:
            existing = await db_session.scalar(
                select(AppCredentialModel).where(
                    AppCredentialModel.id == cred_uuid,
                    AppCredentialModel.app_id == principal.app_id,
                )
            )
            if existing is not None:
                deleted_channel_ids.append(f"app_cred:{existing.id}")
                await db_session.delete(existing)
            await AuditLogRepository(db_session).record_event(
                app_id=principal.app_id,
                actor_user_id=principal.user_id,
                action="credential.delete",
                resource_type="app_credential",
                resource_id=str(cred_uuid),
                details={"credential_id": str(cred_uuid)},
                ip_address=request.client.host if request.client else None,
            )
        else:
            provider_clean = normalize_provider_name(provider_or_id)
            rows = (
                await db_session.scalars(
                    select(AppCredentialModel).where(
                        AppCredentialModel.app_id == principal.app_id,
                        AppCredentialModel.provider == provider_clean,
                    )
                )
            ).all()
            deleted_channel_ids.extend(f"app_cred:{r.id}" for r in rows)
            await db_session.execute(
                delete(AppCredentialModel).where(
                    AppCredentialModel.app_id == principal.app_id,
                    AppCredentialModel.provider == provider_clean,
                )
            )
            await AuditLogRepository(db_session).record_event(
                app_id=principal.app_id,
                actor_user_id=principal.user_id,
                action="credential.delete",
                resource_type="app_credential",
                resource_id=provider_clean,
                details={"provider": provider_clean},
                ip_address=request.client.host if request.client else None,
            )
    if deleted_channel_ids:
        tracker = _get_llm_health_tracker(request)
        await tracker.reset_health(channel_ids=deleted_channel_ids)


# ---------------------------------------------------------------------------
# End-User Tool Credentials (`/v1/user-credentials`, backed by adk_tool_credentials)
# ---------------------------------------------------------------------------


class UpsertUserCredentialRequest(BaseModel):
    auth_type: Literal["oauth2", "http_bearer", "api_key"] = "oauth2"
    access_token: Optional[str] = Field(default=None, min_length=1)
    refresh_token: Optional[str] = Field(default=None, min_length=1)
    expires_at: Optional[int] = Field(default=None, ge=0)
    client_id: Optional[str] = None
    api_key: Optional[str] = Field(default=None, min_length=1)


class UserCredentialSummaryResponse(BaseModel):
    credential_key: str
    auth_type: str
    has_refresh_token: bool = False
    expires_at: Optional[int] = None
    created_at: datetime
    updated_at: datetime


def _validate_credential_key(raw_key: str) -> str:
    cleaned = (raw_key or "").strip()
    if not _USER_CREDENTIAL_KEY_RE.match(cleaned):
        raise DomainError(
            "credential_key must be 1-255 characters matching [A-Za-z0-9_.:-]"
        )
    return cleaned


def _require_end_user_id(principal: PrincipalContext) -> uuid.UUID:
    if principal.user_id is None:
        raise PermissionDeniedError(
            "End-user identity is required for user tool credentials"
        )
    return principal.user_id


def _build_user_auth_credential(payload: UpsertUserCredentialRequest) -> AuthCredential:
    if payload.auth_type == "oauth2":
        if not payload.access_token or not payload.access_token.strip():
            raise DomainError("access_token is required when auth_type='oauth2'")
        return AuthCredential(
            auth_type=AuthCredentialTypes.OAUTH2,
            oauth2=OAuth2Auth(
                client_id=payload.client_id.strip() if payload.client_id else None,
                access_token=payload.access_token.strip(),
                refresh_token=payload.refresh_token.strip() if payload.refresh_token else None,
                expires_at=payload.expires_at,
            ),
        )
    if payload.auth_type == "http_bearer":
        token = (payload.access_token or "").strip()
        if not token:
            raise DomainError("access_token is required when auth_type='http_bearer'")
        return AuthCredential(
            auth_type=AuthCredentialTypes.HTTP,
            http=HttpAuth(
                scheme="bearer",
                credentials=HttpCredentials(token=token),
            ),
        )
    if not payload.api_key or not payload.api_key.strip():
        raise DomainError("api_key is required when auth_type='api_key'")
    return AuthCredential(
        auth_type=AuthCredentialTypes.API_KEY,
        api_key=payload.api_key.strip(),
    )


def _summarize_user_credential(
    row: AdkToolCredentialModel,
    vault: CredentialVault,
) -> UserCredentialSummaryResponse:
    raw_json = vault.decrypt_secret(row.encrypted_credential)
    cred = AuthCredential.model_validate_json(raw_json)
    return UserCredentialSummaryResponse(
        credential_key=row.credential_key,
        auth_type=cred.auth_type.value,
        has_refresh_token=bool(cred.oauth2 and cred.oauth2.refresh_token),
        expires_at=cred.oauth2.expires_at if cred.oauth2 else None,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


@user_router.get("", response_model=list[UserCredentialSummaryResponse])
async def list_user_credentials(
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> list[UserCredentialSummaryResponse]:
    user_id = _require_end_user_id(principal)
    db_manager = request.app.state.db_manager
    vault: CredentialVault = request.app.state.credential_vault
    async with db_manager.session(app_id=principal.app_id) as db_session:
        rows = (
            await db_session.scalars(
                select(AdkToolCredentialModel)
                .where(
                    AdkToolCredentialModel.app_id == principal.app_id,
                    AdkToolCredentialModel.user_id == user_id,
                )
                .order_by(AdkToolCredentialModel.updated_at.desc())
            )
        ).all()
        return [_summarize_user_credential(r, vault) for r in rows]


@user_router.put("/{credential_key}", response_model=UserCredentialSummaryResponse)
async def upsert_user_credential(
    credential_key: str,
    payload: UpsertUserCredentialRequest,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> UserCredentialSummaryResponse:
    user_id = _require_end_user_id(principal)
    key_clean = _validate_credential_key(credential_key)
    auth_cred = _build_user_auth_credential(payload)
    sanitized = _credential_without_client_secret(auth_cred) or auth_cred
    db_manager = request.app.state.db_manager
    vault: CredentialVault = request.app.state.credential_vault
    encrypted = vault.encrypt_secret(
        sanitized.model_dump_json(by_alias=True, exclude_none=True)
    )

    async with db_manager.session(app_id=principal.app_id) as db_session:
        existing = await db_session.scalar(
            select(AdkToolCredentialModel).where(
                AdkToolCredentialModel.app_id == principal.app_id,
                AdkToolCredentialModel.user_id == user_id,
                AdkToolCredentialModel.credential_key == key_clean,
            )
        )
        if existing is not None:
            existing.encrypted_credential = encrypted
            existing.updated_at = utcnow()
            record = existing
        else:
            record = AdkToolCredentialModel(
                app_id=principal.app_id,
                user_id=user_id,
                credential_key=key_clean,
                encrypted_credential=encrypted,
            )
            db_session.add(record)
        await db_session.flush()
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=user_id,
            action="user_credential.upsert",
            resource_type="adk_tool_credential",
            resource_id=key_clean,
            details={"auth_type": sanitized.auth_type.value},
            ip_address=request.client.host if request.client else None,
        )
        return _summarize_user_credential(record, vault)


@user_router.delete("/{credential_key}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_user_credential(
    credential_key: str,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> None:
    user_id = _require_end_user_id(principal)
    key_clean = _validate_credential_key(credential_key)
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        await db_session.execute(
            delete(AdkToolCredentialModel).where(
                AdkToolCredentialModel.app_id == principal.app_id,
                AdkToolCredentialModel.user_id == user_id,
                AdkToolCredentialModel.credential_key == key_clean,
            )
        )
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=user_id,
            action="user_credential.delete",
            resource_type="adk_tool_credential",
            resource_id=key_clean,
            details={},
            ip_address=request.client.host if request.client else None,
        )
