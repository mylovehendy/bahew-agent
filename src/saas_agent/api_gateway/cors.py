"""Dynamic two-tier CORS manager and pure ASGI middleware.

Supports:
- Global baseline `SAAS_AGENT_CORS_ALLOW_ORIGINS` (`.env`), applicable to both
  platform control-plane and runtime endpoints.
- Per-App dynamic runtime whitelist stored in `apps.settings`:
  - `cors_allow_origins`: explicit `http(s)` origin list (no wildcards).
  - `cors_allow_localhost`: boolean allowing loopback dev origins
    (`localhost`, `127.0.0.1`, `[::1]` on any valid port).

Security guarantees:
- Per-App origins never apply to platform-only paths (`/v1/platform/*`,
  `/v1/apps` bootstrap/list, `/admin/*`, `/metrics`) or platform-plane requests.
- On authenticated runtime requests (`request.state.cors_app_id` set), an origin
  is only allowed if globally permitted or permitted for that specific App.
- Pure ASGI middleware with zero response-body buffering (safe for SSE streams).
- Multi-replica consistency via Redis Pub/Sub reload broadcasts.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
import json
import logging
from typing import Any, Literal, Optional
from urllib.parse import urlsplit
import uuid

from sqlalchemy import delete, select
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError
from saas_agent.domain.models import (
    AppModel,
    AppStatus,
    PlatformGatewaySettingModel,
    utcnow,
)
from saas_agent.infra.database import DatabaseManager
from saas_agent.infra.redis_client import RedisManager

logger = logging.getLogger(__name__)

PLATFORM_CORS_SETTING_KEY = "platform_cors_allow_origins"
PLATFORM_CORS_SETTING_CATEGORY = "cors"
MAX_APP_CORS_ORIGINS = 50
MAX_GLOBAL_CORS_ORIGINS = 100
CORS_ALLOW_METHODS = ("DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT")
CORS_DEFAULT_ALLOW_HEADERS = (
    "Authorization",
    "Content-Type",
    "Idempotency-Key",
    "Last-Event-ID",
    "X-API-Key",
    "X-User-Id",
    "X-User-Sub",
    "X-App-Id",
    "X-App-Slug",
    "X-Request-Id",
)
CORS_EXPOSE_HEADERS = ("X-Run-Id", "X-Conversation-Id", "X-Request-Id")
CORS_MAX_AGE_SECONDS = 600
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _has_control_or_whitespace(value: str) -> bool:
    return any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def normalize_cors_origin(raw: Any, *, allow_wildcard: bool = False) -> str:
    """Validate and canonicalize a CORS origin string."""
    if not isinstance(raw, str):
        raise DomainError("CORS origin must be a string")
    cleaned = raw.strip()
    if not cleaned:
        raise DomainError("CORS origin must not be empty")
    if _has_control_or_whitespace(cleaned):
        raise DomainError(f"Invalid CORS origin '{cleaned}': whitespace/control characters are not allowed")
    if cleaned == "*":
        if allow_wildcard:
            return "*"
        raise DomainError("Per-app cors_allow_origins cannot contain wildcard '*'")
    if "*" in cleaned:
        raise DomainError(f"Invalid CORS origin '{cleaned}': wildcard patterns are not allowed")

    cleaned = cleaned.rstrip("/")
    parsed = urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise DomainError(f"Invalid CORS origin '{cleaned}': scheme must be http or https")
    if parsed.username is not None or parsed.password is not None:
        raise DomainError(f"Invalid CORS origin '{cleaned}': credentials are not allowed")
    if parsed.path != "" or parsed.query != "" or parsed.fragment != "":
        raise DomainError(
            f"Invalid CORS origin '{cleaned}': path, query, and fragment are not allowed"
        )
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        raise DomainError(f"Invalid CORS origin '{cleaned}': missing hostname")
    try:
        port = parsed.port
    except ValueError as exc:
        raise DomainError(f"Invalid CORS origin '{cleaned}': invalid port") from exc
    if port is not None and not (1 <= port <= 65535):
        raise DomainError(f"Invalid CORS origin '{cleaned}': port must be between 1 and 65535")

    host_str = f"[{hostname}]" if ":" in hostname else hostname
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return f"{scheme}://{host_str}"
    return f"{scheme}://{host_str}:{port}"


def validate_app_cors_origins(raw: Any) -> list[str]:
    """Validate and deduplicate per-App `settings.cors_allow_origins`."""
    if not isinstance(raw, list):
        raise DomainError("settings.cors_allow_origins must be a list of origin strings")
    if len(raw) > MAX_APP_CORS_ORIGINS:
        raise DomainError(
            f"settings.cors_allow_origins cannot exceed {MAX_APP_CORS_ORIGINS} entries"
        )
    result: list[str] = []
    seen: set[str] = set()
    for item in raw:
        normalized = normalize_cors_origin(item, allow_wildcard=False)
        if normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


def validate_app_cors_allow_localhost(raw: Any) -> bool:
    """Validate per-App `settings.cors_allow_localhost`."""
    if not isinstance(raw, bool):
        raise DomainError("settings.cors_allow_localhost must be a boolean")
    return raw


def validate_global_cors_origins(raw: Any) -> list[str]:
    """Validate and deduplicate global `SAAS_AGENT_CORS_ALLOW_ORIGINS` override list."""
    if not isinstance(raw, list):
        raise DomainError("origins must be a list of origin strings")
    if len(raw) > MAX_GLOBAL_CORS_ORIGINS:
        raise DomainError(
            f"Global cors allow origins cannot exceed {MAX_GLOBAL_CORS_ORIGINS} entries"
        )
    result: list[str] = []
    seen: set[str] = set()
    for item in raw:
        normalized = normalize_cors_origin(item, allow_wildcard=True)
        if normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


def _is_undefined_table_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "platform_gateway_settings" in msg and "does not exist" in msg


def _parse_global_origins(
    entries: list[Any] | tuple[Any, ...],
    *,
    source_label: str,
) -> tuple[bool, frozenset[str], tuple[str, ...]]:
    allow_all = False
    origin_set: set[str] = set()
    ordered: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        try:
            norm = normalize_cors_origin(entry, allow_wildcard=True)
        except DomainError as exc:
            logger.warning("Ignoring invalid %s CORS entry %r: %s", source_label, entry, exc)
            continue
        if norm == "*":
            allow_all = True
        else:
            origin_set.add(norm)
        if norm not in seen:
            seen.add(norm)
            ordered.append(norm)
    return allow_all, frozenset(origin_set), tuple(ordered)


def is_localhost_origin(origin: str) -> bool:
    """Return True if `origin` is a valid http(s) loopback origin (localhost / 127.0.0.1 / ::1)."""
    try:
        normalized = normalize_cors_origin(origin, allow_wildcard=False)
    except DomainError:
        return False
    parsed = urlsplit(normalized)
    return (parsed.hostname or "").lower() in _LOOPBACK_HOSTS


def try_normalize_request_origin(raw_origin: str) -> Optional[str]:
    """Best-effort normalization for an incoming HTTP `Origin` header."""
    if not raw_origin or raw_origin.strip().lower() == "null":
        return None
    try:
        return normalize_cors_origin(raw_origin, allow_wildcard=False)
    except DomainError:
        return None


def is_platform_only_path(path: str) -> bool:
    """Return True for paths that must never accept per-App runtime CORS origins."""
    return (
        path == "/v1/platform"
        or path.startswith("/v1/platform/")
        or path == "/metrics"
        or path == "/admin"
        or path.startswith("/admin/")
        or path == "/v1/apps"
    )


@dataclass(frozen=True)
class _CorsPolicySnapshot:
    global_allow_all: bool
    global_origins: frozenset[str]
    global_allow_localhost: bool
    app_origins: dict[uuid.UUID, frozenset[str]]
    app_allow_localhost: frozenset[uuid.UUID]
    any_app_origins: frozenset[str]
    any_app_allow_localhost: bool


@dataclass(frozen=True)
class _CorsDecision:
    allowed: bool
    allow_origin: Optional[str] = None
    allow_credentials: bool = False
    vary_origin: bool = False


class DynamicCorsManager:
    """Holds an atomic CORS policy snapshot merged from global env/DB override and active App settings."""

    def __init__(self, settings: Settings) -> None:
        self._db: Optional[DatabaseManager] = None
        self._redis: Optional[RedisManager] = None
        self._instance_id = uuid.uuid4().hex
        self._reload_task: Optional[asyncio.Task[None]] = None

        env_allow_all, env_origins, env_ordered = _parse_global_origins(
            tuple(settings.cors_allow_origins or ()),
            source_label="SAAS_AGENT_CORS_ALLOW_ORIGINS",
        )
        self._env_raw_origins: tuple[str, ...] = env_ordered
        self._env_global_allow_all: bool = env_allow_all
        self._env_global_origins: frozenset[str] = env_origins

        self._global_source: Literal["database", "env"] = "env"
        self._global_updated_at: Optional[str] = None
        self._effective_global_origins: tuple[str, ...] = env_ordered
        self._effective_global_allow_localhost: bool = False

        self._snapshot = _CorsPolicySnapshot(
            global_allow_all=self._env_global_allow_all,
            global_origins=self._env_global_origins,
            global_allow_localhost=False,
            app_origins={},
            app_allow_localhost=frozenset(),
            any_app_origins=frozenset(),
            any_app_allow_localhost=False,
        )

    def bind_runtime(
        self,
        *,
        db_manager: DatabaseManager,
        redis_manager: Optional[RedisManager] = None,
    ) -> None:
        self._db = db_manager
        self._redis = redis_manager

    def get_global_settings_snapshot(self) -> dict[str, Any]:
        """Return effective global CORS configuration and its provenance (DB override vs `.env`)."""
        return {
            "origins": list(self._effective_global_origins),
            "allow_localhost": self._effective_global_allow_localhost,
            "source": self._global_source,
            "env_origins": list(self._env_raw_origins),
            "allow_credentials": "*" not in self._effective_global_origins,
            "allowed_headers": list(CORS_DEFAULT_ALLOW_HEADERS),
            "exposed_headers": list(CORS_EXPOSE_HEADERS),
            "updated_at": self._global_updated_at,
        }

    async def reload_from_db(self) -> None:
        """Reload global CORS override and per-App CORS allowlists and swap snapshot atomically."""
        if self._db is None:
            return
        async with self._db.session(system=True) as db_session:
            global_row: Optional[PlatformGatewaySettingModel] = None
            try:
                global_row = await db_session.scalar(
                    select(PlatformGatewaySettingModel).where(
                        PlatformGatewaySettingModel.setting_key == PLATFORM_CORS_SETTING_KEY
                    )
                )
            except Exception as exc:
                if _is_undefined_table_error(exc):
                    logger.warning(
                        "platform_gateway_settings table does not exist yet; using env CORS baseline"
                    )
                    global_row = None
                else:
                    raise

            rows = (
                await db_session.execute(
                    select(AppModel.id, AppModel.settings).where(
                        AppModel.status == AppStatus.ACTIVE.value
                    )
                )
            ).all()

        if global_row is not None and isinstance(global_row.value_json, dict):
            raw_global_list = global_row.value_json.get("origins", [])
            if isinstance(raw_global_list, list):
                g_allow_all, g_origins, g_ordered = _parse_global_origins(
                    raw_global_list,
                    source_label="platform_cors_allow_origins",
                )
            else:
                g_allow_all, g_origins, g_ordered = False, frozenset(), ()
            g_allow_localhost = global_row.value_json.get("allow_localhost") is True
            g_source: Literal["database", "env"] = "database"
            g_updated_at = global_row.updated_at.isoformat() if global_row.updated_at else None
        else:
            g_allow_all = self._env_global_allow_all
            g_origins = self._env_global_origins
            g_ordered = self._env_raw_origins
            g_allow_localhost = False
            g_source = "env"
            g_updated_at = None

        app_origins: dict[uuid.UUID, frozenset[str]] = {}
        app_allow_localhost: set[uuid.UUID] = set()
        any_app_origins: set[str] = set()

        for app_id, raw_settings in rows:
            if not isinstance(raw_settings, dict):
                continue
            raw_list = raw_settings.get("cors_allow_origins")
            if isinstance(raw_list, list):
                valid_for_app: set[str] = set()
                for entry in raw_list:
                    try:
                        norm = normalize_cors_origin(entry, allow_wildcard=False)
                    except DomainError as exc:
                        logger.warning(
                            "Skipping malformed legacy cors_allow_origins entry %r for app %s: %s",
                            entry,
                            app_id,
                            exc,
                        )
                        continue
                    valid_for_app.add(norm)
                if valid_for_app:
                    app_origins[app_id] = frozenset(valid_for_app)
                    any_app_origins.update(valid_for_app)
            if raw_settings.get("cors_allow_localhost") is True:
                app_allow_localhost.add(app_id)

        self._global_source = g_source
        self._global_updated_at = g_updated_at
        self._effective_global_origins = g_ordered
        self._effective_global_allow_localhost = g_allow_localhost
        self._snapshot = _CorsPolicySnapshot(
            global_allow_all=g_allow_all,
            global_origins=g_origins,
            global_allow_localhost=g_allow_localhost,
            app_origins=app_origins,
            app_allow_localhost=frozenset(app_allow_localhost),
            any_app_origins=frozenset(any_app_origins),
            any_app_allow_localhost=bool(app_allow_localhost),
        )

    async def update_global_settings(
        self,
        *,
        origins: list[str],
        allow_localhost: bool,
        actor_user_id: Optional[uuid.UUID] = None,
    ) -> dict[str, Any]:
        """Validate, persist global CORS override in DB, commit, then reload & broadcast."""
        if self._db is None:
            raise DomainError("CORS manager is not bound to a database manager")
        clean_origins = validate_global_cors_origins(origins)
        clean_allow_localhost = validate_app_cors_allow_localhost(allow_localhost)
        now = utcnow()
        value_payload = {
            "origins": clean_origins,
            "allow_localhost": clean_allow_localhost,
        }

        async with self._db.session(system=True) as db_session:
            row = await db_session.scalar(
                select(PlatformGatewaySettingModel).where(
                    PlatformGatewaySettingModel.setting_key == PLATFORM_CORS_SETTING_KEY
                )
            )
            if row is None:
                db_session.add(
                    PlatformGatewaySettingModel(
                        setting_key=PLATFORM_CORS_SETTING_KEY,
                        category=PLATFORM_CORS_SETTING_CATEGORY,
                        is_secret=False,
                        value_json=value_payload,
                        encrypted_value=None,
                        updated_by_user_id=actor_user_id,
                        created_at=now,
                        updated_at=now,
                    )
                )
            else:
                row.category = PLATFORM_CORS_SETTING_CATEGORY
                row.is_secret = False
                row.value_json = value_payload
                row.encrypted_value = None
                row.updated_by_user_id = actor_user_id
                row.updated_at = now
            await db_session.flush()

        await self.reload_and_broadcast()
        return self.get_global_settings_snapshot()

    async def reset_global_settings(self) -> dict[str, Any]:
        """Delete DB global CORS override to fall back to `.env` `SAAS_AGENT_CORS_ALLOW_ORIGINS`."""
        if self._db is None:
            raise DomainError("CORS manager is not bound to a database manager")
        async with self._db.session(system=True) as db_session:
            await db_session.execute(
                delete(PlatformGatewaySettingModel).where(
                    PlatformGatewaySettingModel.setting_key == PLATFORM_CORS_SETTING_KEY
                )
            )
        await self.reload_and_broadcast()
        return self.get_global_settings_snapshot()

    async def reload_and_broadcast(self) -> None:
        """Reload locally and notify sibling replicas over Redis Pub/Sub."""
        await self.reload_from_db()
        if self._redis is None:
            return
        try:
            await self._redis.client.publish(
                RedisManager.CORS_RELOAD_CHANNEL,
                json.dumps({"origin": self._instance_id}),
            )
        except Exception:
            logger.warning("Failed broadcasting CORS reload event", exc_info=True)

    def start_reload_listener(self) -> None:
        if self._redis is None:
            return
        if self._reload_task is None or self._reload_task.done():
            self._reload_task = asyncio.create_task(
                self._reload_loop(),
                name="cors-policy-reload-listener",
            )

    async def _reload_loop(self) -> None:
        assert self._redis is not None
        channel = RedisManager.CORS_RELOAD_CHANNEL
        while True:
            pubsub = self._redis.client.pubsub()
            try:
                await pubsub.subscribe(channel)
                async for msg in pubsub.listen():
                    if msg.get("type") != "message":
                        continue
                    raw = msg.get("data")
                    try:
                        payload = json.loads(
                            raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
                        )
                        if payload.get("origin") == self._instance_id:
                            continue
                        await self.reload_from_db()
                    except Exception:
                        logger.warning(
                            "Failed handling CORS reload message: %r",
                            raw,
                            exc_info=True,
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("CORS reload listener reconnecting: %s", exc)
                await asyncio.sleep(1.0)
            finally:
                with suppress(Exception):
                    await pubsub.unsubscribe(channel)
                with suppress(Exception):
                    await pubsub.aclose()

    async def stop_reload_listener(self) -> None:
        if self._reload_task is not None:
            self._reload_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._reload_task
            self._reload_task = None

    def evaluate_preflight(self, raw_origin: str, path: str) -> _CorsDecision:
        snap = self._snapshot
        norm = try_normalize_request_origin(raw_origin)
        if norm is not None and (
            norm in snap.global_origins
            or (snap.global_allow_localhost and is_localhost_origin(norm))
        ):
            return _CorsDecision(
                allowed=True,
                allow_origin=norm,
                allow_credentials=True,
                vary_origin=True,
            )
        if snap.global_allow_all:
            return _CorsDecision(
                allowed=True,
                allow_origin="*",
                allow_credentials=False,
                vary_origin=False,
            )
        if norm is None or is_platform_only_path(path):
            return _CorsDecision(allowed=False)
        if norm in snap.any_app_origins or (
            snap.any_app_allow_localhost and is_localhost_origin(norm)
        ):
            return _CorsDecision(
                allowed=True,
                allow_origin=norm,
                allow_credentials=True,
                vary_origin=True,
            )
        return _CorsDecision(allowed=False)

    def evaluate_actual(
        self,
        raw_origin: str,
        path: str,
        *,
        app_id: Optional[uuid.UUID],
        is_platform_plane: bool,
    ) -> _CorsDecision:
        snap = self._snapshot
        norm = try_normalize_request_origin(raw_origin)
        if norm is not None and (
            norm in snap.global_origins
            or (snap.global_allow_localhost and is_localhost_origin(norm))
        ):
            return _CorsDecision(
                allowed=True,
                allow_origin=norm,
                allow_credentials=True,
                vary_origin=True,
            )
        if snap.global_allow_all:
            return _CorsDecision(
                allowed=True,
                allow_origin="*",
                allow_credentials=False,
                vary_origin=False,
            )
        if norm is None or is_platform_plane or is_platform_only_path(path):
            return _CorsDecision(allowed=False)
        if app_id is not None:
            allowed_for_app = snap.app_origins.get(app_id, frozenset())
            if norm in allowed_for_app or (
                app_id in snap.app_allow_localhost and is_localhost_origin(norm)
            ):
                return _CorsDecision(
                    allowed=True,
                    allow_origin=norm,
                    allow_credentials=True,
                    vary_origin=True,
                )
            return _CorsDecision(allowed=False)
        if norm in snap.any_app_origins or (
            snap.any_app_allow_localhost and is_localhost_origin(norm)
        ):
            return _CorsDecision(
                allowed=True,
                allow_origin=norm,
                allow_credentials=True,
                vary_origin=True,
            )
        return _CorsDecision(allowed=False)


def _merge_vary_header(headers: list[tuple[bytes, bytes]], value: str) -> list[tuple[bytes, bytes]]:
    new_headers: list[tuple[bytes, bytes]] = []
    found = False
    target_tokens = [tok.strip() for tok in value.split(",") if tok.strip()]
    for key, raw_val in headers:
        if key.lower() == b"vary":
            found = True
            existing = [
                tok.strip()
                for tok in raw_val.decode("latin-1").split(",")
                if tok.strip()
            ]
            existing_lower = {tok.lower() for tok in existing}
            for tok in target_tokens:
                if tok.lower() not in existing_lower:
                    existing.append(tok)
                    existing_lower.add(tok.lower())
            new_headers.append((key, ", ".join(existing).encode("latin-1")))
        else:
            new_headers.append((key, raw_val))
    if not found:
        new_headers.append((b"vary", ", ".join(target_tokens).encode("latin-1")))
    return new_headers


def _get_header(headers: list[tuple[bytes, bytes]], name_lower: bytes) -> Optional[str]:
    for key, value in headers:
        if key.lower() == name_lower:
            return value.decode("latin-1")
    return None


class DynamicCorsMiddleware:
    """Zero-buffering pure ASGI middleware enforcing global + per-App dynamic CORS."""

    def __init__(self, app: ASGIApp, *, cors_manager: DynamicCorsManager) -> None:
        self._app = app
        self._cors = cors_manager

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return

        req_headers = list(scope.get("headers") or ())
        origin = _get_header(req_headers, b"origin")
        if not origin:
            await self._app(scope, receive, send)
            return

        method = str(scope.get("method") or "GET").upper()
        path = str(scope.get("path") or "/")
        req_method = _get_header(req_headers, b"access-control-request-method")

        if method == "OPTIONS" and req_method is not None:
            requested_method = req_method.strip().upper()
            decision = self._cors.evaluate_preflight(origin, path)
            if not decision.allowed or requested_method not in CORS_ALLOW_METHODS:
                resp_headers = [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"vary", b"Origin"),
                ]
                await send(
                    {
                        "type": "http.response.start",
                        "status": 400,
                        "headers": resp_headers,
                    }
                )
                await send({"type": "http.response.body", "body": b"Disallowed CORS origin"})
                return

            req_allow_headers = _get_header(req_headers, b"access-control-request-headers")
            if req_allow_headers and not _has_control_or_whitespace(
                req_allow_headers.replace(" ", "").replace(",", "")
            ) and "\r" not in req_allow_headers and "\n" not in req_allow_headers:
                allow_headers_val = req_allow_headers.strip()
            else:
                allow_headers_val = ", ".join(CORS_DEFAULT_ALLOW_HEADERS)

            resp_headers = [
                (b"content-type", b"text/plain; charset=utf-8"),
                (
                    b"access-control-allow-origin",
                    (decision.allow_origin or "").encode("latin-1"),
                ),
                (
                    b"access-control-allow-methods",
                    ", ".join(CORS_ALLOW_METHODS).encode("latin-1"),
                ),
                (b"access-control-allow-headers", allow_headers_val.encode("latin-1")),
                (b"access-control-max-age", str(CORS_MAX_AGE_SECONDS).encode("latin-1")),
            ]
            if decision.allow_credentials:
                resp_headers.append((b"access-control-allow-credentials", b"true"))
            if decision.vary_origin:
                resp_headers.append(
                    (
                        b"vary",
                        b"Origin, Access-Control-Request-Method, Access-Control-Request-Headers",
                    )
                )
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": resp_headers,
                }
            )
            await send({"type": "http.response.body", "body": b"OK"})
            return

        async def _send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                state = scope.get("state") or {}
                raw_app_id = state.get("cors_app_id")
                app_id = raw_app_id if isinstance(raw_app_id, uuid.UUID) else None
                is_platform_plane = bool(state.get("cors_platform_plane", False))
                decision = self._cors.evaluate_actual(
                    origin,
                    path,
                    app_id=app_id,
                    is_platform_plane=is_platform_plane,
                )
                if decision.allowed:
                    headers = list(message.get("headers") or ())
                    headers.append(
                        (
                            b"access-control-allow-origin",
                            (decision.allow_origin or "").encode("latin-1"),
                        )
                    )
                    if decision.allow_credentials:
                        headers.append((b"access-control-allow-credentials", b"true"))
                    headers.append(
                        (
                            b"access-control-expose-headers",
                            ", ".join(CORS_EXPOSE_HEADERS).encode("latin-1"),
                        )
                    )
                    if decision.vary_origin:
                        headers = _merge_vary_header(headers, "Origin")
                    message = {**message, "headers": headers}
            await send(message)

        await self._app(scope, receive, _send_wrapper)
