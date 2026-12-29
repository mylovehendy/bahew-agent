import type { PaymentProvidersStatusResponse, WalletRecord } from "../types/api";

export type PaymentProviderKind = "wechat_pay" | "alipay" | "stripe";

export interface PaymentReadiness {
  wechatPayReady: boolean;
  alipayReady: boolean;
  stripeReady: boolean;
  anyOnlinePaymentEnabled: boolean;
  defaultProvider: PaymentProviderKind;
}

export function resolvePaymentReadiness(
  providersStatus?: PaymentProvidersStatusResponse,
  wallet?: WalletRecord,
): PaymentReadiness {
  const wechatPayReady = Boolean(
    providersStatus?.wechat_pay_ready ?? wallet?.wechat_pay_checkout_enabled,
  );
  const alipayReady = Boolean(
    providersStatus?.alipay_ready ?? wallet?.alipay_checkout_enabled,
  );
  const stripeReady = Boolean(
    providersStatus?.stripe_ready ?? wallet?.stripe_checkout_enabled,
  );
  const anyOnlinePaymentEnabled = Boolean(
    providersStatus?.any_provider_ready || wechatPayReady || alipayReady || stripeReady,
  );
  const defaultProvider: PaymentProviderKind = wechatPayReady
    ? "wechat_pay"
    : alipayReady
      ? "alipay"
      : "stripe";

  return {
    wechatPayReady,
    alipayReady,
    stripeReady,
    anyOnlinePaymentEnabled,
    defaultProvider,
  };
}

export interface PlanActionState {
  needsCheckout: boolean;
  disabled: boolean;
  label: string;
}

export function resolvePlanActionState(input: {
  isPlatformAdmin: boolean;
  isCurrent: boolean;
  priceCentsMonthly: number;
  verifiedPaymentRequired: boolean;
  anyOnlinePaymentEnabled: boolean;
}): PlanActionState {
  const needsCheckout =
    !input.isPlatformAdmin &&
    input.priceCentsMonthly > 0 &&
    input.verifiedPaymentRequired;
  const disabled = needsCheckout && !input.anyOnlinePaymentEnabled;

  let label: string;
  if (input.isCurrent) {
    label = input.isPlatformAdmin ? "续期 / 重应用" : "当前套餐";
  } else if (needsCheckout) {
    label = input.anyOnlinePaymentEnabled ? "前往支付开通" : "请联系超管开通";
  } else {
    label = "切换到此套餐";
  }

  return { needsCheckout, disabled, label };
}

export interface PlanCreditBreakdown {
  priceMicros: number;
  bonusMicros: number;
  totalMicros: number;
}

export function computePlanCreditBreakdown(plan: {
  price_cents_monthly: number;
  monthly_credits_micros: number;
}): PlanCreditBreakdown {
  const priceMicros = Math.max(0, Math.round(plan.price_cents_monthly || 0)) * 10_000;
  const bonusMicros = Math.max(0, Math.round(plan.monthly_credits_micros || 0));
  return {
    priceMicros,
    bonusMicros,
    totalMicros: priceMicros + bonusMicros,
  };
}
