import { useEffect, useState } from "react";
import {
  ArrowLeftOutlined,
  DeleteOutlined,
  LinkOutlined,
  SaveOutlined,
} from "@ant-design/icons";
import { useCustom, useOne, useUpdate } from "@refinedev/core";
import {
  Button,
  Card,
  Col,
  Descriptions,
  Form,
  Input,
  InputNumber,
  Modal,
  Row,
  Select,
  Space,
  Statistic,
  Switch,
  Table,
  Typography,
  message,
} from "antd";
import { useNavigate, useParams } from "react-router";
import { StatusTag } from "../../components/StatusTag";
import { apiRequest } from "../../lib/apiClient";
import { formatDateTime, formatMicrosUsd, formatNumber } from "../../lib/format";
import { getCustomData, getCustomList } from "../../lib/refineHelpers";
import { useAuthSession } from "../../lib/useAuthSession";
import type { AgentBindingRecord, AppAnalytics, AppSummary } from "../../types/api";

const PLATFORM_RESERVED_SETTINGS_KEYS = [
  "storage_quota_bytes",
  "monthly_token_limit",
  "topup_requires_app_balance",
] as const;

export function AppShow() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const session = useAuthSession();
  const isSuperadmin = session.platformUser?.role === "superadmin";
  const [form] = Form.useForm();
  const [bindForm] = Form.useForm();
  const [bindModalOpen, setBindModalOpen] = useState(false);

  const appQuery = useOne<AppSummary>({
    resource: "apps",
    id: id!,
    queryOptions: { enabled: Boolean(id) },
  });

  const analyticsQuery = useCustom<AppAnalytics>({
    url: `/v1/platform/dashboard/apps/${id}/analytics`,
    method: "get",
    config: { query: { days: 30 } },
    queryOptions: { enabled: Boolean(id) },
  });

  const bindingsQuery = useCustom<AgentBindingRecord[]>({
    url: `/v1/apps/${id}/agents`,
    method: "get",
    queryOptions: { enabled: Boolean(id) },
  });

  const { mutate: updateApp, mutation: updateMutation } = useUpdate<AppSummary>();
  const app = appQuery.result;

  useEffect(() => {
    if (app) {
      form.setFieldsValue({
        name: app.name,
        status: app.status,
        rpm_limit: app.rpm_limit,
        tpm_limit: app.tpm_limit,
        max_concurrent_runs: app.max_concurrent_runs,
        settings_json: JSON.stringify(app.settings || {}, null, 2),
      });
    }
  }, [app, form]);

  const handleSave = (values: {
    name: string;
    status: string;
    rpm_limit: number;
    tpm_limit: number;
    max_concurrent_runs: number;
    settings_json: string;
  }) => {
    let parsedSettings: Record<string, unknown> = {};
    try {
      parsedSettings = values.settings_json?.trim()
        ? (JSON.parse(values.settings_json) as Record<string, unknown>)
        : {};
    } catch {
      message.error("settings JSON 格式无效");
      return;
    }
    if (!isSuperadmin && app?.settings) {
      for (const key of PLATFORM_RESERVED_SETTINGS_KEYS) {
        if (key in app.settings) {
          parsedSettings[key] = app.settings[key];
        } else {
          delete parsedSettings[key];
        }
      }
    }
    const updatePayload: Record<string, unknown> = {
      name: values.name,
      status: values.status,
      settings: parsedSettings,
    };
    if (isSuperadmin) {
      updatePayload.rpm_limit = values.rpm_limit;
      updatePayload.tpm_limit = values.tpm_limit;
      updatePayload.max_concurrent_runs = values.max_concurrent_runs;
    }
    updateApp({
      resource: "apps",
      id: id!,
      values: updatePayload,
      successNotification: { message: "应用配置已更新", type: "success" },
    });
  };

  const handleBindAgent = async (values: {
    agent_id: string;
    is_enabled: boolean;
    allowed_tools_override?: string;
    config_override_json?: string;
  }) => {
    try {
      const allowedTools = values.allowed_tools_override
        ? values.allowed_tools_override
            .split(",")
            .map((s) => s.trim())
            .filter(Boolean)
        : undefined;
      const configOverride = values.config_override_json?.trim()
        ? (JSON.parse(values.config_override_json) as Record<string, unknown>)
        : undefined;
      await apiRequest(`/v1/apps/${id}/agents/${values.agent_id.trim()}/bind`, {
        method: "POST",
        plane: "platform",
        json: {
          is_enabled: values.is_enabled,
          allowed_tools_override: allowedTools,
          config_override: configOverride,
        },
      });
      message.success("跨应用 Agent 绑定成功");
      setBindModalOpen(false);
      bindForm.resetFields();
      void bindingsQuery.query.refetch();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "绑定失败");
    }
  };

  const handleUnbind = async (agentId: string) => {
    try {
      await apiRequest(`/v1/apps/${id}/agents/${agentId}/bind`, {
        method: "DELETE",
        plane: "platform",
      });
      message.success("已解除绑定");
      void bindingsQuery.query.refetch();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "解绑失败");
    }
  };

  const analytics = getCustomData(analyticsQuery);
  const bindings = getCustomList(bindingsQuery);

  return (
    <Space direction="vertical" size={16} style={{ width: "100%" }}>
      <Space>
        <Button icon={<ArrowLeftOutlined />} onClick={() => navigate("/apps")}>
          返回应用列表
        </Button>
        <Typography.Title level={4} style={{ margin: 0 }}>
          {app?.name || "应用详情"}
        </Typography.Title>
        {app && <StatusTag value={app.status} />}
      </Space>

      {analytics && (
        <Row gutter={[16, 16]}>
          <Col xs={12} md={6}>
            <Card>
              <Statistic title="30 天总 Runs" value={analytics.total_runs} />
            </Card>
          </Col>
          <Col xs={12} md={6}>
            <Card>
              <Statistic title="平均延迟" value={`${analytics.avg_latency_ms} ms`} />
            </Card>
          </Col>
          <Col xs={12} md={6}>
            <Card>
              <Statistic
                title="30 天 Tokens"
                value={formatNumber(analytics.total_tokens)}
              />
            </Card>
          </Col>
          <Col xs={12} md={6}>
            <Card>
              <Statistic
                title="30 天费用"
                value={formatMicrosUsd(analytics.total_cost_usd_micros)}
              />
            </Card>
          </Col>
        </Row>
      )}

      <Row gutter={[16, 16]}>
        <Col xs={24} lg={12}>
          <Card title="基础信息与配额设置" loading={appQuery.query.isLoading}>
            {app && (
              <Descriptions size="small" column={1} style={{ marginBottom: 16 }}>
                <Descriptions.Item label="App ID">
                  <code>{app.id}</code>
                </Descriptions.Item>
                <Descriptions.Item label="Slug">
                  <code>{app.slug}</code>
                </Descriptions.Item>
                <Descriptions.Item label="创建时间">
                  {formatDateTime(app.created_at)}
                </Descriptions.Item>
              </Descriptions>
            )}
            <Form form={form} layout="vertical" onFinish={handleSave}>
              <Form.Item name="name" label="应用名称" rules={[{ required: true }]}>
                <Input />
              </Form.Item>
              <Form.Item name="status" label="状态">
                <Select
                  options={[
                    { label: "active（正常）", value: "active" },
                    { label: "suspended（停用）", value: "suspended" },
                  ]}
                />
              </Form.Item>
              <Space size={12} wrap>
                <Form.Item
                  name="rpm_limit"
                  label="RPM 上限"
                  extra={!isSuperadmin ? "由订阅套餐或平台超管控制" : undefined}
                >
                  <InputNumber min={1} disabled={!isSuperadmin} />
                </Form.Item>
                <Form.Item
                  name="tpm_limit"
                  label="TPM 上限"
                  extra={!isSuperadmin ? "由订阅套餐或平台超管控制" : undefined}
                >
                  <InputNumber min={1} disabled={!isSuperadmin} />
                </Form.Item>
                <Form.Item
                  name="max_concurrent_runs"
                  label="最大并发 Runs"
                  extra={!isSuperadmin ? "由订阅套餐或平台超管控制" : undefined}
                >
                  <InputNumber min={1} disabled={!isSuperadmin} />
                </Form.Item>
              </Space>
              <Form.Item
                name="settings_json"
                label="扩展配置 (settings JSON)"
                extra={
                  !isSuperadmin
                    ? "可配置 credit_deduction_scope / default_user_signup_credits；storage_quota_bytes 与 monthly_token_limit 由订阅套餐或平台超管控制。"
                    : undefined
                }
              >
                <Input.TextArea rows={6} style={{ fontFamily: "monospace" }} />
              </Form.Item>
              <Button
                type="primary"
                htmlType="submit"
                icon={<SaveOutlined />}
                loading={updateMutation.isPending}
              >
                保存修改
              </Button>
            </Form>
          </Card>
        </Col>

        <Col xs={24} lg={12}>
          <Card
            title="跨应用 Agent 绑定 (/v1/apps/{id}/agents)"
            extra={
              <Button
                size="small"
                type="primary"
                icon={<LinkOutlined />}
                onClick={() => setBindModalOpen(true)}
              >
                绑定 Agent
              </Button>
            }
          >
            <Table
              size="small"
              rowKey="id"
              loading={bindingsQuery.query.isLoading}
              dataSource={bindings}
              pagination={{ pageSize: 8 }}
              columns={[
                {
                  title: "Agent",
                  render: (_: unknown, r: AgentBindingRecord) => (
                    <div>
                      <div>{r.agent_name}</div>
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        <code>{r.agent_slug}</code>
                      </Typography.Text>
                    </div>
                  ),
                },
                {
                  title: "启用",
                  dataIndex: "is_enabled",
                  render: (v: boolean) => <StatusTag value={v ? "active" : "disabled"} />,
                },
                {
                  title: "操作",
                  render: (_: unknown, r: AgentBindingRecord) => (
                    <Button
                      size="small"
                      danger
                      icon={<DeleteOutlined />}
                      onClick={() => void handleUnbind(r.agent_id)}
                    >
                      解绑
                    </Button>
                  ),
                },
              ]}
            />
          </Card>
        </Col>
      </Row>

      <Modal
        title="绑定已有 Agent 到当前应用"
        open={bindModalOpen}
        onOk={() => bindForm.submit()}
        onCancel={() => setBindModalOpen(false)}
      >
        <Form
          form={bindForm}
          layout="vertical"
          initialValues={{ is_enabled: true }}
          onFinish={(v) => void handleBindAgent(v)}
        >
          <Form.Item
            name="agent_id"
            label="目标 Agent UUID（须属于当前开发者名下任意应用）"
            rules={[{ required: true }]}
          >
            <Input placeholder="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx" />
          </Form.Item>
          <Form.Item name="is_enabled" label="启用绑定" valuePropName="checked">
            <Switch />
          </Form.Item>
          <Form.Item name="allowed_tools_override" label="允许工具覆盖（逗号分隔，可选）">
            <Input placeholder="get_current_time, calculate_math" />
          </Form.Item>
          <Form.Item name="config_override_json" label="Config 覆盖 JSON（可选）">
            <Input.TextArea rows={4} style={{ fontFamily: "monospace" }} />
          </Form.Item>
        </Form>
      </Modal>
    </Space>
  );
}
