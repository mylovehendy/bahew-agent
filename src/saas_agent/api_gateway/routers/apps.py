"""App, User, API Key, and JWT Token endpoints.

- `POST /v1/apps` is a platform-operator endpoint guarded by `X-Platform-Admin-Key`.
- App user & API key management endpoints require an App-level credential (`require_app_client`).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional
import uuid

from fastapi import APIRouter, Depends, Query, Request, Response, status
from pydantic import BaseModel, Field

from saas_agent.api_gateway.auth import (
    APP_MANAGE_SCOPE,
    DEFAULT_USER_SCOPES,
    PlatformPrincipalContext,
    PrincipalContext,
    authorize_app_creation,
    create_access_token,
    get_current_platform_user,
    get_current_principal,
    issue_user_access_token,
    require_app_client,
)
from saas_agent.api_gateway.cors import (
    validate_app_cors_allow_localhost,
    validate_app_cors_origins,
)
from saas_agent.api_gateway.routers.users import IssueTokenRequest, UserTokenResponse
from saas_agent.domain.exceptions import (
    DomainError,
    InvalidStateTransitionError,
    PermissionDeniedError,
    ResourceNotFoundError,
)
from sqlalchemy import select
from saas_agent.billing.plan_guard import (
    check_developer_max_apps,
    resolve_developer_plan,
    sync_plan_quotas_to_app,
)
from saas_agent.billing.wallet_service import (
    credit_wallet_topup,
    get_or_create_developer_wallet,
)
from saas_agent.domain.models import (
    AgentAppBindingModel,
    AgentModel,
    AppApiKeyModel,
    AppModel,
    AppStatus,
    CreditLedgerModel,
    CreditWalletModel,
    PlatformUserModel,
    PlatformUserRole,
    UserModel,
    UserStatus,
    utcnow,
)
from saas_agent.domain.repositories import (
    AgentRepository,
    AppRepository,
    AuditLogRepository,
    RefreshTokenRepository,
)

router = APIRouter(prefix="/v1", tags=["apps & auth"])

_DEVELOPER_MAX_INITIAL_RPM = 120
_DEVELOPER_MAX_INITIAL_TPM = 200_000
_DEVELOPER_MAX_INITIAL_CONCURRENT_RUNS = 10
_PLATFORM_RESERVED_APP_SETTINGS_KEYS = frozenset(
    {
        "storage_quota_bytes",
        "monthly_token_limit",
        "topup_requires_app_balance",
    }
)


def _normalize_and_validate_app_settings(settings_dict: dict[str, Any]) -> dict[str, Any]:
    """Validate business media policy keys inside `AppModel.settings`."""
    normalized = dict(settings_dict)
    if "credit_deduction_scope" in normalized and normalized["credit_deduction_scope"] is not None:
        raw_scope = str(normalized["credit_deduction_scope"]).strip().lower()
        if raw_scope not in ("user", "app"):
            raise DomainError("settings.credit_deduction_scope must be 'user' or 'app'")
        normalized["credit_deduction_scope"] = raw_scope
    if (
        "default_user_signup_credits" in normalized
        and normalized["default_user_signup_credits"] is not None
    ):
        raw_bonus = normalized["default_user_signup_credits"]
        if isinstance(raw_bonus, bool) or not isinstance(raw_bonus, int) or raw_bonus < 0:
            raise DomainError("settings.default_user_signup_credits must be a non-negative integer")
    if (
        "monthly_budget_micros" in normalized
        and normalized["monthly_budget_micros"] is not None
    ):
        raw_budget = normalized["monthly_budget_micros"]
        if isinstance(raw_budget, bool) or not isinstance(raw_budget, int) or raw_budget < 0:
            raise DomainError("settings.monthly_budget_micros must be a non-negative integer")
    if "cors_allow_origins" in normalized and normalized["cors_allow_origins"] is not None:
        normalized["cors_allow_origins"] = validate_app_cors_origins(
            normalized["cors_allow_origins"]
        )
    if "cors_allow_localhost" in normalized and normalized["cors_allow_localhost"] is not None:
        normalized["cors_allow_localhost"] = validate_app_cors_allow_localhost(
            normalized["cors_allow_localhost"]
        )
    return normalized


class CreateAppRequest(BaseModel):
    slug: str = Field(..., min_length=2, max_length=128)
    name: str = Field(..., min_length=1, max_length=255)
    service_external_sub: str = Field(default="app-service")
    service_display_name: str = Field(default="App Service")
    service_email: Optional[str] = None
    rpm_limit: int = Field(default=120, ge=1)
    tpm_limit: int = Field(default=200000, ge=1)
    max_concurrent_runs: int = Field(default=10, ge=1)
    monthly_budget_micros: Optional[int] = Field(default=None, ge=0, le=100_000_000_000)
    initial_balance_micros: Optional[int] = Field(default=None, ge=0, le=100_000_000_000)
    enforce_balance: Optional[bool] = None


class AppBootstrapResponse(BaseModel):
    app_id: uuid.UUID
    app_slug: str
    app_name: str
    owner_user_id: Optional[uuid.UUID] = None
    default_user_id: uuid.UUID
    access_token: str
    api_key: str
    api_key_prefix: str


class AppSummaryResponse(BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    status: str
    owner_user_id: Optional[uuid.UUID] = None
    owner_email: Optional[str] = None
    rpm_limit: int
    tpm_limit: int
    max_concurrent_runs: int
    settings: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_model(
        cls, app: AppModel, *, owner_email: Optional[str] = None
    ) -> AppSummaryResponse:
        return cls(
            id=app.id,
            slug=app.slug,
            name=app.name,
            status=app.status,
            owner_user_id=app.owner_user_id,
            owner_email=owner_email,
            rpm_limit=app.rpm_limit,
            tpm_limit=app.tpm_limit,
            max_concurrent_runs=app.max_concurrent_runs,
            settings=dict(app.settings or {}),
            created_at=app.created_at,
            updated_at=app.updated_at,
        )


class UpdateAppRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    status: Optional[AppStatus] = None
    rpm_limit: Optional[int] = Field(default=None, ge=1)
    tpm_limit: Optional[int] = Field(default=None, ge=1)
    max_concurrent_runs: Optional[int] = Field(default=None, ge=1)
    settings: Optional[dict[str, Any]] = None


class BindAgentToAppRequest(BaseModel):
    is_enabled: bool = True
    allowed_tools_override: Optional[list[str]] = None
    config_override: Optional[dict[str, Any]] = None


class AgentBindingResponse(BaseModel):
    id: uuid.UUID
    app_id: uuid.UUID
    agent_id: uuid.UUID
    agent_slug: str
    agent_name: str
    agent_owner_app_id: uuid.UUID
    is_enabled: bool
    allowed_tools_override: Optional[list[str]] = None
    config_override: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime


class CreateUserRequest(BaseModel):
    external_sub: str = Field(..., min_length=1, max_length=255)
    display_name: str = Field(..., min_length=1, max_length=255)
    email: Optional[str] = Field(default=None, max_length=255)


class UpdateUserRequest(BaseModel):
    display_name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    email: Optional[str] = Field(default=None, max_length=255)
    status: Optional[UserStatus] = None


class ExchangeUserTokenRequest(BaseModel):
    external_sub: str = Field(..., min_length=1, max_length=255)
    create_if_missing: bool = True
    display_name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    email: Optional[str] = Field(default=None, max_length=255)
    expires_in_minutes: Optional[int] = Field(default=None, ge=1, le=43200)


class UserResponse(BaseModel):
    id: uuid.UUID
    app_id: uuid.UUID
    external_sub: str
    display_name: str
    email: Optional[str] = None
    status: str
    access_token: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    @classmethod
    def from_model(cls, user: UserModel, access_token: Optional[str] = None) -> UserResponse:
        return cls(
            id=user.id,
            app_id=user.app_id,
            external_sub=user.external_sub,
            display_name=user.display_name,
            email=user.email,
            status=user.status,
            access_token=access_token,
            created_at=user.created_at,
            updated_at=user.updated_at,
        )


class ExchangeUserTokenResponse(UserResponse):
    refresh_token: Optional[str] = None
    token_type: str = "bearer"
    expires_in: int


class CreateApiKeyRequest(BaseModel):
    name: str
    scopes: list[str] = Field(
        default_factory=lambda: [
            "agents:read",
            "agents:write",
            "conversations:write",
            "runs:write",
            APP_MANAGE_SCOPE,
        ]
    )
    default_user_id: Optional[uuid.UUID] = None
    expires_at: Optional[datetime] = None


class RotateApiKeyRequest(BaseModel):
    expires_at: Optional[datetime] = None


class ApiKeySummary(BaseModel):
    """API key metadata. Never contains the secret."""

    id: uuid.UUID
    app_id: uuid.UUID
    name: str
    key_prefix: str
    scopes: list[str]
    default_user_id: Optional[uuid.UUID] = None
    is_active: bool
    expires_at: Optional[datetime] = None
    last_used_at: Optional[datetime] = None
    created_at: datetime

    @classmethod
    def from_model(cls, record: AppApiKeyModel) -> ApiKeySummary:
        return cls(
            id=record.id,
            app_id=record.app_id,
            name=record.name,
            key_prefix=record.key_prefix,
            scopes=list(record.scopes or []),
            default_user_id=record.default_user_id,
            is_active=record.is_active,
            expires_at=record.expires_at,
            last_used_at=record.last_used_at,
            created_at=record.created_at,
        )


class ApiKeyResponse(ApiKeySummary):
    """Returned only on create / rotate: the one time the raw secret is shown."""

    raw_api_key: str


def _validate_future_expiry(expires_at: Optional[datetime]) -> None:
    if expires_at is None:
        return
    if expires_at.tzinfo is None:
        raise DomainError("expires_at must include a timezone offset")
    if expires_at <= utcnow():
        raise DomainError("expires_at must be in the future")


@router.post(
    "/apps",
    response_model=AppBootstrapResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_app(
    payload: CreateAppRequest,
    request: Request,
    platform_ctx: Optional[PlatformPrincipalContext] = Depends(
        authorize_app_creation
    ),
) -> AppBootstrapResponse:
    """Register a new client App, its service user, App API Key, and management JWT."""
    db_manager = request.app.state.db_manager
    settings = request.app.state.settings

    # Cap initial quotas for regular self-serve developers.
    is_regular_dev = platform_ctx is not None and not platform_ctx.is_superadmin
    if is_regular_dev and (
        (payload.initial_balance_micros is not None and payload.initial_balance_micros > 0)
        or payload.enforce_balance is False
    ):
        raise PermissionDeniedError(
            "Only platform superadmins can set initial_balance_micros or disable enforce_balance"
        )
    eff_rpm = min(payload.rpm_limit, _DEVELOPER_MAX_INITIAL_RPM) if is_regular_dev else payload.rpm_limit
    eff_tpm = min(payload.tpm_limit, _DEVELOPER_MAX_INITIAL_TPM) if is_regular_dev else payload.tpm_limit
    eff_conc = (
        min(payload.max_concurrent_runs, _DEVELOPER_MAX_INITIAL_CONCURRENT_RUNS)
        if is_regular_dev
        else payload.max_concurrent_runs
    )
    require_verified_billing = bool(
        settings.billing_require_verified_payment
        or (settings.is_production and settings.stripe_webhook_secret)
    )

    # The app does not exist yet, so this platform operation runs as a system session.
    async with db_manager.session(system=True) as db_session:
        dev_plan = None
        if platform_ctx is not None:
            await check_developer_max_apps(
                db_session,
                platform_user_id=platform_ctx.platform_user_id,
                is_superadmin=platform_ctx.is_superadmin,
            )
            dev_plan = await resolve_developer_plan(db_session, platform_ctx.platform_user_id)
            if dev_plan is not None and is_regular_dev:
                eff_rpm = max(eff_rpm, int(dev_plan.rpm_limit))
                eff_tpm = max(eff_tpm, int(dev_plan.tpm_limit))
                eff_conc = max(eff_conc, int(dev_plan.max_concurrent_runs))

        repo = AppRepository(db_session)
        app = await repo.create_app(
            slug=payload.slug,
            name=payload.name,
            owner_user_id=(
                platform_ctx.platform_user_id if platform_ctx is not None else None
            ),
            rpm_limit=eff_rpm,
            tpm_limit=eff_tpm,
            max_concurrent_runs=eff_conc,
        )
        if dev_plan is not None:
            sync_plan_quotas_to_app(app, dev_plan)
            await db_session.flush()
        if payload.monthly_budget_micros is not None and payload.monthly_budget_micros > 0:
            app.settings = {
                **dict(app.settings or {}),
                "monthly_budget_micros": int(payload.monthly_budget_micros),
            }
            await db_session.flush()

        if app.owner_user_id is not None:
            owner_is_superadmin = bool(platform_ctx is not None and platform_ctx.is_superadmin)
            dev_wallet = await get_or_create_developer_wallet(
                db_session,
                platform_user_id=app.owner_user_id,
                for_update=True,
                enforce_default=True,
                has_paid_default=owner_is_superadmin,
            )
            if payload.enforce_balance is not None and not is_regular_dev:
                dev_wallet.enforce_balance = bool(payload.enforce_balance)
                dev_wallet.updated_at = utcnow()
            if (
                payload.initial_balance_micros is not None
                and payload.initial_balance_micros > 0
                and not is_regular_dev
            ):
                await credit_wallet_topup(
                    db_session,
                    app_id=app.id,
                    platform_user_id=app.owner_user_id,
                    amount_micros=int(payload.initial_balance_micros),
                    entry_type="grant",
                    reference_type="app_create",
                    reference_id=str(app.id),
                    description=f"Initial balance granted on app create ({app.slug})",
                    mark_paid=True,
                )
            await db_session.flush()
        elif (
            require_verified_billing
            or payload.initial_balance_micros is not None
            or payload.enforce_balance is not None
        ):
            init_bal = int(payload.initial_balance_micros or 0)
            init_enforce = (
                bool(payload.enforce_balance)
                if payload.enforce_balance is not None
                else True
            )
            app_wallet = CreditWalletModel(
                app_id=app.id,
                balance_micros=init_bal,
                enforce_balance=init_enforce,
            )
            db_session.add(app_wallet)
            await db_session.flush()
            if init_bal > 0:
                db_session.add(
                    CreditLedgerModel(
                        app_id=app.id,
                        wallet_id=app_wallet.id,
                        entry_type="grant",
                        amount_micros=init_bal,
                        balance_after_micros=init_bal,
                        reference_type="app_create",
                        reference_id=str(app.id),
                        description=f"Initial balance granted on app create ({app.slug})",
                    )
                )
                await db_session.flush()
        service_user = await repo.create_user(
            app_id=app.id,
            external_sub=payload.service_external_sub,
            display_name=payload.service_display_name,
            email=payload.service_email,
        )
        key_record, raw_secret = await repo.create_api_key(
            app_id=app.id,
            name="Default App Key",
            scopes=["*", APP_MANAGE_SCOPE],
            default_user_id=service_user.id,
        )
        token = create_access_token(
            app_id=app.id,
            user_id=service_user.id,
            scopes=["*", APP_MANAGE_SCOPE],
            settings=settings,
        )
        await AuditLogRepository(db_session).record_event(
            app_id=app.id,
            actor_user_id=service_user.id,
            action="app.create",
            resource_type="app",
            resource_id=str(app.id),
            details={
                "slug": app.slug,
                "name": app.name,
                "owner_user_id": (
                    str(platform_ctx.platform_user_id)
                    if platform_ctx is not None
                    else None
                ),
            },
            ip_address=request.client.host if request.client else None,
        )
        return AppBootstrapResponse(
            app_id=app.id,
            app_slug=app.slug,
            app_name=app.name,
            owner_user_id=app.owner_user_id,
            default_user_id=service_user.id,
            access_token=token,
            api_key=raw_secret,
            api_key_prefix=key_record.key_prefix,
        )


async def _resolve_accessible_app(
    repo: AppRepository,
    app_id: uuid.UUID,
    platform_user: PlatformPrincipalContext,
) -> AppModel:
    if platform_user.is_superadmin:
        return await repo.get_non_deleted_app(app_id)
    return await repo.get_owned_app(app_id, platform_user.platform_user_id)


@router.get("/apps", response_model=list[AppSummaryResponse])
async def list_my_platform_apps(
    request: Request,
    include_suspended: bool = Query(default=True),
    platform_user: PlatformPrincipalContext = Depends(get_current_platform_user),
) -> list[AppSummaryResponse]:
    """List non-deleted Apps owned by the Platform User (or all Apps for superadmin)."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(system=True) as db_session:
        repo = AppRepository(db_session)
        if platform_user.is_superadmin:
            apps = await repo.list_all_apps(include_suspended=include_suspended)
        else:
            apps = await repo.list_apps_for_owner(
                platform_user.platform_user_id,
                include_suspended=include_suspended,
            )
        owner_ids = {a.owner_user_id for a in apps if a.owner_user_id is not None}
        owner_emails: dict[uuid.UUID, str] = {}
        if owner_ids:
            rows = (
                await db_session.execute(
                    select(PlatformUserModel.id, PlatformUserModel.email).where(
                        PlatformUserModel.id.in_(owner_ids)
                    )
                )
            ).all()
            owner_emails = {row[0]: row[1] for row in rows}
        return [
            AppSummaryResponse.from_model(
                a,
                owner_email=(
                    owner_emails.get(a.owner_user_id)
                    if a.owner_user_id is not None
                    else None
                ),
            )
            for a in apps
        ]


@router.get("/apps/me")
async def get_my_app(
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> dict[str, Any]:
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        repo = AppRepository(db_session)
        app = await repo.get_app(principal.app_id)
        return {
            "id": str(app.id),
            "slug": app.slug,
            "name": app.name,
            "status": app.status,
            "rpm_limit": app.rpm_limit,
            "tpm_limit": app.tpm_limit,
            "max_concurrent_runs": app.max_concurrent_runs,
            "current_user_id": str(principal.user_id),
            "auth_type": principal.auth_type,
            "is_app_client": principal.is_app_client,
        }


@router.get("/apps/me/agents", response_model=list[AgentBindingResponse])
async def list_my_app_bound_agents(
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> list[AgentBindingResponse]:
    """List all enabled Agents (owned or bound) accessible to the authenticated App."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        bindings = await AgentRepository(db_session).list_bindings_for_app(
            principal.app_id
        )
    if not bindings:
        return []
    agent_ids = [b.agent_id for b in bindings if b.is_enabled]
    if not agent_ids:
        return []
    async with db_manager.session(system=True) as sys_session:
        agents = (
            await sys_session.scalars(
                select(AgentModel).where(
                    AgentModel.id.in_(agent_ids),
                    AgentModel.is_active.is_(True),
                )
            )
        ).all()
        by_id = {a.id: a for a in agents}
    out: list[AgentBindingResponse] = []
    for b in bindings:
        if not b.is_enabled:
            continue
        ag = by_id.get(b.agent_id)
        if ag is None:
            continue
        out.append(
            AgentBindingResponse(
                id=b.id,
                app_id=b.app_id,
                agent_id=b.agent_id,
                agent_slug=ag.slug,
                agent_name=ag.name,
                agent_owner_app_id=ag.app_id,
                is_enabled=b.is_enabled,
                allowed_tools_override=b.allowed_tools_override,
                config_override=dict(b.config_override or {}),
                created_at=b.created_at,
                updated_at=b.updated_at,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Users (App client)
# ---------------------------------------------------------------------------
@router.post(
    "/apps/users",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_app_user(
    payload: CreateUserRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> UserResponse:
    db_manager = request.app.state.db_manager
    settings = request.app.state.settings
    async with db_manager.session(app_id=principal.app_id) as db_session:
        repo = AppRepository(db_session)
        user = await repo.create_user(
            app_id=principal.app_id,
            external_sub=payload.external_sub,
            display_name=payload.display_name,
            email=payload.email,
        )
        media_svc = getattr(request.app.state, "media_service", None)
        if media_svc is not None:
            await media_svc._credits.get_or_create_wallet(
                db_session,
                app_id=principal.app_id,
                user_id=user.id,
                settings=settings,
                grant_signup_bonus=True,
            )
        token, _ = issue_user_access_token(
            app_id=principal.app_id,
            user_id=user.id,
            scopes=list(DEFAULT_USER_SCOPES),
            settings=settings,
        )
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="user.create",
            resource_type="user",
            resource_id=str(user.id),
            details={"external_sub": user.external_sub},
            ip_address=request.client.host if request.client else None,
        )
        return UserResponse.from_model(user, access_token=token)


@router.get("/apps/users", response_model=list[UserResponse])
async def list_app_users(
    request: Request,
    status_filter: Optional[UserStatus] = Query(default=None, alias="status"),
    external_sub: Optional[str] = Query(default=None),
    q: Optional[str] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    principal: PrincipalContext = Depends(require_app_client),
) -> list[UserResponse]:
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        users = await AppRepository(db_session).list_users(
            principal.app_id,
            status=status_filter.value if status_filter is not None else None,
            external_sub=external_sub,
            q=q,
            limit=limit,
            offset=offset,
        )
        return [UserResponse.from_model(u) for u in users]


@router.post(
    "/apps/users/exchange-token",
    response_model=ExchangeUserTokenResponse,
)
async def exchange_app_user_token(
    payload: ExchangeUserTokenRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> ExchangeUserTokenResponse:
    """Resolve an existing user by `external_sub` (provisioning by default) and mint an end-user JWT."""
    db_manager = request.app.state.db_manager
    settings = request.app.state.settings
    async with db_manager.session(app_id=principal.app_id) as db_session:
        repo = AppRepository(db_session)
        user = await repo.find_user_by_external_sub(
            principal.app_id, payload.external_sub
        )
        if user is None:
            if not payload.create_if_missing:
                raise ResourceNotFoundError("User", payload.external_sub)
            user = await repo.create_user(
                app_id=principal.app_id,
                external_sub=payload.external_sub,
                display_name=payload.display_name or payload.external_sub,
                email=payload.email,
            )
            media_svc = getattr(request.app.state, "media_service", None)
            if media_svc is not None:
                await media_svc._credits.get_or_create_wallet(
                    db_session,
                    app_id=principal.app_id,
                    user_id=user.id,
                    settings=settings,
                    grant_signup_bonus=True,
                )
        if user.status != UserStatus.ACTIVE.value:
            raise InvalidStateTransitionError(
                "Cannot issue access token for a disabled user"
            )
        token, expires_in = issue_user_access_token(
            app_id=principal.app_id,
            user_id=user.id,
            scopes=list(DEFAULT_USER_SCOPES),
            settings=settings,
            expires_in_minutes=payload.expires_in_minutes,
        )
        _, refresh_raw = await RefreshTokenRepository(db_session).issue_token(
            subject_type="runtime",
            app_id=principal.app_id,
            user_id=user.id,
            scopes=list(DEFAULT_USER_SCOPES),
            expires_days=settings.refresh_token_expire_days,
        )
        return ExchangeUserTokenResponse(
            **UserResponse.from_model(user, access_token=token).model_dump(),
            refresh_token=refresh_raw,
            expires_in=expires_in,
        )


@router.get("/apps/users/{user_id}", response_model=UserResponse)
async def get_app_user(
    user_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> UserResponse:
    """Retrieve a single user within the caller's app."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        user = await AppRepository(db_session).get_user(
            principal.app_id, user_id
        )
        return UserResponse.from_model(user)


@router.patch("/apps/users/{user_id}", response_model=UserResponse)
async def update_app_user(
    user_id: uuid.UUID,
    payload: UpdateUserRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> UserResponse:
    """Update profile or status. `status=disabled` blocks all of the user's credentials."""
    db_manager = request.app.state.db_manager
    clear_email = "email" in payload.model_fields_set and payload.email is None
    async with db_manager.session(app_id=principal.app_id) as db_session:
        repo = AppRepository(db_session)
        user = await repo.update_user(
            principal.app_id,
            user_id,
            display_name=payload.display_name,
            email=payload.email,
            clear_email=clear_email,
            status=payload.status.value if payload.status is not None else None,
        )
        if user.status == UserStatus.DISABLED.value:
            await RefreshTokenRepository(db_session).revoke_all_for_runtime_user(
                principal.app_id, user_id
            )
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="user.update",
            resource_type="user",
            resource_id=str(user.id),
            details={"status": user.status},
            ip_address=request.client.host if request.client else None,
        )
        return UserResponse.from_model(user)


@router.delete(
    "/apps/users/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def deactivate_app_user(
    user_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> Response:
    """Soft-disable an app user (idempotent; preserves audit and usage history)."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        repo = AppRepository(db_session)
        current = await repo.get_user(principal.app_id, user_id)
        if current.status != UserStatus.DISABLED.value:
            await repo.update_user(
                principal.app_id,
                user_id,
                status=UserStatus.DISABLED.value,
            )
            await RefreshTokenRepository(db_session).revoke_all_for_runtime_user(
                principal.app_id, user_id
            )
            await AuditLogRepository(db_session).record_event(
                app_id=principal.app_id,
                actor_user_id=principal.user_id,
                action="user.disable",
                resource_type="user",
                resource_id=str(user_id),
                details={"external_sub": current.external_sub},
                ip_address=request.client.host if request.client else None,
            )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/apps/users/{user_id}/token", response_model=UserTokenResponse)
async def issue_app_user_token(
    user_id: uuid.UUID,
    request: Request,
    payload: Optional[IssueTokenRequest] = None,
    principal: PrincipalContext = Depends(require_app_client),
) -> UserTokenResponse:
    """Mint a fresh end-user JWT access token for an active user in the caller's app."""
    db_manager = request.app.state.db_manager
    settings = request.app.state.settings
    expires_in_minutes = payload.expires_in_minutes if payload is not None else None

    async with db_manager.session(app_id=principal.app_id) as db_session:
        user = await AppRepository(db_session).get_user(
            principal.app_id, user_id
        )
        if user.status != UserStatus.ACTIVE.value:
            raise InvalidStateTransitionError(
                "Cannot issue access token for a disabled user"
            )
        token_scopes = list(DEFAULT_USER_SCOPES)
        token, expires_in = issue_user_access_token(
            app_id=principal.app_id,
            user_id=user.id,
            scopes=token_scopes,
            settings=settings,
            expires_in_minutes=expires_in_minutes,
        )
        _, refresh_raw = await RefreshTokenRepository(db_session).issue_token(
            subject_type="runtime",
            app_id=principal.app_id,
            user_id=user.id,
            scopes=token_scopes,
            expires_days=settings.refresh_token_expire_days,
        )
        return UserTokenResponse(
            access_token=token,
            refresh_token=refresh_raw,
            expires_in=expires_in,
            user_id=user.id,
            app_id=principal.app_id,
            scopes=token_scopes,
        )


# ---------------------------------------------------------------------------
# API Keys (App client)
# ---------------------------------------------------------------------------
@router.post(
    "/apps/api-keys",
    response_model=ApiKeyResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_app_api_key(
    payload: CreateApiKeyRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> ApiKeyResponse:
    _validate_future_expiry(payload.expires_at)
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        repo = AppRepository(db_session)
        default_user_id = payload.default_user_id or principal.user_id
        # The bound service identity must belong to the caller's app.
        await repo.get_user(principal.app_id, default_user_id)
        record, raw_secret = await repo.create_api_key(
            app_id=principal.app_id,
            name=payload.name,
            scopes=payload.scopes,
            default_user_id=default_user_id,
            expires_at=payload.expires_at,
        )
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="api_key.create",
            resource_type="app_api_key",
            resource_id=str(record.id),
            details={"name": record.name, "scopes": list(record.scopes or [])},
            ip_address=request.client.host if request.client else None,
        )
        return ApiKeyResponse(
            **ApiKeySummary.from_model(record).model_dump(), raw_api_key=raw_secret
        )


@router.get("/apps/api-keys", response_model=list[ApiKeySummary])
async def list_app_api_keys(
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> list[ApiKeySummary]:
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        records = await AppRepository(db_session).list_api_keys(principal.app_id)
        return [ApiKeySummary.from_model(r) for r in records]


@router.delete("/apps/api-keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_app_api_key(
    key_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> Response:
    """Revoke (deactivate) a key. The record is kept for audit; revoking twice is a no-op."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        await AppRepository(db_session).revoke_api_key(principal.app_id, key_id)
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="api_key.revoke",
            resource_type="app_api_key",
            resource_id=str(key_id),
            details={},
            ip_address=request.client.host if request.client else None,
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/apps/api-keys/{key_id}/rotate",
    response_model=ApiKeyResponse,
    status_code=status.HTTP_201_CREATED,
)
async def rotate_app_api_key(
    key_id: uuid.UUID,
    request: Request,
    payload: Optional[RotateApiKeyRequest] = None,
    principal: PrincipalContext = Depends(require_app_client),
) -> ApiKeyResponse:
    """Issue a new secret with the same name, scopes and identity; the old key stops working immediately."""
    expires_at = payload.expires_at if payload is not None else None
    _validate_future_expiry(expires_at)
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        record, raw_secret = await AppRepository(db_session).rotate_api_key(
            principal.app_id, key_id, expires_at=expires_at
        )
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="api_key.rotate",
            resource_type="app_api_key",
            resource_id=str(record.id),
            details={"rotated_from_key_id": str(key_id)},
            ip_address=request.client.host if request.client else None,
        )
        return ApiKeyResponse(
            **ApiKeySummary.from_model(record).model_dump(), raw_api_key=raw_secret
        )


# ---------------------------------------------------------------------------
# Platform-Owned Multi-App Management (registered after static /apps/* routes)
# ---------------------------------------------------------------------------
@router.get("/apps/{app_id}", response_model=AppSummaryResponse)
async def get_owned_app_detail(
    app_id: uuid.UUID,
    request: Request,
    platform_user: PlatformPrincipalContext = Depends(get_current_platform_user),
) -> AppSummaryResponse:
    """Retrieve an App accessible to the authenticated Platform User (any non-deleted App for superadmin)."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(system=True) as db_session:
        app = await _resolve_accessible_app(
            AppRepository(db_session), app_id, platform_user
        )
        owner_email: Optional[str] = None
        if app.owner_user_id is not None:
            owner_email = await db_session.scalar(
                select(PlatformUserModel.email).where(
                    PlatformUserModel.id == app.owner_user_id
                )
            )
        return AppSummaryResponse.from_model(app, owner_email=owner_email)


@router.patch("/apps/{app_id}", response_model=AppSummaryResponse)
async def update_owned_app(
    app_id: uuid.UUID,
    payload: UpdateAppRequest,
    request: Request,
    platform_user: PlatformPrincipalContext = Depends(get_current_platform_user),
) -> AppSummaryResponse:
    """Update name, status (`active`/`suspended`), quotas, or settings of an accessible App."""
    if payload.status == AppStatus.DELETED:
        raise DomainError("Use DELETE /v1/apps/{app_id} to delete an App")
    validated_settings = (
        _normalize_and_validate_app_settings(payload.settings)
        if payload.settings is not None
        else None
    )
    db_manager = request.app.state.db_manager
    async with db_manager.session(system=True) as db_session:
        repo = AppRepository(db_session)
        status_val = payload.status.value if payload.status is not None else None
        if platform_user.is_superadmin:
            app = await repo.update_app_admin(
                app_id,
                name=payload.name,
                status=status_val,
                rpm_limit=payload.rpm_limit,
                tpm_limit=payload.tpm_limit,
                max_concurrent_runs=payload.max_concurrent_runs,
                settings=validated_settings,
            )
        else:
            current_app = await repo.get_owned_app(
                app_id, platform_user.platform_user_id
            )
            if payload.rpm_limit is not None and payload.rpm_limit != current_app.rpm_limit:
                raise PermissionDeniedError(
                    "Only platform superadmins or billing plans can modify rpm_limit"
                )
            if payload.tpm_limit is not None and payload.tpm_limit != current_app.tpm_limit:
                raise PermissionDeniedError(
                    "Only platform superadmins or billing plans can modify tpm_limit"
                )
            if (
                payload.max_concurrent_runs is not None
                and payload.max_concurrent_runs != current_app.max_concurrent_runs
            ):
                raise PermissionDeniedError(
                    "Only platform superadmins or billing plans can modify max_concurrent_runs"
                )
            if validated_settings is not None:
                existing_settings = dict(current_app.settings or {})
                for key in _PLATFORM_RESERVED_APP_SETTINGS_KEYS:
                    if key in validated_settings:
                        if validated_settings[key] != existing_settings.get(key):
                            raise PermissionDeniedError(
                                f"Only platform superadmins or billing plans can modify app setting '{key}'"
                            )
                    elif key in existing_settings:
                        # Preserve platform-reserved quota keys when omitted by a developer client
                        validated_settings[key] = existing_settings[key]
            app = await repo.update_owned_app(
                app_id,
                platform_user.platform_user_id,
                name=payload.name,
                status=status_val,
                rpm_limit=None,
                tpm_limit=None,
                max_concurrent_runs=None,
                settings=validated_settings,
            )
        await AuditLogRepository(db_session).record_event(
            app_id=app.id,
            actor_user_id=None,
            action="app.update",
            resource_type="app",
            resource_id=str(app.id),
            details={
                "platform_user_id": str(platform_user.platform_user_id),
                "superadmin": platform_user.is_superadmin,
                "status": app.status,
            },
            ip_address=request.client.host if request.client else None,
        )
        response = AppSummaryResponse.from_model(app)
    cors_manager = getattr(request.app.state, "cors_manager", None)
    if cors_manager is not None:
        await cors_manager.reload_and_broadcast()
    return response


@router.delete("/apps/{app_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_owned_app(
    app_id: uuid.UUID,
    request: Request,
    platform_user: PlatformPrincipalContext = Depends(get_current_platform_user),
) -> Response:
    """Soft-delete an accessible App."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(system=True) as db_session:
        repo = AppRepository(db_session)
        if platform_user.is_superadmin:
            app = await repo.delete_app_admin(app_id)
        else:
            app = await repo.delete_owned_app(
                app_id, platform_user.platform_user_id
            )
        await AuditLogRepository(db_session).record_event(
            app_id=app.id,
            actor_user_id=None,
            action="app.delete",
            resource_type="app",
            resource_id=str(app.id),
            details={
                "platform_user_id": str(platform_user.platform_user_id),
                "superadmin": platform_user.is_superadmin,
            },
            ip_address=request.client.host if request.client else None,
        )
    cors_manager = getattr(request.app.state, "cors_manager", None)
    if cors_manager is not None:
        await cors_manager.reload_and_broadcast()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/apps/{app_id}/token", response_model=UserTokenResponse)
async def issue_owned_app_management_token(
    app_id: uuid.UUID,
    request: Request,
    payload: Optional[IssueTokenRequest] = None,
    platform_user: PlatformPrincipalContext = Depends(get_current_platform_user),
) -> UserTokenResponse:
    """Mint an App-scoped management JWT (`app:manage`) for an active accessible App."""
    db_manager = request.app.state.db_manager
    settings = request.app.state.settings
    expires_in_minutes = payload.expires_in_minutes if payload is not None else None

    async with db_manager.session(system=True) as db_session:
        repo = AppRepository(db_session)
        app = await _resolve_accessible_app(repo, app_id, platform_user)
        if app.status != AppStatus.ACTIVE.value:
            raise InvalidStateTransitionError(
                f"Cannot issue management token for app in status '{app.status}'"
            )
        users = await repo.list_users(app.id, status=UserStatus.ACTIVE.value, limit=1)
        if not users:
            raise ResourceNotFoundError("User", "app-service")
        svc_user = users[0]
        mgmt_scopes = ["*", APP_MANAGE_SCOPE]
        token, expires_in = issue_user_access_token(
            app_id=app.id,
            user_id=svc_user.id,
            scopes=mgmt_scopes,
            settings=settings,
            expires_in_minutes=expires_in_minutes,
        )
        return UserTokenResponse(
            access_token=token,
            expires_in=expires_in,
            user_id=svc_user.id,
            app_id=app.id,
            scopes=mgmt_scopes,
        )


@router.post(
    "/apps/{app_id}/agents/{agent_id}/bind",
    response_model=AgentBindingResponse,
)
async def bind_agent_to_owned_app(
    app_id: uuid.UUID,
    agent_id: uuid.UUID,
    request: Request,
    payload: Optional[BindAgentToAppRequest] = None,
    platform_user: PlatformPrincipalContext = Depends(get_current_platform_user),
) -> AgentBindingResponse:
    """Bind an active Agent to a target accessible App with optional overrides."""
    db_manager = request.app.state.db_manager
    req = payload or BindAgentToAppRequest()
    async with db_manager.session(system=True) as db_session:
        app_repo = AppRepository(db_session)
        await _resolve_accessible_app(app_repo, app_id, platform_user)
        agent = await db_session.scalar(
            select(AgentModel).where(
                AgentModel.id == agent_id,
                AgentModel.is_active.is_(True),
            )
        )
        if agent is None:
            raise ResourceNotFoundError("Agent", str(agent_id))
        # Regular developers can only bind Agents belonging to an App they own
        if not platform_user.is_superadmin:
            await app_repo.get_owned_app(agent.app_id, platform_user.platform_user_id)

        binding = await AgentRepository(db_session).bind_agent_to_app(
            target_app_id=app_id,
            agent_id=agent_id,
            is_enabled=req.is_enabled,
            allowed_tools_override=req.allowed_tools_override,
            config_override=req.config_override,
        )
        await AuditLogRepository(db_session).record_event(
            app_id=app_id,
            actor_user_id=None,
            action="agent.bind",
            resource_type="agent_app_binding",
            resource_id=str(binding.id),
            details={
                "agent_id": str(agent_id),
                "is_enabled": binding.is_enabled,
                "platform_user_id": str(platform_user.platform_user_id),
            },
            ip_address=request.client.host if request.client else None,
        )
        return AgentBindingResponse(
            id=binding.id,
            app_id=binding.app_id,
            agent_id=binding.agent_id,
            agent_slug=agent.slug,
            agent_name=agent.name,
            agent_owner_app_id=agent.app_id,
            is_enabled=binding.is_enabled,
            allowed_tools_override=binding.allowed_tools_override,
            config_override=dict(binding.config_override or {}),
            created_at=binding.created_at,
            updated_at=binding.updated_at,
        )


@router.get("/apps/{app_id}/agents", response_model=list[AgentBindingResponse])
async def list_owned_app_agent_bindings(
    app_id: uuid.UUID,
    request: Request,
    platform_user: PlatformPrincipalContext = Depends(get_current_platform_user),
) -> list[AgentBindingResponse]:
    """List all Agent bindings configured for an owned App."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(system=True) as db_session:
        await _resolve_accessible_app(
            AppRepository(db_session), app_id, platform_user
        )
        bindings = await AgentRepository(db_session).list_bindings_for_app(app_id)
        if not bindings:
            return []
        agents = (
            await db_session.scalars(
                select(AgentModel).where(
                    AgentModel.id.in_([b.agent_id for b in bindings])
                )
            )
        ).all()
        by_id = {a.id: a for a in agents}
        return [
            AgentBindingResponse(
                id=b.id,
                app_id=b.app_id,
                agent_id=b.agent_id,
                agent_slug=by_id[b.agent_id].slug,
                agent_name=by_id[b.agent_id].name,
                agent_owner_app_id=by_id[b.agent_id].app_id,
                is_enabled=b.is_enabled,
                allowed_tools_override=b.allowed_tools_override,
                config_override=dict(b.config_override or {}),
                created_at=b.created_at,
                updated_at=b.updated_at,
            )
            for b in bindings
            if b.agent_id in by_id
        ]


@router.delete(
    "/apps/{app_id}/agents/{agent_id}/bind",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def unbind_agent_from_owned_app(
    app_id: uuid.UUID,
    agent_id: uuid.UUID,
    request: Request,
    platform_user: PlatformPrincipalContext = Depends(get_current_platform_user),
) -> Response:
    """Remove an Agent binding from an owned App."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(system=True) as db_session:
        await _resolve_accessible_app(
            AppRepository(db_session), app_id, platform_user
        )
        await AgentRepository(db_session).unbind_agent_from_app(app_id, agent_id)
        await AuditLogRepository(db_session).record_event(
            app_id=app_id,
            actor_user_id=None,
            action="agent.unbind",
            resource_type="agent_app_binding",
            resource_id=str(agent_id),
            details={"platform_user_id": str(platform_user.platform_user_id)},
            ip_address=request.client.host if request.client else None,
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
