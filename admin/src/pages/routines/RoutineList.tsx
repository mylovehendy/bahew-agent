import { useMemo, useState } from "react";
import {
  EditOutlined,
  PauseCircleOutlined,
  PlayCircleOutlined,
  PlusOutlined,
  ReloadOutlined,
  ThunderboltOutlined,
} from "@ant-design/icons";
import { DeleteButton, List, useTable } from "@refinedev/antd";
import { useCreate, useCustom, useInvalidate, useUpdate } from "@refinedev/core";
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
import { useNavigate } from "react-router";
import { RequireActiveApp } from "../../components/RequireActiveApp";
import { StatusTag } from "../../components/StatusTag";
import { apiRequest } from "../../lib/apiClient";
import { formatDateTime, shortId } from "../../lib/format";
import { getCustomList } from "../../lib/refineHelpers";
import { useAuthSession } from "../../lib/useAuthSession";
import type {
  AgentRecord,
  AppUserRecord,
  RoutineRecord,
  TriggerAgentResponse,
  TriggerRoutineResponse,
} from "../../types/api";

const CRON_PRESETS = [
  { label: "每 15 分钟", value: "*/15 * * * *" },
  { label: "每小时", value: "0 * * * *" },
  { label: "每日 09:00", value: "0 9 * * *" },
  { label: "每周一 09:00", value: "0 9 * * 1" },
];

const TIMEZONE_OPTIONS = [
  { label: "UTC", value: "UTC" },
  { label: "Asia/Shanghai", value: "Asia/Shanghai" },
  { label: "Asia/Tokyo", value: "Asia/Tokyo" },
  { label: "America/New_York", value: "America/New_York" },
];

export function RoutineList() {
  const session = useAuthSession();
  const navigate = useNavigate();
  const invalidate = useInvalidate();

  const [modalOpen, setModalOpen] = useState(false);
  const [editing, setEditing] = useState<RoutineRecord | null>(null);
  const [triggeringId, setTriggeringId] = useState<string | null>(null);
  const [lastTriggerResult, setLastTriggerResult] =
    useState<TriggerRoutineResponse | null>(null);

  const [ambientOpen, setAmbientOpen] = useState(false);
  const [ambientSubmitting, setAmbientSubmitting] = useState(false);
  const [ambientResult, setAmbientResult] =
    useState<TriggerAgentResponse | null>(null);

  const [form] = Form.useForm();
  const [ambientForm] = Form.useForm();

  const { tableProps, setFilters, tableQuery } = useTable<RoutineRecord>({
    resource: "routines",
    pagination: { pageSize: 12 },
  });

  const agentsQuery = useCustom<AgentRecord[]>({
    url: "/v1/agents",
    method: "get",
    queryOptions: { enabled: Boolean(session.activeApp?.id) },
  });
  const usersQuery = useCustom<AppUserRecord[]>({
    url: "/v1/apps/users",
    method: "get",
    config: { query: { limit: 500 } },
    queryOptions: { enabled: Boolean(session.activeApp?.id) },
  });

  const agents = getCustomList(agentsQuery);
  const users = getCustomList(usersQuery);

  const agentMap = useMemo(() => {
    const map = new Map<string, AgentRecord>();
    for (const a of agents) map.set(a.id, a);
    return map;
  }, [agents]);

  const userMap = useMemo(() => {
    const map = new Map<string, AppUserRecord>();
    for (const u of users) map.set(u.id, u);
    return map;
  }, [users]);

  const { mutate: createRoutine, mutation: createMutation } =
    useCreate<RoutineRecord>();
  const { mutate: updateRoutine, mutation: updateMutation } =
    useUpdate<RoutineRecord>();

  const openCreate = () => {
    setEditing(null);
    form.resetFields();
    form.setFieldsValue({
      agent_id: agents[0]?.id,
      cron_expression: "0 9 * * *",
      timezone: "Asia/Shanghai",
      status: "active",
      allowed_secret_keys: [],
      config_json: "{}",
    });
    setModalOpen(true);
  };

  const openEdit = (rec: RoutineRecord) => {
    setEditing(rec);
    form.setFieldsValue({
      agent_id: rec.agent_id,
      user_id: rec.user_id,
      name: rec.name,
      description: rec.description || "",
      prompt: rec.prompt,
      cron_expression: rec.cron_expression,
      timezone: rec.timezone,
      status: rec.status,
      allowed_secret_keys: rec.allowed_secret_keys || [],
      config_json: JSON.stringify(rec.config || {}, null, 2),
    });
    setModalOpen(true);
  };

  const handleSave = (values: {
    agent_id: string;
    user_id?: string;
    name: string;
    description?: string;
    prompt: string;
    cron_expression: string;
    timezone: string;
    status: "active" | "paused" | "disabled";
    allowed_secret_keys?: string[];
    config_json?: string;
  }) => {
    let config: Record<string, unknown> = {};
    try {
      config = values.config_json?.trim()
        ? (JSON.parse(values.config_json) as Record<string, unknown>)
        : {};
    } catch {
      message.error("config JSON 格式无效");
      return;
    }

    if (editing) {
      updateRoutine(
        {
          resource: "routines",
          id: editing.id,
          values: {
            name: values.name,
            prompt: values.prompt,
            cron_expression: values.cron_expression,
            timezone: values.timezone,
            status: values.status,
            allowed_secret_keys: values.allowed_secret_keys || [],
            config,
          },
          successNotification: { message: "定时任务已更新", type: "success" },
        },
        { onSuccess: () => setModalOpen(false) },
      );
    } else {
      createRoutine(
        {
          resource: "routines",
          values: {
            agent_id: values.agent_id,
            user_id: values.user_id || undefined,
            name: values.name,
            description: values.description || null,
            prompt: values.prompt,
            cron_expression: values.cron_expression,
            timezone: values.timezone,
            status: values.status,
            allowed_secret_keys: values.allowed_secret_keys || [],
            config,
          },
          successNotification: { message: "定时任务已创建", type: "success" },
        },
        { onSuccess: () => setModalOpen(false) },
      );
    }
  };

  const handleTogglePause = (rec: RoutineRecord) => {
    const nextStatus = rec.status === "active" ? "paused" : "active";
    updateRoutine({
      resource: "routines",
      id: rec.id,
      values: { status: nextStatus },
      successNotification: {
        message: nextStatus === "active" ? "已恢复调度" : "已暂停调度",
        type: "success",
      },
    });
  };

  const handleTriggerNow = async (rec: RoutineRecord) => {
    setTriggeringId(rec.id);
    try {
      const res = await apiRequest<TriggerRoutineResponse>(
        `/v1/routines/${encodeURIComponent(rec.id)}/trigger`,
        { method: "POST", plane: "app" },
      );
      setLastTriggerResult(res);
      message.success(`已立即触发执行 (Run ${shortId(res.run_id)})`);
      await invalidate({ resource: "routines", invalidates: ["list"] });
    } catch (err) {
      message.error(err instanceof Error ? err.message : "触发失败");
    } finally {
      setTriggeringId(null);
    }
  };

  const handleAmbientTrigger = async (values: {
    agent_id: string;
    event_type: string;
    event_id?: string;
    source?: string;
    message?: string;
    payload_json?: string;
    headless: boolean;
  }) => {
    let payload: Record<string, unknown> = {};
    try {
      payload = values.payload_json?.trim()
        ? (JSON.parse(values.payload_json) as Record<string, unknown>)
        : {};
    } catch {
      message.error("payload JSON 格式无效");
      return;
    }
    setAmbientSubmitting(true);
    try {
      const res = await apiRequest<TriggerAgentResponse>(
        `/v1/agents/${encodeURIComponent(values.agent_id)}/trigger`,
        {
          method: "POST",
          plane: "app",
          json: {
            event_type: values.event_type,
            event_id: values.event_id?.trim() || undefined,
            source: values.source?.trim() || undefined,
            message: values.message?.trim() || undefined,
            payload,
            headless: values.headless,
          },
        },
      );
      setAmbientResult(res);
      message.success(
        res.deduplicated
          ? `命中幂等去重，返回已有 Run ${shortId(res.run_id)}`
          : `Ambient 事件已触发 Run ${shortId(res.run_id)}`,
      );
    } catch (err) {
      message.error(err instanceof Error ? err.message : "触发事件失败");
    } finally {
      setAmbientSubmitting(false);
    }
  };

  return (
    <RequireActiveApp>
      <Space direction="vertical" size={12} style={{ width: "100%" }}>
        {lastTriggerResult && (
          <Alert
            type="success"
            closable
            showIcon
            onClose={() => setLastTriggerResult(null)}
            message={
              <Space>
                <span>
                  定时任务已触发：Run <code>{shortId(lastTriggerResult.run_id)}</code>
                  （状态：{lastTriggerResult.status}）
                </span>
                <Button size="small" type="link" onClick={() => navigate("/runs")}>
                  前往 Runs 监控
                </Button>
              </Space>
            }
          />
        )}

        <List
          title="定时任务 Routines 与 Ambient 事件触发"
          headerButtons={
            <Space wrap>
              <Select
                allowClear
                placeholder="按状态筛选"
                style={{ width: 140 }}
                onChange={(val) =>
                  setFilters(
                    val ? [{ field: "status", operator: "eq", value: val }] : [],
                  )
                }
                options={[
                  { label: "active", value: "active" },
                  { label: "paused", value: "paused" },
                  { label: "disabled", value: "disabled" },
                ]}
              />
              <Button
                icon={<ThunderboltOutlined />}
                onClick={() => {
                  setAmbientResult(null);
                  ambientForm.resetFields();
                  ambientForm.setFieldsValue({
                    agent_id: agents[0]?.id,
                    event_type: "custom_event",
                    payload_json: "{}",
                    headless: true,
                  });
                  setAmbientOpen(true);
                }}
              >
                事件触发 (Ambient)
              </Button>
              <Button
                icon={<ReloadOutlined />}
                onClick={() => void tableQuery.refetch()}
              >
                刷新
              </Button>
              <Button type="primary" icon={<PlusOutlined />} onClick={openCreate}>
                新建定时任务
              </Button>
            </Space>
          }
        >
          <Table {...tableProps} rowKey="id">
            <Table.Column<RoutineRecord>
              title="任务名称 / Prompt"
              render={(_, r) => (
                <div style={{ maxWidth: 280 }}>
                  <strong>{r.name}</strong>
                  <Typography.Paragraph
                    type="secondary"
                    ellipsis={{ rows: 1 }}
                    style={{ margin: 0, fontSize: 12 }}
                  >
                    {r.prompt}
                  </Typography.Paragraph>
                </div>
              )}
            />
            <Table.Column<RoutineRecord>
              title="Agent / 用户"
              render={(_, r) => {
                const ag = agentMap.get(r.agent_id);
                const usr = userMap.get(r.user_id);
                return (
                  <div style={{ fontSize: 12 }}>
                    <div>
                      Agent:{" "}
                      {ag ? (
                        <a onClick={() => navigate(`/agents/show/${ag.id}`)}>
                          {ag.name}
                        </a>
                      ) : (
                        <code>{shortId(r.agent_id)}</code>
                      )}
                    </div>
                    <div>
                      User:{" "}
                      {usr ? usr.display_name : <code>{shortId(r.user_id)}</code>}
                    </div>
                  </div>
                );
              }}
            />
            <Table.Column<RoutineRecord>
              title="Cron / 时区"
              render={(_, r) => (
                <div>
                  <Tag color="geekblue">{r.cron_expression}</Tag>
                  <div style={{ fontSize: 11, color: "#8c8c8c" }}>{r.timezone}</div>
                </div>
              )}
            />
            <Table.Column<RoutineRecord>
              title="状态"
              dataIndex="status"
              render={(v: string) => <StatusTag value={v} />}
            />
            <Table.Column<RoutineRecord>
              title="执行统计 / 上次结果"
              render={(_, r) => (
                <div style={{ fontSize: 12 }}>
                  <div>累计: {r.run_count} 次</div>
                  <div>
                    上次:{" "}
                    {r.last_status ? <StatusTag value={r.last_status} /> : "-"}
                  </div>
                </div>
              )}
            />
            <Table.Column<RoutineRecord>
              title="下次运行"
              dataIndex="next_run_at"
              render={(v: string | null) => formatDateTime(v)}
            />
            <Table.Column<RoutineRecord>
              title="操作"
              render={(_, record) => (
                <Space size="small" wrap>
                  <Button
                    size="small"
                    type="primary"
                    ghost
                    icon={<ThunderboltOutlined />}
                    loading={triggeringId === record.id}
                    onClick={() => void handleTriggerNow(record)}
                  >
                    立即触发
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
                    onClick={() => handleTogglePause(record)}
                  >
                    {record.status === "active" ? "暂停" : "恢复"}
                  </Button>
                  <Button
                    size="small"
                    icon={<EditOutlined />}
                    onClick={() => openEdit(record)}
                  />
                  <DeleteButton hideText size="small" recordItemId={record.id} />
                </Space>
              )}
            />
          </Table>
        </List>
      </Space>

      <Modal
        title={editing ? `编辑定时任务: ${editing.name}` : "新建定时任务 Routine"}
        open={modalOpen}
        onOk={() => form.submit()}
        onCancel={() => setModalOpen(false)}
        confirmLoading={createMutation.isPending || updateMutation.isPending}
        width={680}
      >
        <Form form={form} layout="vertical" onFinish={handleSave}>
          <Space style={{ width: "100%" }} size={12} wrap>
            <Form.Item
              name="agent_id"
              label="目标 Agent"
              rules={[{ required: true }]}
              style={{ minWidth: 260 }}
            >
              <Select
                showSearch
                disabled={Boolean(editing)}
                optionFilterProp="label"
                options={agents.map((a) => ({
                  label: `${a.name} (${a.slug})`,
                  value: a.id,
                }))}
              />
            </Form.Item>
            <Form.Item
              name="user_id"
              label="归属终端用户（可选）"
              style={{ minWidth: 240 }}
            >
              <Select
                allowClear
                showSearch
                disabled={Boolean(editing)}
                optionFilterProp="label"
                placeholder="默认使用当前服务账户"
                options={users.map((u) => ({
                  label: `${u.display_name} (${u.external_sub})`,
                  value: u.id,
                }))}
              />
            </Form.Item>
          </Space>

          <Form.Item name="name" label="任务名称" rules={[{ required: true }]}>
            <Input placeholder="每日早报生成" />
          </Form.Item>
          {!editing && (
            <Form.Item name="description" label="描述（可选）">
              <Input />
            </Form.Item>
          )}
          <Form.Item name="prompt" label="执行 Prompt" rules={[{ required: true }]}>
            <Input.TextArea rows={3} placeholder="总结昨日关键指标并给出异常建议" />
          </Form.Item>

          <Form.Item
            name="cron_expression"
            label="Cron 表达式"
            rules={[{ required: true }]}
            extra={
              <Space wrap size={4} style={{ marginTop: 4 }}>
                {CRON_PRESETS.map((p) => (
                  <Tag
                    key={p.value}
                    style={{ cursor: "pointer" }}
                    onClick={() => form.setFieldValue("cron_expression", p.value)}
                  >
                    {p.label}: {p.value}
                  </Tag>
                ))}
              </Space>
            }
          >
            <Input placeholder="0 9 * * *" style={{ fontFamily: "monospace" }} />
          </Form.Item>

          <Space size={12} wrap>
            <Form.Item name="timezone" label="时区" style={{ minWidth: 180 }}>
              <Select mode="tags" maxCount={1} options={TIMEZONE_OPTIONS} />
            </Form.Item>
            <Form.Item name="status" label="状态" style={{ minWidth: 150 }}>
              <Select
                options={[
                  { label: "active", value: "active" },
                  { label: "paused", value: "paused" },
                  { label: "disabled", value: "disabled" },
                ]}
              />
            </Form.Item>
          </Space>

          <Form.Item
            name="allowed_secret_keys"
            label="允许注入的凭据 Key（可选）"
          >
            <Select mode="tags" placeholder="输入 secret key 名后回车" />
          </Form.Item>
          <Form.Item name="config_json" label="扩展配置 (config JSON)">
            <Input.TextArea rows={4} style={{ fontFamily: "monospace" }} />
          </Form.Item>
        </Form>
      </Modal>

      <Drawer
        title="Ambient 事件触发调试 (/v1/agents/{id}/trigger)"
        width={560}
        open={ambientOpen}
        onClose={() => setAmbientOpen(false)}
      >
        <Space direction="vertical" size={16} style={{ width: "100%" }}>
          <Form
            form={ambientForm}
            layout="vertical"
            onFinish={(v) => void handleAmbientTrigger(v)}
          >
            <Form.Item
              name="agent_id"
              label="目标 Agent"
              rules={[{ required: true }]}
            >
              <Select
                showSearch
                optionFilterProp="label"
                options={agents.map((a) => ({
                  label: `${a.name} (${a.slug})`,
                  value: a.id,
                }))}
              />
            </Form.Item>
            <Form.Item
              name="event_type"
              label="event_type"
              rules={[{ required: true }]}
            >
              <Input placeholder="order.created" />
            </Form.Item>
            <Form.Item name="event_id" label="event_id（可选，用于幂等去重）">
              <Input placeholder="evt-20261219-001" />
            </Form.Item>
            <Form.Item name="source" label="source（可选）">
              <Input placeholder="admin-console" />
            </Form.Item>
            <Form.Item name="message" label="附带文本消息（可选）">
              <Input.TextArea rows={2} placeholder="收到高价值事件，请执行风控审查" />
            </Form.Item>
            <Form.Item name="payload_json" label="结构化 payload (JSON)">
              <Input.TextArea rows={5} style={{ fontFamily: "monospace" }} />
            </Form.Item>
            <Form.Item name="headless" label="无头沙箱模式 (headless)" valuePropName="checked">
              <Switch />
            </Form.Item>
            <Button
              type="primary"
              htmlType="submit"
              icon={<ThunderboltOutlined />}
              loading={ambientSubmitting}
            >
              发送事件触发 Run
            </Button>
          </Form>

          {ambientResult && (
            <Alert
              type="info"
              showIcon
              message={
                ambientResult.deduplicated
                  ? "幂等重放：返回已存在的 Run"
                  : "已创建并调度后台 Run"
              }
              description={
                <Space direction="vertical" size={4}>
                  <div>
                    Run ID: <code>{ambientResult.run_id}</code>
                  </div>
                  <div>
                    Conversation ID: <code>{ambientResult.conversation_id}</code>
                  </div>
                  <div>
                    状态: <StatusTag value={ambientResult.status} />
                  </div>
                  <Button
                    size="small"
                    type="link"
                    style={{ paddingLeft: 0 }}
                    onClick={() => navigate("/runs")}
                  >
                    前往 Runs 监控查看执行详情
                  </Button>
                </Space>
              }
            />
          )}
        </Space>
      </Drawer>
    </RequireActiveApp>
  );
}
