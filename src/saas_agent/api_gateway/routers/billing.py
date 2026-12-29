"""SaaS Billing Plans, App Subscriptions, Credit Wallet, and Ledger REST API."""

from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import hmac
import json
import math
import time
from typing import Any, Literal, Optional
import uuid

from fastapi import APIRouter, Depends, Header, Query, Request, status
from fastapi.responses import JSONResponse, PlainTextResponse
import httpx
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from saas_agent.api_gateway.auth import (
    PlatformPrincipalContext,
    PrincipalContext,
    authorize_platform_superadmin,
    get_current_platform_user,
    is_platform_admin_request,
    require_app_client,
    require_platform_admin,
)
from saas_agent.billing.payment_order_service import (
    create_payment_order as svc_create_payment_order,
    get_payment_providers_status,
    handle_alipay_notification as svc_handle_alipay_notification,
    handle_wechat_pay_notification as svc_handle_wechat_pay_notification,
    list_payment_orders as svc_list_payment_orders,
    sync_payment_order_status as svc_sync_payment_order_status,
)
from saas_agent.billing.plan_guard import (
    get_developer_usage_quotas,
    sync_plan_quotas_to_app,
)
from saas_agent.billing.wallet_service import (
    ResolvedWalletContext,
    credit_wallet_topup as svc_credit_wallet_topup,
    get_app_monthly_spent_micros,
    get_or_create_developer_wallet,
    resolve_billing_wallet,
)
from saas_agent.config import Settings
from saas_agent.domain.exceptions import (
    AuthenticationError,
    ConflictError,
    DomainError,
    PaymentRequiredError,
    PermissionDeniedError,
    ResourceNotFoundError,
)
from saas_agent.domain.models import (
    AppModel,
    CreditLedgerModel,
    CreditWalletModel,
    DeveloperCreditLedgerModel,
    DeveloperCreditWalletModel,
    DeveloperSubscriptionModel,
    PaymentOrderModel,
    PlanModel,
    PlatformUserModel,
    PlatformUserRole,
    SubscriptionModel,
    utcnow,
)
from saas_agent.domain.repositories import AuditLogRepository

router = APIRouter(tags=["billing & plans"])

_DEFAULT_PLANS: tuple[dict[str, Any], ...] = (
    {
        "slug": "free",
        "name": "Free Tier",
        "description": "Zero-friction BYOK (LLM, Media & E2B Sandbox) with generous defaults",
        "price_cents_monthly": 0,
        "monthly_credits_micros": 0,  # Extra bonus: $0.00 (no recurring bonus; new devs receive one-time $1 trial)
        "rpm_limit": 60,
        "tpm_limit": 200_000,
        "max_concurrent_runs": 10,
        "storage_quota_bytes": 500 * 1024 * 1024,
        "monthly_token_limit": 0,
        "max_apps": 0,
        "monthly_run_limit": 0,
        "retention_days": 0,
        "sandbox_minutes_monthly": 0,
        "features": {
            "webhooks": True,
            "knowledge_rag": True,
            "sandbox": True,
            "routines": True,
            "live_voice": True,
            "custom_oidc": True,
        },
    },
    {
        "slug": "indie",
        "name": "Indie Plan",
        "description": "Solo developer & early production multi-client apps",
        "price_cents_monthly": 1900,
        "monthly_credits_micros": 4_000_000,  # Extra bonus: $4.00 (~21%) -> $19 + $4 = $23.00 total wallet credit
        "rpm_limit": 120,
        "tpm_limit": 500_000,
        "max_concurrent_runs": 15,
        "storage_quota_bytes": 1024 * 1024 * 1024,
        "monthly_token_limit": 0,
        "max_apps": 0,
        "monthly_run_limit": 0,
        "retention_days": 90,
        "sandbox_minutes_monthly": 0,
        "features": {
            "webhooks": True,
            "knowledge_rag": True,
            "sandbox": True,
            "routines": True,
            "live_voice": True,
            "custom_oidc": True,
        },
    },
    {
        "slug": "pro",
        "name": "Pro Plan",
        "description": "Production multi-client SaaS workload tier",
        "price_cents_monthly": 4900,
        "monthly_credits_micros": 10_000_000,  # Extra bonus: $10.00 (~20.4%) -> $49 + $10 = $59.00 total wallet credit
        "rpm_limit": 300,
        "tpm_limit": 1_000_000,
        "max_concurrent_runs": 30,
        "storage_quota_bytes": 5 * 1024 * 1024 * 1024,
        "monthly_token_limit": 0,
        "max_apps": 0,
        "monthly_run_limit": 0,
        "retention_days": 180,
        "sandbox_minutes_monthly": 0,
        "features": {
            "webhooks": True,
            "knowledge_rag": True,
            "sandbox": True,
            "routines": True,
            "live_voice": True,
            "custom_oidc": True,
            "cross_app_agents": True,
        },
    },
    {
        "slug": "enterprise",
        "name": "Enterprise Plan",
        "description": "High-concurrency isolated cluster limits",
        "price_cents_monthly": 29900,
        "monthly_credits_micros": 60_000_000,  # Extra bonus: $60.00 (~20.1%) -> $299 + $60 = $359.00 total wallet credit
        "rpm_limit": 2000,
        "tpm_limit": 10_000_000,
        "max_concurrent_runs": 200,
        "storage_quota_bytes": 20 * 1024 * 1024 * 1024,
        "monthly_token_limit": 0,  # Unlimited
        "max_apps": 0,
        "monthly_run_limit": 0,
        "retention_days": 365,
        "sandbox_minutes_monthly": 0,
        "features": {
            "webhooks": True,
            "knowledge_rag": True,
            "sandbox": True,
            "routines": True,
            "live_voice": True,
            "custom_oidc": True,
            "cross_app_agents": True,
            "sla": True,
        },
    },
)


async def ensure_default_plans(db_session: AsyncSession) -> list[PlanModel]:
    """Ensure built-in SaaS plans exist in `plans` table idempotently."""
    existing = (
        await db_session.scalars(select(PlanModel).order_by(PlanModel.price_cents_monthly.asc()))
    ).all()
    by_slug = {p.slug: p for p in existing}
    created: list[PlanModel] = []
    for spec in _DEFAULT_PLANS:
        if spec["slug"] not in by_slug:
            plan = PlanModel(**spec, is_active=True)
            db_session.add(plan)
            created.append(plan)
    if created:
        await db_session.flush()
    return (
        await db_session.scalars(
            select(PlanModel)
            .where(PlanModel.is_active.is_(True))
            .order_by(PlanModel.price_cents_monthly.asc())
        )
    ).all()  # type: ignore[return-value]


class CreatePlanRequest(BaseModel):
    slug: str = Field(..., min_length=2, max_length=64, pattern=r"^[a-z0-9][a-z0-9-_]*$")
    name: str = Field(..., min_length=2, max_length=128)
    description: Optional[str] = None
    price_cents_monthly: int = Field(default=0, ge=0)
    monthly_credits_micros: int = Field(default=0, ge=0)
    rpm_limit: int = Field(default=60, ge=1)
    tpm_limit: int = Field(default=100_000, ge=1)
    max_concurrent_runs: int = Field(default=10, ge=1)
    storage_quota_bytes: int = Field(default=100 * 1024 * 1024, ge=0)
    monthly_token_limit: int = Field(default=0, ge=0)
    max_apps: int = Field(default=0, ge=0)
    monthly_run_limit: int = Field(default=0, ge=0)
    retention_days: int = Field(default=0, ge=0)
    sandbox_minutes_monthly: int = Field(default=0, ge=0)
    features: dict[str, Any] = Field(default_factory=dict)


class UpdatePlanRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=128)
    description: Optional[str] = None
    price_cents_monthly: Optional[int] = Field(default=None, ge=0)
    monthly_credits_micros: Optional[int] = Field(default=None, ge=0)
    rpm_limit: Optional[int] = Field(default=None, ge=1)
    tpm_limit: Optional[int] = Field(default=None, ge=1)
    max_concurrent_runs: Optional[int] = Field(default=None, ge=1)
    storage_quota_bytes: Optional[int] = Field(default=None, ge=0)
    monthly_token_limit: Optional[int] = Field(default=None, ge=0)
    max_apps: Optional[int] = Field(default=None, ge=0)
    monthly_run_limit: Optional[int] = Field(default=None, ge=0)
    retention_days: Optional[int] = Field(default=None, ge=0)
    sandbox_minutes_monthly: Optional[int] = Field(default=None, ge=0)
    features: Optional[dict[str, Any]] = None
    is_active: Optional[bool] = None


class PlanResponse(BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    description: Optional[str]
    price_cents_monthly: int
    monthly_credits_micros: int
    rpm_limit: int
    tpm_limit: int
    max_concurrent_runs: int
    storage_quota_bytes: int
    monthly_token_limit: int
    max_apps: int = 0
    monthly_run_limit: int = 0
    retention_days: int = 0
    sandbox_minutes_monthly: int = 0
    features: dict[str, Any]
    is_active: bool

    @classmethod
    def from_orm_model(cls, p: PlanModel) -> PlanResponse:
        return cls(
            id=p.id,
            slug=p.slug,
            name=p.name,
            description=p.description,
            price_cents_monthly=p.price_cents_monthly,
            monthly_credits_micros=p.monthly_credits_micros,
            rpm_limit=p.rpm_limit,
            tpm_limit=p.tpm_limit,
            max_concurrent_runs=p.max_concurrent_runs,
            storage_quota_bytes=p.storage_quota_bytes,
            monthly_token_limit=p.monthly_token_limit,
            max_apps=int(getattr(p, "max_apps", 0) or 0),
            monthly_run_limit=int(getattr(p, "monthly_run_limit", 0) or 0),
            retention_days=int(getattr(p, "retention_days", 0) or 0),
            sandbox_minutes_monthly=int(getattr(p, "sandbox_minutes_monthly", 0) or 0),
            features=dict(p.features or {}),
            is_active=p.is_active,
        )


class SubscribeRequest(BaseModel):
    plan_slug: str = Field(..., min_length=2, max_length=64)
    enforce_balance: bool = True


class SubscriptionResponse(BaseModel):
    id: uuid.UUID
    app_id: Optional[uuid.UUID] = None
    plan: PlanResponse
    status: str
    current_period_start: datetime
    current_period_end: datetime
    scope: Literal["developer", "app"] = "app"
    owner_user_id: Optional[uuid.UUID] = None


class DeveloperUsageQuotasResponse(BaseModel):
    platform_user_id: uuid.UUID
    apps_count: int
    max_apps: int
    monthly_runs: int
    monthly_run_limit: int
    storage_bytes: int
    storage_quota_bytes: int
    sandbox_minutes_used: int
    sandbox_minutes_monthly: int
    sandbox_e2b_cost_micros_per_minute: int
    routine_count: int
    retention_days: int
    wallet_balance_micros: int
    monthly_spent_micros: int
    plan: Optional[PlanResponse] = None


class WalletResponse(BaseModel):
    id: uuid.UUID
    app_id: Optional[uuid.UUID] = None
    balance_micros: int
    currency: str
    enforce_balance: bool
    updated_at: datetime
    verified_payment_required: bool = False
    stripe_checkout_enabled: bool = False
    alipay_checkout_enabled: bool = False
    wechat_pay_checkout_enabled: bool = False
    billing_usd_cny_rate: float = 7.2
    credit_usd_micros_rate: int = 1000
    wallet_scope: Literal["developer", "app"] = "app"
    owner_user_id: Optional[uuid.UUID] = None
    paid_balance_micros: int = 0
    trial_balance_micros: int = 0
    trial_active_micros: int = 0
    trial_expires_at: Optional[datetime] = None
    trial_expired: bool = False
    has_paid_topup: bool = True
    is_trial_restricted: bool = False
    monthly_budget_micros: int = 0
    monthly_spent_micros: int = 0
    trial_rpm_limit: Optional[int] = None
    trial_daily_token_limit: Optional[int] = None
    trial_allowed_model_patterns: list[str] = Field(default_factory=list)
    trial_media_blocked: bool = False


async def _wallet_ctx_to_response(
    db_session: AsyncSession,
    ctx: ResolvedWalletContext,
    settings: Settings,
    *,
    app_id: Optional[uuid.UUID] = None,
) -> WalletResponse:
    effective_app_id = app_id if app_id is not None else (ctx.app.id if ctx.app is not None else None)
    monthly_budget = 0
    monthly_spent = 0
    if ctx.app is not None:
        raw_budget = (ctx.app.settings or {}).get("monthly_budget_micros")
        if raw_budget is not None:
            try:
                monthly_budget = max(0, int(raw_budget))
            except (TypeError, ValueError):
                monthly_budget = 0
        if monthly_budget > 0 or ctx.scope == "developer":
            monthly_spent = await get_app_monthly_spent_micros(
                db_session, app_id=ctx.app.id, scope=ctx.scope
            )
    if ctx.scope == "developer":
        w = ctx.developer_wallet
        assert w is not None
        wallet_id = w.id
        currency = w.currency
        updated_at = w.updated_at
    else:
        aw = ctx.app_wallet
        assert aw is not None
        wallet_id = aw.id
        currency = aw.currency
        updated_at = aw.updated_at

    providers_status = get_payment_providers_status(settings)
    is_trial = ctx.is_trial_restricted
    return WalletResponse(
        id=wallet_id,
        app_id=effective_app_id,
        balance_micros=ctx.effective_balance_micros,
        currency=currency,
        enforce_balance=ctx.enforce_balance,
        updated_at=updated_at,
        verified_payment_required=_require_verified_payment(settings),
        stripe_checkout_enabled=bool(providers_status["stripe_ready"]),
        alipay_checkout_enabled=bool(providers_status["alipay_ready"]),
        wechat_pay_checkout_enabled=bool(providers_status["wechat_pay_ready"]),
        billing_usd_cny_rate=float(providers_status["usd_cny_rate"]),
        credit_usd_micros_rate=max(1, int(settings.credit_usd_micros_rate)),
        wallet_scope=ctx.scope,
        owner_user_id=ctx.owner_user_id,
        paid_balance_micros=ctx.paid_balance_micros,
        trial_balance_micros=ctx.trial_balance_micros,
        trial_active_micros=ctx.trial_active_micros,
        trial_expires_at=ctx.trial_expires_at,
        trial_expired=ctx.trial_expired,
        has_paid_topup=ctx.has_paid_topup,
        is_trial_restricted=is_trial,
        monthly_budget_micros=monthly_budget,
        monthly_spent_micros=monthly_spent,
        trial_rpm_limit=int(settings.developer_trial_rpm_limit) if is_trial else None,
        trial_daily_token_limit=int(settings.developer_trial_daily_token_limit) if is_trial else None,
        trial_allowed_model_patterns=list(settings.developer_trial_allowed_model_patterns)
        if is_trial
        else [],
        trial_media_blocked=bool(is_trial and settings.developer_trial_block_platform_media),
    )


class LedgerEntryResponse(BaseModel):
    id: uuid.UUID
    entry_type: str
    amount_micros: int
    balance_after_micros: int
    app_id: Optional[uuid.UUID] = None
    reference_type: Optional[str]
    reference_id: Optional[str]
    description: Optional[str]
    created_at: datetime


class CheckoutSessionRequest(BaseModel):
    kind: Literal["subscription", "topup"]
    plan_slug: Optional[str] = Field(default=None, min_length=2, max_length=64)
    amount_micros: Optional[int] = Field(default=None, gt=0, le=100_000_000_000)
    amount_cents: Optional[int] = Field(default=None, ge=50, le=10_000_000)
    enforce_balance: bool = True
    success_url: Optional[str] = None
    cancel_url: Optional[str] = None


class CheckoutSessionResponse(BaseModel):
    session_id: str
    checkout_url: str
    mode: str
    kind: str
    app_id: uuid.UUID
    amount_cents: int
    metadata: dict[str, str]


def _require_verified_payment(settings: Settings) -> bool:
    if settings.billing_require_verified_payment:
        return True
    if settings.is_production:
        if settings.stripe_webhook_secret:
            return True
        st = get_payment_providers_status(settings)
        return bool(st["alipay_ready"] or st["wechat_pay_ready"])
    return False


def _is_platform_admin_header(request: Request, settings: Settings) -> bool:
    expected = settings.platform_admin_api_key
    provided = request.headers.get("x-platform-admin-key")
    if not expected or not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def _verify_stripe_signature(
    *,
    raw_body: bytes,
    sig_header: Optional[str],
    webhook_secret: str,
    tolerance_seconds: int,
) -> None:
    if not sig_header:
        raise AuthenticationError("Missing Stripe-Signature header")
    parts: dict[str, list[str]] = {}
    for item in sig_header.split(","):
        if "=" not in item:
            continue
        k, v = item.strip().split("=", 1)
        parts.setdefault(k.strip(), []).append(v.strip())
    ts_list = parts.get("t") or []
    v1_list = parts.get("v1") or []
    if not ts_list or not v1_list:
        raise AuthenticationError("Malformed Stripe-Signature header")
    try:
        ts = int(ts_list[0])
    except ValueError as exc:
        raise AuthenticationError("Invalid Stripe-Signature timestamp") from exc
    if abs(int(time.time()) - ts) > max(1, int(tolerance_seconds)):
        raise AuthenticationError("Expired Stripe-Signature timestamp")
    signed_payload = f"{ts}.".encode("utf-8") + raw_body
    expected_sig = hmac.new(
        webhook_secret.encode("utf-8"),
        signed_payload,
        hashlib.sha256,
    ).hexdigest()
    if not any(hmac.compare_digest(expected_sig, cand) for cand in v1_list):
        raise AuthenticationError("Invalid Stripe-Signature HMAC")


async def _require_active_app(db_manager: Any, app_id: uuid.UUID) -> AppModel:
    async with db_manager.session(system=True) as db_session:
        app_row = await db_session.scalar(
            select(AppModel).where(
                AppModel.id == app_id,
                AppModel.status != "deleted",
            )
        )
        if app_row is None:
            raise ResourceNotFoundError("App", str(app_id))
        return app_row


class UpdateWalletRequest(BaseModel):
    enforce_balance: bool


class TopupWalletRequest(BaseModel):
    amount_micros: int = Field(..., gt=0, le=100_000_000_000)
    description: str = Field(default="Manual credit top-up", max_length=255)


def _compute_plan_grant_micros(plan: PlanModel) -> tuple[int, int, int]:
    """Return `(price_micros, bonus_micros, total_micros)` credited when activating/renewing a plan."""
    price_micros = max(0, int(plan.price_cents_monthly or 0)) * 10_000
    bonus_micros = max(0, int(plan.monthly_credits_micros or 0))
    return price_micros, bonus_micros, price_micros + bonus_micros


def _format_plan_grant_description(
    prefix: str,
    plan: PlanModel,
    price_micros: int,
    bonus_micros: int,
    total_micros: int,
) -> str:
    return (
        f"{prefix} '{plan.slug}' "
        f"(plan ${price_micros / 1_000_000:.2f} + bonus ${bonus_micros / 1_000_000:.2f} "
        f"= ${total_micros / 1_000_000:.2f})"
    )


async def _apply_subscription_and_grant(
    db_session: AsyncSession,
    *,
    app_id: uuid.UUID,
    plan: PlanModel,
    enforce_balance: bool,
    reference_type: str,
    reference_id: str,
    description_prefix: str = "Plan credit grant for",
    grant_credits: bool = True,
    mark_paid: Optional[bool] = None,
) -> tuple[SubscriptionModel, ResolvedWalletContext]:
    now = utcnow()
    period_end = now + timedelta(days=30)
    sub = await db_session.scalar(
        select(SubscriptionModel).where(SubscriptionModel.app_id == app_id)
    )
    if sub is None:
        sub = SubscriptionModel(
            app_id=app_id,
            plan_id=plan.id,
            status="active",
            current_period_start=now,
            current_period_end=period_end,
        )
        db_session.add(sub)
    else:
        sub.plan_id = plan.id
        sub.status = "active"
        sub.current_period_start = now
        sub.current_period_end = period_end
        sub.updated_at = now

    app_row = await db_session.get(AppModel, app_id)
    if app_row is not None:
        sync_plan_quotas_to_app(app_row, plan)
        if app_row.owner_user_id is not None:
            dev_sub = await db_session.scalar(
                select(DeveloperSubscriptionModel).where(
                    DeveloperSubscriptionModel.platform_user_id == app_row.owner_user_id
                )
            )
            if dev_sub is None:
                dev_sub = DeveloperSubscriptionModel(
                    platform_user_id=app_row.owner_user_id,
                    plan_id=plan.id,
                    status="active",
                    current_period_start=now,
                    current_period_end=period_end,
                )
                db_session.add(dev_sub)
            else:
                dev_sub.plan_id = plan.id
                dev_sub.status = "active"
                dev_sub.current_period_start = now
                dev_sub.current_period_end = period_end
                dev_sub.updated_at = now
            # Propagate updated plan quotas across all non-deleted owned Apps
            owned_apps = (
                await db_session.scalars(
                    select(AppModel).where(
                        AppModel.owner_user_id == app_row.owner_user_id,
                        AppModel.status != "deleted",
                        AppModel.id != app_id,
                    )
                )
            ).all()
            for sibling in owned_apps:
                sync_plan_quotas_to_app(sibling, plan)

    wallet_ctx = await resolve_billing_wallet(
        db_session,
        app_id=app_id,
        app_row=app_row,
        for_update=True,
        create_if_missing=True,
        enforce_default=enforce_balance,
    )
    should_mark_paid = (
        mark_paid
        if mark_paid is not None
        else (plan.price_cents_monthly > 0 or reference_type in ("stripe_event", "platform_admin_subscription"))
    )

    price_micros, bonus_micros, total_grant_micros = _compute_plan_grant_micros(plan)
    grant_description = _format_plan_grant_description(
        description_prefix, plan, price_micros, bonus_micros, total_grant_micros
    )

    if wallet_ctx.scope == "developer":
        dw = wallet_ctx.developer_wallet
        assert dw is not None
        dw.enforce_balance = enforce_balance
        if should_mark_paid:
            dw.has_paid_topup = True
        if grant_credits and (total_grant_micros > 0 or reference_type == "stripe_event"):
            dw.balance_micros = int(dw.balance_micros) + total_grant_micros
            after_eff = int(dw.balance_micros) + (
                max(0, int(dw.trial_balance_micros))
                if (dw.trial_expires_at is None or now < dw.trial_expires_at)
                else 0
            )
            db_session.add(
                DeveloperCreditLedgerModel(
                    platform_user_id=dw.platform_user_id,
                    wallet_id=dw.id,
                    app_id=app_id,
                    entry_type="grant",
                    amount_micros=total_grant_micros,
                    balance_after_micros=after_eff,
                    reference_type=reference_type,
                    reference_id=reference_id,
                    description=grant_description,
                )
            )
        dw.updated_at = now
        await db_session.flush()
        return sub, wallet_ctx

    wallet = wallet_ctx.app_wallet
    assert wallet is not None
    if grant_credits:
        wallet.balance_micros = int(wallet.balance_micros) + total_grant_micros
    wallet.enforce_balance = enforce_balance
    wallet.updated_at = now
    await db_session.flush()

    if grant_credits and (total_grant_micros > 0 or reference_type == "stripe_event"):
        db_session.add(
            CreditLedgerModel(
                app_id=app_id,
                wallet_id=wallet.id,
                entry_type="grant",
                amount_micros=total_grant_micros,
                balance_after_micros=wallet.balance_micros,
                reference_type=reference_type,
                reference_id=reference_id,
                description=grant_description,
            )
        )
    return sub, wallet_ctx


async def _credit_wallet_topup(
    db_session: AsyncSession,
    *,
    app_id: uuid.UUID,
    amount_micros: int,
    reference_type: str,
    reference_id: str,
    description: str,
    mark_paid: bool = True,
) -> ResolvedWalletContext:
    return await svc_credit_wallet_topup(
        db_session,
        app_id=app_id,
        amount_micros=amount_micros,
        entry_type="topup",
        reference_type=reference_type,
        reference_id=reference_id,
        description=description,
        mark_paid=mark_paid,
    )


@router.get("/v1/billing/plans", response_model=list[PlanResponse])
async def list_billing_plans(request: Request) -> list[PlanResponse]:
    """List active SaaS billing plans (auto-seeds default plans if needed)."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(system=True) as db_session:
        plans = await ensure_default_plans(db_session)
        return [PlanResponse.from_orm_model(p) for p in plans]


@router.post(
    "/v1/platform/plans",
    response_model=PlanResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_custom_plan(
    payload: CreatePlanRequest,
    request: Request,
    _admin: None = Depends(require_platform_admin),
) -> PlanResponse:
    """Create a custom billing plan (Platform Admin Key only)."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(system=True) as db_session:
        existing = await db_session.scalar(
            select(PlanModel).where(PlanModel.slug == payload.slug.lower().strip())
        )
        if existing is not None:
            raise ConflictError(f"Plan slug '{payload.slug}' already exists")
        plan = PlanModel(
            slug=payload.slug.lower().strip(),
            name=payload.name.strip(),
            description=payload.description,
            price_cents_monthly=payload.price_cents_monthly,
            monthly_credits_micros=payload.monthly_credits_micros,
            rpm_limit=payload.rpm_limit,
            tpm_limit=payload.tpm_limit,
            max_concurrent_runs=payload.max_concurrent_runs,
            storage_quota_bytes=payload.storage_quota_bytes,
            monthly_token_limit=payload.monthly_token_limit,
            max_apps=payload.max_apps,
            monthly_run_limit=payload.monthly_run_limit,
            retention_days=payload.retention_days,
            sandbox_minutes_monthly=payload.sandbox_minutes_monthly,
            features=payload.features,
            is_active=True,
        )
        db_session.add(plan)
        await db_session.flush()
        return PlanResponse.from_orm_model(plan)


@router.patch("/v1/platform/plans/{slug}", response_model=PlanResponse)
async def update_global_plan(
    slug: str,
    payload: UpdatePlanRequest,
    request: Request,
    _admin: Optional[PlatformPrincipalContext] = Depends(authorize_platform_superadmin),
) -> PlanResponse:
    """Update an existing global billing plan's pricing, quotas, or feature flags (superadmin or admin key)."""
    db_manager = request.app.state.db_manager
    clean_slug = slug.lower().strip()
    async with db_manager.session(system=True) as db_session:
        await ensure_default_plans(db_session)
        plan = await db_session.scalar(select(PlanModel).where(PlanModel.slug == clean_slug))
        if plan is None:
            raise ResourceNotFoundError("Plan", clean_slug)
        updates = payload.model_dump(exclude_unset=True)
        for field_name, val in updates.items():
            if field_name == "name" and val is not None:
                setattr(plan, field_name, val.strip())
            else:
                setattr(plan, field_name, val)
        await db_session.flush()
        return PlanResponse.from_orm_model(plan)


@router.get("/v1/billing/subscription", response_model=Optional[SubscriptionResponse])
async def get_app_subscription(
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> Optional[SubscriptionResponse]:
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        app_row = await db_session.get(AppModel, principal.app_id)
        if app_row is not None and app_row.owner_user_id is not None:
            dev_sub = await db_session.scalar(
                select(DeveloperSubscriptionModel).where(
                    DeveloperSubscriptionModel.platform_user_id == app_row.owner_user_id,
                    DeveloperSubscriptionModel.status == "active",
                )
            )
            if dev_sub is not None:
                plan = await db_session.get(PlanModel, dev_sub.plan_id)
                if plan is None:
                    raise ResourceNotFoundError("Plan", str(dev_sub.plan_id))
                return SubscriptionResponse(
                    id=dev_sub.id,
                    app_id=principal.app_id,
                    plan=PlanResponse.from_orm_model(plan),
                    status=dev_sub.status,
                    current_period_start=dev_sub.current_period_start,
                    current_period_end=dev_sub.current_period_end,
                    scope="developer",
                    owner_user_id=app_row.owner_user_id,
                )
        sub = await db_session.scalar(
            select(SubscriptionModel).where(SubscriptionModel.app_id == principal.app_id)
        )
        if sub is None:
            return None
        plan = await db_session.get(PlanModel, sub.plan_id)
        if plan is None:
            raise ResourceNotFoundError("Plan", str(sub.plan_id))
        return SubscriptionResponse(
            id=sub.id,
            app_id=sub.app_id,
            plan=PlanResponse.from_orm_model(plan),
            status=sub.status,
            current_period_start=sub.current_period_start,
            current_period_end=sub.current_period_end,
            scope="app",
            owner_user_id=app_row.owner_user_id if app_row is not None else None,
        )


@router.post("/v1/billing/subscription", response_model=SubscriptionResponse)
async def subscribe_or_change_plan(
    payload: SubscribeRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> SubscriptionResponse:
    """Subscribe or switch the authenticated App to a plan, syncing quotas and monthly credits."""
    db_manager = request.app.state.db_manager
    settings: Settings = request.app.state.settings
    async with db_manager.session(app_id=principal.app_id) as db_session:
        await ensure_default_plans(db_session)
        plan = await db_session.scalar(
            select(PlanModel).where(
                PlanModel.slug == payload.plan_slug.lower().strip(),
                PlanModel.is_active.is_(True),
            )
        )
        if plan is None:
            raise ResourceNotFoundError("Plan", payload.plan_slug)

        is_admin = await is_platform_admin_request(request, settings)
        if (
            _require_verified_payment(settings)
            and plan.price_cents_monthly > 0
            and not is_admin
        ):
            raise PaymentRequiredError(
                "Paid plans require completing verified checkout via POST /v1/billing/checkout-session"
            )

        effective_enforce = payload.enforce_balance if is_admin else True
        should_grant = True
        if not is_admin and plan.price_cents_monthly <= 0 and plan.monthly_credits_micros > 0:
            wallet_ctx_check = await resolve_billing_wallet(
                db_session, app_id=principal.app_id, for_update=False
            )
            if wallet_ctx_check.scope == "developer" and wallet_ctx_check.owner_user_id is not None:
                # Never stack free-plan credits on top of the $1.00 developer trial grant
                # or let developers farm free credits across multiple owned apps.
                claimed_at = await db_session.scalar(
                    select(PlatformUserModel.trial_credit_claimed_at).where(
                        PlatformUserModel.id == wallet_ctx_check.owner_user_id
                    )
                )
                if claimed_at is not None and _require_verified_payment(settings):
                    should_grant = False
                else:
                    recent_grant_cutoff = utcnow() - timedelta(days=30)
                    existing_dev_grant = await db_session.scalar(
                        select(DeveloperCreditLedgerModel.id).where(
                            DeveloperCreditLedgerModel.platform_user_id
                            == wallet_ctx_check.owner_user_id,
                            DeveloperCreditLedgerModel.entry_type == "grant",
                            DeveloperCreditLedgerModel.reference_type == "subscription",
                            DeveloperCreditLedgerModel.reference_id == plan.slug,
                            DeveloperCreditLedgerModel.created_at >= recent_grant_cutoff,
                        )
                    )
                    if existing_dev_grant is not None:
                        should_grant = False
            else:
                recent_grant_cutoff = utcnow() - timedelta(days=30)
                existing_grant = await db_session.scalar(
                    select(CreditLedgerModel.id).where(
                        CreditLedgerModel.app_id == principal.app_id,
                        CreditLedgerModel.entry_type == "grant",
                        CreditLedgerModel.reference_type == "subscription",
                        CreditLedgerModel.reference_id == plan.slug,
                        CreditLedgerModel.created_at >= recent_grant_cutoff,
                    )
                )
                if existing_grant is not None:
                    should_grant = False

        sub, _wallet = await _apply_subscription_and_grant(
            db_session,
            app_id=principal.app_id,
            plan=plan,
            enforce_balance=effective_enforce,
            reference_type="subscription",
            reference_id=plan.slug,
            grant_credits=should_grant,
            mark_paid=(plan.price_cents_monthly > 0 or is_admin),
        )

        price_micros, bonus_micros, total_grant_micros = _compute_plan_grant_micros(plan)
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="billing.subscribe",
            resource_type="subscription",
            resource_id=plan.slug,
            details={
                "plan_slug": plan.slug,
                "plan_price_micros": price_micros if should_grant else 0,
                "monthly_credits_micros": bonus_micros if should_grant else 0,
                "total_credits_micros": total_grant_micros if should_grant else 0,
                "granted_credits": should_grant,
                "enforce_balance": effective_enforce,
            },
            ip_address=request.client.host if request.client else None,
        )
        await db_session.flush()
        return SubscriptionResponse(
            id=sub.id,
            app_id=sub.app_id,
            plan=PlanResponse.from_orm_model(plan),
            status=sub.status,
            current_period_start=sub.current_period_start,
            current_period_end=sub.current_period_end,
        )


async def _get_or_create_wallet(
    db_session: AsyncSession, app_id: uuid.UUID, *, enforce_default: bool = True
) -> ResolvedWalletContext:
    return await resolve_billing_wallet(
        db_session,
        app_id=app_id,
        for_update=True,
        create_if_missing=True,
        enforce_default=enforce_default,
    )


def _wallet_resource_id(ctx: ResolvedWalletContext) -> str:
    if ctx.scope == "developer" and ctx.developer_wallet is not None:
        return str(ctx.developer_wallet.id)
    if ctx.app_wallet is not None:
        return str(ctx.app_wallet.id)
    return ""


def _set_wallet_enforce(ctx: ResolvedWalletContext, enforce_balance: bool) -> None:
    now = utcnow()
    if ctx.scope == "developer" and ctx.developer_wallet is not None:
        ctx.developer_wallet.enforce_balance = enforce_balance
        ctx.developer_wallet.updated_at = now
    elif ctx.app_wallet is not None:
        ctx.app_wallet.enforce_balance = enforce_balance
        ctx.app_wallet.updated_at = now


@router.get("/v1/billing/wallet", response_model=WalletResponse)
async def get_app_wallet(
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> WalletResponse:
    db_manager = request.app.state.db_manager
    settings: Settings = request.app.state.settings
    async with db_manager.session(app_id=principal.app_id) as db_session:
        ctx = await _get_or_create_wallet(db_session, principal.app_id)
        return await _wallet_ctx_to_response(
            db_session, ctx, settings, app_id=principal.app_id
        )


@router.patch("/v1/billing/wallet", response_model=WalletResponse)
async def update_app_wallet(
    payload: UpdateWalletRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> WalletResponse:
    db_manager = request.app.state.db_manager
    settings: Settings = request.app.state.settings
    if not await is_platform_admin_request(request, settings):
        raise PermissionDeniedError(
            "Updating App wallet enforcement requires platform superadmin credentials"
        )
    async with db_manager.session(app_id=principal.app_id) as db_session:
        ctx = await _get_or_create_wallet(db_session, principal.app_id)
        _set_wallet_enforce(ctx, payload.enforce_balance)
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="billing.wallet.update",
            resource_type="credit_wallet",
            resource_id=_wallet_resource_id(ctx),
            details={"enforce_balance": ctx.enforce_balance, "wallet_scope": ctx.scope},
            ip_address=request.client.host if request.client else None,
        )
        await db_session.flush()
        return await _wallet_ctx_to_response(
            db_session, ctx, settings, app_id=principal.app_id
        )


@router.post("/v1/billing/wallet/topup", response_model=WalletResponse)
async def topup_app_wallet(
    payload: TopupWalletRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> WalletResponse:
    """Atomically credit the resolved wallet balance and record a ledger entry."""
    db_manager = request.app.state.db_manager
    settings: Settings = request.app.state.settings
    if _require_verified_payment(settings) and not await is_platform_admin_request(
        request, settings
    ):
        raise PermissionDeniedError(
            "Direct wallet top-up requires platform admin credentials or verified checkout payment"
        )
    async with db_manager.session(app_id=principal.app_id) as db_session:
        ctx = await _credit_wallet_topup(
            db_session,
            app_id=principal.app_id,
            amount_micros=payload.amount_micros,
            reference_type="manual",
            reference_id=str(principal.user_id),
            description=payload.description,
            mark_paid=True,
        )
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="billing.topup",
            resource_type="credit_wallet",
            resource_id=_wallet_resource_id(ctx),
            details={"amount_micros": payload.amount_micros, "wallet_scope": ctx.scope},
            ip_address=request.client.host if request.client else None,
        )
        await db_session.flush()
        return await _wallet_ctx_to_response(
            db_session, ctx, settings, app_id=principal.app_id
        )


@router.post("/v1/platform/apps/{app_id}/wallet/topup", response_model=WalletResponse)
async def platform_admin_topup_app_wallet(
    app_id: uuid.UUID,
    payload: TopupWalletRequest,
    request: Request,
    admin_ctx: Optional[PlatformPrincipalContext] = Depends(authorize_platform_superadmin),
) -> WalletResponse:
    """Directly credit an App's resolved wallet (platform superadmin JWT or X-Platform-Admin-Key)."""
    db_manager = request.app.state.db_manager
    settings: Settings = request.app.state.settings
    await _require_active_app(db_manager, app_id)
    ref_id = str(admin_ctx.platform_user_id) if admin_ctx is not None else "admin_key"
    async with db_manager.session(app_id=app_id) as db_session:
        ctx = await _credit_wallet_topup(
            db_session,
            app_id=app_id,
            amount_micros=payload.amount_micros,
            reference_type="platform_admin",
            reference_id=ref_id,
            description=payload.description,
            mark_paid=True,
        )
        await AuditLogRepository(db_session).record_event(
            app_id=app_id,
            actor_user_id=None,
            action="billing.platform_topup",
            resource_type="credit_wallet",
            resource_id=_wallet_resource_id(ctx),
            details={
                "amount_micros": payload.amount_micros,
                "platform_admin_id": ref_id,
                "wallet_scope": ctx.scope,
            },
            ip_address=request.client.host if request.client else None,
        )
        await db_session.flush()
        return await _wallet_ctx_to_response(db_session, ctx, settings, app_id=app_id)


@router.patch("/v1/platform/apps/{app_id}/wallet", response_model=WalletResponse)
async def platform_admin_update_app_wallet(
    app_id: uuid.UUID,
    payload: UpdateWalletRequest,
    request: Request,
    admin_ctx: Optional[PlatformPrincipalContext] = Depends(authorize_platform_superadmin),
) -> WalletResponse:
    """Update an App's resolved wallet balance enforcement toggle (platform superadmin or admin key)."""
    db_manager = request.app.state.db_manager
    settings: Settings = request.app.state.settings
    await _require_active_app(db_manager, app_id)
    ref_id = str(admin_ctx.platform_user_id) if admin_ctx is not None else "admin_key"
    async with db_manager.session(app_id=app_id) as db_session:
        ctx = await _get_or_create_wallet(db_session, app_id)
        _set_wallet_enforce(ctx, payload.enforce_balance)
        await AuditLogRepository(db_session).record_event(
            app_id=app_id,
            actor_user_id=None,
            action="billing.platform_wallet_update",
            resource_type="credit_wallet",
            resource_id=_wallet_resource_id(ctx),
            details={
                "enforce_balance": ctx.enforce_balance,
                "platform_admin_id": ref_id,
                "wallet_scope": ctx.scope,
            },
            ip_address=request.client.host if request.client else None,
        )
        await db_session.flush()
        return await _wallet_ctx_to_response(db_session, ctx, settings, app_id=app_id)


@router.get("/v1/platform/billing/wallet", response_model=WalletResponse)
async def get_developer_wallet(
    request: Request,
    platform_user: PlatformPrincipalContext = Depends(get_current_platform_user),
) -> WalletResponse:
    """Return the authenticated developer's shared credit wallet across all owned Apps."""
    db_manager = request.app.state.db_manager
    settings: Settings = request.app.state.settings
    async with db_manager.session(system=True) as db_session:
        wallet = await get_or_create_developer_wallet(
            db_session,
            platform_user_id=platform_user.platform_user_id,
            for_update=False,
            has_paid_default=platform_user.is_superadmin,
        )
        ctx = ResolvedWalletContext(
            scope="developer",
            app=None,
            owner_user_id=platform_user.platform_user_id,
            owner_role=platform_user.role,
            developer_wallet=wallet,
            app_wallet=None,
        )
        return await _wallet_ctx_to_response(db_session, ctx, settings)


@router.get("/v1/platform/billing/ledger", response_model=list[LedgerEntryResponse])
async def list_developer_wallet_ledger(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    platform_user: PlatformPrincipalContext = Depends(get_current_platform_user),
) -> list[LedgerEntryResponse]:
    """List the authenticated developer's shared credit ledger across all owned Apps."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(system=True) as db_session:
        rows = (
            await db_session.scalars(
                select(DeveloperCreditLedgerModel)
                .where(
                    DeveloperCreditLedgerModel.platform_user_id
                    == platform_user.platform_user_id
                )
                .order_by(desc(DeveloperCreditLedgerModel.created_at))
                .limit(limit)
                .offset(offset)
            )
        ).all()
        return [
            LedgerEntryResponse(
                id=r.id,
                entry_type=r.entry_type,
                amount_micros=r.amount_micros,
                balance_after_micros=r.balance_after_micros,
                app_id=r.app_id,
                reference_type=r.reference_type,
                reference_id=r.reference_id,
                description=r.description,
                created_at=r.created_at,
            )
            for r in rows
        ]


@router.post("/v1/platform/users/{user_id}/wallet/topup", response_model=WalletResponse)
async def platform_admin_topup_developer_wallet(
    user_id: uuid.UUID,
    payload: TopupWalletRequest,
    request: Request,
    admin_ctx: Optional[PlatformPrincipalContext] = Depends(authorize_platform_superadmin),
) -> WalletResponse:
    """Directly credit a developer's shared wallet (platform superadmin or admin key)."""
    db_manager = request.app.state.db_manager
    settings: Settings = request.app.state.settings
    ref_id = str(admin_ctx.platform_user_id) if admin_ctx is not None else "admin_key"
    async with db_manager.session(system=True) as db_session:
        puser = await db_session.get(PlatformUserModel, user_id)
        if puser is None:
            raise ResourceNotFoundError("PlatformUser", str(user_id))
        ctx = await svc_credit_wallet_topup(
            db_session,
            platform_user_id=user_id,
            amount_micros=payload.amount_micros,
            entry_type="topup",
            reference_type="platform_admin",
            reference_id=ref_id,
            description=payload.description,
            mark_paid=True,
        )
        await db_session.flush()
        return await _wallet_ctx_to_response(db_session, ctx, settings)


@router.patch("/v1/platform/users/{user_id}/wallet", response_model=WalletResponse)
async def platform_admin_update_developer_wallet(
    user_id: uuid.UUID,
    payload: UpdateWalletRequest,
    request: Request,
    _admin: Optional[PlatformPrincipalContext] = Depends(authorize_platform_superadmin),
) -> WalletResponse:
    """Toggle balance enforcement on a developer's shared wallet (superadmin or admin key)."""
    db_manager = request.app.state.db_manager
    settings: Settings = request.app.state.settings
    async with db_manager.session(system=True) as db_session:
        puser = await db_session.get(PlatformUserModel, user_id)
        if puser is None:
            raise ResourceNotFoundError("PlatformUser", str(user_id))
        wallet = await get_or_create_developer_wallet(
            db_session,
            platform_user_id=user_id,
            for_update=True,
            has_paid_default=(puser.role == PlatformUserRole.SUPERADMIN.value),
        )
        wallet.enforce_balance = payload.enforce_balance
        wallet.updated_at = utcnow()
        await db_session.flush()
        ctx = ResolvedWalletContext(
            scope="developer",
            app=None,
            owner_user_id=user_id,
            owner_role=puser.role,
            developer_wallet=wallet,
            app_wallet=None,
        )
        return await _wallet_ctx_to_response(db_session, ctx, settings)


@router.post("/v1/platform/apps/{app_id}/subscription", response_model=SubscriptionResponse)
async def platform_admin_subscribe_app(
    app_id: uuid.UUID,
    payload: SubscribeRequest,
    request: Request,
    admin_ctx: Optional[PlatformPrincipalContext] = Depends(authorize_platform_superadmin),
) -> SubscriptionResponse:
    """Assign or switch any App's billing plan directly (platform superadmin or admin key)."""
    db_manager = request.app.state.db_manager
    await _require_active_app(db_manager, app_id)
    ref_id = str(admin_ctx.platform_user_id) if admin_ctx is not None else "admin_key"
    async with db_manager.session(app_id=app_id) as db_session:
        await ensure_default_plans(db_session)
        plan = await db_session.scalar(
            select(PlanModel).where(
                PlanModel.slug == payload.plan_slug.lower().strip(),
                PlanModel.is_active.is_(True),
            )
        )
        if plan is None:
            raise ResourceNotFoundError("Plan", payload.plan_slug)
        sub, _wallet = await _apply_subscription_and_grant(
            db_session,
            app_id=app_id,
            plan=plan,
            enforce_balance=payload.enforce_balance,
            reference_type="platform_admin_subscription",
            reference_id=plan.slug,
            grant_credits=True,
        )
        price_micros, bonus_micros, total_grant_micros = _compute_plan_grant_micros(plan)
        await AuditLogRepository(db_session).record_event(
            app_id=app_id,
            actor_user_id=None,
            action="billing.platform_subscribe",
            resource_type="subscription",
            resource_id=plan.slug,
            details={
                "plan_slug": plan.slug,
                "plan_price_micros": price_micros,
                "monthly_credits_micros": bonus_micros,
                "total_credits_micros": total_grant_micros,
                "enforce_balance": payload.enforce_balance,
                "platform_admin_id": ref_id,
            },
            ip_address=request.client.host if request.client else None,
        )
        await db_session.flush()
        return SubscriptionResponse(
            id=sub.id,
            app_id=sub.app_id,
            plan=PlanResponse.from_orm_model(plan),
            status=sub.status,
            current_period_start=sub.current_period_start,
            current_period_end=sub.current_period_end,
        )


@router.post("/v1/billing/checkout-session", response_model=CheckoutSessionResponse)
async def create_checkout_session(
    payload: CheckoutSessionRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> CheckoutSessionResponse:
    """Create a Stripe (or dev-mode) Checkout Session for plan subscription or credit top-up."""
    db_manager = request.app.state.db_manager
    settings: Settings = request.app.state.settings
    base_url = settings.billing_checkout_base_url.rstrip("/")
    success_url = payload.success_url or f"{base_url}/admin/billing?billing=success"
    cancel_url = payload.cancel_url or f"{base_url}/admin/billing?billing=cancelled"

    effective_enforce = (
        payload.enforce_balance
        if await is_platform_admin_request(request, settings)
        else True
    )
    metadata: dict[str, str] = {
        "app_id": str(principal.app_id),
        "kind": payload.kind,
        "enforce_balance": "true" if effective_enforce else "false",
    }
    product_name = "SaaS Agent Credits"
    amount_cents = 0

    if payload.kind == "subscription":
        if not payload.plan_slug:
            raise DomainError("plan_slug is required when kind='subscription'")
        async with db_manager.session(app_id=principal.app_id) as db_session:
            await ensure_default_plans(db_session)
            plan = await db_session.scalar(
                select(PlanModel).where(
                    PlanModel.slug == payload.plan_slug.lower().strip(),
                    PlanModel.is_active.is_(True),
                )
            )
            if plan is None:
                raise ResourceNotFoundError("Plan", payload.plan_slug)
        if plan.price_cents_monthly <= 0:
            raise DomainError("Free plans do not require checkout; call POST /v1/billing/subscription directly")
        amount_cents = plan.price_cents_monthly
        product_name = f"SaaS Agent Plan: {plan.name}"
        metadata["plan_slug"] = plan.slug
    else:
        if payload.amount_micros is None:
            raise DomainError("amount_micros is required when kind='topup'")
        amount_cents = payload.amount_cents or max(50, math.ceil(payload.amount_micros / 10_000))
        product_name = f"SaaS Agent Credit Top-Up ({payload.amount_micros} micros)"
        metadata["amount_micros"] = str(payload.amount_micros)

    if settings.stripe_secret_key:
        form_data: dict[str, str] = {
            "mode": "payment",
            "success_url": success_url,
            "cancel_url": cancel_url,
            "line_items[0][price_data][currency]": "usd",
            "line_items[0][price_data][product_data][name]": product_name,
            "line_items[0][price_data][unit_amount]": str(amount_cents),
            "line_items[0][quantity]": "1",
        }
        if settings.stripe_allow_cn_wallets:
            form_data["payment_method_types[0]"] = "card"
            form_data["payment_method_types[1]"] = "alipay"
            form_data["payment_method_types[2]"] = "wechat_pay"
        for k, v in metadata.items():
            form_data[f"metadata[{k}]"] = v
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                "https://api.stripe.com/v1/checkout/sessions",
                data=form_data,
                headers={"Authorization": f"Bearer {settings.stripe_secret_key}"},
            )
            if resp.status_code >= 400:
                raise DomainError(f"Stripe checkout session creation failed ({resp.status_code})")
            stripe_data = resp.json()
        return CheckoutSessionResponse(
            session_id=str(stripe_data["id"]),
            checkout_url=str(stripe_data["url"]),
            mode="stripe",
            kind=payload.kind,
            app_id=principal.app_id,
            amount_cents=amount_cents,
            metadata=metadata,
        )

    if settings.is_production:
        raise DomainError("Stripe checkout is not configured (missing SAAS_AGENT_STRIPE_SECRET_KEY)")

    test_session_id = f"cs_test_{uuid.uuid4().hex}"
    return CheckoutSessionResponse(
        session_id=test_session_id,
        checkout_url=f"{base_url}/billing/mock-checkout/{test_session_id}",
        mode="test",
        kind=payload.kind,
        app_id=principal.app_id,
        amount_cents=amount_cents,
        metadata=metadata,
    )


@router.post("/v1/billing/webhooks/stripe")
async def handle_stripe_webhook(
    request: Request,
    stripe_signature: Optional[str] = Header(default=None, alias="Stripe-Signature"),
) -> dict[str, Any]:
    """Verify Stripe HMAC-SHA256 webhook signature and fulfill subscription/top-up idempotently."""
    settings: Settings = request.app.state.settings
    if not settings.stripe_webhook_secret:
        raise PermissionDeniedError("Stripe webhook verification is disabled (missing SAAS_AGENT_STRIPE_WEBHOOK_SECRET)")

    raw_body = await request.body()
    _verify_stripe_signature(
        raw_body=raw_body,
        sig_header=stripe_signature,
        webhook_secret=settings.stripe_webhook_secret,
        tolerance_seconds=settings.stripe_webhook_tolerance_seconds,
    )
    try:
        event = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        raise DomainError("Invalid Stripe webhook JSON payload") from exc

    event_id = str(event.get("id") or "").strip()
    event_type = str(event.get("type") or "").strip()
    if not event_id:
        raise DomainError("Stripe webhook missing event id")
    if event_type not in ("checkout.session.completed", "invoice.payment_succeeded"):
        return {"status": "ignored", "event_id": event_id, "event_type": event_type}

    obj = (event.get("data") or {}).get("object") or {}
    metadata = obj.get("metadata") or {}
    raw_app_id = metadata.get("app_id")
    kind = str(metadata.get("kind") or "").strip().lower()
    if not raw_app_id or kind not in ("subscription", "topup"):
        return {"status": "ignored", "event_id": event_id, "reason": "missing_billing_metadata"}

    try:
        app_id = uuid.UUID(str(raw_app_id))
    except ValueError as exc:
        raise DomainError("Stripe webhook metadata.app_id is not a valid UUID") from exc

    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=app_id) as db_session:
        ctx = await _get_or_create_wallet(db_session, app_id, enforce_default=True)
        if ctx.scope == "developer":
            existing_evt = await db_session.scalar(
                select(DeveloperCreditLedgerModel.id).where(
                    DeveloperCreditLedgerModel.platform_user_id == ctx.owner_user_id,
                    DeveloperCreditLedgerModel.reference_type == "stripe_event",
                    DeveloperCreditLedgerModel.reference_id == event_id,
                )
            )
        else:
            existing_evt = await db_session.scalar(
                select(CreditLedgerModel.id).where(
                    CreditLedgerModel.app_id == app_id,
                    CreditLedgerModel.reference_type == "stripe_event",
                    CreditLedgerModel.reference_id == event_id,
                )
            )
        if existing_evt is not None:
            return {"status": "duplicate_ignored", "event_id": event_id, "app_id": str(app_id)}

        if kind == "subscription":
            plan_slug = str(metadata.get("plan_slug") or "").strip().lower()
            await ensure_default_plans(db_session)
            plan = await db_session.scalar(
                select(PlanModel).where(
                    PlanModel.slug == plan_slug,
                    PlanModel.is_active.is_(True),
                )
            )
            if plan is None:
                raise ResourceNotFoundError("Plan", plan_slug)
            enforce_bal = str(metadata.get("enforce_balance", "true")).lower() != "false"
            await _apply_subscription_and_grant(
                db_session,
                app_id=app_id,
                plan=plan,
                enforce_balance=enforce_bal,
                reference_type="stripe_event",
                reference_id=event_id,
                description_prefix="Stripe checkout subscription grant",
                mark_paid=True,
            )
        else:
            try:
                amount_micros = int(metadata.get("amount_micros") or 0)
            except (TypeError, ValueError) as exc:
                raise DomainError("Invalid Stripe metadata.amount_micros") from exc
            if amount_micros <= 0:
                raise DomainError("Stripe metadata.amount_micros must be positive")
            await _credit_wallet_topup(
                db_session,
                app_id=app_id,
                amount_micros=amount_micros,
                reference_type="stripe_event",
                reference_id=event_id,
                description=f"Stripe checkout top-up ({event_id})",
                mark_paid=True,
            )

        await AuditLogRepository(db_session).record_event(
            app_id=app_id,
            actor_user_id=None,
            action="billing.stripe_webhook",
            resource_type="credit_wallet",
            resource_id=_wallet_resource_id(ctx),
            details={"event_id": event_id, "event_type": event_type, "kind": kind, "wallet_scope": ctx.scope},
            ip_address=request.client.host if request.client else None,
        )
        await db_session.flush()

    return {"status": "processed", "event_id": event_id, "app_id": str(app_id), "kind": kind}


@router.get("/v1/billing/ledger", response_model=list[LedgerEntryResponse])
async def list_wallet_ledger(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    principal: PrincipalContext = Depends(require_app_client),
) -> list[LedgerEntryResponse]:
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        ctx = await resolve_billing_wallet(db_session, app_id=principal.app_id)
        if ctx.scope == "developer" and ctx.owner_user_id is not None:
            dev_rows = (
                await db_session.scalars(
                    select(DeveloperCreditLedgerModel)
                    .where(DeveloperCreditLedgerModel.platform_user_id == ctx.owner_user_id)
                    .order_by(desc(DeveloperCreditLedgerModel.created_at))
                    .limit(limit)
                    .offset(offset)
                )
            ).all()
            return [
                LedgerEntryResponse(
                    id=r.id,
                    entry_type=r.entry_type,
                    amount_micros=r.amount_micros,
                    balance_after_micros=r.balance_after_micros,
                    app_id=r.app_id,
                    reference_type=r.reference_type,
                    reference_id=r.reference_id,
                    description=r.description,
                    created_at=r.created_at,
                )
                for r in dev_rows
            ]
        rows = (
            await db_session.scalars(
                select(CreditLedgerModel)
                .where(CreditLedgerModel.app_id == principal.app_id)
                .order_by(desc(CreditLedgerModel.created_at))
                .limit(limit)
                .offset(offset)
            )
        ).all()
        return [
            LedgerEntryResponse(
                id=r.id,
                entry_type=r.entry_type,
                amount_micros=r.amount_micros,
                balance_after_micros=r.balance_after_micros,
                app_id=r.app_id,
                reference_type=r.reference_type,
                reference_id=r.reference_id,
                description=r.description,
                created_at=r.created_at,
            )
            for r in rows
        ]


@router.get("/v1/platform/billing/subscription", response_model=Optional[SubscriptionResponse])
async def get_developer_subscription(
    request: Request,
    platform_user: PlatformPrincipalContext = Depends(get_current_platform_user),
) -> Optional[SubscriptionResponse]:
    """Return the authenticated developer's account-level subscription (or null if none)."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(system=True) as db_session:
        dev_sub = await db_session.scalar(
            select(DeveloperSubscriptionModel).where(
                DeveloperSubscriptionModel.platform_user_id == platform_user.platform_user_id,
                DeveloperSubscriptionModel.status == "active",
            )
        )
        if dev_sub is None:
            return None
        plan = await db_session.get(PlanModel, dev_sub.plan_id)
        if plan is None:
            raise ResourceNotFoundError("Plan", str(dev_sub.plan_id))
        return SubscriptionResponse(
            id=dev_sub.id,
            app_id=None,
            plan=PlanResponse.from_orm_model(plan),
            status=dev_sub.status,
            current_period_start=dev_sub.current_period_start,
            current_period_end=dev_sub.current_period_end,
            scope="developer",
            owner_user_id=platform_user.platform_user_id,
        )


@router.post("/v1/platform/billing/subscription", response_model=SubscriptionResponse)
async def subscribe_developer_plan(
    payload: SubscribeRequest,
    request: Request,
    platform_user: PlatformPrincipalContext = Depends(get_current_platform_user),
) -> SubscriptionResponse:
    """Subscribe or switch the authenticated developer's account-level plan across all owned Apps."""
    db_manager = request.app.state.db_manager
    settings: Settings = request.app.state.settings
    is_admin = platform_user.is_superadmin or _is_platform_admin_header(request, settings)
    async with db_manager.session(system=True) as db_session:
        await ensure_default_plans(db_session)
        plan = await db_session.scalar(
            select(PlanModel).where(
                PlanModel.slug == payload.plan_slug.lower().strip(),
                PlanModel.is_active.is_(True),
            )
        )
        if plan is None:
            raise ResourceNotFoundError("Plan", payload.plan_slug)
        if _require_verified_payment(settings) and plan.price_cents_monthly > 0 and not is_admin:
            raise PaymentRequiredError(
                "Paid plans require completing verified checkout via POST /v1/billing/checkout-session"
            )

        now = utcnow()
        period_end = now + timedelta(days=30)
        dev_sub = await db_session.scalar(
            select(DeveloperSubscriptionModel).where(
                DeveloperSubscriptionModel.platform_user_id == platform_user.platform_user_id
            )
        )
        if dev_sub is None:
            dev_sub = DeveloperSubscriptionModel(
                platform_user_id=platform_user.platform_user_id,
                plan_id=plan.id,
                status="active",
                current_period_start=now,
                current_period_end=period_end,
            )
            db_session.add(dev_sub)
        else:
            dev_sub.plan_id = plan.id
            dev_sub.status = "active"
            dev_sub.current_period_start = now
            dev_sub.current_period_end = period_end
            dev_sub.updated_at = now

        owned_apps = (
            await db_session.scalars(
                select(AppModel).where(
                    AppModel.owner_user_id == platform_user.platform_user_id,
                    AppModel.status != "deleted",
                )
            )
        ).all()
        for app_row in owned_apps:
            sync_plan_quotas_to_app(app_row, plan)
            app_sub = await db_session.scalar(
                select(SubscriptionModel).where(SubscriptionModel.app_id == app_row.id)
            )
            if app_sub is None:
                db_session.add(
                    SubscriptionModel(
                        app_id=app_row.id,
                        plan_id=plan.id,
                        status="active",
                        current_period_start=now,
                        current_period_end=period_end,
                    )
                )
            else:
                app_sub.plan_id = plan.id
                app_sub.status = "active"
                app_sub.current_period_start = now
                app_sub.current_period_end = period_end
                app_sub.updated_at = now

        price_micros, bonus_micros, total_grant_micros = _compute_plan_grant_micros(plan)
        should_grant = total_grant_micros > 0
        if should_grant and not is_admin and plan.price_cents_monthly <= 0:
            claimed_at = await db_session.scalar(
                select(PlatformUserModel.trial_credit_claimed_at).where(
                    PlatformUserModel.id == platform_user.platform_user_id
                )
            )
            if claimed_at is not None and _require_verified_payment(settings):
                should_grant = False
            else:
                recent_cutoff = now - timedelta(days=30)
                dup = await db_session.scalar(
                    select(DeveloperCreditLedgerModel.id).where(
                        DeveloperCreditLedgerModel.platform_user_id == platform_user.platform_user_id,
                        DeveloperCreditLedgerModel.entry_type == "grant",
                        DeveloperCreditLedgerModel.reference_type == "developer_subscription",
                        DeveloperCreditLedgerModel.reference_id == plan.slug,
                        DeveloperCreditLedgerModel.created_at >= recent_cutoff,
                    )
                )
                if dup is not None:
                    should_grant = False

        if should_grant or plan.price_cents_monthly > 0 or is_admin:
            dw = await get_or_create_developer_wallet(
                db_session,
                platform_user_id=platform_user.platform_user_id,
                for_update=True,
                has_paid_default=(plan.price_cents_monthly > 0 or is_admin),
            )
            if plan.price_cents_monthly > 0 or is_admin:
                dw.has_paid_topup = True
                dw.updated_at = now
            if should_grant:
                dw.balance_micros = int(dw.balance_micros) + total_grant_micros
                dw.updated_at = now
                after_eff = int(dw.balance_micros) + (
                    max(0, int(dw.trial_balance_micros))
                    if (dw.trial_expires_at is None or now < dw.trial_expires_at)
                    else 0
                )
                db_session.add(
                    DeveloperCreditLedgerModel(
                        platform_user_id=platform_user.platform_user_id,
                        wallet_id=dw.id,
                        app_id=owned_apps[0].id if owned_apps else None,
                        entry_type="grant",
                        amount_micros=total_grant_micros,
                        balance_after_micros=after_eff,
                        reference_type="developer_subscription",
                        reference_id=plan.slug,
                        description=_format_plan_grant_description(
                            "Plan credit grant for",
                            plan,
                            price_micros,
                            bonus_micros,
                            total_grant_micros,
                        ),
                    )
                )
        await db_session.flush()
        return SubscriptionResponse(
            id=dev_sub.id,
            app_id=owned_apps[0].id if owned_apps else None,
            plan=PlanResponse.from_orm_model(plan),
            status=dev_sub.status,
            current_period_start=dev_sub.current_period_start,
            current_period_end=dev_sub.current_period_end,
            scope="developer",
            owner_user_id=platform_user.platform_user_id,
        )


@router.get("/v1/platform/billing/usage-quotas", response_model=DeveloperUsageQuotasResponse)
async def get_developer_billing_usage_quotas(
    request: Request,
    platform_user: PlatformPrincipalContext = Depends(get_current_platform_user),
) -> DeveloperUsageQuotasResponse:
    """Return aggregated account-level usage metrics and effective plan quotas for the developer."""
    db_manager = request.app.state.db_manager
    settings: Settings = request.app.state.settings
    async with db_manager.session(system=True) as db_session:
        await ensure_default_plans(db_session)
        data = await get_developer_usage_quotas(
            db_session,
            platform_user_id=platform_user.platform_user_id,
            settings=settings,
        )
        plan_obj = data.pop("plan", None)
        return DeveloperUsageQuotasResponse(
            **data,
            plan=PlanResponse.from_orm_model(plan_obj) if plan_obj is not None else None,
        )


# ---------------------------------------------------------------------------
# Unified Payment Orders & Native Alipay / WeChat Pay v3 Webhooks (Phase 2)
# ---------------------------------------------------------------------------
class CreatePaymentOrderRequest(BaseModel):
    provider: Literal["alipay", "wechat_pay", "stripe"]
    kind: Literal["subscription", "topup"]
    plan_slug: Optional[str] = Field(default=None, min_length=2, max_length=64)
    amount_micros: Optional[int] = Field(default=None, gt=0, le=100_000_000_000)
    amount_cents: Optional[int] = Field(default=None, ge=50, le=10_000_000)
    channel: Literal["pc", "mobile", "qr"] = "pc"
    enforce_balance: bool = True
    success_url: Optional[str] = None
    cancel_url: Optional[str] = None


class PaymentOrderResponse(BaseModel):
    id: uuid.UUID
    order_no: str
    app_id: uuid.UUID
    provider: str
    kind: str
    plan_slug: Optional[str] = None
    amount_micros: int
    display_amount_usd_cents: int
    pay_amount_cny_fen: int
    exchange_rate: float
    currency: str
    status: str
    channel: str
    checkout_url: Optional[str] = None
    qr_code_url: Optional[str] = None
    provider_trade_no: Optional[str] = None
    expires_at: datetime
    paid_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_orm_model(cls, o: PaymentOrderModel) -> "PaymentOrderResponse":
        return cls(
            id=o.id,
            order_no=o.order_no,
            app_id=o.app_id,
            provider=o.provider,
            kind=o.kind,
            plan_slug=o.plan_slug,
            amount_micros=int(o.amount_micros or 0),
            display_amount_usd_cents=int(o.display_amount_usd_cents or 0),
            pay_amount_cny_fen=int(o.pay_amount_cny_fen or 0),
            exchange_rate=float(o.exchange_rate or 0),
            currency=o.currency,
            status=o.status,
            channel=o.channel,
            checkout_url=o.checkout_url,
            qr_code_url=o.qr_code_url,
            provider_trade_no=o.provider_trade_no,
            expires_at=o.expires_at,
            paid_at=o.paid_at,
            closed_at=o.closed_at,
            created_at=o.created_at,
            updated_at=o.updated_at,
        )


@router.get("/v1/billing/payment-providers")
async def get_billing_payment_providers(request: Request) -> dict[str, Any]:
    """Return live readiness status for Alipay (RSA2), WeChat Pay v3, and Stripe."""
    settings: Settings = request.app.state.settings
    return get_payment_providers_status(settings)


@router.post(
    "/v1/billing/orders",
    response_model=PaymentOrderResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_billing_payment_order(
    payload: CreatePaymentOrderRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> PaymentOrderResponse:
    """Create a payment order via Alipay (page/QR), WeChat Pay v3 (Native QR), or Stripe."""
    db_manager = request.app.state.db_manager
    settings: Settings = request.app.state.settings
    effective_enforce = (
        payload.enforce_balance
        if await is_platform_admin_request(request, settings)
        else True
    )
    platform_user_id: Optional[uuid.UUID] = None
    async with db_manager.session(app_id=principal.app_id) as db_session:
        app_row = await db_session.get(AppModel, principal.app_id)
        if app_row is not None:
            platform_user_id = app_row.owner_user_id

    order = await svc_create_payment_order(
        db_manager,
        settings,
        app_id=principal.app_id,
        platform_user_id=platform_user_id,
        provider=payload.provider,
        kind=payload.kind,
        plan_slug=payload.plan_slug,
        amount_micros=payload.amount_micros,
        amount_cents=payload.amount_cents,
        channel=payload.channel,
        enforce_balance=effective_enforce,
        success_url=payload.success_url,
        cancel_url=payload.cancel_url,
        ensure_plans_fn=ensure_default_plans,
    )
    return PaymentOrderResponse.from_orm_model(order)


@router.get("/v1/billing/orders", response_model=list[PaymentOrderResponse])
async def list_billing_payment_orders(
    request: Request,
    limit: int = Query(default=30, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    principal: PrincipalContext = Depends(require_app_client),
) -> list[PaymentOrderResponse]:
    """List recent payment orders belonging to the authenticated App."""
    rows = await svc_list_payment_orders(
        request.app.state.db_manager,
        app_id=principal.app_id,
        limit=limit,
        offset=offset,
    )
    return [PaymentOrderResponse.from_orm_model(r) for r in rows]


@router.get("/v1/billing/orders/{order_no}", response_model=PaymentOrderResponse)
async def get_billing_payment_order(
    order_no: str,
    request: Request,
    sync: bool = Query(default=False),
    principal: PrincipalContext = Depends(require_app_client),
) -> PaymentOrderResponse:
    """Fetch a payment order by `order_no`, optionally syncing live status from Alipay/WeChat."""
    db_manager = request.app.state.db_manager
    settings: Settings = request.app.state.settings
    if sync:
        order = await svc_sync_payment_order_status(
            db_manager,
            settings,
            app_id=principal.app_id,
            order_no=order_no,
            apply_subscription_fn=_apply_subscription_and_grant,
            credit_topup_fn=_credit_wallet_topup,
            ensure_plans_fn=ensure_default_plans,
        )
        return PaymentOrderResponse.from_orm_model(order)
    async with db_manager.session(app_id=principal.app_id) as db_session:
        order = await db_session.scalar(
            select(PaymentOrderModel).where(
                PaymentOrderModel.app_id == principal.app_id,
                PaymentOrderModel.order_no == order_no,
            )
        )
        if order is None:
            raise ResourceNotFoundError("PaymentOrder", order_no)
        return PaymentOrderResponse.from_orm_model(order)


@router.post("/v1/billing/webhooks/alipay")
async def handle_alipay_webhook(request: Request) -> PlainTextResponse:
    """Receive and RSA2-verify Alipay async form notifications."""
    form = await request.form()
    payload = {str(k): str(v) for k, v in form.multi_items()}
    ok = await svc_handle_alipay_notification(
        request.app.state.db_manager,
        request.app.state.settings,
        payload,
        apply_subscription_fn=_apply_subscription_and_grant,
        credit_topup_fn=_credit_wallet_topup,
        ensure_plans_fn=ensure_default_plans,
    )
    if ok:
        return PlainTextResponse("success", status_code=200)
    return PlainTextResponse("failure", status_code=400)


@router.post("/v1/billing/webhooks/wechat")
async def handle_wechat_pay_webhook(request: Request) -> JSONResponse:
    """Receive, verify (RSA-SHA256), and decrypt (AES-256-GCM) WeChat Pay v3 notifications."""
    raw_body = await request.body()
    headers = {k: v for k, v in request.headers.items()}
    ok, reason = await svc_handle_wechat_pay_notification(
        request.app.state.db_manager,
        request.app.state.settings,
        headers,
        raw_body,
        apply_subscription_fn=_apply_subscription_and_grant,
        credit_topup_fn=_credit_wallet_topup,
        ensure_plans_fn=ensure_default_plans,
    )
    if ok:
        return JSONResponse({"code": "SUCCESS", "message": "成功"}, status_code=200)
    return JSONResponse({"code": "FAIL", "message": reason}, status_code=400)
