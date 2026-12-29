import { useState } from "react";
import {
  DeleteOutlined,
  EditOutlined,
  PlusOutlined,
  ReloadOutlined,
  SafetyCertificateOutlined,
  SyncOutlined,
  ThunderboltOutlined,
} from "@ant-design/icons";
import { useCustom } from "@refinedev/core";
import {
  Alert,
  Button,
  Card,
  Collapse,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Select,
  Space,
  Switch,
  Table,
  Tabs,
  Tag,
  Typography,
  message,
} from "antd";
import { useNavigate } from "react-router";
import { RequireActiveApp } from "../../components/RequireActiveApp";
import { StatusTag } from "../../components/StatusTag";
import { apiRequest } from "../../lib/apiClient";
import { getCustomList } from "../../lib/refineHelpers";
import { useAuthSession } from "../../lib/useAuthSession";
import type {
  CredentialRecord,
  MediaGatewayProbeResponse,
  MediaGatewayRecord,
  MediaModelRecord,
  MediaPricingRuleRecord,
} from "../../types/api";

const GATEWAY_PROVIDER_OPTIONS = [
  { label: "OpenAI 兼容生图（自动识别同步 / 异步）(openai_images)", value: "openai_images" },
  { label: "异步视频任务 /videos/generations（APIMart 等）(openai_async_videos)", value: "openai_async_videos" },
  { label: "OpenAI 官方视频 /videos（Sora / LiteLLM）(openai_videos)", value: "openai_videos" },
  { label: "APIMart 兼容别名 (apimart_video)", value: "apimart_video" },
];

const VENDOR_PRESETS: Record<
  string,
  { label: string; api_base: string; credential_provider: string; video_provider?: string }
> = {
  apimart: {
    label: "APIMart 兼容异步协议（填网关域名）",
    api_base: "",
    credential_provider: "openai_async_videos",
    video_provider: "openai_async_videos",
  },
  openai: {
    label: "OpenAI 官方（Images + /v1/videos）",
    api_base: "https://api.openai.com/v1",
    credential_provider: "openai_videos",
    video_provider: "openai_videos",
  },
  hubway: {
    label: "OpenAI Images 兼容中转（填自己域名）",
    api_base: "",
    credential_provider: "openai_images",
  },
  custom: {
    label: "其他未知中转站（填 URL 后点一键探测）",
    api_base: "",
    credential_provider: "openai_images",
  },
};

export function AppMediaPage() {
  const session = useAuthSession();
  const navigate = useNavigate();
  const activeAppId = session.activeApp?.id;

  const [modelModalOpen, setModelModalOpen] = useState(false);
  const [editingModel, setEditingModel] = useState<MediaModelRecord | null>(null);
  const [pricingModalOpen, setPricingModalOpen] = useState(false);
  const [editingPricing, setEditingPricing] = useState<MediaPricingRuleRecord | null>(null);
  const [gatewayModalOpen, setGatewayModalOpen] = useState(false);
  const [editingGateway, setEditingGateway] = useState<MediaGatewayRecord | null>(null);
  const [syncModalOpen, setSyncModalOpen] = useState(false);
  const [syncing, setSyncing] = useState(false);
  const [probingGateway, setProbingGateway] = useState(false);
  const [probeResult, setProbeResult] = useState<MediaGatewayProbeResponse | null>(null);

  const [modelForm] = Form.useForm();
  const [pricingForm] = Form.useForm();
  const [gatewayForm] = Form.useForm();
  const [syncForm] = Form.useForm();

  const modelsQuery = useCustom<MediaModelRecord[]>({
    url: "/v1/apps/media/models",
    method: "get",
    queryOptions: { enabled: Boolean(activeAppId) },
  });

  const pricingQuery = useCustom<MediaPricingRuleRecord[]>({
    url: "/v1/apps/media/pricing",
    method: "get",
    queryOptions: { enabled: Boolean(activeAppId) },
  });

  const gatewaysQuery = useCustom<MediaGatewayRecord[]>({
    url: "/v1/apps/media/gateways",
    method: "get",
    queryOptions: { enabled: Boolean(activeAppId) },
  });

  const credentialsQuery = useCustom<CredentialRecord[]>({
    url: "/v1/credentials",
    method: "get",
    queryOptions: { enabled: Boolean(activeAppId) },
  });

  const models = getCustomList(modelsQuery);
  const pricingRules = getCustomList(pricingQuery);
  const gateways = getCustomList(gatewaysQuery);
  const credentials = getCustomList(credentialsQuery);

  const refreshAll = () => {
    void modelsQuery.query.refetch();
    void pricingQuery.query.refetch();
    void gatewaysQuery.query.refetch();
    void credentialsQuery.query.refetch();
  };

  const credentialProviderOptions = Array.from(
    new Set([
      "openai_images",
      "openai_async_videos",
      "openai_videos",
      "apimart_video",
      ...credentials.map((c) => c.provider),
    ]),
  ).map((p) => ({ label: p, value: p }));

  const modelKeyOptions = Array.from(new Set(models.map((m) => m.model_key))).map((k) => ({
    label: k,
    value: k,
  }));

  const openModelModal = (record?: MediaModelRecord) => {
    setEditingModel(record || null);
    if (record) {
      modelForm.setFieldsValue({
        model_key: record.model_key,
        modality: record.modality,
        display_name: record.display_name,
        description: record.description || "",
        sort_order: record.sort_order,
        is_active: record.is_active,
      });
    } else {
      modelForm.resetFields();
      modelForm.setFieldsValue({ modality: "image", sort_order: 100, is_active: true });
    }
    setModelModalOpen(true);
  };

  const handleSaveModel = async (values: {
    model_key: string;
    modality: "image" | "video";
    display_name: string;
    description?: string;
    sort_order: number;
    is_active: boolean;
  }) => {
    try {
      if (editingModel && editingModel.scope === "app") {
        await apiRequest(`/v1/apps/media/models/${encodeURIComponent(editingModel.model_key)}`, {
          method: "PATCH",
          plane: "app",
          json: {
            display_name: values.display_name,
            description: values.description || null,
            sort_order: values.sort_order,
            is_active: values.is_active,
          },
        });
      } else {
        await apiRequest("/v1/apps/media/models", {
          method: "POST",
          plane: "app",
          json: values,
        });
      }
      message.success("本应用私有媒体模型已保存");
      setModelModalOpen(false);
      refreshAll();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "保存模型失败");
    }
  };

  const handleDeleteModel = async (modelKey: string) => {
    try {
      await apiRequest(`/v1/apps/media/models/${encodeURIComponent(modelKey)}`, {
        method: "DELETE",
        plane: "app",
      });
      message.success("已删除私有模型及其私有定价/网关绑定");
      refreshAll();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "删除失败");
    }
  };

  const openPricingModal = (record?: MediaPricingRuleRecord) => {
    const isEdit = Boolean(record && record.scope === "app");
    setEditingPricing(isEdit ? record! : null);
    if (record) {
      pricingForm.setFieldsValue({
        model_key: record.model_key,
        billing_mode: record.billing_mode,
        resolution: record.resolution,
        quality: record.quality,
        credits_per_unit: record.credits_per_unit,
        is_active: record.is_active,
      });
    } else {
      pricingForm.resetFields();
      pricingForm.setFieldsValue({
        billing_mode: "per_image",
        resolution: "*",
        quality: "*",
        credits_per_unit: 10,
        is_active: true,
      });
    }
    setPricingModalOpen(true);
  };

  const handleSavePricing = async (values: {
    model_key: string;
    billing_mode: "per_image" | "per_second" | "fixed";
    resolution: string;
    quality: string;
    credits_per_unit: number;
    is_active: boolean;
  }) => {
    try {
      if (editingPricing) {
        await apiRequest(`/v1/apps/media/pricing/${encodeURIComponent(editingPricing.id)}`, {
          method: "PATCH",
          plane: "app",
          json: {
            credits_per_unit: values.credits_per_unit,
            is_active: values.is_active,
          },
        });
      } else {
        await apiRequest("/v1/apps/media/pricing", {
          method: "POST",
          plane: "app",
          json: values,
        });
      }
      message.success("本应用定价覆盖已保存");
      setPricingModalOpen(false);
      refreshAll();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "保存定价失败");
    }
  };

  const handleDeletePricing = async (ruleId: string) => {
    try {
      await apiRequest(`/v1/apps/media/pricing/${encodeURIComponent(ruleId)}`, {
        method: "DELETE",
        plane: "app",
      });
      message.success("已删除本应用定价覆盖");
      refreshAll();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "删除失败");
    }
  };

  const openGatewayModal = (record?: MediaGatewayRecord) => {
    const isEdit = Boolean(record && record.scope === "app");
    setEditingGateway(isEdit ? record! : null);
    setProbeResult(null);
    if (record) {
      gatewayForm.setFieldsValue({
        vendor_preset: undefined,
        model_key: record.model_key,
        gateway_provider: record.gateway_provider,
        upstream_model_name: record.upstream_model_name,
        api_base: record.scope === "app" ? record.api_base || "" : "",
        credential_provider: record.credential_provider || record.gateway_provider,
        priority: record.priority,
        weight: record.weight,
        adapter_config_json:
          record.adapter_config && Object.keys(record.adapter_config).length > 0
            ? JSON.stringify(record.adapter_config, null, 2)
            : "",
        is_active: record.is_active,
      });
    } else {
      gatewayForm.resetFields();
      gatewayForm.setFieldsValue({
        gateway_provider: "openai_images",
        credential_provider: "openai_images",
        priority: 100,
        weight: 100,
        adapter_config_json: "",
        is_active: true,
      });
    }
    setGatewayModalOpen(true);
  };

  const handleApplyVendorPreset = (presetKey: string) => {
    const preset = VENDOR_PRESETS[presetKey];
    if (!preset) return;
    if (preset.api_base) {
      gatewayForm.setFieldValue("api_base", preset.api_base);
    }
    gatewayForm.setFieldValue("credential_provider", preset.credential_provider);
    const currentModelKey = String(gatewayForm.getFieldValue("model_key") || "");
    const modelMeta = models.find((m) => m.model_key === currentModelKey);
    if (modelMeta?.modality === "video" && preset.video_provider) {
      gatewayForm.setFieldValue("gateway_provider", preset.video_provider);
    } else if (modelMeta?.modality === "image") {
      gatewayForm.setFieldValue("gateway_provider", "openai_images");
    } else if (preset.video_provider) {
      gatewayForm.setFieldValue("gateway_provider", preset.video_provider);
    }
  };

  const handleProbeGateway = async () => {
    const values = gatewayForm.getFieldsValue();
    const currentModelKey = String(values.model_key || "");
    const modelMeta = models.find((m) => m.model_key === currentModelKey);
    const modality = modelMeta?.modality || "all";
    setProbingGateway(true);
    try {
      const res = await apiRequest<MediaGatewayProbeResponse>(
        "/v1/apps/media/gateways/probe",
        {
          method: "POST",
          plane: "app",
          json: {
            credential_provider: values.credential_provider || undefined,
            api_base: values.api_base?.trim() || undefined,
            modality,
          },
        },
      );
      setProbeResult(res);
      if (modality === "image") {
        gatewayForm.setFieldValue("gateway_provider", res.recommended_image_provider);
      } else if (res.recommended_video_provider) {
        gatewayForm.setFieldValue("gateway_provider", res.recommended_video_provider);
      }
      if (!values.api_base?.trim() && res.api_base) {
        gatewayForm.setFieldValue("api_base", res.api_base);
      }
      if (res.ok) {
        message.success(res.summary);
      } else {
        message.warning(res.summary);
      }
    } catch (err) {
      message.error(err instanceof Error ? err.message : "协议探测失败");
    } finally {
      setProbingGateway(false);
    }
  };

  const handleSaveGateway = async (values: {
    model_key: string;
    gateway_provider: string;
    upstream_model_name: string;
    api_base?: string;
    credential_provider?: string;
    priority: number;
    weight: number;
    adapter_config_json?: string;
    is_active: boolean;
  }) => {
    let adapterConfig: Record<string, unknown> = {};
    if (values.adapter_config_json?.trim()) {
      try {
        adapterConfig = JSON.parse(values.adapter_config_json) as Record<string, unknown>;
      } catch {
        message.error("高级字段映射 (adapter_config) JSON 格式无效");
        return;
      }
    }
    try {
      if (editingGateway) {
        await apiRequest(`/v1/apps/media/gateways/${encodeURIComponent(editingGateway.id)}`, {
          method: "PATCH",
          plane: "app",
          json: {
            upstream_model_name: values.upstream_model_name,
            api_base: values.api_base?.trim() || "",
            credential_provider: values.credential_provider?.trim() || undefined,
            priority: values.priority,
            weight: values.weight,
            adapter_config: adapterConfig,
            is_active: values.is_active,
          },
        });
      } else {
        await apiRequest("/v1/apps/media/gateways", {
          method: "POST",
          plane: "app",
          json: {
            model_key: values.model_key,
            gateway_provider: values.gateway_provider,
            upstream_model_name: values.upstream_model_name,
            api_base: values.api_base?.trim() || undefined,
            credential_provider: values.credential_provider?.trim() || undefined,
            priority: values.priority,
            weight: values.weight,
            adapter_config: adapterConfig,
            is_active: values.is_active,
          },
        });
      }
      message.success("本应用私有网关绑定已保存");
      setGatewayModalOpen(false);
      refreshAll();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "保存网关绑定失败");
    }
  };

  const handleDeleteGateway = async (bindingId: string) => {
    try {
      await apiRequest(`/v1/apps/media/gateways/${encodeURIComponent(bindingId)}`, {
        method: "DELETE",
        plane: "app",
      });
      message.success("已删除私有网关绑定");
      refreshAll();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "删除失败");
    }
  };

  const handleResetGatewayHealth = async (bindingId: string) => {
    try {
      await apiRequest(`/v1/apps/media/gateways/${encodeURIComponent(bindingId)}/reset-health`, {
        method: "POST",
        plane: "app",
      });
      message.success("已重置该网关熔断冷却状态");
      refreshAll();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "重置熔断失败");
    }
  };

  const handleSyncOpenAI = async (values: {
    credential_provider: string;
    api_base?: string;
    api_key?: string;
    default_credits_per_image: number;
    register_missing: boolean;
  }) => {
    setSyncing(true);
    try {
      const res = await apiRequest<{
        discovered_models: string[];
        registered_models: string[];
      }>("/v1/apps/media/gateways/sync-openai-models", {
        method: "POST",
        plane: "app",
        json: {
          credential_provider: values.credential_provider,
          api_base: values.api_base?.trim() || undefined,
          api_key: values.api_key?.trim() || undefined,
          default_credits_per_image: values.default_credits_per_image,
          register_missing: values.register_missing,
        },
      });
      message.success(
        `发现 ${res.discovered_models.length} 个模型，已注册 ${res.registered_models.length} 个本应用私有模型`,
      );
      setSyncModalOpen(false);
      syncForm.resetFields();
      refreshAll();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "同步模型失败");
    } finally {
      setSyncing(false);
    }
  };

  return (
    <RequireActiveApp>
      <Space direction="vertical" size={16} style={{ width: "100%" }}>
        <Alert
          type="info"
          showIcon
          message="本应用私有媒体网关与多网关容灾（强制 BYOK 隔离）"
          description="您可以为当前应用接入多个自有图片/视频中转网关（同一 Model Key 可绑定多条不同 API Base 或 BYOK 凭据的网关记录，按优先级数值从小到大自动故障切换与冷却熔断）。私有网关绑定强制使用本应用在「BYOK 模型密钥」中配置的凭据，绝不消耗平台应用信用钱包，也对其他租户完全不可见。"
          action={
            <Button
              size="small"
              icon={<SafetyCertificateOutlined />}
              onClick={() => navigate("/credentials")}
            >
              管理 BYOK 密钥
            </Button>
          }
        />

        <Card
          title="媒体网关与模型 (/v1/apps/media/*)"
          extra={
            <Space>
              <Button icon={<SyncOutlined />} onClick={() => setSyncModalOpen(true)}>
                从我的图像网关同步模型
              </Button>
              <Button icon={<ReloadOutlined />} onClick={refreshAll}>
                刷新
              </Button>
            </Space>
          }
        >
          <Tabs
            items={[
              {
                key: "models",
                label: `媒体模型 (${models.length})`,
                children: (
                  <Space direction="vertical" style={{ width: "100%" }}>
                    <Button
                      type="primary"
                      size="small"
                      icon={<PlusOutlined />}
                      onClick={() => openModelModal()}
                    >
                      新增私有模型
                    </Button>
                    <Table
                      size="small"
                      rowKey="id"
                      loading={modelsQuery.query.isLoading}
                      dataSource={models}
                      columns={[
                        {
                          title: "归属",
                          dataIndex: "scope",
                          render: (v: string) =>
                            v === "app" ? (
                              <Tag color="green">本应用私有</Tag>
                            ) : (
                              <Tag color="blue">平台内置</Tag>
                            ),
                        },
                        {
                          title: "Model Key",
                          dataIndex: "model_key",
                          render: (v: string) => <code>{v}</code>,
                        },
                        {
                          title: "模态",
                          dataIndex: "modality",
                          render: (v: string) => (
                            <Tag color={v === "video" ? "purple" : "cyan"}>{v}</Tag>
                          ),
                        },
                        { title: "展示名称", dataIndex: "display_name" },
                        {
                          title: "状态",
                          dataIndex: "is_active",
                          render: (v: boolean) => <StatusTag value={v ? "active" : "disabled"} />,
                        },
                        {
                          title: "操作",
                          render: (_: unknown, r: MediaModelRecord) =>
                            r.scope === "app" ? (
                              <Space size="small">
                                <Button
                                  size="small"
                                  icon={<EditOutlined />}
                                  onClick={() => openModelModal(r)}
                                >
                                  编辑
                                </Button>
                                <Popconfirm
                                  title={`确认删除私有模型 ${r.model_key}？将同时清理该模型的私有定价和绑定`}
                                  onConfirm={() => void handleDeleteModel(r.model_key)}
                                >
                                  <Button size="small" danger icon={<DeleteOutlined />}>
                                    删除
                                  </Button>
                                </Popconfirm>
                              </Space>
                            ) : (
                              <Button
                                size="small"
                                onClick={() => openGatewayModal({
                                  id: "",
                                  model_key: r.model_key,
                                  gateway_provider: r.modality === "video" ? "openai_async_videos" : "openai_images",
                                  upstream_model_name: r.model_key,
                                  credential_provider: r.modality === "video" ? "openai_async_videos" : "openai_images",
                                  priority: 100,
                                  weight: 100,
                                  upstream_cost_spec: {},
                                  is_active: true,
                                })}
                              >
                                绑自有网关
                              </Button>
                            ),
                        },
                      ]}
                    />
                  </Space>
                ),
              },
              {
                key: "gateways",
                label: `上游网关绑定 (${gateways.length})`,
                children: (
                  <Space direction="vertical" style={{ width: "100%" }}>
                    <Button
                      type="primary"
                      size="small"
                      icon={<PlusOutlined />}
                      onClick={() => openGatewayModal()}
                    >
                      新增私有网关绑定
                    </Button>
                    <Table
                      size="small"
                      rowKey="id"
                      loading={gatewaysQuery.query.isLoading}
                      dataSource={gateways}
                      columns={[
                        {
                          title: "归属",
                          dataIndex: "scope",
                          render: (v: string) =>
                            v === "app" ? (
                              <Tag color="green">本应用私有</Tag>
                            ) : (
                              <Tag color="blue">平台默认</Tag>
                            ),
                        },
                        {
                          title: "Model Key",
                          dataIndex: "model_key",
                          render: (v: string) => <code>{v}</code>,
                        },
                        {
                          title: "协议",
                          dataIndex: "gateway_provider",
                          render: (v: string) => <Tag color="geekblue">{v}</Tag>,
                        },
                        {
                          title: "上游模型名",
                          dataIndex: "upstream_model_name",
                          render: (v: string) => <code>{v}</code>,
                        },
                        {
                          title: "关联 BYOK 凭据",
                          dataIndex: "credential_provider",
                          render: (v: string | null) => (v ? <code>{v}</code> : "-"),
                        },
                        {
                          title: "API Base",
                          dataIndex: "api_base",
                          render: (v: string | null, r: MediaGatewayRecord) =>
                            r.scope === "app" ? (
                              v || <Typography.Text type="secondary">继承 BYOK 凭据</Typography.Text>
                            ) : (
                              <Typography.Text type="secondary">平台托管</Typography.Text>
                            ),
                        },
                        {
                          title: "优先级",
                          dataIndex: "priority",
                        },
                        {
                          title: "健康状态",
                          render: (_: unknown, g: MediaGatewayRecord) => {
                            if (g.scope !== "app") {
                              return <Typography.Text type="secondary">-</Typography.Text>;
                            }
                            const h = g.health;
                            if (h && h.status === "cooldown") {
                              return (
                                <Space size={4}>
                                  <Tag color="warning">
                                    冷却中 ({h.cooldown_remaining_seconds}s)
                                  </Tag>
                                  <Button
                                    size="small"
                                    type="link"
                                    style={{ padding: 0, height: "auto" }}
                                    onClick={() => void handleResetGatewayHealth(g.id)}
                                  >
                                    重置
                                  </Button>
                                </Space>
                              );
                            }
                            return <Tag color="success">健康</Tag>;
                          },
                        },
                        {
                          title: "操作",
                          render: (_: unknown, g: MediaGatewayRecord) =>
                            g.scope === "app" ? (
                              <Space size="small">
                                <Button
                                  size="small"
                                  icon={<PlusOutlined />}
                                  onClick={() =>
                                    openGatewayModal({
                                      id: "",
                                      app_id: g.app_id,
                                      scope: "app",
                                      model_key: g.model_key,
                                      gateway_provider: g.gateway_provider,
                                      upstream_model_name: g.upstream_model_name,
                                      api_base: "",
                                      credential_provider: g.credential_provider || g.gateway_provider,
                                      priority: (g.priority || 100) + 100,
                                      weight: g.weight || 100,
                                      upstream_cost_spec: {},
                                      is_active: true,
                                    })
                                  }
                                >
                                  添加备用
                                </Button>
                                <Button
                                  size="small"
                                  icon={<EditOutlined />}
                                  onClick={() => openGatewayModal(g)}
                                >
                                  编辑
                                </Button>
                                <Popconfirm
                                  title="确认删除此私有网关绑定？"
                                  onConfirm={() => void handleDeleteGateway(g.id)}
                                >
                                  <Button size="small" danger icon={<DeleteOutlined />}>
                                    删除
                                  </Button>
                                </Popconfirm>
                              </Space>
                            ) : (
                              <Typography.Text type="secondary">只读</Typography.Text>
                            ),
                        },
                      ]}
                    />
                  </Space>
                ),
              },
              {
                key: "pricing",
                label: `C 端积分定价 (${pricingRules.length})`,
                children: (
                  <Space direction="vertical" style={{ width: "100%" }}>
                    <Button
                      type="primary"
                      size="small"
                      icon={<PlusOutlined />}
                      onClick={() => openPricingModal()}
                    >
                      新增 / 覆盖本应用定价
                    </Button>
                    <Table
                      size="small"
                      rowKey="id"
                      loading={pricingQuery.query.isLoading}
                      dataSource={pricingRules}
                      columns={[
                        {
                          title: "归属",
                          dataIndex: "scope",
                          render: (v: string) =>
                            v === "app" ? (
                              <Tag color="green">本应用覆盖</Tag>
                            ) : (
                              <Tag color="blue">平台默认</Tag>
                            ),
                        },
                        {
                          title: "Model Key",
                          dataIndex: "model_key",
                          render: (v: string) => <code>{v}</code>,
                        },
                        {
                          title: "计费模式",
                          dataIndex: "billing_mode",
                          render: (v: string) => <Tag>{v}</Tag>,
                        },
                        { title: "分辨率", dataIndex: "resolution" },
                        { title: "画质", dataIndex: "quality" },
                        {
                          title: "单价（积分）",
                          dataIndex: "credits_per_unit",
                          render: (v: number) => <Typography.Text strong>{v}</Typography.Text>,
                        },
                        {
                          title: "操作",
                          render: (_: unknown, r: MediaPricingRuleRecord) =>
                            r.scope === "app" ? (
                              <Space size="small">
                                <Button
                                  size="small"
                                  icon={<EditOutlined />}
                                  onClick={() => openPricingModal(r)}
                                >
                                  编辑
                                </Button>
                                <Popconfirm
                                  title="确认删除本应用定价覆盖？"
                                  onConfirm={() => void handleDeletePricing(r.id)}
                                >
                                  <Button size="small" danger icon={<DeleteOutlined />}>
                                    恢复默认
                                  </Button>
                                </Popconfirm>
                              </Space>
                            ) : (
                              <Button size="small" onClick={() => openPricingModal(r)}>
                                覆盖定价
                              </Button>
                            ),
                        },
                      ]}
                    />
                  </Space>
                ),
              },
            ]}
          />
        </Card>
      </Space>

      <Modal
        title={editingModel ? `编辑私有模型 (${editingModel.model_key})` : "新增本应用私有媒体模型"}
        open={modelModalOpen}
        onOk={() => modelForm.submit()}
        onCancel={() => setModelModalOpen(false)}
      >
        <Form
          form={modelForm}
          layout="vertical"
          onFinish={(v) => void handleSaveModel(v)}
        >
          <Form.Item name="model_key" label="Model Key" rules={[{ required: true }]}>
            <Input disabled={Boolean(editingModel)} placeholder="my-flux-pro" />
          </Form.Item>
          <Form.Item name="modality" label="模态" rules={[{ required: true }]}>
            <Select
              disabled={Boolean(editingModel)}
              options={[
                { label: "image（生图）", value: "image" },
                { label: "video（生视频）", value: "video" },
              ]}
            />
          </Form.Item>
          <Form.Item name="display_name" label="展示名称" rules={[{ required: true }]}>
            <Input placeholder="My Flux Pro" />
          </Form.Item>
          <Form.Item name="description" label="描述">
            <Input />
          </Form.Item>
          <Space>
            <Form.Item name="sort_order" label="排序">
              <InputNumber min={1} />
            </Form.Item>
            <Form.Item name="is_active" label="启用" valuePropName="checked">
              <Switch />
            </Form.Item>
          </Space>
        </Form>
      </Modal>

      <Modal
        title={editingGateway ? "编辑私有网关绑定" : "新增本应用私有网关绑定"}
        open={gatewayModalOpen}
        onOk={() => gatewayForm.submit()}
        onCancel={() => setGatewayModalOpen(false)}
      >
        <Form
          form={gatewayForm}
          layout="vertical"
          onFinish={(v) => void handleSaveGateway(v)}
        >
          {!editingGateway && (
            <Form.Item name="vendor_preset" label="常见服务商预设（可选，不确定协议时直接选这里）">
              <Select
                allowClear
                placeholder="选择中转站预设自动填充地址与协议"
                options={Object.entries(VENDOR_PRESETS).map(([value, p]) => ({
                  value,
                  label: p.label,
                }))}
                onChange={(val: string | undefined) => {
                  if (val) handleApplyVendorPreset(val);
                }}
              />
            </Form.Item>
          )}
          <Form.Item name="model_key" label="逻辑模型 (Model Key)" rules={[{ required: true }]}>
            <Select
              mode="tags"
              maxCount={1}
              disabled={Boolean(editingGateway)}
              options={modelKeyOptions}
              placeholder="选择已有模型或输入自定义 model_key"
              onChange={(vals: string | string[]) => {
                const v = Array.isArray(vals) ? vals[vals.length - 1] : vals;
                gatewayForm.setFieldValue("model_key", v);
              }}
            />
          </Form.Item>
          <Form.Item
            name="credential_provider"
            label="关联的 BYOK 凭据 Provider（必须在 /credentials 配置）"
            rules={[{ required: true }]}
          >
            <Select
              mode="tags"
              maxCount={1}
              options={credentialProviderOptions}
              placeholder="例如 openai_images 或自定义别名"
              onChange={(vals: string | string[]) => {
                const v = Array.isArray(vals) ? vals[vals.length - 1] : vals;
                gatewayForm.setFieldValue("credential_provider", v);
              }}
            />
          </Form.Item>
          <Form.Item
            name="api_base"
            label="网关 API Base（可选；留空则使用关联 BYOK 凭据里的 API Base）"
          >
            <Input placeholder="https://your-relay.example.com/v1" />
          </Form.Item>
          <Space style={{ marginBottom: 12 }}>
            <Button
              icon={<ThunderboltOutlined />}
              loading={probingGateway}
              onClick={() => void handleProbeGateway()}
            >
              一键探测协议与模型（零费用）
            </Button>
          </Space>
          {probeResult && (
            <Alert
              style={{ marginBottom: 12 }}
              type={probeResult.ok ? "success" : "warning"}
              showIcon
              message={probeResult.summary}
              description={
                probeResult.discovered_models.length > 0
                  ? `发现 ${probeResult.discovered_models.length} 个模型，可在下方「上游实际模型名」下拉选择。`
                  : undefined
              }
            />
          )}
          <Form.Item name="gateway_provider" label="接口协议（可通过上方预设/探测自动识别）" rules={[{ required: true }]}>
            <Select disabled={Boolean(editingGateway)} options={GATEWAY_PROVIDER_OPTIONS} />
          </Form.Item>
          <Form.Item name="upstream_model_name" label="上游实际模型名" rules={[{ required: true }]}>
            <Select
              mode="tags"
              maxCount={1}
              showSearch
              placeholder="例如 flux-1.1-pro / veo3.1-fast-official"
              options={(probeResult?.discovered_models || []).map((m) => ({
                label: m,
                value: m,
              }))}
              onChange={(vals: string | string[]) => {
                const v = Array.isArray(vals) ? vals[vals.length - 1] : vals;
                gatewayForm.setFieldValue("upstream_model_name", v);
              }}
            />
          </Form.Item>
          <Space>
            <Form.Item name="priority" label="优先级">
              <InputNumber min={1} />
            </Form.Item>
            <Form.Item name="weight" label="权重">
              <InputNumber min={1} />
            </Form.Item>
            <Form.Item name="is_active" label="启用" valuePropName="checked">
              <Switch />
            </Form.Item>
          </Space>
          <Collapse
            size="small"
            items={[
              {
                key: "adapter_config",
                label: "高级参数映射 (adapter_config JSON，普通用户无需填写)",
                children: (
                  <Form.Item
                    name="adapter_config_json"
                    extra="支持 submit_path / poll_path / content_path（相对路径）、field_map（字段重命名）、value_map（值映射）、omit_fields（忽略字段）、static_fields（附加固定字段）。"
                    style={{ marginBottom: 0 }}
                  >
                    <Input.TextArea
                      rows={4}
                      style={{ fontFamily: "monospace" }}
                      placeholder='{"field_map":{"duration":"seconds"},"value_map":{"resolution":{"720P":"hd"}},"omit_fields":["watermark"]}'
                    />
                  </Form.Item>
                ),
              },
            ]}
          />
        </Form>
      </Modal>

      <Modal
        title={editingPricing ? "编辑本应用定价覆盖" : "新增 / 覆盖本应用 C 端积分定价"}
        open={pricingModalOpen}
        onOk={() => pricingForm.submit()}
        onCancel={() => setPricingModalOpen(false)}
      >
        <Form
          form={pricingForm}
          layout="vertical"
          onFinish={(v) => void handleSavePricing(v)}
        >
          <Form.Item name="model_key" label="Model Key" rules={[{ required: true }]}>
            <Select
              mode="tags"
              maxCount={1}
              disabled={Boolean(editingPricing)}
              options={modelKeyOptions}
              onChange={(vals: string | string[]) => {
                const v = Array.isArray(vals) ? vals[vals.length - 1] : vals;
                pricingForm.setFieldValue("model_key", v);
              }}
            />
          </Form.Item>
          <Form.Item name="billing_mode" label="计费模式" rules={[{ required: true }]}>
            <Select
              disabled={Boolean(editingPricing)}
              options={[
                { label: "per_image（按张）", value: "per_image" },
                { label: "per_second（按秒）", value: "per_second" },
                { label: "fixed（固定）", value: "fixed" },
              ]}
            />
          </Form.Item>
          <Space>
            <Form.Item name="resolution" label="分辨率">
              <Input disabled={Boolean(editingPricing)} placeholder="*" />
            </Form.Item>
            <Form.Item name="quality" label="画质">
              <Input disabled={Boolean(editingPricing)} placeholder="*" />
            </Form.Item>
            <Form.Item name="credits_per_unit" label="单价积分" rules={[{ required: true }]}>
              <InputNumber min={1} />
            </Form.Item>
          </Space>
          <Form.Item name="is_active" label="启用" valuePropName="checked">
            <Switch />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title="从我的 OpenAI Images 网关同步私有模型"
        open={syncModalOpen}
        onOk={() => syncForm.submit()}
        onCancel={() => setSyncModalOpen(false)}
        confirmLoading={syncing}
      >
        <Form
          form={syncForm}
          layout="vertical"
          initialValues={{
            credential_provider: "openai_images",
            default_credits_per_image: 10,
            register_missing: true,
          }}
          onFinish={(v) => void handleSyncOpenAI(v)}
        >
          <Form.Item
            name="credential_provider"
            label="使用的 BYOK 凭据 Provider"
            rules={[{ required: true }]}
          >
            <Select
              mode="tags"
              maxCount={1}
              options={credentialProviderOptions}
              onChange={(vals: string | string[]) => {
                const v = Array.isArray(vals) ? vals[vals.length - 1] : vals;
                syncForm.setFieldValue("credential_provider", v);
              }}
            />
          </Form.Item>
          <Form.Item name="api_base" label="API Base（留空则读取所选 BYOK 凭据）">
            <Input placeholder="https://your-relay.example.com/v1" />
          </Form.Item>
          <Form.Item name="api_key" label="API Key（留空则读取所选 BYOK 凭据）">
            <Input.Password />
          </Form.Item>
          <Form.Item name="default_credits_per_image" label="新模型默认 C 端生图积分">
            <InputNumber min={1} />
          </Form.Item>
          <Form.Item name="register_missing" label="自动注册为本应用私有模型" valuePropName="checked">
            <Switch />
          </Form.Item>
        </Form>
      </Modal>
    </RequireActiveApp>
  );
}
