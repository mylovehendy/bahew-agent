"""Unified dual-scope billing wallet service (Developer shared wallet + Standalone App wallet)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import fnmatch
from typing import Literal, Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from saas_agent.billing.registration_guard import canonicalize_email
from saas_agent.config import Settings
from saas_agent.domain.exceptions import PaymentRequiredError, ResourceNotFoundError
from saas_agent.domain.models import (
    AppModel,
    CreditLedgerModel,
    CreditWalletModel,
    DeveloperCreditLedgerModel,
    DeveloperCreditWalletModel,
    PlatformUserModel,
    PlatformUserRole,
    utcnow,
)


@dataclass
class ResolvedWalletContext:
    """Resolved billing wallet context for an App (either owner's developer wallet or standalone app wallet)."""

    scope: Literal["developer", "app"]
    app: Optional[AppModel]
    owner_user_id: Optional[uuid.UUID]
    owner_role: Optional[str]
    developer_wallet: Optional[DeveloperCreditWalletModel]
    app_wallet: Optional[CreditWalletModel]

    @property
    def exists(self) -> bool:
        return (
            self.developer_wallet is not None
            if self.scope == "developer"
            else self.app_wallet is not None
        )

    @property
    def enforce_balance(self) -> bool:
        if self.scope == "developer":
            return (
                bool(self.developer_wallet.enforce_balance)
                if self.developer_wallet is not None
                else True
            )
        return (
            bool(self.app_wallet.enforce_balance)
            if self.app_wallet is not None
            else False
        )

    @property
    def paid_balance_micros(self) -> int:
        if self.scope == "developer":
            return (
                int(self.developer_wallet.balance_micros)
                if self.developer_wallet is not None
                else 0
            )
        return (
            int(self.app_wallet.balance_micros)
            if self.app_wallet is not None
            else 0
        )

    @property
    def trial_balance_micros(self) -> int:
        if self.scope == "developer" and self.developer_wallet is not None:
            return int(self.developer_wallet.trial_balance_micros)
        return 0

    @property
    def trial_expires_at(self):
        if self.scope == "developer" and self.developer_wallet is not None:
            return self.developer_wallet.trial_expires_at
        return None

    @property
    def trial_expired(self) -> bool:
        if self.scope != "developer" or self.developer_wallet is None:
            return False
        if int(self.developer_wallet.trial_balance_micros) <= 0:
            return False
        exp = self.developer_wallet.trial_expires_at
        return exp is not None and utcnow() >= exp

    @property
    def trial_active_micros(self) -> int:
        if self.scope != "developer" or self.developer_wallet is None:
            return 0
        bal = max(0, int(self.developer_wallet.trial_balance_micros))
        if bal <= 0:
            return 0
        exp = self.developer_wallet.trial_expires_at
        if exp is not None and utcnow() >= exp:
            return 0
        return bal

    @property
    def effective_balance_micros(self) -> int:
        if self.scope == "developer":
            return self.paid_balance_micros + self.trial_active_micros
        return self.paid_balance_micros

    @property
    def has_paid_topup(self) -> bool:
        if self.scope == "app":
            return True
        if self.owner_role == PlatformUserRole.SUPERADMIN.value:
            return True
        if self.developer_wallet is None:
            return False
        return bool(self.developer_wallet.has_paid_topup)

    @property
    def is_trial_restricted(self) -> bool:
        return (
            self.scope == "developer"
            and self.enforce_balance
            and not self.has_paid_topup
            and self.owner_role != PlatformUserRole.SUPERADMIN.value
        )


async def get_or_create_developer_wallet(
    db_session: AsyncSession,
    *,
    platform_user_id: uuid.UUID,
    for_update: bool = False,
    enforce_default: bool = True,
    has_paid_default: bool = False,
) -> DeveloperCreditWalletModel:
    stmt = select(DeveloperCreditWalletModel).where(
        DeveloperCreditWalletModel.platform_user_id == platform_user_id
    )
    if for_update:
        stmt = stmt.with_for_update()
    wallet = await db_session.scalar(stmt)
    if wallet is not None:
        return wallet
    wallet = DeveloperCreditWalletModel(
        platform_user_id=platform_user_id,
        balance_micros=0,
        trial_balance_micros=0,
        trial_expires_at=None,
        has_paid_topup=has_paid_default,
        enforce_balance=enforce_default,
    )
    db_session.add(wallet)
    await db_session.flush()
    return wallet


async def ensure_developer_wallet_on_signup(
    db_session: AsyncSession,
    *,
    platform_user: PlatformUserModel,
    settings: Settings,
    register_ip: Optional[str] = None,
) -> tuple[DeveloperCreditWalletModel, bool]:
    """Create a developer's shared wallet and grant one-time $1.00 trial credit if eligible."""
    existing = await db_session.scalar(
        select(DeveloperCreditWalletModel)
        .where(DeveloperCreditWalletModel.platform_user_id == platform_user.id)
        .with_for_update()
    )
    if existing is not None:
        return existing, False

    if platform_user.role == PlatformUserRole.SUPERADMIN.value:
        wallet = DeveloperCreditWalletModel(
            platform_user_id=platform_user.id,
            balance_micros=0,
            trial_balance_micros=0,
            trial_expires_at=None,
            has_paid_topup=True,
            enforce_balance=True,
        )
        db_session.add(wallet)
        await db_session.flush()
        return wallet, False

    norm_canonical = platform_user.canonical_email or canonicalize_email(platform_user.email)
    if not platform_user.canonical_email:
        platform_user.canonical_email = norm_canonical
    cleaned_ip = (register_ip or "").strip()[:64] or None
    if cleaned_ip and not platform_user.register_ip:
        platform_user.register_ip = cleaned_ip

    trial_amount = max(0, int(settings.developer_trial_credits_micros))
    eligible = trial_amount > 0

    if eligible and platform_user.trial_credit_claimed_at is not None:
        eligible = False

    if eligible and norm_canonical:
        dup_claimed = await db_session.scalar(
            select(PlatformUserModel.id).where(
                PlatformUserModel.canonical_email == norm_canonical,
                PlatformUserModel.id != platform_user.id,
                PlatformUserModel.trial_credit_claimed_at.is_not(None),
            )
        )
        if dup_claimed is not None:
            eligible = False

    if (
        eligible
        and settings.is_production
        and int(settings.registration_trial_max_per_ip) > 0
        and cleaned_ip
    ):
        ip_claimed_count = int(
            await db_session.scalar(
                select(func.count(PlatformUserModel.id)).where(
                    PlatformUserModel.register_ip == cleaned_ip,
                    PlatformUserModel.trial_credit_claimed_at.is_not(None),
                )
            )
            or 0
        )
        if ip_claimed_count >= int(settings.registration_trial_max_per_ip):
            eligible = False

    now = utcnow()
    expire_days = max(1, int(settings.developer_trial_expire_days))
    wallet = DeveloperCreditWalletModel(
        platform_user_id=platform_user.id,
        balance_micros=0,
        trial_balance_micros=trial_amount if eligible else 0,
        trial_expires_at=(now + timedelta(days=expire_days)) if eligible else None,
        has_paid_topup=False,
        enforce_balance=True,
    )
    db_session.add(wallet)
    await db_session.flush()

    if eligible:
        platform_user.trial_credit_claimed_at = now
        platform_user.updated_at = now
        db_session.add(
            DeveloperCreditLedgerModel(
                platform_user_id=platform_user.id,
                wallet_id=wallet.id,
                app_id=None,
                entry_type="trial_grant",
                amount_micros=trial_amount,
                balance_after_micros=trial_amount,
                reference_type="signup",
                reference_id=str(platform_user.id),
                description=f"Initial developer trial credit ({expire_days} days)",
            )
        )
        await db_session.flush()

    return wallet, eligible


async def resolve_billing_wallet(
    db_session: AsyncSession,
    *,
    app_id: uuid.UUID,
    app_row: Optional[AppModel] = None,
    for_update: bool = False,
    create_if_missing: bool = False,
    enforce_default: bool = True,
) -> ResolvedWalletContext:
    """Resolve the authoritative billing wallet for `app_id`."""
    app = app_row if app_row is not None else await db_session.get(AppModel, app_id)
    if app is not None and app.owner_user_id is not None:
        owner_role = await db_session.scalar(
            select(PlatformUserModel.role).where(
                PlatformUserModel.id == app.owner_user_id
            )
        )
        stmt = select(DeveloperCreditWalletModel).where(
            DeveloperCreditWalletModel.platform_user_id == app.owner_user_id
        )
        if for_update:
            stmt = stmt.with_for_update()
        dev_wallet = await db_session.scalar(stmt)
        if dev_wallet is None and create_if_missing:
            dev_wallet = DeveloperCreditWalletModel(
                platform_user_id=app.owner_user_id,
                balance_micros=0,
                trial_balance_micros=0,
                trial_expires_at=None,
                has_paid_topup=(owner_role == PlatformUserRole.SUPERADMIN.value),
                enforce_balance=enforce_default,
            )
            db_session.add(dev_wallet)
            await db_session.flush()
        return ResolvedWalletContext(
            scope="developer",
            app=app,
            owner_user_id=app.owner_user_id,
            owner_role=owner_role,
            developer_wallet=dev_wallet,
            app_wallet=None,
        )

    stmt = select(CreditWalletModel).where(CreditWalletModel.app_id == app_id)
    if for_update:
        stmt = stmt.with_for_update()
    app_wallet = await db_session.scalar(stmt)
    if app_wallet is None and create_if_missing:
        app_wallet = CreditWalletModel(
            app_id=app_id,
            balance_micros=0,
            enforce_balance=enforce_default,
        )
        db_session.add(app_wallet)
        await db_session.flush()
    return ResolvedWalletContext(
        scope="app",
        app=app,
        owner_user_id=None,
        owner_role=None,
        developer_wallet=None,
        app_wallet=app_wallet,
    )


def is_model_allowed_for_trial(
    model_provider: Optional[str],
    model_name: Optional[str],
    settings: Settings,
) -> bool:
    """Return True if a model is allowed on unpaid developer trial credits."""
    provider = (model_provider or "").strip().lower()
    if provider == "mock":
        return True
    name = (model_name or "").strip().lower()
    if not name:
        return True
    patterns = [
        str(p).strip().lower()
        for p in (settings.developer_trial_allowed_model_patterns or [])
        if str(p).strip()
    ]
    if not patterns:
        return True
    return any(fnmatch.fnmatch(name, pat) for pat in patterns)


async def get_app_monthly_spent_micros(
    db_session: AsyncSession,
    *,
    app_id: uuid.UUID,
    scope: Literal["developer", "app"],
) -> int:
    """Return net usage spend in micros for `app_id` in the current UTC calendar month."""
    month_start = utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if scope == "developer":
        deducted = int(
            await db_session.scalar(
                select(func.coalesce(func.sum(-DeveloperCreditLedgerModel.amount_micros), 0)).where(
                    DeveloperCreditLedgerModel.app_id == app_id,
                    DeveloperCreditLedgerModel.entry_type == "usage_deduct",
                    DeveloperCreditLedgerModel.created_at >= month_start,
                )
            )
            or 0
        )
        refunded = int(
            await db_session.scalar(
                select(func.coalesce(func.sum(DeveloperCreditLedgerModel.amount_micros), 0)).where(
                    DeveloperCreditLedgerModel.app_id == app_id,
                    DeveloperCreditLedgerModel.entry_type == "refund",
                    DeveloperCreditLedgerModel.created_at >= month_start,
                )
            )
            or 0
        )
    else:
        deducted = int(
            await db_session.scalar(
                select(func.coalesce(func.sum(-CreditLedgerModel.amount_micros), 0)).where(
                    CreditLedgerModel.app_id == app_id,
                    CreditLedgerModel.entry_type == "usage_deduct",
                    CreditLedgerModel.created_at >= month_start,
                )
            )
            or 0
        )
        refunded = int(
            await db_session.scalar(
                select(func.coalesce(func.sum(CreditLedgerModel.amount_micros), 0)).where(
                    CreditLedgerModel.app_id == app_id,
                    CreditLedgerModel.entry_type == "refund",
                    CreditLedgerModel.created_at >= month_start,
                )
            )
            or 0
        )
    return max(0, deducted - refunded)


async def check_wallet_and_budget_for_run(
    db_session: AsyncSession,
    *,
    app: AppModel,
    settings: Optional[Settings],
    used_byok: bool = False,
    model_provider: Optional[str] = None,
    model_name: Optional[str] = None,
    lock: bool = True,
) -> ResolvedWalletContext:
    """Enforce wallet balance, trial model allowlist, and per-app monthly budget for a Run.

    When `used_byok=True`, platform wallet balance, trial model restrictions, and monthly
    budget checks are all skipped because the App is paying upstream directly.
    """
    ctx = await resolve_billing_wallet(
        db_session, app_id=app.id, app_row=app, for_update=lock
    )
    if used_byok:
        return ctx

    if ctx.is_trial_restricted and settings is not None and model_name:
        if not is_model_allowed_for_trial(model_provider, model_name, settings):
            raise PaymentRequiredError(
                f"Trial accounts can only use economy/flash text models on platform credits "
                f"(model '{model_name}' is restricted). Configure your own model API key (BYOK) "
                f"in Credentials to unlock all models immediately, or top up your developer wallet.",
                code="TRIAL_MODEL_RESTRICTED",
            )

    if ctx.exists and ctx.enforce_balance and ctx.effective_balance_micros <= 0:
        if ctx.scope == "developer":
            if ctx.trial_expired:
                msg = (
                    "Developer trial credit has expired and paid balance is 0. "
                    "Configure BYOK model credentials for this app to run immediately at zero platform cost, "
                    "or top up your developer wallet."
                )
            else:
                msg = (
                    "Developer credit wallet balance exhausted. "
                    "Configure BYOK model credentials for this app to run immediately at zero platform cost, "
                    "or top up your developer wallet / upgrade plan."
                )
            raise PaymentRequiredError(msg, code="DEVELOPER_WALLET_EXHAUSTED")
        raise PaymentRequiredError(
            "App credit wallet balance exhausted. "
            "Configure BYOK model credentials for this app to run immediately at zero platform cost, "
            "or top up the app wallet / upgrade plan.",
            code="APP_WALLET_EXHAUSTED",
        )

    raw_budget = (app.settings or {}).get("monthly_budget_micros")
    if raw_budget is not None:
        budget = int(raw_budget)
        if budget > 0:
            spent = await get_app_monthly_spent_micros(
                db_session, app_id=app.id, scope=ctx.scope
            )
            if spent >= budget:
                raise PaymentRequiredError(
                    f"App monthly budget ({budget} micros) exceeded (spent={spent}). "
                    f"Increase monthly_budget_micros in App settings or use BYOK credentials.",
                    code="APP_BUDGET_EXCEEDED",
                )

    return ctx


async def deduct_usage_micros(
    db_session: AsyncSession,
    *,
    app_id: uuid.UUID,
    amount_micros: int,
    reference_type: str,
    reference_id: str,
    description: str,
    enforce_sufficient: bool = False,
) -> tuple[int, Optional[ResolvedWalletContext]]:
    """Atomically deduct usage cost from the resolved wallet (burning unexpired trial balance first).

    Returns `(deducted_micros, wallet_ctx)`.
    """
    if amount_micros <= 0:
        return 0, None

    ctx = await resolve_billing_wallet(db_session, app_id=app_id, for_update=True)
    if not ctx.exists:
        return 0, ctx

    now = utcnow()
    if ctx.scope == "developer":
        wallet = ctx.developer_wallet
        assert wallet is not None
        active_trial = ctx.trial_active_micros
        paid_bal = int(wallet.balance_micros)
        total_available = paid_bal + active_trial
        if enforce_sufficient and wallet.enforce_balance and total_available < amount_micros:
            msg = (
                "Developer trial credit has expired and paid balance is insufficient for platform media compute."
                if ctx.trial_expired
                else "Insufficient developer credit wallet balance for platform media compute."
            )
            raise PaymentRequiredError(msg, code="DEVELOPER_WALLET_EXHAUSTED")

        if wallet.enforce_balance:
            remaining = min(max(0, total_available), amount_micros)
            deducted = remaining
            from_trial = min(active_trial, remaining)
            from_paid = remaining - from_trial
            wallet.trial_balance_micros = max(0, int(wallet.trial_balance_micros) - from_trial)
            wallet.balance_micros = max(0, paid_bal - from_paid)
        else:
            deducted = amount_micros
            from_trial = min(active_trial, amount_micros)
            from_paid = amount_micros - from_trial
            wallet.trial_balance_micros = max(0, int(wallet.trial_balance_micros) - from_trial)
            wallet.balance_micros = paid_bal - from_paid

        wallet.updated_at = now
        after_effective = int(wallet.balance_micros) + (
            max(0, int(wallet.trial_balance_micros))
            if (wallet.trial_expires_at is None or now < wallet.trial_expires_at)
            else 0
        )
        db_session.add(
            DeveloperCreditLedgerModel(
                platform_user_id=wallet.platform_user_id,
                wallet_id=wallet.id,
                app_id=app_id,
                entry_type="usage_deduct",
                amount_micros=-int(deducted),
                balance_after_micros=after_effective,
                reference_type=reference_type,
                reference_id=reference_id,
                description=description,
            )
        )
        return int(deducted), ctx

    app_wallet = ctx.app_wallet
    assert app_wallet is not None
    if enforce_sufficient and app_wallet.enforce_balance and app_wallet.balance_micros < amount_micros:
        raise PaymentRequiredError(
            "Insufficient App credit wallet balance for platform media compute.",
            code="APP_WALLET_EXHAUSTED",
        )
    deducted = (
        min(max(0, int(app_wallet.balance_micros)), amount_micros)
        if app_wallet.enforce_balance
        else int(amount_micros)
    )
    app_wallet.balance_micros = (
        max(0, int(app_wallet.balance_micros) - amount_micros)
        if app_wallet.enforce_balance
        else (int(app_wallet.balance_micros) - amount_micros)
    )
    app_wallet.updated_at = now
    db_session.add(
        CreditLedgerModel(
            app_id=app_id,
            wallet_id=app_wallet.id,
            entry_type="usage_deduct",
            amount_micros=-int(deducted),
            balance_after_micros=int(app_wallet.balance_micros),
            reference_type=reference_type,
            reference_id=reference_id,
            description=description,
        )
    )
    return int(deducted), ctx


async def refund_usage_micros(
    db_session: AsyncSession,
    *,
    app_id: uuid.UUID,
    amount_micros: int,
    reference_type: str,
    reference_id: str,
    description: str,
) -> None:
    """Refund usage micros back to the resolved developer or standalone app wallet."""
    if amount_micros <= 0:
        return
    ctx = await resolve_billing_wallet(db_session, app_id=app_id, for_update=True)
    if not ctx.exists:
        return
    now = utcnow()
    if ctx.scope == "developer":
        wallet = ctx.developer_wallet
        assert wallet is not None
        if not wallet.has_paid_topup and (
            wallet.trial_expires_at is None or now < wallet.trial_expires_at
        ):
            wallet.trial_balance_micros = int(wallet.trial_balance_micros) + int(amount_micros)
        else:
            wallet.balance_micros = int(wallet.balance_micros) + int(amount_micros)
        wallet.updated_at = now
        after_effective = int(wallet.balance_micros) + (
            max(0, int(wallet.trial_balance_micros))
            if (wallet.trial_expires_at is None or now < wallet.trial_expires_at)
            else 0
        )
        db_session.add(
            DeveloperCreditLedgerModel(
                platform_user_id=wallet.platform_user_id,
                wallet_id=wallet.id,
                app_id=app_id,
                entry_type="refund",
                amount_micros=int(amount_micros),
                balance_after_micros=after_effective,
                reference_type=reference_type,
                reference_id=reference_id,
                description=description,
            )
        )
        return

    app_wallet = ctx.app_wallet
    assert app_wallet is not None
    app_wallet.balance_micros = int(app_wallet.balance_micros) + int(amount_micros)
    app_wallet.updated_at = now
    db_session.add(
        CreditLedgerModel(
            app_id=app_id,
            wallet_id=app_wallet.id,
            entry_type="refund",
            amount_micros=int(amount_micros),
            balance_after_micros=int(app_wallet.balance_micros),
            reference_type=reference_type,
            reference_id=reference_id,
            description=description,
        )
    )


async def credit_wallet_topup(
    db_session: AsyncSession,
    *,
    app_id: Optional[uuid.UUID] = None,
    platform_user_id: Optional[uuid.UUID] = None,
    amount_micros: int,
    entry_type: str = "topup",
    reference_type: str,
    reference_id: str,
    description: str,
    mark_paid: bool = True,
) -> ResolvedWalletContext:
    """Credit either a developer's shared wallet or a standalone app's credit wallet."""
    now = utcnow()
    if platform_user_id is not None:
        wallet = await get_or_create_developer_wallet(
            db_session,
            platform_user_id=platform_user_id,
            for_update=True,
            enforce_default=True,
        )
        wallet.balance_micros = int(wallet.balance_micros) + int(amount_micros)
        if mark_paid:
            wallet.has_paid_topup = True
        wallet.updated_at = now
        after_effective = int(wallet.balance_micros) + (
            max(0, int(wallet.trial_balance_micros))
            if (wallet.trial_expires_at is None or now < wallet.trial_expires_at)
            else 0
        )
        db_session.add(
            DeveloperCreditLedgerModel(
                platform_user_id=platform_user_id,
                wallet_id=wallet.id,
                app_id=app_id,
                entry_type=entry_type,
                amount_micros=int(amount_micros),
                balance_after_micros=after_effective,
                reference_type=reference_type,
                reference_id=reference_id,
                description=description,
            )
        )
        owner_role = await db_session.scalar(
            select(PlatformUserModel.role).where(PlatformUserModel.id == platform_user_id)
        )
        return ResolvedWalletContext(
            scope="developer",
            app=await db_session.get(AppModel, app_id) if app_id is not None else None,
            owner_user_id=platform_user_id,
            owner_role=owner_role,
            developer_wallet=wallet,
            app_wallet=None,
        )

    if app_id is None:
        raise ResourceNotFoundError("Wallet", "missing app_id and platform_user_id")

    ctx = await resolve_billing_wallet(
        db_session, app_id=app_id, for_update=True, create_if_missing=True
    )
    if ctx.scope == "developer":
        wallet = ctx.developer_wallet
        assert wallet is not None
        wallet.balance_micros = int(wallet.balance_micros) + int(amount_micros)
        if mark_paid:
            wallet.has_paid_topup = True
        wallet.updated_at = now
        after_effective = int(wallet.balance_micros) + (
            max(0, int(wallet.trial_balance_micros))
            if (wallet.trial_expires_at is None or now < wallet.trial_expires_at)
            else 0
        )
        db_session.add(
            DeveloperCreditLedgerModel(
                platform_user_id=wallet.platform_user_id,
                wallet_id=wallet.id,
                app_id=app_id,
                entry_type=entry_type,
                amount_micros=int(amount_micros),
                balance_after_micros=after_effective,
                reference_type=reference_type,
                reference_id=reference_id,
                description=description,
            )
        )
        return ctx

    app_wallet = ctx.app_wallet
    assert app_wallet is not None
    app_wallet.balance_micros = int(app_wallet.balance_micros) + int(amount_micros)
    app_wallet.updated_at = now
    db_session.add(
        CreditLedgerModel(
            app_id=app_id,
            wallet_id=app_wallet.id,
            entry_type=entry_type,
            amount_micros=int(amount_micros),
            balance_after_micros=int(app_wallet.balance_micros),
            reference_type=reference_type,
            reference_id=reference_id,
            description=description,
        )
    )
    return ctx
