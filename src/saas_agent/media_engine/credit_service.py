"""Dual-tier credit wallet service (End-User `user_credit_wallets` + App anti-free-riding guard)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional
import uuid

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from saas_agent.billing.wallet_service import (
    ResolvedWalletContext,
    deduct_usage_micros,
    refund_usage_micros,
    resolve_billing_wallet,
)
from saas_agent.config import Settings
from saas_agent.domain.exceptions import (
    ConflictError,
    DomainError,
    PaymentRequiredError,
    ResourceNotFoundError,
)
from saas_agent.domain.models import (
    AppModel,
    UserCreditLedgerModel,
    UserCreditWalletModel,
    UserModel,
    utcnow,
)


@dataclass(frozen=True)
class CreditReservation:
    """Result of an atomic credit reservation before dispatching media generation."""

    credit_scope: str  # "user" | "app"
    reserved_credits: int
    reserved_app_micros: int
    user_balance_after: Optional[int] = None


class UserCreditService:
    """Manages per-user credit wallets, signup bonuses, idempotent top-ups, and atomic media charges."""

    async def _resolve_app_credit_policy(
        self,
        db_session: AsyncSession,
        *,
        app_id: uuid.UUID,
        settings: Settings,
    ) -> tuple[str, int, bool]:
        app = await db_session.scalar(select(AppModel).where(AppModel.id == app_id))
        if app is None:
            raise ResourceNotFoundError("App", str(app_id))
        app_settings = dict(app.settings or {})
        raw_scope = str(app_settings.get("credit_deduction_scope") or "user").strip().lower()
        scope = raw_scope if raw_scope in ("user", "app") else "user"
        raw_bonus = app_settings.get("default_user_signup_credits")
        signup_bonus = (
            max(0, int(raw_bonus))
            if raw_bonus is not None
            else max(0, int(settings.default_user_signup_credits))
        )
        return scope, signup_bonus, False

    async def get_or_create_wallet(
        self,
        db_session: AsyncSession,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        settings: Settings,
        for_update: bool = False,
        grant_signup_bonus: bool = True,
    ) -> UserCreditWalletModel:
        stmt = select(UserCreditWalletModel).where(
            UserCreditWalletModel.app_id == app_id,
            UserCreditWalletModel.user_id == user_id,
        )
        if for_update:
            stmt = stmt.with_for_update()
        wallet = await db_session.scalar(stmt)
        if wallet is not None:
            return wallet

        user = await db_session.scalar(
            select(UserModel).where(UserModel.id == user_id, UserModel.app_id == app_id)
        )
        if user is None:
            raise ResourceNotFoundError("User", str(user_id))

        _, signup_bonus, _ = await self._resolve_app_credit_policy(
            db_session, app_id=app_id, settings=settings
        )
        initial_credits = signup_bonus if grant_signup_bonus and signup_bonus > 0 else 0
        wallet = UserCreditWalletModel(
            app_id=app_id,
            user_id=user_id,
            balance_credits=initial_credits,
            enforce_balance=True,
        )
        db_session.add(wallet)
        await db_session.flush()

        if initial_credits > 0:
            db_session.add(
                UserCreditLedgerModel(
                    app_id=app_id,
                    wallet_id=wallet.id,
                    user_id=user_id,
                    entry_type="signup_bonus",
                    amount_credits=initial_credits,
                    balance_after_credits=initial_credits,
                    reference_type="signup",
                    reference_id=str(user_id),
                    description=f"Initial signup bonus ({initial_credits} credits)",
                )
            )
            await db_session.flush()
        return wallet

    async def topup_user_credits(
        self,
        db_session: AsyncSession,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        amount_credits: int,
        settings: Settings,
        idempotency_key: Optional[str] = None,
        description: Optional[str] = None,
        reference_id: Optional[str] = None,
        deduct_from_app_wallet: Optional[bool] = None,
    ) -> tuple[UserCreditWalletModel, UserCreditLedgerModel]:
        if amount_credits <= 0:
            raise DomainError("Top-up amount_credits must be positive")

        cleaned_idem = idempotency_key.strip() if idempotency_key else None
        if cleaned_idem:
            existing_entry = await db_session.scalar(
                select(UserCreditLedgerModel).where(
                    UserCreditLedgerModel.app_id == app_id,
                    UserCreditLedgerModel.user_id == user_id,
                    UserCreditLedgerModel.idempotency_key == cleaned_idem,
                )
            )
            if existing_entry is not None:
                if int(existing_entry.amount_credits) != int(amount_credits):
                    raise ConflictError(
                        f"Idempotency-Key '{cleaned_idem}' already used with a different amount"
                    )
                wallet = await self.get_or_create_wallet(
                    db_session,
                    app_id=app_id,
                    user_id=user_id,
                    settings=settings,
                    for_update=False,
                    grant_signup_bonus=False,
                )
                return wallet, existing_entry

        if deduct_from_app_wallet is True:
            raise DomainError(
                "deduct_from_app_wallet is disabled to prevent double charging; "
                "App credit wallet is settled automatically upon actual platform media consumption"
            )

        wallet = await self.get_or_create_wallet(
            db_session,
            app_id=app_id,
            user_id=user_id,
            settings=settings,
            for_update=True,
        )

        wallet.balance_credits = int(wallet.balance_credits) + int(amount_credits)
        wallet.updated_at = utcnow()
        ledger = UserCreditLedgerModel(
            app_id=app_id,
            wallet_id=wallet.id,
            user_id=user_id,
            entry_type="topup",
            amount_credits=int(amount_credits),
            balance_after_credits=wallet.balance_credits,
            reference_type="manual",
            reference_id=reference_id or str(user_id),
            idempotency_key=cleaned_idem,
            description=description or f"Credit top-up (+{amount_credits})",
        )
        db_session.add(ledger)
        await db_session.flush()
        return wallet, ledger

    async def reserve_media_credits(
        self,
        db_session: AsyncSession,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        credits_required: int,
        reference_type: str,
        reference_id: str,
        model_key: str,
        gateway_provider: str,
        specs_json: dict[str, Any],
        used_byok: bool,
        settings: Settings,
        description: Optional[str] = None,
    ) -> CreditReservation:
        if credits_required <= 0:
            raise DomainError("credits_required must be positive")

        scope, _, _ = await self._resolve_app_credit_policy(
            db_session, app_id=app_id, settings=settings
        )
        rate = max(1, int(settings.credit_usd_micros_rate))
        needed_micros = int(credits_required) * rate

        user_balance_after: Optional[int] = None
        if scope == "user":
            user_wallet = await self.get_or_create_wallet(
                db_session,
                app_id=app_id,
                user_id=user_id,
                settings=settings,
                for_update=True,
            )
            if user_wallet.enforce_balance and user_wallet.balance_credits < credits_required:
                raise PaymentRequiredError(
                    f"Insufficient user credits: need {credits_required}, available {user_wallet.balance_credits}",
                    code="USER_CREDITS_INSUFFICIENT",
                )
            user_wallet.balance_credits = (
                max(0, user_wallet.balance_credits - credits_required)
                if user_wallet.enforce_balance
                else user_wallet.balance_credits - credits_required
            )
            user_wallet.updated_at = utcnow()
            user_balance_after = int(user_wallet.balance_credits)
            db_session.add(
                UserCreditLedgerModel(
                    app_id=app_id,
                    wallet_id=user_wallet.id,
                    user_id=user_id,
                    entry_type="reserve",
                    amount_credits=-int(credits_required),
                    balance_after_credits=user_balance_after,
                    reference_type=reference_type,
                    reference_id=reference_id,
                    model_key=model_key,
                    gateway_provider=gateway_provider,
                    specs_json=dict(specs_json or {}),
                    description=description or f"Reserve {credits_required} credits for {model_key}",
                )
            )

        reserved_app_micros = 0
        if not used_byok:
            require_verified_billing = bool(
                settings.billing_require_verified_payment
                or (settings.is_production and settings.stripe_webhook_secret)
            )
            wallet_ctx: ResolvedWalletContext = await resolve_billing_wallet(
                db_session, app_id=app_id, for_update=True
            )
            if wallet_ctx.is_trial_restricted and settings.developer_trial_block_platform_media:
                raise PaymentRequiredError(
                    "Platform-hosted image/video generation is disabled on unpaid trial accounts. "
                    "Configure your own BYOK media gateway or top up your developer wallet to unlock media generation.",
                    code="TRIAL_MEDIA_RESTRICTED",
                )
            if wallet_ctx.app is not None:
                raw_budget = (wallet_ctx.app.settings or {}).get("monthly_budget_micros")
                if raw_budget is not None and int(raw_budget) > 0:
                    from saas_agent.billing.wallet_service import get_app_monthly_spent_micros

                    spent = await get_app_monthly_spent_micros(
                        db_session, app_id=app_id, scope=wallet_ctx.scope
                    )
                    if spent + needed_micros > int(raw_budget):
                        raise PaymentRequiredError(
                            f"App monthly budget ({int(raw_budget)} micros) would be exceeded "
                            f"(spent={spent}, needed={needed_micros}). Increase monthly_budget_micros "
                            f"or use BYOK media gateway credentials.",
                            code="APP_BUDGET_EXCEEDED",
                        )
            if wallet_ctx.exists:
                reserved_app_micros, _ = await deduct_usage_micros(
                    db_session,
                    app_id=app_id,
                    amount_micros=needed_micros,
                    reference_type=reference_type,
                    reference_id=reference_id,
                    description=f"Media compute reserve ({model_key}, {credits_required} credits)",
                    enforce_sufficient=True,
                )
            elif scope == "app" or require_verified_billing:
                raise PaymentRequiredError(
                    "App credit wallet not initialized or insufficient balance",
                    code="APP_WALLET_EXHAUSTED",
                )

        await db_session.flush()
        return CreditReservation(
            credit_scope=scope,
            reserved_credits=int(credits_required) if scope == "user" else 0,
            reserved_app_micros=reserved_app_micros,
            user_balance_after=user_balance_after,
        )

    async def commit_reservation(
        self,
        db_session: AsyncSession,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        credit_scope: str,
        reserved_credits: int,
        reference_type: str,
        reference_id: str,
        model_key: str,
        gateway_provider: str,
        specs_json: dict[str, Any],
        description: Optional[str] = None,
    ) -> None:
        if credit_scope != "user" or reserved_credits <= 0:
            return
        wallet = await db_session.scalar(
            select(UserCreditWalletModel)
            .where(
                UserCreditWalletModel.app_id == app_id,
                UserCreditWalletModel.user_id == user_id,
            )
            .with_for_update()
        )
        if wallet is None:
            return
        db_session.add(
            UserCreditLedgerModel(
                app_id=app_id,
                wallet_id=wallet.id,
                user_id=user_id,
                entry_type="commit",
                amount_credits=0,
                balance_after_credits=wallet.balance_credits,
                reference_type=reference_type,
                reference_id=reference_id,
                model_key=model_key,
                gateway_provider=gateway_provider,
                specs_json=dict(specs_json or {}),
                description=description or f"Settled {reserved_credits} credits for {model_key}",
            )
        )
        await db_session.flush()

    async def refund_reservation(
        self,
        db_session: AsyncSession,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        credit_scope: str,
        reserved_credits: int,
        reserved_app_micros: int,
        reference_type: str,
        reference_id: str,
        model_key: str,
        gateway_provider: str,
        specs_json: dict[str, Any],
        reason: str,
    ) -> None:
        if credit_scope == "user" and reserved_credits > 0:
            wallet = await db_session.scalar(
                select(UserCreditWalletModel)
                .where(
                    UserCreditWalletModel.app_id == app_id,
                    UserCreditWalletModel.user_id == user_id,
                )
                .with_for_update()
            )
            if wallet is not None:
                wallet.balance_credits = int(wallet.balance_credits) + int(reserved_credits)
                wallet.updated_at = utcnow()
                db_session.add(
                    UserCreditLedgerModel(
                        app_id=app_id,
                        wallet_id=wallet.id,
                        user_id=user_id,
                        entry_type="refund",
                        amount_credits=int(reserved_credits),
                        balance_after_credits=wallet.balance_credits,
                        reference_type=reference_type,
                        reference_id=reference_id,
                        model_key=model_key,
                        gateway_provider=gateway_provider,
                        specs_json=dict(specs_json or {}),
                        description=reason,
                    )
                )

        if reserved_app_micros > 0:
            await refund_usage_micros(
                db_session,
                app_id=app_id,
                amount_micros=int(reserved_app_micros),
                reference_type=reference_type,
                reference_id=reference_id,
                description=f"Media compute refund: {reason}",
            )
        await db_session.flush()

    async def list_ledger(
        self,
        db_session: AsyncSession,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        limit: int = 50,
    ) -> list[UserCreditLedgerModel]:
        rows = (
            await db_session.scalars(
                select(UserCreditLedgerModel)
                .where(
                    UserCreditLedgerModel.app_id == app_id,
                    UserCreditLedgerModel.user_id == user_id,
                )
                .order_by(desc(UserCreditLedgerModel.created_at))
                .limit(limit)
            )
        ).all()
        return list(rows)
