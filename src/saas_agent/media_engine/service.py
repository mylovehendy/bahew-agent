"""Unified Media Generation Service orchestrating pricing, credits, gateways, artifacts, and LRO resume."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import re
import time
from typing import Any, Optional, Sequence
import uuid

from google.adk.artifacts.base_artifact_service import BaseArtifactService
from google.genai import types
import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from saas_agent.agent_runtime.credential_service import PostgresCredentialService
from saas_agent.agent_runtime.session_adapter import (
    AppScopedSessionAdapter,
    format_adk_app_name,
    format_adk_user_id,
)
from saas_agent.config import Settings
from saas_agent.domain.crypto import CredentialVault
from saas_agent.domain.exceptions import (
    AuthenticationError,
    DomainError,
    PermissionDeniedError,
    ResourceNotFoundError,
)
from saas_agent.domain.models import (
    AdkSessionBindingModel,
    AppCredentialModel,
    MediaGatewayBindingModel,
    MediaGenerationTaskModel,
    MediaTaskStatus,
    RunModel,
    RunStatus,
    utcnow,
)
from saas_agent.infra.database import DatabaseManager
from saas_agent.infra.redis_client import RedisManager
from saas_agent.media_engine.a2ui_cards import (
    build_image_result_card,
    build_video_completed_card,
    build_video_failed_card,
    build_video_progress_card,
)
from saas_agent.media_engine.credit_service import UserCreditService
from saas_agent.media_engine.pricing_service import (
    MediaPricingService,
    ensure_default_media_catalog,
    normalize_media_gateway_provider,
)
from saas_agent.media_engine.providers import (
    AsyncTaskVideoGateway,
    OpenAIImagesGateway,
    OpenAIVideosGateway,
    VideoTaskResult,
)

logger = logging.getLogger(__name__)

_MEDIA_COOLDOWN_KEY_PREFIX = "agui:media_gw:cooldown:"

_NON_FAILOVER_CONTENT_PATTERNS = (
    "content_policy_violation",
    "safety system",
    "content policy",
    "moderation_blocked",
    "prohibited content",
    "sensitive content",
    "nsfw",
    "violates our usage policies",
    "审核未通过",
    "内容安全",
    "违规内容",
)

_COOLDOWN_HTTP_STATUS_RE = re.compile(
    r"(?:\(|status[=:\s]+|code[=:\s]+|http\s+)(401|403|408|429|500|502|503|504|520|521|522|523|524)(?:\)|[^\d]|$)",
    re.IGNORECASE,
)

_COOLDOWN_AVAILABILITY_PATTERNS = (
    "temporarily unavailable",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
    "timed out",
    "timeout",
    "no available",
    "rate limit",
    "too many requests",
    "quota",
    "insufficient",
    "overload",
    "upstream",
    "connection refused",
    "connection reset",
    "econnreset",
)


@dataclass(frozen=True)
class ResolvedMediaChannel:
    """Resolved runtime media gateway endpoint with failover metadata."""

    channel_id: str
    channel_name: str
    source: str  # platform_primary | platform_fallback | platform_binding | app_binding
    gateway_provider: str
    canonical_provider: str
    api_base: str
    api_key: str
    upstream_model_name: str
    used_byok: bool
    adapter_config: dict[str, Any] = field(default_factory=dict)
    priority: int = 100
    binding_id: Optional[str] = None
    fallback_id: Optional[str] = None
    credential_provider: Optional[str] = None
    allow_platform_webhook: bool = False

    def to_route_snapshot(self) -> dict[str, Any]:
        """Serialize non-secret routing metadata for sticky async video polling."""
        return {
            "channel_id": self.channel_id,
            "channel_name": self.channel_name,
            "source": self.source,
            "gateway_provider": self.gateway_provider,
            "canonical_provider": self.canonical_provider,
            "api_base": self.api_base,
            "upstream_model_name": self.upstream_model_name,
            "binding_id": self.binding_id,
            "fallback_id": self.fallback_id,
            "credential_provider": self.credential_provider,
            "adapter_config": dict(self.adapter_config or {}),
        }


def classify_media_gateway_error(exc: BaseException) -> tuple[bool, bool]:
    """Classify a media gateway exception into `(can_failover, should_cooldown)`."""
    if isinstance(exc, (PermissionDeniedError, ResourceNotFoundError, AuthenticationError)):
        return False, False

    msg = str(exc or "").lower()
    if any(pat in msg for pat in _NON_FAILOVER_CONTENT_PATTERNS):
        return False, False

    if isinstance(exc, (httpx.HTTPError, TimeoutError, ConnectionError, OSError)):
        return True, True

    if _COOLDOWN_HTTP_STATUS_RE.search(msg):
        return True, True
    if any(pat in msg for pat in _COOLDOWN_AVAILABILITY_PATTERNS):
        return True, True

    return True, False


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(val: str) -> bytes:
    pad = "=" * (-len(val) % 4)
    return base64.urlsafe_b64decode(val + pad)


class MediaGenerationService:
    """Orchestrates image generation, async LRO video generation, artifact persistence, and A2UI cards."""

    def __init__(
        self,
        *,
        db_manager: DatabaseManager,
        artifact_service: BaseArtifactService,
        session_adapter: AppScopedSessionAdapter,
        credential_service: Optional[PostgresCredentialService] = None,
        credential_vault: Optional[CredentialVault] = None,
        redis_manager: Optional[RedisManager] = None,
        settings: Settings,
        pricing_service: Optional[MediaPricingService] = None,
        credit_service: Optional[UserCreditService] = None,
        image_gateway: Optional[OpenAIImagesGateway] = None,
        video_gateway: Optional[AsyncTaskVideoGateway] = None,
        openai_video_gateway: Optional[OpenAIVideosGateway] = None,
    ) -> None:
        self._db = db_manager
        self._artifact_service = artifact_service
        self._session_adapter = session_adapter
        self._credential_service = credential_service
        self._credential_vault = credential_vault or CredentialVault(settings)
        self._redis = redis_manager
        self._settings = settings
        self._pricing = pricing_service or MediaPricingService()
        self._credits = credit_service or UserCreditService()
        self._image_gw = image_gateway or OpenAIImagesGateway()
        self._video_gw = video_gateway or AsyncTaskVideoGateway()
        self._openai_video_gw = openai_video_gateway or OpenAIVideosGateway()
        self._coordinator: Optional[Any] = None
        self._catalog_seeded = False
        self._local_cooldowns: dict[str, dict[str, Any]] = {}

    def attach_coordinator(self, coordinator: Any) -> None:
        self._coordinator = coordinator

    async def ensure_seeded(self, db_session: AsyncSession) -> None:
        if self._catalog_seeded:
            return
        await ensure_default_media_catalog(db_session, self._settings)
        self._catalog_seeded = True

    def _media_signing_key(self) -> bytes:
        return hashlib.sha256(
            f"{self._settings.master_encryption_key}:media-artifact-token".encode("utf-8")
        ).digest()

    def sign_media_token(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        adk_app_name: str,
        adk_user_id: str,
        adk_session_id: str,
        filename: str,
        version: int,
        ttl_seconds: Optional[int] = None,
    ) -> str:
        ttl = int(ttl_seconds or self._settings.media_signed_url_ttl_seconds)
        payload = {
            "app_id": str(app_id),
            "user_id": str(user_id),
            "adk_app_name": adk_app_name,
            "adk_user_id": adk_user_id,
            "adk_session_id": adk_session_id,
            "filename": filename,
            "version": int(version),
            "exp": int(time.time()) + max(60, ttl),
        }
        payload_b64 = _b64url_encode(
            json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        )
        sig = hmac.new(
            self._media_signing_key(), payload_b64.encode("ascii"), hashlib.sha256
        ).hexdigest()
        return f"{payload_b64}.{sig}"

    def verify_media_token(self, token: str) -> dict[str, Any]:
        parts = token.split(".", 1)
        if len(parts) != 2:
            raise AuthenticationError("Malformed media access token")
        payload_b64, sig_hex = parts
        expected = hmac.new(
            self._media_signing_key(), payload_b64.encode("ascii"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected, sig_hex):
            raise AuthenticationError("Invalid media access token signature")
        try:
            payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        except Exception as exc:
            raise AuthenticationError("Corrupt media access token payload") from exc
        if int(payload.get("exp") or 0) < int(time.time()):
            raise AuthenticationError("Media access token has expired")
        return payload

    def build_signed_media_url(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        adk_app_name: str,
        adk_user_id: str,
        adk_session_id: str,
        filename: str,
        version: int,
    ) -> str:
        tok = self.sign_media_token(
            app_id=app_id,
            user_id=user_id,
            adk_app_name=adk_app_name,
            adk_user_id=adk_user_id,
            adk_session_id=adk_session_id,
            filename=filename,
            version=version,
        )
        return f"/v1/media/artifacts/{tok}"

    async def _resolve_gateway_credentials(
        self,
        *,
        app_id: uuid.UUID,
        gateway_provider: str,
        credential_provider: Optional[str],
        binding_api_base: Optional[str],
        model_key: Optional[str] = None,
        require_byok: bool = False,
    ) -> tuple[str, str, bool]:
        """Return `(api_base, api_key, used_byok)` checking App BYOK before platform defaults.

        When `require_byok=True` (used for App-private gateway bindings), never fall back to
        platform `.env` API keys so developers cannot consume platform compute via private routes.
        """
        canonical = normalize_media_gateway_provider(gateway_provider)
        candidate_providers: list[str] = []
        if credential_provider:
            candidate_providers.append(credential_provider.strip().lower())
        candidate_providers.append(gateway_provider.strip().lower())
        if canonical != gateway_provider.strip().lower():
            candidate_providers.append(canonical)
        if canonical == "openai_async_videos":
            candidate_providers.extend(["apimart_video", "apimart"])
        unique_providers = tuple(dict.fromkeys(candidate_providers))

        async with self._db.session(app_id=app_id) as db_sess:
            creds = (
                await db_sess.scalars(
                    select(AppCredentialModel)
                    .where(
                        AppCredentialModel.app_id == app_id,
                        AppCredentialModel.provider.in_(unique_providers),
                        AppCredentialModel.is_active.is_(True),
                    )
                    .order_by(AppCredentialModel.priority.asc(), AppCredentialModel.updated_at.desc())
                )
            ).all()
        clean_binding_base = (binding_api_base or "").strip().rstrip("/")
        by_prov: dict[str, list[AppCredentialModel]] = {}
        for c in creds:
            by_prov.setdefault(c.provider.strip().lower(), []).append(c)
        for prov in unique_providers:
            prov_creds = by_prov.get(prov)
            if not prov_creds:
                continue
            cred_row = next(
                (
                    c
                    for c in prov_creds
                    if clean_binding_base and (c.api_base or "").strip().rstrip("/") == clean_binding_base
                ),
                prov_creds[0],
            )
            allowed = [str(m).strip() for m in (cred_row.allowed_models or []) if str(m).strip()]
            if allowed and model_key and model_key.strip() not in allowed:
                raise PermissionDeniedError(
                    f"Media model '{model_key}' is not permitted by active BYOK credential '{cred_row.provider}'"
                )
            api_key = self._credential_vault.decrypt_secret(cred_row.encrypted_api_key)
            eff_base = (binding_api_base or cred_row.api_base or "").strip().rstrip("/")
            if api_key and eff_base:
                return eff_base, api_key, True

        if require_byok:
            raise DomainError(
                f"App-private media gateway binding for '{model_key or gateway_provider}' requires "
                f"an active BYOK credential (tried providers: {', '.join(unique_providers)}) configured in /v1/credentials"
            )

        if canonical == "openai_images":
            eff_base = (binding_api_base or self._settings.image_gateway_base_url or "").strip().rstrip("/")
            eff_key = (self._settings.image_gateway_api_key or "").strip()
            if eff_base and eff_key:
                return eff_base, eff_key, False
        elif canonical == "openai_async_videos":
            eff_base = (binding_api_base or self._settings.video_gateway_base_url or "").strip().rstrip("/")
            eff_key = (self._settings.video_gateway_api_key or "").strip()
            if eff_base and eff_key:
                return eff_base, eff_key, False
        elif canonical == "openai_videos":
            eff_base = (binding_api_base or self._settings.openai_api_base or "https://api.openai.com/v1").strip().rstrip("/")
            eff_key = (self._settings.openai_api_key or "").strip()
            if eff_base and eff_key:
                return eff_base, eff_key, False

        raise DomainError(
            f"No API key or base URL configured for media gateway '{gateway_provider}'"
        )

    # ------------------------------------------------------------------
    # Multi-gateway health circuit breaker & cooldown (Redis + fallback)
    # ------------------------------------------------------------------
    def _get_cooldown_seconds(self) -> int:
        return max(0, int(getattr(self._settings, "media_gateway_cooldown_seconds", 60) or 0))

    async def _get_cooldown_state(self, channel_id: str) -> Optional[dict[str, Any]]:
        now_ts = time.time()
        if self._redis is not None:
            try:
                raw = await self._redis.client.get(f"{_MEDIA_COOLDOWN_KEY_PREFIX}{channel_id}")
                if not raw:
                    return None
                text_val = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
                parsed = json.loads(text_val)
                if not isinstance(parsed, dict):
                    return None
                cooldown_until = float(parsed.get("cooldown_until") or 0)
                if cooldown_until <= now_ts:
                    return None
                return parsed
            except Exception:
                logger.warning("Failed reading media gateway cooldown for '%s'", channel_id, exc_info=True)
        entry = self._local_cooldowns.get(channel_id)
        if not entry:
            return None
        if float(entry.get("cooldown_until") or 0) <= now_ts:
            self._local_cooldowns.pop(channel_id, None)
            return None
        return entry

    async def get_channels_health(
        self,
        channel_ids: Sequence[str],
    ) -> dict[str, dict[str, Any]]:
        now_ts = time.time()
        out: dict[str, dict[str, Any]] = {}
        unique_ids = list(dict.fromkeys(cid for cid in channel_ids if cid))
        if not unique_ids:
            return out
        for cid in unique_ids:
            state = await self._get_cooldown_state(cid)
            if state is None:
                out[cid] = {
                    "channel_id": cid,
                    "status": "healthy",
                    "cooldown_remaining_seconds": 0,
                    "fail_count": 0,
                    "failed_at": None,
                    "last_error": None,
                }
            else:
                remaining = max(0, int(round(float(state.get("cooldown_until") or 0) - now_ts)))
                out[cid] = {
                    "channel_id": cid,
                    "status": "cooldown" if remaining > 0 else "healthy",
                    "cooldown_remaining_seconds": remaining,
                    "fail_count": int(state.get("fail_count") or 1),
                    "failed_at": state.get("failed_at"),
                    "last_error": state.get("last_error"),
                }
        return out

    async def reset_gateway_health(
        self,
        *,
        channel_id: Optional[str] = None,
        channel_ids: Optional[Sequence[str]] = None,
    ) -> int:
        targets: list[str] = []
        if channel_id and channel_id.strip():
            targets.append(channel_id.strip())
        if channel_ids:
            for cid in channel_ids:
                if cid and cid.strip():
                    targets.append(cid.strip())
        targets = list(dict.fromkeys(targets))

        cleared = 0
        if targets:
            for cid in targets:
                if self._local_cooldowns.pop(cid, None) is not None:
                    cleared += 1
            if self._redis is not None:
                try:
                    keys = [f"{_MEDIA_COOLDOWN_KEY_PREFIX}{cid}" for cid in targets]
                    redis_deleted = await self._redis.client.delete(*keys)
                    cleared = max(cleared, int(redis_deleted or 0))
                except Exception:
                    logger.warning("Failed resetting media gateway health keys", exc_info=True)
            return cleared

        # Reset all media gateway cooldown keys
        cleared = len(self._local_cooldowns)
        self._local_cooldowns.clear()
        if self._redis is not None:
            try:
                keys_to_del: list[Any] = []
                async for key in self._redis.client.scan_iter(
                    match=f"{_MEDIA_COOLDOWN_KEY_PREFIX}*"
                ):
                    keys_to_del.append(key)
                if keys_to_del:
                    redis_deleted = await self._redis.client.delete(*keys_to_del)
                    cleared = max(cleared, int(redis_deleted or 0))
            except Exception:
                logger.warning("Failed scanning/clearing media gateway cooldown keys", exc_info=True)
        return cleared

    async def _record_gateway_success(self, channel_id: str) -> None:
        self._local_cooldowns.pop(channel_id, None)
        if self._redis is not None:
            try:
                await self._redis.client.delete(f"{_MEDIA_COOLDOWN_KEY_PREFIX}{channel_id}")
            except Exception:
                logger.warning("Failed clearing media gateway cooldown on success", exc_info=True)

    async def _record_gateway_failure(self, channel_id: str, error_message: str) -> None:
        cooldown_secs = self._get_cooldown_seconds()
        if cooldown_secs <= 0:
            return
        prev = await self._get_cooldown_state(channel_id)
        fail_count = int((prev or {}).get("fail_count") or 0) + 1
        now = datetime.now(timezone.utc)
        payload = {
            "channel_id": channel_id,
            "fail_count": fail_count,
            "failed_at": now.isoformat(),
            "cooldown_until": time.time() + cooldown_secs,
            "last_error": str(error_message or "")[:400],
        }
        self._local_cooldowns[channel_id] = payload
        if self._redis is not None:
            try:
                await self._redis.client.set(
                    f"{_MEDIA_COOLDOWN_KEY_PREFIX}{channel_id}",
                    json.dumps(payload),
                    ex=cooldown_secs,
                )
            except Exception:
                logger.warning("Failed writing media gateway cooldown for '%s'", channel_id, exc_info=True)

    async def _order_channels_by_health(
        self,
        channels: list[ResolvedMediaChannel],
    ) -> list[ResolvedMediaChannel]:
        if len(channels) <= 1 or self._get_cooldown_seconds() <= 0:
            return list(channels)
        healthy: list[ResolvedMediaChannel] = []
        cooling_down: list[tuple[float, int, ResolvedMediaChannel]] = []
        for idx, ch in enumerate(channels):
            state = await self._get_cooldown_state(ch.channel_id)
            if state is None:
                healthy.append(ch)
            else:
                cooling_down.append((float(state.get("cooldown_until") or 0), idx, ch))
        if not cooling_down:
            return healthy
        cooling_down.sort(key=lambda item: (item[0], item[1]))
        return healthy + [item[2] for item in cooling_down]

    async def _build_media_channels(
        self,
        *,
        app_id: uuid.UUID,
        modality: str,
        model_key: str,
        bindings: Sequence[MediaGatewayBindingModel],
    ) -> list[ResolvedMediaChannel]:
        """Build ordered candidate gateway channels for image/video generation."""
        is_app_private = any(b.app_id is not None for b in bindings)
        primary_img_base = (self._settings.image_gateway_base_url or "").strip().rstrip("/")
        primary_vid_base = (self._settings.video_gateway_base_url or "").strip().rstrip("/")

        channels: list[ResolvedMediaChannel] = []
        last_cred_err: Optional[Exception] = None
        seen_signatures: set[tuple[str, str, str, str]] = set()

        for b in bindings:
            try:
                api_base, api_key, used_byok = await self._resolve_gateway_credentials(
                    app_id=app_id,
                    gateway_provider=b.gateway_provider,
                    credential_provider=b.credential_provider,
                    binding_api_base=b.api_base,
                    model_key=model_key,
                    require_byok=(b.app_id is not None),
                )
            except PermissionDeniedError:
                raise
            except Exception as exc:
                last_cred_err = exc
                continue

            canonical = normalize_media_gateway_provider(b.gateway_provider)
            clean_base = api_base.strip().rstrip("/")
            if b.app_id is not None:
                source = "app_binding"
                channel_id = f"app_binding:{b.id}"
                channel_name = f"{b.gateway_provider} ({clean_base})"
                allow_webhook = False
            elif (
                not used_byok
                and modality == "image"
                and canonical == "openai_images"
                and clean_base == primary_img_base
            ):
                source = "platform_primary"
                channel_id = "platform_primary:image"
                channel_name = "平台主图片网关"
                allow_webhook = False
            elif (
                not used_byok
                and modality == "video"
                and canonical == "openai_async_videos"
                and clean_base == primary_vid_base
            ):
                source = "platform_primary"
                channel_id = "platform_primary:video"
                channel_name = "平台主视频网关"
                allow_webhook = True
            else:
                source = "platform_binding"
                channel_id = f"platform_binding:{b.id}"
                channel_name = f"{b.gateway_provider} ({clean_base})"
                allow_webhook = (
                    not used_byok
                    and modality == "video"
                    and canonical == "openai_async_videos"
                )

            sig = (canonical, clean_base, api_key, b.upstream_model_name)
            if sig in seen_signatures:
                continue
            seen_signatures.add(sig)
            channels.append(
                ResolvedMediaChannel(
                    channel_id=channel_id,
                    channel_name=channel_name,
                    source=source,
                    gateway_provider=b.gateway_provider,
                    canonical_provider=canonical,
                    api_base=clean_base,
                    api_key=api_key,
                    upstream_model_name=b.upstream_model_name,
                    used_byok=used_byok,
                    adapter_config=dict(getattr(b, "adapter_config", None) or {}),
                    priority=int(b.priority or 100),
                    binding_id=str(b.id),
                    credential_provider=b.credential_provider,
                    allow_platform_webhook=allow_webhook,
                )
            )

        # Append platform fallback pool ONLY when not using App-private bindings or BYOK
        if not is_app_private and not any(ch.used_byok for ch in channels):
            raw_fallbacks = (
                getattr(self._settings, "image_gateway_fallbacks", None)
                if modality == "image"
                else getattr(self._settings, "video_gateway_fallbacks", None)
            )
            default_upstream = bindings[0].upstream_model_name if bindings else model_key
            fallback_entries: list[tuple[int, int, dict[str, Any]]] = []
            for idx, entry in enumerate(raw_fallbacks or []):
                if not isinstance(entry, dict) or not entry.get("enabled", True):
                    continue
                fallback_entries.append((int(entry.get("priority") or 200), idx, entry))
            fallback_entries.sort(key=lambda item: (item[0], item[1]))

            for priority, _, entry in fallback_entries:
                fb_id = str(entry.get("id") or "").strip()
                fb_base = str(entry.get("api_base") or "").strip().rstrip("/")
                fb_key = str(entry.get("api_key") or "").strip()
                if not fb_id or not fb_base or not fb_key:
                    continue
                fb_provider = str(
                    entry.get("gateway_provider")
                    or ("openai_images" if modality == "image" else "openai_async_videos")
                ).strip().lower()
                fb_canonical = normalize_media_gateway_provider(fb_provider)
                model_map = entry.get("model_map") if isinstance(entry.get("model_map"), dict) else {}
                mapped_model = str(
                    model_map.get(model_key) or model_map.get("*") or default_upstream
                ).strip()
                sig = (fb_canonical, fb_base, fb_key, mapped_model)
                if sig in seen_signatures:
                    continue
                seen_signatures.add(sig)
                channels.append(
                    ResolvedMediaChannel(
                        channel_id=f"platform_fallback:{fb_id}",
                        channel_name=str(entry.get("name") or fb_id),
                        source="platform_fallback",
                        gateway_provider=fb_provider,
                        canonical_provider=fb_canonical,
                        api_base=fb_base,
                        api_key=fb_key,
                        upstream_model_name=mapped_model,
                        used_byok=False,
                        adapter_config=dict(entry.get("adapter_config") or {}),
                        priority=priority,
                        fallback_id=fb_id,
                        allow_platform_webhook=False,
                    )
                )

        if not channels:
            raise last_cred_err or DomainError(f"No credentials configured for '{model_key}'")

        # Keep billing mode consistent across failover attempts so reservation matches execution
        primary_byok = channels[0].used_byok
        channels = [ch for ch in channels if ch.used_byok == primary_byok]
        return channels

    async def _ensure_artifact_scope(
        self,
        db_session: AsyncSession,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        conversation_id: Optional[uuid.UUID],
        agent_id: Optional[uuid.UUID],
    ) -> tuple[str, str, str]:
        if conversation_id is not None:
            resolved_agent_id = agent_id
            if resolved_agent_id is None:
                from saas_agent.domain.repositories import ConversationRepository

                conv = await ConversationRepository(db_session).get_conversation(
                    app_id=app_id,
                    conversation_id=conversation_id,
                    user_id=user_id,
                )
                resolved_agent_id = conv.agent_id
            binding = await self._session_adapter.ensure_session_for_conversation(
                db_session,
                app_id=app_id,
                user_id=user_id,
                conversation_id=conversation_id,
                agent_id=resolved_agent_id,
                force_rotate=False,
            )
            return binding.adk_app_name, binding.adk_user_id, binding.adk_session_id
        adk_app_name = format_adk_app_name(app_id, agent_id or uuid.UUID(int=0))
        adk_user_id = format_adk_user_id(app_id, user_id)
        return adk_app_name, adk_user_id, f"media_user_{user_id.hex[:12]}"

    async def generate_images(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        prompt: str,
        model: Optional[str] = None,
        size: str = "1024x1024",
        quality: Optional[str] = None,
        n: int = 1,
        reference_artifact_filenames: Optional[Sequence[str]] = None,
        conversation_id: Optional[uuid.UUID] = None,
        agent_id: Optional[uuid.UUID] = None,
        run_id: Optional[uuid.UUID] = None,
        tool_context: Optional[Any] = None,
        adk_scope: Optional[tuple[str, str, str]] = None,
    ) -> dict[str, Any]:
        if not prompt or not prompt.strip():
            raise DomainError("Image generation prompt must not be empty")
        model_key = (model or "").strip() or (self._settings.default_image_model or "").strip()
        if not model_key:
            raise DomainError("No default image model configured")
        task_id = uuid.uuid4()

        async with self._db.session(system=True) as sys_sess:
            await self.ensure_seeded(sys_sess)
            quote = await self._pricing.quote_price(
                sys_sess,
                app_id=app_id,
                model_key=model_key,
                modality="image",
                resolution=size,
                quality=quality,
                count=n,
            )
            bindings = await self._pricing.resolve_gateway_bindings(
                sys_sess, model_key=model_key, app_id=app_id
            )

        # Resolve candidate gateway channels in priority order (respecting App BYOK isolation)
        resolved_channels = await self._build_media_channels(
            app_id=app_id,
            modality="image",
            model_key=model_key,
            bindings=bindings,
        )
        ordered_channels = await self._order_channels_by_health(resolved_channels)
        primary_channel = ordered_channels[0]
        specs_json = {"size": size, "quality": quality, "n": n}

        # Resolve ADK artifact scope and optional reference images before calling upstream
        if adk_scope is not None:
            adk_app_name, adk_user_id, adk_session_id = adk_scope
        else:
            async with self._db.session(app_id=app_id) as db_sess:
                adk_app_name, adk_user_id, adk_session_id = await self._ensure_artifact_scope(
                    db_sess,
                    app_id=app_id,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    agent_id=agent_id,
                )

        ref_images: list[tuple[bytes, str, str]] = []
        for fname in reference_artifact_filenames or ():
            part = (
                await tool_context.load_artifact(filename=fname)
                if tool_context is not None
                else await self._artifact_service.load_artifact(
                    app_name=adk_app_name,
                    user_id=adk_user_id,
                    session_id=adk_session_id,
                    filename=fname,
                )
            )
            if part is None or part.inline_data is None or part.inline_data.data is None:
                raise ResourceNotFoundError("Artifact", fname)
            ref_images.append(
                (
                    bytes(part.inline_data.data),
                    fname,
                    part.inline_data.mime_type or "image/png",
                )
            )

        # Reserve credits & create task row atomically before external API call
        async with self._db.session(app_id=app_id) as db_sess:
            reservation = await self._credits.reserve_media_credits(
                db_sess,
                app_id=app_id,
                user_id=user_id,
                credits_required=quote.total_credits,
                reference_type="image_gen",
                reference_id=str(task_id),
                model_key=model_key,
                gateway_provider=primary_channel.gateway_provider,
                specs_json=specs_json,
                used_byok=primary_channel.used_byok,
                settings=self._settings,
            )
            task_row = MediaGenerationTaskModel(
                id=task_id,
                app_id=app_id,
                user_id=user_id,
                conversation_id=conversation_id,
                agent_id=agent_id,
                run_id=run_id,
                modality="image",
                model_key=model_key,
                gateway_provider=primary_channel.gateway_provider,
                upstream_model_name=primary_channel.upstream_model_name,
                status=MediaTaskStatus.PROCESSING.value,
                progress=10,
                request_specs={"prompt": prompt, **specs_json},
                pricing_snapshot=quote.to_snapshot(),
                reserved_credits=reservation.reserved_credits,
                reserved_app_micros=reservation.reserved_app_micros,
                credit_scope=reservation.credit_scope,
                used_byok=primary_channel.used_byok,
            )
            db_sess.add(task_row)
            await db_sess.flush()

        # Execute upstream generation with multi-gateway failover & cooldown
        generated_items = None
        used_channel = primary_channel
        attempts: list[dict[str, Any]] = []
        last_err: Optional[Exception] = None
        for ch in ordered_channels:
            attempt_start = time.monotonic()
            try:
                if ch.canonical_provider != "openai_images":
                    raise DomainError(f"Unsupported image gateway provider '{ch.gateway_provider}'")
                generated_items = await self._image_gw.generate_image(
                    api_base=ch.api_base,
                    api_key=ch.api_key,
                    model=ch.upstream_model_name,
                    prompt=prompt,
                    size=size,
                    quality=quality,
                    n=n,
                    reference_images=ref_images or None,
                    adapter_config=ch.adapter_config,
                    timeout=self._settings.image_request_timeout_seconds,
                    allow_private=bool(self._settings.allow_private_mcp_urls),
                )
                await self._record_gateway_success(ch.channel_id)
                attempts.append(
                    {
                        "channel_id": ch.channel_id,
                        "channel_name": ch.channel_name,
                        "gateway_provider": ch.gateway_provider,
                        "upstream_model_name": ch.upstream_model_name,
                        "ok": True,
                        "latency_ms": int((time.monotonic() - attempt_start) * 1000),
                    }
                )
                used_channel = ch
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_err = exc
                can_failover, should_cooldown = classify_media_gateway_error(exc)
                if should_cooldown:
                    await self._record_gateway_failure(ch.channel_id, str(exc))
                attempts.append(
                    {
                        "channel_id": ch.channel_id,
                        "channel_name": ch.channel_name,
                        "gateway_provider": ch.gateway_provider,
                        "upstream_model_name": ch.upstream_model_name,
                        "ok": False,
                        "latency_ms": int((time.monotonic() - attempt_start) * 1000),
                        "error": str(exc)[:300],
                        "cooldown_triggered": should_cooldown,
                    }
                )
                logger.warning(
                    "Image gateway '%s' (%s) failed for model '%s' (upstream='%s', failover=%s, cooldown=%s): %s",
                    ch.channel_id,
                    ch.gateway_provider,
                    model_key,
                    ch.upstream_model_name,
                    can_failover,
                    should_cooldown,
                    exc,
                )
                if not can_failover:
                    break

        if not generated_items:
            err_msg = str(last_err or "Image generation failed")
            async with self._db.session(app_id=app_id) as db_sess:
                row = await db_sess.scalar(
                    select(MediaGenerationTaskModel)
                    .where(MediaGenerationTaskModel.id == task_id)
                    .with_for_update()
                )
                if row is not None:
                    row.status = MediaTaskStatus.FAILED.value
                    row.error_code = "IMAGE_GENERATION_FAILED"
                    row.error_message = err_msg
                    row.request_specs = {
                        **(row.request_specs or {}),
                        "gateway_attempts": attempts,
                    }
                    row.completed_at = utcnow()
                await self._credits.refund_reservation(
                    db_sess,
                    app_id=app_id,
                    user_id=user_id,
                    credit_scope=reservation.credit_scope,
                    reserved_credits=reservation.reserved_credits,
                    reserved_app_micros=reservation.reserved_app_micros,
                    reference_type="image_gen",
                    reference_id=str(task_id),
                    model_key=model_key,
                    gateway_provider=primary_channel.gateway_provider,
                    specs_json=specs_json,
                    reason=f"Refund for failed image generation: {err_msg}",
                )
            raise DomainError(err_msg)

        # Persist generated images as ADK Artifacts
        saved_artifacts: list[dict[str, Any]] = []
        for idx, item in enumerate(generated_items):
            ext = "jpg" if "jpeg" in item.mime_type else ("webp" if "webp" in item.mime_type else "png")
            fname = f"img_{task_id.hex[:10]}_{idx}.{ext}"
            part = types.Part.from_bytes(data=item.data, mime_type=item.mime_type)
            if tool_context is not None:
                ver = await tool_context.save_artifact(filename=fname, artifact=part)
            else:
                ver = await self._artifact_service.save_artifact(
                    app_name=adk_app_name,
                    user_id=adk_user_id,
                    session_id=adk_session_id,
                    filename=fname,
                    artifact=part,
                    custom_metadata={"model_key": model_key, "task_id": str(task_id)},
                )
            signed_url = self.build_signed_media_url(
                app_id=app_id,
                user_id=user_id,
                adk_app_name=adk_app_name,
                adk_user_id=adk_user_id,
                adk_session_id=adk_session_id,
                filename=fname,
                version=ver,
            )
            saved_artifacts.append(
                {
                    "filename": fname,
                    "version": ver,
                    "mime_type": item.mime_type,
                    "media_url": signed_url,
                    "revised_prompt": item.revised_prompt,
                }
            )

        primary_art = saved_artifacts[0]
        async with self._db.session(app_id=app_id) as db_sess:
            row = await db_sess.scalar(
                select(MediaGenerationTaskModel)
                .where(MediaGenerationTaskModel.id == task_id)
                .with_for_update()
            )
            if row is not None:
                row.status = MediaTaskStatus.COMPLETED.value
                row.progress = 100
                row.gateway_provider = used_channel.gateway_provider
                row.upstream_model_name = used_channel.upstream_model_name
                row.request_specs = {
                    **(row.request_specs or {}),
                    "gateway_route": used_channel.to_route_snapshot(),
                    "gateway_attempts": attempts,
                }
                row.charged_credits = quote.total_credits
                row.artifact_filename = primary_art["filename"]
                row.artifact_version = primary_art["version"]
                row.completed_at = utcnow()
            await self._credits.commit_reservation(
                db_sess,
                app_id=app_id,
                user_id=user_id,
                credit_scope=reservation.credit_scope,
                reserved_credits=reservation.reserved_credits,
                reference_type="image_gen",
                reference_id=str(task_id),
                model_key=model_key,
                gateway_provider=used_channel.gateway_provider,
                specs_json=specs_json,
            )

        a2ui_ops = build_image_result_card(
            surface_id=f"media_img_{task_id.hex[:8]}",
            image_url=primary_art["media_url"],
            prompt=prompt,
            model_key=model_key,
            size=size,
            credits_charged=quote.total_credits,
            filename=primary_art["filename"],
            version=primary_art["version"],
            conversation_id=str(conversation_id) if conversation_id else None,
            protocol_version=self._settings.a2ui_default_protocol_version,
        )

        return {
            "status": "completed",
            "task_id": str(task_id),
            "model_key": model_key,
            "gateway_provider": used_channel.gateway_provider,
            "credits_charged": quote.total_credits,
            "filename": primary_art["filename"],
            "version": primary_art["version"],
            "media_url": primary_art["media_url"],
            "artifacts": saved_artifacts,
            "a2ui_operations": a2ui_ops,
        }

    async def _load_frame_artifact_bytes(
        self,
        *,
        artifact_filename: Optional[str],
        artifact_version: Optional[int],
        adk_scope: tuple[str, str, str],
        tool_context: Optional[Any],
    ) -> Optional[tuple[bytes, str, str]]:
        if not artifact_filename:
            return None
        adk_app_name, adk_user_id, adk_session_id = adk_scope
        part = (
            await tool_context.load_artifact(
                filename=artifact_filename, version=artifact_version
            )
            if tool_context is not None
            else await self._artifact_service.load_artifact(
                app_name=adk_app_name,
                user_id=adk_user_id,
                session_id=adk_session_id,
                filename=artifact_filename,
                version=artifact_version,
            )
        )
        if part is None or part.inline_data is None or part.inline_data.data is None:
            raise ResourceNotFoundError("Artifact", artifact_filename)
        return (
            bytes(part.inline_data.data),
            artifact_filename,
            part.inline_data.mime_type or "image/png",
        )

    async def _resolve_frame_url_for_channel(
        self,
        *,
        raw_url_or_none: Optional[str],
        artifact_payload: Optional[tuple[bytes, str, str]],
        api_base: str,
        api_key: str,
    ) -> Optional[str]:
        if raw_url_or_none and raw_url_or_none.strip():
            return raw_url_or_none.strip()
        if artifact_payload is None:
            return None
        img_bytes, artifact_filename, mime_type = artifact_payload
        try:
            return await self._video_gw.upload_image(
                api_base=api_base,
                api_key=api_key,
                data=img_bytes,
                filename=artifact_filename,
                mime_type=mime_type,
                allow_private=bool(self._settings.allow_private_mcp_urls),
            )
        except Exception as exc:
            logger.warning(
                "Media upload_image fallback to Data URI for '%s': %s",
                artifact_filename,
                exc,
            )
            b64 = base64.b64encode(img_bytes).decode("ascii")
            return f"data:{mime_type};base64,{b64}"

    async def _resolve_frame_image_url(
        self,
        *,
        raw_url_or_none: Optional[str],
        artifact_filename: Optional[str],
        artifact_version: Optional[int],
        api_base: str,
        api_key: str,
        adk_scope: tuple[str, str, str],
        tool_context: Optional[Any],
    ) -> Optional[str]:
        if raw_url_or_none and raw_url_or_none.strip():
            return raw_url_or_none.strip()
        artifact_payload = await self._load_frame_artifact_bytes(
            artifact_filename=artifact_filename,
            artifact_version=artifact_version,
            adk_scope=adk_scope,
            tool_context=tool_context,
        )
        return await self._resolve_frame_url_for_channel(
            raw_url_or_none=raw_url_or_none,
            artifact_payload=artifact_payload,
            api_base=api_base,
            api_key=api_key,
        )

    async def submit_video_task(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        prompt: str,
        model: Optional[str] = None,
        duration: int = 5,
        resolution: str = "768P",
        aspect_ratio: Optional[str] = "16:9",
        first_frame_url: Optional[str] = None,
        last_frame_url: Optional[str] = None,
        first_frame_artifact: Optional[str] = None,
        first_frame_version: Optional[int] = None,
        last_frame_artifact: Optional[str] = None,
        last_frame_version: Optional[int] = None,
        conversation_id: Optional[uuid.UUID] = None,
        agent_id: Optional[uuid.UUID] = None,
        run_id: Optional[uuid.UUID] = None,
        adk_invocation_id: Optional[str] = None,
        tool_call_id: Optional[str] = None,
        tool_context: Optional[Any] = None,
        adk_scope: Optional[tuple[str, str, str]] = None,
    ) -> dict[str, Any]:
        model_key = (model or "").strip() or (self._settings.default_video_model or "").strip()
        if not model_key:
            raise DomainError("No default video model configured")
        task_id = uuid.uuid4()

        async with self._db.session(system=True) as sys_sess:
            await self.ensure_seeded(sys_sess)
            model_spec = await self._pricing.get_model(
                sys_sess, model_key, app_id=app_id, expected_modality="video"
            )
            quote = await self._pricing.quote_price(
                sys_sess,
                app_id=app_id,
                model_key=model_key,
                modality="video",
                resolution=resolution,
                duration_seconds=duration,
            )
            bindings = await self._pricing.resolve_gateway_bindings(
                sys_sess, model_key=model_key, app_id=app_id
            )

        resolved_channels = await self._build_media_channels(
            app_id=app_id,
            modality="video",
            model_key=model_key,
            bindings=bindings,
        )
        ordered_channels = await self._order_channels_by_health(resolved_channels)
        primary_channel = ordered_channels[0]
        model_caps = dict(model_spec.capabilities or {})

        if adk_scope is not None:
            adk_app_name, adk_user_id, adk_session_id = adk_scope
        else:
            async with self._db.session(app_id=app_id) as db_sess:
                adk_app_name, adk_user_id, adk_session_id = await self._ensure_artifact_scope(
                    db_sess,
                    app_id=app_id,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    agent_id=agent_id,
                )

        # Read local frame artifact bytes once before credit reservation & failover loop
        first_frame_payload = await self._load_frame_artifact_bytes(
            artifact_filename=first_frame_artifact,
            artifact_version=first_frame_version,
            adk_scope=(adk_app_name, adk_user_id, adk_session_id),
            tool_context=tool_context,
        )
        last_frame_payload = await self._load_frame_artifact_bytes(
            artifact_filename=last_frame_artifact,
            artifact_version=last_frame_version,
            adk_scope=(adk_app_name, adk_user_id, adk_session_id),
            tool_context=tool_context,
        )

        # Validate canonical video params before reserving credits
        has_first_marker = bool(
            (first_frame_url and first_frame_url.strip()) or first_frame_payload is not None
        )
        has_last_marker = bool(
            (last_frame_url and last_frame_url.strip()) or last_frame_payload is not None
        )
        norm_dur, norm_res, norm_ratio = self._video_gw.validate_params(
            model=primary_channel.upstream_model_name,
            prompt=prompt,
            duration=duration,
            resolution=resolution,
            aspect_ratio=aspect_ratio,
            first_frame_image="__frame__" if has_first_marker else None,
            last_frame_image="__frame__" if has_last_marker else None,
            capabilities=model_caps,
        )
        specs_json = {
            "resolution": norm_res,
            "duration": norm_dur,
            "aspect_ratio": norm_ratio,
        }

        async with self._db.session(app_id=app_id) as db_sess:
            reservation = await self._credits.reserve_media_credits(
                db_sess,
                app_id=app_id,
                user_id=user_id,
                credits_required=quote.total_credits,
                reference_type="video_gen",
                reference_id=str(task_id),
                model_key=model_key,
                gateway_provider=primary_channel.gateway_provider,
                specs_json=specs_json,
                used_byok=primary_channel.used_byok,
                settings=self._settings,
            )
            task_row = MediaGenerationTaskModel(
                id=task_id,
                app_id=app_id,
                user_id=user_id,
                conversation_id=conversation_id,
                agent_id=agent_id,
                run_id=run_id,
                adk_invocation_id=adk_invocation_id,
                tool_call_id=tool_call_id,
                modality="video",
                model_key=model_key,
                gateway_provider=primary_channel.gateway_provider,
                upstream_model_name=primary_channel.upstream_model_name,
                status=MediaTaskStatus.SUBMITTED.value,
                progress=5,
                request_specs={
                    "prompt": prompt,
                    **specs_json,
                    "adk_scope": {
                        "adk_app_name": adk_app_name,
                        "adk_user_id": adk_user_id,
                        "adk_session_id": adk_session_id,
                    },
                },
                pricing_snapshot=quote.to_snapshot(),
                reserved_credits=reservation.reserved_credits,
                reserved_app_micros=reservation.reserved_app_micros,
                credit_scope=reservation.credit_scope,
                used_byok=primary_channel.used_byok,
            )
            db_sess.add(task_row)
            await db_sess.flush()

        upstream_task_id: Optional[str] = None
        winning_channel = primary_channel
        attempts: list[dict[str, Any]] = []
        last_err: Optional[Exception] = None

        for ch in ordered_channels:
            attempt_start = time.monotonic()
            try:
                resolved_first = await self._resolve_frame_url_for_channel(
                    raw_url_or_none=first_frame_url,
                    artifact_payload=first_frame_payload,
                    api_base=ch.api_base,
                    api_key=ch.api_key,
                )
                resolved_last = await self._resolve_frame_url_for_channel(
                    raw_url_or_none=last_frame_url,
                    artifact_payload=last_frame_payload,
                    api_base=ch.api_base,
                    api_key=ch.api_key,
                )
                webhook_base = (
                    f"{self._settings.apimart_webhook_base_url.rstrip('/')}/v1/webhooks/media/apimart"
                    if (
                        ch.allow_platform_webhook
                        and ch.canonical_provider == "openai_async_videos"
                        and self._settings.apimart_webhook_base_url
                        and not ch.used_byok
                    )
                    else None
                )
                if ch.canonical_provider == "openai_videos":
                    upstream_task_id = await self._openai_video_gw.submit_video(
                        api_base=ch.api_base,
                        api_key=ch.api_key,
                        model=ch.upstream_model_name,
                        prompt=prompt,
                        duration=norm_dur,
                        resolution=norm_res,
                        aspect_ratio=norm_ratio,
                        first_frame_image=resolved_first,
                        capabilities=model_caps,
                        adapter_config=ch.adapter_config,
                        allow_private=bool(self._settings.allow_private_mcp_urls),
                    )
                elif ch.canonical_provider == "openai_async_videos":
                    upstream_task_id = await self._video_gw.submit_video(
                        api_base=ch.api_base,
                        api_key=ch.api_key,
                        model=ch.upstream_model_name,
                        prompt=prompt,
                        duration=norm_dur,
                        resolution=norm_res,
                        aspect_ratio=norm_ratio,
                        first_frame_image=resolved_first,
                        last_frame_image=resolved_last,
                        webhook_base_url=webhook_base,
                        capabilities=model_caps,
                        adapter_config=ch.adapter_config,
                        allow_private=bool(self._settings.allow_private_mcp_urls),
                    )
                else:
                    raise DomainError(
                        f"Unsupported video gateway provider '{ch.gateway_provider}'"
                    )
                await self._record_gateway_success(ch.channel_id)
                attempts.append(
                    {
                        "channel_id": ch.channel_id,
                        "channel_name": ch.channel_name,
                        "gateway_provider": ch.gateway_provider,
                        "upstream_model_name": ch.upstream_model_name,
                        "ok": True,
                        "latency_ms": int((time.monotonic() - attempt_start) * 1000),
                    }
                )
                winning_channel = ch
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_err = exc
                can_failover, should_cooldown = classify_media_gateway_error(exc)
                if should_cooldown:
                    await self._record_gateway_failure(ch.channel_id, str(exc))
                attempts.append(
                    {
                        "channel_id": ch.channel_id,
                        "channel_name": ch.channel_name,
                        "gateway_provider": ch.gateway_provider,
                        "upstream_model_name": ch.upstream_model_name,
                        "ok": False,
                        "latency_ms": int((time.monotonic() - attempt_start) * 1000),
                        "error": str(exc)[:300],
                        "cooldown_triggered": should_cooldown,
                    }
                )
                logger.warning(
                    "Video gateway '%s' (%s) failed for model '%s' (upstream='%s', failover=%s, cooldown=%s): %s",
                    ch.channel_id,
                    ch.gateway_provider,
                    model_key,
                    ch.upstream_model_name,
                    can_failover,
                    should_cooldown,
                    exc,
                )
                if not can_failover:
                    break

        if not upstream_task_id:
            err_exc = last_err or DomainError("Video submission failed")
            async with self._db.session(app_id=app_id) as db_sess:
                row = await db_sess.scalar(
                    select(MediaGenerationTaskModel)
                    .where(MediaGenerationTaskModel.id == task_id)
                    .with_for_update()
                )
                if row is not None:
                    row.status = MediaTaskStatus.FAILED.value
                    row.error_code = "VIDEO_SUBMIT_FAILED"
                    row.error_message = str(err_exc)
                    row.request_specs = {
                        **(row.request_specs or {}),
                        "gateway_attempts": attempts,
                    }
                    row.completed_at = utcnow()
                await self._credits.refund_reservation(
                    db_sess,
                    app_id=app_id,
                    user_id=user_id,
                    credit_scope=reservation.credit_scope,
                    reserved_credits=reservation.reserved_credits,
                    reserved_app_micros=reservation.reserved_app_micros,
                    reference_type="video_gen",
                    reference_id=str(task_id),
                    model_key=model_key,
                    gateway_provider=primary_channel.gateway_provider,
                    specs_json=specs_json,
                    reason=f"Refund for failed video submission: {err_exc}",
                )
            raise err_exc

        async with self._db.session(app_id=app_id) as db_sess:
            row = await db_sess.scalar(
                select(MediaGenerationTaskModel)
                .where(MediaGenerationTaskModel.id == task_id)
                .with_for_update()
            )
            if row is not None:
                row.upstream_task_id = upstream_task_id
                row.gateway_provider = winning_channel.gateway_provider
                row.upstream_model_name = winning_channel.upstream_model_name
                row.status = MediaTaskStatus.PROCESSING.value
                row.progress = 10
                row.request_specs = {
                    **(row.request_specs or {}),
                    "gateway_route": winning_channel.to_route_snapshot(),
                    "gateway_attempts": attempts,
                }
                row.updated_at = utcnow()

        a2ui_ops = build_video_progress_card(
            surface_id=f"media_vid_{task_id.hex[:8]}",
            task_id=str(task_id),
            model_key=model_key,
            resolution=norm_res,
            duration=norm_dur,
            progress=10,
            reserved_credits=quote.total_credits,
            protocol_version=self._settings.a2ui_default_protocol_version,
        )

        return {
            "status": "pending",
            "task_id": str(task_id),
            "upstream_task_id": upstream_task_id,
            "model_key": model_key,
            "resolution": norm_res,
            "duration": norm_dur,
            "reserved_credits": quote.total_credits,
            "a2ui_operations": a2ui_ops,
        }

    def build_task_a2ui_card(self, task: MediaGenerationTaskModel) -> list[dict[str, Any]]:
        specs = dict(task.request_specs or {})
        prompt = str(specs.get("prompt") or "")
        resolution = str(specs.get("resolution") or "768P")
        duration = int(specs.get("duration") or 5)
        surface_id = f"media_vid_{task.id.hex[:8]}"

        if task.status == MediaTaskStatus.COMPLETED.value and task.artifact_filename:
            scope = dict(specs.get("adk_scope") or {})
            adk_app = str(
                scope.get("adk_app_name")
                or format_adk_app_name(task.app_id, task.agent_id or uuid.UUID(int=0))
            )
            adk_user = str(
                scope.get("adk_user_id")
                or format_adk_user_id(task.app_id, task.user_id)
            )
            adk_sess = str(scope.get("adk_session_id") or f"media_user_{task.user_id.hex[:12]}")
            signed_url = self.build_signed_media_url(
                app_id=task.app_id,
                user_id=task.user_id,
                adk_app_name=adk_app,
                adk_user_id=adk_user,
                adk_session_id=adk_sess,
                filename=task.artifact_filename,
                version=int(task.artifact_version or 0),
            )
            return build_video_completed_card(
                surface_id=surface_id,
                task_id=str(task.id),
                video_url=signed_url,
                prompt=prompt,
                model_key=task.model_key,
                resolution=resolution,
                duration=duration,
                credits_charged=int(task.charged_credits or task.reserved_credits),
                filename=task.artifact_filename,
                version=int(task.artifact_version or 0),
                conversation_id=str(task.conversation_id) if task.conversation_id else None,
                protocol_version=self._settings.a2ui_default_protocol_version,
            )
        if task.status in (MediaTaskStatus.FAILED.value, MediaTaskStatus.CANCELLED.value):
            return build_video_failed_card(
                surface_id=surface_id,
                task_id=str(task.id),
                model_key=task.model_key,
                error_message=task.error_message or "视频生成未完成",
                refunded_credits=int(task.reserved_credits),
                status_label="已取消" if task.status == MediaTaskStatus.CANCELLED.value else "生成失败",
                protocol_version=self._settings.a2ui_default_protocol_version,
            )
        return build_video_progress_card(
            surface_id=surface_id,
            task_id=str(task.id),
            model_key=task.model_key,
            resolution=resolution,
            duration=duration,
            progress=int(task.progress or 10),
            reserved_credits=int(task.reserved_credits),
            protocol_version=self._settings.a2ui_default_protocol_version,
        )

    async def _resolve_polling_channel(
        self,
        *,
        task_app_id: uuid.UUID,
        model_key: str,
        gateway_provider: str,
        gateway_route: Optional[dict[str, Any]],
    ) -> tuple[str, str, str, dict[str, Any]]:
        """Resolve exact `(canonical_provider, api_base, api_key, adapter_config)` for sticky video polling."""
        route = dict(gateway_route or {})
        canonical_gw = normalize_media_gateway_provider(
            str(route.get("gateway_provider") or gateway_provider)
        )
        route_source = str(route.get("source") or "").strip()

        # 1. Sticky platform fallback entry (even if later disabled so in-flight jobs complete)
        if route_source == "platform_fallback" and route.get("fallback_id"):
            fb_id = str(route["fallback_id"]).strip()
            for entry in getattr(self._settings, "video_gateway_fallbacks", None) or []:
                if isinstance(entry, dict) and str(entry.get("id") or "").strip() == fb_id:
                    fb_base = str(entry.get("api_base") or route.get("api_base") or "").strip().rstrip("/")
                    fb_key = str(entry.get("api_key") or "").strip()
                    fb_canon = normalize_media_gateway_provider(
                        str(entry.get("gateway_provider") or canonical_gw)
                    )
                    fb_adapter = dict(entry.get("adapter_config") or route.get("adapter_config") or {})
                    if fb_base and fb_key:
                        return fb_canon, fb_base, fb_key, fb_adapter
                    break
            raise DomainError(
                f"Video fallback gateway '{fb_id}' is missing or has no API key; cannot poll in-flight task"
            )

        # 2. Sticky platform primary gateway
        if route_source == "platform_primary":
            route_base = str(route.get("api_base") or "").strip().rstrip("/") or None
            poll_base, poll_key, _ = await self._resolve_gateway_credentials(
                app_id=task_app_id,
                gateway_provider=canonical_gw,
                credential_provider=None,
                binding_api_base=route_base,
                model_key=model_key,
                require_byok=False,
            )
            return canonical_gw, poll_base, poll_key, dict(route.get("adapter_config") or {})

        # 3. Sticky DB binding (App-private or platform binding)
        binding_id_raw = route.get("binding_id")
        if binding_id_raw:
            try:
                binding_uuid = uuid.UUID(str(binding_id_raw))
            except (TypeError, ValueError):
                binding_uuid = None
            if binding_uuid is not None:
                async with self._db.session(system=True) as sys_sess:
                    exact_binding = await sys_sess.scalar(
                        select(MediaGatewayBindingModel).where(
                            MediaGatewayBindingModel.id == binding_uuid
                        )
                    )
                if exact_binding is not None:
                    poll_base, poll_key, _ = await self._resolve_gateway_credentials(
                        app_id=task_app_id,
                        gateway_provider=exact_binding.gateway_provider,
                        credential_provider=exact_binding.credential_provider,
                        binding_api_base=str(route.get("api_base") or exact_binding.api_base or "").strip() or None,
                        model_key=model_key,
                        require_byok=(exact_binding.app_id is not None),
                    )
                    exact_canon = normalize_media_gateway_provider(exact_binding.gateway_provider)
                    exact_adapter = dict(
                        getattr(exact_binding, "adapter_config", None)
                        or route.get("adapter_config")
                        or {}
                    )
                    return exact_canon, poll_base, poll_key, exact_adapter

        # 4. Legacy fallback for tasks created before sticky gateway_route metadata existed
        async with self._db.session(system=True) as sys_sess:
            bindings = await self._pricing.resolve_gateway_bindings(
                sys_sess, model_key=model_key, app_id=task_app_id
            )
            binding = next(
                (
                    b
                    for b in bindings
                    if normalize_media_gateway_provider(b.gateway_provider) == canonical_gw
                ),
                bindings[0],
            )
        poll_base, poll_key, _ = await self._resolve_gateway_credentials(
            app_id=task_app_id,
            gateway_provider=gateway_provider,
            credential_provider=binding.credential_provider,
            binding_api_base=binding.api_base,
            model_key=model_key,
            require_byok=(binding.app_id is not None),
        )
        return canonical_gw, poll_base, poll_key, dict(getattr(binding, "adapter_config", None) or {})

    async def sync_and_finalize_video_task(
        self,
        *,
        task_id: uuid.UUID,
        app_id: Optional[uuid.UUID] = None,
        parsed_result: Optional[VideoTaskResult] = None,
    ) -> MediaGenerationTaskModel:
        """Query or apply upstream task result, persist MP4 artifact, settle credits, and resume paused LRO Run."""
        async with self._db.session(system=True) as db_sess:
            task = await db_sess.scalar(
                select(MediaGenerationTaskModel).where(MediaGenerationTaskModel.id == task_id)
            )
            if task is None:
                raise ResourceNotFoundError("MediaGenerationTask", str(task_id))
            if app_id is not None and task.app_id != app_id:
                raise ResourceNotFoundError("MediaGenerationTask", str(task_id))
            if task.status in (
                MediaTaskStatus.COMPLETED.value,
                MediaTaskStatus.FAILED.value,
                MediaTaskStatus.CANCELLED.value,
            ):
                return task
            task_app_id = task.app_id
            task_model_key = task.model_key
            gateway_provider = task.gateway_provider
            upstream_task_id = task.upstream_task_id
            created_at = task.created_at
            gateway_route = dict((task.request_specs or {}).get("gateway_route") or {})

        # Fetch live status outside DB lock if caller didn't supply webhook payload
        result = parsed_result
        canonical_poll_gw = normalize_media_gateway_provider(
            str(gateway_route.get("gateway_provider") or gateway_provider)
        )
        poll_api_base: Optional[str] = None
        poll_api_key: Optional[str] = None
        if result is None:
            if not upstream_task_id:
                return task
            elapsed = (utcnow() - created_at).total_seconds()
            if elapsed > float(self._settings.media_task_timeout_seconds):
                result = VideoTaskResult(
                    upstream_task_id=upstream_task_id,
                    status="failed",
                    progress=100,
                    error_code="MEDIA_TASK_TIMEOUT",
                    error_message=f"Video generation timed out after {self._settings.media_task_timeout_seconds}s",
                )
            else:
                (
                    canonical_poll_gw,
                    poll_api_base,
                    poll_api_key,
                    adapter_cfg,
                ) = await self._resolve_polling_channel(
                    task_app_id=task_app_id,
                    model_key=task_model_key,
                    gateway_provider=gateway_provider,
                    gateway_route=gateway_route,
                )
                if canonical_poll_gw == "openai_videos":
                    result = await self._openai_video_gw.query_task(
                        api_base=poll_api_base,
                        api_key=poll_api_key,
                        task_id=upstream_task_id,
                        adapter_config=adapter_cfg,
                        allow_private=bool(self._settings.allow_private_mcp_urls),
                    )
                else:
                    result = await self._video_gw.query_task(
                        api_base=poll_api_base,
                        api_key=poll_api_key,
                        task_id=upstream_task_id,
                        adapter_config=adapter_cfg,
                        allow_private=bool(self._settings.allow_private_mcp_urls),
                    )

        # If completed, download MP4 & save artifact before taking the final row lock
        downloaded_bytes: Optional[bytes] = None
        downloaded_mime = "video/mp4"
        if result.status == "completed":
            if not result.video_urls:
                result = VideoTaskResult(
                    upstream_task_id=result.upstream_task_id,
                    status="failed",
                    progress=100,
                    error_code="EMPTY_VIDEO_URL",
                    error_message="Upstream reported completed without a video URL",
                )
            else:
                if canonical_poll_gw == "openai_videos":
                    if not poll_api_base or not poll_api_key:
                        _, poll_api_base, poll_api_key, _ = await self._resolve_polling_channel(
                            task_app_id=task_app_id,
                            model_key=task_model_key,
                            gateway_provider=gateway_provider,
                            gateway_route=gateway_route,
                        )
                    downloaded_bytes, downloaded_mime = await self._openai_video_gw.download_video_bytes(
                        url=result.video_urls[0],
                        api_key=poll_api_key,
                        api_base=poll_api_base,
                        allow_private=bool(self._settings.allow_private_mcp_urls),
                    )
                else:
                    downloaded_bytes, downloaded_mime = await self._video_gw.download_video_bytes(
                        url=result.video_urls[0],
                        allow_private=bool(self._settings.allow_private_mcp_urls),
                    )

        resume_payload: Optional[tuple[uuid.UUID, uuid.UUID, uuid.UUID, str, dict[str, Any]]] = None

        async with self._db.session(app_id=task_app_id) as db_sess:
            row = await db_sess.scalar(
                select(MediaGenerationTaskModel)
                .where(MediaGenerationTaskModel.id == task_id)
                .with_for_update()
            )
            if row is None:
                raise ResourceNotFoundError("MediaGenerationTask", str(task_id))
            if row.status in (
                MediaTaskStatus.COMPLETED.value,
                MediaTaskStatus.FAILED.value,
                MediaTaskStatus.CANCELLED.value,
            ):
                return row

            if result.status in ("submitted", "pending", "processing"):
                row.status = MediaTaskStatus.PROCESSING.value
                row.progress = max(int(row.progress or 0), int(result.progress or 10))
                row.updated_at = utcnow()
                await db_sess.flush()
                return row

            specs = dict(row.request_specs or {})
            scope = dict(specs.get("adk_scope") or {})
            adk_app = str(
                scope.get("adk_app_name")
                or format_adk_app_name(row.app_id, row.agent_id or uuid.UUID(int=0))
            )
            adk_user = str(
                scope.get("adk_user_id")
                or format_adk_user_id(row.app_id, row.user_id)
            )
            adk_sess = str(scope.get("adk_session_id") or f"media_user_{row.user_id.hex[:12]}")

            if result.status == "completed" and downloaded_bytes is not None:
                fname = f"video_{row.id.hex[:10]}.mp4"
                ver = await self._artifact_service.save_artifact(
                    app_name=adk_app,
                    user_id=adk_user,
                    session_id=adk_sess,
                    filename=fname,
                    artifact=types.Part.from_bytes(
                        data=downloaded_bytes, mime_type=downloaded_mime
                    ),
                    custom_metadata={"model_key": row.model_key, "task_id": str(row.id)},
                )
                row.status = MediaTaskStatus.COMPLETED.value
                row.progress = 100
                row.artifact_filename = fname
                row.artifact_version = ver
                row.upstream_result_url = result.video_urls[0] if result.video_urls else None
                row.upstream_cost_usd = result.cost
                row.charged_credits = int(
                    row.reserved_credits
                    or (row.pricing_snapshot or {}).get("total_credits")
                    or 0
                )
                row.completed_at = utcnow()
                row.updated_at = utcnow()
                await self._credits.commit_reservation(
                    db_sess,
                    app_id=row.app_id,
                    user_id=row.user_id,
                    credit_scope=row.credit_scope,
                    reserved_credits=int(row.reserved_credits),
                    reference_type="video_gen",
                    reference_id=str(row.id),
                    model_key=row.model_key,
                    gateway_provider=row.gateway_provider,
                    specs_json=specs,
                )
                signed_url = self.build_signed_media_url(
                    app_id=row.app_id,
                    user_id=row.user_id,
                    adk_app_name=adk_app,
                    adk_user_id=adk_user,
                    adk_session_id=adk_sess,
                    filename=fname,
                    version=ver,
                )
                a2ui_ops = self.build_task_a2ui_card(row)
                fn_payload = {
                    "status": "completed",
                    "task_id": str(row.id),
                    "model_key": row.model_key,
                    "filename": fname,
                    "version": ver,
                    "media_url": signed_url,
                    "credits_charged": int(row.charged_credits),
                    "a2ui_operations": a2ui_ops,
                }
            else:
                final_st = (
                    MediaTaskStatus.CANCELLED.value
                    if result.status == "cancelled"
                    else MediaTaskStatus.FAILED.value
                )
                err_msg = result.error_message or "Video generation failed"
                row.status = final_st
                row.progress = 100
                row.error_code = result.error_code or "VIDEO_GENERATION_FAILED"
                row.error_message = err_msg
                row.charged_credits = 0
                row.completed_at = utcnow()
                row.updated_at = utcnow()
                await self._credits.refund_reservation(
                    db_sess,
                    app_id=row.app_id,
                    user_id=row.user_id,
                    credit_scope=row.credit_scope,
                    reserved_credits=int(row.reserved_credits),
                    reserved_app_micros=int(row.reserved_app_micros),
                    reference_type="video_gen",
                    reference_id=str(row.id),
                    model_key=row.model_key,
                    gateway_provider=row.gateway_provider,
                    specs_json=specs,
                    reason=f"Refund for video task {final_st}: {err_msg}",
                )
                a2ui_ops = self.build_task_a2ui_card(row)
                fn_payload = {
                    "status": final_st,
                    "task_id": str(row.id),
                    "model_key": row.model_key,
                    "error": err_msg,
                    "refunded_credits": int(row.reserved_credits),
                    "a2ui_operations": a2ui_ops,
                }

            if row.run_id and row.tool_call_id:
                run_obj = await db_sess.scalar(
                    select(RunModel).where(RunModel.id == row.run_id)
                )
                if run_obj is not None and run_obj.status == RunStatus.PAUSED.value:
                    resume_payload = (
                        row.app_id,
                        row.user_id,
                        row.run_id,
                        row.tool_call_id,
                        fn_payload,
                    )
            await db_sess.flush()

        # Schedule ADK LRO resume strictly AFTER DB transaction commits!
        if resume_payload is not None and self._coordinator is not None:
            r_app_id, r_user_id, r_run_id, r_tool_call_id, fn_payload = resume_payload
            try:
                await self._coordinator.resume_paused_run(
                    app_id=r_app_id,
                    user_id=r_user_id,
                    run_id=r_run_id,
                    confirmed=fn_payload.get("status") == "completed",
                    payload=fn_payload,
                    tool_call_id=r_tool_call_id,
                    resume_status="resolved",
                )
            except Exception as exc:
                logger.warning(
                    "Failed resuming paused Run '%s' for media task '%s': %s",
                    r_run_id,
                    task_id,
                    exc,
                )
        return row

    async def cancel_video_task(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        task_id: uuid.UUID,
    ) -> MediaGenerationTaskModel:
        return await self.sync_and_finalize_video_task(
            task_id=task_id,
            app_id=app_id,
            parsed_result=VideoTaskResult(
                upstream_task_id=str(task_id),
                status="cancelled",
                progress=100,
                error_code="USER_CANCELLED",
                error_message="用户已取消视频生成任务，预扣积分已退回。",
            ),
        )
