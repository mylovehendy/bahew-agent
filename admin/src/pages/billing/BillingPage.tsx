import { useEffect, useState } from "react";
import {
  CreditCardOutlined,
  DownloadOutlined,
  EditOutlined,
  PlusOutlined,
  ReloadOutlined,
  SaveOutlined,
  TeamOutlined,
} from "@ant-design/icons";
import { useCreate, useCustom, useInvalidate, useOne } from "@refinedev/core";
import { useNavigate } from "react-router";
import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  Dropdown,
  Form,
  Input,
  InputNumber,
  Modal,
  Progress,
  QRCode,
  Radio,
  Row,
  Segmented,
  Space,
  Statistic,
  Switch,
  Table,
  Tag,
  Typography,
  message,
} from "antd";
import { HorizontalBarChart, TrendAreaChart } from "../../components/Charts";
import { RequireActiveApp } from "../../components/RequireActiveApp";
import { StatusTag } from "../../components/StatusTag";
import { hasPlatformAdminAccess } from "../../lib/adminAccess";
import { apiRequest } from "../../lib/apiClient";
import {
  computePlanCreditBreakdown,
  resolvePaymentReadiness,
  resolvePlanActionState,
  type PaymentProviderKind,
} from "../../lib/billingHelpers";
import { exportRowsAsCsv, exportRowsAsJson } from "../../lib/exportData";
import {
  formatBytes,
  formatCentsUsd,
  formatDateTime,
  formatMicrosUsd,
  formatNumber,
} from "../../lib/format";
import { getCustomData, getCustomList } from "../../lib/refineHelpers";
import { useAuthSession } from "../../lib/useAuthSession";
import type {
  AppSummary,
  BillingPlanRecord,
  DeveloperUsageQuotasRecord,
  LedgerEntryRecord,
  PaymentOrderRecord,
  PaymentProvidersStatusResponse,
  SubscriptionRecord,
  WalletRecord,
} from "../../types/api";

export function BillingPage() {
  const session = useAuthSession();
  const navigate = useNavigate();
  const invalidate = useInvalidate();
  const activeAppId = session.activeApp?.id;
  const isPlatformAdmin = hasPlatformAdminAccess(session);
  const canUsePlatformAdminAppApi =
    isPlatformAdmin && session.mode === "platform" && Boolean(activeAppId);

  const [groupBy, setGroupBy] = useState<"day" | "agent" | "model">("day");
  const [analyticsView, setAnalyticsView] = useState<"chart" | "table">("chart");
  const [analyticsMetric, setAnalyticsMetric] = useState<
    "total_tokens" | "cost_usd_micros" | "runs"
  >("total_tokens");
  const [planModalOpen, setPlanModalOpen] = useState(false);
  const [editingPlan, setEditingPlan] = useState<BillingPlanRecord | null>(null);
  const [savingPlanEdit, setSavingPlanEdit] = useState(false);
  const [checkoutOpen, setCheckoutOpen] = useState(false);
  const [checkoutTarget, setCheckoutTarget] = useState<{
    kind: "subscription" | "topup";
    plan?: BillingPlanRecord;
    amountMicros?: number;
    amountCents: number;
    title: string;
  } | null>(null);
  const [selectedProvider, setSelectedProvider] = useState<PaymentProviderKind>("wechat_pay");
  const [creatingOrder, setCreatingOrder] = useState(false);
  const [activeOrder, setActiveOrder] = useState<PaymentOrderRecord | null>(null);
  const [syncingOrderNo, setSyncingOrderNo] = useState<string | null>(null);
  const [savingMediaPolicy, setSavingMediaPolicy] = useState(false);
  const [savingBudget, setSavingBudget] = useState(false);
  const [topupForm] = Form.useForm();
  const [planForm] = Form.useForm();
  const [editPlanForm] = Form.useForm();
  const [mediaPolicyForm] = Form.useForm();
  const [budgetForm] = Form.useForm();
  const watchedTopupUsd = Form.useWatch("amount_usd", topupForm) as number | undefined;

  const plansQuery = useCustom<BillingPlanRecord[]>({
    url: "/v1/billing/plans",
    method: "get",
  });

  const devQuotasQuery = useCustom<DeveloperUsageQuotasRecord>({
    url: "/v1/platform/billing/usage-quotas",
    method: "get",
    queryOptions: {
      enabled: session.mode === "platform",
      retry: false,
    },
    errorNotification: (error) => (error?.statusCode === 401 || error?.statusCode === 403 ? false : undefined),
  });

  const providersQuery = useCustom<PaymentProvidersStatusResponse>({
    url: "/v1/billing/payment-providers",
    method: "get",
  });

  const ordersQuery = useCustom<PaymentOrderRecord[]>({
    url: "/v1/billing/orders",
    method: "get",
    config: { query: { limit: 20 } },
    queryOptions: { enabled: Boolean(activeAppId) },
  });

  const subQuery = useCustom<SubscriptionRecord>({
    url: "/v1/billing/subscription",
    method: "get",
    queryOptions: {
      enabled: Boolean(activeAppId),
      retry: false,
    },
    errorNotification: (error) => (error?.statusCode === 404 ? false : undefined),
  });

  const walletQuery = useCustom<WalletRecord>({
    url: "/v1/billing/wallet",
    method: "get",
    queryOptions: { enabled: Boolean(activeAppId) },
  });

  const ledgerQuery = useCustom<LedgerEntryRecord[]>({
    url: "/v1/billing/ledger",
    method: "get",
    config: { query: { limit: 50 } },
    queryOptions: { enabled: Boolean(activeAppId) },
  });

  const appQuery = useOne<AppSummary>({
    resource: "apps",
    id: activeAppId || "",
    queryOptions: {
      enabled: session.mode === "platform" && Boolean(activeAppId),
    },
  });
  const activeAppRecord = appQuery.result;

  useEffect(() => {
    if (activeAppRecord) {
      const s = activeAppRecord.settings || {};
      const rawScope = String(s.credit_deduction_scope || "user").toLowerCase();
      mediaPolicyForm.setFieldsValue({
        credit_deduction_scope: rawScope === "app" ? "app" : "user",
        default_user_signup_credits:
          typeof s.default_user_signup_credits === "number"
            ? s.default_user_signup_credits
            : 0,
      });
      const rawBudget =
        typeof s.monthly_budget_micros === "number" ? s.monthly_budget_micros : 0;
      budgetForm.setFieldsValue({
        monthly_budget_usd: rawBudget > 0 ? Number((rawBudget / 1_000_000).toFixed(2)) : 0,
      });
    }
  }, [activeAppRecord, mediaPolicyForm, budgetForm]);

  const analyticsQuery = useCustom<{
    totals: {
      runs: number;
      prompt_tokens: number;
      completion_tokens: number;
      total_tokens: number;
      cost_usd_micros: number;
      tool_calls: number;
      storage_bytes: number;
    };
    breakdown: Array<{
      key: string;
      runs: number;
      prompt_tokens: number;
      completion_tokens: number;
      total_tokens: number;
      cost_usd_micros: number;
    }>;
  }>({
    url: "/v1/usage/analytics",
    method: "get",
    config: { query: { days: 30, group_by: groupBy } },
    queryOptions: { enabled: Boolean(session.activeApp?.id) },
  });

  const { mutate: createPlan, mutation: createPlanMutation } = useCreate<BillingPlanRecord>();

  const refreshAll = () => {
    void plansQuery.query.refetch();
    void subQuery.query.refetch();
    void walletQuery.query.refetch();
    void ledgerQuery.query.refetch();
    void analyticsQuery.query.refetch();
    void providersQuery.query.refetch();
    void ordersQuery.query.refetch();
    if (session.mode === "platform") {
      void devQuotasQuery.query.refetch();
    }
    if (session.mode === "platform" && activeAppId) {
      void appQuery.query.refetch();
    }
  };

  useEffect(() => {
    if (!checkoutOpen || !activeOrder || activeOrder.status !== "paying") return;
    if (activeOrder.provider !== "wechat_pay") return;
    const timer = window.setInterval(() => {
      void apiRequest<PaymentOrderRecord>(
        `/v1/billing/orders/${encodeURIComponent(activeOrder.order_no)}?sync=true`,
        { plane: "app" },
      )
        .then((updated) => {
          setActiveOrder(updated);
          if (updated.status === "paid") {
            message.success("微信支付成功，余额/套餐已到账");
            setCheckoutOpen(false);
            setActiveOrder(null);
            refreshAll();
          } else if (updated.status === "closed" || updated.status === "failed") {
            message.warning(`订单状态已变更：${updated.status}`);
            void ordersQuery.query.refetch();
          }
        })
        .catch(() => {
          // Ignore transient polling errors
        });
    }, 3000);
    return () => window.clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [checkoutOpen, activeOrder?.order_no, activeOrder?.status, activeOrder?.provider]);

  const openCheckoutModal = (target: {
    kind: "subscription" | "topup";
    plan?: BillingPlanRecord;
    amountMicros?: number;
    amountCents: number;
    title: string;
  }) => {
    const { defaultProvider } = resolvePaymentReadiness(
      getCustomData(providersQuery),
      getCustomData(walletQuery),
    );
    setSelectedProvider(defaultProvider);
    setActiveOrder(null);
    setCheckoutTarget(target);
    setCheckoutOpen(true);
  };

  const handleCreateOrder = async () => {
    if (!checkoutTarget) return;
    setCreatingOrder(true);
    try {
      const order = await apiRequest<PaymentOrderRecord>("/v1/billing/orders", {
        method: "POST",
        plane: "app",
        json: {
          provider: selectedProvider,
          kind: checkoutTarget.kind,
          plan_slug: checkoutTarget.plan?.slug,
          amount_micros: checkoutTarget.amountMicros,
          amount_cents: checkoutTarget.amountCents,
          channel: selectedProvider === "wechat_pay" ? "qr" : "pc",
          enforce_balance: true,
        },
      });
      setActiveOrder(order);
      void ordersQuery.query.refetch();
      if (order.provider === "stripe" && order.checkout_url) {
        window.location.href = order.checkout_url;
      } else if (order.provider === "alipay" && order.checkout_url) {
        window.open(order.checkout_url, "_blank", "noopener,noreferrer");
      }
    } catch (err) {
      message.error(err instanceof Error ? err.message : "创建支付订单失败");
    } finally {
      setCreatingOrder(false);
    }
  };

  const handleSyncOrder = async (orderNo: string) => {
    setSyncingOrderNo(orderNo);
    try {
      const updated = await apiRequest<PaymentOrderRecord>(
        `/v1/billing/orders/${encodeURIComponent(orderNo)}?sync=true`,
        { plane: "app" },
      );
      if (activeOrder?.order_no === orderNo) {
        setActiveOrder(updated);
      }
      if (updated.status === "paid") {
        message.success("支付已完成，账单已入账");
        if (activeOrder?.order_no === orderNo) {
          setCheckoutOpen(false);
          setActiveOrder(null);
        }
        refreshAll();
      } else {
        message.info(`当前订单状态：${updated.status}`);
        void ordersQuery.query.refetch();
      }
    } catch (err) {
      message.error(err instanceof Error ? err.message : "同步订单状态失败");
    } finally {
      setSyncingOrderNo(null);
    }
  };

  const handleSubscribe = async (plan: BillingPlanRecord) => {
    const creditBreakdown = computePlanCreditBreakdown(plan);
    const creditMsg =
      creditBreakdown.totalMicros > 0 && (plan.price_cents_monthly > 0 || isPlatformAdmin)
        ? `，信用钱包已增加 ${formatMicrosUsd(creditBreakdown.totalMicros)}（套餐 ${formatMicrosUsd(creditBreakdown.priceMicros)} + 额外赠送 ${formatMicrosUsd(creditBreakdown.bonusMicros)}）`
        : "";
    try {
      if (canUsePlatformAdminAppApi && activeAppId) {
        await apiRequest(`/v1/platform/apps/${encodeURIComponent(activeAppId)}/subscription`, {
          method: "POST",
          plane: "platform_admin",
          json: { plan_slug: plan.slug, enforce_balance: wallet?.enforce_balance ?? true },
        });
        message.success(`已为应用切换套餐至 ${plan.name}${creditMsg}`);
        refreshAll();
        return;
      }

      if (
        !isPlatformAdmin &&
        plan.price_cents_monthly > 0 &&
        wallet?.verified_payment_required
      ) {
        openCheckoutModal({
          kind: "subscription",
          plan,
          amountCents: plan.price_cents_monthly,
          title: `订阅套餐：${plan.name}`,
        });
        return;
      }

      await apiRequest("/v1/billing/subscription", {
        method: "POST",
        plane: "app",
        includeAdminKeyIfPresent: true,
        json: { plan_slug: plan.slug, enforce_balance: true },
      });
      message.success(`已切换套餐至 ${plan.name}${creditMsg}`);
      refreshAll();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "订阅切换失败");
    }
  };

  const handleToggleEnforce = async (checked: boolean) => {
    try {
      if (canUsePlatformAdminAppApi && activeAppId) {
        await apiRequest(`/v1/platform/apps/${encodeURIComponent(activeAppId)}/wallet`, {
          method: "PATCH",
          plane: "platform_admin",
          json: { enforce_balance: checked },
        });
      } else {
        await apiRequest("/v1/billing/wallet", {
          method: "PATCH",
          plane: "app",
          includeAdminKeyIfPresent: true,
          json: { enforce_balance: checked },
        });
      }
      message.success(`余额拦截已${checked ? "开启" : "关闭"}`);
      void walletQuery.query.refetch();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "更新失败");
    }
  };

  const handleTopup = async (values: { amount_usd: number; description?: string }) => {
    const amountMicros = Math.round(Number(values.amount_usd || 0) * 1_000_000);
    if (!Number.isFinite(amountMicros) || amountMicros <= 0) {
      message.error("请输入有效的充值金额（USD）");
      return;
    }
    const description = values.description?.trim() || "Admin top-up";
    try {
      if (canUsePlatformAdminAppApi && activeAppId) {
        await apiRequest(`/v1/platform/apps/${encodeURIComponent(activeAppId)}/wallet/topup`, {
          method: "POST",
          plane: "platform_admin",
          json: { amount_micros: amountMicros, description },
        });
        message.success(`已充值 ${formatMicrosUsd(amountMicros)} (${formatNumber(amountMicros)} micros)`);
      } else if (!isPlatformAdmin && wallet?.verified_payment_required) {
        openCheckoutModal({
          kind: "topup",
          amountMicros,
          amountCents: Math.max(50, Math.ceil(amountMicros / 10_000)),
          title: `钱包充值：${formatMicrosUsd(amountMicros)}`,
        });
        return;
      } else {
        await apiRequest("/v1/billing/wallet/topup", {
          method: "POST",
          plane: "app",
          includeAdminKeyIfPresent: true,
          json: { amount_micros: amountMicros, description },
        });
        message.success(`已充值 ${formatMicrosUsd(amountMicros)} (${formatNumber(amountMicros)} micros)`);
      }
      topupForm.resetFields();
      void walletQuery.query.refetch();
      void ledgerQuery.query.refetch();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "充值失败");
    }
  };

  const handleSaveBudget = async (values: { monthly_budget_usd?: number }) => {
    if (!activeAppId || !activeAppRecord) return;
    setSavingBudget(true);
    try {
      const usd = Number(values.monthly_budget_usd || 0);
      const micros = usd > 0 ? Math.round(usd * 1_000_000) : 0;
      const mergedSettings = {
        ...(activeAppRecord.settings || {}),
        monthly_budget_micros: micros,
      };
      await apiRequest(`/v1/apps/${encodeURIComponent(activeAppId)}`, {
        method: "PATCH",
        plane: "platform",
        json: { settings: mergedSettings },
      });
      message.success(micros > 0 ? `已设置单应用月预算上限 ${formatMicrosUsd(micros)}` : "已解除单应用月预算上限");
      void appQuery.query.refetch();
      void walletQuery.query.refetch();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "保存月预算失败");
    } finally {
      setSavingBudget(false);
    }
  };

  const handleSaveMediaPolicy = async (values: {
    credit_deduction_scope: "user" | "app";
    default_user_signup_credits: number;
  }) => {
    if (!activeAppId || !activeAppRecord) return;
    setSavingMediaPolicy(true);
    try {
      const mergedSettings = {
        ...(activeAppRecord.settings || {}),
        credit_deduction_scope: values.credit_deduction_scope,
        default_user_signup_credits: Math.max(0, Math.floor(values.default_user_signup_credits || 0)),
      };
      await apiRequest(`/v1/apps/${encodeURIComponent(activeAppId)}`, {
        method: "PATCH",
        plane: "platform",
        json: { settings: mergedSettings },
      });
      message.success("媒体计费策略已保存");
      void appQuery.query.refetch();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "保存媒体计费策略失败");
    } finally {
      setSavingMediaPolicy(false);
    }
  };

  const handleCreateCustomPlan = (values: Record<string, unknown>) => {
    createPlan(
      {
        resource: "billing-plans",
        values,
        successNotification: { message: "自定义套餐已创建", type: "success" },
      },
      {
        onSuccess: () => {
          setPlanModalOpen(false);
          planForm.resetFields();
          void invalidate({ resource: "billing-plans", invalidates: ["list"] });
          void plansQuery.query.refetch();
        },
      },
    );
  };

  const openEditPlan = (plan: BillingPlanRecord) => {
    setEditingPlan(plan);
    editPlanForm.setFieldsValue({
      name: plan.name,
      description: plan.description || "",
      price_cents_monthly: plan.price_cents_monthly,
      monthly_credits_micros: plan.monthly_credits_micros,
      rpm_limit: plan.rpm_limit,
      tpm_limit: plan.tpm_limit,
      max_concurrent_runs: plan.max_concurrent_runs,
      storage_quota_bytes: plan.storage_quota_bytes,
      monthly_token_limit: plan.monthly_token_limit,
      max_apps: plan.max_apps ?? 0,
      monthly_run_limit: plan.monthly_run_limit ?? 0,
      retention_days: plan.retention_days ?? 0,
      sandbox_minutes_monthly: plan.sandbox_minutes_monthly ?? 0,
    });
  };

  const handleUpdatePlan = async (values: Record<string, unknown>) => {
    if (!editingPlan) return;
    setSavingPlanEdit(true);
    try {
      await apiRequest(`/v1/platform/plans/${encodeURIComponent(editingPlan.slug)}`, {
        method: "PATCH",
        plane: "platform_admin",
        json: values,
      });
      message.success(`套餐 ${editingPlan.slug} 已更新`);
      setEditingPlan(null);
      refreshAll();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "更新套餐失败");
    } finally {
      setSavingPlanEdit(false);
    }
  };

  const plans = getCustomList(plansQuery);
  const devQuotas = getCustomData(devQuotasQuery);
  const providersStatus = getCustomData(providersQuery);
  const orders = getCustomList(ordersQuery);
  const wallet = getCustomData(walletQuery);
  const {
    wechatPayReady,
    alipayReady,
    stripeReady,
    anyOnlinePaymentEnabled,
  } = resolvePaymentReadiness(providersStatus, wallet);
  const fxRate = providersStatus?.usd_cny_rate ?? wallet?.billing_usd_cny_rate ?? 7.2;
  const subscription = getCustomData(subQuery);
  const ledger = getCustomList(ledgerQuery);
  const analytics = getCustomData(analyticsQuery);
  const breakdownRows = analytics?.breakdown || [];
  const previewMicros = Math.round(Number(watchedTopupUsd || 0) * 1_000_000);
  const creditMicrosRate = wallet?.credit_usd_micros_rate ?? 1000;

  const metricFormatter = (v: number) =>
    analyticsMetric === "cost_usd_micros"
      ? formatMicrosUsd(v)
      : formatNumber(Math.round(v));

  const exportAnalytics = (fmt: "csv" | "json") => {
    const fileBase = `usage-analytics-${groupBy}-${session.activeApp?.slug || "app"}`;
    if (fmt === "json") {
      exportRowsAsJson(breakdownRows, fileBase);
      return;
    }
    exportRowsAsCsv(
      breakdownRows,
      [
        { header: "维度", value: (r) => r.key },
        { header: "Runs", value: (r) => r.runs },
        { header: "Prompt Tokens", value: (r) => r.prompt_tokens },
        { header: "Completion Tokens", value: (r) => r.completion_tokens },
        { header: "Total Tokens", value: (r) => r.total_tokens },
        { header: "Cost USD", value: (r) => formatMicrosUsd(r.cost_usd_micros) },
      ],
      fileBase,
    );
  };

  const exportLedger = (fmt: "csv" | "json") => {
    const fileBase = `billing-ledger-${session.activeApp?.slug || "app"}`;
    if (fmt === "json") {
      exportRowsAsJson(ledger, fileBase);
      return;
    }
    exportRowsAsCsv(
      ledger,
      [
        { header: "ID", value: (r) => r.id },
        { header: "类型", value: (r) => r.entry_type },
        { header: "金额 USD", value: (r) => formatMicrosUsd(r.amount_micros) },
        { header: "余额 USD", value: (r) => formatMicrosUsd(r.balance_after_micros) },
        { header: "说明", value: (r) => r.description || "" },
        { header: "时间", value: (r) => r.created_at },
      ],
      fileBase,
    );
  };

  return (
    <RequireActiveApp>
      <Space direction="vertical" size={16} style={{ width: "100%" }}>
        <Row justify="space-between" align="middle">
          <Typography.Title level={4} style={{ margin: 0 }}>
            计费套餐、积分钱包与用量分析
          </Typography.Title>
          <Button icon={<ReloadOutlined />} onClick={refreshAll}>
            刷新
          </Button>
        </Row>

        {wallet && (wallet.is_trial_restricted || (wallet.enforce_balance && wallet.balance_micros <= 0)) && (
          <Alert
            type={wallet.balance_micros <= 0 ? "warning" : "info"}
            showIcon
            message={
              wallet.balance_micros <= 0
                ? wallet.trial_expired
                  ? "试用金已过期，当前可用余额为 $0.00"
                  : "当前可用信用余额已用尽"
                : "当前账号处于免费试用模式（共享 $1.00 试用金）"
            }
            description={
              <Space direction="vertical" size={6} style={{ width: "100%" }}>
                <span>
                  {wallet.is_trial_restricted
                    ? `未充值前平台余额仅限经济/Flash 文本模型（${(wallet.trial_allowed_model_patterns || []).join(", ")}），平台托管生图/视频暂未开启，RPM 上限 ${wallet.trial_rpm_limit ?? 10}/min，日 Token 上限 ${formatNumber(wallet.trial_daily_token_limit ?? 200000)}。`
                    : "如需继续调用平台托管模型，请补充余额或切换至自有 API Key。"}
                </span>
                <Space wrap>
                  <Button
                    size="small"
                    type="primary"
                    onClick={() => navigate("/credentials")}
                  >
                    配置自有模型 API Key (BYOK 免扣余额)
                  </Button>
                  <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                    配置后可立即解锁全部模型与媒体能力，平台不扣减钱包余额
                  </Typography.Text>
                </Space>
              </Space>
            }
          />
        )}

        <Row gutter={[16, 16]}>
          <Col xs={24} lg={12}>
            <Card
              title={
                <Space size={8}>
                  <span>信用钱包 (/v1/billing/wallet)</span>
                  {wallet && (
                    <Tag color={wallet.wallet_scope === "developer" ? "blue" : "default"}>
                      {wallet.wallet_scope === "developer" ? "开发者共享主钱包" : "应用独立钱包"}
                    </Tag>
                  )}
                </Space>
              }
              loading={walletQuery.query.isLoading}
            >
              {wallet && (
                <Space direction="vertical" size={12} style={{ width: "100%" }}>
                  <Row gutter={16}>
                    <Col span={12}>
                      <Statistic
                        title="总可用余额 (USD)"
                        value={formatMicrosUsd(wallet.balance_micros)}
                        prefix={<CreditCardOutlined />}
                      />
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        {formatNumber(wallet.balance_micros)} micros（1 USD = 1,000,000 micros）
                      </Typography.Text>
                      {wallet.wallet_scope === "developer" && (
                        <div style={{ marginTop: 6, fontSize: 12, color: "#595959" }}>
                          <div>永久余额：{formatMicrosUsd(wallet.paid_balance_micros ?? 0)}</div>
                          <div>
                            试用金：{formatMicrosUsd(wallet.trial_active_micros ?? 0)}
                            {wallet.trial_expired && (
                              <Tag color="red" style={{ marginLeft: 6 }}>
                                已过期
                              </Tag>
                            )}
                            {!wallet.trial_expired && wallet.trial_expires_at && (wallet.trial_active_micros ?? 0) > 0 && (
                              <span style={{ color: "#8c8c8c", marginLeft: 6 }}>
                                （{formatDateTime(wallet.trial_expires_at)} 到期）
                              </span>
                            )}
                          </div>
                        </div>
                      )}
                    </Col>
                    <Col span={12}>
                      <div style={{ marginBottom: 8 }}>
                        <Typography.Text type="secondary">余额不足拦截新 Run：</Typography.Text>
                      </div>
                      {isPlatformAdmin ? (
                        <Switch
                          checked={wallet.enforce_balance}
                          checkedChildren="强校验"
                          unCheckedChildren="后付费"
                          onChange={(c) => void handleToggleEnforce(c)}
                        />
                      ) : (
                        <Tag color={wallet.enforce_balance ? "green" : "gold"}>
                          {wallet.enforce_balance ? "欠费强拦截（平台控制）" : "后付费白名单（平台控制）"}
                        </Tag>
                      )}
                      {session.mode === "platform" && activeAppRecord && (
                        <div style={{ marginTop: 12 }}>
                          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                            本应用本月已消耗：{formatMicrosUsd(wallet.monthly_spent_micros ?? 0)}
                            {(wallet.monthly_budget_micros ?? 0) > 0
                              ? ` / 上限 ${formatMicrosUsd(wallet.monthly_budget_micros ?? 0)}`
                              : "（不限）"}
                          </Typography.Text>
                          <Form
                            form={budgetForm}
                            layout="inline"
                            style={{ marginTop: 6 }}
                            onFinish={(v) => void handleSaveBudget(v)}
                          >
                            <Form.Item name="monthly_budget_usd" style={{ marginBottom: 0 }}>
                              <InputNumber
                                min={0}
                                step={1}
                                precision={2}
                                addonBefore="$"
                                placeholder="0 不限"
                                style={{ width: 120 }}
                              />
                            </Form.Item>
                            <Form.Item style={{ marginBottom: 0 }}>
                              <Button size="small" htmlType="submit" loading={savingBudget}>
                                设月预算
                              </Button>
                            </Form.Item>
                          </Form>
                        </div>
                      )}
                    </Col>
                  </Row>

                  {isPlatformAdmin || !wallet.verified_payment_required || anyOnlinePaymentEnabled ? (
                    <Space direction="vertical" size={6} style={{ width: "100%" }}>
                      <Space wrap size={4}>
                        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                          快捷金额：
                        </Typography.Text>
                        {[5, 10, 20, 50].map((presetUsd) => (
                          <Button
                            key={presetUsd}
                            size="small"
                            onClick={() => topupForm.setFieldsValue({ amount_usd: presetUsd })}
                          >
                            ${presetUsd}
                          </Button>
                        ))}
                      </Space>
                      <Form
                        form={topupForm}
                        layout="inline"
                        initialValues={{ amount_usd: 10, description: "Admin top-up" }}
                        onFinish={(v) => void handleTopup(v)}
                      >
                        <Form.Item
                          name="amount_usd"
                          rules={[{ required: true, message: "请输入金额" }]}
                        >
                          <InputNumber
                            min={isPlatformAdmin || !wallet.verified_payment_required ? 0.01 : 0.5}
                            step={5}
                            precision={2}
                            addonBefore="$"
                            addonAfter="USD"
                            style={{ width: 175 }}
                          />
                        </Form.Item>
                        {(isPlatformAdmin || !wallet.verified_payment_required) && (
                          <Form.Item name="description">
                            <Input placeholder="充值备注" style={{ width: 150 }} />
                          </Form.Item>
                        )}
                        <Form.Item>
                          <Button type="primary" htmlType="submit">
                            {isPlatformAdmin
                              ? "超管手工充值"
                              : wallet.verified_payment_required
                                ? "前往在线支付充值"
                                : "测试充值（开发模式）"}
                          </Button>
                        </Form.Item>
                      </Form>
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        折合：{formatNumber(Number.isFinite(previewMicros) ? previewMicros : 0)} micros
                        {!isPlatformAdmin && !wallet.verified_payment_required
                          ? " · 当前未开启严格支付校验，仅限开发测试使用"
                          : ""}
                      </Typography.Text>
                    </Space>
                  ) : (
                    <Alert
                      type="info"
                      showIcon
                      message="自助在线充值尚未启用"
                      description="当前平台已开启严格支付校验（未配置在线支付网关）。如需补充应用信用余额（USD），请联系平台超级管理员在运营后台入账。"
                    />
                  )}
                </Space>
              )}
            </Card>
          </Col>

          <Col xs={24} lg={12}>
            <Card title="当前订阅状态 (/v1/billing/subscription)" loading={subQuery.query.isLoading}>
              {subscription ? (
                <Descriptions size="small" column={2} bordered>
                  <Descriptions.Item label="套餐">
                    <Tag color="blue">{subscription.plan?.name || "-"}</Tag>
                  </Descriptions.Item>
                  <Descriptions.Item label="状态">
                    <StatusTag value={subscription.status} />
                  </Descriptions.Item>
                  <Descriptions.Item label="周期开始">
                    {formatDateTime(subscription.current_period_start)}
                  </Descriptions.Item>
                  <Descriptions.Item label="周期结束">
                    {formatDateTime(subscription.current_period_end)}
                  </Descriptions.Item>
                  <Descriptions.Item label="配额">
                    RPM {subscription.plan?.rpm_limit ?? "-"} / TPM {formatNumber(subscription.plan?.tpm_limit)} / 并发 {subscription.plan?.max_concurrent_runs ?? "-"}
                  </Descriptions.Item>
                  <Descriptions.Item label="存储上限">
                    {formatBytes(subscription.plan?.storage_quota_bytes)}
                  </Descriptions.Item>
                </Descriptions>
              ) : (
                <Typography.Text type="secondary">
                  当前应用尚未订阅套餐，可从下方选择方案开通。
                </Typography.Text>
              )}
            </Card>
          </Col>
        </Row>

        {session.mode === "platform" && activeAppRecord && (
          <Card
            title="媒体计费策略与终端用户积分"
            extra={
              <Button
                size="small"
                icon={<TeamOutlined />}
                onClick={() => navigate("/users")}
              >
                管理终端用户积分
              </Button>
            }
          >
            <Space direction="vertical" size={12} style={{ width: "100%" }}>
              <Alert
                type="info"
                showIcon
                message="两套钱包如何协作"
                description={`应用信用钱包（USD）统一结算本应用的 LLM Token 与平台托管媒体算力（BYOK 自带密钥除外）。终端用户媒体积分是开发者面向 C 端用户的业务额度，可在「终端用户管理」中免费发放或调整，实际生成媒体时按 1 credit = ${formatNumber(creditMicrosRate)} micros 从应用钱包结算，不会重复扣费。`}
              />
              <Form
                form={mediaPolicyForm}
                layout="vertical"
                onFinish={(v) => void handleSaveMediaPolicy(v)}
              >
                <Row gutter={16} align="bottom">
                  <Col xs={24} md={12}>
                    <Form.Item
                      name="credit_deduction_scope"
                      label="媒体生成扣费主体"
                      style={{ marginBottom: 8 }}
                    >
                      <Radio.Group>
                        <Radio value="user">按终端用户积分扣费 (user)</Radio>
                        <Radio value="app">直接由应用信用钱包买单 (app)</Radio>
                      </Radio.Group>
                    </Form.Item>
                  </Col>
                  <Col xs={24} md={8}>
                    <Form.Item
                      name="default_user_signup_credits"
                      label="新用户默认赠送积分（仅对后续新建钱包生效）"
                      style={{ marginBottom: 8 }}
                    >
                      <InputNumber min={0} step={10} style={{ width: "100%" }} />
                    </Form.Item>
                  </Col>
                  <Col xs={24} md={4}>
                    <Form.Item style={{ marginBottom: 8 }}>
                      <Button
                        type="primary"
                        htmlType="submit"
                        icon={<SaveOutlined />}
                        loading={savingMediaPolicy}
                        block
                      >
                        保存策略
                      </Button>
                    </Form.Item>
                  </Col>
                </Row>
              </Form>
            </Space>
          </Card>
        )}

        {session.mode === "platform" && devQuotas && (
          <Card
            title={
              <Space size={8}>
                <span>开发者账号配额与用量总览</span>
                <Tag color="blue">{devQuotas.plan?.name || "未订阅（默认无限制）"}</Tag>
              </Space>
            }
            loading={devQuotasQuery.query.isLoading}
          >
            <Row gutter={[16, 16]}>
              <Col xs={24} sm={12} md={6}>
                <Typography.Text type="secondary">应用数 (Apps)</Typography.Text>
                <div style={{ fontSize: 18, fontWeight: 600 }}>
                  {formatNumber(devQuotas.apps_count)} /{" "}
                  {devQuotas.max_apps > 0 ? formatNumber(devQuotas.max_apps) : "不限"}
                </div>
                <Progress
                  percent={
                    devQuotas.max_apps > 0
                      ? Math.min(100, Math.round((devQuotas.apps_count / devQuotas.max_apps) * 100))
                      : 0
                  }
                  showInfo={devQuotas.max_apps > 0}
                  size="small"
                />
              </Col>
              <Col xs={24} sm={12} md={6}>
                <Typography.Text type="secondary">本月 Runs（含 BYOK）</Typography.Text>
                <div style={{ fontSize: 18, fontWeight: 600 }}>
                  {formatNumber(devQuotas.monthly_runs)} /{" "}
                  {devQuotas.monthly_run_limit > 0 ? formatNumber(devQuotas.monthly_run_limit) : "不限"}
                </div>
                <Progress
                  percent={
                    devQuotas.monthly_run_limit > 0
                      ? Math.min(
                          100,
                          Math.round((devQuotas.monthly_runs / devQuotas.monthly_run_limit) * 100),
                        )
                      : 0
                  }
                  showInfo={devQuotas.monthly_run_limit > 0}
                  size="small"
                />
              </Col>
              <Col xs={24} sm={12} md={6}>
                <Typography.Text type="secondary">文件存储</Typography.Text>
                <div style={{ fontSize: 18, fontWeight: 600 }}>
                  {formatBytes(devQuotas.storage_bytes)} /{" "}
                  {devQuotas.storage_quota_bytes > 0
                    ? formatBytes(devQuotas.storage_quota_bytes)
                    : "不限"}
                </div>
                <Progress
                  percent={
                    devQuotas.storage_quota_bytes > 0
                      ? Math.min(
                          100,
                          Math.round(
                            (devQuotas.storage_bytes / devQuotas.storage_quota_bytes) * 100,
                          ),
                        )
                      : 0
                  }
                  showInfo={devQuotas.storage_quota_bytes > 0}
                  size="small"
                />
              </Col>
              <Col xs={24} sm={12} md={6}>
                <Typography.Text type="secondary">本月沙箱时长 (min)</Typography.Text>
                <div style={{ fontSize: 18, fontWeight: 600 }}>
                  {formatNumber(devQuotas.sandbox_minutes_used)} /{" "}
                  {devQuotas.sandbox_minutes_monthly > 0
                    ? `${formatNumber(devQuotas.sandbox_minutes_monthly)} min`
                    : "不限"}
                </div>
                <Progress
                  percent={
                    devQuotas.sandbox_minutes_monthly > 0
                      ? Math.min(
                          100,
                          Math.round(
                            (devQuotas.sandbox_minutes_used / devQuotas.sandbox_minutes_monthly) *
                              100,
                          ),
                        )
                      : 0
                  }
                  showInfo={devQuotas.sandbox_minutes_monthly > 0}
                  size="small"
                />
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  平台 E2B 单价：{formatMicrosUsd(devQuotas.sandbox_e2b_cost_micros_per_minute)}/min（BYOK 免扣）
                </Typography.Text>
              </Col>
            </Row>
          </Card>
        )}

        <Card
          title="可用计费套餐 (/v1/billing/plans)"
          extra={
            isPlatformAdmin && (
              <Button
                size="small"
                type="primary"
                icon={<PlusOutlined />}
                onClick={() => setPlanModalOpen(true)}
              >
                新建全局套餐 (Admin)
              </Button>
            )
          }
        >
          <Alert
            type="info"
            showIcon
            style={{ marginBottom: 16 }}
            message="开通/续期套餐余额入账说明"
            description="开通或续期计费套餐后，除立即生效对应的权限与配额外，还会直接增加信用钱包总可用余额：最终获得余额 = 套餐价格 + 额外赠送额度。"
          />
          <Row gutter={[12, 12]} style={{ marginBottom: 16 }}>
            {plans.map((p) => {
              const isCurrent = subscription?.plan?.slug === p.slug;
              const isIndie = p.slug === "indie";
              const creditBreakdown = computePlanCreditBreakdown(p);
              const actionState = resolvePlanActionState({
                isPlatformAdmin,
                isCurrent,
                priceCentsMonthly: p.price_cents_monthly,
                verifiedPaymentRequired: Boolean(wallet?.verified_payment_required),
                anyOnlinePaymentEnabled,
              });
              return (
                <Col xs={24} sm={12} lg={6} key={p.id}>
                  <Card
                    size="small"
                    style={{
                      height: "100%",
                      borderColor: isCurrent ? "#1677ff" : isIndie ? "#faad14" : undefined,
                      background: isCurrent ? "#f0f7ff" : undefined,
                    }}
                    title={
                      <Space size={6}>
                        <span>{p.name}</span>
                        {isCurrent && <Tag color="blue">当前</Tag>}
                        {!isCurrent && isIndie && <Tag color="gold">推荐</Tag>}
                      </Space>
                    }
                    extra={
                      isPlatformAdmin && (
                        <Button
                          size="small"
                          type="text"
                          icon={<EditOutlined />}
                          onClick={() => openEditPlan(p)}
                        />
                      )
                    }
                  >
                    <div style={{ fontSize: 22, fontWeight: 700, marginBottom: 4 }}>
                      {p.price_cents_monthly > 0 ? formatCentsUsd(p.price_cents_monthly) : "$0"}
                      <span style={{ fontSize: 12, fontWeight: 400, color: "#8c8c8c" }}> / 月</span>
                    </div>
                    <Typography.Paragraph
                      type="secondary"
                      style={{ fontSize: 12, minHeight: 36, marginBottom: 8 }}
                    >
                      {p.description || "-"}
                    </Typography.Paragraph>
                    <div style={{ fontSize: 12, lineHeight: 1.9, marginBottom: 12 }}>
                      <div>额外赠送额度：{formatMicrosUsd(creditBreakdown.bonusMicros)}</div>
                      <div style={{ color: creditBreakdown.totalMicros > 0 ? "#1677ff" : undefined, fontWeight: creditBreakdown.totalMicros > 0 ? 600 : undefined }}>
                        最终获得余额：{formatMicrosUsd(creditBreakdown.totalMicros)}
                        {creditBreakdown.totalMicros > 0 && (
                          <span style={{ color: "#8c8c8c", fontWeight: 400, marginLeft: 4 }}>
                            ({formatMicrosUsd(creditBreakdown.priceMicros)} + {formatMicrosUsd(creditBreakdown.bonusMicros)})
                          </span>
                        )}
                      </div>
                      <div>
                        RPM / 并发：{p.rpm_limit} / {p.max_concurrent_runs}
                      </div>
                      <div>存储：{formatBytes(p.storage_quota_bytes)}</div>
                      <div>
                        应用数上限：{(p.max_apps ?? 0) > 0 ? p.max_apps : "不限"} · 事件留存：
                        {(p.retention_days ?? 0) > 0 ? `${p.retention_days} 天` : "系统默认"}
                      </div>
                    </div>
                    <Button
                      size="small"
                      block
                      type={isCurrent ? "default" : "primary"}
                      disabled={actionState.disabled}
                      onClick={() => void handleSubscribe(p)}
                    >
                      {actionState.label}
                    </Button>
                  </Card>
                </Col>
              );
            })}
          </Row>
          <Table
            size="small"
            rowKey="id"
            loading={plansQuery.query.isLoading}
            dataSource={plans}
            pagination={false}
            columns={[
              {
                title: "套餐",
                render: (_: unknown, p: BillingPlanRecord) => (
                  <div>
                    <strong>{p.name}</strong> <code>({p.slug})</code>
                    <div style={{ fontSize: 12, color: "#8c8c8c" }}>{p.description || "-"}</div>
                  </div>
                ),
              },
              {
                title: "月费",
                dataIndex: "price_cents_monthly",
                render: (v: number) => formatCentsUsd(v),
              },
              {
                title: "额外赠送额度",
                dataIndex: "monthly_credits_micros",
                render: (v: number) => formatMicrosUsd(v),
              },
              {
                title: "最终获得余额（套餐+赠送）",
                render: (_: unknown, p: BillingPlanRecord) => {
                  const creditBreakdown = computePlanCreditBreakdown(p);
                  return (
                    <div>
                      <strong>{formatMicrosUsd(creditBreakdown.totalMicros)}</strong>
                      {creditBreakdown.totalMicros > 0 && (
                        <div style={{ fontSize: 12, color: "#8c8c8c" }}>
                          {formatMicrosUsd(creditBreakdown.priceMicros)} + {formatMicrosUsd(creditBreakdown.bonusMicros)}
                        </div>
                      )}
                    </div>
                  );
                },
              },
              {
                title: "RPM / TPM / 并发",
                render: (_: unknown, p: BillingPlanRecord) =>
                  `${p.rpm_limit} / ${formatNumber(p.tpm_limit)} / ${p.max_concurrent_runs}`,
              },
              {
                title: "操作",
                render: (_: unknown, p: BillingPlanRecord) => {
                  const isCurrent = subscription?.plan?.slug === p.slug;
                  const actionState = resolvePlanActionState({
                    isPlatformAdmin,
                    isCurrent,
                    priceCentsMonthly: p.price_cents_monthly,
                    verifiedPaymentRequired: Boolean(wallet?.verified_payment_required),
                    anyOnlinePaymentEnabled,
                  });
                  return (
                    <Button
                      size="small"
                      type={isCurrent ? "default" : "primary"}
                      disabled={actionState.disabled}
                      onClick={() => void handleSubscribe(p)}
                    >
                      {actionState.label}
                    </Button>
                  );
                },
              },
            ]}
          />
        </Card>

        <Row gutter={[16, 16]}>
          <Col xs={24} lg={12}>
            <Card
              title="多维用量分析 (/v1/usage/analytics)"
              extra={
                <Space wrap size={6}>
                  <Segmented
                    size="small"
                    value={groupBy}
                    onChange={(v) => setGroupBy(v as "day" | "agent" | "model")}
                    options={[
                      { label: "按天", value: "day" },
                      { label: "按 Agent", value: "agent" },
                      { label: "按模型", value: "model" },
                    ]}
                  />
                  <Segmented
                    size="small"
                    value={analyticsView}
                    onChange={(v) => setAnalyticsView(v as "chart" | "table")}
                    options={[
                      { label: "图表", value: "chart" },
                      { label: "表格", value: "table" },
                    ]}
                  />
                  <Dropdown
                    menu={{
                      items: [
                        { key: "csv", label: "导出 CSV", onClick: () => exportAnalytics("csv") },
                        { key: "json", label: "导出 JSON", onClick: () => exportAnalytics("json") },
                      ],
                    }}
                  >
                    <Button size="small" icon={<DownloadOutlined />} disabled={breakdownRows.length === 0}>
                      导出
                    </Button>
                  </Dropdown>
                </Space>
              }
            >
              {analyticsView === "chart" ? (
                <Space direction="vertical" style={{ width: "100%" }} size={12}>
                  <Segmented
                    size="small"
                    value={analyticsMetric}
                    onChange={(v) =>
                      setAnalyticsMetric(v as "total_tokens" | "cost_usd_micros" | "runs")
                    }
                    options={[
                      { label: "Tokens", value: "total_tokens" },
                      { label: "费用", value: "cost_usd_micros" },
                      { label: "Runs", value: "runs" },
                    ]}
                  />
                  {groupBy === "day" ? (
                    <TrendAreaChart
                      data={breakdownRows.map((row) => ({
                        label: row.key,
                        value: Number(row[analyticsMetric] ?? 0),
                        detail: `Runs: ${row.runs} · Tokens: ${formatNumber(row.total_tokens)} · ${formatMicrosUsd(row.cost_usd_micros)}`,
                      }))}
                      height={220}
                      valueFormatter={metricFormatter}
                    />
                  ) : (
                    <HorizontalBarChart
                      data={breakdownRows.map((row) => ({
                        label: row.key,
                        value: Number(row[analyticsMetric] ?? 0),
                      }))}
                      valueFormatter={metricFormatter}
                    />
                  )}
                </Space>
              ) : (
                <Table
                  size="small"
                  rowKey="key"
                  loading={analyticsQuery.query.isLoading}
                  dataSource={breakdownRows}
                  pagination={{ pageSize: 8 }}
                  columns={[
                    { title: "维度", dataIndex: "key", render: (v: string) => <code>{v}</code> },
                    { title: "Runs", dataIndex: "runs" },
                    {
                      title: "Tokens",
                      dataIndex: "total_tokens",
                      render: (v: number) => formatNumber(v),
                    },
                    {
                      title: "费用",
                      dataIndex: "cost_usd_micros",
                      render: (v: number) => formatMicrosUsd(v),
                    },
                  ]}
                />
              )}
            </Card>
          </Col>

          <Col xs={24} lg={12}>
            <Card
              title="钱包账本流水 (/v1/billing/ledger)"
              extra={
                <Dropdown
                  menu={{
                    items: [
                      { key: "csv", label: "导出 CSV", onClick: () => exportLedger("csv") },
                      { key: "json", label: "导出 JSON", onClick: () => exportLedger("json") },
                    ],
                  }}
                >
                  <Button size="small" icon={<DownloadOutlined />} disabled={ledger.length === 0}>
                    导出
                  </Button>
                </Dropdown>
              }
            >
              <Table
                size="small"
                rowKey="id"
                loading={ledgerQuery.query.isLoading}
                dataSource={ledger}
                pagination={{ pageSize: 8 }}
                columns={[
                  { title: "类型", dataIndex: "entry_type", render: (v: string) => <Tag>{v}</Tag> },
                  {
                    title: "金额",
                    dataIndex: "amount_micros",
                    render: (v: number) => formatMicrosUsd(v),
                  },
                  {
                    title: "余额",
                    dataIndex: "balance_after_micros",
                    render: (v: number) => formatMicrosUsd(v),
                  },
                  { title: "说明", dataIndex: "description", render: (v: string | null) => v || "-" },
                  { title: "时间", dataIndex: "created_at", render: (v: string) => formatDateTime(v) },
                ]}
              />
            </Card>
          </Col>
        </Row>

        <Card title="支付订单记录 (/v1/billing/orders)">
          <Table
            size="small"
            rowKey="id"
            loading={ordersQuery.query.isLoading}
            dataSource={orders}
            pagination={{ pageSize: 8 }}
            columns={[
              { title: "订单号", dataIndex: "order_no", render: (v: string) => <code>{v}</code> },
              {
                title: "渠道",
                dataIndex: "provider",
                render: (v: string) => (
                  <Tag color={v === "wechat_pay" ? "green" : v === "alipay" ? "blue" : "purple"}>
                    {v === "wechat_pay" ? "微信支付" : v === "alipay" ? "支付宝" : "Stripe"}
                  </Tag>
                ),
              },
              {
                title: "类型",
                render: (_: unknown, o: PaymentOrderRecord) =>
                  o.kind === "subscription"
                    ? `订阅 (${o.plan_slug || "-"})`
                    : `充值 (${formatMicrosUsd(o.amount_micros)})`,
              },
              {
                title: "金额",
                render: (_: unknown, o: PaymentOrderRecord) =>
                  o.currency === "CNY"
                    ? `¥${(o.pay_amount_cny_fen / 100).toFixed(2)} (${formatCentsUsd(o.display_amount_usd_cents)})`
                    : formatCentsUsd(o.display_amount_usd_cents),
              },
              {
                title: "状态",
                dataIndex: "status",
                render: (v: string) => <StatusTag value={v} />,
              },
              { title: "创建时间", dataIndex: "created_at", render: (v: string) => formatDateTime(v) },
              {
                title: "操作",
                render: (_: unknown, o: PaymentOrderRecord) =>
                  o.status === "paying" || o.status === "pending" ? (
                    <Button
                      size="small"
                      loading={syncingOrderNo === o.order_no}
                      onClick={() => void handleSyncOrder(o.order_no)}
                    >
                      同步状态
                    </Button>
                  ) : null,
              },
            ]}
          />
        </Card>
      </Space>

      <Modal
        title={checkoutTarget ? `在线收银台 — ${checkoutTarget.title}` : "在线收银台"}
        open={checkoutOpen}
        onCancel={() => {
          setCheckoutOpen(false);
          setActiveOrder(null);
        }}
        footer={null}
        width={480}
      >
        {checkoutTarget && !activeOrder && (
          <Space direction="vertical" size={16} style={{ width: "100%" }}>
            <Descriptions size="small" column={1} bordered>
              <Descriptions.Item label="应付美元金额">
                <strong>{formatCentsUsd(checkoutTarget.amountCents)}</strong>
              </Descriptions.Item>
              <Descriptions.Item label={`折合人民币（汇率 ${fxRate}）`}>
                <strong style={{ color: "#cf1322" }}>
                  ¥{(Math.max(1, Math.ceil(checkoutTarget.amountCents * fxRate)) / 100).toFixed(2)}
                </strong>
              </Descriptions.Item>
              {checkoutTarget.kind === "subscription" && checkoutTarget.plan && (() => {
                const creditBreakdown = computePlanCreditBreakdown(checkoutTarget.plan);
                return (
                  <Descriptions.Item label="开通后获得余额">
                    <strong style={{ color: "#1677ff" }}>
                      {formatMicrosUsd(creditBreakdown.totalMicros)}
                    </strong>
                    <span style={{ color: "#8c8c8c", marginLeft: 6, fontSize: 12 }}>
                      （套餐 {formatMicrosUsd(creditBreakdown.priceMicros)} + 额外赠送 {formatMicrosUsd(creditBreakdown.bonusMicros)}）
                    </span>
                  </Descriptions.Item>
                );
              })()}
            </Descriptions>

            <div>
              <div style={{ marginBottom: 8, fontWeight: 500 }}>选择支付方式：</div>
              <Radio.Group
                value={selectedProvider}
                onChange={(e) => setSelectedProvider(e.target.value)}
                style={{ width: "100%" }}
              >
                <Space direction="vertical" style={{ width: "100%" }}>
                  <Radio value="wechat_pay" disabled={!wechatPayReady}>
                    微信支付（Native 扫码）
                    {!wechatPayReady && <Tag style={{ marginLeft: 8 }}>未配置</Tag>}
                  </Radio>
                  <Radio value="alipay" disabled={!alipayReady}>
                    支付宝（电脑网站支付 RSA2）
                    {!alipayReady && <Tag style={{ marginLeft: 8 }}>未配置</Tag>}
                  </Radio>
                  <Radio value="stripe" disabled={!stripeReady}>
                    Stripe（国际信用卡 / 钱包）
                    {!stripeReady && <Tag style={{ marginLeft: 8 }}>未配置</Tag>}
                  </Radio>
                </Space>
              </Radio.Group>
            </div>

            <Button
              type="primary"
              block
              size="large"
              loading={creatingOrder}
              disabled={
                (selectedProvider === "wechat_pay" && !wechatPayReady) ||
                (selectedProvider === "alipay" && !alipayReady) ||
                (selectedProvider === "stripe" && !stripeReady)
              }
              onClick={() => void handleCreateOrder()}
            >
              确认创建订单并支付
            </Button>
          </Space>
        )}

        {activeOrder && (
          <Space direction="vertical" size={14} style={{ width: "100%", textAlign: "center" }}>
            <div>
              <Typography.Text type="secondary">订单号：</Typography.Text>
              <code>{activeOrder.order_no}</code>
            </div>
            <div style={{ fontSize: 18, fontWeight: 600 }}>
              {activeOrder.currency === "CNY"
                ? `¥${(activeOrder.pay_amount_cny_fen / 100).toFixed(2)}`
                : formatCentsUsd(activeOrder.display_amount_usd_cents)}
            </div>
            {activeOrder.provider === "wechat_pay" && activeOrder.qr_code_url && (
              <div style={{ display: "flex", justifyContent: "center", padding: 8 }}>
                <QRCode value={activeOrder.qr_code_url} size={220} />
              </div>
            )}
            {activeOrder.provider === "wechat_pay" && (
              <Typography.Text type="secondary">
                请使用微信扫一扫完成支付，系统每 3 秒自动同步状态。
              </Typography.Text>
            )}
            {activeOrder.provider === "alipay" && activeOrder.checkout_url && (
              <Space direction="vertical" style={{ width: "100%" }}>
                <Typography.Text type="secondary">
                  已为您在新标签页打开支付宝收银台，如未弹出请点击下方按钮：
                </Typography.Text>
                <Button
                  type="primary"
                  href={activeOrder.checkout_url}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  打开支付宝支付页面
                </Button>
              </Space>
            )}
            <Space style={{ justifyContent: "center" }}>
              <Button
                loading={syncingOrderNo === activeOrder.order_no}
                onClick={() => void handleSyncOrder(activeOrder.order_no)}
              >
                已完成支付，刷新状态
              </Button>
            </Space>
          </Space>
        )}
      </Modal>

      <Modal
        title="创建自定义全局套餐 (POST /v1/platform/plans)"
        open={planModalOpen}
        onOk={() => planForm.submit()}
        onCancel={() => setPlanModalOpen(false)}
        confirmLoading={createPlanMutation.isPending}
      >
        <Form
          form={planForm}
          layout="vertical"
          initialValues={{
            price_cents_monthly: 9900,
            monthly_credits_micros: 100_000_000,
            rpm_limit: 500,
            tpm_limit: 2_000_000,
            max_concurrent_runs: 50,
            storage_quota_bytes: 2_147_483_648,
            monthly_token_limit: 50_000_000,
          }}
          onFinish={handleCreateCustomPlan}
        >
          <Form.Item name="slug" label="Slug" rules={[{ required: true }]}>
            <Input placeholder="team-plus" />
          </Form.Item>
          <Form.Item name="name" label="名称" rules={[{ required: true }]}>
            <Input placeholder="Team Plus" />
          </Form.Item>
          <Form.Item name="description" label="描述">
            <Input />
          </Form.Item>
          <Space wrap>
            <Form.Item name="price_cents_monthly" label="月费(cents)">
              <InputNumber min={0} />
            </Form.Item>
            <Form.Item
              name="monthly_credits_micros"
              label="额外赠送额度(micros)"
              extra="开通或续期该套餐后，用户钱包最终获得余额 = 套餐价格 + 额外赠送额度"
            >
              <InputNumber min={0} />
            </Form.Item>
            <Form.Item name="rpm_limit" label="RPM">
              <InputNumber min={1} />
            </Form.Item>
            <Form.Item name="tpm_limit" label="TPM">
              <InputNumber min={1} />
            </Form.Item>
            <Form.Item name="max_concurrent_runs" label="并发 Run">
              <InputNumber min={1} />
            </Form.Item>
            <Form.Item name="max_apps" label="最大 App 数 (0=不限)">
              <InputNumber min={0} />
            </Form.Item>
            <Form.Item name="monthly_run_limit" label="月 Run 上限 (0=不限)">
              <InputNumber min={0} />
            </Form.Item>
            <Form.Item name="retention_days" label="事件留存天 (0=默认)">
              <InputNumber min={0} />
            </Form.Item>
            <Form.Item name="sandbox_minutes_monthly" label="月沙箱分钟 (0=不限)">
              <InputNumber min={0} />
            </Form.Item>
          </Space>
        </Form>
      </Modal>

      <Modal
        title={`编辑全局套餐：${editingPlan?.slug || ""} (PATCH /v1/platform/plans/{slug})`}
        open={Boolean(editingPlan)}
        onOk={() => editPlanForm.submit()}
        onCancel={() => setEditingPlan(null)}
        confirmLoading={savingPlanEdit}
        width={640}
      >
        <Form form={editPlanForm} layout="vertical" onFinish={(v) => void handleUpdatePlan(v)}>
          <Form.Item name="name" label="名称" rules={[{ required: true }]}>
            <Input />
          </Form.Item>
          <Form.Item name="description" label="描述">
            <Input />
          </Form.Item>
          <Space wrap>
            <Form.Item name="price_cents_monthly" label="月费(cents)">
              <InputNumber min={0} />
            </Form.Item>
            <Form.Item
              name="monthly_credits_micros"
              label="额外赠送额度(micros)"
              extra="开通或续期该套餐后，用户钱包最终获得余额 = 套餐价格 + 额外赠送额度"
            >
              <InputNumber min={0} />
            </Form.Item>
            <Form.Item name="rpm_limit" label="RPM">
              <InputNumber min={1} />
            </Form.Item>
            <Form.Item name="tpm_limit" label="TPM">
              <InputNumber min={1} />
            </Form.Item>
            <Form.Item name="max_concurrent_runs" label="并发 Run">
              <InputNumber min={1} />
            </Form.Item>
            <Form.Item name="storage_quota_bytes" label="存储上限(bytes)">
              <InputNumber min={0} />
            </Form.Item>
            <Form.Item name="max_apps" label="最大 App 数 (0=不限)">
              <InputNumber min={0} />
            </Form.Item>
            <Form.Item name="monthly_run_limit" label="月 Run 上限 (0=不限)">
              <InputNumber min={0} />
            </Form.Item>
            <Form.Item name="retention_days" label="事件留存天 (0=默认)">
              <InputNumber min={0} />
            </Form.Item>
            <Form.Item name="sandbox_minutes_monthly" label="月沙箱分钟 (0=不限)">
              <InputNumber min={0} />
            </Form.Item>
          </Space>
        </Form>
      </Modal>
    </RequireActiveApp>
  );
}
