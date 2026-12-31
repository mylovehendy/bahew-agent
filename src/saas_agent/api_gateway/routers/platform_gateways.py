"""Superadmin management API for built-in platform model, media, embedding, speech & sandbox gateways."""

from __future__ import annotations

import time
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, Request
import httpx
from pydantic import BaseModel, Field

from saas_agent.agent_runtime.mcp_skills import async_validate_remote_url
from saas_agent.agent_runtime.model_router import normalize_api_base
from saas_agent.api_gateway.auth import (
    PlatformPrincipalContext,
    authorize_platform_superadmin,
)
from saas_agent.api_gateway.routers.credentials import (
    _extract_discovered_models,
    _format_probe_exception,
    _format_probe_http_error,
)
from saas_agent.domain.exceptions import DomainError, ResourceNotFoundError
from saas_agent.infra.platform_gateway_config import PlatformGatewayConfigService

router = APIRouter(prefix="/v1/platform/admin/gateways", tags=["platform gateways"])

ProbeTarget = Literal[
    "openai",
    "gemini",
    "anthropic",
    "deepseek",
    "image_gateway",
    "video_gateway",
    "embedding",
    "dashscope",
    "elevenlabs",
    "e2b",
    "alipay",
    "wechat_pay",
    "stripe",
]


class GatewayCategoryInfo(BaseModel):
    key: str
    label: str
    description: str


class GatewaySettingItemResponse(BaseModel):
    key: str
    category: str
    value_type: str
    is_secret: bool
    label: str
    description: str
    required: bool = False
    value: Any = None
    is_configured: bool
    masked_value: Optional[str] = None
    secret_count: Optional[int] = None
    source: Literal["database", "default"]
    updated_at: Optional[str] = None
    allowed_values: Optional[list[str]] = None
    min_value: Optional[float] = None
    max_value: Optional[float] = None


class PlatformGatewaySettingsResponse(BaseModel):
    version: int
    categories: list[GatewayCategoryInfo]
    items: list[GatewaySettingItemResponse]
    synced_media_bindings: Optional[int] = None


class UpdatePlatformGatewaysRequest(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)
    reset_keys: list[str] = Field(default_factory=list)
    sync_global_media_bindings: bool = True


class ProbePlatformGatewayRequest(BaseModel):
    target: ProbeTarget
    fallback_id: Optional[str] = None
    api_base: Optional[str] = None
    api_key: Optional[str] = None
    embedding_provider: Optional[str] = None
    timeout_seconds: float = Field(default=6.0, ge=1.0, le=20.0)


class MediaGatewayHealthItem(BaseModel):
    channel_id: str
    modality: Literal["image", "video"]
    name: str
    source: Literal["platform_primary", "platform_fallback"]
    fallback_id: Optional[str] = None
    enabled: bool = True
    status: Literal["healthy", "cooldown"]
    cooldown_remaining_seconds: int = 0
    fail_count: int = 0
    failed_at: Optional[str] = None
    last_error: Optional[str] = None


class MediaGatewayHealthResponse(BaseModel):
    cooldown_seconds: int
    items: list[MediaGatewayHealthItem] = Field(default_factory=list)
    cleared_count: Optional[int] = None


class ResetMediaGatewayHealthRequest(BaseModel):
    channel_id: Optional[str] = None


class LlmGatewayHealthItem(BaseModel):
    channel_id: str
    family: Literal["openai", "gemini", "anthropic", "deepseek"]
    name: str
    source: Literal["platform_primary", "platform_fallback"]
    fallback_id: Optional[str] = None
    enabled: bool = True
    status: Literal["healthy", "cooldown"]
    cooldown_remaining_seconds: int = 0
    fail_count: int = 0
    failed_at: Optional[str] = None
    last_error: Optional[str] = None


class LlmGatewayHealthResponse(BaseModel):
    cooldown_seconds: int
    items: list[LlmGatewayHealthItem] = Field(default_factory=list)
    cleared_count: Optional[int] = None


class ResetLlmGatewayHealthRequest(BaseModel):
    channel_id: Optional[str] = None


class ProbePlatformGatewayResponse(BaseModel):
    ok: bool
    target: str
    api_base: Optional[str] = None
    probe_url: str
    status_code: Optional[int] = None
    latency_ms: int
    discovered_models: list[str] = Field(default_factory=list)
    error_type: Optional[str] = None
    error: Optional[str] = None


def _get_service(request: Request) -> PlatformGatewayConfigService:
    svc = getattr(request.app.state, "platform_gateway_config", None)
    if svc is None:
        raise DomainError("Platform gateway configuration service is not initialized")
    return svc


def _find_fallback_entry(settings: Any, field_name: str, fallback_id: str) -> Optional[dict[str, Any]]:
    target_id = fallback_id.strip()
    for entry in getattr(settings, field_name, None) or []:
        if isinstance(entry, dict) and str(entry.get("id") or "").strip() == target_id:
            return entry
    return None


def _build_platform_probe_request(
    *,
    target: str,
    api_base: Optional[str],
    api_key: Optional[str],
    embedding_provider: Optional[str],
    settings: Any,
    fallback_id: Optional[str] = None,
) -> tuple[str, Optional[str], Optional[str], dict[str, str]]:
    clean_override_base = normalize_api_base(api_base)
    clean_override_key = api_key.strip() if api_key and api_key.strip() else None

    _LLM_PROBE_FALLBACK_KEYS: dict[str, tuple[str, str]] = {
        "openai": ("openai_api_fallbacks", "openai_native"),
        "gemini": ("google_api_fallbacks", "gemini"),
        "anthropic": ("anthropic_api_fallbacks", "anthropic_native"),
        "deepseek": ("deepseek_api_fallbacks", "deepseek"),
    }
    if target in _LLM_PROBE_FALLBACK_KEYS and fallback_id and fallback_id.strip():
        fb_field, default_proto = _LLM_PROBE_FALLBACK_KEYS[target]
        fb = _find_fallback_entry(settings, fb_field, fallback_id)
        if fb is None and (not clean_override_base or not clean_override_key):
            raise ResourceNotFoundError("FallbackGateway", fallback_id.strip())
        eff_key = clean_override_key or (str(fb.get("api_key") or "").strip() if fb else "") or None
        raw_proto = str(fb.get("gateway_provider") or "").strip().lower() if fb else ""
        eff_proto = raw_proto or default_proto
        if eff_proto in ("gemini", "gemma"):
            eff_base = (
                clean_override_base
                or normalize_api_base(fb.get("api_base") if fb else None)
                or "https://generativelanguage.googleapis.com"
            )
            probe_url = (
                f"{eff_base}/models"
                if eff_base.endswith(("/v1", "/v1beta", "/v1alpha"))
                else f"{eff_base}/v1beta/models"
            )
            headers = {"x-goog-api-key": eff_key} if eff_key else {}
            return probe_url, eff_base, eff_key, headers
        if eff_proto in ("anthropic", "anthropic_native"):
            eff_base = (
                clean_override_base
                or normalize_api_base(fb.get("api_base") if fb else None)
                or "https://api.anthropic.com"
            )
            probe_url = f"{eff_base}/models" if eff_base.endswith("/v1") else f"{eff_base}/v1/models"
            headers = {"anthropic-version": "2023-06-01"}
            if eff_key:
                headers["x-api-key"] = eff_key
            return probe_url, eff_base, eff_key, headers
        default_base = (
            "https://api.deepseek.com/v1" if eff_proto == "deepseek" else "https://api.openai.com/v1"
        )
        eff_base = (
            clean_override_base
            or normalize_api_base(fb.get("api_base") if fb else None)
            or default_base
        )
        headers = {"Authorization": f"Bearer {eff_key}"} if eff_key else {}
        return f"{eff_base}/models", eff_base, eff_key, headers

    if target == "openai":
        eff_base = clean_override_base or normalize_api_base(settings.openai_api_base) or "https://api.openai.com/v1"
        eff_key = clean_override_key or (settings.openai_api_key or "").strip() or None
        headers = {"Authorization": f"Bearer {eff_key}"} if eff_key else {}
        return f"{eff_base}/models", eff_base, eff_key, headers

    if target == "gemini":
        eff_base = (
            clean_override_base
            or normalize_api_base(settings.google_api_base)
            or "https://generativelanguage.googleapis.com"
        )
        eff_key = clean_override_key or (settings.google_api_key or "").strip() or None
        probe_url = (
            f"{eff_base}/models"
            if eff_base.endswith(("/v1", "/v1beta", "/v1alpha"))
            else f"{eff_base}/v1beta/models"
        )
        headers = {"x-goog-api-key": eff_key} if eff_key else {}
        return probe_url, eff_base, eff_key, headers

    if target == "anthropic":
        eff_base = (
            clean_override_base
            or normalize_api_base(settings.anthropic_api_base)
            or "https://api.anthropic.com"
        )
        eff_key = clean_override_key or (settings.anthropic_api_key or "").strip() or None
        probe_url = f"{eff_base}/models" if eff_base.endswith("/v1") else f"{eff_base}/v1/models"
        headers = {"anthropic-version": "2023-06-01"}
        if eff_key:
            headers["x-api-key"] = eff_key
        return probe_url, eff_base, eff_key, headers

    if target == "deepseek":
        eff_base = (
            clean_override_base
            or normalize_api_base(settings.deepseek_api_base)
            or "https://api.deepseek.com/v1"
        )
        eff_key = clean_override_key or (settings.deepseek_api_key or "").strip() or None
        headers = {"Authorization": f"Bearer {eff_key}"} if eff_key else {}
        return f"{eff_base}/models", eff_base, eff_key, headers

    if target == "image_gateway":
        if fallback_id and fallback_id.strip():
            fb = _find_fallback_entry(settings, "image_gateway_fallbacks", fallback_id)
            if fb is None and (not clean_override_base or not clean_override_key):
                raise ResourceNotFoundError("FallbackGateway", fallback_id.strip())
            eff_base = clean_override_base or normalize_api_base(fb.get("api_base") if fb else None)
            eff_key = clean_override_key or (str(fb.get("api_key") or "").strip() if fb else "") or None
            if not eff_base:
                raise DomainError(f"Fallback gateway '{fallback_id}' has no api_base configured")
            headers = {"Authorization": f"Bearer {eff_key}"} if eff_key else {}
            return f"{eff_base}/models", eff_base, eff_key, headers
        eff_base = clean_override_base or normalize_api_base(settings.image_gateway_base_url)
        if not eff_base:
            raise DomainError("Image gateway base URL is not configured")
        eff_key = clean_override_key or (settings.image_gateway_api_key or "").strip() or None
        headers = {"Authorization": f"Bearer {eff_key}"} if eff_key else {}
        return f"{eff_base}/models", eff_base, eff_key, headers

    if target == "video_gateway":
        if fallback_id and fallback_id.strip():
            fb = _find_fallback_entry(settings, "video_gateway_fallbacks", fallback_id)
            if fb is None and (not clean_override_base or not clean_override_key):
                raise ResourceNotFoundError("FallbackGateway", fallback_id.strip())
            eff_base = clean_override_base or normalize_api_base(fb.get("api_base") if fb else None)
            eff_key = clean_override_key or (str(fb.get("api_key") or "").strip() if fb else "") or None
            if not eff_base:
                raise DomainError(f"Fallback gateway '{fallback_id}' has no api_base configured")
            headers = {"Authorization": f"Bearer {eff_key}"} if eff_key else {}
            return f"{eff_base}/models", eff_base, eff_key, headers
        eff_base = clean_override_base or normalize_api_base(settings.video_gateway_base_url)
        if not eff_base:
            raise DomainError("Video gateway base URL is not configured")
        eff_key = clean_override_key or (settings.video_gateway_api_key or "").strip() or None
        headers = {"Authorization": f"Bearer {eff_key}"} if eff_key else {}
        return f"{eff_base}/models", eff_base, eff_key, headers

    if target == "embedding":
        prov = (embedding_provider or settings.embedding_provider or "local").strip().lower()
        if prov == "gemini":
            eff_base = (
                clean_override_base
                or normalize_api_base(settings.embedding_api_base)
                or normalize_api_base(settings.google_api_base)
                or "https://generativelanguage.googleapis.com"
            )
            eff_key = (
                clean_override_key
                or (settings.embedding_api_key or "").strip()
                or (settings.google_api_key or "").strip()
                or None
            )
            probe_url = (
                f"{eff_base}/models"
                if eff_base.endswith(("/v1", "/v1beta", "/v1alpha"))
                else f"{eff_base}/v1beta/models"
            )
            headers = {"x-goog-api-key": eff_key} if eff_key else {}
            return probe_url, eff_base, eff_key, headers
        eff_base = (
            clean_override_base
            or normalize_api_base(settings.embedding_api_base)
            or normalize_api_base(settings.openai_api_base)
            or "https://api.openai.com/v1"
        )
        eff_key = (
            clean_override_key
            or (settings.embedding_api_key or "").strip()
            or (settings.openai_api_key or "").strip()
            or None
        )
        headers = {"Authorization": f"Bearer {eff_key}"} if eff_key else {}
        return f"{eff_base}/models", eff_base, eff_key, headers

    if target == "dashscope":
        eff_base = (
            clean_override_base
            or normalize_api_base(settings.dashscope_api_base)
            or "https://dashscope.aliyuncs.com/compatible-mode/v1"
        )
        if eff_base.startswith("wss://"):
            eff_base = "https://" + eff_base[len("wss://") :]
        elif eff_base.startswith("ws://"):
            eff_base = "http://" + eff_base[len("ws://") :]
        eff_key = clean_override_key or (settings.dashscope_api_key or "").strip() or None
        headers = {"Authorization": f"Bearer {eff_key}"} if eff_key else {}
        return f"{eff_base}/models", eff_base, eff_key, headers

    if target == "elevenlabs":
        eff_base = clean_override_base or "https://api.elevenlabs.io/v1"
        eff_key = clean_override_key or (settings.elevenlabs_api_key or "").strip() or None
        headers = {"xi-api-key": eff_key} if eff_key else {}
        return f"{eff_base}/models", eff_base, eff_key, headers

    if target == "e2b":
        eff_base = clean_override_base or "https://api.e2b.dev"
        eff_key = clean_override_key or (settings.e2b_api_key or "").strip() or None
        headers = {"X-API-Key": eff_key} if eff_key else {}
        return f"{eff_base}/sandboxes", eff_base, eff_key, headers

    if target == "stripe":
        eff_base = clean_override_base or "https://api.stripe.com/v1"
        eff_key = clean_override_key or (settings.stripe_secret_key or "").strip() or None
        headers = {"Authorization": f"Bearer {eff_key}"} if eff_key else {}
        return f"{eff_base}/balance", eff_base, eff_key, headers

    raise DomainError(f"Unsupported probe target '{target}'")


@router.get("", response_model=PlatformGatewaySettingsResponse)
async def get_platform_gateways(
    request: Request,
    _actor: Optional[PlatformPrincipalContext] = Depends(authorize_platform_superadmin),
) -> PlatformGatewaySettingsResponse:
    """List all built-in platform gateway settings (secrets masked)."""
    svc = _get_service(request)
    snapshot = await svc.get_snapshot()
    return PlatformGatewaySettingsResponse.model_validate(snapshot)


@router.patch("", response_model=PlatformGatewaySettingsResponse)
async def update_platform_gateways(
    payload: UpdatePlatformGatewaysRequest,
    request: Request,
    actor: Optional[PlatformPrincipalContext] = Depends(authorize_platform_superadmin),
) -> PlatformGatewaySettingsResponse:
    """Update or reset built-in platform gateway settings and hot-reload runtime."""
    svc = _get_service(request)
    snapshot = await svc.update_settings(
        values=payload.values,
        reset_keys=payload.reset_keys,
        actor_user_id=actor.platform_user_id if actor is not None else None,
        sync_global_media_bindings=payload.sync_global_media_bindings,
    )
    return PlatformGatewaySettingsResponse.model_validate(snapshot)


@router.post("/probe", response_model=ProbePlatformGatewayResponse)
async def probe_platform_gateway(
    payload: ProbePlatformGatewayRequest,
    request: Request,
    _actor: Optional[PlatformPrincipalContext] = Depends(authorize_platform_superadmin),
) -> ProbePlatformGatewayResponse:
    """Probe connectivity for a built-in platform gateway using provided or saved credentials."""
    settings = request.app.state.settings
    if payload.target == "alipay":
        from saas_agent.billing.alipay_client import (
            alipay_configuration_status_from_config,
            load_alipay_config,
        )

        st = alipay_configuration_status_from_config(load_alipay_config(settings))
        problems = [*st["missing"], *st["invalid"]]
        return ProbePlatformGatewayResponse(
            ok=bool(st["config_ready"]),
            target=payload.target,
            api_base=settings.alipay_gateway_url,
            probe_url=settings.alipay_gateway_url,
            status_code=200 if st["config_ready"] else None,
            latency_ms=0,
            discovered_models=list(st.get("warnings") or []),
            error_type=None if st["config_ready"] else "config_invalid",
            error=(
                None
                if st["config_ready"]
                else f"Missing/invalid Alipay settings: {', '.join(problems)}"
            ),
        )
    if payload.target == "wechat_pay":
        from saas_agent.billing.wechat_pay_client import (
            load_wechat_pay_config,
            wechat_pay_configuration_status_from_config,
        )

        st = wechat_pay_configuration_status_from_config(load_wechat_pay_config(settings))
        problems = [*st["missing"], *st["invalid"]]
        return ProbePlatformGatewayResponse(
            ok=bool(st["config_ready"]),
            target=payload.target,
            api_base=settings.wechat_pay_gateway_url,
            probe_url=settings.wechat_pay_gateway_url,
            status_code=200 if st["config_ready"] else None,
            latency_ms=0,
            discovered_models=list(st.get("warnings") or []),
            error_type=None if st["config_ready"] else "config_invalid",
            error=(
                None
                if st["config_ready"]
                else f"Missing/invalid WeChat Pay settings: {', '.join(problems)}"
            ),
        )
    if payload.target == "embedding":
        effective_embedding_provider = (
            payload.embedding_provider or settings.embedding_provider or "local"
        ).strip().lower()
        if effective_embedding_provider == "local":
            return ProbePlatformGatewayResponse(
                ok=True,
                target=payload.target,
                api_base="local://builtin",
                probe_url="local://builtin",
                status_code=200,
                latency_ms=0,
                discovered_models=["local-hash-embedding"],
            )
    probe_url, eff_base, eff_key, headers = _build_platform_probe_request(
        target=payload.target,
        api_base=payload.api_base,
        api_key=payload.api_key,
        embedding_provider=payload.embedding_provider,
        settings=settings,
        fallback_id=payload.fallback_id,
    )
    allow_private = bool(settings.allow_private_mcp_urls or not settings.is_production)
    safe_probe_url = await async_validate_remote_url(probe_url, allow_private=allow_private)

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
            if eff_key:
                err_msg = err_msg.replace(eff_key, "***")
        return ProbePlatformGatewayResponse(
            ok=resp.is_success,
            target=payload.target,
            api_base=eff_base,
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
            secret=eff_key,
        )
        return ProbePlatformGatewayResponse(
            ok=False,
            target=payload.target,
            api_base=eff_base,
            probe_url=safe_probe_url,
            status_code=None,
            latency_ms=latency_ms,
            discovered_models=[],
            error_type=err_type,
            error=err_msg,
        )


async def _collect_media_gateway_health(request: Request) -> MediaGatewayHealthResponse:
    settings = request.app.state.settings
    media_service = getattr(request.app.state, "media_service", None)
    if media_service is None:
        raise DomainError("Media service is not initialized")

    descriptors: list[dict[str, Any]] = [
        {
            "channel_id": "platform_primary:image",
            "modality": "image",
            "name": "平台主图片网关",
            "source": "platform_primary",
            "fallback_id": None,
            "enabled": True,
        }
    ]
    for entry in getattr(settings, "image_gateway_fallbacks", None) or []:
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        fb_id = str(entry["id"])
        descriptors.append(
            {
                "channel_id": f"platform_fallback:{fb_id}",
                "modality": "image",
                "name": str(entry.get("name") or fb_id),
                "source": "platform_fallback",
                "fallback_id": fb_id,
                "enabled": bool(entry.get("enabled", True)),
            }
        )

    descriptors.append(
        {
            "channel_id": "platform_primary:video",
            "modality": "video",
            "name": "平台主视频网关",
            "source": "platform_primary",
            "fallback_id": None,
            "enabled": True,
        }
    )
    for entry in getattr(settings, "video_gateway_fallbacks", None) or []:
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        fb_id = str(entry["id"])
        descriptors.append(
            {
                "channel_id": f"platform_fallback:{fb_id}",
                "modality": "video",
                "name": str(entry.get("name") or fb_id),
                "source": "platform_fallback",
                "fallback_id": fb_id,
                "enabled": bool(entry.get("enabled", True)),
            }
        )

    health_map = await media_service.get_channels_health([d["channel_id"] for d in descriptors])
    items: list[MediaGatewayHealthItem] = []
    for desc in descriptors:
        st = health_map.get(desc["channel_id"], {})
        items.append(
            MediaGatewayHealthItem(
                channel_id=desc["channel_id"],
                modality=desc["modality"],
                name=desc["name"],
                source=desc["source"],
                fallback_id=desc["fallback_id"],
                enabled=desc["enabled"],
                status=st.get("status", "healthy"),
                cooldown_remaining_seconds=int(st.get("cooldown_remaining_seconds") or 0),
                fail_count=int(st.get("fail_count") or 0),
                failed_at=st.get("failed_at"),
                last_error=st.get("last_error"),
            )
        )
    return MediaGatewayHealthResponse(
        cooldown_seconds=max(0, int(getattr(settings, "media_gateway_cooldown_seconds", 60) or 0)),
        items=items,
    )


@router.get("/media-health", response_model=MediaGatewayHealthResponse)
async def get_media_gateway_health(
    request: Request,
    _actor: Optional[PlatformPrincipalContext] = Depends(authorize_platform_superadmin),
) -> MediaGatewayHealthResponse:
    """Return live Redis circuit-breaker health status for platform image/video gateways."""
    return await _collect_media_gateway_health(request)


@router.post("/media-health/reset", response_model=MediaGatewayHealthResponse)
async def reset_media_gateway_health(
    payload: ResetMediaGatewayHealthRequest,
    request: Request,
    _actor: Optional[PlatformPrincipalContext] = Depends(authorize_platform_superadmin),
) -> MediaGatewayHealthResponse:
    """Clear cooldown circuit-breaker state for one or all platform media gateways."""
    media_service = getattr(request.app.state, "media_service", None)
    if media_service is None:
        raise DomainError("Media service is not initialized")
    cleared = await media_service.reset_gateway_health(
        channel_id=payload.channel_id,
    )
    resp = await _collect_media_gateway_health(request)
    resp.cleared_count = cleared
    return resp


async def _collect_llm_gateway_health(request: Request) -> LlmGatewayHealthResponse:
    settings = request.app.state.settings
    tracker = getattr(request.app.state, "llm_gateway_health", None)
    if tracker is None:
        from saas_agent.agent_runtime.llm_gateway_health import get_llm_health_tracker

        tracker = get_llm_health_tracker(settings)

    family_defs: tuple[tuple[Literal["openai", "gemini", "anthropic", "deepseek"], str, str], ...] = (
        ("openai", "平台主 OpenAI / 兼容网关", "openai_api_fallbacks"),
        ("gemini", "平台主 Gemini 网关", "google_api_fallbacks"),
        ("anthropic", "平台主 Anthropic 网关", "anthropic_api_fallbacks"),
        ("deepseek", "平台主 DeepSeek 网关", "deepseek_api_fallbacks"),
    )
    descriptors: list[dict[str, Any]] = []
    for family, primary_name, fb_field in family_defs:
        descriptors.append(
            {
                "channel_id": f"platform_primary:{family}",
                "family": family,
                "name": primary_name,
                "source": "platform_primary",
                "fallback_id": None,
                "enabled": True,
            }
        )
        for entry in getattr(settings, fb_field, None) or []:
            if not isinstance(entry, dict) or not entry.get("id"):
                continue
            fb_id = str(entry["id"])
            descriptors.append(
                {
                    "channel_id": f"platform_fallback:{family}:{fb_id}",
                    "family": family,
                    "name": str(entry.get("name") or fb_id),
                    "source": "platform_fallback",
                    "fallback_id": fb_id,
                    "enabled": bool(entry.get("enabled", True)),
                }
            )

    health_map = await tracker.get_channels_health([d["channel_id"] for d in descriptors])
    items: list[LlmGatewayHealthItem] = []
    for desc in descriptors:
        st = health_map.get(desc["channel_id"], {})
        items.append(
            LlmGatewayHealthItem(
                channel_id=desc["channel_id"],
                family=desc["family"],
                name=desc["name"],
                source=desc["source"],
                fallback_id=desc["fallback_id"],
                enabled=desc["enabled"],
                status=st.get("status", "healthy"),
                cooldown_remaining_seconds=int(st.get("cooldown_remaining_seconds") or 0),
                fail_count=int(st.get("fail_count") or 0),
                failed_at=st.get("failed_at"),
                last_error=st.get("last_error"),
            )
        )
    return LlmGatewayHealthResponse(
        cooldown_seconds=max(0, int(getattr(settings, "llm_gateway_cooldown_seconds", 60) or 0)),
        items=items,
    )


@router.get("/llm-health", response_model=LlmGatewayHealthResponse)
async def get_llm_gateway_health(
    request: Request,
    _actor: Optional[PlatformPrincipalContext] = Depends(authorize_platform_superadmin),
) -> LlmGatewayHealthResponse:
    """Return live Redis circuit-breaker health status for platform LLM gateways."""
    return await _collect_llm_gateway_health(request)


@router.post("/llm-health/reset", response_model=LlmGatewayHealthResponse)
async def reset_llm_gateway_health(
    payload: ResetLlmGatewayHealthRequest,
    request: Request,
    _actor: Optional[PlatformPrincipalContext] = Depends(authorize_platform_superadmin),
) -> LlmGatewayHealthResponse:
    """Clear cooldown circuit-breaker state for one or all platform LLM gateways."""
    tracker = getattr(request.app.state, "llm_gateway_health", None)
    if tracker is None:
        from saas_agent.agent_runtime.llm_gateway_health import get_llm_health_tracker

        tracker = get_llm_health_tracker(request.app.state.settings)
    cleared = await tracker.reset_health(channel_id=payload.channel_id)
    resp = await _collect_llm_gateway_health(request)
    resp.cleared_count = cleared
    return resp
