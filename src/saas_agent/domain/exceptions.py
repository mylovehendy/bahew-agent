"""Domain exceptions for clean HTTP/protocol translation without leaking internals."""

from __future__ import annotations


class DomainError(Exception):
    """Base domain error."""

    def __init__(self, message: str, code: str = "DOMAIN_ERROR") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class AuthenticationError(DomainError):
    def __init__(self, message: str = "Authentication required") -> None:
        super().__init__(message, code="UNAUTHENTICATED")


class PermissionDeniedError(DomainError):
    def __init__(
        self,
        message: str = "Permission denied for app resource",
        *,
        code: str = "PERMISSION_DENIED",
    ) -> None:
        super().__init__(message, code=code)


class ResourceNotFoundError(DomainError):
    def __init__(self, resource: str, resource_id: str) -> None:
        super().__init__(f"{resource} '{resource_id}' not found", code="NOT_FOUND")


class ConflictError(DomainError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="CONFLICT")


class QuotaExceededError(DomainError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="QUOTA_EXCEEDED")


class PaymentRequiredError(DomainError):
    def __init__(self, message: str, *, code: str = "PAYMENT_REQUIRED") -> None:
        super().__init__(message, code=code)


class InvalidStateTransitionError(DomainError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="INVALID_STATE_TRANSITION")


class UpstreamServiceError(DomainError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "UPSTREAM_SERVICE_ERROR",
        status_code: int = 502,
    ) -> None:
        super().__init__(message, code=code)
        self.status_code = status_code
