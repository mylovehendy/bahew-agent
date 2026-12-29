"""Semantic error types for the SaaS Agent Python SDK."""

from __future__ import annotations

from enum import Enum
from typing import Optional


class ApiErrorKind(str, Enum):
    UNAUTHENTICATED = "UNAUTHENTICATED"
    PAYMENT_REQUIRED = "PAYMENT_REQUIRED"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    NOT_FOUND = "NOT_FOUND"
    CONFLICT = "CONFLICT"
    QUOTA_EXCEEDED = "QUOTA_EXCEEDED"
    DOMAIN_ERROR = "DOMAIN_ERROR"
    CLIENT_ERROR = "CLIENT_ERROR"
    SERVER_ERROR = "SERVER_ERROR"


APP_BILLING_ERROR_CODES: frozenset[str] = frozenset(
    {
        "APP_WALLET_EXHAUSTED",
        "DEVELOPER_WALLET_EXHAUSTED",
        "APP_BUDGET_EXCEEDED",
        "TRIAL_MODEL_RESTRICTED",
        "TRIAL_MEDIA_RESTRICTED",
    }
)

PAYMENT_REQUIRED_ERROR_CODES: frozenset[str] = frozenset(
    {
        "PAYMENT_REQUIRED",
        "USER_CREDITS_INSUFFICIENT",
        *APP_BILLING_ERROR_CODES,
    }
)

PERMISSION_DENIED_ERROR_CODES: frozenset[str] = frozenset(
    {
        "PERMISSION_DENIED",
        "PLAN_FEATURE_DISABLED",
    }
)

REGISTRATION_DOMAIN_ERROR_CODES: frozenset[str] = frozenset(
    {
        "DISPOSABLE_EMAIL_NOT_ALLOWED",
        "TURNSTILE_REQUIRED",
        "INVALID_EMAIL",
    }
)


def api_error_kind_from_status(status_code: int, code: str) -> ApiErrorKind:
    if status_code == 401 or code == "UNAUTHENTICATED":
        return ApiErrorKind.UNAUTHENTICATED
    if status_code == 402 or code in PAYMENT_REQUIRED_ERROR_CODES:
        return ApiErrorKind.PAYMENT_REQUIRED
    if status_code == 403 or code in PERMISSION_DENIED_ERROR_CODES:
        return ApiErrorKind.PERMISSION_DENIED
    if status_code == 404 or code == "NOT_FOUND":
        return ApiErrorKind.NOT_FOUND
    if status_code == 409 or code in ("CONFLICT", "INVALID_STATE_TRANSITION"):
        return ApiErrorKind.CONFLICT
    if status_code == 429 or code == "QUOTA_EXCEEDED":
        return ApiErrorKind.QUOTA_EXCEEDED
    if status_code == 400 or code == "DOMAIN_ERROR" or code in REGISTRATION_DOMAIN_ERROR_CODES:
        return ApiErrorKind.DOMAIN_ERROR
    if 400 <= status_code <= 499:
        return ApiErrorKind.CLIENT_ERROR
    return ApiErrorKind.SERVER_ERROR


class SaasAgentError(Exception):
    """Base exception for all SDK errors."""


class SaasAgentApiError(SaasAgentError):
    """Raised when the SaaS Agent Server returns a non-2xx HTTP status."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        kind: Optional[ApiErrorKind] = None,
    ) -> None:
        super().__init__(f"[{status_code}] {code}: {message}")
        self.status_code = status_code
        self.code = code
        self.message = message
        self.kind = kind if kind is not None else api_error_kind_from_status(status_code, code)

    @property
    def is_retryable(self) -> bool:
        return self.status_code == 429 or self.status_code >= 500

    @property
    def is_user_credits_insufficient(self) -> bool:
        """True when the end-user's own media credit balance is insufficient."""
        return self.code == "USER_CREDITS_INSUFFICIENT"

    @property
    def is_app_billing_error(self) -> bool:
        """True when rejected by App/Developer wallet balance, trial policy, or monthly budget."""
        return self.code in APP_BILLING_ERROR_CODES

    @property
    def is_plan_feature_disabled(self) -> bool:
        """True when the resolved billing plan explicitly disables a requested feature."""
        return self.code == "PLAN_FEATURE_DISABLED"


class SaasAgentNetworkError(SaasAgentError):
    """Raised on network failures, timeouts, or interrupted streams."""


class SaasAgentProtocolError(SaasAgentError):
    """Raised on malformed JSON, SSE, or binary protocol frames."""
