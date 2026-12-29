"""Unified async payment order creation, webhook handling, idempotent settlement, and status sync."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
import logging
import math
from typing import Any, Awaitable, Callable, Mapping, Optional
import uuid

import httpx
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from saas_agent.billing.alipay_client import (
    ALIPAY_PROVIDER,
    ALIPAY_SIGN_TYPE,
    AsyncAlipayClient,
    PaymentConfigurationError,
    PaymentProviderError,
    alipay_amount_to_fen,
    alipay_configuration_status,
    alipay_payload_summary,
    build_alipay_urls,
    cny_fen_to_yuan_text,
    load_alipay_config,
    usd_cents_to_cny_fen,
)
from saas_agent.billing.wechat_pay_client import (
    WECHAT_PAY_PROVIDER,
    AsyncWeChatPayClient,
    build_wechat_pay_urls,
    load_wechat_pay_config,
    wechat_pay_amount_to_fen,
    wechat_pay_configuration_status,
    wechat_pay_payload_summary,
)
from saas_agent.config import Settings
from saas_agent.domain.exceptions import (
    DomainError,
    ResourceNotFoundError,
    UpstreamServiceError,
)
from saas_agent.domain.models import (
    PaymentEventModel,
    PaymentOrderModel,
    PlanModel,
    utcnow,
)
from saas_agent.infra.database import DatabaseManager

logger = logging.getLogger(__name__)

ALIPAY_SUCCESS_STATUSES = frozenset({"TRADE_SUCCESS", "TRADE_FINISHED"})
ALIPAY_CLOSED_STATUSES = frozenset({"TRADE_CLOSED"})
WECHAT_SUCCESS_STATUSES = frozenset({"SUCCESS"})
WECHAT_CLOSED_STATUSES = frozenset({"CLOSED", "REVOKED"})
TERMINAL_ORDER_STATUSES = frozenset({"paid", "closed", "failed"})


def _new_order_no() -> str:
    ts = utcnow().strftime("%Y%m%d%H%M%S")
    return f"ORD{ts}{uuid.uuid4().hex[:10].upper()}"


def get_payment_providers_status(settings: Settings) -> dict[str, Any]:
    """Return live configuration status for Alipay, WeChat Pay v3, and Stripe."""
    alipay_st = alipay_configuration_status(settings)
    wechat_st = wechat_pay_configuration_status(settings)
    stripe_ready = bool(settings.stripe_secret_key and settings.stripe_webhook_secret)
    stripe_st = {
        "provider": "stripe",
        "enabled": bool(settings.stripe_secret_key),
        "config_ready": stripe_ready,
        "missing": [
            k
            for k, v in (
                ("stripe_secret_key", settings.stripe_secret_key),
                ("stripe_webhook_secret", settings.stripe_webhook_secret),
            )
            if not v
        ],
        "invalid": [],
        "warnings": [],
        "allow_cn_wallets": bool(settings.stripe_allow_cn_wallets),
    }
    return {
        "providers": [alipay_st, wechat_st, stripe_st],
        "alipay_ready": bool(alipay_st["config_ready"]),
        "wechat_pay_ready": bool(wechat_st["config_ready"]),
        "stripe_ready": stripe_ready,
        "any_provider_ready": bool(
            alipay_st["config_ready"] or wechat_st["config_ready"] or stripe_ready
        ),
        "usd_cny_rate": float(settings.billing_usd_cny_rate or 7.2),
        "order_expire_minutes": max(1, int(settings.billing_order_expire_minutes or 30)),
    }


def _record_event(
    db_session: AsyncSession,
    *,
    provider: str,
    event_type: str,
    status: str,
    app_id: Optional[uuid.UUID] = None,
    order_id: Optional[uuid.UUID] = None,
    order_no: Optional[str] = None,
    signature_valid: Optional[bool] = None,
    provider_trade_no: Optional[str] = None,
    payload_summary: Optional[dict[str, Any]] = None,
    error_code: Optional[str] = None,
    error_message: Optional[str] = None,
) -> PaymentEventModel:
    evt = PaymentEventModel(
        app_id=app_id,
        order_id=order_id,
        order_no=order_no,
        provider=provider,
        event_type=event_type,
        status=status,
        signature_valid=signature_valid,
        provider_trade_no=provider_trade_no,
        payload_summary=dict(payload_summary or {}),
        error_code=error_code,
        error_message=error_message[:500] if error_message else None,
    )
    db_session.add(evt)
    return evt


async def create_payment_order(
    db_manager: DatabaseManager,
    settings: Settings,
    *,
    app_id: uuid.UUID,
    platform_user_id: Optional[uuid.UUID],
    provider: str,
    kind: str,
    plan_slug: Optional[str],
    amount_micros: Optional[int],
    amount_cents: Optional[int],
    channel: str,
    enforce_balance: bool,
    success_url: Optional[str] = None,
    cancel_url: Optional[str] = None,
    ensure_plans_fn: Callable[[AsyncSession], Awaitable[Any]],
) -> PaymentOrderModel:
    """Create a unified payment order and initialize provider checkout URL / QR code."""
    clean_provider = (provider or "").strip().lower()
    if clean_provider not in ("alipay", "wechat_pay", "stripe"):
        raise DomainError(f"Unsupported payment provider: '{provider}'")

    clean_kind = (kind or "").strip().lower()
    if clean_kind not in ("subscription", "topup"):
        raise DomainError(f"Unsupported order kind: '{kind}'")

    clean_channel = (channel or "pc").strip().lower()
    if clean_channel not in ("pc", "mobile", "qr"):
        clean_channel = "pc"

    # Resolve pricing & metadata
    resolved_plan_slug: Optional[str] = None
    resolved_amount_micros = 0
    resolved_usd_cents = 0
    subject = "Bahew Agent Credits"
    async with db_manager.session(app_id=app_id) as db_session:
        if clean_kind == "subscription":
            if not plan_slug:
                raise DomainError("plan_slug is required when kind='subscription'")
            await ensure_plans_fn(db_session)
            plan = await db_session.scalar(
                select(PlanModel).where(
                    PlanModel.slug == plan_slug.lower().strip(),
                    PlanModel.is_active.is_(True),
                )
            )
            if plan is None:
                raise ResourceNotFoundError("Plan", plan_slug)
            if int(plan.price_cents_monthly or 0) <= 0:
                raise DomainError("Free plans do not require payment checkout")
            resolved_plan_slug = plan.slug
            resolved_usd_cents = int(plan.price_cents_monthly)
            subject = f"Bahew Agent {plan.name}"
        else:
            if not amount_micros or int(amount_micros) <= 0:
                raise DomainError("amount_micros must be positive when kind='topup'")
            resolved_amount_micros = int(amount_micros)
            resolved_usd_cents = (
                int(amount_cents)
                if amount_cents is not None and int(amount_cents) >= 50
                else max(50, math.ceil(resolved_amount_micros / 10_000))
            )
            usd_val = resolved_usd_cents / 100
            subject = f"Bahew Agent Wallet Top-up (${usd_val:.2f})"

    fx_rate = float(settings.billing_usd_cny_rate or 7.2)
    expire_minutes = max(1, int(settings.billing_order_expire_minutes or 30))
    currency = "CNY" if clean_provider in ("alipay", "wechat_pay") else "USD"
    pay_cny_fen = (
        usd_cents_to_cny_fen(resolved_usd_cents, fx_rate) if currency == "CNY" else 0
    )

    # Validate provider configuration BEFORE persisting order
    try:
        if clean_provider == ALIPAY_PROVIDER:
            ali_cfg = load_alipay_config(settings)
            ali_client = AsyncAlipayClient(ali_cfg)
            expire_minutes = ali_cfg.order_expire_minutes
        elif clean_provider == WECHAT_PAY_PROVIDER:
            wx_cfg = load_wechat_pay_config(settings)
            wx_client = AsyncWeChatPayClient(wx_cfg)
            expire_minutes = wx_cfg.order_expire_minutes
        else:
            if not settings.stripe_secret_key:
                raise PaymentConfigurationError("Stripe secret key is not configured")
    except PaymentConfigurationError as exc:
        raise DomainError(str(exc), code="PAYMENT_NOT_CONFIGURED") from exc

    now = utcnow()
    order_no = _new_order_no()
    metadata: dict[str, Any] = {
        "app_id": str(app_id),
        "kind": clean_kind,
        "enforce_balance": bool(enforce_balance),
    }
    if resolved_plan_slug:
        metadata["plan_slug"] = resolved_plan_slug
    if resolved_amount_micros > 0:
        metadata["amount_micros"] = str(resolved_amount_micros)

    async with db_manager.session(app_id=app_id) as db_session:
        order = PaymentOrderModel(
            order_no=order_no,
            app_id=app_id,
            platform_user_id=platform_user_id,
            provider=clean_provider,
            kind=clean_kind,
            plan_slug=resolved_plan_slug,
            amount_micros=resolved_amount_micros,
            display_amount_usd_cents=resolved_usd_cents,
            pay_amount_cny_fen=pay_cny_fen,
            exchange_rate=Decimal(str(fx_rate)).quantize(
                Decimal("0.000001"), rounding=ROUND_HALF_UP
            ),
            currency=currency,
            status="pending",
            channel=clean_channel,
            enforce_balance=bool(enforce_balance),
            metadata_json=metadata,
            provider_payload_summary={"subject": subject, "channel": clean_channel},
            expires_at=now + timedelta(minutes=expire_minutes),
        )
        db_session.add(order)
        await db_session.flush()
        _record_event(
            db_session,
            provider=clean_provider,
            event_type="create",
            status="pending",
            app_id=app_id,
            order_id=order.id,
            order_no=order_no,
            payload_summary={"kind": clean_kind, "usd_cents": resolved_usd_cents, "cny_fen": pay_cny_fen},
        )
        order_id = order.id

    checkout_url: Optional[str] = None
    qr_code_url: Optional[str] = None
    create_summary: dict[str, Any] = {}
    provider_trade_no: Optional[str] = None

    try:
        if clean_provider == ALIPAY_PROVIDER:
            urls = build_alipay_urls(ali_cfg)
            total_yuan = cny_fen_to_yuan_text(pay_cny_fen)
            if clean_channel == "qr":
                res = await ali_client.precreate(
                    order_no=order_no,
                    subject=subject,
                    total_amount_yuan=total_yuan,
                    expire_minutes=expire_minutes,
                    notify_url=urls["notify_url"],
                )
                qr_code_url = str(res.get("qr_code") or "").strip() or None
                create_summary = alipay_payload_summary(res)
            else:
                checkout_url = ali_client.page_pay_url(
                    order_no=order_no,
                    subject=subject,
                    total_amount_yuan=total_yuan,
                    expire_minutes=expire_minutes,
                    notify_url=urls["notify_url"],
                    return_url=success_url or urls["return_url"],
                )
                create_summary = {"mode": "page_pay", "total_amount": total_yuan}
        elif clean_provider == WECHAT_PAY_PROVIDER:
            urls = build_wechat_pay_urls(wx_cfg)
            res = await wx_client.native(
                order_no=order_no,
                description=subject,
                total_amount_fen=pay_cny_fen,
                expire_minutes=expire_minutes,
                notify_url=urls["notify_url"],
            )
            qr_code_url = str(res.get("code_url") or "").strip() or None
            if not qr_code_url:
                raise PaymentProviderError("WeChat Pay did not return code_url")
            create_summary = wechat_pay_payload_summary(res)
        else:
            base_url = settings.billing_checkout_base_url.rstrip("/")
            ok_url = success_url or f"{base_url}/admin/billing?billing=success"
            bad_url = cancel_url or f"{base_url}/admin/billing?billing=cancelled"
            form_data: dict[str, str] = {
                "mode": "payment",
                "success_url": ok_url,
                "cancel_url": bad_url,
                "line_items[0][price_data][currency]": "usd",
                "line_items[0][price_data][product_data][name]": subject,
                "line_items[0][price_data][unit_amount]": str(resolved_usd_cents),
                "line_items[0][quantity]": "1",
                "metadata[app_id]": str(app_id),
                "metadata[kind]": clean_kind,
                "metadata[order_no]": order_no,
                "metadata[enforce_balance]": "true" if enforce_balance else "false",
            }
            if resolved_plan_slug:
                form_data["metadata[plan_slug]"] = resolved_plan_slug
            if resolved_amount_micros > 0:
                form_data["metadata[amount_micros]"] = str(resolved_amount_micros)
            if settings.stripe_allow_cn_wallets:
                form_data["payment_method_types[0]"] = "card"
                form_data["payment_method_types[1]"] = "alipay"
                form_data["payment_method_types[2]"] = "wechat_pay"
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(
                    "https://api.stripe.com/v1/checkout/sessions",
                    data=form_data,
                    headers={"Authorization": f"Bearer {settings.stripe_secret_key}"},
                )
                if resp.status_code >= 400:
                    raise PaymentProviderError(
                        f"Stripe checkout session failed ({resp.status_code})"
                    )
                stripe_data = resp.json()
            provider_trade_no = str(stripe_data.get("id") or "") or None
            checkout_url = str(stripe_data.get("url") or "") or None
            create_summary = {"session_id": provider_trade_no}
    except (PaymentConfigurationError, PaymentProviderError) as exc:
        async with db_manager.session(app_id=app_id) as db_session:
            row = await db_session.get(PaymentOrderModel, order_id)
            if row is not None:
                row.status = "failed"
                row.updated_at = utcnow()
            _record_event(
                db_session,
                provider=clean_provider,
                event_type="create",
                status="failed",
                app_id=app_id,
                order_id=order_id,
                order_no=order_no,
                error_code=f"{clean_provider}_create_failed",
                error_message=str(exc),
            )
        raise UpstreamServiceError(
            f"Failed to create {clean_provider} payment order: {exc}",
            code=f"{clean_provider.upper()}_CREATE_FAILED",
        ) from exc

    async with db_manager.session(app_id=app_id) as db_session:
        row = await db_session.get(PaymentOrderModel, order_id)
        assert row is not None
        row.checkout_url = checkout_url
        row.qr_code_url = qr_code_url
        if provider_trade_no:
            row.provider_trade_no = provider_trade_no
        row.status = "paying"
        row.provider_payload_summary = {**dict(row.provider_payload_summary or {}), "create": create_summary}
        row.updated_at = utcnow()
        _record_event(
            db_session,
            provider=clean_provider,
            event_type="create",
            status="success",
            app_id=app_id,
            order_id=order_id,
            order_no=order_no,
            provider_trade_no=provider_trade_no,
            payload_summary={"has_checkout_url": bool(checkout_url), "has_qr_code": bool(qr_code_url)},
        )
        await db_session.flush()
        return row


async def _settle_order_in_tx(
    db_session: AsyncSession,
    *,
    order: PaymentOrderModel,
    provider_trade_no: Optional[str],
    paid_amount_cny_fen: Optional[int],
    payload_summary: dict[str, Any],
    event_type: str,
    apply_subscription_fn: Callable[..., Awaitable[Any]],
    credit_topup_fn: Callable[..., Awaitable[Any]],
    ensure_plans_fn: Callable[[AsyncSession], Awaitable[Any]],
) -> dict[str, Any]:
    """Atomically settle a locked `PaymentOrderModel` idempotently inside the active DB transaction."""
    if order.status == "paid":
        return {"accepted": False, "reason": "already_paid"}
    if order.status == "closed":
        return {"accepted": False, "reason": "already_closed"}

    if (
        order.currency == "CNY"
        and paid_amount_cny_fen is not None
        and int(paid_amount_cny_fen) != int(order.pay_amount_cny_fen)
    ):
        _record_event(
            db_session,
            provider=order.provider,
            event_type=event_type,
            status="failed",
            app_id=order.app_id,
            order_id=order.id,
            order_no=order.order_no,
            provider_trade_no=provider_trade_no,
            payload_summary=payload_summary,
            error_code="amount_mismatch",
            error_message=(
                f"Expected {order.pay_amount_cny_fen} fen, got {paid_amount_cny_fen} fen"
            ),
        )
        raise PaymentProviderError("Payment amount mismatch")

    now = utcnow()
    order.status = "paid"
    order.paid_at = now
    order.updated_at = now
    if provider_trade_no:
        order.provider_trade_no = provider_trade_no
    order.provider_payload_summary = {
        **dict(order.provider_payload_summary or {}),
        "settle": payload_summary,
    }

    ref_type = f"{order.provider}_order"
    if order.kind == "subscription":
        await ensure_plans_fn(db_session)
        plan = await db_session.scalar(
            select(PlanModel).where(
                PlanModel.slug == (order.plan_slug or "").lower().strip(),
                PlanModel.is_active.is_(True),
            )
        )
        if plan is None:
            raise PaymentProviderError(f"Plan '{order.plan_slug}' not found for settlement")
        await apply_subscription_fn(
            db_session,
            app_id=order.app_id,
            plan=plan,
            enforce_balance=order.enforce_balance,
            reference_type=ref_type,
            reference_id=order.order_no,
            description_prefix=f"{order.provider} subscription grant",
            grant_credits=True,
            mark_paid=True,
        )
    else:
        await credit_topup_fn(
            db_session,
            app_id=order.app_id,
            amount_micros=int(order.amount_micros),
            reference_type=ref_type,
            reference_id=order.order_no,
            description=f"{order.provider} wallet top-up ({order.order_no})",
            mark_paid=True,
        )

    _record_event(
        db_session,
        provider=order.provider,
        event_type=event_type,
        status="success",
        app_id=order.app_id,
        order_id=order.id,
        order_no=order.order_no,
        signature_valid=True,
        provider_trade_no=provider_trade_no,
        payload_summary=payload_summary,
    )
    await db_session.flush()
    return {"accepted": True, "order_no": order.order_no}


async def handle_alipay_notification(
    db_manager: DatabaseManager,
    settings: Settings,
    payload: Mapping[str, str],
    *,
    apply_subscription_fn: Callable[..., Awaitable[Any]],
    credit_topup_fn: Callable[..., Awaitable[Any]],
    ensure_plans_fn: Callable[[AsyncSession], Awaitable[Any]],
) -> bool:
    """Verify and process an Alipay async form webhook notification."""
    order_no = str(payload.get("out_trade_no") or "").strip()
    trade_no = str(payload.get("trade_no") or "").strip() or None
    summary = alipay_payload_summary(payload)
    config = load_alipay_config(settings)

    try:
        client = AsyncAlipayClient(config)
    except PaymentConfigurationError as exc:
        async with db_manager.session(system=True) as db_session:
            _record_event(
                db_session,
                provider=ALIPAY_PROVIDER,
                event_type="notify",
                status="failed",
                order_no=order_no or None,
                signature_valid=False,
                provider_trade_no=trade_no,
                payload_summary=summary,
                error_code="alipay_config_invalid",
                error_message=str(exc),
            )
        return False

    sign_type = str(payload.get("sign_type") or "").strip().upper()
    if sign_type and sign_type != ALIPAY_SIGN_TYPE:
        async with db_manager.session(system=True) as db_session:
            _record_event(
                db_session,
                provider=ALIPAY_PROVIDER,
                event_type="notify",
                status="failed",
                order_no=order_no or None,
                signature_valid=False,
                provider_trade_no=trade_no,
                payload_summary=summary,
                error_code="invalid_sign_type",
                error_message="Unsupported Alipay sign_type",
            )
        return False

    if not client.verify_notification(payload):
        async with db_manager.session(system=True) as db_session:
            _record_event(
                db_session,
                provider=ALIPAY_PROVIDER,
                event_type="notify",
                status="failed",
                order_no=order_no or None,
                signature_valid=False,
                provider_trade_no=trade_no,
                payload_summary=summary,
                error_code="invalid_signature",
                error_message="Invalid Alipay RSA2 signature",
            )
        return False

    if str(payload.get("app_id") or "") != config.app_id:
        async with db_manager.session(system=True) as db_session:
            _record_event(
                db_session,
                provider=ALIPAY_PROVIDER,
                event_type="notify",
                status="failed",
                order_no=order_no or None,
                signature_valid=True,
                provider_trade_no=trade_no,
                payload_summary=summary,
                error_code="app_id_mismatch",
                error_message="Alipay app_id mismatch",
            )
        return False

    if config.seller_id and str(payload.get("seller_id") or "") != config.seller_id:
        async with db_manager.session(system=True) as db_session:
            _record_event(
                db_session,
                provider=ALIPAY_PROVIDER,
                event_type="notify",
                status="failed",
                order_no=order_no or None,
                signature_valid=True,
                provider_trade_no=trade_no,
                payload_summary=summary,
                error_code="seller_id_mismatch",
                error_message="Alipay seller_id mismatch",
            )
        return False

    if not order_no:
        return False

    trade_status = str(payload.get("trade_status") or "").strip().upper()
    total_fen = alipay_amount_to_fen(payload.get("total_amount"))

    async with db_manager.session(system=True) as db_session:
        order = await db_session.scalar(
            select(PaymentOrderModel)
            .where(PaymentOrderModel.order_no == order_no)
            .with_for_update()
        )
        if order is None or order.provider != ALIPAY_PROVIDER:
            _record_event(
                db_session,
                provider=ALIPAY_PROVIDER,
                event_type="notify",
                status="failed",
                order_no=order_no,
                signature_valid=True,
                provider_trade_no=trade_no,
                payload_summary=summary,
                error_code="order_not_found" if order is None else "provider_mismatch",
                error_message="Alipay order lookup failed",
            )
            return False

        if trade_status in ALIPAY_SUCCESS_STATUSES:
            try:
                await _settle_order_in_tx(
                    db_session,
                    order=order,
                    provider_trade_no=trade_no,
                    paid_amount_cny_fen=total_fen,
                    payload_summary=summary,
                    event_type="notify_settle",
                    apply_subscription_fn=apply_subscription_fn,
                    credit_topup_fn=credit_topup_fn,
                    ensure_plans_fn=ensure_plans_fn,
                )
            except PaymentProviderError:
                return False
            return True

        if trade_status in ALIPAY_CLOSED_STATUSES and order.status not in TERMINAL_ORDER_STATUSES:
            order.status = "closed"
            order.closed_at = utcnow()
            order.updated_at = utcnow()
            _record_event(
                db_session,
                provider=ALIPAY_PROVIDER,
                event_type="close",
                status="success",
                app_id=order.app_id,
                order_id=order.id,
                order_no=order.order_no,
                signature_valid=True,
                provider_trade_no=trade_no,
                payload_summary=summary,
            )
        return True


async def handle_wechat_pay_notification(
    db_manager: DatabaseManager,
    settings: Settings,
    headers: Mapping[str, str],
    raw_body: bytes,
    *,
    apply_subscription_fn: Callable[..., Awaitable[Any]],
    credit_topup_fn: Callable[..., Awaitable[Any]],
    ensure_plans_fn: Callable[[AsyncSession], Awaitable[Any]],
) -> tuple[bool, str]:
    """Verify, decrypt, and process a WeChat Pay v3 JSON webhook notification."""
    import json

    try:
        envelope = json.loads(raw_body.decode("utf-8"))
        if not isinstance(envelope, dict):
            raise ValueError("not an object")
    except Exception:
        async with db_manager.session(system=True) as db_session:
            _record_event(
                db_session,
                provider=WECHAT_PAY_PROVIDER,
                event_type="notify",
                status="failed",
                signature_valid=False,
                payload_summary={"reason": "invalid_json"},
                error_code="invalid_json",
                error_message="WeChat Pay webhook JSON invalid",
            )
        return False, "invalid json"

    config = load_wechat_pay_config(settings)
    try:
        client = AsyncWeChatPayClient(config)
    except PaymentConfigurationError as exc:
        async with db_manager.session(system=True) as db_session:
            _record_event(
                db_session,
                provider=WECHAT_PAY_PROVIDER,
                event_type="notify",
                status="failed",
                signature_valid=False,
                payload_summary=wechat_pay_payload_summary(envelope),
                error_code="wechat_pay_config_invalid",
                error_message=str(exc),
            )
        return False, "provider not configured"

    if not client.verify_notification(headers, raw_body):
        async with db_manager.session(system=True) as db_session:
            _record_event(
                db_session,
                provider=WECHAT_PAY_PROVIDER,
                event_type="notify",
                status="failed",
                signature_valid=False,
                payload_summary=wechat_pay_payload_summary(envelope),
                error_code="invalid_signature",
                error_message="Invalid WeChat Pay v3 signature",
            )
        return False, "invalid signature"

    try:
        decoded = client.decrypt_notification_payload(envelope)
    except PaymentProviderError as exc:
        async with db_manager.session(system=True) as db_session:
            _record_event(
                db_session,
                provider=WECHAT_PAY_PROVIDER,
                event_type="notify",
                status="failed",
                signature_valid=True,
                payload_summary=wechat_pay_payload_summary(envelope),
                error_code="decrypt_failed",
                error_message=str(exc),
            )
        return False, "decryption failed"

    order_no = str(decoded.get("out_trade_no") or "").strip()
    trade_no = str(decoded.get("transaction_id") or "").strip() or None
    summary = wechat_pay_payload_summary(decoded)

    if str(decoded.get("appid") or "") != config.app_id or str(decoded.get("mchid") or "") != config.mch_id:
        async with db_manager.session(system=True) as db_session:
            _record_event(
                db_session,
                provider=WECHAT_PAY_PROVIDER,
                event_type="notify",
                status="failed",
                order_no=order_no or None,
                signature_valid=True,
                provider_trade_no=trade_no,
                payload_summary=summary,
                error_code="merchant_mismatch",
                error_message="WeChat Pay appid/mchid mismatch",
            )
        return False, "merchant mismatch"

    trade_state = str(decoded.get("trade_state") or "").strip().upper()
    total_fen = wechat_pay_amount_to_fen((decoded.get("amount") or {}).get("total"))

    async with db_manager.session(system=True) as db_session:
        order = await db_session.scalar(
            select(PaymentOrderModel)
            .where(PaymentOrderModel.order_no == order_no)
            .with_for_update()
        )
        if order is None or order.provider != WECHAT_PAY_PROVIDER:
            _record_event(
                db_session,
                provider=WECHAT_PAY_PROVIDER,
                event_type="notify",
                status="failed",
                order_no=order_no or None,
                signature_valid=True,
                provider_trade_no=trade_no,
                payload_summary=summary,
                error_code="order_not_found" if order is None else "provider_mismatch",
                error_message="WeChat Pay order lookup failed",
            )
            return False, "order not found"

        if trade_state in WECHAT_SUCCESS_STATUSES:
            try:
                await _settle_order_in_tx(
                    db_session,
                    order=order,
                    provider_trade_no=trade_no,
                    paid_amount_cny_fen=total_fen,
                    payload_summary=summary,
                    event_type="notify_settle",
                    apply_subscription_fn=apply_subscription_fn,
                    credit_topup_fn=credit_topup_fn,
                    ensure_plans_fn=ensure_plans_fn,
                )
            except PaymentProviderError as exc:
                return False, str(exc)
            return True, "ok"

        if trade_state in WECHAT_CLOSED_STATUSES and order.status not in TERMINAL_ORDER_STATUSES:
            order.status = "closed"
            order.closed_at = utcnow()
            order.updated_at = utcnow()
            _record_event(
                db_session,
                provider=WECHAT_PAY_PROVIDER,
                event_type="close",
                status="success",
                app_id=order.app_id,
                order_id=order.id,
                order_no=order.order_no,
                signature_valid=True,
                provider_trade_no=trade_no,
                payload_summary=summary,
            )
        return True, "ok"


async def sync_payment_order_status(
    db_manager: DatabaseManager,
    settings: Settings,
    *,
    app_id: uuid.UUID,
    order_no: str,
    apply_subscription_fn: Callable[..., Awaitable[Any]],
    credit_topup_fn: Callable[..., Awaitable[Any]],
    ensure_plans_fn: Callable[[AsyncSession], Awaitable[Any]],
) -> PaymentOrderModel:
    """Poll upstream Alipay / WeChat Pay for a non-terminal order and settle idempotently if paid."""
    async with db_manager.session(app_id=app_id) as db_session:
        order = await db_session.scalar(
            select(PaymentOrderModel).where(
                PaymentOrderModel.app_id == app_id,
                PaymentOrderModel.order_no == order_no,
            )
        )
        if order is None:
            raise ResourceNotFoundError("PaymentOrder", order_no)
        if order.status in TERMINAL_ORDER_STATUSES or order.provider not in (
            ALIPAY_PROVIDER,
            WECHAT_PAY_PROVIDER,
        ):
            return order
        provider = order.provider

    remote_data: Optional[dict[str, Any]] = None
    try:
        if provider == ALIPAY_PROVIDER:
            remote_data = await AsyncAlipayClient(load_alipay_config(settings)).query(
                order_no=order_no
            )
        else:
            remote_data = await AsyncWeChatPayClient(load_wechat_pay_config(settings)).query(
                order_no=order_no
            )
    except (PaymentConfigurationError, PaymentProviderError) as exc:
        logger.warning("Order sync failed for %s (%s): %s", order_no, provider, exc)
        async with db_manager.session(app_id=app_id) as db_session:
            row = await db_session.scalar(
                select(PaymentOrderModel).where(
                    PaymentOrderModel.app_id == app_id,
                    PaymentOrderModel.order_no == order_no,
                )
            )
            assert row is not None
            return row

    async with db_manager.session(app_id=app_id) as db_session:
        order = await db_session.scalar(
            select(PaymentOrderModel)
            .where(
                PaymentOrderModel.app_id == app_id,
                PaymentOrderModel.order_no == order_no,
            )
            .with_for_update()
        )
        assert order is not None
        if order.status in TERMINAL_ORDER_STATUSES:
            return order

        if provider == ALIPAY_PROVIDER:
            trade_status = str(remote_data.get("trade_status") or "").strip().upper()
            trade_no = str(remote_data.get("trade_no") or "").strip() or None
            total_fen = alipay_amount_to_fen(remote_data.get("total_amount"))
            summary = alipay_payload_summary(remote_data)
            if trade_status in ALIPAY_SUCCESS_STATUSES:
                await _settle_order_in_tx(
                    db_session,
                    order=order,
                    provider_trade_no=trade_no,
                    paid_amount_cny_fen=total_fen,
                    payload_summary=summary,
                    event_type="sync",
                    apply_subscription_fn=apply_subscription_fn,
                    credit_topup_fn=credit_topup_fn,
                    ensure_plans_fn=ensure_plans_fn,
                )
            elif trade_status in ALIPAY_CLOSED_STATUSES:
                order.status = "closed"
                order.closed_at = utcnow()
                order.updated_at = utcnow()
        else:
            trade_state = str(remote_data.get("trade_state") or "").strip().upper()
            trade_no = str(remote_data.get("transaction_id") or "").strip() or None
            total_fen = wechat_pay_amount_to_fen((remote_data.get("amount") or {}).get("total"))
            summary = wechat_pay_payload_summary(remote_data)
            if trade_state in WECHAT_SUCCESS_STATUSES:
                await _settle_order_in_tx(
                    db_session,
                    order=order,
                    provider_trade_no=trade_no,
                    paid_amount_cny_fen=total_fen,
                    payload_summary=summary,
                    event_type="sync",
                    apply_subscription_fn=apply_subscription_fn,
                    credit_topup_fn=credit_topup_fn,
                    ensure_plans_fn=ensure_plans_fn,
                )
            elif trade_state in WECHAT_CLOSED_STATUSES:
                order.status = "closed"
                order.closed_at = utcnow()
                order.updated_at = utcnow()

        await db_session.flush()
        return order


async def list_payment_orders(
    db_manager: DatabaseManager,
    *,
    app_id: uuid.UUID,
    limit: int = 50,
    offset: int = 0,
) -> list[PaymentOrderModel]:
    async with db_manager.session(app_id=app_id) as db_session:
        rows = (
            await db_session.scalars(
                select(PaymentOrderModel)
                .where(PaymentOrderModel.app_id == app_id)
                .order_by(desc(PaymentOrderModel.created_at))
                .limit(limit)
                .offset(offset)
            )
        ).all()
        return list(rows)
