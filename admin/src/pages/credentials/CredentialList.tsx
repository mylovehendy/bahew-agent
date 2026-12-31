import { useState } from "react";
import { ApiOutlined, PlusOutlined, ThunderboltOutlined } from "@ant-design/icons";
import { List, useTable } from "@refinedev/antd";
import { useCreate, useCustom, useDelete } from "@refinedev/core";
import {
  Alert,
  Button,
  Card,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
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
import { formatDateTime } from "../../lib/format";
import { getCustomData } from "../../lib/refineHelpers";
import type {
  CredentialRecord,
  ModelCatalogResponse,
  ProbeCredentialResponse,
} from "../../types/api";

const FALLBACK_PROVIDERS: Array<{ value: string; label: string }> = [
  { value: "openai_native", label: "openai_native" },
  { value: "openai_responses", label: "openai_responses" },
  { value: "azure_openai_responses", label: "azure_openai_responses" },
  { value: "openai", label: "openai" },
  { value: "gemini", label: "gemini" },
  { value: "gemma", label: "gemma" },
  { value: "gemma3_ollama", label: "gemma3_ollama" },
  { value: "anthropic_native", label: "anthropic_native" },
  { value: "anthropic", label: "anthropic" },
  { value: "deepseek", label: "deepseek" },
  { value: "openai_compatible", label: "openai_compatible" },
  { value: "openai_realtime", label: "openai_realtime" },
  { value: "qwen_realtime", label: "qwen_realtime" },
  { value: "openai_images", label: "OpenAI 兼容生图网关（同步/异步自动识别）(openai_images)" },
  { value: "openai_async_videos", label: "异步视频任务网关 /videos/generations（APIMart 等）(openai_async_videos)" },
  { value: "openai_videos", label: "OpenAI 官方视频网关 /videos（Sora / LiteLLM）(openai_videos)" },
  { value: "e2b", label: "E2B 代码沙箱执行环境 (e2b)" },
];

export function CredentialList() {
  const navigate = useNavigate();
  const [modalOpen, setModalOpen] = useState(false);
  const [editingCredentialId, setEditingCredentialId] = useState<string | null>(null);
  const [modelMapEntries, setModelMapEntries] = useState<Record<string, string>>({});
  const [mapLogicInput, setMapLogicInput] = useState("");
  const [mapUpstreamInput, setMapUpstreamInput] = useState("");
  const [resettingId, setResettingId] = useState<string | null>(null);
  const [probing, setProbing] = useState(false);
  const [probeResult, setProbeResult] = useState<ProbeCredentialResponse | null>(null);
  const [form] = Form.useForm();

  const { tableProps, tableQuery } = useTable<CredentialRecord>({
    resource: "credentials",
    pagination: { pageSize: 10 },
  });

  const catalogQuery = useCustom<ModelCatalogResponse>({
    url: "/v1/models",
    method: "get",
  });

  const { mutate: upsertCredential, mutation: upsertMutation } = useCreate<CredentialRecord>();
  const { mutate: deleteCredential } = useDelete();

  const openUpsert = (rec?: CredentialRecord, isBackupFor?: CredentialRecord) => {
    setProbeResult(null);
    setMapLogicInput("");
    setMapUpstreamInput("");
    if (rec) {
      setEditingCredentialId(rec.id);
      setModelMapEntries({ ...(rec.model_map || {}) });
      form.setFieldsValue({
        provider: rec.provider,
        name: rec.name || "",
        priority: rec.priority ?? 100,
        api_key: "",
        api_base: rec.api_base || "",
        allowed_models: rec.allowed_models || [],
        is_active: rec.is_active,
      });
    } else if (isBackupFor) {
      setEditingCredentialId(null);
      setModelMapEntries({});
      form.resetFields();
      form.setFieldsValue({
        provider: isBackupFor.provider,
        name: `${isBackupFor.name || isBackupFor.provider}-backup`,
        priority: (isBackupFor.priority ?? 100) + 100,
        api_key: "",
        api_base: "",
        is_active: true,
        allowed_models: [],
      });
    } else {
      setEditingCredentialId(null);
      setModelMapEntries({});
      form.resetFields();
      form.setFieldsValue({
        provider: "openai_native",
        name: "",
        priority: 100,
        is_active: true,
        allowed_models: [],
      });
    }
    setModalOpen(true);
  };

  const handleResetHealth = async (credentialId: string) => {
    setResettingId(credentialId);
    try {
      await apiRequest(`/v1/credentials/${encodeURIComponent(credentialId)}/reset-health`, {
        method: "POST",
        plane: "app",
      });
      message.success("已重置该凭据熔断冷却状态");
      void tableQuery.refetch();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "重置熔断失败");
    } finally {
      setResettingId(null);
    }
  };

  const handleProbe = async () => {
    const values = form.getFieldsValue();
    if (!values.provider) {
      message.warning("请先选择 Provider");
      return;
    }
    setProbing(true);
    try {
      const res = await apiRequest<ProbeCredentialResponse>("/v1/credentials/probe", {
        method: "POST",
        plane: "app",
        json: {
          credential_id: editingCredentialId || undefined,
          provider: values.provider,
          api_key: values.api_key || undefined,
          api_base: values.api_base || undefined,
        },
      });
      setProbeResult(res);
      if (res.ok) {
        message.success(`网关连通 (${res.latency_ms}ms)，发现 ${res.discovered_models.length} 个模型`);
      } else {
        message.error(
          `探测失败: ${
            res.error ||
            res.error_type ||
            (res.status_code != null ? `HTTP ${res.status_code}` : "未知网络错误")
          }`,
        );
      }
    } catch (err) {
      message.error(err instanceof Error ? err.message : "探测异常");
    } finally {
      setProbing(false);
    }
  };

  const handleSave = (values: {
    provider: string;
    name?: string;
    priority?: number;
    api_key?: string;
    api_base?: string;
    allowed_models: string[];
    is_active: boolean;
  }) => {
    upsertCredential(
      {
        resource: "credentials",
        values: {
          id: editingCredentialId || undefined,
          provider: values.provider,
          name: values.name?.trim() || undefined,
          priority: Number(values.priority ?? 100),
          model_map: modelMapEntries,
          api_key: values.api_key?.trim() || undefined,
          api_base: values.api_base?.trim() || undefined,
          allowed_models: values.allowed_models || [],
          is_active: values.is_active,
        },
        successNotification: { message: "BYOK 密钥已加密保存", type: "success" },
      },
      {
        onSuccess: () => {
          setModalOpen(false);
          void catalogQuery.query.refetch();
          void tableQuery.refetch();
        },
      },
    );
  };

  const catalog = getCustomData(catalogQuery);
  const providerOptionMap = new Map<string, { label: string; value: string }>();
  for (const p of catalog?.providers || []) {
    if (!providerOptionMap.has(p.provider)) {
      providerOptionMap.set(p.provider, {
        label: `${p.display_name} (${p.provider})`,
        value: p.provider,
      });
    }
  }
  for (const p of FALLBACK_PROVIDERS) {
    if (!providerOptionMap.has(p.value)) {
      providerOptionMap.set(p.value, p);
    }
  }
  const providerOptions = Array.from(providerOptionMap.values());

  return (
    <RequireActiveApp>
      <Space direction="vertical" size={16} style={{ width: "100%" }}>
        <Alert
          type="info"
          showIcon
          message="BYOK 多网关容灾与密钥管理（支持语言模型、媒体生成网关与 E2B 代码沙箱）"
          description="同一 Provider 可配置多条不同名称或 API Base 的 BYOK 密钥（按优先级从小到大自动故障切换与 Redis 冷却熔断，并支持 model_map 模型名映射）。密钥按当前顶部 App 隔离并经 Fernet 加密存储；运行语言模型与沙箱均优先使用自有密钥且免扣平台信用钱包。"
          action={
            <Space>
              <Button size="small" onClick={() => navigate("/app-media")}>
                媒体网关与模型
              </Button>
              <Button size="small" type="primary" ghost onClick={() => navigate("/agents/create")}>
                去创建 / 配置 Agent
              </Button>
            </Space>
          }
        />

        <List
          title="BYOK 模型密钥管理 (/v1/credentials)"
          headerButtons={
            <Button type="primary" icon={<PlusOutlined />} onClick={() => openUpsert()}>
              配置 Provider 密钥
            </Button>
          }
        >
          <Table {...tableProps} rowKey="id">
            <Table.Column<CredentialRecord>
              title="Provider"
              dataIndex="provider"
              render={(v: string) => <Tag color="geekblue">{v}</Tag>}
            />
            <Table.Column<CredentialRecord>
              title="名称 / 优先级"
              render={(_: unknown, r: CredentialRecord) => (
                <Space size={6}>
                  <span>{r.name || <Typography.Text type="secondary">默认</Typography.Text>}</span>
                  <Tag>#{r.priority ?? 100}</Tag>
                </Space>
              )}
            />
            <Table.Column<CredentialRecord>
              title="脱敏密钥"
              dataIndex="masked_api_key"
              render={(v: string) => <code>{v}</code>}
            />
            <Table.Column<CredentialRecord>
              title="自定义 API Base"
              dataIndex="api_base"
              render={(v: string | null) => v || <Typography.Text type="secondary">官方默认</Typography.Text>}
            />
            <Table.Column<CredentialRecord>
              title="模型映射"
              render={(_: unknown, r: CredentialRecord) => {
                const entries = Object.entries(r.model_map || {});
                if (entries.length === 0) {
                  return <Typography.Text type="secondary">透传</Typography.Text>;
                }
                return (
                  <Space wrap size={4}>
                    {entries.map(([lk, uk]) => (
                      <Tag key={lk}>
                        <code>{lk}</code> → <code>{uk}</code>
                      </Tag>
                    ))}
                  </Space>
                );
              }}
            />
            <Table.Column<CredentialRecord>
              title="允许模型白名单"
              dataIndex="allowed_models"
              render={(models: string[]) =>
                models?.length ? (
                  <Space wrap size={4}>
                    {models.map((m) => (
                      <Tag key={m}>{m}</Tag>
                    ))}
                  </Space>
                ) : (
                  <Typography.Text type="secondary">不限制</Typography.Text>
                )
              }
            />
            <Table.Column<CredentialRecord>
              title="健康状态"
              render={(_: unknown, r: CredentialRecord) => {
                const h = r.health;
                if (h && h.status === "cooldown") {
                  return (
                    <Space size={4}>
                      <Tag color="warning">冷却中 ({h.cooldown_remaining_seconds}s)</Tag>
                      <Button
                        size="small"
                        type="link"
                        loading={resettingId === r.id}
                        style={{ padding: 0, height: "auto" }}
                        onClick={() => void handleResetHealth(r.id)}
                      >
                        重置
                      </Button>
                    </Space>
                  );
                }
                return <Tag color="success">健康</Tag>;
              }}
            />
            <Table.Column<CredentialRecord>
              title="状态"
              dataIndex="is_active"
              render={(v: boolean) => <StatusTag value={v ? "active" : "disabled"} />}
            />
            <Table.Column<CredentialRecord>
              title="更新时间"
              dataIndex="updated_at"
              render={(v: string) => formatDateTime(v)}
            />
            <Table.Column<CredentialRecord>
              title="操作"
              render={(_, record) => (
                <Space size="small">
                  <Button
                    size="small"
                    icon={<PlusOutlined />}
                    onClick={() => openUpsert(undefined, record)}
                  >
                    添加备用
                  </Button>
                  <Button size="small" onClick={() => openUpsert(record)}>
                    更新 / 探测
                  </Button>
                  <Popconfirm
                    title={`确认删除 ${record.name || record.provider} 密钥？`}
                    onConfirm={() =>
                      deleteCredential({
                        resource: "credentials",
                        id: record.id,
                      })
                    }
                  >
                    <Button size="small" danger>
                      删除
                    </Button>
                  </Popconfirm>
                </Space>
              )}
            />
          </Table>
        </List>

        <Card
          title="当前应用可用模型目录 (/v1/models)"
          extra={
            catalog && (
              <Typography.Text type="secondary">
                默认: <code>{catalog.default_provider}/{catalog.default_model}</code>
              </Typography.Text>
            )
          }
        >
          <Table
            size="small"
            rowKey="provider"
            loading={catalogQuery.query.isLoading}
            dataSource={catalog?.providers || []}
            pagination={{ pageSize: 12 }}
            columns={[
              {
                title: "Provider",
                render: (_: unknown, p) => (
                  <div>
                    <strong>{p.display_name}</strong>
                    <div style={{ fontSize: 12, color: "#8c8c8c" }}>
                      <code>{p.provider}</code>
                    </div>
                  </div>
                ),
              },
              {
                title: "密钥来源",
                render: (_: unknown, p) => (
                  <Space>
                    {p.byok_configured && <Tag color="green">BYOK 已配置</Tag>}
                    {p.platform_configured && <Tag color="blue">平台内置</Tag>}
                    {!p.byok_configured && !p.platform_configured && <Tag>未配置</Tag>}
                  </Space>
                ),
              },
              {
                title: "可选模型",
                dataIndex: "models",
                render: (models: string[]) => (
                  <Space wrap size={4}>
                    {(models || []).slice(0, 8).map((m) => (
                      <Tag key={m}>{m}</Tag>
                    ))}
                    {(models || []).length > 8 && <Tag>+{models.length - 8}</Tag>}
                  </Space>
                ),
              },
            ]}
          />
        </Card>
      </Space>

      <Modal
        title="配置 / 探测 BYOK 凭据"
        open={modalOpen}
        onOk={() => form.submit()}
        onCancel={() => setModalOpen(false)}
        confirmLoading={upsertMutation.isPending}
        width={640}
      >
        <Form form={form} layout="vertical" onFinish={handleSave}>
          <Form.Item name="provider" label="Provider" rules={[{ required: true }]}>
            <Select
              mode="tags"
              maxCount={1}
              showSearch
              optionFilterProp="label"
              options={providerOptions}
              onChange={(vals: string | string[]) => {
                const v = Array.isArray(vals) ? vals[vals.length - 1] : vals;
                form.setFieldValue("provider", v);
              }}
            />
          </Form.Item>
          <Space style={{ width: "100%" }} size={12}>
            <Form.Item name="name" label="网关别名（可选，区分同 Provider 多网关）" style={{ flex: 1 }}>
              <Input placeholder="例如：主网关 / 备用中转" />
            </Form.Item>
            <Form.Item name="priority" label="优先级（越小越优先）" style={{ width: 160 }}>
              <InputNumber min={1} style={{ width: "100%" }} />
            </Form.Item>
          </Space>
          <Form.Item name="api_key" label="API Key（更新时留空则保留原密钥）">
            <Input.Password prefix={<ApiOutlined />} placeholder="sk-..." />
          </Form.Item>
          <Form.Item name="api_base" label="自定义网关 API Base（可选；e2b 留空默认 https://api.e2b.dev）">
            <Input placeholder="https://api.openai.com/v1 或 https://api.e2b.dev" />
          </Form.Item>
          <Form.Item label="模型名映射（可选：逻辑模型 Key → 上游模型名，键填 * 可作兜底）">
            <Space direction="vertical" size={6} style={{ width: "100%" }}>
              {Object.entries(modelMapEntries).length > 0 && (
                <Space wrap size={[6, 6]}>
                  {Object.entries(modelMapEntries).map(([lk, uk]) => (
                    <Tag
                      key={lk}
                      closable
                      onClose={(e) => {
                        e.preventDefault();
                        const next = { ...modelMapEntries };
                        delete next[lk];
                        setModelMapEntries(next);
                      }}
                    >
                      <code>{lk}</code> → <code>{uk}</code>
                    </Tag>
                  ))}
                </Space>
              )}
              <Space.Compact style={{ width: "100%" }}>
                <Input
                  placeholder="逻辑模型 Key（或 *）"
                  value={mapLogicInput}
                  onChange={(e) => setMapLogicInput(e.target.value)}
                />
                <Input
                  placeholder="该网关上游模型名"
                  value={mapUpstreamInput}
                  onChange={(e) => setMapUpstreamInput(e.target.value)}
                />
                <Button
                  onClick={() => {
                    const lk = mapLogicInput.trim();
                    const uk = mapUpstreamInput.trim();
                    if (!lk || !uk) return;
                    setModelMapEntries((prev) => ({ ...prev, [lk]: uk }));
                    setMapLogicInput("");
                    setMapUpstreamInput("");
                  }}
                >
                  添加映射
                </Button>
              </Space.Compact>
            </Space>
          </Form.Item>
          <Form.Item name="allowed_models" label="允许模型白名单（留空表示不限制）">
            <Select
              mode="tags"
              placeholder="输入或从探测结果中选择模型"
              options={(probeResult?.discovered_models || []).map((m) => ({
                label: m,
                value: m,
              }))}
            />
          </Form.Item>
          <Space style={{ marginBottom: 12 }}>
            <Form.Item name="is_active" label="启用" valuePropName="checked" style={{ marginBottom: 0 }}>
              <Switch />
            </Form.Item>
            <Button
              icon={<ThunderboltOutlined />}
              loading={probing}
              onClick={() => void handleProbe()}
            >
              连通性探测与发现模型 (/probe)
            </Button>
          </Space>

          {probeResult && (
            <Alert
              type={probeResult.ok ? "success" : "error"}
              showIcon
              message={
                probeResult.ok
                  ? `探测成功 (${probeResult.latency_ms}ms) · 发现 ${probeResult.discovered_models.length} 个模型`
                  : `探测失败 (${probeResult.status_code ?? probeResult.error_type ?? "ERR"}): ${probeResult.error || "连接上游网关失败"}`
              }
              description={
                <Space direction="vertical" size={6}>
                  <Typography.Text type="secondary">
                    探测 URL: <code>{probeResult.probe_url}</code> · 耗时 {probeResult.latency_ms}ms
                  </Typography.Text>
                  {probeResult.discovered_models.length > 0 && (
                    <Button
                      size="small"
                      onClick={() =>
                        form.setFieldValue("allowed_models", probeResult.discovered_models.slice(0, 10))
                      }
                    >
                      填入前 10 个发现模型到白名单
                    </Button>
                  )}
                </Space>
              }
            />
          )}
        </Form>
      </Modal>
    </RequireActiveApp>
  );
}
