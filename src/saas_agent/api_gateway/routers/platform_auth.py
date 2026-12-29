"""Platform User (SaaS Developer) authentication endpoints (`/v1/platform/auth/*`)."""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
import secrets
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from saas_agent.api_gateway.auth import (
    PlatformPrincipalContext,
    authorize_platform_superadmin,
    create_platform_access_token,
    get_current_platform_user,
    hash_password,
    revoke_jwt_jti,
    verify_password,
)
from saas_agent.billing.registration_guard import (
    validate_registration_email,
    verify_turnstile_token,
)
from saas_agent.billing.wallet_service import (
    ensure_developer_wallet_on_signup,
    get_or_create_developer_wallet,
)
from saas_agent.domain.exceptions import AuthenticationError, DomainError, PermissionDeniedError
from saas_agent.domain.models import (
    AppModel,
    AppStatus,
    PlatformUserModel,
    PlatformUserRole,
    PlatformUserStatus,
    utcnow,
)
from saas_agent.domain.repositories import (
    PlatformUserRepository,
    RefreshTokenRepository,
    hash_api_key,
)
from saas_agent.infra.email import create_email_sender

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/platform/auth", tags=["platform auth"])

_DEFAULT_AUTH_RATE_LIMITS: dict[str, int] = {
    "register_ip": 10,
    "login_ip": 20,
    "login_id": 10,
    "password_reset_request_ip": 10,
    "password_reset_request_id": 5,
    "password_reset_confirm_ip": 20,
    "verify_email_ip": 20,
}


def _extract_client_ip(request: Request) -> str:
    forwarded_for = request.headers.get("x-forwarded-for")
    if forwarded_for:
        first = forwarded_for.split(",", 1)[0].strip()
        if first:
            return first
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


async def _enforce_auth_rate_limit(
    request: Request,
    *,
    action: str,
    ip_limit_key: str,
    identifier: Optional[str] = None,
    identifier_limit_key: Optional[str] = None,
    window_seconds: int = 60,
) -> None:
    rate_limiter = getattr(request.app.state, "rate_limiter", None)
    if rate_limiter is None:
        return
    overrides = getattr(request.app.state, "auth_rate_limits", None) or {}
    ip_limit = int(overrides.get(ip_limit_key, _DEFAULT_AUTH_RATE_LIMITS[ip_limit_key]))
    client_ip = _extract_client_ip(request)
    await rate_limiter.check_and_consume_window(
        key=f"agui:ratelimit:auth:{action}:ip:{client_ip}",
        limit=ip_limit,
        window_seconds=window_seconds,
        error_message=f"Too many {action} attempts from this IP; please retry later",
    )
    if identifier and identifier_limit_key:
        norm_id = identifier.strip().lower()
        id_limit = int(
            overrides.get(
                identifier_limit_key, _DEFAULT_AUTH_RATE_LIMITS[identifier_limit_key]
            )
        )
        await rate_limiter.check_and_consume_window(
            key=f"agui:ratelimit:auth:{action}:id:{norm_id}",
            limit=id_limit,
            window_seconds=window_seconds,
            error_message=f"Too many {action} attempts for this account; please retry later",
        )


class PlatformRegisterRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=8, max_length=128)
    display_name: str = Field(..., min_length=1, max_length=255)
    turnstile_token: Optional[str] = Field(default=None, max_length=2048)


class PlatformAuthConfigResponse(BaseModel):
    turnstile_enabled: bool = False
    turnstile_site_key: Optional[str] = None
    trial_credits_micros: int = 0
    trial_expire_days: int = 30


class PlatformLoginRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=1, max_length=128)


class PlatformRefreshRequest(BaseModel):
    refresh_token: str = Field(..., min_length=8, max_length=512)


class PlatformLogoutRequest(BaseModel):
    refresh_token: Optional[str] = Field(default=None, max_length=512)
    revoke_all: bool = False


class VerifyEmailRequest(BaseModel):
    token: str = Field(..., min_length=8, max_length=512)


class PasswordResetRequestBody(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)


class PasswordResetConfirmRequest(BaseModel):
    token: str = Field(..., min_length=8, max_length=512)
    new_password: str = Field(..., min_length=8, max_length=128)


class PlatformUserResponse(BaseModel):
    id: uuid.UUID
    email: str
    display_name: str
    role: str = PlatformUserRole.DEVELOPER.value
    status: str
    email_verified: bool
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_model(cls, user: PlatformUserModel) -> PlatformUserResponse:
        return cls(
            id=user.id,
            email=user.email,
            display_name=user.display_name,
            role=user.role,
            status=user.status,
            email_verified=user.email_verified,
            created_at=user.created_at,
            updated_at=user.updated_at,
        )


class PlatformAdminUserItemResponse(PlatformUserResponse):
    apps_count: int = 0


class AdminCreatePlatformUserRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=8, max_length=128)
    display_name: str = Field(..., min_length=1, max_length=255)
    role: PlatformUserRole = PlatformUserRole.DEVELOPER
    email_verified: bool = True


class AdminUpdatePlatformUserRequest(BaseModel):
    display_name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    role: Optional[PlatformUserRole] = None
    status: Optional[PlatformUserStatus] = None


class PlatformAuthTokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int
    user: PlatformUserResponse
    verification_token: Optional[str] = None


class PasswordResetRequestResponse(BaseModel):
    status: str = "accepted"
    reset_token: Optional[str] = None


@router.get("/config", response_model=PlatformAuthConfigResponse)
async def get_platform_auth_config(request: Request) -> PlatformAuthConfigResponse:
    """Return public registration configuration (Turnstile + developer trial credit summary)."""
    settings = request.app.state.settings
    turnstile_enabled = bool(settings.turnstile_secret_key and settings.turnstile_site_key)
    return PlatformAuthConfigResponse(
        turnstile_enabled=turnstile_enabled,
        turnstile_site_key=settings.turnstile_site_key if turnstile_enabled else None,
        trial_credits_micros=max(0, int(settings.developer_trial_credits_micros)),
        trial_expire_days=max(1, int(settings.developer_trial_expire_days)),
    )


@router.post(
    "/register",
    response_model=PlatformAuthTokenResponse,
    status_code=status.HTTP_201_CREATED,
)
async def register_platform_user(
    payload: PlatformRegisterRequest,
    request: Request,
) -> PlatformAuthTokenResponse:
    """Register a SaaS developer (Platform User), initialize shared wallet with trial credit, and issue tokens."""
    await _enforce_auth_rate_limit(
        request,
        action="register",
        ip_limit_key="register_ip",
    )
    db_manager = request.app.state.db_manager
    settings = request.app.state.settings
    client_ip = _extract_client_ip(request)
    norm_email, canonical_email = validate_registration_email(
        payload.email,
        block_disposable=bool(settings.registration_block_disposable_emails),
    )
    if settings.turnstile_secret_key:
        await verify_turnstile_token(
            payload.turnstile_token,
            secret_key=settings.turnstile_secret_key,
            remote_ip=client_ip,
        )
    raw_verify_tok = f"ev_{secrets.token_urlsafe(32)}"

    async with db_manager.session(system=True) as db_session:
        puser = await PlatformUserRepository(db_session).create_platform_user(
            email=norm_email,
            password_hash=hash_password(payload.password),
            display_name=payload.display_name,
            canonical_email=canonical_email,
            register_ip=client_ip,
            verification_token_hash=hash_api_key(raw_verify_tok),
            verification_expires_at=utcnow()
            + timedelta(minutes=settings.email_verification_expire_minutes),
        )
        await ensure_developer_wallet_on_signup(
            db_session,
            platform_user=puser,
            settings=settings,
            register_ip=client_ip,
        )
        _, refresh_raw = await RefreshTokenRepository(db_session).issue_token(
            subject_type="platform",
            platform_user_id=puser.id,
            expires_days=settings.refresh_token_expire_days,
        )
        access_tok, expires_in = create_platform_access_token(
            platform_user_id=puser.id,
            email=puser.email,
            role=puser.role,
            settings=settings,
        )
        response_payload = PlatformAuthTokenResponse(
            access_token=access_tok,
            refresh_token=refresh_raw,
            expires_in=expires_in,
            user=PlatformUserResponse.from_model(puser),
            verification_token=None if settings.is_production else raw_verify_tok,
        )

    email_sender = getattr(request.app.state, "email_sender", None) or create_email_sender(settings)
    try:
        await email_sender.send_verification_email(
            to_email=puser.email,
            display_name=puser.display_name,
            token=raw_verify_tok,
            expires_minutes=settings.email_verification_expire_minutes,
        )
    except Exception as exc:
        logger.warning("Failed to dispatch platform verification email to %s: %s", puser.email, exc)
    return response_payload


@router.post("/login", response_model=PlatformAuthTokenResponse)
async def login_platform_user(
    payload: PlatformLoginRequest,
    request: Request,
) -> PlatformAuthTokenResponse:
    """Authenticate a Platform User with email + password and issue platform tokens."""
    await _enforce_auth_rate_limit(
        request,
        action="login",
        ip_limit_key="login_ip",
        identifier=payload.email,
        identifier_limit_key="login_id",
    )
    db_manager = request.app.state.db_manager
    settings = request.app.state.settings

    async with db_manager.session(system=True) as db_session:
        puser = await PlatformUserRepository(db_session).find_by_email(payload.email)
        if puser is None or not verify_password(payload.password, puser.password_hash):
            raise AuthenticationError("Invalid email or password")
        if puser.status != PlatformUserStatus.ACTIVE.value:
            raise PermissionDeniedError(f"Platform user is {puser.status}")

        _, refresh_raw = await RefreshTokenRepository(db_session).issue_token(
            subject_type="platform",
            platform_user_id=puser.id,
            expires_days=settings.refresh_token_expire_days,
        )
        access_tok, expires_in = create_platform_access_token(
            platform_user_id=puser.id,
            email=puser.email,
            role=puser.role,
            settings=settings,
        )
        return PlatformAuthTokenResponse(
            access_token=access_tok,
            refresh_token=refresh_raw,
            expires_in=expires_in,
            user=PlatformUserResponse.from_model(puser),
        )


@router.post("/refresh", response_model=PlatformAuthTokenResponse)
async def refresh_platform_token(
    payload: PlatformRefreshRequest,
    request: Request,
) -> PlatformAuthTokenResponse:
    """Rotate a Platform Refresh Token and issue a fresh Platform JWT + Refresh Token pair."""
    db_manager = request.app.state.db_manager
    settings = request.app.state.settings

    async with db_manager.session(system=True) as db_session:
        _, new_rt, new_raw = await RefreshTokenRepository(db_session).rotate_token(
            raw_token=payload.refresh_token,
            expected_subject_type="platform",
            expires_days=settings.refresh_token_expire_days,
        )
        assert new_rt.platform_user_id is not None
        puser = await PlatformUserRepository(db_session).get_by_id(
            new_rt.platform_user_id
        )
        if puser.status != PlatformUserStatus.ACTIVE.value:
            raise PermissionDeniedError(f"Platform user is {puser.status}")
        access_tok, expires_in = create_platform_access_token(
            platform_user_id=puser.id,
            email=puser.email,
            role=puser.role,
            settings=settings,
        )
        return PlatformAuthTokenResponse(
            access_token=access_tok,
            refresh_token=new_raw,
            expires_in=expires_in,
            user=PlatformUserResponse.from_model(puser),
        )


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout_platform_user(
    request: Request,
    payload: Optional[PlatformLogoutRequest] = None,
    platform_user: PlatformPrincipalContext = Depends(get_current_platform_user),
) -> Response:
    """Revoke the current Platform JWT (`jti`) and optional/all Platform Refresh Tokens."""
    redis_manager = getattr(request.app.state, "redis_manager", None)
    await revoke_jwt_jti(
        redis_manager,
        jti=platform_user.jti,
        exp=platform_user.exp,
    )
    if payload is not None:
        db_manager = request.app.state.db_manager
        async with db_manager.session(system=True) as db_session:
            rt_repo = RefreshTokenRepository(db_session)
            if payload.revoke_all:
                await rt_repo.revoke_all_for_platform_user(
                    platform_user.platform_user_id
                )
            elif payload.refresh_token:
                await rt_repo.revoke_token(
                    payload.refresh_token,
                    expected_subject_type="platform",
                )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/me", response_model=PlatformUserResponse)
async def get_my_platform_profile(
    request: Request,
    platform_user: PlatformPrincipalContext = Depends(get_current_platform_user),
) -> PlatformUserResponse:
    db_manager = request.app.state.db_manager
    async with db_manager.session(system=True) as db_session:
        puser = await PlatformUserRepository(db_session).get_by_id(
            platform_user.platform_user_id
        )
        return PlatformUserResponse.from_model(puser)


@router.post("/verify-email", response_model=PlatformUserResponse)
async def verify_platform_email(
    payload: VerifyEmailRequest,
    request: Request,
) -> PlatformUserResponse:
    await _enforce_auth_rate_limit(
        request,
        action="verify_email",
        ip_limit_key="verify_email_ip",
    )
    db_manager = request.app.state.db_manager
    async with db_manager.session(system=True) as db_session:
        puser = await PlatformUserRepository(db_session).verify_email_token(
            payload.token
        )
        return PlatformUserResponse.from_model(puser)


@router.post(
    "/password-reset/request",
    response_model=PasswordResetRequestResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def request_platform_password_reset(
    payload: PasswordResetRequestBody,
    request: Request,
) -> PasswordResetRequestResponse:
    """Issue a time-limited password reset token without leaking email existence in production."""
    await _enforce_auth_rate_limit(
        request,
        action="password_reset_request",
        ip_limit_key="password_reset_request_ip",
        identifier=payload.email,
        identifier_limit_key="password_reset_request_id",
    )
    db_manager = request.app.state.db_manager
    settings = request.app.state.settings
    raw_reset = f"pr_{secrets.token_urlsafe(32)}"

    async with db_manager.session(system=True) as db_session:
        puser = await PlatformUserRepository(db_session).set_password_reset_token(
            payload.email,
            token_hash=hash_api_key(raw_reset),
            expires_at=utcnow()
            + timedelta(minutes=settings.password_reset_expire_minutes),
        )
    if puser is not None:
        email_sender = getattr(request.app.state, "email_sender", None) or create_email_sender(settings)
        try:
            await email_sender.send_password_reset_email(
                to_email=puser.email,
                display_name=puser.display_name,
                token=raw_reset,
                expires_minutes=settings.password_reset_expire_minutes,
            )
        except Exception as exc:
            logger.warning("Failed to dispatch password reset email to %s: %s", puser.email, exc)
    return PasswordResetRequestResponse(
        reset_token=(
            None
            if (settings.is_production or puser is None)
            else raw_reset
        )
    )


@router.post("/password-reset/confirm", status_code=status.HTTP_204_NO_CONTENT)
async def confirm_platform_password_reset(
    payload: PasswordResetConfirmRequest,
    request: Request,
) -> Response:
    """Reset password using a valid reset token and revoke all active platform refresh tokens."""
    await _enforce_auth_rate_limit(
        request,
        action="password_reset_confirm",
        ip_limit_key="password_reset_confirm_ip",
    )
    db_manager = request.app.state.db_manager
    async with db_manager.session(system=True) as db_session:
        puser = await PlatformUserRepository(db_session).reset_password_by_token(
            raw_token=payload.token,
            new_password_hash=hash_password(payload.new_password),
        )
        await RefreshTokenRepository(db_session).revoke_all_for_platform_user(puser.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Superadmin Platform User Management (`/v1/platform/admin/users`)
# ---------------------------------------------------------------------------
admin_router = APIRouter(prefix="/v1/platform/admin", tags=["platform superadmin"])


@admin_router.get("/users", response_model=list[PlatformAdminUserItemResponse])
async def admin_list_platform_users(
    request: Request,
    limit: int = Query(default=200, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _admin: Optional[PlatformPrincipalContext] = Depends(authorize_platform_superadmin),
) -> list[PlatformAdminUserItemResponse]:
    """List all platform developer & superadmin accounts with owned App counts."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(system=True) as db_session:
        users = await PlatformUserRepository(db_session).list_platform_users(
            limit=limit, offset=offset
        )
        counts_rows = (
            await db_session.execute(
                select(AppModel.owner_user_id, func.count(AppModel.id))
                .where(
                    AppModel.owner_user_id.is_not(None),
                    AppModel.status != AppStatus.DELETED.value,
                )
                .group_by(AppModel.owner_user_id)
            )
        ).all()
        counts_by_owner = {row[0]: int(row[1]) for row in counts_rows}
        return [
            PlatformAdminUserItemResponse(
                **PlatformUserResponse.from_model(u).model_dump(),
                apps_count=counts_by_owner.get(u.id, 0),
            )
            for u in users
        ]


@admin_router.post(
    "/users",
    response_model=PlatformAdminUserItemResponse,
    status_code=status.HTTP_201_CREATED,
)
async def admin_create_platform_user(
    payload: AdminCreatePlatformUserRequest,
    request: Request,
    _admin: Optional[PlatformPrincipalContext] = Depends(authorize_platform_superadmin),
) -> PlatformAdminUserItemResponse:
    """Create a platform developer or superadmin account directly (superadmin / admin-key only)."""
    db_manager = request.app.state.db_manager
    settings = request.app.state.settings
    norm_email, canonical_email = validate_registration_email(
        payload.email,
        block_disposable=False,
    )
    async with db_manager.session(system=True) as db_session:
        puser = await PlatformUserRepository(db_session).create_platform_user(
            email=norm_email,
            password_hash=hash_password(payload.password),
            display_name=payload.display_name,
            role=payload.role.value,
            email_verified=payload.email_verified,
            canonical_email=canonical_email,
        )
        await get_or_create_developer_wallet(
            db_session,
            platform_user_id=puser.id,
            enforce_default=True,
            has_paid_default=(payload.role == PlatformUserRole.SUPERADMIN),
        )
        return PlatformAdminUserItemResponse(
            **PlatformUserResponse.from_model(puser).model_dump(),
            apps_count=0,
        )


@admin_router.patch("/users/{user_id}", response_model=PlatformAdminUserItemResponse)
async def admin_update_platform_user(
    user_id: uuid.UUID,
    payload: AdminUpdatePlatformUserRequest,
    request: Request,
    admin_ctx: Optional[PlatformPrincipalContext] = Depends(authorize_platform_superadmin),
) -> PlatformAdminUserItemResponse:
    """Update a platform user's display name, role, or active/disabled status."""
    if admin_ctx is not None and admin_ctx.platform_user_id == user_id:
        if payload.status == PlatformUserStatus.DISABLED:
            raise DomainError("Cannot disable the currently authenticated superadmin account")
        if payload.role == PlatformUserRole.DEVELOPER:
            raise DomainError("Cannot demote the currently authenticated superadmin account")

    db_manager = request.app.state.db_manager
    async with db_manager.session(system=True) as db_session:
        repo = PlatformUserRepository(db_session)
        puser = await repo.update_platform_user(
            user_id,
            display_name=payload.display_name,
            role=payload.role.value if payload.role is not None else None,
            status=payload.status.value if payload.status is not None else None,
        )
        if puser.status == PlatformUserStatus.DISABLED.value:
            await RefreshTokenRepository(db_session).revoke_all_for_platform_user(puser.id)
        apps_count = int(
            await db_session.scalar(
                select(func.count(AppModel.id)).where(
                    AppModel.owner_user_id == puser.id,
                    AppModel.status != AppStatus.DELETED.value,
                )
            )
            or 0
        )
        return PlatformAdminUserItemResponse(
            **PlatformUserResponse.from_model(puser).model_dump(),
            apps_count=apps_count,
        )
