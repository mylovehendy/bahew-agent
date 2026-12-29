import { useState } from "react";
import {
  BookOutlined,
  CheckCircleOutlined,
  KeyOutlined,
  MessageOutlined,
  PlusOutlined,
  StopOutlined,
  WalletOutlined,
} from "@ant-design/icons";
import { List, useTable } from "@refinedev/antd";
import { useCreate, useUpdate } from "@refinedev/core";
import { useNavigate } from "react-router";
import {
  Alert,
  Button,
  Descriptions,
  Drawer,
  Form,
  Input,
  InputNumber,
  Modal,
  Space,
  Table,
  Typography,
  message,
} from "antd";
import { RequireActiveApp } from "../../components/RequireActiveApp";
import { StatusTag } from "../../components/StatusTag";
import { apiRequest } from "../../lib/apiClient";
import { formatDateTime, formatNumber } from "../../lib/format";
import type { AppUserRecord } from "../../types/api";

interface UserCreditsWallet {
  wallet_id: string;
  balance_credits: number;
  enforce_balance: boolean;
  updated_at: string;
}

interface UserCreditLedgerEntry {
  id: string;
  entry_type: string;
  amount_credits: number;
  balance_after_credits: number;
  model_key?: string | null;
  description?: string | null;
  created_at: string;
}

export function UserList() {
  const navigate = useNavigate();
  const [createOpen, setCreateOpen] = useState(false);
  const [mintedToken, setMintedToken] = useState<{ user: AppUserRecord; token: string } | null>(null);
  const [creditsDrawerUser, setCreditsDrawerUser] = useState<AppUserRecord | null>(null);
  const [walletInfo, setWalletInfo] = useState<UserCreditsWallet | null>(null);
  const [ledgerRows, setLedgerRows] = useState<UserCreditLedgerEntry[]>([]);
  const [loadingCredits, setLoadingCredits] = useState(false);

  const [createForm] = Form.useForm();
  const [topupForm] = Form.useForm();

  const { tableProps, setFilters } = useTable<AppUserRecord>({
    resource: "app-users",
    pagination: { pageSize: 10 },
  });

  const { mutate: createUser, mutation: createMutation } = useCreate<AppUserRecord>();
  const { mutate: updateUser } = useUpdate<AppUserRecord>();

  const handleCreate = (values: { external_sub: string; display_name: string; email?: string }) => {
    createUser(
      {
        resource: "app-users",
        values,
        successNotification: { message: "终端用户已创建", type: "success" },
      },
      {
        onSuccess: (res) => {
          setCreateOpen(false);
          createForm.resetFields();
          if (res.data.access_token) {
            setMintedToken({ user: res.data, token: res.data.access_token });
          }
        },
      },
    );
  };

  const handleMintToken = async (user: AppUserRecord) => {
    try {
      const res = await apiRequest<{ access_token: string }>(
        `/v1/apps/users/${encodeURIComponent(user.id)}/token`,
        { method: "POST", plane: "app", json: { expires_in_minutes: 1440 } },
      );
      setMintedToken({ user, token: res.access_token });
    } catch (err) {
      message.error(err instanceof Error ? err.message : "签发用户 JWT 失败");
    }
  };

  const openCreditsDrawer = async (user: AppUserRecord) => {
    setCreditsDrawerUser(user);
    setLoadingCredits(true);
    try {
      const [wallet, ledger] = await Promise.all([
        apiRequest<UserCreditsWallet>(`/v1/apps/users/${user.id}/credits`, { plane: "app" }),
        apiRequest<UserCreditLedgerEntry[]>(`/v1/apps/users/${user.id}/credits/ledger?limit=50`, {
          plane: "app",
        }),
      ]);
      setWalletInfo(wallet);
      setLedgerRows(ledger);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "加载用户积分失败");
    } finally {
      setLoadingCredits(false);
    }
  };

  const handleTopupCredits = async (values: {
    amount_credits: number;
    description?: string;
  }) => {
    if (!creditsDrawerUser) return;
    try {
      await apiRequest(`/v1/apps/users/${creditsDrawerUser.id}/credits/topup`, {
        method: "POST",
        plane: "app",
        json: values,
      });
      message.success(`已充值 ${values.amount_credits} 积分`);
      topupForm.resetFields();
      await openCreditsDrawer(creditsDrawerUser);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "充值失败");
    }
  };

  return (
    <RequireActiveApp>
      <List
        title="终端用户管理 (App Users)"
        headerButtons={
          <Space>
            <Input.Search
              allowClear
              placeholder="搜索 external_sub / 名称"
              style={{ width: 220 }}
              onSearch={(val) =>
                setFilters(
                  val
                    ? [{ field: "external_sub", operator: "contains", value: val }]
                    : [],
                )
              }
            />
            <Button type="primary" icon={<PlusOutlined />} onClick={() => setCreateOpen(true)}>
              新建终端用户
            </Button>
          </Space>
        }
      >
        <Table {...tableProps} rowKey="id">
          <Table.Column<AppUserRecord>
            title="用户名称 / external_sub"
            render={(_, r) => (
              <div>
                <Typography.Text strong>{r.display_name}</Typography.Text>
                <div style={{ fontSize: 12, color: "#8c8c8c" }}>
                  <code>{r.external_sub}</code>
                </div>
              </div>
            )}
          />
          <Table.Column<AppUserRecord>
            title="邮箱"
            dataIndex="email"
            render={(v: string | null) => v || "-"}
          />
          <Table.Column<AppUserRecord>
            title="状态"
            dataIndex="status"
            render={(v: string) => <StatusTag value={v} />}
          />
          <Table.Column<AppUserRecord>
            title="创建时间"
            dataIndex="created_at"
            render={(v: string) => formatDateTime(v)}
          />
          <Table.Column<AppUserRecord>
            title="操作"
            render={(_, record) => (
              <Space size="small">
                <Button
                  size="small"
                  icon={<KeyOutlined />}
                  disabled={record.status !== "active"}
                  onClick={() => void handleMintToken(record)}
                >
                  签发 JWT
                </Button>
                <Button
                  size="small"
                  icon={<WalletOutlined />}
                  onClick={() => void openCreditsDrawer(record)}
                >
                  媒体积分
                </Button>
                <Button
                  size="small"
                  icon={<MessageOutlined />}
                  onClick={() => navigate(`/conversations?user_id=${encodeURIComponent(record.id)}`)}
                >
                  会话
                </Button>
                <Button
                  size="small"
                  icon={<BookOutlined />}
                  onClick={() => navigate(`/memories?user_id=${encodeURIComponent(record.id)}`)}
                >
                  记忆
                </Button>
                <Button
                  size="small"
                  danger={record.status === "active"}
                  icon={record.status === "active" ? <StopOutlined /> : <CheckCircleOutlined />}
                  onClick={() =>
                    updateUser({
                      resource: "app-users",
                      id: record.id,
                      values: { status: record.status === "active" ? "disabled" : "active" },
                    })
                  }
                >
                  {record.status === "active" ? "禁用" : "启用"}
                </Button>
              </Space>
            )}
          />
        </Table>
      </List>

      <Modal
        title="创建终端用户"
        open={createOpen}
        onOk={() => createForm.submit()}
        onCancel={() => setCreateOpen(false)}
        confirmLoading={createMutation.isPending}
      >
        <Form form={createForm} layout="vertical" onFinish={handleCreate}>
          <Form.Item name="external_sub" label="业务方用户唯一标识 (external_sub)" rules={[{ required: true }]}>
            <Input placeholder="user-10001" />
          </Form.Item>
          <Form.Item name="display_name" label="显示名称" rules={[{ required: true }]}>
            <Input placeholder="张三" />
          </Form.Item>
          <Form.Item name="email" label="邮箱（可选）">
            <Input placeholder="user@example.com" />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title={`终端用户 Runtime JWT (${mintedToken?.user.display_name || ""})`}
        open={Boolean(mintedToken)}
        onOk={() => setMintedToken(null)}
        onCancel={() => setMintedToken(null)}
        footer={
          <Space>
            <Button
              onClick={async () => {
                if (mintedToken) {
                  await navigator.clipboard.writeText(mintedToken.token);
                  message.success("已复制 JWT");
                }
              }}
            >
              复制 Token
            </Button>
            <Button type="primary" onClick={() => setMintedToken(null)}>
              关闭
            </Button>
          </Space>
        }
      >
        {mintedToken && (
          <Space direction="vertical" style={{ width: "100%" }}>
            <Alert type="info" message="此令牌为终端用户 Runtime JWT，可用于客户端 SSE / WebSocket / AG-UI 请求。" />
            <Input.TextArea value={mintedToken.token} rows={4} readOnly />
          </Space>
        )}
      </Modal>

      <Drawer
        title={`媒体积分钱包 — ${creditsDrawerUser?.display_name || ""}`}
        width={620}
        open={Boolean(creditsDrawerUser)}
        onClose={() => setCreditsDrawerUser(null)}
        loading={loadingCredits}
      >
        <Space direction="vertical" size={16} style={{ width: "100%" }}>
          <Alert
            type="info"
            showIcon
            message="计费说明"
            description="终端用户媒体积分是本应用内部 C 端额度，开发者可直接免费发放/充值；当用户实际调用平台托管的生图/生视频算力（BYOK 除外）时，系统会自动按实际用量从应用信用钱包结算，不会在充值时重复扣费。"
          />
          {walletInfo && (
            <Descriptions bordered size="small" column={2}>
              <Descriptions.Item label="当前积分余额">
                <Typography.Text strong style={{ fontSize: 16, color: "#1677ff" }}>
                  {formatNumber(walletInfo.balance_credits)}
                </Typography.Text>
              </Descriptions.Item>
              <Descriptions.Item label="余额强校验">
                {walletInfo.enforce_balance ? "开启" : "关闭"}
              </Descriptions.Item>
            </Descriptions>
          )}

          <Form
            form={topupForm}
            layout="inline"
            initialValues={{ amount_credits: 100 }}
            onFinish={(v) => void handleTopupCredits(v)}
          >
            <Form.Item name="amount_credits" rules={[{ required: true }]}>
              <InputNumber min={1} placeholder="充值积分" />
            </Form.Item>
            <Form.Item name="description">
              <Input placeholder="备注说明" />
            </Form.Item>
            <Form.Item>
              <Button type="primary" htmlType="submit">
                充值积分
              </Button>
            </Form.Item>
          </Form>

          <Table
            size="small"
            rowKey="id"
            dataSource={ledgerRows}
            pagination={{ pageSize: 8 }}
            columns={[
              { title: "类型", dataIndex: "entry_type" },
              { title: "变动积分", dataIndex: "amount_credits" },
              { title: "余额", dataIndex: "balance_after_credits" },
              { title: "模型", dataIndex: "model_key", render: (v: string | null) => v || "-" },
              { title: "说明", dataIndex: "description", render: (v: string | null) => v || "-" },
              { title: "时间", dataIndex: "created_at", render: (v: string) => formatDateTime(v) },
            ]}
          />
        </Space>
      </Drawer>
    </RequireActiveApp>
  );
}
