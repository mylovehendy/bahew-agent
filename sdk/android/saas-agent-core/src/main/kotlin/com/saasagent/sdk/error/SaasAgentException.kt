package com.saasagent.sdk.error

/**
 * Well-known machine-readable error codes for HTTP 402 / billing / trial policy responses.
 */
object PaymentErrorCodes {
    const val PAYMENT_REQUIRED = "PAYMENT_REQUIRED"
    const val APP_WALLET_EXHAUSTED = "APP_WALLET_EXHAUSTED"
    const val DEVELOPER_WALLET_EXHAUSTED = "DEVELOPER_WALLET_EXHAUSTED"
    const val APP_BUDGET_EXCEEDED = "APP_BUDGET_EXCEEDED"
    const val TRIAL_MODEL_RESTRICTED = "TRIAL_MODEL_RESTRICTED"
    const val TRIAL_MEDIA_RESTRICTED = "TRIAL_MEDIA_RESTRICTED"
    const val USER_CREDITS_INSUFFICIENT = "USER_CREDITS_INSUFFICIENT"

    val APP_BILLING_CODES: Set<String> = setOf(
        APP_WALLET_EXHAUSTED,
        DEVELOPER_WALLET_EXHAUSTED,
        APP_BUDGET_EXCEEDED,
        TRIAL_MODEL_RESTRICTED,
        TRIAL_MEDIA_RESTRICTED,
    )

    val ALL_PAYMENT_REQUIRED_CODES: Set<String> = APP_BILLING_CODES + setOf(
        PAYMENT_REQUIRED,
        USER_CREDITS_INSUFFICIENT,
    )
}

/**
 * Well-known machine-readable error codes for HTTP 403 / permission / plan feature gating responses.
 */
object PermissionErrorCodes {
    const val PERMISSION_DENIED = "PERMISSION_DENIED"
    const val PLAN_FEATURE_DISABLED = "PLAN_FEATURE_DISABLED"

    val ALL_PERMISSION_DENIED_CODES: Set<String> = setOf(
        PERMISSION_DENIED,
        PLAN_FEATURE_DISABLED,
    )
}

/**
 * Semantic classification of HTTP/domain errors returned by the SaaS Agent Server.
 */
enum class ApiErrorKind {
    UNAUTHENTICATED,
    PAYMENT_REQUIRED,
    PERMISSION_DENIED,
    NOT_FOUND,
    CONFLICT,
    QUOTA_EXCEEDED,
    DOMAIN_ERROR,
    CLIENT_ERROR,
    SERVER_ERROR;

    companion object {
        private val REGISTRATION_DOMAIN_CODES = setOf(
            "DISPOSABLE_EMAIL_NOT_ALLOWED",
            "TURNSTILE_REQUIRED",
            "INVALID_EMAIL",
        )

        fun fromStatus(statusCode: Int, code: String): ApiErrorKind {
            return when {
                statusCode == 401 || code == "UNAUTHENTICATED" -> UNAUTHENTICATED
                statusCode == 402 || code in PaymentErrorCodes.ALL_PAYMENT_REQUIRED_CODES -> PAYMENT_REQUIRED
                statusCode == 403 || code in PermissionErrorCodes.ALL_PERMISSION_DENIED_CODES -> PERMISSION_DENIED
                statusCode == 404 || code == "NOT_FOUND" -> NOT_FOUND
                statusCode == 409 || code == "CONFLICT" || code == "INVALID_STATE_TRANSITION" -> CONFLICT
                statusCode == 429 || code == "QUOTA_EXCEEDED" -> QUOTA_EXCEEDED
                statusCode == 400 || code == "DOMAIN_ERROR" || code in REGISTRATION_DOMAIN_CODES -> DOMAIN_ERROR
                statusCode in 400..499 -> CLIENT_ERROR
                else -> SERVER_ERROR
            }
        }
    }
}

open class SaasAgentException(
    message: String,
    cause: Throwable? = null,
) : RuntimeException(message, cause)

/**
 * Structured non-2xx API error parsed from `{"error": {"code": ..., "message": ...}}`.
 */
class SaasAgentApiException(
    val statusCode: Int,
    val code: String,
    override val message: String,
    val kind: ApiErrorKind = ApiErrorKind.fromStatus(statusCode, code),
) : SaasAgentException("[$statusCode] $code: $message") {
    val isRetryable: Boolean
        get() = statusCode == 429 || statusCode >= 500

    /** True when the end-user's own media credit balance is insufficient. */
    val isUserCreditsInsufficient: Boolean
        get() = code == PaymentErrorCodes.USER_CREDITS_INSUFFICIENT

    /** True when rejected by App/Developer wallet balance, trial policy, or monthly budget. */
    val isAppBillingError: Boolean
        get() = code in PaymentErrorCodes.APP_BILLING_CODES

    /** True when the resolved billing plan explicitly disables a requested feature. */
    val isPlanFeatureDisabled: Boolean
        get() = code == PermissionErrorCodes.PLAN_FEATURE_DISABLED
}

class SaasAgentNetworkException(
    message: String,
    cause: Throwable? = null,
) : SaasAgentException(message, cause)

class SaasAgentProtocolException(
    message: String,
    cause: Throwable? = null,
) : SaasAgentException(message, cause)
