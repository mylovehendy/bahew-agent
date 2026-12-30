import { useState } from "react";
import {
  CheckOutlined,
  CopyOutlined,
  EyeOutlined,
  PauseCircleOutlined,
  PlayCircleOutlined,
  PlusOutlined,
  SwapOutlined,
} from "@ant-design/icons";
import { DeleteButton, List, useTable } from "@refinedev/antd";
import { useCreate, useInvalidate, useUpdate } from "@refinedev/core";
import {
  Alert,
  Button,
  Form,
  Input,
  InputNumber,
  Modal,
  Space,
  Switch,
  Table,
  Tag,
  Typography,
  message,
} from "antd";
import { useNavigate } from "react-router";
import { StatusTag } from "../../components/StatusTag";
import { mintAppManagementToken } from "../../lib/apiClient";
import { authStore } from "../../lib/authStore";
import { formatAppCorsSummary } from "../../lib/corsHelpers";
import { formatDateTime, formatNumber } from "../../lib/format";
import { useAuthSession } from "../../lib/useAuthSession";
import type { AppBootstrapResponse, AppSummary } from "../../types/api";

export function AppList() {
  const navigate = useNavigate();
  const session = useAuthSession();
  const invalidate = useInvalidate();
  const [createOpen, setCreateOpen] = useState(false);
  const [bootstrapResult, setBootstrapResult] = useState<AppBootstrapResponse | null>(null);
  const [form] = Form.useForm();

  const { tableProps } = useTable<AppSummary>({
    resource: "apps",
    pagination: { pageSize: 10 },
  });

  const { mutate: createApp, mutation: createMutation } = useCreate<AppBootstrapResponse>();
  const { mutate: updateApp } = useUpdate<AppSummary>();

  const handleSwitchContext = async (app: AppSummary) => {
    try {
      const token = await mintAppManagementToken(app.id);
      authStore.setActiveApp({
        id: app.id,
        slug: app.slug,
        name: app.name,
        appToken: token,
      });
      await invalidate({ invalidates: ["all"] });
      message.success(`已切换到应用: ${app.name}`);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "切换应用失败");
    }
  };

  const handleCreate = (values: {
    slug: string;
    name: string;
    rpm_limit: number;
    tpm_limit: number;
    max_concurrent_runs: number;
    monthly_budget_usd?: number;
    initial_balance_usd?: number;
    enforce_balance?: boolean;
  }) => {
    const payload: Record<string, unknown> = {
      slug: values.slug,
      name: values.name,
      rpm_limit: values.rpm_limit,
      tpm_limit: values.tpm_limit,
      max_concurrent_runs: values.max_concurrent_runs,
    };
    if (values.monthly_budget_usd && values.monthly_budget_usd > 0) {
      payload.monthly_budget_micros = Math.round(Number(values.monthly_budget_usd) * 1_000_000);
    }
    if (session.platformUser?.role === "superadmin") {
      if (values.initial_balance_usd && values.initial_balance_usd > 0) {
        payload.initial_balance_micros = Math.round(Number(values.initial_balance_usd) * 1_000_000);
      }
      if (typeof values.enforce_balance === "boolean") {
        payload.enforce_balance = values.enforce_balance;
      }
    }
    createApp(
      {
        resource: "apps",
        values: payload,
        successNotification: { message: "应用创建成功", type: "success" },
      },
      {
        onSuccess: (res) => {
          const created = res.data as unknown as AppBootstrapResponse;
          setBootstrapResult(created);
          setCreateOpen(false);
          form.resetFields();
          authStore.setActiveApp({
            id: created.app_id,
            slug: created.app_slug,
            name: created.app_name,
            appToken: created.access_token,
          });
          void invalidate({ invalidates: ["all"] });
        },
      },
    );
  };

  const copyText = async (text: string, label: string) => {
    await navigator.clipboard.writeText(text);
    message.success(`已复制 ${label}`);
  };

  if (session.mode === "api_key") {
    return (
      <Alert
        type="info"
        showIcon
        message="当前处于单应用 API Key 登录模式"
        description={`您已连接到应用 ${session.activeApp?.name || ""} (${session.activeApp?.slug || ""})。如需跨应用管理，请退出并使用开发者账号登录。`}
      />
    );
  }

  return (
    <>
      <List
        title="应用管理 (Apps)"
        headerButtons={
          <Button type="primary" icon={<PlusOutlined />} onClick={() => setCreateOpen(true)}>
            创建新应用
          </Button>
        }
      >
        <Table {...tableProps} rowKey="id">
          <Table.Column<AppSummary>
            title="应用名称 / Slug"
            dataIndex="name"
            render={(name, record) => (
              <Space direction="vertical" size={0}>
                <Space size={6}>
                  <Typography.Text strong>{name}</Typography.Text>
                  {session.activeApp?.id === record.id && (
                    <Typography.Text type="success" style={{ fontSize: 12 }}>
                      <CheckOutlined /> 当前上下文
                    </Typography.Text>
                  )}
                </Space>
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  <code>{record.slug}</code> · {record.id}
                </Typography.Text>
              </Space>
            )}
          />
          {session.platformUser?.role === "superadmin" && (
            <Table.Column<AppSummary>
              title="所属开发者"
              dataIndex="owner_email"
              render={(v: string | null | undefined, record) =>
                v ? (
                  <code>{v}</code>
                ) : record.owner_user_id ? (
                  <code>{record.owner_user_id}</code>
                ) : (
                  <Typography.Text type="secondary">平台引导 (Admin Key)</Typography.Text>
                )
              }
            />
          )}
          <Table.Column<AppSummary>
            title="状态"
            dataIndex="status"
            render={(v: string) => <StatusTag value={v} />}
          />
          <Table.Column<AppSummary>
            title="限流配额 (RPM / TPM / 并发)"
            render={(_, r) => (
              <span>
                {formatNumber(r.rpm_limit)} / {formatNumber(r.tpm_limit)} / {r.max_concurrent_runs}
              </span>
            )}
          />
          <Table.Column<AppSummary>
            title="跨域白名单 (CORS)"
            render={(_, record) => {
              const summary = formatAppCorsSummary(record.settings);
              return (
                <Tag
                  color={summary === "未配置" ? "default" : "blue"}
                  style={{ cursor: "pointer" }}
                  onClick={() => navigate(`/apps/show/${record.id}`)}
                >
                  {summary}
                </Tag>
              );
            }}
          />
          <Table.Column<AppSummary>
            title="创建时间"
            dataIndex="created_at"
            render={(v: string) => formatDateTime(v)}
          />
          <Table.Column<AppSummary>
            title="操作"
            render={(_, record) => (
              <Space size="small">
                <Button
                  size="small"
                  type={session.activeApp?.id === record.id ? "primary" : "default"}
                  icon={<SwapOutlined />}
                  onClick={() => void handleSwitchContext(record)}
                >
                  {session.activeApp?.id === record.id ? "已选中" : "切换"}
                </Button>
                <Button
                  size="small"
                  icon={<EyeOutlined />}
                  onClick={() => navigate(`/apps/show/${record.id}`)}
                >
                  配置与绑定
                </Button>
                <Button
                  size="small"
                  icon={
                    record.status === "active" ? (
                      <PauseCircleOutlined />
                    ) : (
                      <PlayCircleOutlined />
                    )
                  }
                  onClick={() =>
                    updateApp({
                      resource: "apps",
                      id: record.id,
                      values: {
                        status: record.status === "active" ? "suspended" : "active",
                      },
                    })
                  }
                >
                  {record.status === "active" ? "停用" : "启用"}
                </Button>
                <DeleteButton hideText size="small" recordItemId={record.id} />
              </Space>
            )}
          />
        </Table>
      </List>

      <Modal
        title="创建新应用 (App)"
        open={createOpen}
        onOk={() => form.submit()}
        onCancel={() => setCreateOpen(false)}
        confirmLoading={createMutation.isPending}
        okText="创建并初始化密钥"
        cancelText="取消"
      >
        <Form
          form={form}
          layout="vertical"
          initialValues={{
            rpm_limit: 120,
            tpm_limit: 200000,
            max_concurrent_runs: 10,
            monthly_budget_usd: 0,
            initial_balance_usd: 0,
            enforce_balance: true,
          }}
          onFinish={handleCreate}
        >
          <Form.Item
            name="slug"
            label="应用唯一标识 (slug)"
            rules={[
              { required: true, message: "请输入 slug" },
              { pattern: /^[a-z0-9][a-z0-9-_]*$/, message: "仅支持小写字母、数字、-、_" },
            ]}
          >
            <Input placeholder="例如：ai-diary-prod" />
          </Form.Item>
          <Form.Item name="name" label="应用显示名称" rules={[{ required: true }]}>
            <Input placeholder="例如：AI 日记助手" />
          </Form.Item>
          <Space style={{ width: "100%" }} size={12}>
            <Form.Item name="rpm_limit" label="RPM 限制" rules={[{ required: true }]}>
              <InputNumber min={1} style={{ width: 140 }} />
            </Form.Item>
            <Form.Item name="tpm_limit" label="TPM 限制" rules={[{ required: true }]}>
              <InputNumber min={1} style={{ width: 150 }} />
            </Form.Item>
            <Form.Item name="max_concurrent_runs" label="最大并发 Run" rules={[{ required: true }]}>
              <InputNumber min={1} style={{ width: 130 }} />
            </Form.Item>
          </Space>
          <Form.Item
            name="monthly_budget_usd"
            label="单应用月预算上限 (USD，0 表示不限)"
          >
            <InputNumber min={0} step={1} precision={2} addonBefore="$" style={{ width: "100%" }} />
          </Form.Item>
          {session.platformUser?.role === "superadmin" && (
            <Space style={{ width: "100%" }} size={16} align="center">
              <Form.Item
                name="initial_balance_usd"
                label="初始赠额 (USD，超管)"
                style={{ marginBottom: 0 }}
              >
                <InputNumber min={0} step={5} precision={2} addonBefore="$" style={{ width: 180 }} />
              </Form.Item>
              <Form.Item
                name="enforce_balance"
                label="欠费强拦截 (超管)"
                valuePropName="checked"
                style={{ marginBottom: 0 }}
              >
                <Switch checkedChildren="开启" unCheckedChildren="关闭" />
              </Form.Item>
            </Space>
          )}
        </Form>
      </Modal>

      <Modal
        title="应用创建成功 — 请立即保存初始凭据"
        open={Boolean(bootstrapResult)}
        onOk={() => setBootstrapResult(null)}
        onCancel={() => setBootstrapResult(null)}
        footer={
          <Button type="primary" onClick={() => setBootstrapResult(null)}>
            我已妥善保存
          </Button>
        }
        width={620}
      >
        {bootstrapResult && (
          <Space direction="vertical" size={12} style={{ width: "100%" }}>
            <Alert
              type="warning"
              showIcon
              message="原始 App API Key 仅在创建时展示一次，服务端仅存哈希值。"
            />
            <div>
              <Typography.Text strong>App ID: </Typography.Text>
              <code>{bootstrapResult.app_id}</code>
            </div>
            <div>
              <Typography.Text strong>App API Key (X-API-Key): </Typography.Text>
              <Space>
                <code>{bootstrapResult.api_key}</code>
                <Button
                  size="small"
                  icon={<CopyOutlined />}
                  onClick={() => void copyText(bootstrapResult.api_key, "API Key")}
                />
              </Space>
            </div>
            <div>
              <Typography.Text strong>初始管理 JWT (Bearer): </Typography.Text>
              <Input.TextArea value={bootstrapResult.access_token} rows={3} readOnly />
            </div>
          </Space>
        )}
      </Modal>
    </>
  );
}
