import { useEffect } from "react";
import { ArrowLeftOutlined, SaveOutlined } from "@ant-design/icons";
import { useCreate, useCustom, useOne, useUpdate } from "@refinedev/core";
import {
  Button,
  Card,
  Col,
  Collapse,
  Form,
  Input,
  InputNumber,
  Row,
  Select,
  Space,
  Switch,
  Typography,
  message,
} from "antd";
import { Link, useNavigate, useParams } from "react-router";
import { RequireActiveApp } from "../../components/RequireActiveApp";
import {
  ADK_PLUGIN_PRESETS,
  BUILTIN_TOOL_GROUPS,
  BUILTIN_TOOL_NAMES,
  DEFAULT_AGENT_VISUAL_CONFIG,
  PROVIDER_NATIVE_TOOL_OPTIONS,
  appendPluginPresetToJson,
  extractVisualConfigFromJson,
  mergeVisualConfigIntoJson,
  type AgentVisualConfig,
} from "../../lib/agentConfigHelpers";
import { getCustomData, getCustomList } from "../../lib/refineHelpers";
import type {
  AgentPresetSummary,
  AgentRecord,
  KnowledgeBaseRecord,
  ModelCatalogResponse,
  ToolRecord,
} from "../../types/api";

const ADK2_TEMPLATES = [
  { label: "llm_assistant（标准对话智能体）", value: "llm_assistant" },
  { label: "sequential_workflow（顺序工作流）", value: "sequential_workflow" },
  { label: "parallel_workflow（并行工作流）", value: "parallel_workflow" },
  { label: "loop_workflow（循环工作流）", value: "loop_workflow" },
  { label: "graph_workflow（ADK 2.0 图工作流）", value: "graph_workflow" },
  { label: "managed_agent（托管代理）", value: "managed_agent" },
  { label: "langgraph_agent（LangGraph 兼容代理）", value: "langgraph_agent" },
];

const REASONING_EFFORT_OPTIONS = [
  { label: "none（关闭思考）", value: "none" },
  { label: "minimal", value: "minimal" },
  { label: "low", value: "low" },
  { label: "medium", value: "medium" },
  { label: "high", value: "high" },
  { label: "xhigh", value: "xhigh" },
];

const TOOL_TURN_EFFORT_OPTIONS = [
  { label: "none（关闭思考）", value: "none" },
  { label: "minimal", value: "minimal" },
  { label: "low", value: "low" },
  { label: "medium", value: "medium" },
  { label: "high", value: "high" },
];

const REASONING_SUMMARY_OPTIONS = [
  { label: "concise（简洁）", value: "concise" },
  { label: "detailed（详细）", value: "detailed" },
  { label: "auto（自动）", value: "auto" },
];

const SERVICE_TIER_OPTIONS = [
  { label: "auto", value: "auto" },
  { label: "default", value: "default" },
  { label: "flex", value: "flex" },
  { label: "priority", value: "priority" },
  { label: "deferred", value: "deferred" },
];

const WEB_SEARCH_CONTEXT_SIZE_OPTIONS = [
  { label: "low", value: "low" },
  { label: "medium", value: "medium" },
  { label: "high", value: "high" },
];

const AGENT_MODE_OPTIONS = [
  { label: "chat（多轮对话）", value: "chat" },
  { label: "task（任务执行）", value: "task" },
  { label: "single_turn（单轮调用）", value: "single_turn" },
];

const INCLUDE_CONTENTS_OPTIONS = [
  { label: "default（包含历史）", value: "default" },
  { label: "none（无状态/仅当前输入）", value: "none" },
];

const CODE_EXECUTOR_OPTIONS = [
  { label: "built_in（内置代码解释器）", value: "built_in" },
];

const A2UI_MODE_OPTIONS = [
  { label: "tool（工具调用）", value: "tool" },
  { label: "prompt（提示词直出）", value: "prompt" },
  { label: "hybrid（混合模式）", value: "hybrid" },
];

const A2UI_CATALOG_OPTIONS = [
  { label: "universal（通用组件目录）", value: "universal" },
  { label: "basic（基础组件目录）", value: "basic" },
];

function isResponsesProvider(provider?: string): boolean {
  const norm = (provider || "").trim().toLowerCase();
  return (
    norm === "openai_responses" ||
    norm === "openai-responses" ||
    norm === "azure_openai_responses" ||
    norm === "azure-openai-responses"
  );
}

function visualToFormFields(visual: AgentVisualConfig) {
  return {
    visual_kb_ids: visual.knowledge_base_ids,
    visual_registered_tool_slugs: visual.registered_tool_slugs,
    visual_fallback_models: visual.fallback_models,
    visual_enable_agui_frontend_tools: visual.enable_agui_frontend_tools,
    visual_artifacts_enabled: visual.artifacts_enabled,
    visual_reasoning_supported: visual.reasoning_supported,
    visual_a2ui_enabled: visual.a2ui_enabled,
    visual_provider_tool_types: visual.provider_tool_types,
    visual_web_search_context_size: visual.web_search_context_size || undefined,
    visual_reasoning_effort: visual.reasoning_effort || undefined,
    visual_reasoning_summary: visual.reasoning_summary || undefined,
    visual_tool_turn_reasoning_effort: visual.tool_turn_reasoning_effort || undefined,
    visual_max_tokens: visual.max_tokens ?? undefined,
    visual_service_tier: visual.service_tier || undefined,
    visual_agent_mode: visual.agent_mode || undefined,
    visual_include_contents: visual.include_contents || undefined,
    visual_code_executor: visual.code_executor || undefined,
    visual_require_confirmation_tools: visual.require_confirmation_tools,
    visual_allow_scoped_state_keys: visual.allow_scoped_state_keys,
    visual_compaction_enabled: visual.compaction_enabled,
    visual_compaction_interval: visual.compaction_interval ?? undefined,
    visual_compaction_overlap_size: visual.compaction_overlap_size ?? undefined,
    visual_pre_compaction_memory_flush: visual.pre_compaction_memory_flush,
    visual_a2ui_mode: visual.a2ui_mode || undefined,
    visual_a2ui_catalog: visual.a2ui_catalog || undefined,
    visual_app_skill_registry_enabled: visual.app_skill_registry_enabled,
    visual_app_skill_registry_include_builtin: visual.app_skill_registry_include_builtin,
  };
}

function parseJsonField<T>(raw: string | undefined, fallback: T, label: string): T {
  const text = (raw || "").trim();
  if (!text) return fallback;
  try {
    return JSON.parse(text) as T;
  } catch {
    throw new Error(`${label} 不是合法的 JSON 格式`);
  }
}

export function AgentForm({ mode }: { mode: "create" | "edit" }) {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const [form] = Form.useForm();

  const agentQuery = useOne<AgentRecord>({
    resource: "agents",
    id: id || "",
    queryOptions: { enabled: mode === "edit" && Boolean(id) },
  });

  const catalogQuery = useCustom<ModelCatalogResponse>({
    url: "/v1/models",
    method: "get",
  });

  const kbQuery = useCustom<KnowledgeBaseRecord[]>({
    url: "/v1/knowledge-bases",
    method: "get",
  });

  const toolsQuery = useCustom<ToolRecord[]>({
    url: "/v1/tools",
    method: "get",
  });

  const presetsQuery = useCustom<AgentPresetSummary[]>({
    url: "/v1/agents/presets",
    method: "get",
    queryOptions: { enabled: mode === "create" },
  });

  const { mutate: createAgent, mutation: createMutation } = useCreate<AgentRecord>();
  const { mutate: updateAgent, mutation: updateMutation } = useUpdate<AgentRecord>();

  const catalog = getCustomData(catalogQuery);
  const knowledgeBases = getCustomList(kbQuery).filter((kb) => kb.is_active);
  const registeredTools = getCustomList(toolsQuery).filter((t) => t.is_enabled);
  const presets = getCustomList(presetsQuery);
  const selectedProvider = Form.useWatch("model_provider", form) as string | undefined;
  const providerInfo = catalog?.providers?.find((p) => p.provider === selectedProvider);
  const supportsProviderNativeTools = isResponsesProvider(selectedProvider);
  const selectedProviderTools = (Form.useWatch("visual_provider_tool_types", form) || []) as string[];
  const compactionEnabled = Boolean(Form.useWatch("visual_compaction_enabled", form));
  const appSkillRegistryEnabled = Boolean(
    Form.useWatch("visual_app_skill_registry_enabled", form),
  );

  const syncVisualFieldsToJson = (patch: Partial<AgentVisualConfig>) => {
    const currentJson = (form.getFieldValue("config_json") as string | undefined) || "{}";
    const merged = mergeVisualConfigIntoJson(currentJson, patch);
    form.setFieldValue("config_json", merged);
    if (patch.compaction_enabled !== undefined || patch.compaction_interval !== undefined) {
      const next = extractVisualConfigFromJson(merged);
      form.setFieldsValue({
        visual_compaction_interval: next.compaction_interval ?? undefined,
        visual_compaction_overlap_size: next.compaction_overlap_size ?? undefined,
      });
    }
  };

  const syncJsonToVisualFields = (rawJson: string) => {
    const visual = extractVisualConfigFromJson(rawJson);
    form.setFieldsValue(visualToFormFields(visual));
  };

  useEffect(() => {
    if (mode === "create" && catalog) {
      const currentProv = form.getFieldValue("model_provider");
      if (!currentProv) {
        const defaultEntry = catalog.providers?.find(
          (p) => p.provider === catalog.default_provider,
        );
        const defaultConfigured = Boolean(
          defaultEntry && (defaultEntry.byok_configured || defaultEntry.platform_configured),
        );
        const preferred = defaultConfigured
          ? defaultEntry
          : catalog.providers?.find((p) => p.byok_configured) ||
            catalog.providers?.find((p) => p.platform_configured);
        const nextProvider = preferred?.provider || catalog.default_provider;
        const nextModel =
          preferred?.byok_allowed_models?.[0] ||
          (preferred && preferred.provider !== catalog.default_provider
            ? preferred.models?.[0]
            : undefined) ||
          catalog.default_model;
        form.setFieldsValue({
          model_provider: nextProvider,
          model_name: form.getFieldValue("model_name") || nextModel,
        });
      }
    }
  }, [catalog, mode, form]);

  useEffect(() => {
    const rec = agentQuery.result;
    if (mode === "edit" && rec) {
      const configJson = JSON.stringify(rec.config || {}, null, 2);
      const visual = extractVisualConfigFromJson(configJson);
      form.setFieldsValue({
        slug: rec.slug,
        name: rec.name,
        description: rec.description || "",
        template_type: rec.template_type,
        system_instruction: rec.system_instruction,
        model_provider: rec.model_provider,
        model_name: rec.model_name,
        temperature: rec.temperature,
        enabled_tools: rec.enabled_tools || [],
        memory_enabled: rec.memory_enabled,
        mcp_servers_json: JSON.stringify(rec.mcp_servers || [], null, 2),
        skills_json: JSON.stringify(rec.skills || [], null, 2),
        plugins_json: JSON.stringify(rec.plugins || [], null, 2),
        config_json: configJson,
        ...visualToFormFields(visual),
      });
    }
  }, [agentQuery.result, mode, form]);

  const handleFinish = (values: Record<string, unknown>) => {
    let mcp_servers: Array<Record<string, unknown>> = [];
    let skills: Array<Record<string, unknown>> = [];
    let plugins: Array<unknown> = [];
    let config: Record<string, unknown> = {};
    try {
      mcp_servers = parseJsonField(values.mcp_servers_json as string, [], "MCP Servers");
      skills = parseJsonField(values.skills_json as string, [], "Skills");
      plugins = parseJsonField(values.plugins_json as string, [], "Plugins");
      config = parseJsonField(values.config_json as string, {}, "Config");
    } catch (err) {
      message.error(err instanceof Error ? err.message : "JSON 校验失败");
      return;
    }

    if (mode === "create") {
      const payload: Record<string, unknown> = {
        slug: values.slug,
        name: values.name,
        description: values.description || null,
        template_type: values.template_type,
        system_instruction: values.system_instruction,
        model_provider: values.model_provider,
        model_name: values.model_name,
        temperature: values.temperature,
        enabled_tools: values.enabled_tools || [],
        mcp_servers,
        skills,
        plugins,
        memory_enabled: values.memory_enabled,
        publish_status: values.publish_status || "published",
        config,
      };
      if (typeof values.preset === "string" && values.preset.trim()) {
        payload.preset = values.preset.trim();
      }
      createAgent(
        {
          resource: "agents",
          values: payload,
          successNotification: { message: "Agent 创建成功", type: "success" },
        },
        {
          onSuccess: (res) => {
            navigate(`/agents/show/${res.data.id}`);
          },
        },
      );
    } else if (id) {
      updateAgent(
        {
          resource: "agents",
          id,
          values: {
            name: values.name,
            description: values.description || null,
            system_instruction: values.system_instruction,
            model_provider: values.model_provider,
            model_name: values.model_name,
            temperature: values.temperature,
            enabled_tools: values.enabled_tools || [],
            mcp_servers,
            skills,
            plugins,
            memory_enabled: values.memory_enabled,
            config,
          },
          successNotification: { message: "Agent 更新成功", type: "success" },
        },
        {
          onSuccess: () => {
            navigate(`/agents/show/${id}`);
          },
        },
      );
    }
  };

  return (
    <RequireActiveApp>
      <Space direction="vertical" size={16} style={{ width: "100%" }}>
        <Space>
          <Button icon={<ArrowLeftOutlined />} onClick={() => navigate("/agents")}>
            返回列表
          </Button>
          <Typography.Title level={4} style={{ margin: 0 }}>
            {mode === "create" ? "新建 Agent 智能体" : "编辑 Agent 智能体"}
          </Typography.Title>
        </Space>

        <Card loading={mode === "edit" && agentQuery.query.isLoading}>
          <Form
            form={form}
            layout="vertical"
            initialValues={{
              template_type: "llm_assistant",
              system_instruction: "You are a helpful AI assistant.",
              temperature: 0.2,
              enabled_tools: ["get_current_time", "calculate_math"],
              memory_enabled: true,
              publish_status: "published",
              mcp_servers_json: "[]",
              skills_json: "[]",
              plugins_json: "[]",
              config_json: "{}",
              ...visualToFormFields(DEFAULT_AGENT_VISUAL_CONFIG),
            }}
            onFinish={handleFinish}
          >
            <Row gutter={16}>
              <Col xs={24} md={8}>
                <Form.Item
                  name="slug"
                  label="唯一标识 (slug)"
                  rules={[{ required: true, message: "请输入 slug" }]}
                >
                  <Input disabled={mode === "edit"} placeholder="assistant-v1" />
                </Form.Item>
              </Col>
              <Col xs={24} md={8}>
                <Form.Item name="name" label="显示名称" rules={[{ required: true }]}>
                  <Input placeholder="智能客服助手" />
                </Form.Item>
              </Col>
              <Col xs={24} md={8}>
                <Form.Item name="template_type" label="ADK 2.0 模版类型" rules={[{ required: true }]}>
                  <Select disabled={mode === "edit"} options={ADK2_TEMPLATES} />
                </Form.Item>
              </Col>
            </Row>

            <Form.Item name="description" label="描述">
              <Input placeholder="可选：简述 Agent 的职责与场景" />
            </Form.Item>

            <Row gutter={16}>
              <Col xs={24} md={8}>
                <Form.Item
                  name="model_provider"
                  label="模型 Provider"
                  extra={
                    providerInfo &&
                    !providerInfo.byok_configured &&
                    !providerInfo.platform_configured &&
                    selectedProvider !== "mock" &&
                    selectedProvider !== "gemma3_ollama" ? (
                      <Typography.Text type="warning" style={{ fontSize: 12 }}>
                        当前 Provider 未配置平台 Key 或 BYOK，请先前往{" "}
                        <Link to="/credentials">BYOK 密钥管理</Link> 配置。
                      </Typography.Text>
                    ) : undefined
                  }
                >
                  <Select
                    showSearch
                    allowClear
                    placeholder="选择或输入 Provider"
                    options={(catalog?.providers || []).map((p) => {
                      const badge = p.byok_configured
                        ? " [BYOK]"
                        : p.platform_configured
                          ? " [平台]"
                          : " [未配Key]";
                      return {
                        label: `${p.display_name} (${p.provider})${badge}`,
                        value: p.provider,
                      };
                    })}
                    onChange={(nextProv: string | undefined) => {
                      if (!nextProv) return;
                      const nextInfo = catalog?.providers?.find((p) => p.provider === nextProv);
                      if (!nextInfo) return;
                      const curModel = form.getFieldValue("model_name") as string | undefined;
                      if (
                        nextInfo.byok_allowed_models?.length &&
                        (!curModel || !nextInfo.byok_allowed_models.includes(curModel))
                      ) {
                        form.setFieldValue("model_name", nextInfo.byok_allowed_models[0]);
                      } else if (
                        nextInfo.models?.length &&
                        (!curModel || curModel === catalog?.default_model) &&
                        !nextInfo.models.includes(curModel || "")
                      ) {
                        form.setFieldValue("model_name", nextInfo.models[0]);
                      }
                    }}
                  />
                </Form.Item>
              </Col>
              <Col xs={24} md={8}>
                <Form.Item name="model_name" label="模型名称">
                  <Select
                    mode="tags"
                    maxCount={1}
                    placeholder="选择或直接输入模型名"
                    value={undefined}
                    options={(providerInfo?.models || []).map((m) => ({ label: m, value: m }))}
                    onChange={(vals: string | string[]) => {
                      const val = Array.isArray(vals) ? vals[vals.length - 1] : vals;
                      form.setFieldValue("model_name", val);
                    }}
                  />
                </Form.Item>
              </Col>
              <Col xs={12} md={4}>
                <Form.Item name="temperature" label="Temperature">
                  <InputNumber min={0} max={2} step={0.1} style={{ width: "100%" }} />
                </Form.Item>
              </Col>
              <Col xs={12} md={4}>
                <Form.Item name="memory_enabled" label="长期记忆" valuePropName="checked">
                  <Switch checkedChildren="开启" unCheckedChildren="关闭" />
                </Form.Item>
              </Col>
            </Row>

            {mode === "create" && (
              <Row gutter={16}>
                <Col xs={24} md={8}>
                  <Form.Item name="publish_status" label="初始发布状态">
                    <Select
                      options={[
                        { label: "published（立即可调用）", value: "published" },
                        { label: "draft（草稿）", value: "draft" },
                      ]}
                    />
                  </Form.Item>
                </Col>
                <Col xs={24} md={16}>
                  <Form.Item
                    name="preset"
                    label="官方预设模版 (preset，可选)"
                    extra="选择后服务端会合并该预设的默认指令/工具/plugins/config（显式填写的字段优先）。"
                  >
                    <Select
                      allowClear
                      showSearch
                      optionFilterProp="label"
                      placeholder="不选择则完全使用下方表单配置"
                      options={presets.map((p) => ({
                        label: `${p.name} (${p.id} · ${p.category})`,
                        value: p.id,
                      }))}
                    />
                  </Form.Item>
                </Col>
              </Row>
            )}

            <Form.Item name="system_instruction" label="System Instruction（系统提示词）">
              <Input.TextArea rows={5} />
            </Form.Item>

            <Form.Item
              name="enabled_tools"
              label="启用的内置工具 (enabled_tools)"
              extra="web_search / code_interpreter 会自动映射为 OpenAI Responses 原生服务端工具（web_search 也可在 Gemini 下映射为 Google Search）；第三方网关需支持对应原生工具。"
            >
              <Select
                mode="tags"
                showSearch
                optionFilterProp="label"
                placeholder="选择或输入工具名"
                options={BUILTIN_TOOL_GROUPS}
              />
            </Form.Item>

            <Collapse
              defaultActiveKey={["visual-bindings"]}
              style={{ marginBottom: 16 }}
              items={[
                {
                  key: "visual-bindings",
                  label: "常用能力与工具绑定（与下方 config JSON 自动双向同步）",
                  children: (
                    <>
                      <Row gutter={16}>
                        <Col xs={24} md={8}>
                          <Form.Item
                            name="visual_kb_ids"
                            label="绑定知识库 (knowledge_base_ids)"
                          >
                            <Select
                              mode="multiple"
                              allowClear
                              placeholder="选择要绑定的知识库"
                              options={[
                                { label: "*（全部活跃知识库）", value: "*" },
                                ...knowledgeBases.map((kb) => ({
                                  label: `${kb.name}`,
                                  value: kb.id,
                                })),
                              ]}
                              onChange={(vals: string[]) =>
                                syncVisualFieldsToJson({ knowledge_base_ids: vals })
                              }
                            />
                          </Form.Item>
                        </Col>
                        <Col xs={24} md={8}>
                          <Form.Item
                            name="visual_registered_tool_slugs"
                            label="绑定已注册工具 (registered_tool_slugs)"
                          >
                            <Select
                              mode="tags"
                              allowClear
                              placeholder="按 slug 选择已注册工具 / MCP"
                              options={registeredTools.map((t) => ({
                                label: `${t.name} (${t.slug} · ${t.kind})`,
                                value: t.slug,
                              }))}
                              onChange={(vals: string[]) =>
                                syncVisualFieldsToJson({ registered_tool_slugs: vals })
                              }
                            />
                          </Form.Item>
                        </Col>
                        <Col xs={24} md={8}>
                          <Form.Item
                            name="visual_fallback_models"
                            label="降级容灾模型 (fallback_models)"
                          >
                            <Select
                              mode="tags"
                              allowClear
                              placeholder="例如 openai/gpt-4o-mini"
                              onChange={(vals: string[]) =>
                                syncVisualFieldsToJson({ fallback_models: vals })
                              }
                            />
                          </Form.Item>
                        </Col>
                      </Row>

                      <Row gutter={16}>
                        <Col xs={24} md={16}>
                          <Form.Item
                            name="visual_provider_tool_types"
                            label="Provider 原生服务端工具 (config.provider_tools)"
                            extra={
                              supportsProviderNativeTools ? (
                                "精细配置 OpenAI Responses 原生工具；file_search / remote_mcp / custom 等复杂条目可直接在下方 config JSON 补充，不会被覆盖。"
                              ) : (
                                <Typography.Text type="warning" style={{ fontSize: 12 }}>
                                  仅支持 openai_responses / azure_openai_responses Provider；当前 Provider 保存含 provider_tools 的配置会被服务端拒绝。
                                </Typography.Text>
                              )
                            }
                          >
                            <Select
                              mode="multiple"
                              allowClear
                              placeholder="选择要启用的服务端原生工具"
                              options={PROVIDER_NATIVE_TOOL_OPTIONS}
                              onChange={(vals: string[]) =>
                                syncVisualFieldsToJson({ provider_tool_types: vals })
                              }
                            />
                          </Form.Item>
                        </Col>
                        <Col xs={24} md={8}>
                          <Form.Item
                            name="visual_web_search_context_size"
                            label="web_search 搜索深度 (search_context_size)"
                          >
                            <Select
                              allowClear
                              disabled={!selectedProviderTools.includes("web_search")}
                              placeholder="默认（由上游决定）"
                              options={WEB_SEARCH_CONTEXT_SIZE_OPTIONS}
                              onChange={(val: string | undefined) =>
                                syncVisualFieldsToJson({ web_search_context_size: val || "" })
                              }
                            />
                          </Form.Item>
                        </Col>
                      </Row>

                      <Row gutter={16}>
                        <Col xs={12} md={6}>
                          <Form.Item
                            name="visual_enable_agui_frontend_tools"
                            label="AG-UI 前端工具"
                            valuePropName="checked"
                          >
                            <Switch
                              onChange={(checked) =>
                                syncVisualFieldsToJson({
                                  enable_agui_frontend_tools: checked,
                                })
                              }
                            />
                          </Form.Item>
                        </Col>
                        <Col xs={12} md={6}>
                          <Form.Item
                            name="visual_artifacts_enabled"
                            label="Artifacts 工件支持"
                            valuePropName="checked"
                          >
                            <Switch
                              onChange={(checked) =>
                                syncVisualFieldsToJson({ artifacts_enabled: checked })
                              }
                            />
                          </Form.Item>
                        </Col>
                        <Col xs={12} md={6}>
                          <Form.Item
                            name="visual_reasoning_supported"
                            label="透传思考事件 (Reasoning)"
                            valuePropName="checked"
                          >
                            <Switch
                              onChange={(checked) =>
                                syncVisualFieldsToJson({ reasoning_supported: checked })
                              }
                            />
                          </Form.Item>
                        </Col>
                        <Col xs={12} md={6}>
                          <Form.Item
                            name="visual_a2ui_enabled"
                            label="A2UI 动态卡片"
                            valuePropName="checked"
                          >
                            <Switch
                              onChange={(checked) =>
                                syncVisualFieldsToJson({ a2ui_enabled: checked })
                              }
                            />
                          </Form.Item>
                        </Col>
                      </Row>

                      <Row gutter={16}>
                        <Col xs={24} md={12}>
                          <Form.Item
                            name="visual_app_skill_registry_enabled"
                            label="应用技能库动态检索 (search_skills)"
                            valuePropName="checked"
                            extra="开启后 Agent 自动按需检索当前应用已启用的全部 Skill，适合多 Skill 场景，无需逐一绑定。"
                          >
                            <Switch
                              onChange={(checked) =>
                                syncVisualFieldsToJson({
                                  app_skill_registry_enabled: checked,
                                  ...(checked ? {} : { app_skill_registry_include_builtin: false }),
                                })
                              }
                            />
                          </Form.Item>
                        </Col>
                        <Col xs={24} md={12}>
                          <Form.Item
                            name="visual_app_skill_registry_include_builtin"
                            label="动态检索包含平台内置技能"
                            valuePropName="checked"
                            extra="启用后，search_skills 也可发现并按需加载平台官方预置 Skill（如 imagegen）。"
                          >
                            <Switch
                              disabled={!appSkillRegistryEnabled}
                              onChange={(checked) =>
                                syncVisualFieldsToJson({
                                  app_skill_registry_include_builtin: checked,
                                })
                              }
                            />
                          </Form.Item>
                        </Col>
                      </Row>
                    </>
                  ),
                },
                {
                  key: "visual-model-config",
                  label: "模型推理与生成参数 (config.model_config)",
                  children: (
                    <Row gutter={16}>
                      <Col xs={24} md={8}>
                        <Form.Item
                          name="visual_reasoning_effort"
                          label="推理强度 (reasoning_effort)"
                        >
                          <Select
                            allowClear
                            placeholder="默认（由服务端配置决定）"
                            options={REASONING_EFFORT_OPTIONS}
                            onChange={(val: string | undefined) =>
                              syncVisualFieldsToJson({ reasoning_effort: val || "" })
                            }
                          />
                        </Form.Item>
                      </Col>
                      <Col xs={24} md={8}>
                        <Form.Item
                          name="visual_reasoning_summary"
                          label="推理摘要风格 (reasoning_summary)"
                        >
                          <Select
                            allowClear
                            placeholder="默认（concise）"
                            options={REASONING_SUMMARY_OPTIONS}
                            onChange={(val: string | undefined) =>
                              syncVisualFieldsToJson({ reasoning_summary: val || "" })
                            }
                          />
                        </Form.Item>
                      </Col>
                      <Col xs={24} md={8}>
                        <Form.Item
                          name="visual_tool_turn_reasoning_effort"
                          label="工具轮推理强度 (tool_turn_reasoning_effort)"
                        >
                          <Select
                            allowClear
                            placeholder="默认跟随 reasoning_effort"
                            options={TOOL_TURN_EFFORT_OPTIONS}
                            onChange={(val: string | undefined) =>
                              syncVisualFieldsToJson({ tool_turn_reasoning_effort: val || "" })
                            }
                          />
                        </Form.Item>
                      </Col>
                      <Col xs={12} md={8}>
                        <Form.Item
                          name="visual_max_tokens"
                          label="最大输出 Token (max_tokens)"
                        >
                          <InputNumber
                            min={1}
                            max={131072}
                            style={{ width: "100%" }}
                            placeholder="留空使用默认"
                            onChange={(val) =>
                              syncVisualFieldsToJson({
                                max_tokens: typeof val === "number" ? val : null,
                              })
                            }
                          />
                        </Form.Item>
                      </Col>
                      <Col xs={12} md={8}>
                        <Form.Item
                          name="visual_service_tier"
                          label="服务等级 (service_tier)"
                        >
                          <Select
                            allowClear
                            placeholder="默认"
                            options={SERVICE_TIER_OPTIONS}
                            onChange={(val: string | undefined) =>
                              syncVisualFieldsToJson({ service_tier: val || "" })
                            }
                          />
                        </Form.Item>
                      </Col>
                    </Row>
                  ),
                },
                {
                  key: "visual-runtime-compaction",
                  label: "运行行为、安全审批、会话压缩与 A2UI",
                  children: (
                    <>
                      <Row gutter={16}>
                        <Col xs={24} md={8}>
                          <Form.Item name="visual_agent_mode" label="运行模式 (config.mode)">
                            <Select
                              allowClear
                              placeholder="默认"
                              options={AGENT_MODE_OPTIONS}
                              onChange={(val: string | undefined) =>
                                syncVisualFieldsToJson({ agent_mode: val || "" })
                              }
                            />
                          </Form.Item>
                        </Col>
                        <Col xs={24} md={8}>
                          <Form.Item
                            name="visual_include_contents"
                            label="历史消息传递 (include_contents)"
                          >
                            <Select
                              allowClear
                              placeholder="默认（default）"
                              options={INCLUDE_CONTENTS_OPTIONS}
                              onChange={(val: string | undefined) =>
                                syncVisualFieldsToJson({ include_contents: val || "" })
                              }
                            />
                          </Form.Item>
                        </Col>
                        <Col xs={24} md={8}>
                          <Form.Item
                            name="visual_code_executor"
                            label="代码执行器 (code_executor)"
                          >
                            <Select
                              allowClear
                              placeholder="未开启"
                              options={CODE_EXECUTOR_OPTIONS}
                              onChange={(val: string | undefined) =>
                                syncVisualFieldsToJson({ code_executor: val || "" })
                              }
                            />
                          </Form.Item>
                        </Col>
                      </Row>

                      <Row gutter={16}>
                        <Col xs={24} md={12}>
                          <Form.Item
                            name="visual_require_confirmation_tools"
                            label="需人工审批的工具 (require_confirmation_tools)"
                          >
                            <Select
                              mode="tags"
                              allowClear
                              placeholder="选择或输入需要 HITL 审批的工具名"
                              options={BUILTIN_TOOL_NAMES.map((name) => ({
                                label: name,
                                value: name,
                              }))}
                              onChange={(vals: string[]) =>
                                syncVisualFieldsToJson({ require_confirmation_tools: vals })
                              }
                            />
                          </Form.Item>
                        </Col>
                        <Col xs={24} md={12}>
                          <Form.Item
                            name="visual_allow_scoped_state_keys"
                            label="允许下发的状态键 (allow_scoped_state_keys)"
                          >
                            <Select
                              mode="tags"
                              allowClear
                              placeholder="例如 user:locale, user:cefr_level"
                              onChange={(vals: string[]) =>
                                syncVisualFieldsToJson({ allow_scoped_state_keys: vals })
                              }
                            />
                          </Form.Item>
                        </Col>
                      </Row>

                      <Row gutter={16}>
                        <Col xs={12} md={6}>
                          <Form.Item
                            name="visual_compaction_enabled"
                            label="会话自动压缩 (events_compaction)"
                            valuePropName="checked"
                          >
                            <Switch
                              onChange={(checked) =>
                                syncVisualFieldsToJson({ compaction_enabled: checked })
                              }
                            />
                          </Form.Item>
                        </Col>
                        <Col xs={12} md={6}>
                          <Form.Item
                            name="visual_compaction_interval"
                            label="压缩间隔轮次 (compaction_interval)"
                          >
                            <InputNumber
                              min={1}
                              max={200}
                              disabled={!compactionEnabled}
                              style={{ width: "100%" }}
                              placeholder="默认 16"
                              onChange={(val) =>
                                syncVisualFieldsToJson({
                                  compaction_interval: typeof val === "number" ? val : null,
                                })
                              }
                            />
                          </Form.Item>
                        </Col>
                        <Col xs={12} md={6}>
                          <Form.Item
                            name="visual_compaction_overlap_size"
                            label="重叠轮次 (overlap_size)"
                          >
                            <InputNumber
                              min={0}
                              max={50}
                              disabled={!compactionEnabled}
                              style={{ width: "100%" }}
                              placeholder="默认 4"
                              onChange={(val) =>
                                syncVisualFieldsToJson({
                                  compaction_overlap_size: typeof val === "number" ? val : null,
                                })
                              }
                            />
                          </Form.Item>
                        </Col>
                        <Col xs={12} md={6}>
                          <Form.Item
                            name="visual_pre_compaction_memory_flush"
                            label="压缩前刷写长期记忆"
                            valuePropName="checked"
                          >
                            <Switch
                              disabled={!compactionEnabled}
                              onChange={(checked) =>
                                syncVisualFieldsToJson({ pre_compaction_memory_flush: checked })
                              }
                            />
                          </Form.Item>
                        </Col>
                      </Row>

                      <Row gutter={16}>
                        <Col xs={24} md={12}>
                          <Form.Item name="visual_a2ui_mode" label="A2UI 模式 (a2ui.mode)">
                            <Select
                              allowClear
                              placeholder="默认（tool）"
                              options={A2UI_MODE_OPTIONS}
                              onChange={(val: string | undefined) =>
                                syncVisualFieldsToJson({ a2ui_mode: val || "" })
                              }
                            />
                          </Form.Item>
                        </Col>
                        <Col xs={24} md={12}>
                          <Form.Item name="visual_a2ui_catalog" label="A2UI 组件目录 (a2ui.catalog)">
                            <Select
                              allowClear
                              placeholder="默认（universal）"
                              options={A2UI_CATALOG_OPTIONS}
                              onChange={(val: string | undefined) =>
                                syncVisualFieldsToJson({ a2ui_catalog: val || "" })
                              }
                            />
                          </Form.Item>
                        </Col>
                      </Row>
                    </>
                  ),
                },
              ]}
            />

            <Row gutter={16}>
              <Col xs={24} md={12}>
                <Form.Item name="mcp_servers_json" label="MCP Servers 配置 (JSON Array)">
                  <Input.TextArea rows={5} style={{ fontFamily: "monospace" }} />
                </Form.Item>
              </Col>
              <Col xs={24} md={12}>
                <Form.Item name="skills_json" label="ADK Skills 配置 (JSON Array)">
                  <Input.TextArea rows={5} style={{ fontFamily: "monospace" }} />
                </Form.Item>
              </Col>
            </Row>

            <Row gutter={16}>
              <Col xs={24} md={12}>
                <div style={{ marginBottom: 8 }}>
                  <Space size={8} wrap>
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      快速添加内置插件：
                    </Typography.Text>
                    <Select
                      size="small"
                      showSearch
                      optionFilterProp="label"
                      placeholder="选择插件追加到下方 JSON"
                      style={{ minWidth: 240 }}
                      value={undefined}
                      options={ADK_PLUGIN_PRESETS}
                      onSelect={(val: string | undefined) => {
                        if (!val) return;
                        const current =
                          (form.getFieldValue("plugins_json") as string | undefined) || "[]";
                        form.setFieldValue("plugins_json", appendPluginPresetToJson(current, val));
                      }}
                    />
                  </Space>
                </div>
                <Form.Item name="plugins_json" label="ADK Plugins (JSON Array)">
                  <Input.TextArea rows={4} style={{ fontFamily: "monospace" }} />
                </Form.Item>
              </Col>
              <Col xs={24} md={12}>
                <Form.Item
                  name="config_json"
                  label="高级节点与能力配置 (config JSON：workflow/sub_agents/environments/live)"
                >
                  <Input.TextArea
                    rows={5}
                    style={{ fontFamily: "monospace" }}
                    onBlur={(e) => syncJsonToVisualFields(e.target.value)}
                  />
                </Form.Item>
              </Col>
            </Row>

            <Button
              type="primary"
              htmlType="submit"
              icon={<SaveOutlined />}
              loading={createMutation.isPending || updateMutation.isPending}
            >
              {mode === "create" ? "创建 Agent" : "保存修改"}
            </Button>
          </Form>
        </Card>
      </Space>
    </RequireActiveApp>
  );
}
