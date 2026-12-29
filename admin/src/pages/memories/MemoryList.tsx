import { useCallback, useEffect, useMemo, useState } from "react";
import {
  ClearOutlined,
  DeleteOutlined,
  EditOutlined,
  MergeCellsOutlined,
  PlusOutlined,
  ReloadOutlined,
  SearchOutlined,
} from "@ant-design/icons";
import { useCustom } from "@refinedev/core";
import {
  Alert,
  Button,
  Card,
  Empty,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Select,
  Space,
  Table,
  Tag,
  Typography,
  message,
} from "antd";
import { useSearchParams } from "react-router";
import { RequireActiveApp } from "../../components/RequireActiveApp";
import { formatDateTime, shortId } from "../../lib/format";
import { getCustomList } from "../../lib/refineHelpers";
import { useAuthSession } from "../../lib/useAuthSession";
import { requestAsEndUser } from "../../lib/userImpersonation";
import type {
  AgentRecord,
  AppUserRecord,
  MemoryItemRecord,
} from "../../types/api";

const CATEGORY_OPTIONS = [
  { label: "general（通用）", value: "general" },
  { label: "fact（事实）", value: "fact" },
  { label: "preference（偏好）", value: "preference" },
  { label: "episodic（情景）", value: "episodic" },
  { label: "profile（画像）", value: "profile" },
];

export function MemoryList() {
  const session = useAuthSession();
  const [searchParams, setSearchParams] = useSearchParams();
  const appId = session.activeApp?.id || "";

  const [selectedUserId, setSelectedUserId] = useState<string>(
    searchParams.get("user_id") || "",
  );
  const [categoryFilter, setCategoryFilter] = useState<string | undefined>(
    undefined,
  );
  const [memories, setMemories] = useState<MemoryItemRecord[]>([]);
  const [loading, setLoading] = useState(false);
  const [searchActive, setSearchActive] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  const [searchTopK, setSearchTopK] = useState(10);
  const [searchAgentId, setSearchAgentId] = useState<string | undefined>(
    undefined,
  );

  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [modalOpen, setModalOpen] = useState(false);
  const [editing, setEditing] = useState<MemoryItemRecord | null>(null);
  const [mergeOpen, setMergeOpen] = useState(false);

  const [form] = Form.useForm();
  const [mergeForm] = Form.useForm();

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

  const loadMemories = useCallback(async () => {
    if (!appId || !selectedUserId) {
      setMemories([]);
      return;
    }
    setLoading(true);
    setSearchActive(false);
    try {
      const rows = await requestAsEndUser<MemoryItemRecord[]>({
        appId,
        userId: selectedUserId,
        path: "/v1/memories",
        query: {
          limit: 200,
          category: categoryFilter,
        },
      });
      setMemories(rows);
      setSelectedIds([]);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "加载记忆列表失败");
    } finally {
      setLoading(false);
    }
  }, [appId, selectedUserId, categoryFilter]);

  useEffect(() => {
    void loadMemories();
  }, [loadMemories]);

  const handleUserChange = (uid: string) => {
    setSelectedUserId(uid);
    const next = new URLSearchParams(searchParams);
    next.set("user_id", uid);
    setSearchParams(next, { replace: true });
    setSelectedIds([]);
  };

  const handleSemanticSearch = async () => {
    if (!appId || !selectedUserId || !searchQuery.trim()) return;
    setLoading(true);
    try {
      const hits = await requestAsEndUser<MemoryItemRecord[]>({
        appId,
        userId: selectedUserId,
        path: "/v1/memories/search",
        method: "POST",
        json: {
          query: searchQuery.trim(),
          top_k: searchTopK,
          category: categoryFilter || undefined,
          agent_id: searchAgentId || undefined,
        },
      });
      setMemories(hits);
      setSearchActive(true);
      setSelectedIds([]);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "语义检索失败");
    } finally {
      setLoading(false);
    }
  };

  const openCreate = () => {
    setEditing(null);
    form.resetFields();
    form.setFieldsValue({
      category: "general",
      importance: 1.0,
      metadata_json: "{}",
    });
    setModalOpen(true);
  };

  const openEdit = (rec: MemoryItemRecord) => {
    setEditing(rec);
    form.setFieldsValue({
      content: rec.content,
      category: rec.category,
      importance: rec.importance,
      agent_id: rec.agent_id || undefined,
      metadata_json: JSON.stringify(rec.metadata || {}, null, 2),
    });
    setModalOpen(true);
  };

  const handleSave = async (values: {
    content: string;
    category: string;
    importance: number;
    agent_id?: string;
    metadata_json?: string;
  }) => {
    if (!appId || !selectedUserId) return;
    let metadata: Record<string, unknown> = {};
    try {
      metadata = values.metadata_json?.trim()
        ? (JSON.parse(values.metadata_json) as Record<string, unknown>)
        : {};
    } catch {
      message.error("metadata JSON 格式无效");
      return;
    }

    try {
      if (editing) {
        await requestAsEndUser<MemoryItemRecord>({
          appId,
          userId: selectedUserId,
          path: `/v1/memories/${encodeURIComponent(editing.id)}`,
          method: "PUT",
          json: {
            content: values.content,
            category: values.category,
            importance: values.importance,
            metadata,
          },
        });
        message.success("记忆已更新");
      } else {
        const res = await requestAsEndUser<MemoryItemRecord>({
          appId,
          userId: selectedUserId,
          path: "/v1/memories",
          method: "POST",
          json: {
            content: values.content,
            category: values.category,
            importance: values.importance,
            agent_id: values.agent_id || undefined,
            metadata,
          },
        });
        message.success(res.deduplicated ? "已命中去重并刷新记忆" : "记忆已创建");
      }
      setModalOpen(false);
      await loadMemories();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "保存记忆失败");
    }
  };

  const handleDelete = async (memoryId: string) => {
    if (!appId || !selectedUserId) return;
    try {
      await requestAsEndUser<void>({
        appId,
        userId: selectedUserId,
        path: `/v1/memories/${encodeURIComponent(memoryId)}`,
        method: "DELETE",
      });
      message.success("记忆已删除");
      await loadMemories();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "删除失败");
    }
  };

  const handleMerge = async (values: {
    merged_content?: string;
    category?: string;
    importance?: number;
  }) => {
    if (!appId || !selectedUserId || selectedIds.length < 2) return;
    try {
      await requestAsEndUser<MemoryItemRecord>({
        appId,
        userId: selectedUserId,
        path: "/v1/memories/merge",
        method: "POST",
        json: {
          memory_ids: selectedIds,
          merged_content: values.merged_content?.trim() || undefined,
          category: values.category || undefined,
          importance: values.importance,
        },
      });
      message.success(`已合并 ${selectedIds.length} 条记忆`);
      setMergeOpen(false);
      mergeForm.resetFields();
      await loadMemories();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "合并失败");
    }
  };

  const selectedRecords = useMemo(
    () => memories.filter((m) => selectedIds.includes(m.id)),
    [memories, selectedIds],
  );

  return (
    <RequireActiveApp>
      <Space direction="vertical" size={16} style={{ width: "100%" }}>
        <Card
          title="终端用户长期记忆管理 (/v1/memories)"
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
                placeholder="分类筛选"
                style={{ width: 150 }}
                value={categoryFilter}
                onChange={(val) => setCategoryFilter(val)}
                options={CATEGORY_OPTIONS}
              />
              <Button
                icon={<MergeCellsOutlined />}
                disabled={selectedIds.length < 2}
                onClick={() => {
                  mergeForm.resetFields();
                  setMergeOpen(true);
                }}
              >
                合并选中 ({selectedIds.length})
              </Button>
              <Button
                icon={<ReloadOutlined />}
                disabled={!selectedUserId}
                onClick={() => void loadMemories()}
              >
                刷新
              </Button>
              <Button
                type="primary"
                icon={<PlusOutlined />}
                disabled={!selectedUserId}
                onClick={openCreate}
              >
                新增记忆
              </Button>
            </Space>
          }
        >
          {!selectedUserId ? (
            <Empty description="请先选择终端用户" />
          ) : (
            <Space direction="vertical" size={12} style={{ width: "100%" }}>
              <Space wrap style={{ width: "100%" }}>
                <Input
                  placeholder="输入语义检索问题..."
                  style={{ width: 320 }}
                  value={searchQuery}
                  onChange={(e) => setSearchQuery(e.target.value)}
                  onPressEnter={() => void handleSemanticSearch()}
                />
                <InputNumber
                  min={1}
                  max={50}
                  value={searchTopK}
                  onChange={(v) => setSearchTopK(Number(v) || 10)}
                  addonBefore="Top K"
                  style={{ width: 130 }}
                />
                <Select
                  allowClear
                  placeholder="限定 Agent"
                  style={{ width: 180 }}
                  value={searchAgentId}
                  onChange={(val) => setSearchAgentId(val)}
                  options={agents.map((a) => ({ label: a.name, value: a.id }))}
                />
                <Button
                  type="primary"
                  ghost
                  icon={<SearchOutlined />}
                  disabled={!searchQuery.trim()}
                  onClick={() => void handleSemanticSearch()}
                >
                  混合语义检索
                </Button>
                {searchActive && (
                  <Button
                    icon={<ClearOutlined />}
                    onClick={() => {
                      setSearchQuery("");
                      void loadMemories();
                    }}
                  >
                    清除检索
                  </Button>
                )}
              </Space>

              {searchActive && (
                <Alert
                  type="info"
                  showIcon
                  message={`当前展示「${searchQuery}」的语义检索结果，共 ${memories.length} 条`}
                />
              )}

              <Table
                rowKey="id"
                loading={loading}
                dataSource={memories}
                pagination={{ pageSize: 12 }}
                rowSelection={{
                  selectedRowKeys: selectedIds,
                  onChange: (keys) => setSelectedIds(keys.map(String)),
                }}
                columns={[
                  {
                    title: "记忆内容",
                    dataIndex: "content",
                    render: (v: string, r: MemoryItemRecord) => (
                      <div style={{ maxWidth: 420 }}>
                        <Typography.Paragraph
                          ellipsis={{ rows: 3, expandable: true, symbol: "展开" }}
                          style={{ margin: 0, whiteSpace: "pre-wrap" }}
                        >
                          {v}
                        </Typography.Paragraph>
                        <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                          <code>{shortId(r.id)}</code>
                        </Typography.Text>
                      </div>
                    ),
                  },
                  {
                    title: "分类",
                    dataIndex: "category",
                    render: (v: string) => <Tag color="geekblue">{v}</Tag>,
                  },
                  {
                    title: "重要度",
                    dataIndex: "importance",
                    render: (v: number) => Number(v).toFixed(1),
                  },
                  ...(searchActive
                    ? [
                        {
                          title: "相关度",
                          dataIndex: "score",
                          render: (v: number | null) =>
                            v != null ? (
                              <Tag color="green">{Number(v).toFixed(4)}</Tag>
                            ) : (
                              "-"
                            ),
                        },
                      ]
                    : []),
                  {
                    title: "关联 Agent",
                    dataIndex: "agent_id",
                    render: (v: string | null) =>
                      v ? agentMap.get(v)?.name || <code>{shortId(v)}</code> : "全局",
                  },
                  {
                    title: "更新时间",
                    dataIndex: "updated_at",
                    render: (v: string) => formatDateTime(v),
                  },
                  {
                    title: "操作",
                    width: 120,
                    render: (_: unknown, r: MemoryItemRecord) => (
                      <Space size="small">
                        <Button
                          size="small"
                          icon={<EditOutlined />}
                          onClick={() => openEdit(r)}
                        />
                        <Popconfirm
                          title="确认删除此条记忆？"
                          onConfirm={() => void handleDelete(r.id)}
                        >
                          <Button size="small" danger icon={<DeleteOutlined />} />
                        </Popconfirm>
                      </Space>
                    ),
                  },
                ]}
              />
            </Space>
          )}
        </Card>
      </Space>

      <Modal
        title={editing ? "编辑记忆" : "新增长期记忆"}
        open={modalOpen}
        onOk={() => form.submit()}
        onCancel={() => setModalOpen(false)}
        width={600}
      >
        <Form form={form} layout="vertical" onFinish={(v) => void handleSave(v)}>
          <Form.Item
            name="content"
            label="记忆正文"
            rules={[{ required: true }]}
          >
            <Input.TextArea rows={5} placeholder="例如：用户偏好简洁中文回答，忌讳冗长背景说明。" />
          </Form.Item>
          <Space size={12} wrap>
            <Form.Item name="category" label="分类" style={{ minWidth: 180 }}>
              <Select mode="tags" maxCount={1} options={CATEGORY_OPTIONS} />
            </Form.Item>
            <Form.Item name="importance" label="重要度 (0–10)">
              <InputNumber min={0} max={10} step={0.5} />
            </Form.Item>
            {!editing && (
              <Form.Item
                name="agent_id"
                label="限定 Agent（可选）"
                style={{ minWidth: 180 }}
              >
                <Select
                  allowClear
                  options={agents.map((a) => ({ label: a.name, value: a.id }))}
                />
              </Form.Item>
            )}
          </Space>
          <Form.Item name="metadata_json" label="Metadata JSON">
            <Input.TextArea rows={4} style={{ fontFamily: "monospace" }} />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title={`合并 ${selectedIds.length} 条记忆 (/v1/memories/merge)`}
        open={mergeOpen}
        onOk={() => mergeForm.submit()}
        onCancel={() => setMergeOpen(false)}
        width={640}
      >
        <Space direction="vertical" style={{ width: "100%" }} size={12}>
          <Alert
            type="warning"
            showIcon
            message="合并后将保留一条综合记忆，并移除参与合并的原条目。"
          />
          <div style={{ maxHeight: 160, overflow: "auto" }}>
            {selectedRecords.map((m, idx) => (
              <div key={m.id} style={{ fontSize: 12, marginBottom: 4 }}>
                <Tag>{idx + 1}</Tag> {m.content}
              </div>
            ))}
          </div>
          <Form
            form={mergeForm}
            layout="vertical"
            onFinish={(v) => void handleMerge(v)}
          >
            <Form.Item
              name="merged_content"
              label="合并后正文（留空则由服务端自动汇总）"
            >
              <Input.TextArea rows={4} />
            </Form.Item>
            <Space size={12}>
              <Form.Item name="category" label="目标分类（可选）" style={{ minWidth: 180 }}>
                <Select allowClear mode="tags" maxCount={1} options={CATEGORY_OPTIONS} />
              </Form.Item>
              <Form.Item name="importance" label="重要度（可选）">
                <InputNumber min={0} max={10} step={0.5} />
              </Form.Item>
            </Space>
          </Form>
        </Space>
      </Modal>
    </RequireActiveApp>
  );
}
