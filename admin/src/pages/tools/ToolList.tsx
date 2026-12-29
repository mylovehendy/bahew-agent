import { useMemo, useState } from "react";
import {
  AppstoreOutlined,
  EditOutlined,
  PlusOutlined,
  RobotOutlined,
} from "@ant-design/icons";
import { DeleteButton, List, useTable } from "@refinedev/antd";
import {
  Alert,
  Button,
  Drawer,
  Space,
  Table,
  Tabs,
  Tag,
  Typography,
  notification,
} from "antd";
import { useNavigate } from "react-router";
import { RequireActiveApp } from "../../components/RequireActiveApp";
import { StatusTag } from "../../components/StatusTag";
import { BUILTIN_TOOL_GROUPS } from "../../lib/agentConfigHelpers";
import { formatDateTime } from "../../lib/format";
import { TOOL_KIND_LABELS, summarizeToolRecord } from "../../lib/toolConfigHelpers";
import type { ToolRecord } from "../../types/api";
import { ToolEditorModal } from "./ToolEditorModal";

const { Text } = Typography;

export function ToolList() {
  const navigate = useNavigate();
  const [modalOpen, setModalOpen] = useState(false);
  const [editing, setEditing] = useState<ToolRecord | null>(null);
  const [activeTab, setActiveTab] = useState<string>("all");
  const [builtinDrawerOpen, setBuiltinDrawerOpen] = useState(false);

  const { tableProps } = useTable<ToolRecord>({
    resource: "tools",
    pagination: { pageSize: 20 },
  });

  const allRecords = useMemo(
    () => (Array.isArray(tableProps.dataSource) ? (tableProps.dataSource as ToolRecord[]) : []),
    [tableProps.dataSource],
  );
  const hasBuiltinRecords = useMemo(
    () => allRecords.some((r) => r.kind === "builtin"),
    [allRecords],
  );
  const filteredRecords = useMemo(
    () => (activeTab === "all" ? allRecords : allRecords.filter((r) => r.kind === activeTab)),
    [allRecords, activeTab],
  );

  const openCreate = () => {
    setEditing(null);
    setModalOpen(true);
  };

  const openEdit = (rec: ToolRecord) => {
    setEditing(rec);
    setModalOpen(true);
  };

  const handleSaved = (created: boolean, kind: string) => {
    if (!created) return;
    const label = TOOL_KIND_LABELS[kind]?.label || kind;
    notification.success({
      message: `${label} 已注册到当前应用`,
      description: "下一步：前往 Agent 编辑页的「已注册工具」中勾选挂载即可生效。",
      btn: (
        <Button
          size="small"
          type="primary"
          icon={<RobotOutlined />}
          onClick={() => navigate("/agents")}
        >
          前往 Agent 管理
        </Button>
      ),
      duration: 6,
    });
  };

  const tabItems = [
    { key: "all", label: `全部 (${allRecords.length})` },
    {
      key: "mcp_server",
      label: `远程 MCP (${allRecords.filter((r) => r.kind === "mcp_server").length})`,
    },
    {
      key: "openapi",
      label: `REST API (${allRecords.filter((r) => r.kind === "openapi").length})`,
    },
    {
      key: "skill",
      label: `Agent Skill (${allRecords.filter((r) => r.kind === "skill").length})`,
    },
    ...(hasBuiltinRecords
      ? [
          {
            key: "builtin",
            label: `内置工具 (${allRecords.filter((r) => r.kind === "builtin").length})`,
          },
        ]
      : []),
  ];

  return (
    <RequireActiveApp>
      <List
        title="工具、MCP 与 Skill 注册表 (/v1/tools)"
        headerButtons={
          <Space>
            <Button icon={<AppstoreOutlined />} onClick={() => setBuiltinDrawerOpen(true)}>
              查看平台内置工具
            </Button>
            <Button type="primary" icon={<PlusOutlined />} onClick={openCreate}>
              添加工具 / Skill
            </Button>
          </Space>
        }
      >
        <Alert
          style={{ marginBottom: 16 }}
          type="info"
          showIcon
          message="在此为当前应用注册外部 MCP 服务、REST API（OpenAPI）或自定义 Agent Skill。"
          description="注册完成后，请前往 Agent 编辑页的「已注册工具」中勾选挂载。平台内置工具（联网搜索、图像生成、记忆检索等）无需在此注册。"
          action={
            <Button size="small" icon={<RobotOutlined />} onClick={() => navigate("/agents")}>
              去配置 Agent
            </Button>
          }
        />

        <Tabs
          activeKey={activeTab}
          onChange={setActiveTab}
          items={tabItems}
          style={{ marginBottom: 8 }}
        />

        <Table {...tableProps} dataSource={filteredRecords} rowKey="id">
          <Table.Column<ToolRecord>
            title="名称 / Slug"
            render={(_, r) => (
              <div>
                <strong>{r.name}</strong>
                <div style={{ fontSize: 12, color: "#8c8c8c" }}>
                  <code>{r.slug}</code>
                </div>
              </div>
            )}
          />
          <Table.Column<ToolRecord>
            title="类型"
            dataIndex="kind"
            width={120}
            render={(v: string) => {
              const meta = TOOL_KIND_LABELS[v] || { label: v, color: "blue" };
              return <Tag color={meta.color}>{meta.label}</Tag>;
            }}
          />
          <Table.Column<ToolRecord>
            title="配置摘要"
            render={(_, r) => (
              <Text
                style={{ fontSize: 12, maxWidth: 320 }}
                ellipsis={{ tooltip: summarizeToolRecord(r) }}
              >
                {summarizeToolRecord(r)}
              </Text>
            )}
          />
          <Table.Column<ToolRecord>
            title="状态"
            dataIndex="is_enabled"
            width={90}
            render={(v: boolean) => <StatusTag value={v ? "active" : "disabled"} />}
          />
          <Table.Column<ToolRecord>
            title="描述"
            dataIndex="description"
            render={(v: string | null) => v || "-"}
          />
          <Table.Column<ToolRecord>
            title="更新时间"
            dataIndex="updated_at"
            width={160}
            render={(v: string) => formatDateTime(v)}
          />
          <Table.Column<ToolRecord>
            title="操作"
            width={120}
            render={(_, record) => (
              <Space size="small">
                <Button size="small" icon={<EditOutlined />} onClick={() => openEdit(record)}>
                  编辑
                </Button>
                <DeleteButton hideText size="small" recordItemId={record.id} />
              </Space>
            )}
          />
        </Table>
      </List>

      <ToolEditorModal
        open={modalOpen}
        editing={editing}
        onClose={() => setModalOpen(false)}
        onSaved={handleSaved}
      />

      <Drawer
        title="平台内置工具目录（只读）"
        open={builtinDrawerOpen}
        onClose={() => setBuiltinDrawerOpen(false)}
        width={480}
        extra={
          <Button type="primary" size="small" onClick={() => navigate("/agents")}>
            前往 Agent 启用
          </Button>
        }
      >
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 16 }}
          message="以下内置工具开箱即用，直接在 Agent 编辑页的「启用工具」中勾选即可，无需在此注册。"
        />
        <Space direction="vertical" style={{ width: "100%" }} size={16}>
          {BUILTIN_TOOL_GROUPS.map((group) => (
            <div key={group.label}>
              <Typography.Title level={5} style={{ marginTop: 0, marginBottom: 8 }}>
                {group.label}
              </Typography.Title>
              <Space wrap size={[6, 8]}>
                {group.options.map((opt) => (
                  <Tag key={opt.value}>{opt.label}</Tag>
                ))}
              </Space>
            </div>
          ))}
        </Space>
      </Drawer>
    </RequireActiveApp>
  );
}
