"""LLM multi-gateway health tracker, circuit-breaker cooldown, and error classification."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import re
import sys
import time
from typing import Any, Optional

import httpx

from saas_agent.config import Settings
from saas_agent.domain.exceptions import (
    AuthenticationError,
    PermissionDeniedError,
    ResourceNotFoundError,
)
from saas_agent.infra.redis_client import RedisManager

logger = logging.getLogger(__name__)

LLM_COOLDOWN_KEY_PREFIX = "agui:llm_gw:cooldown:"

_COOLDOWN_STATUS_CODES = frozenset(
    {401, 403, 408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 529}
)

_NON_FAILOVER_MARKERS = (
    "content_policy_violation",
    "safety system",
    "content policy",
    "moderation_blocked",
    "prohibited content",
    "sensitive content",
    "context_length_exceeded",
    "maximum context length",
    "invalid_schema",
    "审核未通过",
    "内容安全",
    "违规内容",
)

_AVAILABILITY_COOLDOWN_MARKERS = (
    "no available",
    "temporarily unavailable",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
    "timed out",
    "timeout",
    "rate limit",
    "too many requests",
    "overloaded",
    "insufficient_quota",
    "billing_hard_limit_reached",
    "quota",
    "upstream",
    "http/2 stream",
    "stream failed",
    "stream closed",
    "connection reset",
    "connection refused",
    "broken pipe",
    "unexpected eof",
)

_MODEL_NOT_FOUND_MARKERS = (
    "model_not_found",
    "does not exist",
    "not supported",
    "unknown model",
)

_SDK_COOLDOWN_EXC_NAMES = (
    "APIConnectionError",
    "APITimeoutError",
    "RateLimitError",
    "AuthenticationError",
    "PermissionDeniedError",
    "InternalServerError",
    "ServiceUnavailableError",
)

_HTTP_STATUS_IN_MSG_RE = re.compile(
    r"(?:status[=:\s]+|code[=:\s]+|error\s+code:\s*|http\s+)(401|403|404|408|429|500|502|503|504|520|521|522|523|524|529)(?:\D|$)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class LlmGatewayEndpoint:
    """Resolved LLM gateway endpoint candidate in a failover pool."""

    channel_id: str
    channel_name: str
    source: str  # platform_primary | platform_fallback | app_credential | explicit
    provider: str
    api_key: Optional[str]
    api_base: Optional[str]
    upstream_model_name: str
    priority: int = 100
    fallback_id: Optional[str] = None
    credential_id: Optional[str] = None
    used_byok: bool = False


class ProviderCredentialsMap(dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]]):
    """Backward-compatible `(provider, model) -> (api_key, api_base)` dict carrying full failover pools."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.gateway_pools: dict[tuple[str, Optional[str]], list[LlmGatewayEndpoint]] = {}

    def set_pool(
        self,
        provider: str,
        model_name: Optional[str],
        endpoints: Sequence[LlmGatewayEndpoint],
    ) -> None:
        self.gateway_pools[(provider, model_name)] = list(endpoints)

    def get_pool(
        self,
        provider: str,
        model_name: Optional[str] = None,
    ) -> list[LlmGatewayEndpoint]:
        if not self.gateway_pools:
            return []
        from saas_agent.agent_runtime.model_router import normalize_provider_name

        norm_prov = normalize_provider_name(provider)
        for cand_key in (
            (provider, model_name),
            (norm_prov, model_name),
            (provider, None),
            (norm_prov, None),
        ):
            pool = self.gateway_pools.get(cand_key)
            if pool:
                return list(pool)
        for (cp, cm), pool in self.gateway_pools.items():
            if normalize_provider_name(cp) == norm_prov and (cm is None or cm == model_name) and pool:
                return list(pool)
        return []


def extract_llm_error_status_code(exc: BaseException) -> Optional[int]:
    """Extract an HTTP status code from heterogeneous LLM SDK exceptions."""
    for attr in ("status_code", "code"):
        raw = getattr(exc, attr, None)
        if isinstance(raw, int) and not isinstance(raw, bool) and 100 <= raw <= 599:
            return raw

    resp = getattr(exc, "response", None)
    if resp is not None:
        raw_resp_status = getattr(resp, "status_code", None)
        if (
            isinstance(raw_resp_status, int)
            and not isinstance(raw_resp_status, bool)
            and 100 <= raw_resp_status <= 599
        ):
            return raw_resp_status

    body = getattr(exc, "body", None)
    if isinstance(body, Mapping):
        for key in ("status_code", "status"):
            raw_b = body.get(key)
            if isinstance(raw_b, int) and not isinstance(raw_b, bool) and 100 <= raw_b <= 599:
                return raw_b
        err_obj = body.get("error")
        if isinstance(err_obj, Mapping):
            for key in ("status_code", "code"):
                raw_e = err_obj.get(key)
                if isinstance(raw_e, int) and not isinstance(raw_e, bool) and 100 <= raw_e <= 599:
                    return raw_e

    msg_match = _HTTP_STATUS_IN_MSG_RE.search(str(exc or ""))
    if msg_match:
        return int(msg_match.group(1))
    return None


def classify_llm_gateway_error(exc: BaseException) -> tuple[bool, bool]:
    """Classify an LLM exception into `(can_failover, should_cooldown)`."""
    if isinstance(exc, (asyncio.CancelledError, GeneratorExit, KeyboardInterrupt)):
        return False, False

    if isinstance(exc, (PermissionDeniedError, ResourceNotFoundError, AuthenticationError)):
        return False, False

    litellm_mod = sys.modules.get("litellm")
    litellm_excs = getattr(litellm_mod, "exceptions", None) if litellm_mod is not None else None
    resp_val_err = getattr(litellm_excs, "APIResponseValidationError", None) if litellm_excs is not None else None
    if isinstance(resp_val_err, type) and isinstance(exc, resp_val_err):
        # LiteLLM hard-codes status_code=500 after a real response arrived; do not retry/double-bill.
        return False, False

    body = getattr(exc, "body", None)
    err_type = ""
    err_code = str(getattr(exc, "code", None) or "").strip().lower()
    if isinstance(body, Mapping):
        err_type = str(body.get("type") or "").strip().lower()
        if not err_code and body.get("code") is not None:
            err_code = str(body.get("code") or "").strip().lower()
        inner_err = body.get("error")
        if isinstance(inner_err, Mapping):
            err_type = err_type or str(inner_err.get("type") or "").strip().lower()
            err_code = err_code or str(inner_err.get("code") or "").strip().lower()

    msg = str(exc or "").lower()
    combined = f"{err_type} {err_code} {msg}"

    has_availability_marker = any(m in combined for m in _AVAILABILITY_COOLDOWN_MARKERS)

    if any(m in combined for m in _NON_FAILOVER_MARKERS):
        return False, False

    if "invalid_request_error" in combined and not has_availability_marker:
        return False, False

    status_code = extract_llm_error_status_code(exc)
    if status_code in _COOLDOWN_STATUS_CODES:
        return True, True
    if status_code is not None and status_code >= 500:
        return True, True

    if isinstance(exc, (httpx.HTTPError, TimeoutError, ConnectionError, OSError)):
        return True, True

    exc_name = type(exc).__name__
    if any(marker in exc_name for marker in _SDK_COOLDOWN_EXC_NAMES):
        return True, True

    if has_availability_marker:
        return True, True

    if status_code == 404 or any(m in combined for m in _MODEL_NOT_FOUND_MARKERS):
        return True, False

    return False, False


class LlmGatewayHealthTracker:
    """Tracks per-channel LLM gateway circuit-breaker cooldowns in Redis (with local fallback)."""

    def __init__(
        self,
        *,
        redis_manager: Optional[RedisManager] = None,
        settings: Settings,
    ) -> None:
        self._redis = redis_manager
        self._settings = settings
        self._local_cooldowns: dict[str, dict[str, Any]] = {}

    def get_cooldown_seconds(self) -> int:
        return max(0, int(getattr(self._settings, "llm_gateway_cooldown_seconds", 60) or 0))

    async def _get_cooldown_state(self, channel_id: str) -> Optional[dict[str, Any]]:
        now_ts = time.time()
        if self._redis is not None:
            try:
                raw = await self._redis.client.get(f"{LLM_COOLDOWN_KEY_PREFIX}{channel_id}")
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
                logger.warning("Failed reading LLM gateway cooldown for '%s'", channel_id, exc_info=True)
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

    async def reset_health(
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
                    keys = [f"{LLM_COOLDOWN_KEY_PREFIX}{cid}" for cid in targets]
                    redis_deleted = await self._redis.client.delete(*keys)
                    cleared = max(cleared, int(redis_deleted or 0))
                except Exception:
                    logger.warning("Failed resetting LLM gateway health keys", exc_info=True)
            return cleared

        cleared = len(self._local_cooldowns)
        self._local_cooldowns.clear()
        if self._redis is not None:
            try:
                keys_to_del: list[Any] = []
                async for key in self._redis.client.scan_iter(match=f"{LLM_COOLDOWN_KEY_PREFIX}*"):
                    keys_to_del.append(key)
                if keys_to_del:
                    redis_deleted = await self._redis.client.delete(*keys_to_del)
                    cleared = max(cleared, int(redis_deleted or 0))
            except Exception:
                logger.warning("Failed scanning/clearing LLM gateway cooldown keys", exc_info=True)
        return cleared

    async def record_success(self, channel_id: str) -> None:
        self._local_cooldowns.pop(channel_id, None)
        if self._redis is not None:
            try:
                await self._redis.client.delete(f"{LLM_COOLDOWN_KEY_PREFIX}{channel_id}")
            except Exception:
                logger.warning("Failed clearing LLM gateway cooldown on success", exc_info=True)

    async def record_failure(self, channel_id: str, error_message: str) -> None:
        cooldown_secs = self.get_cooldown_seconds()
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
                    f"{LLM_COOLDOWN_KEY_PREFIX}{channel_id}",
                    json.dumps(payload),
                    ex=cooldown_secs,
                )
            except Exception:
                logger.warning("Failed writing LLM gateway cooldown for '%s'", channel_id, exc_info=True)

    async def order_endpoints_by_health(
        self,
        endpoints: Sequence[LlmGatewayEndpoint],
    ) -> list[tuple[int, LlmGatewayEndpoint]]:
        indexed = list(enumerate(endpoints))
        if len(indexed) <= 1 or self.get_cooldown_seconds() <= 0:
            return indexed
        healthy: list[tuple[int, LlmGatewayEndpoint]] = []
        cooling_down: list[tuple[float, int, LlmGatewayEndpoint]] = []
        for idx, ep in indexed:
            state = await self._get_cooldown_state(ep.channel_id)
            if state is None:
                healthy.append((idx, ep))
            else:
                cooling_down.append((float(state.get("cooldown_until") or 0), idx, ep))
        if not cooling_down:
            return healthy
        cooling_down.sort(key=lambda item: (item[0], item[1]))
        return healthy + [(idx, ep) for _, idx, ep in cooling_down]


_TRACKERS_BY_SETTINGS_ID: dict[int, LlmGatewayHealthTracker] = {}


def register_llm_health_tracker(settings: Settings, tracker: LlmGatewayHealthTracker) -> None:
    """Bind a Redis-backed `LlmGatewayHealthTracker` to a runtime `Settings` object."""
    _TRACKERS_BY_SETTINGS_ID[id(settings)] = tracker


def unregister_llm_health_tracker(settings: Settings) -> None:
    """Unbind any `LlmGatewayHealthTracker` associated with `settings`."""
    _TRACKERS_BY_SETTINGS_ID.pop(id(settings), None)


def get_llm_health_tracker(settings: Settings) -> LlmGatewayHealthTracker:
    """Return the registered tracker for `settings` or lazily create an in-process tracker."""
    tracker = _TRACKERS_BY_SETTINGS_ID.get(id(settings))
    if tracker is None:
        tracker = LlmGatewayHealthTracker(settings=settings)
        _TRACKERS_BY_SETTINGS_ID[id(settings)] = tracker
    return tracker
