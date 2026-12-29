import { useState } from "react";
import {
  BellOutlined,
  HistoryOutlined,
  PlusOutlined,
  SendOutlined,
} from "@ant-design/icons";
import { DeleteButton, List, useTable } from "@refinedev/antd";
import { useCreate, useUpdate } from "@refinedev/core";
import {
  Alert,
  Button,
  Drawer,
  Form,
  Input,
  Modal,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Typography,
  message,
} from "antd";
import { RequireActiveApp } from "../../components/RequireActiveApp";
import { StatusTag } from "../../components/StatusTag";
import { apiRequest } from "../../lib/apiClient";
import { formatDateTime } from "../../lib/format";
import type { WebhookDeliveryRecord, WebhookRecord } from "../../types/api";

const WEBHOOK_EVENTS = [
  "run.completed",
  "run.failed",
  "run.paused",
  "run.cancelled",
  "webhook.test",
];

export function WebhookList() {
  const [createOpen, setCreateOpen] = useState(false);
  const [revealedSecret, setRevealedSecret] = useState<string | null>(null);
  const [deliveriesWebhook, setDeliveriesWebhook] = useState<WebhookRecord | null>(null);
  const [deliveries, setDeliveries] = useState<WebhookDeliveryRecord[]>([]);
  const [loadingDeliveries, setLoadingDeliveries] = useState(false);
  const [form] = Form.useForm();

  const { tableProps } = useTable<WebhookRecord>({
    resource: "webhooks",
    pagination: { pageSize: 10 },
  });

  const { mutate: createWebhook, mutation: createMutation } = useCreate<WebhookRecord>();
  const { mutate: updateWebhook } = useUpdate<WebhookRecord>();

  const handleCreate = (values: {
    url: string;
    description?: string;
    events: string[];
    secret?: string;
  }) => {
    createWebhook(
      {
        resource: "webhooks",
        values: {
          url: values.url,
          description: values.description || undefined,
          events: values.events,
          secret: values.secret?.trim() || undefined,
        },
        successNotification: { message: "Webhook 创建成功", type: "success" },
      },
      {
        onSuccess: (res) => {
          setCreateOpen(false);
          form.resetFields();
          if (res.data.signing_secret) {
            setRevealedSecret(res.data.signing_secret);
          }
        },
      },
    );
  };

  const openDeliveries = async (wh: WebhookRecord) => {
    setDeliveriesWebhook(wh);
    setLoadingDeliveries(true);
    try {
      const list = await apiRequest<WebhookDeliveryRecord[]>(
        `/v1/webhooks/${wh.id}/deliveries?limit=50`,
        { plane: "app" },
      );
      setDeliveries(list);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "加载投递日志失败");
    } finally {
      setLoadingDeliveries(false);
    }
  };

  const handleTestPing = async (wh: WebhookRecord) => {
    try {
      const res = await apiRequest<WebhookDeliveryRecord>(`/v1/webhooks/${wh.id}/test`, {
        method: "POST",
        plane: "app",
      });
      message.success(`测试事件已投递，状态: ${res.status} (HTTP ${res.last_status_code ?? "-"})`);
      if (deliveriesWebhook?.id === wh.id) {
        await openDeliveries(wh);
      }
    } catch (err) {
      message.error(err instanceof Error ? err.message : "测试投递失败");
    }
  };

  return (
    <RequireActiveApp>
      <List
        title="Webhook 异步事件订阅 (/v1/webhooks)"
        headerButtons={
          <Button type="primary" icon={<PlusOutlined />} onClick={() => setCreateOpen(true)}>
            新建 Webhook
          </Button>
        }
      >
        <Table {...tableProps} rowKey="id">
          <Table.Column<WebhookRecord>
            title="回调地址 (URL)"
            dataIndex="url"
            render={(url: string, r) => (
              <div>
                <code>{url}</code>
                {r.description && (
                  <div style={{ fontSize: 12, color: "#8c8c8c" }}>{r.description}</div>
                )}
              </div>
            )}
          />
          <Table.Column<WebhookRecord>
            title="订阅事件"
            dataIndex="events"
            render={(events: string[]) => (
              <Space wrap size={4}>
                {(events || []).map((e) => (
                  <Tag key={e} color="blue">
                    {e}
                  </Tag>
                ))}
              </Space>
            )}
          />
          <Table.Column<WebhookRecord>
            title="启用状态"
            dataIndex="is_active"
            render={(v: boolean, r) => (
              <Switch
                checked={v}
                size="small"
                onChange={(checked) =>
                  updateWebhook({
                    resource: "webhooks",
                    id: r.id,
                    values: { is_active: checked },
                  })
                }
              />
            )}
          />
          <Table.Column<WebhookRecord>
            title="创建时间"
            dataIndex="created_at"
            render={(v: string) => formatDateTime(v)}
          />
          <Table.Column<WebhookRecord>
            title="操作"
            render={(_, record) => (
              <Space size="small">
                <Button
                  size="small"
                  icon={<SendOutlined />}
                  onClick={() => void handleTestPing(record)}
                >
                  Test Ping
                </Button>
                <Button
                  size="small"
                  icon={<HistoryOutlined />}
                  onClick={() => void openDeliveries(record)}
                >
                  投递记录
                </Button>
                <DeleteButton hideText size="small" recordItemId={record.id} />
              </Space>
            )}
          />
        </Table>
      </List>

      <Modal
        title="创建 Webhook 订阅"
        open={createOpen}
        onOk={() => form.submit()}
        onCancel={() => setCreateOpen(false)}
        confirmLoading={createMutation.isPending}
      >
        <Form
          form={form}
          layout="vertical"
          initialValues={{ events: ["run.completed", "run.failed", "run.paused", "run.cancelled"] }}
          onFinish={handleCreate}
        >
          <Form.Item name="url" label="回调 URL" rules={[{ required: true }]}>
            <Input placeholder="https://example.com/webhooks/saas-agent" />
          </Form.Item>
          <Form.Item name="description" label="描述">
            <Input />
          </Form.Item>
          <Form.Item name="events" label="监听事件" rules={[{ required: true }]}>
            <Select
              mode="multiple"
              options={WEBHOOK_EVENTS.map((e) => ({ label: e, value: e }))}
            />
          </Form.Item>
          <Form.Item name="secret" label="HMAC 签名密钥（可选，留空自动生成）">
            <Input placeholder="至少 16 个字符" />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title="保存 Webhook HMAC 签名密钥"
        open={Boolean(revealedSecret)}
        onOk={() => setRevealedSecret(null)}
        onCancel={() => setRevealedSecret(null)}
        footer={
          <Button type="primary" onClick={() => setRevealedSecret(null)}>
            我已保存
          </Button>
        }
      >
        <Alert
          type="warning"
          showIcon
          icon={<BellOutlined />}
          message="此密钥仅展示一次，用于校验 X-Webhook-Signature-256 签名。"
          style={{ marginBottom: 12 }}
        />
        <Typography.Text code copyable>
          {revealedSecret}
        </Typography.Text>
      </Modal>

      <Drawer
        title={`Webhook 投递日志 — ${deliveriesWebhook?.url || ""}`}
        width={740}
        open={Boolean(deliveriesWebhook)}
        onClose={() => setDeliveriesWebhook(null)}
      >
        <Table
          size="small"
          rowKey="id"
          loading={loadingDeliveries}
          dataSource={deliveries}
          pagination={{ pageSize: 10 }}
          columns={[
            { title: "事件", dataIndex: "event_type", render: (v: string) => <Tag>{v}</Tag> },
            { title: "状态", dataIndex: "status", render: (v: string) => <StatusTag value={v} /> },
            {
              title: "尝试 / HTTP",
              render: (_: unknown, r: WebhookDeliveryRecord) =>
                `${r.attempt_count}/${r.max_attempts} (${r.last_status_code ?? "-"})`,
            },
            { title: "错误", dataIndex: "last_error", render: (v: string | null) => v || "-" },
            { title: "时间", dataIndex: "created_at", render: (v: string) => formatDateTime(v) },
          ]}
        />
      </Drawer>
    </RequireActiveApp>
  );
}
