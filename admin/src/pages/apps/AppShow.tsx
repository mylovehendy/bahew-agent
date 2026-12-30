import { useEffect, useState } from "react";
import {
  ArrowLeftOutlined,
  DeleteOutlined,
  GlobalOutlined,
  LinkOutlined,
  PlusOutlined,
  SaveOutlined,
} from "@ant-design/icons";
import { useCustom, useOne, useUpdate } from "@refinedev/core";
import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  Divider,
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
  Tag,
  Typography,
  message,
} from "antd";
import { useNavigate, useParams } from "react-router";
import { StatusTag } from "../../components/StatusTag";
import { apiRequest } from "../../lib/apiClient";
import {
  COMMON_LOCAL_DEV_ORIGINS,
  CORS_ALLOWED_HEADERS,
  CORS_EXPOSED_HEADERS,
  MAX_APP_CORS_ORIGINS,
  extractAppCorsConfig,
  mergeAppCorsSettings,
  parseCorsOriginsInput,
} from "../../lib/corsHelpers";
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
  const [corsOrigins, setCorsOrigins] = useState<string[]>([]);
  const [corsAllowLocalhost, setCorsAllowLocalhost] = useState(false);
  const [corsInput, setCorsInput] = useState("");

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
      const parsedCors = extractAppCorsConfig(app.settings);
      setCorsOrigins(parsedCors.origins);
      setCorsAllowLocalhost(parsedCors.allowLocalhost);
    }
  }, [app, form]);

  const handleAddCorsOrigins = (rawInput: string) => {
    const { origins, errors } = parseCorsOriginsInput(rawInput);
    if (errors.length > 0) {
      message.error(errors[0]);
      return;
    }
    if (origins.length === 0) {
      return;
    }
    const merged = [...corsOrigins];
    let added = 0;
    for (const origin of origins) {
      if (!merged.includes(origin)) {
        merged.push(origin);
        added += 1;
      }
    }
    if (merged.length > MAX_APP_CORS_ORIGINS) {
      message.error(`最多支持配置 ${MAX_APP_CORS_ORIGINS} 个域名`);
      return;
    }
    setCorsOrigins(merged);
    setCorsInput("");
    if (added > 0) {
      message.success(`已添加 ${added} 个域名，请点击“保存跨域白名单”生效`);
    }
  };

  const handleRemoveCorsOrigin = (target: string) => {
    setCorsOrigins((prev) => prev.filter((item) => item !== target));
  };

  const handleSaveCors = () => {
    if (!id) return;
    const nextSettings = mergeAppCorsSettings(
      app?.settings,
      { origins: corsOrigins, allowLocalhost: corsAllowLocalhost },
      { isSuperadmin },
    );
    updateApp(
      {
        resource: "apps",
        id,
        values: { settings: nextSettings },
        successNotification: { message: "跨域域名白名单已更新并立即生效", type: "success" },
      },
      {
        onSuccess: () => {
          void appQuery.query.refetch();
        },
      },
    );
  };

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
                    ? "可配置 credit_deduction_scope / default_user_signup_credits（CORS 跨域白名单建议在右侧专用卡片中维护）；storage_quota_bytes 与 monthly_token_limit 由订阅套餐或平台超管控制。"
                    : "CORS 跨域白名单建议在右侧专用卡片中维护，保存后实时热加载。"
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
          <Space direction="vertical" size={16} style={{ width: "100%" }}>
            <Card
              title={
                <Space>
                  <GlobalOutlined />
                  <span>跨域域名白名单 (CORS)</span>
                </Space>
              }
              loading={appQuery.query.isLoading}
            >
              <Space direction="vertical" size={12} style={{ width: "100%" }}>
                <Alert
                  type="info"
                  showIcon
                  message="保存后立即热生效，无需重启服务"
                  description={
                    <div style={{ fontSize: 12 }}>
                      <div>
                        仅作用于当前应用的运行时接口（<code>/v1/*</code>），严格隔离其他应用及平台控制面（
                        <code>/v1/platform/*</code>）。
                      </div>
                      <div>
                        自动放行请求头：
                        {CORS_ALLOWED_HEADERS.map((h) => (
                          <code key={h} style={{ marginRight: 6 }}>
                            {h}
                          </code>
                        ))}
                      </div>
                      <div>
                        自动暴露响应头：
                        {CORS_EXPOSED_HEADERS.map((h) => (
                          <code key={h} style={{ marginRight: 6 }}>
                            {h}
                          </code>
                        ))}
                      </div>
                      <div>
                        自托管实例若需全局放行（含平台管理接口），可在服务端环境变量配置{" "}
                        <code>SAAS_AGENT_CORS_ALLOW_ORIGINS</code>
                        {isSuperadmin ? (
                          <>
                            {" "}或{" "}
                            <Button
                              type="link"
                              size="small"
                              style={{ padding: 0, height: "auto", fontSize: 12 }}
                              onClick={() => navigate("/platform-cors")}
                            >
                              前往全局 CORS 白名单配置
                            </Button>
                          </>
                        ) : null}
                        。
                      </div>
                    </div>
                  }
                />

                <Space align="center" style={{ justifyContent: "space-between", width: "100%" }}>
                  <div>
                    <Typography.Text strong>允许本地开发回环地址</Typography.Text>
                    <div>
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        开启后放行 <code>localhost</code> / <code>127.0.0.1</code> /{" "}
                        <code>[::1]</code> 任意端口（仅对本应用生效）
                      </Typography.Text>
                    </div>
                  </div>
                  <Switch
                    checked={corsAllowLocalhost}
                    onChange={setCorsAllowLocalhost}
                    checkedChildren="开启"
                    unCheckedChildren="关闭"
                  />
                </Space>

                <Divider style={{ margin: "4px 0" }} />

                <div>
                  <Typography.Text strong>线上与指定前端域名（Origin）</Typography.Text>
                  <Space.Compact style={{ width: "100%", marginTop: 6 }}>
                    <Input
                      value={corsInput}
                      onChange={(e) => setCorsInput(e.target.value)}
                      onPressEnter={(e) => {
                        e.preventDefault();
                        handleAddCorsOrigins(corsInput);
                      }}
                      placeholder="https://app.example.com（支持逗号或换行粘贴多个）"
                    />
                    <Button
                      icon={<PlusOutlined />}
                      onClick={() => handleAddCorsOrigins(corsInput)}
                    >
                      添加域名
                    </Button>
                  </Space.Compact>
                  <Space size={[6, 6]} wrap style={{ marginTop: 8 }}>
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      快捷添加本地常用：
                    </Typography.Text>
                    {COMMON_LOCAL_DEV_ORIGINS.map((origin) => (
                      <Button
                        key={origin}
                        size="small"
                        type="dashed"
                        disabled={corsOrigins.includes(origin)}
                        onClick={() => handleAddCorsOrigins(origin)}
                      >
                        + {origin}
                      </Button>
                    ))}
                  </Space>
                </div>

                <div>
                  <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                    已配置域名（{corsOrigins.length}/{MAX_APP_CORS_ORIGINS}）
                  </Typography.Text>
                  <div style={{ marginTop: 6, minHeight: 28 }}>
                    {corsOrigins.length === 0 ? (
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        {corsAllowLocalhost
                          ? "暂未添加指定域名，当前仅允许本地开发回环地址访问。"
                          : "暂未配置应用级允许域名（仅受服务端 SAAS_AGENT_CORS_ALLOW_ORIGINS 约束）。"}
                      </Typography.Text>
                    ) : (
                      <Space size={[6, 6]} wrap>
                        {corsOrigins.map((origin) => (
                          <Tag
                            key={origin}
                            closable
                            color="blue"
                            onClose={(e) => {
                              e.preventDefault();
                              handleRemoveCorsOrigin(origin);
                            }}
                          >
                            <code>{origin}</code>
                          </Tag>
                        ))}
                      </Space>
                    )}
                  </div>
                </div>

                <Button
                  type="primary"
                  icon={<SaveOutlined />}
                  loading={updateMutation.isPending}
                  onClick={handleSaveCors}
                >
                  保存跨域白名单
                </Button>
              </Space>
            </Card>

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
          </Space>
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
