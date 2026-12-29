import { useCallback, useEffect, useMemo, useState } from "react";
import {
  DeleteOutlined,
  EyeOutlined,
  FileTextOutlined,
  HistoryOutlined,
  InboxOutlined,
  PlusOutlined,
  ReloadOutlined,
  RollbackOutlined,
  SyncOutlined,
} from "@ant-design/icons";
import { useCustom } from "@refinedev/core";
import {
  Alert,
  Button,
  Card,
  Collapse,
  Descriptions,
  Drawer,
  Empty,
  Form,
  Input,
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
  theme,
} from "antd";
import { useSearchParams } from "react-router";
import { RequireActiveApp } from "../../components/RequireActiveApp";
import { StatusTag } from "../../components/StatusTag";
import { formatDateTime, shortId } from "../../lib/format";
import { getCustomList } from "../../lib/refineHelpers";
import { useAuthSession } from "../../lib/useAuthSession";
import { requestAsEndUser } from "../../lib/userImpersonation";
import type {
  AdkSessionBindingRecord,
  AgentRecord,
  AppUserRecord,
  ArtifactDetailRecord,
  ConversationRecord,
  ConversationStateRecord,
} from "../../types/api";

function renderMessageText(msg: Record<string, unknown>): string {
  const content = msg.content;
  if (typeof content === "string") return content;
  if (Array.isArray(content)) {
    return content
      .map((part) => {
        if (typeof part === "string") return part;
        if (part && typeof part === "object" && "text" in part) {
          return String((part as { text?: unknown }).text ?? "");
        }
        return JSON.stringify(part);
      })
      .filter(Boolean)
      .join("\n");
  }
  if (msg.text !== undefined) return String(msg.text);
  if (msg.toolCalls || msg.tool_calls) {
    return JSON.stringify(msg.toolCalls || msg.tool_calls, null, 2);
  }
  return JSON.stringify(msg, null, 2);
}

export function ConversationList() {
  const { token } = theme.useToken();
  const session = useAuthSession();
  const [searchParams, setSearchParams] = useSearchParams();
  const appId = session.activeApp?.id || "";

  const [selectedUserId, setSelectedUserId] = useState<string>(
    searchParams.get("user_id") || "",
  );
  const [statusFilter, setStatusFilter] = useState<string | undefined>(undefined);
  const [conversations, setConversations] = useState<ConversationRecord[]>([]);
  const [loadingList, setLoadingList] = useState(false);

  const [createOpen, setCreateOpen] = useState(false);
  const [createForm] = Form.useForm();

  const [inspectConv, setInspectConv] = useState<ConversationRecord | null>(null);
  const [inspectLoading, setInspectLoading] = useState(false);
  const [messages, setMessages] = useState<Array<Record<string, unknown>>>([]);
  const [showRawMessages, setShowRawMessages] = useState(false);
  const [bindings, setBindings] = useState<AdkSessionBindingRecord[]>([]);
  const [stateInfo, setStateInfo] = useState<ConversationStateRecord | null>(null);
  const [artifacts, setArtifacts] = useState<string[]>([]);
  const [artifactDetail, setArtifactDetail] =
    useState<ArtifactDetailRecord | null>(null);
  const [artifactModalOpen, setArtifactModalOpen] = useState(false);
  const [artifactForm] = Form.useForm();
  const [rewindInvId, setRewindInvId] = useState("");
  const [rewinding, setRewinding] = useState(false);
  const [rotating, setRotating] = useState(false);

  const usersQuery = useCustom<AppUserRecord[]>({
    url: "/v1/apps/users",
    method: "get",
    config: { query: { limit: 500 } },
    queryOptions: { enabled: Boolean(appId) },
  });
  const agentsQuery = useCustom<AgentRecord[]>({
    url: "/v1/agents",
    method: "get",
    queryOptions: { enabled: Boolean(appId) },
  });

  const users = getCustomList(usersQuery);
  const agents = getCustomList(agentsQuery);

  const agentMap = useMemo(() => {
    const map = new Map<string, AgentRecord>();
    for (const a of agents) map.set(a.id, a);
    return map;
  }, [agents]);

  useEffect(() => {
    if (users.length === 0) return;
    const paramId = searchParams.get("user_id");
    if (paramId && users.some((u) => u.id === paramId)) {
      if (selectedUserId !== paramId) setSelectedUserId(paramId);
      return;
    }
    if (!selectedUserId || !users.some((u) => u.id === selectedUserId)) {
      const firstActive = users.find((u) => u.status === "active") || users[0];
      setSelectedUserId(firstActive.id);
    }
  }, [users, searchParams, selectedUserId]);

  const loadConversations = useCallback(async () => {
    if (!appId || !selectedUserId) {
      setConversations([]);
      return;
    }
    setLoadingList(true);
    try {
      const rows = await requestAsEndUser<ConversationRecord[]>({
        appId,
        userId: selectedUserId,
        path: "/v1/conversations",
      });
      setConversations(rows);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "加载会话列表失败");
    } finally {
      setLoadingList(false);
    }
  }, [appId, selectedUserId]);

  useEffect(() => {
    void loadConversations();
  }, [loadConversations]);

  const handleUserChange = (uid: string) => {
    setSelectedUserId(uid);
    const next = new URLSearchParams(searchParams);
    next.set("user_id", uid);
    setSearchParams(next, { replace: true });
    setInspectConv(null);
  };

  const visibleConversations = useMemo(() => {
    if (!statusFilter) return conversations;
    return conversations.filter((c) => c.status === statusFilter);
  }, [conversations, statusFilter]);

  const handleCreateConversation = async (values: {
    agent_id: string;
    title: string;
  }) => {
    if (!appId || !selectedUserId) return;
    try {
      const created = await requestAsEndUser<ConversationRecord>({
        appId,
        userId: selectedUserId,
        path: "/v1/conversations",
        method: "POST",
        json: values,
      });
      message.success("会话已创建");
      setCreateOpen(false);
      createForm.resetFields();
      await loadConversations();
      void openInspector(created);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "创建会话失败");
    }
  };

  const handleToggleArchive = async (conv: ConversationRecord) => {
    if (!appId || !selectedUserId) return;
    const nextStatus = conv.status === "archived" ? "active" : "archived";
    try {
      await requestAsEndUser<ConversationRecord>({
        appId,
        userId: selectedUserId,
        path: `/v1/conversations/${encodeURIComponent(conv.id)}`,
        method: "PATCH",
        json: { status: nextStatus },
      });
      message.success(nextStatus === "archived" ? "已归档会话" : "已恢复会话");
      await loadConversations();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "更新会话状态失败");
    }
  };

  const handleDeleteConversation = async (conv: ConversationRecord) => {
    if (!appId || !selectedUserId) return;
    try {
      await requestAsEndUser<void>({
        appId,
        userId: selectedUserId,
        path: `/v1/conversations/${encodeURIComponent(conv.id)}`,
        method: "DELETE",
      });
      message.success("会话已删除");
      if (inspectConv?.id === conv.id) setInspectConv(null);
      await loadConversations();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "删除会话失败");
    }
  };

  const openInspector = async (conv: ConversationRecord) => {
    if (!appId || !selectedUserId) return;
    setInspectConv(conv);
    setArtifactDetail(null);
    setInspectLoading(true);
    try {
      const [msgList, bindingList, st, artKeys] = await Promise.all([
        requestAsEndUser<Array<Record<string, unknown>>>({
          appId,
          userId: selectedUserId,
          path: `/v1/conversations/${encodeURIComponent(conv.id)}/messages`,
        }),
        requestAsEndUser<AdkSessionBindingRecord[]>({
          appId,
          userId: selectedUserId,
          path: `/v1/conversations/${encodeURIComponent(conv.id)}/adk-sessions`,
        }),
        requestAsEndUser<ConversationStateRecord>({
          appId,
          userId: selectedUserId,
          path: `/v1/conversations/${encodeURIComponent(conv.id)}/state`,
        }),
        requestAsEndUser<string[]>({
          appId,
          userId: selectedUserId,
          path: `/v1/conversations/${encodeURIComponent(conv.id)}/artifacts`,
        }),
      ]);
      setMessages(msgList);
      setBindings(bindingList);
      setStateInfo(st);
      setArtifacts(artKeys);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "读取会话详情失败");
    } finally {
      setInspectLoading(false);
    }
  };

  const handleRotateSession = async () => {
    if (!inspectConv || !appId || !selectedUserId) return;
    setRotating(true);
    try {
      const updated = await requestAsEndUser<ConversationRecord>({
        appId,
        userId: selectedUserId,
        path: `/v1/conversations/${encodeURIComponent(inspectConv.id)}/rotate-session`,
        method: "POST",
      });
      message.success(`已轮换 ADK Session 至第 ${updated.session_generation} 代`);
      await loadConversations();
      await openInspector(updated);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "轮换 Session 失败");
    } finally {
      setRotating(false);
    }
  };

  const handleRewind = async () => {
    if (!inspectConv || !appId || !selectedUserId || !rewindInvId.trim()) return;
    setRewinding(true);
    try {
      const updatedState = await requestAsEndUser<ConversationStateRecord>({
        appId,
        userId: selectedUserId,
        path: `/v1/conversations/${encodeURIComponent(inspectConv.id)}/rewind`,
        method: "POST",
        json: { rewind_before_invocation_id: rewindInvId.trim() },
      });
      setStateInfo(updatedState);
      setMessages(updatedState.messages || []);
      setRewindInvId("");
      message.success("ADK Session 已回溯到目标 invocation 之前");
    } catch (err) {
      message.error(err instanceof Error ? err.message : "回溯失败");
    } finally {
      setRewinding(false);
    }
  };

  const handleLoadArtifact = async (filename: string) => {
    if (!inspectConv || !appId || !selectedUserId) return;
    try {
      const detail = await requestAsEndUser<ArtifactDetailRecord>({
        appId,
        userId: selectedUserId,
        path: `/v1/conversations/${encodeURIComponent(inspectConv.id)}/artifacts/${encodeURIComponent(filename)}`,
      });
      setArtifactDetail(detail);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "加载工件失败");
    }
  };

  const handleDeleteArtifact = async (filename: string) => {
    if (!inspectConv || !appId || !selectedUserId) return;
    try {
      await requestAsEndUser<void>({
        appId,
        userId: selectedUserId,
        path: `/v1/conversations/${encodeURIComponent(inspectConv.id)}/artifacts/${encodeURIComponent(filename)}`,
        method: "DELETE",
      });
      message.success("Artifact 已删除");
      if (artifactDetail?.filename === filename) setArtifactDetail(null);
      const artKeys = await requestAsEndUser<string[]>({
        appId,
        userId: selectedUserId,
        path: `/v1/conversations/${encodeURIComponent(inspectConv.id)}/artifacts`,
      });
      setArtifacts(artKeys);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "删除 Artifact 失败");
    }
  };

  const handleSaveArtifact = async (values: {
    filename: string;
    mime_type: string;
    scope: "session" | "user";
    content_text: string;
  }) => {
    if (!inspectConv || !appId || !selectedUserId) return;
    try {
      await requestAsEndUser({
        appId,
        userId: selectedUserId,
        path: `/v1/conversations/${encodeURIComponent(inspectConv.id)}/artifacts`,
        method: "POST",
        json: values,
      });
      message.success("Artifact 已保存");
      setArtifactModalOpen(false);
      artifactForm.resetFields();
      const artKeys = await requestAsEndUser<string[]>({
        appId,
        userId: selectedUserId,
        path: `/v1/conversations/${encodeURIComponent(inspectConv.id)}/artifacts`,
      });
      setArtifacts(artKeys);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "保存 Artifact 失败");
    }
  };

  return (
    <RequireActiveApp>
      <Space direction="vertical" size={16} style={{ width: "100%" }}>
        <Card
          title="会话与 ADK Session 检查"
          extra={
            <Space wrap>
              <Select
                showSearch
                placeholder="选择终端用户"
                style={{ width: 250 }}
                loading={usersQuery.query.isLoading}
                value={selectedUserId || undefined}
                optionFilterProp="label"
                onChange={handleUserChange}
                options={users.map((u) => ({
                  label: `${u.display_name} (${u.external_sub})`,
                  value: u.id,
                }))}
              />
              <Select
                allowClear
                placeholder="状态筛选"
                style={{ width: 120 }}
                value={statusFilter}
                onChange={(val) => setStatusFilter(val)}
                options={[
                  { label: "active", value: "active" },
                  { label: "archived", value: "archived" },
                ]}
              />
              <Button
                icon={<ReloadOutlined />}
                disabled={!selectedUserId}
                onClick={() => void loadConversations()}
              >
                刷新
              </Button>
              <Button
                type="primary"
                icon={<PlusOutlined />}
                disabled={!selectedUserId || agents.length === 0}
                onClick={() => {
                  createForm.resetFields();
                  createForm.setFieldsValue({
                    agent_id: agents[0]?.id,
                    title: "新调试会话",
                  });
                  setCreateOpen(true);
                }}
              >
                新建会话
              </Button>
            </Space>
          }
        >
          {!selectedUserId ? (
            <Empty description="请先在右上角选择终端用户（若暂无用户请前往「终端用户与积分」创建）" />
          ) : (
            <Table
              rowKey="id"
              loading={loadingList}
              dataSource={visibleConversations}
              pagination={{ pageSize: 12 }}
              columns={[
                {
                  title: "会话标题 / ID",
                  render: (_: unknown, r: ConversationRecord) => (
                    <div>
                      <a onClick={() => void openInspector(r)}>
                        <strong>{r.title}</strong>
                      </a>
                      <div style={{ fontSize: 12 }}>
                        <Typography.Text code copyable={{ text: r.id }}>
                          {shortId(r.id)}
                        </Typography.Text>
                      </div>
                    </div>
                  ),
                },
                {
                  title: "绑定 Agent",
                  render: (_: unknown, r: ConversationRecord) => {
                    const ag = agentMap.get(r.agent_id);
                    return ag ? (
                      <span>
                        {ag.name}{" "}
                        <Typography.Text type="secondary">
                          <code>({ag.slug})</code>
                        </Typography.Text>
                      </span>
                    ) : (
                      <code>{shortId(r.agent_id)}</code>
                    );
                  },
                },
                {
                  title: "状态",
                  dataIndex: "status",
                  render: (v: string) => <StatusTag value={v} />,
                },
                {
                  title: "ADK Session 代际",
                  render: (_: unknown, r: ConversationRecord) => (
                    <div style={{ fontSize: 12 }}>
                      <Tag color="blue">Gen {r.session_generation}</Tag>
                      <div>
                        <code>{shortId(r.active_adk_session_id)}</code>
                      </div>
                    </div>
                  ),
                },
                {
                  title: "更新时间",
                  dataIndex: "updated_at",
                  render: (v: string) => formatDateTime(v),
                },
                {
                  title: "操作",
                  render: (_: unknown, r: ConversationRecord) => (
                    <Space size="small">
                      <Button
                        size="small"
                        icon={<EyeOutlined />}
                        onClick={() => void openInspector(r)}
                      >
                        检查
                      </Button>
                      <Button
                        size="small"
                        icon={<InboxOutlined />}
                        onClick={() => void handleToggleArchive(r)}
                      >
                        {r.status === "archived" ? "恢复" : "归档"}
                      </Button>
                      <Popconfirm
                        title="确认删除此会话？"
                        onConfirm={() => void handleDeleteConversation(r)}
                      >
                        <Button size="small" danger icon={<DeleteOutlined />} />
                      </Popconfirm>
                    </Space>
                  ),
                },
              ]}
            />
          )}
        </Card>
      </Space>

      <Modal
        title="新建调试会话"
        open={createOpen}
        onOk={() => createForm.submit()}
        onCancel={() => setCreateOpen(false)}
      >
        <Form
          form={createForm}
          layout="vertical"
          onFinish={(v) => void handleCreateConversation(v)}
        >
          <Form.Item name="agent_id" label="绑定 Agent" rules={[{ required: true }]}>
            <Select
              showSearch
              optionFilterProp="label"
              options={agents.map((a) => ({
                label: `${a.name} (${a.slug})`,
                value: a.id,
              }))}
            />
          </Form.Item>
          <Form.Item name="title" label="会话标题" rules={[{ required: true }]}>
            <Input />
          </Form.Item>
        </Form>
      </Modal>

      <Drawer
        title={`会话检查 — ${inspectConv?.title || ""} (${shortId(inspectConv?.id)})`}
        width={860}
        open={Boolean(inspectConv)}
        onClose={() => setInspectConv(null)}
        loading={inspectLoading}
        extra={
          inspectConv && (
            <Button
              size="small"
              icon={<ReloadOutlined />}
              onClick={() => void openInspector(inspectConv)}
            >
              刷新
            </Button>
          )
        }
      >
        <Tabs
          items={[
            {
              key: "messages",
              label: `对话消息 (${messages.length})`,
              children: (
                <Space direction="vertical" style={{ width: "100%" }} size={12}>
                  <Space>
                    <Typography.Text type="secondary">显示原始 JSON</Typography.Text>
                    <Switch checked={showRawMessages} onChange={setShowRawMessages} />
                  </Space>
                  {messages.length === 0 ? (
                    <Empty description="暂无对话消息" />
                  ) : (
                    messages.map((msg, idx) => {
                      const role = String(msg.role || "unknown");
                      const isUser = role === "user";
                      const reasoning =
                        typeof msg.reasoning === "string"
                          ? msg.reasoning
                          : typeof msg.thought === "string"
                            ? msg.thought
                            : undefined;
                      return (
                        <div
                          key={String(msg.id || idx)}
                          style={{
                            border: `1px solid ${token.colorBorderSecondary}`,
                            borderRadius: 8,
                            padding: 12,
                            background: isUser
                              ? token.colorPrimaryBg
                              : token.colorFillAlter,
                          }}
                        >
                          <Space style={{ marginBottom: 6 }}>
                            <Tag color={isUser ? "blue" : role === "tool" ? "purple" : "green"}>
                              {role}
                            </Tag>
                            {msg.name ? <Tag>{String(msg.name)}</Tag> : null}
                            {msg.id ? (
                              <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                                <code>{shortId(String(msg.id))}</code>
                              </Typography.Text>
                            ) : null}
                          </Space>
                          {showRawMessages ? (
                            <pre style={{ margin: 0, maxHeight: 240, overflow: "auto", fontSize: 12 }}>
                              {JSON.stringify(msg, null, 2)}
                            </pre>
                          ) : (
                            <>
                              {reasoning && (
                                <Collapse
                                  size="small"
                                  style={{ marginBottom: 8 }}
                                  items={[
                                    {
                                      key: "reasoning",
                                      label: "思考过程 (reasoning)",
                                      children: (
                                        <pre style={{ margin: 0, whiteSpace: "pre-wrap", fontSize: 12 }}>
                                          {reasoning}
                                        </pre>
                                      ),
                                    },
                                  ]}
                                />
                              )}
                              <Typography.Paragraph style={{ margin: 0, whiteSpace: "pre-wrap" }}>
                                {renderMessageText(msg)}
                              </Typography.Paragraph>
                            </>
                          )}
                        </div>
                      );
                    })
                  )}
                </Space>
              ),
            },
            {
              key: "sessions",
              label: (
                <span>
                  <HistoryOutlined /> ADK Sessions ({bindings.length})
                </span>
              ),
              children: (
                <Space direction="vertical" style={{ width: "100%" }} size={12}>
                  <Space style={{ justifyContent: "space-between", width: "100%" }}>
                    <Typography.Text type="secondary">
                      轮换将创建新的 ADK Session 代际，同时保持业务 conversation_id 不变。
                    </Typography.Text>
                    <Popconfirm
                      title="确认轮换当前会话的 ADK Session？"
                      onConfirm={() => void handleRotateSession()}
                    >
                      <Button icon={<SyncOutlined />} loading={rotating}>
                        轮换 ADK Session
                      </Button>
                    </Popconfirm>
                  </Space>
                  <Table
                    size="small"
                    rowKey="id"
                    dataSource={bindings}
                    pagination={false}
                    columns={[
                      {
                        title: "代际",
                        dataIndex: "generation",
                        render: (v: number) => <Tag color="blue">Gen {v}</Tag>,
                      },
                      {
                        title: "状态",
                        dataIndex: "status",
                        render: (v: string) => <StatusTag value={v} />,
                      },
                      {
                        title: "ADK Session ID",
                        dataIndex: "adk_session_id",
                        render: (v: string) => <code>{v}</code>,
                      },
                      {
                        title: "创建时间",
                        dataIndex: "created_at",
                        render: (v: string) => formatDateTime(v),
                      },
                    ]}
                  />
                </Space>
              ),
            },
            {
              key: "state",
              label: "State 与 Rewind",
              children: (
                <Space direction="vertical" style={{ width: "100%" }} size={16}>
                  {stateInfo && (
                    <Descriptions bordered size="small" column={3}>
                      <Descriptions.Item label="ADK Session">
                        <code>{shortId(stateInfo.adk_session_id)}</code>
                      </Descriptions.Item>
                      <Descriptions.Item label="事件总数">
                        {stateInfo.event_count}
                      </Descriptions.Item>
                      <Descriptions.Item label="压缩次数">
                        {stateInfo.compaction_count}
                      </Descriptions.Item>
                    </Descriptions>
                  )}

                  <Card size="small" title="ADK Session 回溯 (/rewind)">
                    <Space.Compact style={{ width: "100%" }}>
                      <Input
                        placeholder="输入 rewind_before_invocation_id"
                        value={rewindInvId}
                        onChange={(e) => setRewindInvId(e.target.value)}
                      />
                      <Popconfirm
                        title="回溯将撤销该 invocation 及之后的 Session 状态与工件，是否继续？"
                        disabled={!rewindInvId.trim()}
                        onConfirm={() => void handleRewind()}
                      >
                        <Button
                          danger
                          icon={<RollbackOutlined />}
                          disabled={!rewindInvId.trim()}
                          loading={rewinding}
                        >
                          执行回溯
                        </Button>
                      </Popconfirm>
                    </Space.Compact>
                  </Card>

                  <Card size="small" title="公开 Session State">
                    <pre style={{ margin: 0, maxHeight: 220, overflow: "auto", fontSize: 12 }}>
                      {JSON.stringify(stateInfo?.state || {}, null, 2)}
                    </pre>
                  </Card>

                  <Card size="small" title="User State (跨会话)">
                    <pre style={{ margin: 0, maxHeight: 220, overflow: "auto", fontSize: 12 }}>
                      {JSON.stringify(stateInfo?.user_state || {}, null, 2)}
                    </pre>
                  </Card>

                  {(stateInfo?.compactions?.length ?? 0) > 0 && (
                    <Card size="small" title="上下文压缩摘要记录">
                      <pre style={{ margin: 0, maxHeight: 180, overflow: "auto", fontSize: 12 }}>
                        {JSON.stringify(stateInfo?.compactions, null, 2)}
                      </pre>
                    </Card>
                  )}
                </Space>
              ),
            },
            {
              key: "artifacts",
              label: (
                <span>
                  <FileTextOutlined /> Artifacts ({artifacts.length})
                </span>
              ),
              children: (
                <Space direction="vertical" style={{ width: "100%" }} size={12}>
                  <Button
                    type="primary"
                    size="small"
                    icon={<PlusOutlined />}
                    onClick={() => {
                      artifactForm.resetFields();
                      artifactForm.setFieldsValue({
                        mime_type: "text/plain",
                        scope: "session",
                      });
                      setArtifactModalOpen(true);
                    }}
                  >
                    新建文本 Artifact
                  </Button>

                  <Table
                    size="small"
                    rowKey={(name) => name}
                    dataSource={artifacts}
                    pagination={false}
                    columns={[
                      {
                        title: "文件名",
                        render: (_: unknown, name: string) => (
                          <a onClick={() => void handleLoadArtifact(name)}>
                            <code>{name}</code>
                          </a>
                        ),
                      },
                      {
                        title: "操作",
                        width: 150,
                        render: (_: unknown, name: string) => (
                          <Space size="small">
                            <Button
                              size="small"
                              onClick={() => void handleLoadArtifact(name)}
                            >
                              预览
                            </Button>
                            <Popconfirm
                              title={`删除 Artifact ${name}？`}
                              onConfirm={() => void handleDeleteArtifact(name)}
                            >
                              <Button size="small" danger icon={<DeleteOutlined />} />
                            </Popconfirm>
                          </Space>
                        ),
                      },
                    ]}
                  />

                  {artifactDetail && (
                    <Card
                      size="small"
                      title={`预览: ${artifactDetail.filename} (v${artifactDetail.version})`}
                      extra={<Tag>{artifactDetail.mime_type}</Tag>}
                    >
                      {artifactDetail.content_text != null ? (
                        <pre style={{ margin: 0, maxHeight: 300, overflow: "auto", fontSize: 12 }}>
                          {artifactDetail.content_text}
                        </pre>
                      ) : (
                        <Alert
                          type="info"
                          message="二进制 Artifact（非 UTF-8 文本），仅展示元数据"
                          description={artifactDetail.canonical_uri}
                        />
                      )}
                    </Card>
                  )}
                </Space>
              ),
            },
          ]}
        />
      </Drawer>

      <Modal
        title="新建文本 Artifact"
        open={artifactModalOpen}
        onOk={() => artifactForm.submit()}
        onCancel={() => setArtifactModalOpen(false)}
      >
        <Form
          form={artifactForm}
          layout="vertical"
          onFinish={(v) => void handleSaveArtifact(v)}
        >
          <Form.Item name="filename" label="文件名" rules={[{ required: true }]}>
            <Input placeholder="notes.md" />
          </Form.Item>
          <Space size={12}>
            <Form.Item name="mime_type" label="MIME Type">
              <Input placeholder="text/plain" />
            </Form.Item>
            <Form.Item name="scope" label="作用域">
              <Select
                style={{ width: 140 }}
                options={[
                  { label: "session", value: "session" },
                  { label: "user (跨会话)", value: "user" },
                ]}
              />
            </Form.Item>
          </Space>
          <Form.Item
            name="content_text"
            label="文本内容"
            rules={[{ required: true }]}
          >
            <Input.TextArea rows={6} />
          </Form.Item>
        </Form>
      </Modal>
    </RequireActiveApp>
  );
}
