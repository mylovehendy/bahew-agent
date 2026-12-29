"""Billing wallet resolution, trial guardrails, and developer registration anti-abuse."""

from saas_agent.billing.registration_guard import (
    DISPOSABLE_EMAIL_DOMAINS,
    canonicalize_email,
    validate_registration_email,
    verify_turnstile_token,
)
from saas_agent.billing.wallet_service import (
    ResolvedWalletContext,
    check_wallet_and_budget_for_run,
    credit_wallet_topup,
    deduct_usage_micros,
    ensure_developer_wallet_on_signup,
    get_app_monthly_spent_micros,
    get_or_create_developer_wallet,
    is_model_allowed_for_trial,
    refund_usage_micros,
    resolve_billing_wallet,
)

__all__ = [
    "DISPOSABLE_EMAIL_DOMAINS",
    "ResolvedWalletContext",
    "canonicalize_email",
    "check_wallet_and_budget_for_run",
    "credit_wallet_topup",
    "deduct_usage_micros",
    "ensure_developer_wallet_on_signup",
    "get_app_monthly_spent_micros",
    "get_or_create_developer_wallet",
    "is_model_allowed_for_trial",
    "refund_usage_micros",
    "resolve_billing_wallet",
    "validate_registration_email",
    "verify_turnstile_token",
]
