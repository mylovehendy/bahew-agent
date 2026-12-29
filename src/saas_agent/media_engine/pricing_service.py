"""Model-centric media catalog, capability validation, and multi-gateway routing."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError, ResourceNotFoundError
from saas_agent.domain.models import (
    MediaGatewayBindingModel,
    MediaModelSpecModel,
    MediaPricingRuleModel,
    utcnow,
)

SUPPORTED_MEDIA_GATEWAY_PROVIDERS: frozenset[str] = frozenset(
    {"openai_images", "openai_async_videos", "openai_videos", "apimart_video"}
)


def normalize_media_gateway_provider(provider: str) -> str:
    """Map legacy vendor-named media providers onto canonical protocol family names."""
    cleaned = (provider or "").strip().lower()
    if cleaned == "apimart_video":
        return "openai_async_videos"
    return cleaned

_DEFAULT_IMAGE_MODELS: tuple[dict[str, Any], ...] = (
    {
        "model_key": "gpt-image-2",
        "display_name": "GPT Image 2",
        "description": "OpenAI GPT Image 2 general-purpose image generation and editing.",
        "sort_order": 10,
        "credits_per_image": 10,
    },
    {
        "model_key": "gpt-image-2.5",
        "display_name": "GPT Image 2.5",
        "description": "High-detail GPT Image 2.5 generation and editing.",
        "sort_order": 20,
        "credits_per_image": 10,
    },
    {
        "model_key": "gpt-image-2.5-flare",
        "display_name": "GPT Image 2.5 Flare",
        "description": "GPT Image 2.5 Flare style variant.",
        "sort_order": 30,
        "credits_per_image": 10,
    },
    {
        "model_key": "gpt-image-2.5-sunburst",
        "display_name": "GPT Image 2.5 Sunburst",
        "description": "GPT Image 2.5 Sunburst style variant.",
        "sort_order": 40,
        "credits_per_image": 10,
    },
    {
        "model_key": "gpt-image-2.6",
        "display_name": "GPT Image 2.6",
        "description": "Latest GPT Image 2.6 generation model.",
        "sort_order": 50,
        "credits_per_image": 10,
    },
)


@dataclass(frozen=True)
class PricingQuote:
    """Resolved immutable pricing calculation for a media generation request."""

    rule_id: uuid.UUID
    model_key: str
    modality: str
    billing_mode: str
    resolution: str
    quality: str
    unit_credits: int
    units: int
    total_credits: int

    def to_snapshot(self) -> dict[str, Any]:
        return {
            "rule_id": str(self.rule_id),
            "model_key": self.model_key,
            "modality": self.modality,
            "billing_mode": self.billing_mode,
            "resolution": self.resolution,
            "quality": self.quality,
            "unit_credits": self.unit_credits,
            "units": self.units,
            "total_credits": self.total_credits,
        }


def normalize_spec_dim(value: Optional[str]) -> str:
    """Normalize resolution/quality pricing lookup keys."""
    if value is None:
        return "*"
    cleaned = str(value).strip()
    if not cleaned:
        return "*"
    upper = cleaned.upper()
    if upper in ("480", "480P"):
        return "480P"
    if upper in ("768", "768P"):
        return "768P"
    if upper in ("1080", "1080P"):
        return "1080P"
    if upper in ("1K", "2K", "4K"):
        return upper
    return cleaned.lower()


async def ensure_default_media_catalog(
    db_session: AsyncSession,
    settings: Settings,
) -> None:
    """Seed canonical image/video logical models, default pricing rules, and gateway bindings idempotently."""
    existing_models = {
        m.model_key: m
        for m in (
            await db_session.scalars(
                select(MediaModelSpecModel).where(MediaModelSpecModel.app_id.is_(None))
            )
        ).all()
    }
    existing_global_rules = {
        (r.model_key, r.billing_mode, r.resolution, r.quality): r
        for r in (
            await db_session.scalars(
                select(MediaPricingRuleModel).where(MediaPricingRuleModel.app_id.is_(None))
            )
        ).all()
    }
    existing_bindings = {
        (b.model_key, b.gateway_provider, b.upstream_model_name): b
        for b in (
            await db_session.scalars(
                select(MediaGatewayBindingModel).where(
                    MediaGatewayBindingModel.app_id.is_(None)
                )
            )
        ).all()
    }

    image_api_base = (settings.image_gateway_base_url or "").strip().rstrip("/") or None
    for item in _DEFAULT_IMAGE_MODELS:
        mk = item["model_key"]
        if mk not in existing_models:
            db_session.add(
                MediaModelSpecModel(
                    app_id=None,
                    model_key=mk,
                    modality="image",
                    display_name=item["display_name"],
                    description=item["description"],
                    capabilities={
                        "supported_sizes": ["1024x1024", "1024x1536", "1536x1024", "auto"],
                        "supported_qualities": ["low", "medium", "high", "auto"],
                        "max_n": 4,
                        "supports_edit": True,
                    },
                    is_active=True,
                    sort_order=item["sort_order"],
                )
            )
        await db_session.flush()
        rule_key = (mk, "per_image", "*", "*")
        if rule_key not in existing_global_rules:
            db_session.add(
                MediaPricingRuleModel(
                    model_key=mk,
                    app_id=None,
                    billing_mode="per_image",
                    resolution="*",
                    quality="*",
                    credits_per_unit=int(item["credits_per_image"]),
                    is_active=True,
                )
            )
        bind_key = (mk, "openai_images", mk)
        if bind_key not in existing_bindings:
            db_session.add(
                MediaGatewayBindingModel(
                    app_id=None,
                    model_key=mk,
                    gateway_provider="openai_images",
                    api_base=image_api_base,
                    upstream_model_name=mk,
                    credential_provider="openai_images",
                    priority=100,
                    weight=100,
                    upstream_cost_spec={"billing": "per_image"},
                    is_active=True,
                )
            )

    video_mk = "MiniMax-H3-Lite"
    if video_mk not in existing_models:
        db_session.add(
            MediaModelSpecModel(
                app_id=None,
                model_key=video_mk,
                modality="video",
                display_name="MiniMax-H3-Lite",
                description="APIMart MiniMax-H3-Lite async video generation (480P / 768P, 4-15s).",
                capabilities={
                    "resolutions": ["480P", "768P"],
                    "default_resolution": "768P",
                    "min_duration": 4,
                    "max_duration": 15,
                    "default_duration": 5,
                    "aspect_ratios": ["21:9", "16:9", "4:3", "1:1", "3:4", "9:16"],
                    "supports_first_frame": True,
                    "supports_last_frame": True,
                    "supports_multimodal_ref": True,
                },
                is_active=True,
                sort_order=10,
            )
        )
    await db_session.flush()
    for res_key, credits_sec in (("480P", 5), ("768P", 10)):
        r_key = (video_mk, "per_second", res_key, "*")
        if r_key not in existing_global_rules:
            db_session.add(
                MediaPricingRuleModel(
                    model_key=video_mk,
                    app_id=None,
                    billing_mode="per_second",
                    resolution=res_key,
                    quality="*",
                    credits_per_unit=credits_sec,
                    is_active=True,
                )
            )
    video_api_base = (settings.video_gateway_base_url or "").strip().rstrip("/") or None
    v_bind_key = (video_mk, "apimart_video", video_mk)
    if v_bind_key not in existing_bindings:
        db_session.add(
            MediaGatewayBindingModel(
                app_id=None,
                model_key=video_mk,
                gateway_provider="apimart_video",
                api_base=video_api_base,
                upstream_model_name=video_mk,
                credential_provider="apimart_video",
                priority=100,
                weight=100,
                upstream_cost_spec={"billing": "per_second", "resolutions": ["480P", "768P"]},
                is_active=True,
            )
        )
    await db_session.flush()


class MediaPricingService:
    """Resolves canonical media models, deterministic pricing quotes, and gateway channels."""

    async def get_model(
        self,
        db_session: AsyncSession,
        model_key: str,
        *,
        app_id: Optional[uuid.UUID] = None,
        expected_modality: Optional[str] = None,
        include_inactive: bool = False,
    ) -> MediaModelSpecModel:
        if app_id is not None:
            rows = (
                await db_session.scalars(
                    select(MediaModelSpecModel).where(
                        MediaModelSpecModel.model_key == model_key,
                        (MediaModelSpecModel.app_id == app_id)
                        | MediaModelSpecModel.app_id.is_(None),
                    )
                )
            ).all()
            model = next((r for r in rows if r.app_id == app_id), None) or next(
                (r for r in rows if r.app_id is None), None
            )
        else:
            model = await db_session.scalar(
                select(MediaModelSpecModel).where(
                    MediaModelSpecModel.model_key == model_key,
                    MediaModelSpecModel.app_id.is_(None),
                )
            )
        if model is None:
            raise ResourceNotFoundError("MediaModel", model_key)
        if not include_inactive and not model.is_active:
            raise DomainError(f"Media model '{model_key}' is currently disabled")
        if expected_modality and model.modality != expected_modality:
            raise DomainError(
                f"Media model '{model_key}' has modality '{model.modality}', expected '{expected_modality}'"
            )
        return model

    async def quote_price(
        self,
        db_session: AsyncSession,
        *,
        app_id: uuid.UUID,
        model_key: str,
        modality: str,
        resolution: Optional[str] = None,
        quality: Optional[str] = None,
        count: int = 1,
        duration_seconds: int = 5,
    ) -> PricingQuote:
        model = await self.get_model(
            db_session,
            model_key,
            app_id=app_id,
            expected_modality=modality,
        )
        norm_res = normalize_spec_dim(resolution)
        norm_qual = normalize_spec_dim(quality)

        if modality == "image":
            max_n = int((model.capabilities or {}).get("max_n") or 4)
            if count < 1 or count > max_n:
                raise DomainError(f"Image count 'n' must be between 1 and {max_n} for '{model_key}'")
        elif modality == "video":
            caps = model.capabilities or {}
            supported_res = [str(r).upper() for r in (caps.get("resolutions") or [])]
            if supported_res and norm_res != "*" and norm_res.upper() not in supported_res:
                raise DomainError(
                    f"Model '{model_key}' only supports resolutions {list(caps.get('resolutions') or [])}, got '{resolution}'"
                )
            allowed_durations = caps.get("durations")
            if isinstance(allowed_durations, list) and allowed_durations:
                valid_durs = [int(d) for d in allowed_durations]
                if int(duration_seconds) not in valid_durs:
                    raise DomainError(
                        f"Model '{model_key}' duration must be one of {valid_durs} seconds"
                    )
            else:
                min_dur = int(caps.get("min_duration") or 1)
                max_dur = int(caps.get("max_duration") or 60)
                if duration_seconds < min_dur or duration_seconds > max_dur:
                    raise DomainError(
                        f"Model '{model_key}' duration must be between {min_dur} and {max_dur} seconds"
                    )

        rules = (
            await db_session.scalars(
                select(MediaPricingRuleModel).where(
                    MediaPricingRuleModel.model_key == model_key,
                    MediaPricingRuleModel.is_active.is_(True),
                    MediaPricingRuleModel.app_id.in_([app_id])
                    | MediaPricingRuleModel.app_id.is_(None),
                )
            )
        ).all()

        by_key: dict[tuple[Optional[uuid.UUID], str, str], MediaPricingRuleModel] = {
            (r.app_id, normalize_spec_dim(r.resolution), normalize_spec_dim(r.quality)): r
            for r in rules
        }

        candidates: list[tuple[Optional[uuid.UUID], str, str]] = [
            (app_id, norm_res, norm_qual),
            (app_id, norm_res, "*"),
            (app_id, "*", norm_qual),
            (app_id, "*", "*"),
            (None, norm_res, norm_qual),
            (None, norm_res, "*"),
            (None, "*", norm_qual),
            (None, "*", "*"),
        ]
        matched: Optional[MediaPricingRuleModel] = None
        for key in candidates:
            if key in by_key:
                matched = by_key[key]
                break

        if matched is None:
            raise DomainError(
                f"No active credit pricing rule configured for model '{model_key}' "
                f"(resolution={norm_res}, quality={norm_qual})"
            )

        unit_credits = int(matched.credits_per_unit)
        if unit_credits <= 0:
            raise DomainError(
                f"Invalid pricing rule '{matched.id}' with non-positive credits_per_unit={unit_credits}"
            )

        if matched.billing_mode == "per_image":
            units = int(count)
        elif matched.billing_mode == "per_second":
            units = int(duration_seconds)
        elif matched.billing_mode == "fixed":
            units = 1
        else:
            raise DomainError(f"Unsupported billing_mode '{matched.billing_mode}'")

        total_credits = unit_credits * units
        return PricingQuote(
            rule_id=matched.id,
            model_key=model_key,
            modality=modality,
            billing_mode=matched.billing_mode,
            resolution=matched.resolution,
            quality=matched.quality,
            unit_credits=unit_credits,
            units=units,
            total_credits=total_credits,
        )

    async def resolve_gateway_bindings(
        self,
        db_session: AsyncSession,
        *,
        model_key: str,
        app_id: Optional[uuid.UUID] = None,
    ) -> list[MediaGatewayBindingModel]:
        if app_id is not None:
            app_bindings = (
                await db_session.scalars(
                    select(MediaGatewayBindingModel)
                    .where(
                        MediaGatewayBindingModel.app_id == app_id,
                        MediaGatewayBindingModel.model_key == model_key,
                        MediaGatewayBindingModel.is_active.is_(True),
                    )
                    .order_by(
                        MediaGatewayBindingModel.priority.asc(),
                        MediaGatewayBindingModel.created_at.asc(),
                    )
                )
            ).all()
            if app_bindings:
                # Never silently fall back to platform channels when an App defines private bindings
                return list(app_bindings)

        bindings = (
            await db_session.scalars(
                select(MediaGatewayBindingModel)
                .where(
                    MediaGatewayBindingModel.app_id.is_(None),
                    MediaGatewayBindingModel.model_key == model_key,
                    MediaGatewayBindingModel.is_active.is_(True),
                )
                .order_by(
                    MediaGatewayBindingModel.priority.asc(),
                    MediaGatewayBindingModel.created_at.asc(),
                )
            )
        ).all()
        if not bindings:
            raise DomainError(f"No active gateway bindings configured for media model '{model_key}'")
        return list(bindings)

    async def list_catalog_with_pricing(
        self,
        db_session: AsyncSession,
        *,
        app_id: uuid.UUID,
        modality: Optional[str] = None,
        include_inactive: bool = False,
    ) -> list[dict[str, Any]]:
        stmt = (
            select(MediaModelSpecModel)
            .where(
                (MediaModelSpecModel.app_id == app_id)
                | MediaModelSpecModel.app_id.is_(None)
            )
            .order_by(
                MediaModelSpecModel.sort_order.asc(), MediaModelSpecModel.model_key.asc()
            )
        )
        if modality:
            stmt = stmt.where(MediaModelSpecModel.modality == modality)
        raw_models = (await db_session.scalars(stmt)).all()
        if not raw_models:
            return []

        # Merge by model_key: App-private spec overrides platform global spec
        effective_by_key: dict[str, MediaModelSpecModel] = {}
        for m in raw_models:
            existing = effective_by_key.get(m.model_key)
            if existing is None or (existing.app_id is None and m.app_id == app_id):
                effective_by_key[m.model_key] = m

        models = sorted(
            (m for m in effective_by_key.values() if include_inactive or m.is_active),
            key=lambda x: (x.sort_order, x.model_key),
        )
        if not models:
            return []

        model_keys = [m.model_key for m in models]
        rules = (
            await db_session.scalars(
                select(MediaPricingRuleModel).where(
                    MediaPricingRuleModel.model_key.in_(model_keys),
                    MediaPricingRuleModel.is_active.is_(True),
                    (MediaPricingRuleModel.app_id == app_id)
                    | MediaPricingRuleModel.app_id.is_(None),
                )
            )
        ).all()
        raw_bindings = (
            await db_session.scalars(
                select(MediaGatewayBindingModel)
                .where(
                    MediaGatewayBindingModel.model_key.in_(model_keys),
                    MediaGatewayBindingModel.is_active.is_(True),
                    (MediaGatewayBindingModel.app_id == app_id)
                    | MediaGatewayBindingModel.app_id.is_(None),
                )
                .order_by(MediaGatewayBindingModel.priority.asc())
            )
        ).all()

        rules_by_model: dict[str, list[dict[str, Any]]] = {}
        for r in rules:
            rules_by_model.setdefault(r.model_key, []).append(
                {
                    "id": str(r.id),
                    "app_id": str(r.app_id) if r.app_id else None,
                    "billing_mode": r.billing_mode,
                    "resolution": r.resolution,
                    "quality": r.quality,
                    "credits_per_unit": int(r.credits_per_unit),
                }
            )
        app_bindings_by_model: dict[str, list[dict[str, Any]]] = {}
        global_bindings_by_model: dict[str, list[dict[str, Any]]] = {}
        for b in raw_bindings:
            item = {
                "id": str(b.id),
                "app_id": str(b.app_id) if b.app_id else None,
                "scope": "app" if b.app_id else "platform",
                "gateway_provider": b.gateway_provider,
                "upstream_model_name": b.upstream_model_name,
                "priority": b.priority,
            }
            if b.app_id == app_id:
                app_bindings_by_model.setdefault(b.model_key, []).append(item)
            else:
                global_bindings_by_model.setdefault(b.model_key, []).append(item)

        out: list[dict[str, Any]] = []
        for m in models:
            out.append(
                {
                    "app_id": str(m.app_id) if m.app_id else None,
                    "scope": "app" if m.app_id else "platform",
                    "model_key": m.model_key,
                    "modality": m.modality,
                    "display_name": m.display_name,
                    "description": m.description,
                    "capabilities": dict(m.capabilities or {}),
                    "is_active": m.is_active,
                    "pricing_rules": rules_by_model.get(m.model_key, []),
                    "gateway_bindings": app_bindings_by_model.get(
                        m.model_key, global_bindings_by_model.get(m.model_key, [])
                    ),
                }
            )
        return out

    async def upsert_model(
        self,
        db_session: AsyncSession,
        *,
        model_key: str,
        modality: str,
        display_name: str,
        app_id: Optional[uuid.UUID] = None,
        description: Optional[str] = None,
        capabilities: Optional[dict[str, Any]] = None,
        is_active: bool = True,
        sort_order: int = 100,
    ) -> MediaModelSpecModel:
        existing = await db_session.scalar(
            select(MediaModelSpecModel).where(
                MediaModelSpecModel.model_key == model_key,
                (
                    MediaModelSpecModel.app_id == app_id
                    if app_id is not None
                    else MediaModelSpecModel.app_id.is_(None)
                ),
            )
        )
        if existing is None:
            existing = MediaModelSpecModel(
                app_id=app_id,
                model_key=model_key,
                modality=modality,
                display_name=display_name,
                description=description,
                capabilities=dict(capabilities or {}),
                is_active=is_active,
                sort_order=sort_order,
            )
            db_session.add(existing)
        else:
            existing.modality = modality
            existing.display_name = display_name
            if description is not None:
                existing.description = description
            if capabilities is not None:
                existing.capabilities = dict(capabilities)
            existing.is_active = is_active
            existing.sort_order = sort_order
            existing.updated_at = utcnow()
        await db_session.flush()
        return existing
