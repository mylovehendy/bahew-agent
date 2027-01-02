"""Three-Stage OAuth 2.0 Credential Negotiation & Server-Side Token Resolution.

Adapted from Google's official `adk-recipes` `oauth-user-consent-flow`
(`app/tools.py`) and `adk-voice-agent` (`app/auth/oauth.py`).

Security improvement over the upstream demo recipe:
- Full OAuth credentials (`access_token`, `refresh_token`) are persisted ONLY in the
  Fernet-encrypted, RLS-isolated `BaseCredentialService` (`PostgresCredentialService`).
- `session.state` is never written with refresh tokens or client secrets; Stage 1 only
  falls back to reading an optional caller-injected ephemeral `temp:<key>` access token.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import asyncio
import logging
import time
from typing import Any, Optional
import weakref

from fastapi.openapi.models import HTTPBearer
from google.adk.auth.auth_credential import (
    AuthCredential,
    AuthCredentialTypes,
    OAuth2Auth,
)
from google.adk.auth.auth_tool import AuthConfig
from google.adk.auth.oauth2_discovery import OAuth2DiscoveryManager
from google.adk.tools.tool_context import ToolContext
import httpx

from saas_agent.agent_runtime.mcp_skills import async_validate_remote_url

logger = logging.getLogger(__name__)

_EXPIRY_SAFETY_MARGIN_SECONDS = 30.0

RefreshHandler = Callable[
    [AuthConfig, AuthCredential],
    Awaitable[Optional[AuthCredential]],
]


class _OAuth2RefreshRevokedError(Exception):
    """Raised when an OAuth2 token endpoint returns deterministic 400/401 revocation."""


def build_lookup_auth_config(
    credential_key: str,
    *,
    auth_scheme: Optional[Any] = None,
    raw_auth_credential: Optional[AuthCredential] = None,
) -> AuthConfig:
    """Construct an ADK `AuthConfig` guaranteed to carry a valid `auth_scheme` for store lookups."""
    return AuthConfig(
        auth_scheme=auth_scheme if auth_scheme is not None else HTTPBearer(),
        raw_auth_credential=raw_auth_credential,
        credential_key=str(credential_key),
    )


def extract_secret_token(credential: Optional[AuthCredential]) -> Optional[str]:
    """Extract the raw bearer/API secret string from an ADK `AuthCredential`."""
    if credential is None:
        return None
    oauth2 = getattr(credential, "oauth2", None)
    if oauth2 is not None:
        token = getattr(oauth2, "access_token", None)
        if token:
            return str(token)
    http_cred = getattr(credential, "http", None)
    if http_cred is not None:
        creds = getattr(http_cred, "credentials", None)
        token = getattr(creds, "token", None) if creds is not None else None
        if token:
            return str(token)
    api_key = getattr(credential, "api_key", None)
    if api_key:
        return str(api_key)
    return None


_REFRESH_LOCKS: weakref.WeakValueDictionary[str, asyncio.Lock] = (
    weakref.WeakValueDictionary()
)


def _get_refresh_lock(lock_key: str) -> asyncio.Lock:
    lock = _REFRESH_LOCKS.get(lock_key)
    if lock is None:
        lock = asyncio.Lock()
        _REFRESH_LOCKS[lock_key] = lock
    return lock


def _extract_token_url(auth_config: AuthConfig) -> Optional[str]:
    scheme = getattr(auth_config, "auth_scheme", None)
    if scheme is None:
        return None
    direct_endpoint = getattr(scheme, "token_endpoint", None)
    if isinstance(direct_endpoint, str) and direct_endpoint.strip():
        return direct_endpoint.strip()
    flows = getattr(scheme, "flows", None)
    if flows is None:
        return None
    for flow_name in ("authorizationCode", "clientCredentials", "password"):
        flow = getattr(flows, flow_name, None)
        token_url = getattr(flow, "tokenUrl", None) if flow is not None else None
        if token_url:
            return str(token_url)
    return None


def is_oauth2_credential_expired(
    credential: AuthCredential,
    *,
    now: Optional[float] = None,
    margin_seconds: float = _EXPIRY_SAFETY_MARGIN_SECONDS,
) -> bool:
    """Return True if an OAuth2 credential carries `expires_at` inside the safety margin."""
    oauth2 = getattr(credential, "oauth2", None)
    if oauth2 is None:
        return False
    raw_exp = getattr(oauth2, "expires_at", None)
    if raw_exp is None:
        return False
    current = now if now is not None else time.time()
    try:
        return float(raw_exp) <= current + margin_seconds
    except (TypeError, ValueError):
        return False


async def refresh_oauth2_credential(
    auth_config: AuthConfig,
    credential: AuthCredential,
    *,
    allow_private_urls: bool = False,
    http_client: Optional[httpx.AsyncClient] = None,
    raise_on_revoked: bool = False,
) -> Optional[AuthCredential]:
    """Exchange an OAuth2 `refresh_token` for a fresh `access_token` with SSRF validation."""
    oauth2 = getattr(credential, "oauth2", None)
    if oauth2 is None or not getattr(oauth2, "refresh_token", None):
        return None
    token_url = _extract_token_url(auth_config)
    if not token_url:
        logger.warning("Cannot refresh OAuth2 credential: missing tokenUrl on auth_scheme")
        return None
    await async_validate_remote_url(token_url, allow_private=allow_private_urls)

    raw_oauth2 = getattr(getattr(auth_config, "raw_auth_credential", None), "oauth2", None)
    client_id = getattr(oauth2, "client_id", None) or getattr(raw_oauth2, "client_id", None)
    client_secret = getattr(oauth2, "client_secret", None) or getattr(
        raw_oauth2, "client_secret", None
    )
    form_data: dict[str, str] = {
        "grant_type": "refresh_token",
        "refresh_token": str(oauth2.refresh_token),
    }
    auth_method = str(
        getattr(getattr(auth_config, "auth_scheme", None), "token_endpoint_auth_method", "")
        or ""
    ).strip().lower()
    use_basic = auth_method == "client_secret_basic" and bool(client_id) and bool(client_secret)
    if not use_basic:
        if client_id:
            form_data["client_id"] = str(client_id)
        if client_secret:
            form_data["client_secret"] = str(client_secret)

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=15.0, follow_redirects=False)
    try:
        post_kwargs: dict[str, Any] = {"data": form_data}
        if use_basic:
            post_kwargs["auth"] = (str(client_id), str(client_secret))
        resp = await client.post(token_url, **post_kwargs)
        if resp.status_code >= 400:
            logger.warning(
                "OAuth2 token refresh failed for credential_key='%s': status=%d",
                auth_config.credential_key,
                resp.status_code,
            )
            if raise_on_revoked and resp.status_code in (400, 401):
                raise _OAuth2RefreshRevokedError(f"status={resp.status_code}")
            return None
        payload = resp.json()
    except _OAuth2RefreshRevokedError:
        raise
    except Exception:
        logger.warning(
            "OAuth2 token refresh error for credential_key='%s'",
            auth_config.credential_key,
            exc_info=True,
        )
        return None
    finally:
        if owns_client:
            await client.aclose()

    new_access = payload.get("access_token")
    if not new_access:
        return None
    new_refresh = payload.get("refresh_token") or oauth2.refresh_token
    expires_in = payload.get("expires_in")
    expires_at: Optional[int] = None
    if expires_in is not None:
        try:
            expires_at = int(time.time() + float(expires_in))
        except (TypeError, ValueError):
            expires_at = None

    return AuthCredential(
        auth_type=AuthCredentialTypes.OAUTH2,
        oauth2=OAuth2Auth(
            client_id=client_id,
            client_secret=client_secret,
            access_token=str(new_access),
            refresh_token=str(new_refresh) if new_refresh else None,
            expires_at=expires_at,
        ),
    )


async def _load_and_refresh_from_service(
    credential_service: Any,
    auth_config: AuthConfig,
    context: Any,
    *,
    refresh_handler: Optional[RefreshHandler] = None,
    allow_private_urls: bool = False,
) -> Optional[AuthCredential]:
    if credential_service is None:
        return None
    stored = await credential_service.load_credential(auth_config, context)
    if stored is None:
        return None
    if is_oauth2_credential_expired(stored):
        lock_key = f"{id(credential_service)}:{auth_config.credential_key}"
        async with _get_refresh_lock(lock_key):
            # Re-check after acquiring lock so concurrent calls reuse the fresh token.
            latest = await credential_service.load_credential(auth_config, context)
            if latest is None:
                return None
            if not is_oauth2_credential_expired(latest):
                return latest
            refresher = refresh_handler or (
                lambda cfg, cred: refresh_oauth2_credential(
                    cfg,
                    cred,
                    allow_private_urls=allow_private_urls,
                    raise_on_revoked=True,
                )
            )
            try:
                refreshed = await refresher(auth_config, latest)
            except _OAuth2RefreshRevokedError:
                await credential_service.save_credential(
                    auth_config.model_copy(update={"exchanged_auth_credential": None}),
                    context,
                )
                logger.warning(
                    "Evicted revoked OAuth2 credential for credential_key='%s'",
                    auth_config.credential_key,
                )
                return None
            if refreshed is None:
                return None
            updated_cfg = auth_config.model_copy(
                update={"exchanged_auth_credential": refreshed}
            )
            await credential_service.save_credential(updated_cfg, context)
            return refreshed
    return stored


async def resolve_bearer_token_from_credential_service(
    credential_service: Any,
    auth_config: AuthConfig,
    callback_context: Any,
    *,
    refresh_handler: Optional[RefreshHandler] = None,
    allow_private_urls: bool = False,
) -> Optional[str]:
    """Load (and refresh if expired) a user credential on the server and return its token string."""
    cred = await _load_and_refresh_from_service(
        credential_service,
        auth_config,
        callback_context,
        refresh_handler=refresh_handler,
        allow_private_urls=allow_private_urls,
    )
    return extract_secret_token(cred)


async def negotiate_oauth_credential(
    tool_context: ToolContext,
    auth_config: AuthConfig,
    *,
    token_state_key: Optional[str] = None,
    refresh_handler: Optional[RefreshHandler] = None,
    allow_private_urls: bool = False,
) -> AuthCredential | dict[str, Any]:
    """Three-stage OAuth 2.0 credential negotiation backed by `BaseCredentialService`.

    1. Stage 1: Load encrypted credential from `credential_service` (refreshing if expired),
       or fall back to an ephemeral `temp:<token_state_key>` access token string.
    2. Stage 2: Pick up completed ADK exchange via `tool_context.get_auth_response()`,
       persist into `credential_service` (never `session.state`), and return it.
    3. Stage 3: Trigger `tool_context.request_credential()` and return a pending status dict.
    """
    inv_ctx = getattr(tool_context, "_invocation_context", None)
    cred_service = getattr(inv_ctx, "credential_service", None)

    # Stage 1a: Encrypted persistent store (PostgresCredentialService)
    stored = await _load_and_refresh_from_service(
        cred_service,
        auth_config,
        tool_context,
        refresh_handler=refresh_handler,
        allow_private_urls=allow_private_urls,
    )
    if stored is not None:
        return stored

    # Stage 1b: Optional ephemeral temp-scoped access token string injected for this turn
    temp_key = token_state_key or auth_config.credential_key
    if temp_key:
        state = getattr(tool_context, "state", None)
        ephemeral = state.get(f"temp:{temp_key}") if state is not None else None
        if isinstance(ephemeral, str) and ephemeral.strip():
            return AuthCredential(
                auth_type=AuthCredentialTypes.OAUTH2,
                oauth2=OAuth2Auth(access_token=ephemeral.strip()),
            )

    # Stage 2: Completed ADK OAuth response from resume flow
    exchanged = tool_context.get_auth_response(auth_config)
    if exchanged is not None:
        if cred_service is not None:
            updated_cfg = auth_config.model_copy(
                update={"exchanged_auth_credential": exchanged}
            )
            await cred_service.save_credential(updated_cfg, tool_context)
        return exchanged

    # Stage 3: Request user consent via ADK interrupt
    tool_context.request_credential(auth_config)
    return {
        "status": "pending_auth",
        "pending": True,
        "credential_key": auth_config.credential_key,
        "message": "Awaiting user OAuth authorization.",
    }


class SaasOAuth2DiscoveryManager(OAuth2DiscoveryManager):
    """SSRF-guarded wrapper around ADK's `OAuth2DiscoveryManager` (RFC 8414 & RFC 9728)."""

    def __init__(self, *, allow_private_urls: bool = False) -> None:
        self._allow_private_urls = bool(allow_private_urls)

    async def discover_auth_server_metadata(self, issuer_url: str) -> Any:
        safe_issuer = await async_validate_remote_url(
            issuer_url, allow_private=self._allow_private_urls
        )
        metadata = await super().discover_auth_server_metadata(safe_issuer)
        if metadata is None:
            return None
        for attr in (
            "authorization_endpoint",
            "token_endpoint",
            "registration_endpoint",
            "jwks_uri",
            "revocation_endpoint",
            "introspection_endpoint",
        ):
            val = getattr(metadata, attr, None)
            if isinstance(val, str) and val.strip():
                await async_validate_remote_url(
                    val, allow_private=self._allow_private_urls
                )
        return metadata

    async def discover_resource_metadata(self, resource_url: str) -> Any:
        safe_resource = await async_validate_remote_url(
            resource_url, allow_private=self._allow_private_urls
        )
        metadata = await super().discover_resource_metadata(safe_resource)
        if metadata is None:
            return None
        for srv_url in getattr(metadata, "authorization_servers", None) or ():
            if isinstance(srv_url, str) and srv_url.strip():
                await async_validate_remote_url(
                    srv_url, allow_private=self._allow_private_urls
                )
        jwks_uri = getattr(metadata, "jwks_uri", None)
        if isinstance(jwks_uri, str) and jwks_uri.strip():
            await async_validate_remote_url(
                jwks_uri, allow_private=self._allow_private_urls
            )
        return metadata


__all__ = [
    "SaasOAuth2DiscoveryManager",
    "build_lookup_auth_config",
    "extract_secret_token",
    "is_oauth2_credential_expired",
    "negotiate_oauth_credential",
    "refresh_oauth2_credential",
    "resolve_bearer_token_from_credential_service",
]
