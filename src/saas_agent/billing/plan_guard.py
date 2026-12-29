"""Unified plan resolution, feature gating, quota enforcement, and sandbox metering."""

from __future__ import annotations

from datetime import datetime
import math
from typing import Any, Literal, Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from saas_agent.billing.wallet_service import (
    deduct_usage_micros,
    get_app_monthly_spent_micros,
    resolve_billing_wallet,
)
from saas_agent.config import Settings
from saas_agent.domain.exceptions import (
    PaymentRequiredError,
    PermissionDeniedError,
    QuotaExceededError,
)
from saas_agent.domain.models import (
    AgentRoutineModel,
    AppModel,
    DeveloperSubscriptionModel,
    FileObjectModel,
    PlanModel,
    RunModel,
    SandboxModel,
    SubscriptionModel,
    utcnow,
)

PlanScope = Literal["developer", "app", "none"]


def _utc_month_start(ref: Optional[datetime] = None) -> datetime:
    now = ref or utcnow()
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


async def resolve_developer_plan(
    db_session: AsyncSession,
    platform_user_id: uuid.UUID,
) -> Optional[PlanModel]:
    """Return the active PlanModel for a developer's account-level subscription, if any."""
    sub = await db_session.scalar(
        select(DeveloperSubscriptionModel).where(
            DeveloperSubscriptionModel.platform_user_id == platform_user_id,
            DeveloperSubscriptionModel.status == "active",
        )
    )
    if sub is None:
        return None
    return await db_session.get(PlanModel, sub.plan_id)


async def resolve_effective_plan_for_app(
    db_session: AsyncSession,
    app_id: uuid.UUID,
    *,
    app_row: Optional[AppModel] = None,
) -> tuple[Optional[PlanModel], PlanScope, Optional[uuid.UUID]]:
    """Resolve the active plan governing an App (developer subscription first, then app subscription)."""
    app = app_row if app_row is not None else await db_session.get(AppModel, app_id)
    if app is not None and app.owner_user_id is not None:
        dev_plan = await resolve_developer_plan(db_session, app.owner_user_id)
        if dev_plan is not None:
            return dev_plan, "developer", app.owner_user_id

    app_sub = await db_session.scalar(
        select(SubscriptionModel).where(
            SubscriptionModel.app_id == app_id,
            SubscriptionModel.status == "active",
        )
    )
    if app_sub is not None:
        plan = await db_session.get(PlanModel, app_sub.plan_id)
        if plan is not None:
            return plan, "app", app.owner_user_id if app is not None else None

    return None, "none", app.owner_user_id if app is not None else None


async def _owned_app_ids(
    db_session: AsyncSession,
    platform_user_id: uuid.UUID,
) -> list[uuid.UUID]:
    rows = (
        await db_session.scalars(
            select(AppModel.id).where(
                AppModel.owner_user_id == platform_user_id,
                AppModel.status != "deleted",
            )
        )
    ).all()
    return list(rows)


async def check_plan_feature_enabled(
    db_session: AsyncSession,
    *,
    app_id: uuid.UUID,
    feature_key: str,
    app_row: Optional[AppModel] = None,
) -> Optional[PlanModel]:
    """Enforce a plan feature gate ONLY when the resolved plan explicitly sets it to False."""
    plan, _scope, _owner = await resolve_effective_plan_for_app(
        db_session, app_id, app_row=app_row
    )
    if plan is not None:
        features = plan.features or {}
        if features.get(feature_key) is False:
            raise PermissionDeniedError(
                f"Feature '{feature_key}' is not enabled on plan '{plan.slug}'. Upgrade your plan to continue.",
                code="PLAN_FEATURE_DISABLED",
            )
    return plan


async def check_developer_max_apps(
    db_session: AsyncSession,
    *,
    platform_user_id: uuid.UUID,
    is_superadmin: bool = False,
) -> None:
    """Enforce developer-level max_apps cap ONLY when the active plan sets max_apps > 0."""
    if is_superadmin:
        return
    plan = await resolve_developer_plan(db_session, platform_user_id)
    if plan is None or int(plan.max_apps or 0) <= 0:
        return
    cap = int(plan.max_apps)
    current_count = int(
        await db_session.scalar(
            select(func.count(AppModel.id)).where(
                AppModel.owner_user_id == platform_user_id,
                AppModel.status != "deleted",
            )
        )
        or 0
    )
    if current_count >= cap:
        raise QuotaExceededError(
            f"Developer app quota ({current_count}/{cap}) exceeded on plan '{plan.slug}'. Upgrade your plan to create more apps."
        )


async def check_monthly_run_limit(
    db_session: AsyncSession,
    *,
    app: AppModel,
) -> None:
    """Enforce monthly Run count quota (applies to both platform and BYOK runs when > 0)."""
    plan, scope, owner_user_id = await resolve_effective_plan_for_app(
        db_session, app.id, app_row=app
    )
    plan_limit = int(plan.monthly_run_limit or 0) if plan is not None else 0
    settings_dict = app.settings or {}
    raw_app_limit = settings_dict.get("monthly_run_limit")
    app_limit = 0
    if raw_app_limit is not None:
        try:
            app_limit = max(0, int(raw_app_limit))
        except (TypeError, ValueError):
            app_limit = 0
    limit = plan_limit if plan_limit > 0 else app_limit
    if limit <= 0:
        return

    month_start = _utc_month_start()
    if scope == "developer" and owner_user_id is not None:
        app_ids = await _owned_app_ids(db_session, owner_user_id)
        if not app_ids:
            return
        used_runs = int(
            await db_session.scalar(
                select(func.count(RunModel.id)).where(
                    RunModel.app_id.in_(app_ids),
                    RunModel.created_at >= month_start,
                )
            )
            or 0
        )
        scope_label = "Developer"
    else:
        used_runs = int(
            await db_session.scalar(
                select(func.count(RunModel.id)).where(
                    RunModel.app_id == app.id,
                    RunModel.created_at >= month_start,
                )
            )
            or 0
        )
        scope_label = "App"

    if used_runs >= limit:
        raise QuotaExceededError(
            f"{scope_label} monthly Run limit ({used_runs}/{limit}) exceeded. Upgrade your plan to continue."
        )


async def check_sandbox_plan_and_wallet(
    db_session: AsyncSession,
    *,
    app_id: uuid.UUID,
    used_byok: bool,
    settings: Settings,
    app_row: Optional[AppModel] = None,
    backend_type: str = "e2b",
) -> None:
    """Gate sandbox creation/re-creation against plan feature flag, monthly minutes, and platform wallet."""
    app = app_row if app_row is not None else await db_session.get(AppModel, app_id)
    plan, scope, owner_user_id = await resolve_effective_plan_for_app(
        db_session, app_id, app_row=app
    )
    if plan is not None and (plan.features or {}).get("sandbox") is False:
        raise PermissionDeniedError(
            f"Feature 'sandbox' is not enabled on plan '{plan.slug}'. Upgrade your plan to continue.",
            code="PLAN_FEATURE_DISABLED",
        )

    monthly_min_cap = int(plan.sandbox_minutes_monthly or 0) if plan is not None else 0
    if monthly_min_cap > 0:
        month_start = _utc_month_start()
        if scope == "developer" and owner_user_id is not None:
            app_ids = await _owned_app_ids(db_session, owner_user_id)
            used_seconds = (
                int(
                    await db_session.scalar(
                        select(func.coalesce(func.sum(SandboxModel.metered_seconds), 0)).where(
                            SandboxModel.app_id.in_(app_ids),
                            SandboxModel.created_at >= month_start,
                        )
                    )
                    or 0
                )
                if app_ids
                else 0
            )
        else:
            used_seconds = int(
                await db_session.scalar(
                    select(func.coalesce(func.sum(SandboxModel.metered_seconds), 0)).where(
                        SandboxModel.app_id == app_id,
                        SandboxModel.created_at >= month_start,
                    )
                )
                or 0
            )
        used_minutes = math.ceil(used_seconds / 60) if used_seconds > 0 else 0
        if used_minutes >= monthly_min_cap:
            raise QuotaExceededError(
                f"Monthly sandbox minutes quota ({used_minutes}/{monthly_min_cap} min) exceeded on plan '{plan.slug}'."
            )

    if (
        backend_type != "e2b"
        or used_byok
        or int(settings.sandbox_e2b_cost_micros_per_minute or 0) <= 0
    ):
        return

    wallet_ctx = await resolve_billing_wallet(
        db_session, app_id=app_id, app_row=app, create_if_missing=False
    )
    if wallet_ctx.exists and wallet_ctx.enforce_balance and wallet_ctx.effective_balance_micros <= 0:
        err_code = (
            "DEVELOPER_WALLET_EXHAUSTED"
            if wallet_ctx.scope == "developer"
            else "APP_WALLET_EXHAUSTED"
        )
        raise PaymentRequiredError(
            "Insufficient wallet balance for platform-managed E2B sandbox. "
            "Top up your wallet or configure a BYOK E2B API key in /admin/credentials.",
            code=err_code,
        )

    if app is not None and wallet_ctx.exists and wallet_ctx.enforce_balance:
        raw_budget = (app.settings or {}).get("monthly_budget_micros")
        try:
            budget = max(0, int(raw_budget)) if raw_budget is not None else 0
        except (TypeError, ValueError):
            budget = 0
        if budget > 0:
            spent = await get_app_monthly_spent_micros(
                db_session, app_id=app.id, scope=wallet_ctx.scope
            )
            if spent >= budget:
                raise PaymentRequiredError(
                    f"App monthly budget ({budget} micros) exceeded (spent={spent}). "
                    "Increase monthly_budget_micros in App settings or configure a BYOK E2B API key.",
                    code="APP_BUDGET_EXCEEDED",
                )


async def settle_sandbox_usage(
    db_session: AsyncSession,
    *,
    sandbox_row: SandboxModel,
    closed_at: datetime,
    settings: Settings,
) -> tuple[int, int]:
    """Idempotently meter sandbox elapsed duration and deduct platform E2B cost when non-BYOK."""
    if sandbox_row.billed_at is not None:
        return int(sandbox_row.metered_seconds or 0), int(sandbox_row.cost_usd_micros or 0)

    created_at = sandbox_row.created_at
    effective_end = closed_at
    if sandbox_row.expires_at is not None and sandbox_row.expires_at < effective_end:
        effective_end = sandbox_row.expires_at
    if created_at is not None and effective_end > created_at:
        elapsed_seconds = max(1, int((effective_end - created_at).total_seconds()))
    else:
        elapsed_seconds = 0

    sandbox_row.metered_seconds = elapsed_seconds
    sandbox_row.billed_at = closed_at

    rate_per_min = int(settings.sandbox_e2b_cost_micros_per_minute or 0)
    if (
        sandbox_row.used_byok
        or sandbox_row.backend_type != "e2b"
        or rate_per_min <= 0
        or elapsed_seconds <= 0
    ):
        sandbox_row.cost_usd_micros = 0
        await db_session.flush()
        return elapsed_seconds, 0

    billed_minutes = max(1, math.ceil(elapsed_seconds / 60))
    cost_micros = billed_minutes * rate_per_min
    sandbox_row.cost_usd_micros = cost_micros
    await deduct_usage_micros(
        db_session,
        app_id=sandbox_row.app_id,
        amount_micros=cost_micros,
        reference_type="sandbox",
        reference_id=str(sandbox_row.id),
        description=f"E2B sandbox usage ({billed_minutes} min)",
        enforce_sufficient=False,
    )
    await db_session.flush()
    return elapsed_seconds, cost_micros


async def check_routine_quota(
    db_session: AsyncSession,
    *,
    app_id: uuid.UUID,
) -> None:
    """Enforce routine feature gate and optional `features.max_routines` cap."""
    plan = await check_plan_feature_enabled(
        db_session, app_id=app_id, feature_key="routines"
    )
    if plan is None:
        return
    raw_max = (plan.features or {}).get("max_routines")
    if raw_max is None:
        return
    try:
        max_routines = int(raw_max)
    except (TypeError, ValueError):
        return
    if max_routines <= 0:
        return
    active_count = int(
        await db_session.scalar(
            select(func.count(AgentRoutineModel.id)).where(
                AgentRoutineModel.app_id == app_id,
                AgentRoutineModel.status != "disabled",
            )
        )
        or 0
    )
    if active_count >= max_routines:
        raise QuotaExceededError(
            f"Routine quota ({active_count}/{max_routines}) exceeded on plan '{plan.slug}'."
        )


def sync_plan_quotas_to_app(app_row: AppModel, plan: PlanModel) -> None:
    """Apply plan quota values onto an AppModel row and its settings dict."""
    app_row.rpm_limit = plan.rpm_limit
    app_row.tpm_limit = plan.tpm_limit
    app_row.max_concurrent_runs = plan.max_concurrent_runs
    new_settings = dict(app_row.settings or {})
    new_settings["storage_quota_bytes"] = int(plan.storage_quota_bytes)
    new_settings["monthly_token_limit"] = int(plan.monthly_token_limit)
    new_settings["monthly_run_limit"] = int(plan.monthly_run_limit or 0)
    new_settings["retention_days"] = int(plan.retention_days or 0)
    app_row.settings = new_settings
    app_row.updated_at = utcnow()


async def get_developer_usage_quotas(
    db_session: AsyncSession,
    *,
    platform_user_id: uuid.UUID,
    settings: Settings,
) -> dict[str, Any]:
    """Aggregate developer-level usage and effective quotas across all non-deleted owned Apps."""
    app_ids = await _owned_app_ids(db_session, platform_user_id)
    apps_count = len(app_ids)
    plan = await resolve_developer_plan(db_session, platform_user_id)
    month_start = _utc_month_start()

    monthly_runs = 0
    storage_bytes = 0
    sandbox_seconds = 0
    routine_count = 0
    monthly_spent_micros = 0

    if app_ids:
        monthly_runs = int(
            await db_session.scalar(
                select(func.count(RunModel.id)).where(
                    RunModel.app_id.in_(app_ids),
                    RunModel.created_at >= month_start,
                )
            )
            or 0
        )
        storage_bytes = int(
            await db_session.scalar(
                select(func.coalesce(func.sum(FileObjectModel.size_bytes), 0)).where(
                    FileObjectModel.app_id.in_(app_ids)
                )
            )
            or 0
        )
        sandbox_seconds = int(
            await db_session.scalar(
                select(func.coalesce(func.sum(SandboxModel.metered_seconds), 0)).where(
                    SandboxModel.app_id.in_(app_ids),
                    SandboxModel.created_at >= month_start,
                )
            )
            or 0
        )
        routine_count = int(
            await db_session.scalar(
                select(func.count(AgentRoutineModel.id)).where(
                    AgentRoutineModel.app_id.in_(app_ids),
                    AgentRoutineModel.status != "disabled",
                )
            )
            or 0
        )
        for aid in app_ids:
            monthly_spent_micros += await get_app_monthly_spent_micros(
                db_session, app_id=aid, scope="developer"
            )

    from saas_agent.billing.wallet_service import get_or_create_developer_wallet

    dw = await get_or_create_developer_wallet(
        db_session, platform_user_id=platform_user_id, for_update=False
    )
    now = utcnow()
    active_trial = (
        max(0, int(dw.trial_balance_micros))
        if (dw.trial_expires_at is None or now < dw.trial_expires_at)
        else 0
    )
    wallet_balance_micros = int(dw.balance_micros) + active_trial

    return {
        "platform_user_id": platform_user_id,
        "apps_count": apps_count,
        "max_apps": int(plan.max_apps or 0) if plan is not None else 0,
        "monthly_runs": monthly_runs,
        "monthly_run_limit": int(plan.monthly_run_limit or 0) if plan is not None else 0,
        "storage_bytes": storage_bytes,
        "storage_quota_bytes": (
            int(plan.storage_quota_bytes or 0)
            if plan is not None
            else int(settings.default_storage_quota_bytes)
        ),
        "sandbox_minutes_used": math.ceil(sandbox_seconds / 60) if sandbox_seconds > 0 else 0,
        "sandbox_minutes_monthly": (
            int(plan.sandbox_minutes_monthly or 0) if plan is not None else 0
        ),
        "sandbox_e2b_cost_micros_per_minute": int(
            settings.sandbox_e2b_cost_micros_per_minute or 0
        ),
        "routine_count": routine_count,
        "retention_days": int(plan.retention_days or 0) if plan is not None else 0,
        "wallet_balance_micros": wallet_balance_micros,
        "monthly_spent_micros": monthly_spent_micros,
        "plan": plan,
    }
