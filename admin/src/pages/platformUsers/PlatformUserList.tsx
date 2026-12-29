import { useState } from "react";
import { CrownOutlined, PlusOutlined, ReloadOutlined } from "@ant-design/icons";
import { List, useTable } from "@refinedev/antd";
import { useCreate, useUpdate } from "@refinedev/core";
import {
  Alert,
  Button,
  Card,
  Form,
  Input,
  Modal,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Typography,
} from "antd";
import { StatusTag } from "../../components/StatusTag";
import { hasPlatformAdminAccess } from "../../lib/adminAccess";
import { formatDateTime } from "../../lib/format";
import { useAuthSession } from "../../lib/useAuthSession";
import type { PlatformAdminUserItem } from "../../types/api";

export function PlatformUserList() {
  const session = useAuthSession();
  const hasAdminAccess = hasPlatformAdminAccess(session);
  const [createOpen, setCreateOpen] = useState(false);
  const [form] = Form.useForm();

  const { tableProps, tableQuery } = useTable<PlatformAdminUserItem>({
    resource: "platform-users",
    pagination: { pageSize: 15 },
    queryOptions: { enabled: hasAdminAccess },
  });

  const { mutate: createUser, mutation: createMutation } =
    useCreate<PlatformAdminUserItem>();
  const { mutate: updateUser } = useUpdate<PlatformAdminUserItem>();

  if (!hasAdminAccess) {
    return (
      <Card title="平台账号管理 (/v1/platform/admin/users)">
        <Alert
          type="warning"
          showIcon
          message="无权限访问"
          description="该栏目仅限平台超级管理员访问。"
        />
      </Card>
    );
  }

  const handleCreate = (values: {
    email: string;
    password: string;
    display_name: string;
    role: "developer" | "superadmin";
    email_verified: boolean;
  }) => {
    createUser(
      {
        resource: "platform-users",
        values,
        successNotification: { message: "平台账号创建成功", type: "success" },
      },
      {
        onSuccess: () => {
          setCreateOpen(false);
          form.resetFields();
        },
      },
    );
  };

  return (
    <>
      <List
        title="平台账号管理（超级管理员）"
        headerButtons={
          <Space>
            <Button
              type="primary"
              icon={<PlusOutlined />}
              onClick={() => setCreateOpen(true)}
            >
              新建平台账号
            </Button>
            <Button
              icon={<ReloadOutlined />}
              onClick={() => void tableQuery.refetch()}
            >
              刷新
            </Button>
          </Space>
        }
      >
        <Table {...tableProps} rowKey="id">
          <Table.Column<PlatformAdminUserItem>
            title="开发者 / 管理员"
            render={(_, r) => (
              <div>
                <Space size={6}>
                  <strong>{r.display_name}</strong>
                  {r.role === "superadmin" && (
                    <Tag color="gold" icon={<CrownOutlined />}>
                      超级管理员
                    </Tag>
                  )}
                  {session.platformUser?.id === r.id && <Tag color="blue">当前账号</Tag>}
                </Space>
                <div style={{ fontSize: 12, color: "#8c8c8c" }}>
                  <code>{r.email}</code> · {r.id}
                </div>
              </div>
            )}
          />
          <Table.Column<PlatformAdminUserItem>
            title="角色"
            dataIndex="role"
            render={(v: string) => (
              <Tag color={v === "superadmin" ? "gold" : "default"}>
                {v || "developer"}
              </Tag>
            )}
          />
          <Table.Column<PlatformAdminUserItem>
            title="名下应用数"
            dataIndex="apps_count"
          />
          <Table.Column<PlatformAdminUserItem>
            title="邮箱验证"
            dataIndex="email_verified"
            render={(v: boolean) => (
              <Tag color={v ? "green" : "orange"}>{v ? "已验证" : "未验证"}</Tag>
            )}
          />
          <Table.Column<PlatformAdminUserItem>
            title="状态"
            dataIndex="status"
            render={(v: string) => <StatusTag value={v} />}
          />
          <Table.Column<PlatformAdminUserItem>
            title="创建时间"
            dataIndex="created_at"
            render={(v: string) => formatDateTime(v)}
          />
          <Table.Column<PlatformAdminUserItem>
            title="操作"
            render={(_, r) => {
              const isSelf = session.platformUser?.id === r.id;
              return (
                <Space size="small">
                  <Button
                    size="small"
                    disabled={isSelf}
                    onClick={() =>
                      updateUser({
                        resource: "platform-users",
                        id: r.id,
                        values: {
                          role: r.role === "superadmin" ? "developer" : "superadmin",
                        },
                        successNotification: { message: "角色已更新", type: "success" },
                      })
                    }
                  >
                    {r.role === "superadmin" ? "降为开发者" : "设为超管"}
                  </Button>
                  <Button
                    size="small"
                    danger={r.status === "active"}
                    disabled={isSelf}
                    onClick={() =>
                      updateUser({
                        resource: "platform-users",
                        id: r.id,
                        values: {
                          status: r.status === "active" ? "disabled" : "active",
                        },
                        successNotification: { message: "账号状态已更新", type: "success" },
                      })
                    }
                  >
                    {r.status === "active" ? "禁用" : "启用"}
                  </Button>
                </Space>
              );
            }}
          />
        </Table>
      </List>

      <Modal
        title="新建平台账号"
        open={createOpen}
        onOk={() => form.submit()}
        onCancel={() => setCreateOpen(false)}
        confirmLoading={createMutation.isPending}
      >
        <Form
          form={form}
          layout="vertical"
          initialValues={{ role: "developer", email_verified: true }}
          onFinish={handleCreate}
        >
          <Form.Item
            name="display_name"
            label="显示名称"
            rules={[{ required: true, message: "请输入显示名称" }]}
          >
            <Input placeholder="例如：运维管理员" />
          </Form.Item>
          <Form.Item
            name="email"
            label="邮箱"
            rules={[{ required: true, type: "email", message: "请输入有效邮箱" }]}
          >
            <Input placeholder="ops@example.com" />
          </Form.Item>
          <Form.Item
            name="password"
            label="密码（至少 8 位）"
            rules={[{ required: true, min: 8, message: "密码至少 8 位" }]}
          >
            <Input.Password />
          </Form.Item>
          <Form.Item name="role" label="角色">
            <Select
              options={[
                { label: "developer（普通开发者）", value: "developer" },
                { label: "superadmin（超级管理员）", value: "superadmin" },
              ]}
            />
          </Form.Item>
          <Form.Item
            name="email_verified"
            label="标记邮箱已验证"
            valuePropName="checked"
          >
            <Switch />
          </Form.Item>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            超级管理员可查看和管理全平台所有应用、开发者账号、运行流水、媒体网关与计费套餐。
          </Typography.Text>
        </Form>
      </Modal>
    </>
  );
}
