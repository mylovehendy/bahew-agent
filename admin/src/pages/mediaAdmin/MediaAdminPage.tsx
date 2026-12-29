import { useState } from "react";
import { DeleteOutlined, PlusOutlined, ReloadOutlined, SyncOutlined } from "@ant-design/icons";
import { useCustom, useInvalidate } from "@refinedev/core";
import {
  Alert,
  Button,
  Card,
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
import { StatusTag } from "../../components/StatusTag";
import { hasPlatformAdminAccess } from "../../lib/adminAccess";
import { apiRequest } from "../../lib/apiClient";
import { getCustomList } from "../../lib/refineHelpers";
import { useAuthSession } from "../../lib/useAuthSession";
import type {
  MediaGatewayRecord,
  MediaModelRecord,
  MediaPricingRuleRecord,
} from "../../types/api";

export function MediaAdminPage() {
  const session = useAuthSession();
  const invalidate = useInvalidate();
  const hasKey = hasPlatformAdminAccess(session);

  const [modelModalOpen, setModelModalOpen] = useState(false);
  const [pricingModalOpen, setPricingModalOpen] = useState(false);
  const [gatewayModalOpen, setGatewayModalOpen] = useState(false);
  const [syncModalOpen, setSyncModalOpen] = useState(false);

  const [modelForm] = Form.useForm();
  const [pricingForm] = Form.useForm();
  const [gatewayForm] = Form.useForm();
  const [syncForm] = Form.useForm();

  const modelsQuery = useCustom<MediaModelRecord[]>({
    url: "/v1/platform/media/models",
    method: "get",
    queryOptions: { enabled: hasKey },
  });

  const pricingQuery = useCustom<MediaPricingRuleRecord[]>({
    url: "/v1/platform/media/pricing",
    method: "get",
    queryOptions: { enabled: hasKey },
  });

  const gatewaysQuery = useCustom<MediaGatewayRecord[]>({
    url: "/v1/platform/media/gateways",
    method: "get",
    queryOptions: { enabled: hasKey },
  });

  const models = getCustomList(modelsQuery);
  const pricingRules = getCustomList(pricingQuery);
  const gateways = getCustomList(gatewaysQuery);

  const refreshAll = () => {
    void modelsQuery.query.refetch();
    void pricingQuery.query.refetch();
    void gatewaysQuery.query.refetch();
  };

  if (!hasKey) {
    return (
      <Card title="平台媒体模型与多网关管理 (/v1/platform/media/*)">
        <Alert
          type="warning"
          showIcon
          message="无权限访问"
          description="该栏目仅限平台超级管理员访问。"
        />
      </Card>
    );
  }

  const handleSaveModel = async (values: {
    model_key: string;
    modality: "image" | "video";
    display_name: string;
    description?: string;
    is_active: boolean;
    sort_order: number;
  }) => {
    try {
      await apiRequest("/v1/platform/media/models", {
        method: "POST",
        plane: "platform_admin",
        json: values,
      });
      message.success("媒体模型已保存");
      setModelModalOpen(false);
      modelForm.resetFields();
      refreshAll();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "保存失败");
    }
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
      await apiRequest("/v1/platform/media/pricing", {
        method: "POST",
        plane: "platform_admin",
        json: values,
      });
      message.success("定价规则已保存");
      setPricingModalOpen(false);
      pricingForm.resetFields();
      refreshAll();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "保存失败");
    }
  };

  const handleSaveGateway = async (values: {
    model_key: string;
    gateway_provider: string;
    api_base?: string;
    upstream_model_name: string;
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
        message.error("adapter_config JSON 格式无效");
        return;
      }
    }
    try {
      await apiRequest("/v1/platform/media/gateways", {
        method: "POST",
        plane: "platform_admin",
        json: {
          model_key: values.model_key,
          gateway_provider: values.gateway_provider,
          api_base: values.api_base,
          upstream_model_name: values.upstream_model_name,
          credential_provider: values.credential_provider,
          priority: values.priority,
          weight: values.weight,
          adapter_config: adapterConfig,
          is_active: values.is_active,
        },
      });
      message.success("网关绑定已保存");
      setGatewayModalOpen(false);
      gatewayForm.resetFields();
      refreshAll();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "保存失败");
    }
  };

  const handleDeleteGateway = async (bindingId: string) => {
    try {
      await apiRequest(`/v1/platform/media/gateways/${encodeURIComponent(bindingId)}`, {
        method: "DELETE",
        plane: "platform_admin",
      });
      message.success("已删除平台网关绑定");
      refreshAll();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "删除失败");
    }
  };

  const handleSyncOpenAI = async (values: {
    api_base?: string;
    api_key?: string;
    register_missing: boolean;
    default_credits_per_image: number;
  }) => {
    try {
      const res = await apiRequest<{
        discovered_models: string[];
        registered_models: string[];
      }>("/v1/platform/media/gateways/sync-openai-models", {
        method: "POST",
        plane: "platform_admin",
        json: values,
      });
      message.success(
        `发现 ${res.discovered_models.length} 个模型，新注册 ${res.registered_models.length} 个`,
      );
      setSyncModalOpen(false);
      await invalidate({ invalidates: ["all"] });
      refreshAll();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "同步失败");
    }
  };

  return (
    <Space direction="vertical" size={16} style={{ width: "100%" }}>
      <Card
        title="平台媒体目录、定价与多网关调度"
        extra={
          <Space>
            <Button icon={<SyncOutlined />} onClick={() => setSyncModalOpen(true)}>
              同步 OpenAI 图像模型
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
                    onClick={() => setModelModalOpen(true)}
                  >
                    新增 / 更新模型
                  </Button>
                  <Table
                    size="small"
                    rowKey="id"
                    loading={modelsQuery.query.isLoading}
                    dataSource={models}
                    columns={[
                      {
                        title: "Model Key",
                        dataIndex: "model_key",
                        render: (v: string) => <code>{v}</code>,
                      },
                      {
                        title: "模态",
                        dataIndex: "modality",
                        render: (v: string) => <Tag color={v === "video" ? "purple" : "blue"}>{v}</Tag>,
                      },
                      { title: "展示名称", dataIndex: "display_name" },
                      { title: "排序", dataIndex: "sort_order" },
                      {
                        title: "状态",
                        dataIndex: "is_active",
                        render: (v: boolean) => <StatusTag value={v ? "active" : "disabled"} />,
                      },
                    ]}
                  />
                </Space>
              ),
            },
            {
              key: "pricing",
              label: `积分定价规则 (${pricingRules.length})`,
              children: (
                <Space direction="vertical" style={{ width: "100%" }}>
                  <Button
                    type="primary"
                    size="small"
                    icon={<PlusOutlined />}
                    onClick={() => setPricingModalOpen(true)}
                  >
                    新增 / 更新定价
                  </Button>
                  <Table
                    size="small"
                    rowKey="id"
                    loading={pricingQuery.query.isLoading}
                    dataSource={pricingRules}
                    columns={[
                      { title: "Model Key", dataIndex: "model_key", render: (v: string) => <code>{v}</code> },
                      { title: "计费模式", dataIndex: "billing_mode", render: (v: string) => <Tag>{v}</Tag> },
                      { title: "分辨率", dataIndex: "resolution" },
                      { title: "画质", dataIndex: "quality" },
                      {
                        title: "单价（积分）",
                        dataIndex: "credits_per_unit",
                        render: (v: number) => <Typography.Text strong>{v}</Typography.Text>,
                      },
                      {
                        title: "状态",
                        dataIndex: "is_active",
                        render: (v: boolean) => <StatusTag value={v ? "active" : "disabled"} />,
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
                    onClick={() => setGatewayModalOpen(true)}
                  >
                    新增 / 更新网关绑定
                  </Button>
                  <Table
                    size="small"
                    rowKey="id"
                    loading={gatewaysQuery.query.isLoading}
                    dataSource={gateways}
                    columns={[
                      { title: "Model Key", dataIndex: "model_key", render: (v: string) => <code>{v}</code> },
                      { title: "Gateway Provider", dataIndex: "gateway_provider", render: (v: string) => <Tag color="geekblue">{v}</Tag> },
                      { title: "上游模型名", dataIndex: "upstream_model_name", render: (v: string) => <code>{v}</code> },
                      { title: "API Base", dataIndex: "api_base", render: (v: string | null) => v || "-" },
                      {
                        title: "优先级 / 权重",
                        render: (_: unknown, g: MediaGatewayRecord) => `${g.priority} / ${g.weight}`,
                      },
                      {
                        title: "状态",
                        dataIndex: "is_active",
                        render: (v: boolean) => <StatusTag value={v ? "active" : "disabled"} />,
                      },
                      {
                        title: "操作",
                        render: (_: unknown, g: MediaGatewayRecord) => (
                          <Popconfirm
                            title="确认删除此平台网关绑定？"
                            onConfirm={() => void handleDeleteGateway(g.id)}
                          >
                            <Button size="small" danger icon={<DeleteOutlined />}>
                              删除
                            </Button>
                          </Popconfirm>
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

      <Modal
        title="新增 / 更新媒体模型"
        open={modelModalOpen}
        onOk={() => modelForm.submit()}
        onCancel={() => setModelModalOpen(false)}
      >
        <Form
          form={modelForm}
          layout="vertical"
          initialValues={{ modality: "image", is_active: true, sort_order: 100 }}
          onFinish={(v) => void handleSaveModel(v)}
        >
          <Form.Item name="model_key" label="Model Key" rules={[{ required: true }]}>
            <Input placeholder="gpt-image-2" />
          </Form.Item>
          <Form.Item name="modality" label="模态" rules={[{ required: true }]}>
            <Select
              options={[
                { label: "image", value: "image" },
                { label: "video", value: "video" },
              ]}
            />
          </Form.Item>
          <Form.Item name="display_name" label="展示名称" rules={[{ required: true }]}>
            <Input />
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
        title="新增 / 更新定价规则"
        open={pricingModalOpen}
        onOk={() => pricingForm.submit()}
        onCancel={() => setPricingModalOpen(false)}
      >
        <Form
          form={pricingForm}
          layout="vertical"
          initialValues={{
            billing_mode: "per_image",
            resolution: "*",
            quality: "*",
            credits_per_unit: 10,
            is_active: true,
          }}
          onFinish={(v) => void handleSavePricing(v)}
        >
          <Form.Item name="model_key" label="Model Key" rules={[{ required: true }]}>
            <Input />
          </Form.Item>
          <Form.Item name="billing_mode" label="计费模式" rules={[{ required: true }]}>
            <Select
              options={[
                { label: "per_image", value: "per_image" },
                { label: "per_second", value: "per_second" },
                { label: "fixed", value: "fixed" },
              ]}
            />
          </Form.Item>
          <Space>
            <Form.Item name="resolution" label="分辨率">
              <Input />
            </Form.Item>
            <Form.Item name="quality" label="画质">
              <Input />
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
        title="新增 / 更新上游网关绑定"
        open={gatewayModalOpen}
        onOk={() => gatewayForm.submit()}
        onCancel={() => setGatewayModalOpen(false)}
      >
        <Form
          form={gatewayForm}
          layout="vertical"
          initialValues={{
            gateway_provider: "openai_images",
            priority: 100,
            weight: 100,
            is_active: true,
          }}
          onFinish={(v) => void handleSaveGateway(v)}
        >
          <Form.Item name="model_key" label="Model Key" rules={[{ required: true }]}>
            <Input />
          </Form.Item>
          <Form.Item name="gateway_provider" label="协议适配器 (Gateway Provider)" rules={[{ required: true }]}>
            <Select
              options={[
                { label: "openai_images（生图同步/异步自适应）", value: "openai_images" },
                { label: "openai_async_videos（异步 /videos/generations）", value: "openai_async_videos" },
                { label: "openai_videos（OpenAI 官方 /videos）", value: "openai_videos" },
                { label: "apimart_video（兼容别名 → openai_async_videos）", value: "apimart_video" },
              ]}
            />
          </Form.Item>
          <Form.Item name="upstream_model_name" label="上游模型名" rules={[{ required: true }]}>
            <Input />
          </Form.Item>
          <Form.Item name="api_base" label="API Base（可选）">
            <Input />
          </Form.Item>
          <Form.Item name="credential_provider" label="Credential Provider（可选）">
            <Input />
          </Form.Item>
          <Form.Item name="adapter_config_json" label="高级字段映射 (adapter_config JSON，可选)">
            <Input.TextArea
              rows={3}
              style={{ fontFamily: "monospace" }}
              placeholder='{"field_map":{"duration":"seconds"}}'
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
        </Form>
      </Modal>

      <Modal
        title="从 OpenAI Images 网关同步模型"
        open={syncModalOpen}
        onOk={() => syncForm.submit()}
        onCancel={() => setSyncModalOpen(false)}
      >
        <Form
          form={syncForm}
          layout="vertical"
          initialValues={{ register_missing: true, default_credits_per_image: 10 }}
          onFinish={(v) => void handleSyncOpenAI(v)}
        >
          <Form.Item name="api_base" label="API Base（留空使用服务端配置）">
            <Input placeholder="https://api.openai.com/v1" />
          </Form.Item>
          <Form.Item name="api_key" label="API Key（留空使用服务端配置）">
            <Input.Password />
          </Form.Item>
          <Form.Item name="default_credits_per_image" label="新模型默认每次生图积分">
            <InputNumber min={1} />
          </Form.Item>
          <Form.Item name="register_missing" label="自动注册未录入模型" valuePropName="checked">
            <Switch />
          </Form.Item>
        </Form>
      </Modal>
    </Space>
  );
}
