"""Dual authentication architecture:
1. Platform Authentication (SaaS developers managing multiple Apps via Platform JWT + Refresh Token)
2. Runtime Authentication (Client Apps via `sk-app-*` API Keys & End-Users via Runtime JWT + Refresh Token)

Security & Isolation Guarantees:
- Platform JWT (`token_type="platform"`) and Runtime JWT (`token_type="runtime"`) are strictly separated
  and rejected if presented on the wrong plane.
- Runtime JWT authentication represents a specific end user (or app-bootstrap token with `app:manage`).
  Clients are FORBIDDEN from impersonating other users via `X-User-Id` or `X-User-Sub` on JWT calls.
- App API Key (`sk-app-*`) represents a trusted client application backend.
  - Without `X-User-Id` / `X-User-Sub`: authenticates as the App's service identity (`is_app_client=True`
    only when holding `app:manage` or `*` scope).
  - With `X-User-Id` / `X-User-Sub`: resolves or auto-provisions the end user within that App
    (`delegated=True`, `is_app_client=False`, scopes narrowed to standard end-user scopes).
- Logout revokes the active JWT `jti` via Redis blocklist until expiration.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import secrets
import time
from typing import Any, Optional
import uuid

from fastapi import Depends, Header, HTTPException, Request, status
import httpx
import jwt

from saas_agent.config import Settings, get_settings
from saas_agent.domain.models import (
    AppModel,
    AppStatus,
    PlatformUserRole,
    PlatformUserStatus,
    UserModel,
    UserStatus,
)
from saas_agent.domain.repositories import AppRepository, PlatformUserRepository

DEFAULT_USER_SCOPES = ["agents:read", "conversations:write", "runs:write"]
APP_MANAGE_SCOPE = "app:manage"
_ALLOWED_OIDC_ALGS = frozenset(
    {"RS256", "RS384", "RS512", "ES256", "ES384", "ES512", "PS256", "PS384", "PS512", "EdDSA"}
)
_OIDC_JWKS_CACHE: dict[str, tuple[float, jwt.PyJWKSet]] = {}

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32


def hash_password(password: str) -> str:
    """Hash a plaintext password using stdlib scrypt with a random 16-byte salt."""
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    salt_b64 = base64.urlsafe_b64encode(salt).decode("ascii")
    hash_b64 = base64.urlsafe_b64encode(derived).decode("ascii")
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt_b64}${hash_b64}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored scrypt hash in constant time."""
    try:
        algo, n_s, r_s, p_s, salt_b64, hash_b64 = stored_hash.split("$", 5)
        if algo != "scrypt":
            return False
        salt = base64.urlsafe_b64decode(salt_b64.encode("ascii"))
        expected = base64.urlsafe_b64decode(hash_b64.encode("ascii"))
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n_s),
            r=int(r_s),
            p=int(p_s),
            dklen=len(expected),
        )
        return hmac.compare_digest(derived, expected)
    except Exception:
        return False


def _revoked_jti_key(jti: str) -> str:
    return f"agui:auth:revoked:{jti}"


async def revoke_jwt_jti(
    redis_manager: Any,
    *,
    jti: Optional[str],
    exp: Optional[int],
) -> None:
    """Record a JWT ID (`jti`) in Redis until its natural expiry so logout takes effect immediately."""
    if not redis_manager or not jti:
        return
    now_ts = int(datetime.now(timezone.utc).timestamp())
    ttl = max(1, (exp - now_ts) if exp is not None else 86400)
    await redis_manager.client.set(_revoked_jti_key(jti), "1", ex=ttl)


async def is_jwt_revoked(redis_manager: Any, jti: Optional[str]) -> bool:
    """Return True if the JWT ID (`jti`) has been revoked."""
    if not redis_manager or not jti:
        return False
    return bool(await redis_manager.client.exists(_revoked_jti_key(jti)))


def clear_oidc_jwks_cache() -> None:
    """Clear in-process OIDC JWKS cache (primarily for tests)."""
    _OIDC_JWKS_CACHE.clear()


def _ws_ticket_key(ticket: str) -> str:
    digest = hashlib.sha256(ticket.encode("utf-8")).hexdigest()
    return f"agui:ws:ticket:{digest}"


async def issue_ws_ticket(
    redis_manager: Any,
    *,
    principal: "PrincipalContext",
    ttl_seconds: int = 60,
) -> tuple[str, int]:
    """Issue a short-lived, single-use WebSocket authentication ticket backed by Redis."""
    if redis_manager is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Redis unavailable for WebSocket ticket issuance",
        )
    ttl = max(5, int(ttl_seconds))
    raw_ticket = f"wst_{secrets.token_urlsafe(32)}"
    payload = {
        "app_id": str(principal.app_id),
        "user_id": str(principal.user_id),
        "scopes": list(principal.scopes),
        "auth_type": principal.auth_type,
        "is_app_client": bool(principal.is_app_client),
        "delegated": bool(principal.delegated),
        "jti": principal.jti,
        "exp": principal.exp,
    }
    await redis_manager.client.set(
        _ws_ticket_key(raw_ticket),
        json.dumps(payload),
        ex=ttl,
    )
    return raw_ticket, ttl


async def consume_ws_ticket(
    redis_manager: Any,
    *,
    ticket: str,
    db_manager: Any,
) -> "PrincipalContext":
    """Atomically consume a single-use WebSocket ticket and re-verify identity status."""
    if not redis_manager or not ticket or not ticket.startswith("wst_"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid WebSocket ticket",
        )
    ticket_key = _ws_ticket_key(ticket)
    raw = await redis_manager.client.eval(
        "local v = redis.call('GET', KEYS[1]); if v then redis.call('DEL', KEYS[1]); end; return v",
        1,
        ticket_key,
    )
    if not raw:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Expired or already-used WebSocket ticket",
        )
    data = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else str(raw))
    jti = data.get("jti")
    if await is_jwt_revoked(redis_manager, jti):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Underlying authentication token has been revoked",
        )
    app_id = uuid.UUID(str(data["app_id"]))
    user_id = uuid.UUID(str(data["user_id"]))
    async with db_manager.session(app_id=app_id) as db_session:
        await _load_active_identity(
            AppRepository(db_session),
            app_id=app_id,
            user_id=user_id,
        )
    return PrincipalContext(
        app_id=app_id,
        user_id=user_id,
        scopes=list(data.get("scopes") or DEFAULT_USER_SCOPES),
        auth_type=str(data.get("auth_type") or "ws_ticket"),
        is_app_client=bool(data.get("is_app_client", False)),
        delegated=bool(data.get("delegated", False)),
        jti=jti,
        exp=data.get("exp"),
    )


@dataclass(frozen=True)
class PlatformPrincipalContext:
    """Verified Platform User (SaaS developer or superadmin) identity."""

    platform_user_id: uuid.UUID
    email: str
    jti: str
    exp: int
    role: str = PlatformUserRole.DEVELOPER.value

    @property
    def is_superadmin(self) -> bool:
        return self.role == PlatformUserRole.SUPERADMIN.value


@dataclass(frozen=True)
class PrincipalContext:
    """Verified app-scoped identity attached to every runtime authenticated request."""

    app_id: uuid.UUID
    user_id: uuid.UUID
    scopes: list[str] = field(default_factory=list)
    auth_type: str = "jwt"  # "jwt" or "api_key"
    is_app_client: bool = False
    delegated: bool = False
    jti: Optional[str] = None
    exp: Optional[int] = None


def _decode_jwt_with_rotation(token: str, cfg: Settings) -> dict[str, Any]:
    """Decode a JWT against the ordered key ring, falling back only on signature mismatch."""
    keys = cfg.jwt_verification_keys()
    last_sig_err: Optional[Exception] = None
    for key in keys:
        try:
            return jwt.decode(token, key, algorithms=[cfg.jwt_algorithm])
        except jwt.InvalidSignatureError as exc:
            last_sig_err = exc
            continue
    assert last_sig_err is not None
    raise last_sig_err


def create_platform_access_token(
    *,
    platform_user_id: uuid.UUID,
    email: str,
    role: str = PlatformUserRole.DEVELOPER.value,
    settings: Optional[Settings] = None,
    expires_delta: Optional[timedelta] = None,
) -> tuple[str, int]:
    """Issue a signed Platform JWT (`token_type='platform'`) and return `(token, expires_in_seconds)`."""
    cfg = settings or get_settings()
    now = datetime.now(timezone.utc)
    delta = expires_delta or timedelta(
        minutes=cfg.platform_jwt_access_token_expire_minutes
    )
    expire = now + delta
    payload: dict[str, Any] = {
        "token_type": "platform",
        "sub": str(platform_user_id),
        "platform_user_id": str(platform_user_id),
        "email": email,
        "role": role,
        "jti": uuid.uuid4().hex,
        "iat": int(now.timestamp()),
        "exp": int(expire.timestamp()),
    }
    token = jwt.encode(payload, cfg.jwt_signing_key(), algorithm=cfg.jwt_algorithm)
    return token, max(1, int(delta.total_seconds()))


def decode_platform_access_token(
    token: str,
    settings: Optional[Settings] = None,
) -> PlatformPrincipalContext:
    """Verify and decode a Platform JWT, rejecting Runtime tokens."""
    cfg = settings or get_settings()
    try:
        payload = _decode_jwt_with_rotation(token, cfg)
        if payload.get("token_type") != "platform":
            raise ValueError("Token is not a platform access token")
        platform_user_id = uuid.UUID(
            str(payload.get("platform_user_id") or payload["sub"])
        )
        email = str(payload.get("email") or "")
        role = str(payload.get("role") or PlatformUserRole.DEVELOPER.value)
        jti = str(payload.get("jti") or "")
        exp = int(payload.get("exp") or 0)
        return PlatformPrincipalContext(
            platform_user_id=platform_user_id,
            email=email,
            jti=jti,
            exp=exp,
            role=role,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid or expired platform authentication token: {exc}",
        ) from exc


def create_access_token(
    *,
    app_id: uuid.UUID,
    user_id: uuid.UUID,
    scopes: Optional[list[str]] = None,
    settings: Optional[Settings] = None,
    expires_delta: Optional[timedelta] = None,
) -> str:
    """Issue a signed Runtime JWT (`token_type='runtime'`) carrying verified app_id and user_id claims."""
    cfg = settings or get_settings()
    now = datetime.now(timezone.utc)
    expire = now + (
        expires_delta
        or timedelta(minutes=cfg.jwt_access_token_expire_minutes)
    )
    payload: dict[str, Any] = {
        "token_type": "runtime",
        "sub": str(user_id),
        "user_id": str(user_id),
        "app_id": str(app_id),
        "scopes": scopes if scopes is not None else list(DEFAULT_USER_SCOPES),
        "jti": uuid.uuid4().hex,
        "iat": int(now.timestamp()),
        "exp": int(expire.timestamp()),
    }
    return jwt.encode(payload, cfg.jwt_signing_key(), algorithm=cfg.jwt_algorithm)


def issue_user_access_token(
    *,
    app_id: uuid.UUID,
    user_id: uuid.UUID,
    scopes: Optional[list[str]] = None,
    settings: Optional[Settings] = None,
    expires_in_minutes: Optional[int] = None,
) -> tuple[str, int]:
    """Mint a signed user JWT and return `(access_token, expires_in_seconds)`."""
    cfg = settings or get_settings()
    minutes = (
        expires_in_minutes
        if expires_in_minutes is not None
        else cfg.jwt_access_token_expire_minutes
    )
    token = create_access_token(
        app_id=app_id,
        user_id=user_id,
        scopes=scopes,
        settings=cfg,
        expires_delta=timedelta(minutes=minutes),
    )
    return token, minutes * 60


def decode_access_token(
    token: str,
    settings: Optional[Settings] = None,
) -> PrincipalContext:
    """Verify and decode a Runtime JWT into a PrincipalContext, rejecting Platform tokens."""
    cfg = settings or get_settings()
    try:
        payload = _decode_jwt_with_rotation(token, cfg)
        if payload.get("token_type") == "platform":
            raise ValueError("Platform tokens cannot be used on runtime endpoints")
        app_id = uuid.UUID(str(payload["app_id"]))
        user_id = uuid.UUID(str(payload.get("user_id") or payload["sub"]))
        scopes = list(payload.get("scopes", DEFAULT_USER_SCOPES))
        jti = str(payload["jti"]) if payload.get("jti") else None
        exp = int(payload["exp"]) if payload.get("exp") is not None else None
        return PrincipalContext(
            app_id=app_id,
            user_id=user_id,
            scopes=scopes,
            auth_type="jwt",
            is_app_client=APP_MANAGE_SCOPE in scopes,
            delegated=False,
            jti=jti,
            exp=exp,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid or expired authentication token: {exc}",
        ) from exc


async def _load_active_identity(
    repo: AppRepository,
    *,
    app_id: uuid.UUID,
    user_id: uuid.UUID,
) -> UserModel:
    """Return the user if both it and its app are active; otherwise raise 401/403."""
    app = await repo.find_app(app_id)
    if app is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="App for this credential no longer exists",
        )
    if app.status != AppStatus.ACTIVE.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"App is {app.status}",
        )
    user = await repo.find_user(app_id, user_id)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User for this credential no longer exists",
        )
    if user.status != UserStatus.ACTIVE.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"User is {user.status}",
        )
    return user


async def _fetch_oidc_jwk_set(
    jwks_url: str,
    *,
    settings: Settings,
    force_refresh: bool = False,
) -> jwt.PyJWKSet:
    from saas_agent.agent_runtime.mcp_skills import async_validate_remote_url

    safe_url = await async_validate_remote_url(
        jwks_url,
        allow_private=not settings.is_production or settings.allow_private_mcp_urls,
    )
    now_mono = time.monotonic()
    cached = _OIDC_JWKS_CACHE.get(safe_url)
    if not force_refresh and cached is not None and cached[0] > now_mono:
        return cached[1]
    async with httpx.AsyncClient(timeout=5.0) as client:
        resp = await client.get(safe_url)
        resp.raise_for_status()
        jwks_data = resp.json()
    jwk_set = jwt.PyJWKSet.from_dict(jwks_data)
    _OIDC_JWKS_CACHE[safe_url] = (
        now_mono + max(10, int(settings.oidc_jwks_cache_seconds)),
        jwk_set,
    )
    return jwk_set


def _find_jwk_for_kid(jwk_set: jwt.PyJWKSet, kid: Optional[str]) -> Optional[jwt.PyJWK]:
    if kid:
        for key in jwk_set.keys:
            if key.key_id == kid:
                return key
        return None
    if len(jwk_set.keys) == 1:
        return jwk_set.keys[0]
    return None


async def _resolve_oidc_principal(
    *,
    bearer_token: str,
    header: dict[str, Any],
    settings: Settings,
    db_manager: Any,
    redis_manager: Any,
    x_app_id: Optional[str],
    x_app_slug: Optional[str],
    x_user_id: Optional[str],
    x_user_sub: Optional[str],
) -> PrincipalContext:
    if x_user_sub is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User delegation via X-User-Sub header is forbidden for OIDC JWT authentication",
        )

    alg = str(header.get("alg") or "")
    if alg not in _ALLOWED_OIDC_ALGS:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Unsupported OIDC signing algorithm '{alg}'",
        )

    target_app: Optional[AppModel] = None
    oidc_cfg: dict[str, Any] = {}
    if x_app_id or x_app_slug:
        async with db_manager.session(system=True) as db_session:
            repo = AppRepository(db_session)
            if x_app_id:
                try:
                    parsed_aid = uuid.UUID(x_app_id.strip())
                except ValueError as exc:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Invalid X-App-Id header format",
                    ) from exc
                target_app = await repo.find_app(parsed_aid)
            elif x_app_slug:
                target_app = await repo.find_app_by_slug(x_app_slug)
        if target_app is not None:
            if target_app.status != AppStatus.ACTIVE.value:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"App is {target_app.status}",
                )
            raw_oidc = (target_app.settings or {}).get("oidc")
            if isinstance(raw_oidc, dict) and raw_oidc.get("jwks_url"):
                oidc_cfg = raw_oidc

    if oidc_cfg:
        jwks_url = str(oidc_cfg["jwks_url"]).strip()
        audience = oidc_cfg.get("audience") or settings.oidc_audience
        issuer = oidc_cfg.get("issuer") or settings.oidc_issuer
        auto_provision = bool(oidc_cfg.get("auto_provision_user", True))
        app_resolved_from_header = True
    else:
        if not settings.oidc_jwks_url:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="OIDC JWKS verification is not configured",
            )
        jwks_url = settings.oidc_jwks_url.strip()
        audience = settings.oidc_audience
        issuer = settings.oidc_issuer
        auto_provision = True
        app_resolved_from_header = False

    kid = str(header.get("kid")) if header.get("kid") else None
    try:
        jwk_set = await _fetch_oidc_jwk_set(jwks_url, settings=settings)
        signing_key = _find_jwk_for_kid(jwk_set, kid)
        if signing_key is None:
            jwk_set = await _fetch_oidc_jwk_set(jwks_url, settings=settings, force_refresh=True)
            signing_key = _find_jwk_for_kid(jwk_set, kid)
        if signing_key is None:
            raise ValueError("No matching JWK found for token kid")

        decode_kwargs: dict[str, Any] = {
            "algorithms": [alg],
            "options": {"verify_aud": bool(audience)},
        }
        if audience:
            decode_kwargs["audience"] = audience
        if issuer:
            decode_kwargs["issuer"] = issuer
        claims = jwt.decode(bearer_token, signing_key.key, **decode_kwargs)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid or expired OIDC token: {exc}",
        ) from exc

    jti = str(claims["jti"]) if claims.get("jti") else None
    if await is_jwt_revoked(redis_manager, jti):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication token has been revoked",
        )

    sub = str(claims.get("sub") or "").strip()
    if not sub:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="OIDC token missing 'sub' claim",
        )

    async with db_manager.session(system=True) as db_session:
        repo = AppRepository(db_session)
        resolved_app = target_app if app_resolved_from_header else None
        if resolved_app is None:
            claim_app_id = claims.get("app_id")
            claim_app_slug = claims.get("app_slug")
            if claim_app_id:
                resolved_app = await repo.find_app(uuid.UUID(str(claim_app_id)))
            elif claim_app_slug:
                resolved_app = await repo.find_app_by_slug(str(claim_app_slug))
            else:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Global OIDC token missing 'app_id' or 'app_slug' claim",
                )
        if resolved_app is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="App referenced by OIDC token does not exist",
            )
        if resolved_app.status != AppStatus.ACTIVE.value:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"App is {resolved_app.status}",
            )
        if auto_provision:
            user = await repo.get_or_create_user_by_external_sub(
                app_id=resolved_app.id,
                external_sub=sub,
                display_name=(
                    str(claims["name"]).strip()
                    if claims.get("name")
                    else None
                ),
                email=(
                    str(claims["email"]).strip()
                    if claims.get("email")
                    else None
                ),
            )
        else:
            user = await repo.find_user_by_external_sub(resolved_app.id, sub)
            if user is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="OIDC user is not provisioned for this app",
                )
        if x_user_id is not None:
            try:
                header_uid = uuid.UUID(x_user_id.strip())
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid X-User-Id header format",
                ) from exc
            if header_uid != user.id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="User impersonation via X-User-Id header is strictly forbidden for OIDC authentication",
                )
        await _load_active_identity(repo, app_id=resolved_app.id, user_id=user.id)

    return PrincipalContext(
        app_id=resolved_app.id,
        user_id=user.id,
        scopes=list(DEFAULT_USER_SCOPES),
        auth_type="oidc",
        is_app_client=False,
        delegated=False,
        jti=jti,
        exp=int(claims["exp"]) if claims.get("exp") is not None else None,
    )


async def resolve_principal(
    *,
    settings: Settings,
    db_manager: Any,
    bearer_token: Optional[str],
    raw_api_key: Optional[str],
    x_user_id: Optional[str],
    x_user_sub: Optional[str] = None,
    x_app_id: Optional[str] = None,
    x_app_slug: Optional[str] = None,
    redis_manager: Any = None,
) -> PrincipalContext:
    """Resolve a verified PrincipalContext from Runtime JWT, OIDC JWT, or App API Key (HTTP and WebSocket)."""
    # 1. JWT Authentication: Identity MUST come exclusively from verified token
    if bearer_token:
        unverified_header: dict[str, Any] = {}
        try:
            unverified_header = jwt.get_unverified_header(bearer_token)
        except Exception:
            unverified_header = {}
        if str(unverified_header.get("alg") or "") in _ALLOWED_OIDC_ALGS:
            return await _resolve_oidc_principal(
                bearer_token=bearer_token,
                header=unverified_header,
                settings=settings,
                db_manager=db_manager,
                redis_manager=redis_manager,
                x_app_id=x_app_id,
                x_app_slug=x_app_slug,
                x_user_id=x_user_id,
                x_user_sub=x_user_sub,
            )

        principal = decode_access_token(bearer_token, settings=settings)
        if await is_jwt_revoked(redis_manager, principal.jti):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication token has been revoked",
            )
        if x_user_sub is not None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="User delegation via X-User-Sub header is forbidden for JWT authentication",
            )
        if x_user_id is not None:
            try:
                header_uid = uuid.UUID(x_user_id.strip())
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid X-User-Id header format",
                ) from exc
            if header_uid != principal.user_id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="User impersonation via X-User-Id header is strictly forbidden for JWT authentication",
                )
        async with db_manager.session(app_id=principal.app_id) as db_session:
            await _load_active_identity(
                AppRepository(db_session),
                app_id=principal.app_id,
                user_id=principal.user_id,
            )
        return replace(principal)

    # 2. App API Key Authentication: Trusted App Backend credential.
    if raw_api_key:
        if x_user_id is not None and x_user_sub is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Provide either X-User-Id or X-User-Sub, not both",
            )
        async with db_manager.session(system=True) as db_session:
            repo = AppRepository(db_session)
            key_record = await repo.verify_api_key(raw_api_key)
            if key_record is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid or revoked App API Key",
                )
            key_scopes = list(key_record.scopes or [])
            target_user_id: Optional[uuid.UUID] = key_record.default_user_id
            is_delegated = False
            is_app_client = APP_MANAGE_SCOPE in key_scopes or "*" in key_scopes

            if x_user_id is not None:
                try:
                    candidate_uid = uuid.UUID(x_user_id.strip())
                except ValueError as exc:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Invalid X-User-Id UUID header",
                    ) from exc

                target_user = await repo.find_user(key_record.app_id, candidate_uid)
                if target_user is None:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Target X-User-Id does not belong to this app",
                    )
                target_user_id = target_user.id
                if key_record.default_user_id is None or candidate_uid != key_record.default_user_id:
                    is_delegated = True
                    is_app_client = False

            elif x_user_sub is not None:
                clean_sub = x_user_sub.strip()
                if not clean_sub:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="X-User-Sub header must not be empty",
                    )
                target_user = await repo.get_or_create_user_by_external_sub(
                    app_id=key_record.app_id,
                    external_sub=clean_sub,
                )
                target_user_id = target_user.id
                is_delegated = True
                is_app_client = False

            if target_user_id is None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="App API Key has no bound service identity user",
                )
            await _load_active_identity(
                repo, app_id=key_record.app_id, user_id=target_user_id
            )
            effective_scopes = (
                (
                    list(DEFAULT_USER_SCOPES)
                    if "*" in key_scopes
                    else [s for s in DEFAULT_USER_SCOPES if s in key_scopes]
                )
                if is_delegated
                else key_scopes
            )
            return PrincipalContext(
                app_id=key_record.app_id,
                user_id=target_user_id,
                scopes=effective_scopes,
                auth_type="api_key",
                is_app_client=is_app_client,
                delegated=is_delegated,
            )

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Missing Authorization Bearer token or X-API-Key header",
    )


async def get_current_principal(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    x_user_id: Optional[str] = Header(default=None, alias="X-User-Id"),
    x_user_sub: Optional[str] = Header(default=None, alias="X-User-Sub"),
    x_app_id: Optional[str] = Header(default=None, alias="X-App-Id"),
    x_app_slug: Optional[str] = Header(default=None, alias="X-App-Slug"),
) -> PrincipalContext:
    """FastAPI dependency resolving PrincipalContext from Runtime JWT, OIDC JWT, or App API Key."""
    raw_api_key: Optional[str] = x_api_key
    bearer_token: Optional[str] = None

    if authorization:
        parts = authorization.strip().split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            candidate = parts[1].strip()
            if candidate.startswith("sk-app-"):
                raw_api_key = candidate
            else:
                bearer_token = candidate

    principal = await resolve_principal(
        settings=request.app.state.settings,
        db_manager=request.app.state.db_manager,
        bearer_token=bearer_token,
        raw_api_key=raw_api_key,
        x_user_id=x_user_id,
        x_user_sub=x_user_sub,
        x_app_id=x_app_id,
        x_app_slug=x_app_slug,
        redis_manager=getattr(request.app.state, "redis_manager", None),
    )
    request.state.cors_app_id = principal.app_id
    return principal


async def require_app_client(
    principal: PrincipalContext = Depends(get_current_principal),
) -> PrincipalContext:
    """Allow only App-level credentials with `app:manage` or `*` scope (never delegated or end-user JWT)."""
    if (
        not principal.is_app_client
        or principal.delegated
        or (APP_MANAGE_SCOPE not in principal.scopes and "*" not in principal.scopes)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="App management credential required",
        )
    return principal


def require_scopes(*required_scopes: str):
    """FastAPI dependency factory enforcing that the authenticated Principal holds all required scopes."""

    async def _check_scopes(
        principal: PrincipalContext = Depends(get_current_principal),
    ) -> PrincipalContext:
        if "*" in principal.scopes:
            return principal
        missing = [s for s in required_scopes if s not in principal.scopes]
        if missing:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Missing required scope(s): {', '.join(missing)}",
            )
        return principal

    return _check_scopes


async def _resolve_active_platform_user(
    request: Request,
    bearer_token: str,
) -> PlatformPrincipalContext:
    settings: Settings = request.app.state.settings
    db_manager = request.app.state.db_manager
    redis_manager = getattr(request.app.state, "redis_manager", None)

    platform_ctx = decode_platform_access_token(bearer_token, settings=settings)
    if await is_jwt_revoked(redis_manager, platform_ctx.jti):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Platform authentication token has been revoked",
        )
    async with db_manager.session(system=True) as db_session:
        puser = await PlatformUserRepository(db_session).find_by_id(
            platform_ctx.platform_user_id
        )
        if puser is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Platform user no longer exists",
            )
        if puser.status != PlatformUserStatus.ACTIVE.value:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Platform user is {puser.status}",
            )
        return replace(platform_ctx, role=puser.role)


async def get_current_platform_user(
    request: Request,
    authorization: Optional[str] = Header(default=None),
) -> PlatformPrincipalContext:
    """FastAPI dependency resolving an authenticated Platform User from a Platform Bearer JWT."""
    request.state.cors_platform_plane = True
    bearer_token: Optional[str] = None
    if authorization:
        parts = authorization.strip().split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            bearer_token = parts[1].strip()
    if not bearer_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing platform Authorization Bearer token",
        )
    return await _resolve_active_platform_user(request, bearer_token)


async def authorize_app_creation(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_platform_admin_key: Optional[str] = Header(
        default=None, alias="X-Platform-Admin-Key"
    ),
) -> Optional[PlatformPrincipalContext]:
    """Allow app creation via either an authenticated Platform User JWT or X-Platform-Admin-Key."""
    request.state.cors_platform_plane = True
    if authorization:
        parts = authorization.strip().split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            candidate = parts[1].strip()
            if candidate.startswith("sk-app-"):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="App API Keys cannot create new Apps; authenticate as a Platform User",
                )
            return await _resolve_active_platform_user(request, candidate)

    expected: Optional[str] = request.app.state.settings.platform_admin_api_key
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Platform admin endpoints are disabled: "
                "SAAS_AGENT_PLATFORM_ADMIN_API_KEY is not configured"
            ),
        )
    if not x_platform_admin_key or not hmac.compare_digest(
        x_platform_admin_key.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid X-Platform-Admin-Key",
        )
    return None


def _extract_bearer_token(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    parts = authorization.strip().split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        candidate = parts[1].strip()
        if candidate and not candidate.startswith("sk-app-"):
            return candidate
    return None


async def is_platform_admin_request(
    request: Request,
    settings: Optional[Settings] = None,
) -> bool:
    """Return True if the request carries a valid X-Platform-Admin-Key or active superadmin Platform JWT."""
    cfg = settings or request.app.state.settings
    expected: Optional[str] = cfg.platform_admin_api_key
    x_platform_admin_key = request.headers.get("x-platform-admin-key")
    if (
        expected
        and x_platform_admin_key
        and hmac.compare_digest(
            x_platform_admin_key.encode("utf-8"), expected.encode("utf-8")
        )
    ):
        return True

    bearer_token = _extract_bearer_token(request.headers.get("authorization"))
    if bearer_token:
        try:
            platform_ctx = await _resolve_active_platform_user(request, bearer_token)
            if platform_ctx.is_superadmin:
                return True
        except HTTPException:
            return False
    return False


async def authorize_platform_superadmin(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_platform_admin_key: Optional[str] = Header(
        default=None, alias="X-Platform-Admin-Key"
    ),
) -> Optional[PlatformPrincipalContext]:
    """Allow platform-operator endpoints via active superadmin Platform JWT or X-Platform-Admin-Key."""
    request.state.cors_platform_plane = True
    expected: Optional[str] = request.app.state.settings.platform_admin_api_key
    if (
        expected
        and x_platform_admin_key
        and hmac.compare_digest(
            x_platform_admin_key.encode("utf-8"), expected.encode("utf-8")
        )
    ):
        return None

    bearer_token = _extract_bearer_token(authorization)
    if bearer_token:
        platform_ctx = await _resolve_active_platform_user(request, bearer_token)
        if platform_ctx.is_superadmin:
            return platform_ctx
        # Regular developer without valid X-Platform-Admin-Key -> 401/403 matching key guard
        if not expected:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Platform superadmin role or SAAS_AGENT_PLATFORM_ADMIN_API_KEY required",
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid X-Platform-Admin-Key (superadmin role required)",
        )

    if not expected:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Platform admin endpoints are disabled: "
                "SAAS_AGENT_PLATFORM_ADMIN_API_KEY is not configured"
            ),
        )
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Missing or invalid X-Platform-Admin-Key",
    )


async def require_platform_admin(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_platform_admin_key: Optional[str] = Header(
        default=None, alias="X-Platform-Admin-Key"
    ),
) -> None:
    """Guard platform-operator endpoints with SAAS_AGENT_PLATFORM_ADMIN_API_KEY or superadmin JWT."""
    await authorize_platform_superadmin(
        request,
        authorization=authorization,
        x_platform_admin_key=x_platform_admin_key,
    )
