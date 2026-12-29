/**
 * Semantic classification of HTTP/domain errors returned by the SaaS Agent Server.
 */
export const ApiErrorKind = {
  UNAUTHENTICATED: "UNAUTHENTICATED",
  PAYMENT_REQUIRED: "PAYMENT_REQUIRED",
  PERMISSION_DENIED: "PERMISSION_DENIED",
  NOT_FOUND: "NOT_FOUND",
  CONFLICT: "CONFLICT",
  QUOTA_EXCEEDED: "QUOTA_EXCEEDED",
  DOMAIN_ERROR: "DOMAIN_ERROR",
  CLIENT_ERROR: "CLIENT_ERROR",
  SERVER_ERROR: "SERVER_ERROR",
} as const;

export type ApiErrorKind = (typeof ApiErrorKind)[keyof typeof ApiErrorKind];

export const APP_BILLING_ERROR_CODES = new Set<string>([
  "APP_WALLET_EXHAUSTED",
  "DEVELOPER_WALLET_EXHAUSTED",
  "APP_BUDGET_EXCEEDED",
  "TRIAL_MODEL_RESTRICTED",
  "TRIAL_MEDIA_RESTRICTED",
]);

export const PAYMENT_REQUIRED_ERROR_CODES = new Set<string>([
  "PAYMENT_REQUIRED",
  "USER_CREDITS_INSUFFICIENT",
  ...APP_BILLING_ERROR_CODES,
]);

export const PERMISSION_DENIED_ERROR_CODES = new Set<string>([
  "PERMISSION_DENIED",
  "PLAN_FEATURE_DISABLED",
]);

export const REGISTRATION_DOMAIN_ERROR_CODES = new Set<string>([
  "DISPOSABLE_EMAIL_NOT_ALLOWED",
  "TURNSTILE_REQUIRED",
  "INVALID_EMAIL",
]);

export function apiErrorKindFromStatus(statusCode: number, code: string): ApiErrorKind {
  if (statusCode === 401 || code === "UNAUTHENTICATED") return ApiErrorKind.UNAUTHENTICATED;
  if (statusCode === 402 || PAYMENT_REQUIRED_ERROR_CODES.has(code)) {
    return ApiErrorKind.PAYMENT_REQUIRED;
  }
  if (statusCode === 403 || PERMISSION_DENIED_ERROR_CODES.has(code)) {
    return ApiErrorKind.PERMISSION_DENIED;
  }
  if (statusCode === 404 || code === "NOT_FOUND") return ApiErrorKind.NOT_FOUND;
  if (statusCode === 409 || code === "CONFLICT" || code === "INVALID_STATE_TRANSITION") {
    return ApiErrorKind.CONFLICT;
  }
  if (statusCode === 429 || code === "QUOTA_EXCEEDED") return ApiErrorKind.QUOTA_EXCEEDED;
  if (
    statusCode === 400 ||
    code === "DOMAIN_ERROR" ||
    REGISTRATION_DOMAIN_ERROR_CODES.has(code)
  ) {
    return ApiErrorKind.DOMAIN_ERROR;
  }
  if (statusCode >= 400 && statusCode <= 499) return ApiErrorKind.CLIENT_ERROR;
  return ApiErrorKind.SERVER_ERROR;
}

export interface ApiErrorDetail {
  statusCode: number;
  code: string;
  message: string;
  kind?: ApiErrorKind;
}

export class SaasAgentError extends Error {
  constructor(message: string, options?: ErrorOptions) {
    super(message, options);
    this.name = "SaasAgentError";
  }
}

/**
 * Structured non-2xx API error parsed from `{"error": {"code": ..., "message": ...}}`.
 */
export class SaasAgentApiError extends SaasAgentError {
  readonly statusCode: number;
  readonly code: string;
  readonly kind: ApiErrorKind;

  constructor(detail: ApiErrorDetail) {
    super(`[${detail.statusCode}] ${detail.code}: ${detail.message}`);
    this.name = "SaasAgentApiError";
    this.statusCode = detail.statusCode;
    this.code = detail.code;
    this.kind = detail.kind ?? apiErrorKindFromStatus(detail.statusCode, detail.code);
  }

  get isRetryable(): boolean {
    return this.statusCode === 429 || this.statusCode >= 500;
  }

  /** True when the end-user's own media credit balance is insufficient. */
  get isUserCreditsInsufficient(): boolean {
    return this.code === "USER_CREDITS_INSUFFICIENT";
  }

  /** True when rejected by App/Developer wallet balance, trial policy, or monthly budget. */
  get isAppBillingError(): boolean {
    return APP_BILLING_ERROR_CODES.has(this.code);
  }

  /** True when the resolved billing plan explicitly disables a requested feature. */
  get isPlanFeatureDisabled(): boolean {
    return this.code === "PLAN_FEATURE_DISABLED";
  }
}

export class SaasAgentNetworkError extends SaasAgentError {
  constructor(message: string, options?: ErrorOptions) {
    super(message, options);
    this.name = "SaasAgentNetworkError";
  }
}

export class SaasAgentProtocolError extends SaasAgentError {
  constructor(message: string, options?: ErrorOptions) {
    super(message, options);
    this.name = "SaasAgentProtocolError";
  }
}
