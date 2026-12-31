"""Media Generation Catalog, Pricing, User Credit Wallets, Signed Range Media, and Webhook Routes."""

from __future__ import annotations

import logging
import re
from typing import Any, Literal, Optional
import uuid

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from saas_agent.agent_runtime.mcp_skills import async_validate_remote_url
from saas_agent.agent_runtime.session_adapter import format_adk_app_name, format_adk_user_id
from saas_agent.api_gateway.auth import (
    PrincipalContext,
    get_current_principal,
    require_app_client,
    require_platform_admin,
)
from saas_agent.domain.exceptions import (
    AuthenticationError,
    DomainError,
    PermissionDeniedError,
    ResourceNotFoundError,
)
from saas_agent.domain.models import (
    AppCredentialModel,
    MediaGatewayBindingModel,
    MediaGenerationTaskModel,
    MediaModelSpecModel,
    MediaPricingRuleModel,
    utcnow,
)
from saas_agent.domain.repositories import AuditLogRepository
from saas_agent.media_engine.pricing_service import (
    SUPPORTED_MEDIA_GATEWAY_PROVIDERS,
    normalize_spec_dim,
)
from saas_agent.media_engine.providers import (
    ApimartVideoGateway,
    probe_media_gateway,
    validate_adapter_config,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["media & user credits"])

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


# ---------------------------------------------------------------------------
# Pydantic Schemas
# ---------------------------------------------------------------------------
class UpsertMediaModelRequest(BaseModel):
    model_key: str = Field(..., min_length=2, max_length=128)
    modality: Literal["image", "video"]
    display_name: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = None
    capabilities: dict[str, Any] = Field(default_factory=dict)
    is_active: bool = True
    sort_order: int = 100


class UpdateMediaModelRequest(BaseModel):
    display_name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    description: Optional[str] = None
    capabilities: Optional[dict[str, Any]] = None
    is_active: Optional[bool] = None
    sort_order: Optional[int] = None


class UpsertPricingRuleRequest(BaseModel):
    model_key: str = Field(..., min_length=2, max_length=128)
    app_id: Optional[uuid.UUID] = None
    billing_mode: Literal["per_image", "per_second", "fixed"]
    resolution: str = Field(default="*", max_length=32)
    quality: str = Field(default="*", max_length=32)
    credits_per_unit: int = Field(..., ge=1)
    extra_rules: dict[str, Any] = Field(default_factory=dict)
    is_active: bool = True


class UpdatePricingRuleRequest(BaseModel):
    credits_per_unit: Optional[int] = Field(default=None, ge=1)
    extra_rules: Optional[dict[str, Any]] = None
    is_active: Optional[bool] = None


class UpsertGatewayBindingRequest(BaseModel):
    model_key: str = Field(..., min_length=2, max_length=128)
    gateway_provider: str = Field(..., min_length=2, max_length=64)
    api_base: Optional[str] = Field(default=None, max_length=512)
    upstream_model_name: str = Field(..., min_length=1, max_length=128)
    credential_provider: Optional[str] = Field(default=None, max_length=64)
    priority: int = Field(default=100, ge=1)
    weight: int = Field(default=100, ge=1)
    upstream_cost_spec: dict[str, Any] = Field(default_factory=dict)
    adapter_config: dict[str, Any] = Field(default_factory=dict)
    is_active: bool = True


class UpdateGatewayBindingRequest(BaseModel):
    api_base: Optional[str] = Field(default=None, max_length=512)
    upstream_model_name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    credential_provider: Optional[str] = Field(default=None, max_length=64)
    priority: Optional[int] = Field(default=None, ge=1)
    weight: Optional[int] = Field(default=None, ge=1)
    upstream_cost_spec: Optional[dict[str, Any]] = None
    adapter_config: Optional[dict[str, Any]] = None
    is_active: Optional[bool] = None


class ProbeMediaGatewayRequest(BaseModel):
    credential_provider: Optional[str] = Field(default=None, max_length=64)
    api_base: Optional[str] = None
    api_key: Optional[str] = None
    modality: Literal["image", "video", "all"] = "all"


class SyncOpenAIModelsRequest(BaseModel):
    api_base: Optional[str] = None
    api_key: Optional[str] = None
    register_missing: bool = False
    default_credits_per_image: int = Field(default=10, ge=1)


class AppSyncOpenAIModelsRequest(BaseModel):
    credential_provider: str = Field(default="openai_images", min_length=2, max_length=64)
    api_base: Optional[str] = None
    api_key: Optional[str] = None
    register_missing: bool = True
    default_credits_per_image: int = Field(default=10, ge=1)
    model_ids: Optional[list[str]] = None


class TopupUserCreditsRequest(BaseModel):
    amount_credits: int = Field(..., ge=1)
    idempotency_key: Optional[str] = Field(default=None, max_length=255)
    description: Optional[str] = Field(default=None, max_length=500)
    reference_id: Optional[str] = Field(default=None, max_length=128)
    deduct_from_app_wallet: Optional[bool] = None


class RestGenerateImageRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=8000)
    model: Optional[str] = None
    size: str = "1024x1024"
    quality: Optional[str] = None
    n: int = Field(default=1, ge=1, le=4)
    reference_artifact_filenames: list[str] = Field(default_factory=list)
    conversation_id: Optional[uuid.UUID] = None


class RestGenerateVideoRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=7000)
    model: Optional[str] = None
    duration: int = Field(default=5, ge=1, le=60)
    resolution: str = "768P"
    aspect_ratio: Optional[str] = "16:9"
    first_frame_url: Optional[str] = None
    last_frame_url: Optional[str] = None
    first_frame_artifact: Optional[str] = None
    first_frame_version: Optional[int] = None
    last_frame_artifact: Optional[str] = None
    last_frame_version: Optional[int] = None
    conversation_id: Optional[uuid.UUID] = None


# ---------------------------------------------------------------------------
# Platform Admin Endpoints: Canonical Media Models, Pricing & Gateways
# ---------------------------------------------------------------------------
@router.get(
    "/v1/platform/media/models",
    dependencies=[Depends(require_platform_admin)],
)
async def admin_list_media_models(
    request: Request,
    modality: Optional[Literal["image", "video"]] = Query(default=None),
    include_inactive: bool = Query(default=True),
) -> list[dict[str, Any]]:
    db_manager = request.app.state.db_manager
    media_service = request.app.state.media_service
    async with db_manager.session(system=True) as db_session:
        await media_service.ensure_seeded(db_session)
        stmt = (
            select(MediaModelSpecModel)
            .where(MediaModelSpecModel.app_id.is_(None))
            .order_by(
                MediaModelSpecModel.sort_order.asc(), MediaModelSpecModel.model_key.asc()
            )
        )
        if not include_inactive:
            stmt = stmt.where(MediaModelSpecModel.is_active.is_(True))
        if modality:
            stmt = stmt.where(MediaModelSpecModel.modality == modality)
        rows = (await db_session.scalars(stmt)).all()
        return [
            {
                "id": str(r.id),
                "app_id": None,
                "scope": "platform",
                "model_key": r.model_key,
                "modality": r.modality,
                "display_name": r.display_name,
                "description": r.description,
                "capabilities": dict(r.capabilities or {}),
                "is_active": r.is_active,
                "sort_order": r.sort_order,
            }
            for r in rows
        ]


@router.post(
    "/v1/platform/media/models",
    dependencies=[Depends(require_platform_admin)],
)
async def admin_upsert_media_model(
    payload: UpsertMediaModelRequest,
    request: Request,
) -> dict[str, Any]:
    db_manager = request.app.state.db_manager
    media_service = request.app.state.media_service
    async with db_manager.session(system=True) as db_session:
        await media_service.ensure_seeded(db_session)
        m = await media_service._pricing.upsert_model(
            db_session,
            app_id=None,
            model_key=payload.model_key,
            modality=payload.modality,
            display_name=payload.display_name,
            description=payload.description,
            capabilities=payload.capabilities,
            is_active=payload.is_active,
            sort_order=payload.sort_order,
        )
        return {
            "id": str(m.id),
            "app_id": None,
            "scope": "platform",
            "model_key": m.model_key,
            "modality": m.modality,
            "display_name": m.display_name,
            "capabilities": dict(m.capabilities or {}),
            "is_active": m.is_active,
        }


@router.patch(
    "/v1/platform/media/models/{model_key}",
    dependencies=[Depends(require_platform_admin)],
)
async def admin_update_media_model(
    model_key: str,
    payload: UpdateMediaModelRequest,
    request: Request,
) -> dict[str, Any]:
    db_manager = request.app.state.db_manager
    async with db_manager.session(system=True) as db_session:
        row = await db_session.scalar(
            select(MediaModelSpecModel).where(
                MediaModelSpecModel.model_key == model_key,
                MediaModelSpecModel.app_id.is_(None),
            )
        )
        if row is None:
            raise ResourceNotFoundError("MediaModel", model_key)
        if payload.display_name is not None:
            row.display_name = payload.display_name
        if payload.description is not None:
            row.description = payload.description
        if payload.capabilities is not None:
            row.capabilities = dict(payload.capabilities)
        if payload.is_active is not None:
            row.is_active = payload.is_active
        if payload.sort_order is not None:
            row.sort_order = payload.sort_order
        row.updated_at = utcnow()
        await db_session.flush()
        return {
            "id": str(row.id),
            "model_key": row.model_key,
            "modality": row.modality,
            "display_name": row.display_name,
            "capabilities": dict(row.capabilities or {}),
            "is_active": row.is_active,
            "sort_order": row.sort_order,
        }


@router.get(
    "/v1/platform/media/pricing",
    dependencies=[Depends(require_platform_admin)],
)
async def admin_list_pricing_rules(
    request: Request,
    model_key: Optional[str] = Query(default=None),
) -> list[dict[str, Any]]:
    db_manager = request.app.state.db_manager
    media_service = request.app.state.media_service
    async with db_manager.session(system=True) as db_session:
        await media_service.ensure_seeded(db_session)
        stmt = select(MediaPricingRuleModel).order_by(MediaPricingRuleModel.model_key.asc())
        if model_key:
            stmt = stmt.where(MediaPricingRuleModel.model_key == model_key)
        rows = (await db_session.scalars(stmt)).all()
        return [
            {
                "id": str(r.id),
                "model_key": r.model_key,
                "app_id": str(r.app_id) if r.app_id else None,
                "billing_mode": r.billing_mode,
                "resolution": r.resolution,
                "quality": r.quality,
                "credits_per_unit": int(r.credits_per_unit),
                "extra_rules": dict(r.extra_rules or {}),
                "is_active": r.is_active,
            }
            for r in rows
        ]


@router.post(
    "/v1/platform/media/pricing",
    dependencies=[Depends(require_platform_admin)],
)
async def admin_upsert_pricing_rule(
    payload: UpsertPricingRuleRequest,
    request: Request,
) -> dict[str, Any]:
    db_manager = request.app.state.db_manager
    media_service = request.app.state.media_service
    norm_res = normalize_spec_dim(payload.resolution)
    norm_qual = normalize_spec_dim(payload.quality)
    async with db_manager.session(system=True) as db_session:
        await media_service.ensure_seeded(db_session)
        await media_service._pricing.get_model(db_session, payload.model_key)
        stmt = select(MediaPricingRuleModel).where(
            MediaPricingRuleModel.model_key == payload.model_key,
            MediaPricingRuleModel.billing_mode == payload.billing_mode,
            MediaPricingRuleModel.resolution == norm_res,
            MediaPricingRuleModel.quality == norm_qual,
            (
                MediaPricingRuleModel.app_id == payload.app_id
                if payload.app_id is not None
                else MediaPricingRuleModel.app_id.is_(None)
            ),
        )
        rule = await db_session.scalar(stmt)
        if rule is None:
            rule = MediaPricingRuleModel(
                model_key=payload.model_key,
                app_id=payload.app_id,
                billing_mode=payload.billing_mode,
                resolution=norm_res,
                quality=norm_qual,
                credits_per_unit=payload.credits_per_unit,
                extra_rules=dict(payload.extra_rules or {}),
                is_active=payload.is_active,
            )
            db_session.add(rule)
        else:
            rule.credits_per_unit = payload.credits_per_unit
            rule.extra_rules = dict(payload.extra_rules or {})
            rule.is_active = payload.is_active
            rule.updated_at = utcnow()
        await db_session.flush()
        return {
            "id": str(rule.id),
            "model_key": rule.model_key,
            "app_id": str(rule.app_id) if rule.app_id else None,
            "billing_mode": rule.billing_mode,
            "resolution": rule.resolution,
            "quality": rule.quality,
            "credits_per_unit": int(rule.credits_per_unit),
            "is_active": rule.is_active,
        }


@router.patch(
    "/v1/platform/media/pricing/{rule_id}",
    dependencies=[Depends(require_platform_admin)],
)
async def admin_update_pricing_rule(
    rule_id: uuid.UUID,
    payload: UpdatePricingRuleRequest,
    request: Request,
) -> dict[str, Any]:
    db_manager = request.app.state.db_manager
    async with db_manager.session(system=True) as db_session:
        rule = await db_session.scalar(
            select(MediaPricingRuleModel).where(MediaPricingRuleModel.id == rule_id)
        )
        if rule is None:
            raise ResourceNotFoundError("MediaPricingRule", str(rule_id))
        if payload.credits_per_unit is not None:
            rule.credits_per_unit = payload.credits_per_unit
        if payload.extra_rules is not None:
            rule.extra_rules = dict(payload.extra_rules)
        if payload.is_active is not None:
            rule.is_active = payload.is_active
        rule.updated_at = utcnow()
        await db_session.flush()
        return {
            "id": str(rule.id),
            "model_key": rule.model_key,
            "credits_per_unit": int(rule.credits_per_unit),
            "is_active": rule.is_active,
        }


@router.get(
    "/v1/platform/media/gateways",
    dependencies=[Depends(require_platform_admin)],
)
async def admin_list_gateway_bindings(
    request: Request,
    model_key: Optional[str] = Query(default=None),
) -> list[dict[str, Any]]:
    db_manager = request.app.state.db_manager
    media_service = request.app.state.media_service
    async with db_manager.session(system=True) as db_session:
        await media_service.ensure_seeded(db_session)
        stmt = (
            select(MediaGatewayBindingModel)
            .where(MediaGatewayBindingModel.app_id.is_(None))
            .order_by(
                MediaGatewayBindingModel.model_key.asc(),
                MediaGatewayBindingModel.priority.asc(),
            )
        )
        if model_key:
            stmt = stmt.where(MediaGatewayBindingModel.model_key == model_key)
        rows = (await db_session.scalars(stmt)).all()
        return [
            {
                "id": str(r.id),
                "app_id": None,
                "scope": "platform",
                "model_key": r.model_key,
                "gateway_provider": r.gateway_provider,
                "api_base": r.api_base,
                "upstream_model_name": r.upstream_model_name,
                "credential_provider": r.credential_provider,
                "priority": r.priority,
                "weight": r.weight,
                "upstream_cost_spec": dict(r.upstream_cost_spec or {}),
                "adapter_config": dict(r.adapter_config or {}),
                "is_active": r.is_active,
            }
            for r in rows
        ]


@router.post(
    "/v1/platform/media/gateways",
    dependencies=[Depends(require_platform_admin)],
)
async def admin_upsert_gateway_binding(
    payload: UpsertGatewayBindingRequest,
    request: Request,
) -> dict[str, Any]:
    if payload.gateway_provider not in SUPPORTED_MEDIA_GATEWAY_PROVIDERS:
        raise DomainError(
            f"Unsupported gateway_provider '{payload.gateway_provider}'. "
            f"Supported: {sorted(SUPPORTED_MEDIA_GATEWAY_PROVIDERS)}"
        )
    clean_adapter_cfg = validate_adapter_config(payload.adapter_config)
    settings = request.app.state.settings
    if payload.api_base:
        await async_validate_remote_url(
            payload.api_base, allow_private=bool(settings.allow_private_mcp_urls)
        )
    clean_base = payload.api_base.strip().rstrip("/") if payload.api_base and payload.api_base.strip() else None
    cred_prov = (
        payload.credential_provider.strip().lower()
        if payload.credential_provider and payload.credential_provider.strip()
        else None
    )
    db_manager = request.app.state.db_manager
    media_service = request.app.state.media_service
    async with db_manager.session(system=True) as db_session:
        await media_service.ensure_seeded(db_session)
        await media_service._pricing.get_model(db_session, payload.model_key, app_id=None)
        existing = await db_session.scalar(
            select(MediaGatewayBindingModel).where(
                MediaGatewayBindingModel.app_id.is_(None),
                MediaGatewayBindingModel.model_key == payload.model_key,
                MediaGatewayBindingModel.gateway_provider == payload.gateway_provider,
                MediaGatewayBindingModel.upstream_model_name == payload.upstream_model_name,
                (
                    MediaGatewayBindingModel.api_base == clean_base
                    if clean_base is not None
                    else MediaGatewayBindingModel.api_base.is_(None)
                ),
                (
                    MediaGatewayBindingModel.credential_provider == cred_prov
                    if cred_prov is not None
                    else MediaGatewayBindingModel.credential_provider.is_(None)
                ),
            )
        )
        if existing is None:
            existing = MediaGatewayBindingModel(
                app_id=None,
                model_key=payload.model_key,
                gateway_provider=payload.gateway_provider,
                api_base=clean_base,
                upstream_model_name=payload.upstream_model_name,
                credential_provider=cred_prov,
                priority=payload.priority,
                weight=payload.weight,
                upstream_cost_spec=dict(payload.upstream_cost_spec or {}),
                adapter_config=clean_adapter_cfg,
                is_active=payload.is_active,
            )
            db_session.add(existing)
        else:
            existing.api_base = clean_base
            existing.credential_provider = cred_prov
            existing.priority = payload.priority
            existing.weight = payload.weight
            existing.upstream_cost_spec = dict(payload.upstream_cost_spec or {})
            existing.adapter_config = clean_adapter_cfg
            existing.is_active = payload.is_active
            existing.updated_at = utcnow()
        await db_session.flush()
        binding_id_str = str(existing.id)
    await media_service.reset_gateway_health(channel_id=f"platform_binding:{binding_id_str}")
    return {
        "id": binding_id_str,
        "app_id": None,
        "scope": "platform",
        "model_key": existing.model_key,
        "gateway_provider": existing.gateway_provider,
        "api_base": existing.api_base,
        "upstream_model_name": existing.upstream_model_name,
        "credential_provider": existing.credential_provider,
        "priority": existing.priority,
        "adapter_config": dict(existing.adapter_config or {}),
        "is_active": existing.is_active,
    }


@router.patch(
    "/v1/platform/media/gateways/{binding_id}",
    dependencies=[Depends(require_platform_admin)],
)
async def admin_update_gateway_binding(
    binding_id: uuid.UUID,
    payload: UpdateGatewayBindingRequest,
    request: Request,
) -> dict[str, Any]:
    settings = request.app.state.settings
    if payload.api_base:
        await async_validate_remote_url(
            payload.api_base, allow_private=bool(settings.allow_private_mcp_urls)
        )
    db_manager = request.app.state.db_manager
    async with db_manager.session(system=True) as db_session:
        row = await db_session.scalar(
            select(MediaGatewayBindingModel).where(MediaGatewayBindingModel.id == binding_id)
        )
        if row is None:
            raise ResourceNotFoundError("MediaGatewayBinding", str(binding_id))
        if payload.api_base is not None:
            row.api_base = payload.api_base.rstrip("/")
        if payload.upstream_model_name is not None:
            row.upstream_model_name = payload.upstream_model_name
        if payload.credential_provider is not None:
            row.credential_provider = payload.credential_provider
        if payload.priority is not None:
            row.priority = payload.priority
        if payload.weight is not None:
            row.weight = payload.weight
        if payload.upstream_cost_spec is not None:
            row.upstream_cost_spec = dict(payload.upstream_cost_spec)
        if payload.adapter_config is not None:
            row.adapter_config = validate_adapter_config(payload.adapter_config)
        if payload.is_active is not None:
            row.is_active = payload.is_active
        row.updated_at = utcnow()
        await db_session.flush()
    media_service = request.app.state.media_service
    await media_service.reset_gateway_health(channel_id=f"platform_binding:{binding_id}")
    return {
        "id": str(row.id),
        "model_key": row.model_key,
        "gateway_provider": row.gateway_provider,
        "priority": row.priority,
        "is_active": row.is_active,
    }


@router.delete(
    "/v1/platform/media/gateways/{binding_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_platform_admin)],
)
async def admin_delete_gateway_binding(
    binding_id: uuid.UUID,
    request: Request,
) -> Response:
    db_manager = request.app.state.db_manager
    media_service = request.app.state.media_service
    async with db_manager.session(system=True) as db_session:
        row = await db_session.scalar(
            select(MediaGatewayBindingModel).where(
                MediaGatewayBindingModel.id == binding_id,
                MediaGatewayBindingModel.app_id.is_(None),
            )
        )
        if row is None:
            raise ResourceNotFoundError("MediaGatewayBinding", str(binding_id))
        await db_session.delete(row)
    await media_service.reset_gateway_health(channel_id=f"platform_binding:{binding_id}")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/v1/platform/media/gateways/sync-openai-models",
    dependencies=[Depends(require_platform_admin)],
)
async def admin_sync_openai_image_models(
    payload: SyncOpenAIModelsRequest,
    request: Request,
) -> dict[str, Any]:
    settings = request.app.state.settings
    media_service = request.app.state.media_service
    db_manager = request.app.state.db_manager
    api_base = (payload.api_base or settings.image_gateway_base_url or "").strip().rstrip("/")
    if not api_base:
        raise DomainError("No image gateway base URL configured or provided")
    api_key = (payload.api_key or settings.image_gateway_api_key or "").strip()
    if not api_key:
        raise DomainError("No image gateway API key configured or provided")
    models = await media_service._image_gw.list_models(
        api_base=api_base,
        api_key=api_key,
        allow_private=bool(settings.allow_private_mcp_urls),
    )
    registered: list[str] = []
    if payload.register_missing:
        async with db_manager.session(system=True) as db_session:
            await media_service.ensure_seeded(db_session)
            for m in models:
                mid = str(m.get("id") or "").strip()
                if not mid:
                    continue
                existing = await db_session.scalar(
                    select(MediaModelSpecModel).where(
                        MediaModelSpecModel.model_key == mid,
                        MediaModelSpecModel.app_id.is_(None),
                    )
                )
                if existing is None:
                    await media_service._pricing.upsert_model(
                        db_session,
                        app_id=None,
                        model_key=mid,
                        modality="image",
                        display_name=str(m.get("display_name") or mid),
                        capabilities={"max_n": 4, "supports_edit": True},
                    )
                    db_session.add(
                        MediaPricingRuleModel(
                            model_key=mid,
                            app_id=None,
                            billing_mode="per_image",
                            resolution="*",
                            quality="*",
                            credits_per_unit=payload.default_credits_per_image,
                            is_active=True,
                        )
                    )
                    db_session.add(
                        MediaGatewayBindingModel(
                            app_id=None,
                            model_key=mid,
                            gateway_provider="openai_images",
                            api_base=api_base,
                            upstream_model_name=mid,
                            credential_provider="openai_images",
                            priority=100,
                            weight=100,
                            is_active=True,
                        )
                    )
                    registered.append(mid)
    return {
        "api_base": api_base,
        "discovered_models": [m.get("id") for m in models if m.get("id")],
        "registered_models": registered,
    }


# ---------------------------------------------------------------------------
# App Developer Self-Serve Media Models, Pricing Overrides & Private Gateways
# ---------------------------------------------------------------------------
def _serialize_app_media_model(r: MediaModelSpecModel) -> dict[str, Any]:
    return {
        "id": str(r.id),
        "app_id": str(r.app_id) if r.app_id else None,
        "scope": "app" if r.app_id else "platform",
        "model_key": r.model_key,
        "modality": r.modality,
        "display_name": r.display_name,
        "description": r.description,
        "capabilities": dict(r.capabilities or {}),
        "is_active": r.is_active,
        "sort_order": r.sort_order,
    }


def _serialize_app_pricing_rule(r: MediaPricingRuleModel) -> dict[str, Any]:
    return {
        "id": str(r.id),
        "app_id": str(r.app_id) if r.app_id else None,
        "scope": "app" if r.app_id else "platform",
        "model_key": r.model_key,
        "billing_mode": r.billing_mode,
        "resolution": r.resolution,
        "quality": r.quality,
        "credits_per_unit": int(r.credits_per_unit),
        "extra_rules": dict(r.extra_rules or {}),
        "is_active": r.is_active,
    }


def _serialize_app_gateway_binding(
    r: MediaGatewayBindingModel,
    *,
    health: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    # Never expose platform internal api_base URLs to regular App callers
    return {
        "id": str(r.id),
        "app_id": str(r.app_id) if r.app_id else None,
        "scope": "app" if r.app_id else "platform",
        "model_key": r.model_key,
        "gateway_provider": r.gateway_provider,
        "api_base": r.api_base if r.app_id is not None else None,
        "upstream_model_name": r.upstream_model_name,
        "credential_provider": r.credential_provider,
        "priority": r.priority,
        "weight": r.weight,
        "upstream_cost_spec": dict(r.upstream_cost_spec or {}) if r.app_id is not None else {},
        "adapter_config": dict(r.adapter_config or {}) if r.app_id is not None else {},
        "is_active": r.is_active,
        "health": health if r.app_id is not None else None,
    }


@router.get("/v1/apps/media/models")
async def app_list_media_models(
    request: Request,
    modality: Optional[Literal["image", "video"]] = Query(default=None),
    include_inactive: bool = Query(default=True),
    scope: Literal["all", "app", "platform"] = Query(default="all"),
    principal: PrincipalContext = Depends(require_app_client),
) -> list[dict[str, Any]]:
    db_manager = request.app.state.db_manager
    media_service = request.app.state.media_service
    async with db_manager.session(system=True) as sys_sess:
        await media_service.ensure_seeded(sys_sess)
    async with db_manager.session(app_id=principal.app_id) as db_session:
        stmt = select(MediaModelSpecModel).order_by(
            MediaModelSpecModel.sort_order.asc(), MediaModelSpecModel.model_key.asc()
        )
        if scope == "app":
            stmt = stmt.where(MediaModelSpecModel.app_id == principal.app_id)
        elif scope == "platform":
            stmt = stmt.where(MediaModelSpecModel.app_id.is_(None))
        if not include_inactive:
            stmt = stmt.where(MediaModelSpecModel.is_active.is_(True))
        if modality:
            stmt = stmt.where(MediaModelSpecModel.modality == modality)
        rows = (await db_session.scalars(stmt)).all()
        return [_serialize_app_media_model(r) for r in rows]


@router.post("/v1/apps/media/models")
async def app_upsert_media_model(
    payload: UpsertMediaModelRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> dict[str, Any]:
    db_manager = request.app.state.db_manager
    media_service = request.app.state.media_service
    model_key = payload.model_key.strip()
    async with db_manager.session(app_id=principal.app_id) as db_session:
        m = await media_service._pricing.upsert_model(
            db_session,
            app_id=principal.app_id,
            model_key=model_key,
            modality=payload.modality,
            display_name=payload.display_name.strip(),
            description=payload.description,
            capabilities=payload.capabilities,
            is_active=payload.is_active,
            sort_order=payload.sort_order,
        )
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="app_media_model.upsert",
            resource_type="media_model",
            resource_id=model_key,
            details={"modality": m.modality, "is_active": m.is_active},
            ip_address=request.client.host if request.client else None,
        )
        return _serialize_app_media_model(m)


@router.patch("/v1/apps/media/models/{model_key}")
async def app_update_media_model(
    model_key: str,
    payload: UpdateMediaModelRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> dict[str, Any]:
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        row = await db_session.scalar(
            select(MediaModelSpecModel).where(
                MediaModelSpecModel.app_id == principal.app_id,
                MediaModelSpecModel.model_key == model_key,
            )
        )
        if row is None:
            raise ResourceNotFoundError("MediaModel", model_key)
        if payload.display_name is not None:
            row.display_name = payload.display_name.strip()
        if payload.description is not None:
            row.description = payload.description
        if payload.capabilities is not None:
            row.capabilities = dict(payload.capabilities)
        if payload.is_active is not None:
            row.is_active = payload.is_active
        if payload.sort_order is not None:
            row.sort_order = payload.sort_order
        row.updated_at = utcnow()
        await db_session.flush()
        return _serialize_app_media_model(row)


@router.delete("/v1/apps/media/models/{model_key}", status_code=status.HTTP_204_NO_CONTENT)
async def app_delete_media_model(
    model_key: str,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> Response:
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        row = await db_session.scalar(
            select(MediaModelSpecModel).where(
                MediaModelSpecModel.app_id == principal.app_id,
                MediaModelSpecModel.model_key == model_key,
            )
        )
        if row is None:
            raise ResourceNotFoundError("MediaModel", model_key)
        priv_bindings = (
            await db_session.scalars(
                select(MediaGatewayBindingModel).where(
                    MediaGatewayBindingModel.app_id == principal.app_id,
                    MediaGatewayBindingModel.model_key == model_key,
                )
            )
        ).all()
        for b in priv_bindings:
            await db_session.delete(b)
        priv_rules = (
            await db_session.scalars(
                select(MediaPricingRuleModel).where(
                    MediaPricingRuleModel.app_id == principal.app_id,
                    MediaPricingRuleModel.model_key == model_key,
                )
            )
        ).all()
        for r in priv_rules:
            await db_session.delete(r)
        await db_session.delete(row)
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="app_media_model.delete",
            resource_type="media_model",
            resource_id=model_key,
            details={},
            ip_address=request.client.host if request.client else None,
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/v1/apps/media/pricing")
async def app_list_pricing_rules(
    request: Request,
    model_key: Optional[str] = Query(default=None),
    scope: Literal["all", "app", "platform"] = Query(default="all"),
    principal: PrincipalContext = Depends(require_app_client),
) -> list[dict[str, Any]]:
    db_manager = request.app.state.db_manager
    media_service = request.app.state.media_service
    async with db_manager.session(system=True) as sys_sess:
        await media_service.ensure_seeded(sys_sess)
    async with db_manager.session(app_id=principal.app_id) as db_session:
        stmt = select(MediaPricingRuleModel).order_by(
            MediaPricingRuleModel.model_key.asc(),
            MediaPricingRuleModel.app_id.asc().nullslast(),
        )
        if scope == "app":
            stmt = stmt.where(MediaPricingRuleModel.app_id == principal.app_id)
        elif scope == "platform":
            stmt = stmt.where(MediaPricingRuleModel.app_id.is_(None))
        if model_key:
            stmt = stmt.where(MediaPricingRuleModel.model_key == model_key)
        rows = (await db_session.scalars(stmt)).all()
        return [_serialize_app_pricing_rule(r) for r in rows]


@router.post("/v1/apps/media/pricing")
async def app_upsert_pricing_rule(
    payload: UpsertPricingRuleRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> dict[str, Any]:
    db_manager = request.app.state.db_manager
    media_service = request.app.state.media_service
    norm_res = normalize_spec_dim(payload.resolution)
    norm_qual = normalize_spec_dim(payload.quality)
    async with db_manager.session(system=True) as sys_sess:
        await media_service.ensure_seeded(sys_sess)
    async with db_manager.session(app_id=principal.app_id) as db_session:
        await media_service._pricing.get_model(
            db_session,
            payload.model_key,
            app_id=principal.app_id,
            include_inactive=True,
        )
        rule = await db_session.scalar(
            select(MediaPricingRuleModel).where(
                MediaPricingRuleModel.app_id == principal.app_id,
                MediaPricingRuleModel.model_key == payload.model_key,
                MediaPricingRuleModel.billing_mode == payload.billing_mode,
                MediaPricingRuleModel.resolution == norm_res,
                MediaPricingRuleModel.quality == norm_qual,
            )
        )
        if rule is None:
            rule = MediaPricingRuleModel(
                model_key=payload.model_key,
                app_id=principal.app_id,
                billing_mode=payload.billing_mode,
                resolution=norm_res,
                quality=norm_qual,
                credits_per_unit=payload.credits_per_unit,
                extra_rules=dict(payload.extra_rules or {}),
                is_active=payload.is_active,
            )
            db_session.add(rule)
        else:
            rule.credits_per_unit = payload.credits_per_unit
            rule.extra_rules = dict(payload.extra_rules or {})
            rule.is_active = payload.is_active
            rule.updated_at = utcnow()
        await db_session.flush()
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="app_media_pricing.upsert",
            resource_type="media_pricing_rule",
            resource_id=str(rule.id),
            details={"model_key": rule.model_key, "credits_per_unit": int(rule.credits_per_unit)},
            ip_address=request.client.host if request.client else None,
        )
        return _serialize_app_pricing_rule(rule)


@router.patch("/v1/apps/media/pricing/{rule_id}")
async def app_update_pricing_rule(
    rule_id: uuid.UUID,
    payload: UpdatePricingRuleRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> dict[str, Any]:
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        rule = await db_session.scalar(
            select(MediaPricingRuleModel).where(
                MediaPricingRuleModel.id == rule_id,
                MediaPricingRuleModel.app_id == principal.app_id,
            )
        )
        if rule is None:
            raise ResourceNotFoundError("MediaPricingRule", str(rule_id))
        if payload.credits_per_unit is not None:
            rule.credits_per_unit = payload.credits_per_unit
        if payload.extra_rules is not None:
            rule.extra_rules = dict(payload.extra_rules)
        if payload.is_active is not None:
            rule.is_active = payload.is_active
        rule.updated_at = utcnow()
        await db_session.flush()
        return _serialize_app_pricing_rule(rule)


@router.delete("/v1/apps/media/pricing/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
async def app_delete_pricing_rule(
    rule_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> Response:
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        rule = await db_session.scalar(
            select(MediaPricingRuleModel).where(
                MediaPricingRuleModel.id == rule_id,
                MediaPricingRuleModel.app_id == principal.app_id,
            )
        )
        if rule is None:
            raise ResourceNotFoundError("MediaPricingRule", str(rule_id))
        await db_session.delete(rule)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/v1/apps/media/gateways")
async def app_list_gateway_bindings(
    request: Request,
    model_key: Optional[str] = Query(default=None),
    scope: Literal["all", "app", "platform"] = Query(default="all"),
    principal: PrincipalContext = Depends(require_app_client),
) -> list[dict[str, Any]]:
    db_manager = request.app.state.db_manager
    media_service = request.app.state.media_service
    async with db_manager.session(system=True) as sys_sess:
        await media_service.ensure_seeded(sys_sess)
    async with db_manager.session(app_id=principal.app_id) as db_session:
        stmt = select(MediaGatewayBindingModel).order_by(
            MediaGatewayBindingModel.model_key.asc(),
            MediaGatewayBindingModel.app_id.asc().nullslast(),
            MediaGatewayBindingModel.priority.asc(),
        )
        if scope == "app":
            stmt = stmt.where(MediaGatewayBindingModel.app_id == principal.app_id)
        elif scope == "platform":
            stmt = stmt.where(MediaGatewayBindingModel.app_id.is_(None))
        if model_key:
            stmt = stmt.where(MediaGatewayBindingModel.model_key == model_key)
        rows = (await db_session.scalars(stmt)).all()
    app_channel_ids = [f"app_binding:{r.id}" for r in rows if r.app_id == principal.app_id]
    health_map = await media_service.get_channels_health(app_channel_ids)
    return [
        _serialize_app_gateway_binding(
            r,
            health=health_map.get(f"app_binding:{r.id}") if r.app_id == principal.app_id else None,
        )
        for r in rows
    ]


@router.post("/v1/apps/media/gateways")
async def app_upsert_gateway_binding(
    payload: UpsertGatewayBindingRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> dict[str, Any]:
    if payload.gateway_provider not in SUPPORTED_MEDIA_GATEWAY_PROVIDERS:
        raise DomainError(
            f"Unsupported gateway_provider '{payload.gateway_provider}'. "
            f"Supported: {sorted(SUPPORTED_MEDIA_GATEWAY_PROVIDERS)}"
        )
    clean_adapter_cfg = validate_adapter_config(payload.adapter_config)
    settings = request.app.state.settings
    clean_base: Optional[str] = None
    if payload.api_base:
        allow_private = bool(settings.allow_private_mcp_urls or not settings.is_production)
        clean_base = (
            await async_validate_remote_url(payload.api_base, allow_private=allow_private)
        ).rstrip("/")

    db_manager = request.app.state.db_manager
    media_service = request.app.state.media_service
    async with db_manager.session(system=True) as sys_sess:
        await media_service.ensure_seeded(sys_sess)
    async with db_manager.session(app_id=principal.app_id) as db_session:
        await media_service._pricing.get_model(
            db_session,
            payload.model_key,
            app_id=principal.app_id,
            include_inactive=True,
        )
        cred_prov = (
            payload.credential_provider.strip().lower()
            if payload.credential_provider and payload.credential_provider.strip()
            else payload.gateway_provider
        )
        upstream_name = payload.upstream_model_name.strip()
        existing = await db_session.scalar(
            select(MediaGatewayBindingModel).where(
                MediaGatewayBindingModel.app_id == principal.app_id,
                MediaGatewayBindingModel.model_key == payload.model_key,
                MediaGatewayBindingModel.gateway_provider == payload.gateway_provider,
                MediaGatewayBindingModel.upstream_model_name == upstream_name,
                (
                    MediaGatewayBindingModel.api_base == clean_base
                    if clean_base is not None
                    else MediaGatewayBindingModel.api_base.is_(None)
                ),
                (
                    MediaGatewayBindingModel.credential_provider == cred_prov
                    if cred_prov is not None
                    else MediaGatewayBindingModel.credential_provider.is_(None)
                ),
            )
        )
        if existing is None:
            existing = MediaGatewayBindingModel(
                app_id=principal.app_id,
                model_key=payload.model_key,
                gateway_provider=payload.gateway_provider,
                api_base=clean_base,
                upstream_model_name=upstream_name,
                credential_provider=cred_prov,
                priority=payload.priority,
                weight=payload.weight,
                upstream_cost_spec=dict(payload.upstream_cost_spec or {}),
                adapter_config=clean_adapter_cfg,
                is_active=payload.is_active,
            )
            db_session.add(existing)
        else:
            existing.api_base = clean_base
            existing.credential_provider = cred_prov
            existing.priority = payload.priority
            existing.weight = payload.weight
            existing.upstream_cost_spec = dict(payload.upstream_cost_spec or {})
            existing.adapter_config = clean_adapter_cfg
            existing.is_active = payload.is_active
            existing.updated_at = utcnow()
        await db_session.flush()
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="app_media_gateway.upsert",
            resource_type="media_gateway_binding",
            resource_id=str(existing.id),
            details={
                "model_key": existing.model_key,
                "gateway_provider": existing.gateway_provider,
                "credential_provider": existing.credential_provider,
            },
            ip_address=request.client.host if request.client else None,
        )
        binding_id_str = str(existing.id)
    await media_service.reset_gateway_health(channel_id=f"app_binding:{binding_id_str}")
    health_map = await media_service.get_channels_health([f"app_binding:{binding_id_str}"])
    return _serialize_app_gateway_binding(
        existing,
        health=health_map.get(f"app_binding:{binding_id_str}"),
    )


@router.patch("/v1/apps/media/gateways/{binding_id}")
async def app_update_gateway_binding(
    binding_id: uuid.UUID,
    payload: UpdateGatewayBindingRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> dict[str, Any]:
    settings = request.app.state.settings
    clean_base: Optional[str] = None
    if payload.api_base is not None:
        if payload.api_base.strip():
            allow_private = bool(settings.allow_private_mcp_urls or not settings.is_production)
            clean_base = (
                await async_validate_remote_url(payload.api_base, allow_private=allow_private)
            ).rstrip("/")
        else:
            clean_base = None
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        row = await db_session.scalar(
            select(MediaGatewayBindingModel).where(
                MediaGatewayBindingModel.id == binding_id,
                MediaGatewayBindingModel.app_id == principal.app_id,
            )
        )
        if row is None:
            raise ResourceNotFoundError("MediaGatewayBinding", str(binding_id))
        if payload.api_base is not None:
            row.api_base = clean_base
        if payload.upstream_model_name is not None:
            row.upstream_model_name = payload.upstream_model_name.strip()
        if payload.credential_provider is not None:
            row.credential_provider = payload.credential_provider.strip().lower() or None
        if payload.priority is not None:
            row.priority = payload.priority
        if payload.weight is not None:
            row.weight = payload.weight
        if payload.upstream_cost_spec is not None:
            row.upstream_cost_spec = dict(payload.upstream_cost_spec)
        if payload.adapter_config is not None:
            row.adapter_config = validate_adapter_config(payload.adapter_config)
        if payload.is_active is not None:
            row.is_active = payload.is_active
        row.updated_at = utcnow()
        await db_session.flush()
    media_service = request.app.state.media_service
    channel_id = f"app_binding:{binding_id}"
    await media_service.reset_gateway_health(channel_id=channel_id)
    health_map = await media_service.get_channels_health([channel_id])
    return _serialize_app_gateway_binding(row, health=health_map.get(channel_id))


@router.post("/v1/apps/media/gateways/{binding_id}/reset-health")
async def app_reset_gateway_binding_health(
    binding_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> dict[str, Any]:
    """Reset Redis cooldown state for an App-owned private media gateway binding."""
    db_manager = request.app.state.db_manager
    media_service = request.app.state.media_service
    async with db_manager.session(app_id=principal.app_id) as db_session:
        row = await db_session.scalar(
            select(MediaGatewayBindingModel).where(
                MediaGatewayBindingModel.id == binding_id,
                MediaGatewayBindingModel.app_id == principal.app_id,
            )
        )
        if row is None:
            raise ResourceNotFoundError("MediaGatewayBinding", str(binding_id))
    channel_id = f"app_binding:{binding_id}"
    cleared = await media_service.reset_gateway_health(channel_id=channel_id)
    health_map = await media_service.get_channels_health([channel_id])
    return {
        "binding_id": str(binding_id),
        "cleared_count": cleared,
        "health": health_map.get(channel_id),
    }


@router.delete("/v1/apps/media/gateways/{binding_id}", status_code=status.HTTP_204_NO_CONTENT)
async def app_delete_gateway_binding(
    binding_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> Response:
    db_manager = request.app.state.db_manager
    media_service = request.app.state.media_service
    async with db_manager.session(app_id=principal.app_id) as db_session:
        row = await db_session.scalar(
            select(MediaGatewayBindingModel).where(
                MediaGatewayBindingModel.id == binding_id,
                MediaGatewayBindingModel.app_id == principal.app_id,
            )
        )
        if row is None:
            raise ResourceNotFoundError("MediaGatewayBinding", str(binding_id))
        await db_session.delete(row)
    await media_service.reset_gateway_health(channel_id=f"app_binding:{binding_id}")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/v1/apps/media/gateways/probe")
async def app_probe_media_gateway(
    payload: ProbeMediaGatewayRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> dict[str, Any]:
    """Zero-cost probe to auto-detect image/video gateway protocol family and available models."""
    settings = request.app.state.settings
    db_manager = request.app.state.db_manager
    vault = request.app.state.credential_vault

    api_base = (payload.api_base or "").strip().rstrip("/")
    api_key = (payload.api_key or "").strip()
    cred_prov = (payload.credential_provider or "").strip().lower()

    if (not api_base or not api_key) and cred_prov:
        async with db_manager.session(app_id=principal.app_id) as db_session:
            cred_row = await db_session.scalar(
                select(AppCredentialModel)
                .where(
                    AppCredentialModel.app_id == principal.app_id,
                    AppCredentialModel.provider == cred_prov,
                    AppCredentialModel.is_active.is_(True),
                )
                .order_by(AppCredentialModel.priority.asc(), AppCredentialModel.updated_at.desc())
                .limit(1)
            )
            if cred_row is not None:
                if not api_key:
                    api_key = vault.decrypt_secret(cred_row.encrypted_api_key).strip()
                if not api_base and cred_row.api_base:
                    api_base = cred_row.api_base.strip().rstrip("/")

    if not api_base or not api_key:
        raise DomainError(
            "Provide api_base and api_key, or select a configured App BYOK credential_provider"
        )

    allow_private = bool(settings.allow_private_mcp_urls or not settings.is_production)
    return await probe_media_gateway(
        api_base=api_base,
        api_key=api_key,
        modality=payload.modality,
        allow_private=allow_private,
    )


@router.post("/v1/apps/media/gateways/sync-openai-models")
async def app_sync_openai_image_models(
    payload: AppSyncOpenAIModelsRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> dict[str, Any]:
    """Sync image models from the App's own BYOK OpenAI Images gateway into App-private rows."""
    settings = request.app.state.settings
    media_service = request.app.state.media_service
    db_manager = request.app.state.db_manager
    vault = request.app.state.credential_vault
    cred_prov = payload.credential_provider.strip().lower()

    api_base = (payload.api_base or "").strip().rstrip("/")
    api_key = (payload.api_key or "").strip()

    if not api_key or not api_base:
        async with db_manager.session(app_id=principal.app_id) as db_session:
            cred_row = await db_session.scalar(
                select(AppCredentialModel)
                .where(
                    AppCredentialModel.app_id == principal.app_id,
                    AppCredentialModel.provider == cred_prov,
                    AppCredentialModel.is_active.is_(True),
                )
                .order_by(AppCredentialModel.priority.asc(), AppCredentialModel.updated_at.desc())
                .limit(1)
            )
            if cred_row is not None:
                if not api_key:
                    api_key = vault.decrypt_secret(cred_row.encrypted_api_key).strip()
                if not api_base and cred_row.api_base:
                    api_base = cred_row.api_base.strip().rstrip("/")

    if not api_base or not api_key:
        raise DomainError(
            f"No App BYOK api_base/api_key found for credential provider '{cred_prov}'. "
            "Configure it in /v1/credentials or pass api_base and api_key explicitly."
        )

    allow_private = bool(settings.allow_private_mcp_urls or not settings.is_production)
    safe_api_base = (await async_validate_remote_url(api_base, allow_private=allow_private)).rstrip("/")

    models = await media_service._image_gw.list_models(
        api_base=safe_api_base,
        api_key=api_key,
        allow_private=allow_private,
    )
    selected_set = (
        {mid.strip() for mid in payload.model_ids if mid and mid.strip()}
        if payload.model_ids is not None
        else None
    )
    registered: list[str] = []
    if payload.register_missing:
        async with db_manager.session(app_id=principal.app_id) as db_session:
            for m in models:
                mid = str(m.get("id") or "").strip()
                if not mid:
                    continue
                if selected_set is not None and mid not in selected_set:
                    continue
                existing = await db_session.scalar(
                    select(MediaModelSpecModel).where(
                        MediaModelSpecModel.app_id == principal.app_id,
                        MediaModelSpecModel.model_key == mid,
                    )
                )
                if existing is None:
                    await media_service._pricing.upsert_model(
                        db_session,
                        app_id=principal.app_id,
                        model_key=mid,
                        modality="image",
                        display_name=str(m.get("display_name") or mid),
                        capabilities={"max_n": 4, "supports_edit": True},
                    )
                existing_rule = await db_session.scalar(
                    select(MediaPricingRuleModel).where(
                        MediaPricingRuleModel.app_id == principal.app_id,
                        MediaPricingRuleModel.model_key == mid,
                        MediaPricingRuleModel.billing_mode == "per_image",
                        MediaPricingRuleModel.resolution == "*",
                        MediaPricingRuleModel.quality == "*",
                    )
                )
                if existing_rule is None:
                    db_session.add(
                        MediaPricingRuleModel(
                            model_key=mid,
                            app_id=principal.app_id,
                            billing_mode="per_image",
                            resolution="*",
                            quality="*",
                            credits_per_unit=payload.default_credits_per_image,
                            is_active=True,
                        )
                    )
                existing_binding = await db_session.scalar(
                    select(MediaGatewayBindingModel).where(
                        MediaGatewayBindingModel.app_id == principal.app_id,
                        MediaGatewayBindingModel.model_key == mid,
                        MediaGatewayBindingModel.gateway_provider == "openai_images",
                        MediaGatewayBindingModel.upstream_model_name == mid,
                        MediaGatewayBindingModel.api_base == safe_api_base,
                        MediaGatewayBindingModel.credential_provider == cred_prov,
                    )
                )
                if existing_binding is None:
                    db_session.add(
                        MediaGatewayBindingModel(
                            app_id=principal.app_id,
                            model_key=mid,
                            gateway_provider="openai_images",
                            api_base=safe_api_base,
                            upstream_model_name=mid,
                            credential_provider=cred_prov,
                            priority=100,
                            weight=100,
                            is_active=True,
                        )
                    )
                    registered.append(mid)
            await AuditLogRepository(db_session).record_event(
                app_id=principal.app_id,
                actor_user_id=principal.user_id,
                action="app_media_gateway.sync_openai",
                resource_type="media_gateway_binding",
                resource_id=cred_prov,
                details={"registered_count": len(registered)},
                ip_address=request.client.host if request.client else None,
            )
    return {
        "api_base": safe_api_base,
        "credential_provider": cred_prov,
        "discovered_models": [m.get("id") for m in models if m.get("id")],
        "registered_models": registered,
    }


# ---------------------------------------------------------------------------
# App Backend User Credit Management & End-User Self-Service
# ---------------------------------------------------------------------------
@router.post("/v1/apps/users/{user_id}/credits/topup")
async def app_topup_user_credits(
    user_id: uuid.UUID,
    payload: TopupUserCreditsRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> dict[str, Any]:
    db_manager = request.app.state.db_manager
    settings = request.app.state.settings
    media_service = request.app.state.media_service
    async with db_manager.session(app_id=principal.app_id) as db_session:
        wallet, ledger = await media_service._credits.topup_user_credits(
            db_session,
            app_id=principal.app_id,
            user_id=user_id,
            amount_credits=payload.amount_credits,
            settings=settings,
            idempotency_key=payload.idempotency_key,
            description=payload.description,
            reference_id=payload.reference_id,
            deduct_from_app_wallet=payload.deduct_from_app_wallet,
        )
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="user_credits.topup",
            resource_type="user_credit_wallet",
            resource_id=str(wallet.id),
            details={
                "target_user_id": str(user_id),
                "amount_credits": payload.amount_credits,
                "balance_after": int(wallet.balance_credits),
            },
            ip_address=request.client.host if request.client else None,
        )
        return {
            "wallet_id": str(wallet.id),
            "app_id": str(wallet.app_id),
            "user_id": str(wallet.user_id),
            "balance_credits": int(wallet.balance_credits),
            "ledger_entry_id": str(ledger.id),
            "updated_at": wallet.updated_at.isoformat(),
        }


@router.get("/v1/apps/users/{user_id}/credits")
async def app_get_user_credits(
    user_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> dict[str, Any]:
    db_manager = request.app.state.db_manager
    settings = request.app.state.settings
    media_service = request.app.state.media_service
    async with db_manager.session(app_id=principal.app_id) as db_session:
        wallet = await media_service._credits.get_or_create_wallet(
            db_session,
            app_id=principal.app_id,
            user_id=user_id,
            settings=settings,
        )
        return {
            "wallet_id": str(wallet.id),
            "app_id": str(wallet.app_id),
            "user_id": str(wallet.user_id),
            "balance_credits": int(wallet.balance_credits),
            "enforce_balance": wallet.enforce_balance,
            "updated_at": wallet.updated_at.isoformat(),
        }


@router.get("/v1/apps/users/{user_id}/credits/ledger")
async def app_get_user_credits_ledger(
    user_id: uuid.UUID,
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    principal: PrincipalContext = Depends(require_app_client),
) -> list[dict[str, Any]]:
    db_manager = request.app.state.db_manager
    media_service = request.app.state.media_service
    async with db_manager.session(app_id=principal.app_id) as db_session:
        rows = await media_service._credits.list_ledger(
            db_session,
            app_id=principal.app_id,
            user_id=user_id,
            limit=limit,
        )
        return [
            {
                "id": str(r.id),
                "entry_type": r.entry_type,
                "amount_credits": int(r.amount_credits),
                "balance_after_credits": int(r.balance_after_credits),
                "reference_type": r.reference_type,
                "reference_id": r.reference_id,
                "model_key": r.model_key,
                "gateway_provider": r.gateway_provider,
                "specs_json": dict(r.specs_json or {}),
                "description": r.description,
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ]


@router.get("/v1/users/me/credits")
async def get_my_credits(
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> dict[str, Any]:
    db_manager = request.app.state.db_manager
    settings = request.app.state.settings
    media_service = request.app.state.media_service
    async with db_manager.session(app_id=principal.app_id) as db_session:
        wallet = await media_service._credits.get_or_create_wallet(
            db_session,
            app_id=principal.app_id,
            user_id=principal.user_id,
            settings=settings,
        )
        return {
            "wallet_id": str(wallet.id),
            "app_id": str(wallet.app_id),
            "user_id": str(wallet.user_id),
            "balance_credits": int(wallet.balance_credits),
            "enforce_balance": wallet.enforce_balance,
            "updated_at": wallet.updated_at.isoformat(),
        }


@router.get("/v1/users/me/credits/ledger")
async def get_my_credits_ledger(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    principal: PrincipalContext = Depends(get_current_principal),
) -> list[dict[str, Any]]:
    db_manager = request.app.state.db_manager
    media_service = request.app.state.media_service
    async with db_manager.session(app_id=principal.app_id) as db_session:
        rows = await media_service._credits.list_ledger(
            db_session,
            app_id=principal.app_id,
            user_id=principal.user_id,
            limit=limit,
        )
        return [
            {
                "id": str(r.id),
                "entry_type": r.entry_type,
                "amount_credits": int(r.amount_credits),
                "balance_after_credits": int(r.balance_after_credits),
                "reference_type": r.reference_type,
                "reference_id": r.reference_id,
                "model_key": r.model_key,
                "gateway_provider": r.gateway_provider,
                "specs_json": dict(r.specs_json or {}),
                "description": r.description,
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ]


# ---------------------------------------------------------------------------
# Lightweight REST Media Endpoints (Called Directly by A2UI Card Buttons)
# ---------------------------------------------------------------------------
@router.get("/v1/media/models")
async def list_media_models(
    request: Request,
    modality: Optional[Literal["image", "video"]] = Query(default=None),
    principal: PrincipalContext = Depends(get_current_principal),
) -> list[dict[str, Any]]:
    db_manager = request.app.state.db_manager
    media_service = request.app.state.media_service
    async with db_manager.session(system=True) as db_session:
        await media_service.ensure_seeded(db_session)
        return await media_service._pricing.list_catalog_with_pricing(
            db_session,
            app_id=principal.app_id,
            modality=modality,
        )


@router.post("/v1/media/images/generate")
async def rest_generate_images(
    payload: RestGenerateImageRequest,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> dict[str, Any]:
    media_service = request.app.state.media_service
    return await media_service.generate_images(
        app_id=principal.app_id,
        user_id=principal.user_id,
        prompt=payload.prompt,
        model=payload.model,
        size=payload.size,
        quality=payload.quality,
        n=payload.n,
        reference_artifact_filenames=payload.reference_artifact_filenames,
        conversation_id=payload.conversation_id,
    )


@router.post("/v1/media/videos/generate", status_code=status.HTTP_202_ACCEPTED)
async def rest_generate_video(
    payload: RestGenerateVideoRequest,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> dict[str, Any]:
    media_service = request.app.state.media_service
    return await media_service.submit_video_task(
        app_id=principal.app_id,
        user_id=principal.user_id,
        prompt=payload.prompt,
        model=payload.model,
        duration=payload.duration,
        resolution=payload.resolution,
        aspect_ratio=payload.aspect_ratio,
        first_frame_url=payload.first_frame_url,
        last_frame_url=payload.last_frame_url,
        first_frame_artifact=payload.first_frame_artifact,
        first_frame_version=payload.first_frame_version,
        last_frame_artifact=payload.last_frame_artifact,
        last_frame_version=payload.last_frame_version,
        conversation_id=payload.conversation_id,
    )


def _serialize_task_response(media_service: Any, task: MediaGenerationTaskModel) -> dict[str, Any]:
    a2ui_ops = media_service.build_task_a2ui_card(task)
    media_url: Optional[str] = None
    if task.status == "completed" and task.artifact_filename:
        specs = dict(task.request_specs or {})
        scope = dict(specs.get("adk_scope") or {})
        adk_app = str(
            scope.get("adk_app_name")
            or format_adk_app_name(task.app_id, task.agent_id or uuid.UUID(int=0))
        )
        adk_user = str(
            scope.get("adk_user_id") or format_adk_user_id(task.app_id, task.user_id)
        )
        adk_sess = str(scope.get("adk_session_id") or f"media_user_{task.user_id.hex[:12]}")
        media_url = media_service.build_signed_media_url(
            app_id=task.app_id,
            user_id=task.user_id,
            adk_app_name=adk_app,
            adk_user_id=adk_user,
            adk_session_id=adk_sess,
            filename=task.artifact_filename,
            version=int(task.artifact_version or 0),
        )
    return {
        "task_id": str(task.id),
        "upstream_task_id": task.upstream_task_id,
        "modality": task.modality,
        "model_key": task.model_key,
        "gateway_provider": task.gateway_provider,
        "status": task.status,
        "progress": int(task.progress or 0),
        "reserved_credits": int(task.reserved_credits),
        "charged_credits": int(task.charged_credits),
        "filename": task.artifact_filename,
        "version": task.artifact_version,
        "media_url": media_url,
        "error_code": task.error_code,
        "error_message": task.error_message,
        "a2ui_operations": a2ui_ops,
        "created_at": task.created_at.isoformat(),
        "completed_at": task.completed_at.isoformat() if task.completed_at else None,
    }


@router.get("/v1/media/tasks/{task_id}")
async def get_media_task_status(
    task_id: uuid.UUID,
    request: Request,
    sync: bool = Query(default=True),
    principal: PrincipalContext = Depends(get_current_principal),
) -> dict[str, Any]:
    db_manager = request.app.state.db_manager
    media_service = request.app.state.media_service
    async with db_manager.session(app_id=principal.app_id) as db_session:
        task = await db_session.scalar(
            select(MediaGenerationTaskModel).where(
                MediaGenerationTaskModel.id == task_id,
                MediaGenerationTaskModel.app_id == principal.app_id,
                MediaGenerationTaskModel.user_id == principal.user_id,
            )
        )
        if task is None:
            raise ResourceNotFoundError("MediaGenerationTask", str(task_id))
        is_active = task.modality == "video" and task.status in ("submitted", "processing")

    if sync and is_active:
        task = await media_service.sync_and_finalize_video_task(
            task_id=task_id,
            app_id=principal.app_id,
        )
    return _serialize_task_response(media_service, task)


@router.post("/v1/media/tasks/{task_id}/cancel")
async def cancel_media_task(
    task_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> dict[str, Any]:
    db_manager = request.app.state.db_manager
    media_service = request.app.state.media_service
    async with db_manager.session(app_id=principal.app_id) as db_session:
        task = await db_session.scalar(
            select(MediaGenerationTaskModel).where(
                MediaGenerationTaskModel.id == task_id,
                MediaGenerationTaskModel.app_id == principal.app_id,
                MediaGenerationTaskModel.user_id == principal.user_id,
            )
        )
        if task is None:
            raise ResourceNotFoundError("MediaGenerationTask", str(task_id))

    updated = await media_service.cancel_video_task(
        app_id=principal.app_id,
        user_id=principal.user_id,
        task_id=task_id,
    )
    return _serialize_task_response(media_service, updated)


# ---------------------------------------------------------------------------
# Signed Media Streaming Endpoint (HTTP 206 Range Support for <img> / <video>)
# ---------------------------------------------------------------------------
@router.get("/v1/media/artifacts/{signed_token}")
async def stream_signed_media_artifact(
    signed_token: str,
    request: Request,
    download: int = Query(default=0),
    range_header: Optional[str] = Header(default=None, alias="Range"),
) -> Response:
    media_service = request.app.state.media_service
    artifact_service = request.app.state.artifact_service
    claims = media_service.verify_media_token(signed_token)

    filename = str(claims["filename"])
    version = int(claims["version"])
    part = await artifact_service.load_artifact(
        app_name=str(claims["adk_app_name"]),
        user_id=str(claims["adk_user_id"]),
        session_id=str(claims["adk_session_id"]),
        filename=filename,
        version=version,
    )
    if part is None or part.inline_data is None or part.inline_data.data is None:
        raise ResourceNotFoundError("Artifact", filename)

    data = bytes(part.inline_data.data)
    total_len = len(data)
    mime_type = part.inline_data.mime_type or "application/octet-stream"
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, max-age=300",
    }
    if download:
        headers["Content-Disposition"] = f'attachment; filename="{filename}"'

    if range_header:
        match = _RANGE_RE.match(range_header.strip())
        if match:
            start_s, end_s = match.groups()
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else (total_len - 1)
            if start >= total_len or end < start:
                return Response(
                    status_code=status.HTTP_416_RANGE_NOT_SATISFIABLE,
                    headers={"Content-Range": f"bytes */{total_len}"},
                )
            end = min(end, total_len - 1)
            chunk = data[start : end + 1]
            headers["Content-Range"] = f"bytes {start}-{end}/{total_len}"
            headers["Content-Length"] = str(len(chunk))
            return Response(
                content=chunk,
                status_code=status.HTTP_206_PARTIAL_CONTENT,
                media_type=mime_type,
                headers=headers,
            )

    headers["Content-Length"] = str(total_len)
    return Response(
        content=data,
        status_code=status.HTTP_200_OK,
        media_type=mime_type,
        headers=headers,
    )


# ---------------------------------------------------------------------------
# APIMart Webhook Callback Receiver
# ---------------------------------------------------------------------------
@router.post("/v1/webhooks/media/apimart/callback")
async def receive_apimart_webhook(
    request: Request,
    x_webhook_signature: Optional[str] = Header(default=None, alias="X-Webhook-Signature"),
) -> dict[str, Any]:
    settings = request.app.state.settings
    db_manager = request.app.state.db_manager
    media_service = request.app.state.media_service

    raw_body = await request.body()
    if settings.apimart_webhook_secrets:
        if not ApimartVideoGateway.verify_webhook_signature(
            raw_body, x_webhook_signature, settings.apimart_webhook_secrets
        ):
            raise AuthenticationError("Invalid APIMart X-Webhook-Signature")
    elif settings.is_production:
        raise PermissionDeniedError(
            "APIMart webhook signature secret must be configured in production"
        )

    payload = await request.json()
    parsed = ApimartVideoGateway.parse_task_payload(payload)
    if not parsed.upstream_task_id:
        raise DomainError("Webhook payload missing task id")

    async with db_manager.session(system=True) as db_session:
        task = await db_session.scalar(
            select(MediaGenerationTaskModel).where(
                MediaGenerationTaskModel.upstream_task_id == parsed.upstream_task_id
            )
        )
    if task is None:
        return {"ok": True, "ignored": True}

    await media_service.sync_and_finalize_video_task(
        task_id=task.id,
        parsed_result=parsed,
    )
    return {"ok": True, "task_id": str(task.id), "status": parsed.status}
