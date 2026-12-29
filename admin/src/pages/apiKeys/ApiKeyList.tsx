import { useState } from "react";
import { CopyOutlined, PlusOutlined, SyncOutlined } from "@ant-design/icons";
import { DeleteButton, List, useTable } from "@refinedev/antd";
import { useCreate, useInvalidate } from "@refinedev/core";
import {
  Alert,
  Button,
  DatePicker,
  Form,
  Input,
  Modal,
  Select,
  Space,
  Table,
  Tag,
  Typography,
  message,
} from "antd";
import type { Dayjs } from "dayjs";
import { RequireActiveApp } from "../../components/RequireActiveApp";
import { StatusTag } from "../../components/StatusTag";
import { apiRequest } from "../../lib/apiClient";
import { formatDateTime } from "../../lib/format";
import type { ApiKeyRecord } from "../../types/api";

const AVAILABLE_SCOPES = [
  "agents:read",
  "agents:write",
  "conversations:write",
  "runs:write",
  "app:manage",
  "*",
];

export function ApiKeyList() {
  const invalidate = useInvalidate();
  const [createOpen, setCreateOpen] = useState(false);
  const [revealedKey, setRevealedKey] = useState<ApiKeyRecord | null>(null);
  const [rotatingId, setRotatingId] = useState<string | null>(null);
  const [form] = Form.useForm();

  const { tableProps } = useTable<ApiKeyRecord>({
    resource: "api-keys",
    pagination: { pageSize: 10 },
  });

  const { mutate: createKey, mutation: createMutation } = useCreate<ApiKeyRecord>();

  const handleCreate = (values: { name: string; scopes: string[]; expires_at?: Dayjs }) => {
    createKey(
      {
        resource: "api-keys",
        values: {
          name: values.name,
          scopes: values.scopes,
          expires_at: values.expires_at ? values.expires_at.toISOString() : undefined,
        },
        successNotification: { message: "API Key 创建成功", type: "success" },
      },
      {
        onSuccess: (res) => {
          setCreateOpen(false);
          form.resetFields();
          setRevealedKey(res.data);
        },
      },
    );
  };

  const handleRotate = async (id: string) => {
    setRotatingId(id);
    try {
      const res = await apiRequest<ApiKeyRecord>(`/v1/apps/api-keys/${id}/rotate`, {
        method: "POST",
        plane: "app",
        json: {},
      });
      setRevealedKey(res);
      await invalidate({ resource: "api-keys", invalidates: ["list"] });
      message.success("密钥已轮换，旧密钥立即失效");
    } catch (err) {
      message.error(err instanceof Error ? err.message : "轮换失败");
    } finally {
      setRotatingId(null);
    }
  };

  return (
    <RequireActiveApp>
      <List
        title="App API Keys 管理"
        headerButtons={
          <Button type="primary" icon={<PlusOutlined />} onClick={() => setCreateOpen(true)}>
            新建 API Key
          </Button>
        }
      >
        <Table {...tableProps} rowKey="id">
          <Table.Column<ApiKeyRecord> title="名称" dataIndex="name" />
          <Table.Column<ApiKeyRecord>
            title="前缀"
            dataIndex="key_prefix"
            render={(v: string) => <code>{v}...</code>}
          />
          <Table.Column<ApiKeyRecord>
            title="权限范围 (Scopes)"
            dataIndex="scopes"
            render={(scopes: string[]) => (
              <Space wrap size={4}>
                {(scopes || []).map((s) => (
                  <Tag key={s} color={s === "app:manage" || s === "*" ? "purple" : "blue"}>
                    {s}
                  </Tag>
                ))}
              </Space>
            )}
          />
          <Table.Column<ApiKeyRecord>
            title="状态"
            dataIndex="is_active"
            render={(v: boolean) => <StatusTag value={v ? "active" : "disabled"} />}
          />
          <Table.Column<ApiKeyRecord>
            title="过期时间"
            dataIndex="expires_at"
            render={(v: string | null) => formatDateTime(v)}
          />
          <Table.Column<ApiKeyRecord>
            title="最近使用"
            dataIndex="last_used_at"
            render={(v: string | null) => formatDateTime(v)}
          />
          <Table.Column<ApiKeyRecord>
            title="操作"
            render={(_, record) => (
              <Space size="small">
                <Button
                  size="small"
                  icon={<SyncOutlined />}
                  disabled={!record.is_active}
                  loading={rotatingId === record.id}
                  onClick={() => void handleRotate(record.id)}
                >
                  轮换
                </Button>
                <DeleteButton
                  size="small"
                  recordItemId={record.id}
                  confirmTitle="确认吊销此 API Key？吊销后立即失效。"
                />
              </Space>
            )}
          />
        </Table>
      </List>

      <Modal
        title="创建 App API Key"
        open={createOpen}
        onOk={() => form.submit()}
        onCancel={() => setCreateOpen(false)}
        confirmLoading={createMutation.isPending}
      >
        <Form
          form={form}
          layout="vertical"
          initialValues={{
            scopes: ["agents:read", "agents:write", "conversations:write", "runs:write", "app:manage"],
          }}
          onFinish={handleCreate}
        >
          <Form.Item name="name" label="密钥名称" rules={[{ required: true }]}>
            <Input placeholder="例如：backend-prod-key" />
          </Form.Item>
          <Form.Item name="scopes" label="Scopes" rules={[{ required: true }]}>
            <Select
              mode="multiple"
              options={AVAILABLE_SCOPES.map((s) => ({ label: s, value: s }))}
            />
          </Form.Item>
          <Form.Item name="expires_at" label="过期时间（可选，不填则永不过期）">
            <DatePicker showTime style={{ width: "100%" }} />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title="请立即保存原始 API Key"
        open={Boolean(revealedKey)}
        onOk={() => setRevealedKey(null)}
        onCancel={() => setRevealedKey(null)}
        footer={
          <Space>
            <Button
              icon={<CopyOutlined />}
              onClick={async () => {
                if (revealedKey?.raw_api_key) {
                  await navigator.clipboard.writeText(revealedKey.raw_api_key);
                  message.success("已复制 API Key");
                }
              }}
            >
              复制密钥
            </Button>
            <Button type="primary" onClick={() => setRevealedKey(null)}>
              关闭
            </Button>
          </Space>
        }
      >
        {revealedKey && (
          <Space direction="vertical" style={{ width: "100%" }}>
            <Alert
              type="warning"
              showIcon
              message="完整 API Key 仅展示这一次，请保存到您的服务端密钥配置中。"
            />
            <Typography.Text code copyable>
              {revealedKey.raw_api_key}
            </Typography.Text>
          </Space>
        )}
      </Modal>
    </RequireActiveApp>
  );
}
