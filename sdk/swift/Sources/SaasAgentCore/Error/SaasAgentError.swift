import Foundation

/// Semantic classification of HTTP/domain errors returned by the SaaS Agent Server.
public enum ApiErrorKind: String, Sendable, Equatable, Codable {
    case unauthenticated = "UNAUTHENTICATED"
    case paymentRequired = "PAYMENT_REQUIRED"
    case permissionDenied = "PERMISSION_DENIED"
    case notFound = "NOT_FOUND"
    case conflict = "CONFLICT"
    case quotaExceeded = "QUOTA_EXCEEDED"
    case domainError = "DOMAIN_ERROR"
    case clientError = "CLIENT_ERROR"
    case serverError = "SERVER_ERROR"
}

/// Well-known machine-readable error codes for HTTP 402 / billing / trial policy responses.
public enum PaymentErrorCode {
    public static let paymentRequired = "PAYMENT_REQUIRED"
    public static let appWalletExhausted = "APP_WALLET_EXHAUSTED"
    public static let developerWalletExhausted = "DEVELOPER_WALLET_EXHAUSTED"
    public static let appBudgetExceeded = "APP_BUDGET_EXCEEDED"
    public static let trialModelRestricted = "TRIAL_MODEL_RESTRICTED"
    public static let trialMediaRestricted = "TRIAL_MEDIA_RESTRICTED"
    public static let userCreditsInsufficient = "USER_CREDITS_INSUFFICIENT"

    public static let appBillingCodes: Set<String> = [
        appWalletExhausted,
        developerWalletExhausted,
        appBudgetExceeded,
        trialModelRestricted,
        trialMediaRestricted,
    ]

    public static let allPaymentRequiredCodes: Set<String> = appBillingCodes.union([
        paymentRequired,
        userCreditsInsufficient,
    ])
}

/// Well-known machine-readable error codes for HTTP 403 / permission / plan feature gating responses.
public enum PermissionErrorCode {
    public static let permissionDenied = "PERMISSION_DENIED"
    public static let planFeatureDisabled = "PLAN_FEATURE_DISABLED"

    public static let allPermissionDeniedCodes: Set<String> = [
        permissionDenied,
        planFeatureDisabled,
    ]
}

private let registrationDomainErrorCodes: Set<String> = [
    "DISPOSABLE_EMAIL_NOT_ALLOWED",
    "TURNSTILE_REQUIRED",
    "INVALID_EMAIL",
]

public func apiErrorKindFromStatus(statusCode: Int, code: String) -> ApiErrorKind {
    if statusCode == 401 || code == "UNAUTHENTICATED" { return .unauthenticated }
    if statusCode == 402 || PaymentErrorCode.allPaymentRequiredCodes.contains(code) {
        return .paymentRequired
    }
    if statusCode == 403 || PermissionErrorCode.allPermissionDeniedCodes.contains(code) {
        return .permissionDenied
    }
    if statusCode == 404 || code == "NOT_FOUND" { return .notFound }
    if statusCode == 409 || code == "CONFLICT" || code == "INVALID_STATE_TRANSITION" {
        return .conflict
    }
    if statusCode == 429 || code == "QUOTA_EXCEEDED" { return .quotaExceeded }
    if statusCode == 400 || code == "DOMAIN_ERROR" || registrationDomainErrorCodes.contains(code) {
        return .domainError
    }
    if (400...499).contains(statusCode) { return .clientError }
    return .serverError
}

/// Unified error type for all SaaS Agent Swift SDK operations.
public enum SaasAgentError: Error, Sendable, Equatable, LocalizedError {
    case api(statusCode: Int, code: String, message: String, kind: ApiErrorKind)
    case network(String)
    case protocolError(String)
    case cancelled

    public static func apiError(statusCode: Int, code: String, message: String) -> SaasAgentError {
        .api(
            statusCode: statusCode,
            code: code,
            message: message,
            kind: apiErrorKindFromStatus(statusCode: statusCode, code: code)
        )
    }

    public var isRetryable: Bool {
        switch self {
        case .api(let statusCode, _, _, _):
            return statusCode == 429 || statusCode >= 500
        case .network:
            return true
        case .protocolError, .cancelled:
            return false
        }
    }

    /// True when the end-user's own media credit balance is insufficient.
    public var isUserCreditsInsufficient: Bool {
        if case .api(_, let code, _, _) = self {
            return code == PaymentErrorCode.userCreditsInsufficient
        }
        return false
    }

    /// True when rejected by App/Developer wallet balance, trial policy, or monthly budget.
    public var isAppBillingError: Bool {
        if case .api(_, let code, _, _) = self {
            return PaymentErrorCode.appBillingCodes.contains(code)
        }
        return false
    }

    /// True when the resolved billing plan explicitly disables a requested feature.
    public var isPlanFeatureDisabled: Bool {
        if case .api(_, let code, _, _) = self {
            return code == PermissionErrorCode.planFeatureDisabled
        }
        return false
    }

    public var errorDescription: String? {
        switch self {
        case .api(let statusCode, let code, let message, _):
            return "[\(statusCode)] \(code): \(message)"
        case .network(let msg):
            return msg
        case .protocolError(let msg):
            return msg
        case .cancelled:
            return "Operation cancelled"
        }
    }
}
