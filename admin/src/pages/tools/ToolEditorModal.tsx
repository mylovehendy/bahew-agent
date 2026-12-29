import { useEffect, useMemo, useState } from "react";
import {
  ApiOutlined,
  CheckCircleOutlined,
  CloudServerOutlined,
  DeleteOutlined,
  ExperimentOutlined,
  InboxOutlined,
  PlusOutlined,
  SwapOutlined,
  ThunderboltOutlined,
} from "@ant-design/icons";
import { useCreate, useUpdate } from "@refinedev/core";
import {
  Alert,
  Button,
  Card,
  Checkbox,
  Col,
  Collapse,
  Divider,
  Form,
  Input,
  InputNumber,
  Modal,
  Radio,
  Row,
  Select,
  Space,
  Switch,
  Tabs,
  Tag,
  Typography,
  Upload,
  message,
} from "antd";
import { BUILTIN_TOOL_GROUPS } from "../../lib/agentConfigHelpers";
import { apiRequest } from "../../lib/apiClient";
import {
  DEFAULT_SKILL_MARKDOWN_TEMPLATE,
  PRIMARY_TOOL_KIND_CARDS,
  SAMPLE_OPENAPI_SPEC_JSON,
  TOOL_KIND_LABELS,
  buildBuiltinSkillRefConfig,
  buildMcpConfig,
  buildOpenApiConfig,
  buildSingleEndpointOpenApiSpec,
  buildSkillConfig,
  extractMcpFormValues,
  extractOpenApiFormValues,
  extractSkillFormValues,
  resolveMcpDiscoverHeaders,
  slugifyToolName,
  type KeyValueRow,
  type McpFormValues,
  type OpenApiFormValues,
  type PrimaryToolKind,
  type SingleEndpointParam,
  type SkillFormValues,
} from "../../lib/toolConfigHelpers";
import type {
  BuiltinSkillSummary,
  McpDiscoverResponse,
  OpenApiPreviewResponse,
  SkillParseResponse,
  ToolRecord,
} from "../../types/api";

const { Text, Paragraph } = Typography;

interface ToolEditorModalProps {
  open: boolean;
  editing: ToolRecord | null;
  onClose: () => void;
  onSaved: (created: boolean, kind: string) => void;
}

const DEFAULT_MCP_VALUES: McpFormValues = {
  url: "",
  transport: "auto",
  auth_mode: "none",
  bearer_token: "",
  headers: [],
  credential_key: "",
  credential_header_name: "Authorization",
  credential_header_prefix: "Bearer ",
  forward_app_headers: false,
  tool_filter: [],
  tool_name_prefix: "",
  require_confirmation: false,
  use_mcp_resources: false,
  timeout: 10,
};

const DEFAULT_OPENAPI_VALUES: OpenApiFormValues = {
  spec_dict: null,
  spec_str: "",
  spec_str_type: "json",
  auth_mode: "none",
  bearer_token: "",
  api_key_header_name: "X-API-Key",
  api_key_value: "",
  headers: [],
  forward_app_headers: false,
  tool_name_prefix: "",
  tool_filter: [],
};

const DEFAULT_SKILL_VALUES: SkillFormValues = {
  name: "",
  description: "",
  license: "",
  compatibility: "",
  instructions: "",
  markdown: "",
  resources: { references: [], assets: [], scripts: [] },
};

function renderKindIcon(kind: PrimaryToolKind) {
  if (kind === "mcp_server") return <CloudServerOutlined style={{ fontSize: 22, color: "#1677ff" }} />;
  if (kind === "openapi") return <ApiOutlined style={{ fontSize: 22, color: "#52c41a" }} />;
  return <ThunderboltOutlined style={{ fontSize: 22, color: "#722ed1" }} />;
}

function KeyValueEditor({
  rows,
  onChange,
  keyPlaceholder = "Header 名称",
  valuePlaceholder = "值",
  addText = "添加一行",
  multilineValue = false,
}: {
  rows: KeyValueRow[];
  onChange: (next: KeyValueRow[]) => void;
  keyPlaceholder?: string;
  valuePlaceholder?: string;
  addText?: string;
  multilineValue?: boolean;
}) {
  const updateRow = (idx: number, patch: Partial<KeyValueRow>) => {
    const next = rows.map((row, i) => (i === idx ? { ...row, ...patch } : row));
    onChange(next);
  };
  const removeRow = (idx: number) => {
    onChange(rows.filter((_, i) => i !== idx));
  };
  return (
    <Space direction="vertical" style={{ width: "100%" }} size={8}>
      {rows.map((row, idx) => (
        <div
          key={idx}
          style={{ display: "flex", gap: 8, alignItems: multilineValue ? "flex-start" : "center" }}
        >
          <Input
            style={{ width: multilineValue ? 200 : "38%" }}
            placeholder={keyPlaceholder}
            value={row.key}
            onChange={(e) => updateRow(idx, { key: e.target.value })}
          />
          {multilineValue ? (
            <Input.TextArea
              style={{ flex: 1, fontFamily: "monospace" }}
              rows={3}
              placeholder={valuePlaceholder}
              value={row.value}
              onChange={(e) => updateRow(idx, { value: e.target.value })}
            />
          ) : (
            <Input
              style={{ flex: 1 }}
              placeholder={valuePlaceholder}
              value={row.value}
              onChange={(e) => updateRow(idx, { value: e.target.value })}
            />
          )}
          <Button
            type="text"
            danger
            icon={<DeleteOutlined />}
            onClick={() => removeRow(idx)}
          />
        </div>
      ))}
      <Button
        size="small"
        icon={<PlusOutlined />}
        onClick={() => onChange([...rows, { key: "", value: "" }])}
      >
        {addText}
      </Button>
    </Space>
  );
}

export function ToolEditorModal({ open, editing, onClose, onSaved }: ToolEditorModalProps) {
  const [selectedKind, setSelectedKind] = useState<string | null>(null);
  const [slug, setSlug] = useState("");
  const [slugTouched, setSlugTouched] = useState(false);
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [isEnabled, setIsEnabled] = useState(true);
  const [baseConfig, setBaseConfig] = useState<Record<string, unknown>>({});

  // MCP state
  const [mcpValues, setMcpValues] = useState<McpFormValues>(DEFAULT_MCP_VALUES);
  const [mcpOauthTestToken, setMcpOauthTestToken] = useState("");
  const [mcpDiscovering, setMcpDiscovering] = useState(false);
  const [mcpDiscovery, setMcpDiscovery] = useState<McpDiscoverResponse | null>(null);

  // OpenAPI state
  const [oaValues, setOaValues] = useState<OpenApiFormValues>(DEFAULT_OPENAPI_VALUES);
  const [oaTab, setOaTab] = useState<string>("upload");
  const [oaUrl, setOaUrl] = useState("");
  const [oaPasteText, setOaPasteText] = useState("");
  const [oaPasteFormat, setOaPasteFormat] = useState<"json" | "yaml">("json");
  const [oaPreviewing, setOaPreviewing] = useState(false);
  const [oaPreview, setOaPreview] = useState<OpenApiPreviewResponse | null>(null);
  const [epServerUrl, setEpServerUrl] = useState("");
  const [epMethod, setEpMethod] = useState<"GET" | "POST" | "PUT" | "PATCH" | "DELETE">("GET");
  const [epPath, setEpPath] = useState("/orders/{order_id}");
  const [epOpId, setEpOpId] = useState("get_order");
  const [epSummary, setEpSummary] = useState("查询订单详情");
  const [epParams, setEpParams] = useState<SingleEndpointParam[]>([
    { name: "order_id", location: "path", type: "string", required: true, description: "订单编号" },
  ]);

  // Skill state
  const [skillTab, setSkillTab] = useState<string>("upload");
  const [skillValues, setSkillValues] = useState<SkillFormValues>(DEFAULT_SKILL_VALUES);
  const [skillParsing, setSkillParsing] = useState(false);
  const [skillParsed, setSkillParsed] = useState<SkillParseResponse | null>(null);
  const [builtinSkills, setBuiltinSkills] = useState<BuiltinSkillSummary[]>([]);
  const [builtinSkillsLoading, setBuiltinSkillsLoading] = useState(false);
  const [builtinSkillRef, setBuiltinSkillRef] = useState<string>("");
  const [copyingBuiltinName, setCopyingBuiltinName] = useState<string>("");

  // Legacy builtin state
  const [builtinToolName, setBuiltinToolName] = useState("");

  // Raw JSON override
  const [rawJsonMode, setRawJsonMode] = useState(false);
  const [rawJsonText, setRawJsonText] = useState("{}");

  const { mutate: createTool, mutation: createMutation } = useCreate<ToolRecord>();
  const { mutate: updateTool, mutation: updateMutation } = useUpdate<ToolRecord>();

  useEffect(() => {
    if (!open) return;
    setMcpDiscovery(null);
    setMcpOauthTestToken("");
    setOaPreview(null);
    setSkillParsed(null);
    setBuiltinSkillRef("");
    setCopyingBuiltinName("");
    setRawJsonMode(false);

    if (editing) {
      const cfg = (editing.config || {}) as Record<string, unknown>;
      setSelectedKind(editing.kind);
      setSlug(editing.slug);
      setSlugTouched(true);
      setName(editing.name);
      setDescription(editing.description || "");
      setIsEnabled(editing.is_enabled);
      setBaseConfig(cfg);
      setRawJsonText(JSON.stringify(cfg, null, 2));

      if (editing.kind === "mcp_server") {
        setMcpValues(extractMcpFormValues(cfg));
      } else if (editing.kind === "openapi") {
        const extracted = extractOpenApiFormValues(cfg);
        setOaValues(extracted);
        setOaTab("paste");
        if (extracted.spec_dict) {
          setOaPasteFormat("json");
          setOaPasteText(JSON.stringify(extracted.spec_dict, null, 2));
        } else if (extracted.spec_str) {
          setOaPasteFormat(extracted.spec_str_type);
          setOaPasteText(extracted.spec_str);
        } else {
          setOaPasteText("");
        }
      } else if (editing.kind === "skill") {
        if (String(cfg.source || "").toLowerCase() === "builtin_skill" && cfg.builtin_name) {
          setBuiltinSkillRef(String(cfg.builtin_name));
          setSkillValues(DEFAULT_SKILL_VALUES);
          setSkillTab("builtin");
        } else {
          const extracted = extractSkillFormValues(cfg);
          setSkillValues(extracted);
          setSkillTab(extracted.markdown ? "markdown" : "guided");
        }
      } else if (editing.kind === "builtin") {
        setBuiltinToolName(String(cfg.tool_name || editing.slug || ""));
      }
    } else {
      setSelectedKind(null);
      setSlug("");
      setSlugTouched(false);
      setName("");
      setDescription("");
      setIsEnabled(true);
      setBaseConfig({});
      setRawJsonText("{}");
      setMcpValues(DEFAULT_MCP_VALUES);
      setOaValues(DEFAULT_OPENAPI_VALUES);
      setOaTab("upload");
      setOaUrl("");
      setOaPasteText("");
      setOaPasteFormat("json");
      setSkillValues(DEFAULT_SKILL_VALUES);
      setSkillTab("builtin");
      setBuiltinToolName("");
    }
  }, [open, editing]);

  useEffect(() => {
    if (!open || selectedKind !== "skill") return;
    let cancelled = false;
    setBuiltinSkillsLoading(true);
    apiRequest<BuiltinSkillSummary[]>("/v1/tools/skills/builtin", { method: "GET" })
      .then((list) => {
        if (!cancelled) setBuiltinSkills(Array.isArray(list) ? list : []);
      })
      .catch(() => {
        if (!cancelled) setBuiltinSkills([]);
      })
      .finally(() => {
        if (!cancelled) setBuiltinSkillsLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [open, selectedKind]);

  const generatedConfig = useMemo<Record<string, unknown>>(() => {
    if (selectedKind === "mcp_server") {
      return buildMcpConfig(mcpValues, baseConfig);
    }
    if (selectedKind === "openapi") {
      return buildOpenApiConfig(oaValues, baseConfig);
    }
    if (selectedKind === "skill") {
      if (skillTab === "builtin" && builtinSkillRef) {
        return buildBuiltinSkillRefConfig(builtinSkillRef, baseConfig);
      }
      if (skillTab === "upload" && skillParsed?.config) {
        return skillParsed.config;
      }
      const mode: "markdown" | "guided" = skillTab === "guided" ? "guided" : "markdown";
      return buildSkillConfig(mode, skillValues, baseConfig);
    }
    if (selectedKind === "builtin") {
      return { ...baseConfig, tool_name: builtinToolName || slug };
    }
    return baseConfig;
  }, [selectedKind, mcpValues, oaValues, skillTab, builtinSkillRef, skillParsed, skillValues, builtinToolName, slug, baseConfig]);

  const handleNameChange = (val: string) => {
    setName(val);
    if (!editing && !slugTouched) {
      setSlug(slugifyToolName(val));
    }
  };

  const handleToggleRawJson = (enabled: boolean) => {
    if (enabled) {
      setRawJsonText(JSON.stringify(generatedConfig, null, 2));
    }
    setRawJsonMode(enabled);
  };

  const handleMcpDiscover = async () => {
    const cleanUrl = mcpValues.url.trim();
    if (!cleanUrl) {
      message.warning("请先填写 MCP Server URL");
      return;
    }
    if (mcpValues.auth_mode === "bearer" && !mcpValues.bearer_token.trim()) {
      message.warning("请先填写 Bearer Token 再测试连接");
      return;
    }
    setMcpDiscovering(true);
    setMcpDiscovery(null);
    try {
      const headers = resolveMcpDiscoverHeaders(mcpValues, mcpOauthTestToken);
      const res = await apiRequest<McpDiscoverResponse>("/v1/tools/mcp/discover", {
        method: "POST",
        json: {
          url: cleanUrl,
          transport: mcpValues.transport === "auto" ? undefined : mcpValues.transport,
          headers,
          timeout: mcpValues.timeout || 10,
          use_mcp_resources: mcpValues.use_mcp_resources,
          tool_name_prefix: mcpValues.tool_name_prefix.trim() || undefined,
        },
      });
      setMcpDiscovery(res);
      if (res.ok) {
        message.success(`连接成功，发现 ${res.tools.length} 个工具 (${res.latency_ms}ms)`);
      } else {
        message.error(`连接失败: ${res.error || "未知错误"}`);
      }
    } catch (err) {
      message.error(err instanceof Error ? err.message : "探测 MCP Server 失败");
    } finally {
      setMcpDiscovering(false);
    }
  };

  const runOpenApiPreview = async (payload: Record<string, unknown>) => {
    setOaPreviewing(true);
    setOaPreview(null);
    try {
      const headers =
        oaValues.auth_mode === "custom_headers"
          ? Object.fromEntries(
              oaValues.headers.filter((r) => r.key.trim()).map((r) => [r.key.trim(), r.value]),
            )
          : oaValues.auth_mode === "bearer" && oaValues.bearer_token.trim()
            ? { Authorization: `Bearer ${oaValues.bearer_token.trim()}` }
            : oaValues.auth_mode === "api_key_header" &&
                oaValues.api_key_header_name.trim() &&
                oaValues.api_key_value.trim()
              ? { [oaValues.api_key_header_name.trim()]: oaValues.api_key_value.trim() }
              : undefined;
      const res = await apiRequest<OpenApiPreviewResponse>("/v1/tools/openapi/preview", {
        method: "POST",
        json: {
          ...payload,
          tool_name_prefix: oaValues.tool_name_prefix.trim() || undefined,
          headers,
        },
      });
      setOaPreview(res);
      setOaValues((prev) => ({
        ...prev,
        spec_dict: res.spec_dict,
        spec_str: "",
      }));
      if (!editing && !name.trim() && res.title) {
        setName(res.title);
        if (!slugTouched) setSlug(slugifyToolName(res.title));
      }
      message.success(`解析成功，共生成 ${res.tools.length} 个可用接口工具`);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "OpenAPI 解析失败");
    } finally {
      setOaPreviewing(false);
    }
  };

  const handleOpenApiFileUpload = async (file: File) => {
    try {
      const text = await file.text();
      const fmt: "json" | "yaml" = /\.(ya?ml)$/i.test(file.name) ? "yaml" : "json";
      setOaPasteFormat(fmt);
      setOaPasteText(text);
      await runOpenApiPreview({ spec_str: text, spec_str_type: fmt });
    } catch (err) {
      message.error(err instanceof Error ? err.message : "读取 OpenAPI 文件失败");
    }
  };

  const handleSelectBuiltinSkillRef = (skill: BuiltinSkillSummary) => {
    setBuiltinSkillRef(skill.name);
    if (!editing) {
      if (!name.trim()) setName(skill.name);
      if (!slugTouched) setSlug(slugifyToolName(skill.name));
      if (!description.trim()) setDescription(skill.description);
    }
    message.success(`已选择引用平台内置技能 "${skill.name}"`);
  };

  const handleCopyBuiltinSkill = async (skill: BuiltinSkillSummary) => {
    setCopyingBuiltinName(skill.name);
    try {
      const copied = await apiRequest<SkillParseResponse>(
        `/v1/tools/skills/builtin/${encodeURIComponent(skill.name)}`,
        { method: "GET" },
      );
      setBuiltinSkillRef("");
      setSkillValues(extractSkillFormValues(copied.config));
      if (!editing) {
        if (!name.trim()) setName(`${copied.name} (自定义)`);
        if (!slugTouched) setSlug(`${copied.suggested_slug}-custom`);
        if (!description.trim()) setDescription(copied.description);
      }
      setSkillTab("markdown");
      message.success(`已复制 "${skill.name}" 的 SKILL.md 与资源，可按需修改后保存`);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "复制内置技能失败");
    } finally {
      setCopyingBuiltinName("");
    }
  };

  const handleSkillFileUpload = async (file: File) => {
    setSkillParsing(true);
    setSkillParsed(null);
    try {
      const formData = new FormData();
      formData.append("file", file);
      const res = await apiRequest<SkillParseResponse>("/v1/tools/skills/parse", {
        method: "POST",
        body: formData,
      });
      setSkillParsed(res);
      setSkillValues(extractSkillFormValues(res.config));
      if (!editing) {
        if (!name.trim()) setName(res.name);
        if (!slugTouched) setSlug(res.suggested_slug);
        if (!description.trim()) setDescription(res.description);
      }
      message.success(`Skill "${res.name}" 解析成功`);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "解析 Skill 文件失败");
    } finally {
      setSkillParsing(false);
    }
  };

  const handleSubmit = () => {
    if (!selectedKind) {
      message.warning("请先选择一种工具类型");
      return;
    }
    const cleanName = name.trim();
    const cleanSlug = slug.trim();
    if (!cleanName) {
      message.warning("请填写显示名称");
      return;
    }
    if (!editing && cleanSlug.length < 2) {
      message.warning("Slug 长度至少为 2 个字符");
      return;
    }

    let finalConfig: Record<string, unknown>;
    if (rawJsonMode) {
      try {
        const parsed = JSON.parse(rawJsonText || "{}");
        if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
          message.error("Config 必须是 JSON 对象");
          return;
        }
        finalConfig = parsed as Record<string, unknown>;
      } catch {
        message.error("Config JSON 格式无效");
        return;
      }
    } else {
      finalConfig = generatedConfig;
      if (selectedKind === "mcp_server" && !String(finalConfig.url || "").trim()) {
        message.warning("请填写 MCP Server URL");
        return;
      }
      if (
        selectedKind === "mcp_server" &&
        mcpValues.auth_mode === "bearer" &&
        !mcpValues.bearer_token.trim()
      ) {
        message.warning("请填写 Bearer Token，或切换其他鉴权方式");
        return;
      }
      if (
        selectedKind === "mcp_server" &&
        mcpValues.auth_mode === "oauth" &&
        !mcpValues.credential_key.trim()
      ) {
        message.warning("请填写用户级 OAuth 的 Credential Key，或切换其他鉴权方式");
        return;
      }
      if (
        selectedKind === "openapi" &&
        !finalConfig.spec_dict &&
        !String(finalConfig.spec_str || "").trim()
      ) {
        message.warning("请先上传、导入或生成 OpenAPI 规格");
        return;
      }
      if (selectedKind === "skill" && skillTab === "builtin" && !builtinSkillRef) {
        message.warning("请先选择一个平台内置技能，或切换至上传/编辑 Tab");
        return;
      }
      if (selectedKind === "skill" && skillTab === "upload" && !skillParsed) {
        message.warning("请先上传并解析 SKILL.md 或 .zip 技能包");
        return;
      }
      if (selectedKind === "skill" && skillTab === "markdown" && !skillValues.markdown.trim()) {
        message.warning("请填写 SKILL.md 内容");
        return;
      }
      if (
        selectedKind === "skill" &&
        skillTab === "guided" &&
        (!skillValues.name.trim() || !skillValues.description.trim())
      ) {
        message.warning("请填写 Skill 名称和触发描述");
        return;
      }
    }

    if (editing) {
      updateTool(
        {
          resource: "tools",
          id: editing.id,
          values: {
            name: cleanName,
            description: description.trim() || null,
            config: finalConfig,
            is_enabled: isEnabled,
          },
          successNotification: { message: "工具配置已更新", type: "success" },
        },
        {
          onSuccess: () => {
            onSaved(false, editing.kind);
            onClose();
          },
        },
      );
    } else {
      createTool(
        {
          resource: "tools",
          values: {
            slug: cleanSlug,
            name: cleanName,
            kind: selectedKind,
            description: description.trim() || null,
            config: finalConfig,
            is_enabled: isEnabled,
          },
          successNotification: false,
        },
        {
          onSuccess: () => {
            onSaved(true, selectedKind);
            onClose();
          },
        },
      );
    }
  };

  const kindMeta = selectedKind ? TOOL_KIND_LABELS[selectedKind] || { label: selectedKind, color: "blue" } : null;
  const builtinOptions = BUILTIN_TOOL_GROUPS.map((g) => ({
    label: g.label,
    options: g.options,
  }));

  const isSaving = createMutation.isPending || updateMutation.isPending;

  return (
    <Modal
      title={
        editing ? (
          <Space>
            <span>编辑工具</span>
            <code>{editing.slug}</code>
            {kindMeta && <Tag color={kindMeta.color}>{kindMeta.label}</Tag>}
          </Space>
        ) : selectedKind && kindMeta ? (
          <Space>
            <span>注册新工具</span>
            <Tag color={kindMeta.color}>{kindMeta.label}</Tag>
            <Button
              size="small"
              type="link"
              icon={<SwapOutlined />}
              onClick={() => {
                setSelectedKind(null);
                setRawJsonMode(false);
              }}
            >
              切换类型
            </Button>
          </Space>
        ) : (
          "选择要接入的工具类型"
        )
      }
      open={open}
      onCancel={onClose}
      width={780}
      destroyOnClose
      footer={
        selectedKind
          ? [
              <Button key="cancel" onClick={onClose}>
                取消
              </Button>,
              <Button key="submit" type="primary" loading={isSaving} onClick={handleSubmit}>
                {editing ? "保存修改" : "注册工具"}
              </Button>,
            ]
          : [
              <Button key="cancel" onClick={onClose}>
                取消
              </Button>,
            ]
      }
    >
      {!selectedKind ? (
        <div>
          <Paragraph type="secondary" style={{ marginBottom: 16 }}>
            根据你要接入的能力选择一种类型，我们会提供对应的可视化配置与一键检测/解析：
          </Paragraph>
          <Row gutter={[16, 16]}>
            {PRIMARY_TOOL_KIND_CARDS.map((card) => (
              <Col span={8} key={card.kind}>
                <Card
                  hoverable
                  style={{ height: "100%", borderRadius: 10 }}
                  onClick={() => setSelectedKind(card.kind)}
                >
                  <Space direction="vertical" size={10} style={{ width: "100%" }}>
                    <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
                      {renderKindIcon(card.kind)}
                      <Tag color={card.color}>{card.badge}</Tag>
                    </div>
                    <Typography.Title level={5} style={{ margin: 0 }}>
                      {card.title}
                    </Typography.Title>
                    <Paragraph style={{ margin: 0, fontSize: 13 }} type="secondary">
                      {card.subtitle}
                    </Paragraph>
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      {card.examples}
                    </Text>
                  </Space>
                </Card>
              </Col>
            ))}
          </Row>
          <Alert
            style={{ marginTop: 16 }}
            type="info"
            showIcon
            message="想要开启联网搜索、图像/视频生成、记忆检索、数学计算等平台内置工具？"
            description="无需在此注册，直接前往 Agent 编辑页的「启用工具」中勾选即可。"
          />
        </div>
      ) : (
        <Form layout="vertical">
          <Row gutter={12}>
            <Col span={10}>
              <Form.Item label="显示名称" required style={{ marginBottom: 12 }}>
                <Input
                  placeholder={
                    selectedKind === "mcp_server"
                      ? "例如：GitHub MCP"
                      : selectedKind === "openapi"
                        ? "例如：订单查询 API"
                        : "例如：合同审核规范"
                  }
                  value={name}
                  onChange={(e) => handleNameChange(e.target.value)}
                />
              </Form.Item>
            </Col>
            <Col span={10}>
              <Form.Item
                label="Slug（唯一标识）"
                required
                extra="仅小写字母、数字和连字符"
                style={{ marginBottom: 12 }}
              >
                <Input
                  disabled={Boolean(editing)}
                  placeholder="my-tool-slug"
                  value={slug}
                  onChange={(e) => {
                    setSlugTouched(true);
                    setSlug(e.target.value);
                  }}
                />
              </Form.Item>
            </Col>
            <Col span={4}>
              <Form.Item label="启用状态" style={{ marginBottom: 12 }}>
                <Switch checked={isEnabled} onChange={setIsEnabled} />
              </Form.Item>
            </Col>
          </Row>
          <Form.Item label="描述（可选）" style={{ marginBottom: 12 }}>
            <Input
              placeholder="简要说明这个工具的用途"
              value={description}
              onChange={(e) => setDescription(e.target.value)}
            />
          </Form.Item>

          <Divider style={{ margin: "12px 0" }} />

          {/* ==================== MCP PANEL ==================== */}
          {selectedKind === "mcp_server" && !rawJsonMode && (
            <div>
              <Row gutter={12}>
                <Col span={16}>
                  <Form.Item
                    label="服务地址 URL"
                    required
                    extra="支持远程 Streamable HTTP / SSE；多租户环境出于安全考虑禁用本地 stdio。"
                  >
                    <Input
                      placeholder="https://mcp.example.com/mcp"
                      value={mcpValues.url}
                      onChange={(e) => setMcpValues((p) => ({ ...p, url: e.target.value }))}
                    />
                  </Form.Item>
                </Col>
                <Col span={8}>
                  <Form.Item label="传输协议">
                    <Select
                      value={mcpValues.transport}
                      onChange={(v) => setMcpValues((p) => ({ ...p, transport: v }))}
                      options={[
                        { label: "自动检测（推荐）", value: "auto" },
                        { label: "Streamable HTTP", value: "streamable_http" },
                        { label: "SSE", value: "sse" },
                      ]}
                    />
                  </Form.Item>
                </Col>
              </Row>

              <Form.Item label="鉴权方式">
                <Radio.Group
                  optionType="button"
                  buttonStyle="solid"
                  value={mcpValues.auth_mode}
                  onChange={(e) => {
                    const nextMode = e.target.value;
                    setMcpValues((p) => ({
                      ...p,
                      auth_mode: nextMode,
                      headers:
                        nextMode === "headers" && p.headers.length === 0
                          ? [{ key: "", value: "" }]
                          : p.headers,
                    }));
                  }}
                  options={[
                    { label: "无鉴权", value: "none" },
                    { label: "Bearer Token", value: "bearer" },
                    { label: "自定义请求头", value: "headers" },
                    { label: "用户级 OAuth 凭据", value: "oauth" },
                  ]}
                />
              </Form.Item>

              {mcpValues.auth_mode === "bearer" && (
                <Form.Item
                  label="Bearer Token"
                  required
                  extra='适用于固定 API Key / 服务令牌；自动生成 headers.Authorization = "Bearer <Token>"，直接粘贴 Token 即可（带或不带 Bearer 前缀均可）。'
                >
                  <Input.Password
                    placeholder="粘贴 MCP Token，例如 vie-prod-..."
                    value={mcpValues.bearer_token}
                    onChange={(e) => setMcpValues((p) => ({ ...p, bearer_token: e.target.value }))}
                  />
                </Form.Item>
              )}

              {mcpValues.auth_mode === "headers" && (
                <Form.Item
                  label="自定义请求头"
                  extra="例如 Header 名称填 Authorization、值填 Bearer <Token>，或填 X-API-Key 等固定请求头。"
                >
                  <KeyValueEditor
                    rows={mcpValues.headers}
                    onChange={(headers) => setMcpValues((p) => ({ ...p, headers }))}
                    keyPlaceholder="Authorization"
                    valuePlaceholder="Bearer your-token"
                    addText="添加请求头"
                  />
                </Form.Item>
              )}

              {mcpValues.auth_mode === "oauth" && (
                <div>
                  <Alert
                    type="info"
                    showIcon
                    style={{ marginBottom: 12 }}
                    message="仅用于终端用户独立授权（每个终端用户使用各自的 Token）"
                    description="下方 Credential Key 是服务端凭据索引名（如 github_oauth），不是明文 Token；运行时按当前用户从 /v1/user-credentials/{credential_key} 读取并注入。如果是固定 API Key / Bearer Token，请切换到「Bearer Token」。"
                  />
                  <Row gutter={12}>
                    <Col span={10}>
                      <Form.Item label="Credential Key" required extra="对应终端用户 /v1/user-credentials 中的 key">
                        <Input
                          placeholder="github_oauth"
                          value={mcpValues.credential_key}
                          onChange={(e) => setMcpValues((p) => ({ ...p, credential_key: e.target.value }))}
                        />
                      </Form.Item>
                    </Col>
                    <Col span={8}>
                      <Form.Item label="Header 名称">
                        <Input
                          value={mcpValues.credential_header_name}
                          onChange={(e) =>
                            setMcpValues((p) => ({ ...p, credential_header_name: e.target.value }))
                          }
                        />
                      </Form.Item>
                    </Col>
                    <Col span={6}>
                      <Form.Item label="前缀">
                        <Input
                          value={mcpValues.credential_header_prefix}
                          onChange={(e) =>
                            setMcpValues((p) => ({ ...p, credential_header_prefix: e.target.value }))
                          }
                        />
                      </Form.Item>
                    </Col>
                  </Row>
                  <Form.Item label="测试用临时 Token（仅用于下方连接探测，不会保存）">
                    <Input.Password
                      placeholder="可选：粘贴一个临时 Token 以测试连接并发现工具"
                      value={mcpOauthTestToken}
                      onChange={(e) => setMcpOauthTestToken(e.target.value)}
                    />
                  </Form.Item>
                </div>
              )}

              <Space align="center" style={{ marginBottom: 12 }} wrap>
                <Switch
                  checked={mcpValues.forward_app_headers}
                  onChange={(v) => setMcpValues((p) => ({ ...p, forward_app_headers: v }))}
                />
                <Text>透传应用与用户身份请求头（X-App-Id / X-User-Id）</Text>
              </Space>

              <div style={{ marginBottom: 12 }}>
                <Button
                  icon={<ExperimentOutlined />}
                  loading={mcpDiscovering}
                  onClick={() => void handleMcpDiscover()}
                >
                  测试连接并发现工具
                </Button>
              </div>

              {mcpDiscovery && (
                <Alert
                  style={{ marginBottom: 12 }}
                  type={mcpDiscovery.ok ? "success" : "error"}
                  showIcon
                  message={
                    mcpDiscovery.ok
                      ? `连接成功（${mcpDiscovery.transport} · ${mcpDiscovery.latency_ms}ms · 发现 ${mcpDiscovery.tools.length} 个工具）`
                      : `连接失败（${mcpDiscovery.latency_ms}ms）`
                  }
                  description={
                    mcpDiscovery.ok ? (
                      mcpDiscovery.tools.length > 0 ? (
                        <div style={{ marginTop: 8 }}>
                          <Text type="secondary" style={{ display: "block", marginBottom: 6 }}>
                            可勾选要开放给 Agent 的工具（全不选则默认全部开放）：
                          </Text>
                          <Checkbox.Group
                            style={{ display: "flex", flexDirection: "column", gap: 4 }}
                            value={mcpValues.tool_filter}
                            onChange={(checked) =>
                              setMcpValues((p) => ({
                                ...p,
                                tool_filter: checked.map((v) => String(v)),
                              }))
                            }
                          >
                            {mcpDiscovery.tools.map((t) => (
                              <Checkbox key={t.name} value={t.name}>
                                <code>{t.name}</code>
                                {t.description ? (
                                  <Text type="secondary" style={{ marginLeft: 8, fontSize: 12 }}>
                                    {t.description.slice(0, 80)}
                                  </Text>
                                ) : null}
                              </Checkbox>
                            ))}
                          </Checkbox.Group>
                        </div>
                      ) : (
                        "服务端未返回任何工具。"
                      )
                    ) : (
                      <Space direction="vertical" size={4}>
                        <span>{mcpDiscovery.error || "无法连接目标 MCP 服务"}</span>
                        {mcpValues.auth_mode === "oauth" && !mcpOauthTestToken.trim() ? (
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            提示：当前为「用户级 OAuth 凭据」模式且未填测试用临时 Token，本次探测未携带鉴权头；如需连接固定 Token 的 MCP 服务，请改选「Bearer Token」。
                          </Text>
                        ) : null}
                      </Space>
                    )
                  }
                />
              )}

              <Collapse
                size="small"
                items={[
                  {
                    key: "mcp-adv",
                    label: "高级选项（工具过滤、前缀、超时、确认机制）",
                    children: (
                      <Row gutter={12}>
                        <Col span={12}>
                          <Form.Item label="tool_filter（限定开放的工具名）">
                            <Select
                              mode="tags"
                              style={{ width: "100%" }}
                              placeholder="输入工具名回车；留空则全部开放"
                              value={mcpValues.tool_filter}
                              onChange={(v) => setMcpValues((p) => ({ ...p, tool_filter: v }))}
                            />
                          </Form.Item>
                        </Col>
                        <Col span={6}>
                          <Form.Item label="工具名前缀">
                            <Input
                              placeholder="gh"
                              value={mcpValues.tool_name_prefix}
                              onChange={(e) =>
                                setMcpValues((p) => ({ ...p, tool_name_prefix: e.target.value }))
                              }
                            />
                          </Form.Item>
                        </Col>
                        <Col span={6}>
                          <Form.Item label="超时（秒）">
                            <InputNumber
                              min={1}
                              max={60}
                              style={{ width: "100%" }}
                              value={mcpValues.timeout}
                              onChange={(v) =>
                                setMcpValues((p) => ({ ...p, timeout: Number(v) || 10 }))
                              }
                            />
                          </Form.Item>
                        </Col>
                        <Col span={12}>
                          <Space>
                            <Switch
                              checked={mcpValues.require_confirmation}
                              onChange={(v) =>
                                setMcpValues((p) => ({ ...p, require_confirmation: v }))
                              }
                            />
                            <Text>调用前要求人工确认（HITL）</Text>
                          </Space>
                        </Col>
                        <Col span={12}>
                          <Space>
                            <Switch
                              checked={mcpValues.use_mcp_resources}
                              onChange={(v) =>
                                setMcpValues((p) => ({ ...p, use_mcp_resources: v }))
                              }
                            />
                            <Text>启用 MCP Resources 读取</Text>
                          </Space>
                        </Col>
                      </Row>
                    ),
                  },
                ]}
              />
            </div>
          )}

          {/* ==================== OPENAPI PANEL ==================== */}
          {selectedKind === "openapi" && !rawJsonMode && (
            <div>
              <Tabs
                activeKey={oaTab}
                onChange={setOaTab}
                items={[
                  {
                    key: "upload",
                    label: "上传 OpenAPI 文件",
                    children: (
                      <Upload.Dragger
                        accept=".json,.yaml,.yml"
                        multiple={false}
                        showUploadList={false}
                        beforeUpload={(file) => {
                          void handleOpenApiFileUpload(file);
                          return false;
                        }}
                      >
                        <p className="ant-upload-drag-icon">
                          <InboxOutlined />
                        </p>
                        <p className="ant-upload-text">点击或拖拽上传 OpenAPI 3.0 JSON / YAML 文件</p>
                        <p className="ant-upload-hint">上传后将自动校验接口地址并解析出所有可用工具</p>
                      </Upload.Dragger>
                    ),
                  },
                  {
                    key: "paste",
                    label: "粘贴或 URL 导入",
                    children: (
                      <Space direction="vertical" style={{ width: "100%" }} size={10}>
                        <div style={{ display: "flex", gap: 8 }}>
                          <Input
                            placeholder="输入 OpenAPI JSON/YAML URL，例如 https://api.example.com/openapi.json"
                            value={oaUrl}
                            onChange={(e) => setOaUrl(e.target.value)}
                          />
                          <Button
                            loading={oaPreviewing}
                            onClick={() => {
                              if (!oaUrl.trim()) {
                                message.warning("请输入 OpenAPI URL");
                                return;
                              }
                              void runOpenApiPreview({ spec_url: oaUrl.trim() });
                            }}
                          >
                            从 URL 导入
                          </Button>
                        </div>
                        <Space>
                          <Radio.Group
                            size="small"
                            value={oaPasteFormat}
                            onChange={(e) => setOaPasteFormat(e.target.value)}
                            options={[
                              { label: "JSON", value: "json" },
                              { label: "YAML", value: "yaml" },
                            ]}
                          />
                          <Button
                            size="small"
                            onClick={() => {
                              setOaPasteFormat("json");
                              setOaPasteText(SAMPLE_OPENAPI_SPEC_JSON);
                            }}
                          >
                            填入示例
                          </Button>
                          <Button
                            size="small"
                            type="primary"
                            ghost
                            loading={oaPreviewing}
                            onClick={() => {
                              if (!oaPasteText.trim()) {
                                message.warning("请先粘贴 OpenAPI 规格内容");
                                return;
                              }
                              void runOpenApiPreview({
                                spec_str: oaPasteText,
                                spec_str_type: oaPasteFormat,
                              });
                            }}
                          >
                            解析预览
                          </Button>
                        </Space>
                        <Input.TextArea
                          rows={6}
                          style={{ fontFamily: "monospace" }}
                          placeholder="在此粘贴 OpenAPI 3.x JSON 或 YAML 内容"
                          value={oaPasteText}
                          onChange={(e) => setOaPasteText(e.target.value)}
                        />
                      </Space>
                    ),
                  },
                  {
                    key: "wizard",
                    label: "单接口快捷向导",
                    children: (
                      <Space direction="vertical" style={{ width: "100%" }} size={8}>
                        <Row gutter={8}>
                          <Col span={10}>
                            <Form.Item label="Base URL" style={{ marginBottom: 8 }}>
                              <Input
                                placeholder="https://api.example.com"
                                value={epServerUrl}
                                onChange={(e) => setEpServerUrl(e.target.value)}
                              />
                            </Form.Item>
                          </Col>
                          <Col span={5}>
                            <Form.Item label="Method" style={{ marginBottom: 8 }}>
                              <Select
                                value={epMethod}
                                onChange={setEpMethod}
                                options={["GET", "POST", "PUT", "PATCH", "DELETE"].map((m) => ({
                                  label: m,
                                  value: m,
                                }))}
                              />
                            </Form.Item>
                          </Col>
                          <Col span={9}>
                            <Form.Item label="路径 Path" style={{ marginBottom: 8 }}>
                              <Input
                                placeholder="/orders/{order_id}"
                                value={epPath}
                                onChange={(e) => setEpPath(e.target.value)}
                              />
                            </Form.Item>
                          </Col>
                        </Row>
                        <Row gutter={8}>
                          <Col span={10}>
                            <Form.Item label="工具名 (operationId)" style={{ marginBottom: 8 }}>
                              <Input
                                placeholder="get_order"
                                value={epOpId}
                                onChange={(e) => setEpOpId(e.target.value)}
                              />
                            </Form.Item>
                          </Col>
                          <Col span={14}>
                            <Form.Item label="功能描述 (summary)" style={{ marginBottom: 8 }}>
                              <Input
                                placeholder="告诉模型这个接口做什么"
                                value={epSummary}
                                onChange={(e) => setEpSummary(e.target.value)}
                              />
                            </Form.Item>
                          </Col>
                        </Row>
                        <Text strong>请求参数</Text>
                        {epParams.map((p, idx) => (
                          <div key={idx} style={{ display: "flex", gap: 6, alignItems: "center" }}>
                            <Input
                              style={{ width: 120 }}
                              placeholder="参数名"
                              value={p.name}
                              onChange={(e) =>
                                setEpParams((prev) =>
                                  prev.map((x, i) => (i === idx ? { ...x, name: e.target.value } : x)),
                                )
                              }
                            />
                            <Select
                              style={{ width: 92 }}
                              value={p.location}
                              onChange={(v) =>
                                setEpParams((prev) =>
                                  prev.map((x, i) => (i === idx ? { ...x, location: v } : x)),
                                )
                              }
                              options={[
                                { label: "query", value: "query" },
                                { label: "path", value: "path" },
                                { label: "body", value: "body" },
                              ]}
                            />
                            <Select
                              style={{ width: 96 }}
                              value={p.type}
                              onChange={(v) =>
                                setEpParams((prev) =>
                                  prev.map((x, i) => (i === idx ? { ...x, type: v } : x)),
                                )
                              }
                              options={["string", "number", "integer", "boolean"].map((t) => ({
                                label: t,
                                value: t,
                              }))}
                            />
                            <Input
                              style={{ flex: 1 }}
                              placeholder="参数说明"
                              value={p.description}
                              onChange={(e) =>
                                setEpParams((prev) =>
                                  prev.map((x, i) =>
                                    i === idx ? { ...x, description: e.target.value } : x,
                                  ),
                                )
                              }
                            />
                            <Checkbox
                              checked={p.location === "path" || p.required}
                              disabled={p.location === "path"}
                              onChange={(e) =>
                                setEpParams((prev) =>
                                  prev.map((x, i) =>
                                    i === idx ? { ...x, required: e.target.checked } : x,
                                  ),
                                )
                              }
                            >
                              必填
                            </Checkbox>
                            <Button
                              type="text"
                              danger
                              icon={<DeleteOutlined />}
                              onClick={() => setEpParams((prev) => prev.filter((_, i) => i !== idx))}
                            />
                          </div>
                        ))}
                        <Space>
                          <Button
                            size="small"
                            icon={<PlusOutlined />}
                            onClick={() =>
                              setEpParams((prev) => [
                                ...prev,
                                {
                                  name: "",
                                  location: epMethod === "GET" ? "query" : "body",
                                  type: "string",
                                  required: false,
                                  description: "",
                                },
                              ])
                            }
                          >
                            添加参数
                          </Button>
                          <Button
                            size="small"
                            type="primary"
                            loading={oaPreviewing}
                            onClick={() => {
                              if (!epServerUrl.trim()) {
                                message.warning("请填写 Base URL");
                                return;
                              }
                              const spec = buildSingleEndpointOpenApiSpec({
                                serverUrl: epServerUrl,
                                method: epMethod,
                                path: epPath,
                                operationId: epOpId,
                                summary: epSummary,
                                params: epParams,
                              });
                              void runOpenApiPreview({ spec_dict: spec });
                            }}
                          >
                            生成并预览 OpenAPI 规格
                          </Button>
                        </Space>
                      </Space>
                    ),
                  },
                ]}
              />

              {oaPreview && (
                <Card size="small" style={{ marginTop: 12, marginBottom: 12, background: "#f6ffed", borderColor: "#b7eb8f" }}>
                  <Space direction="vertical" style={{ width: "100%" }} size={6}>
                    <Space wrap>
                      <CheckCircleOutlined style={{ color: "#52c41a" }} />
                      <strong>{oaPreview.title || "OpenAPI 规格"}</strong>
                      {oaPreview.version && <Tag>v{oaPreview.version}</Tag>}
                      {oaPreview.servers.map((s) => (
                        <Tag key={s} color="green">
                          {s}
                        </Tag>
                      ))}
                    </Space>
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      共解析出 {oaPreview.tools.length} 个工具（可勾选限定开放范围，全不选则全部开放）：
                    </Text>
                    <Checkbox.Group
                      style={{ display: "flex", flexDirection: "column", gap: 4 }}
                      value={oaValues.tool_filter}
                      onChange={(checked) =>
                        setOaValues((p) => ({
                          ...p,
                          tool_filter: checked.map((v) => String(v)),
                        }))
                      }
                    >
                      {oaPreview.tools.map((t) => (
                        <Checkbox key={t.name} value={t.name}>
                          <code>{t.name}</code>
                          {t.description ? (
                            <Text type="secondary" style={{ marginLeft: 8, fontSize: 12 }}>
                              {t.description.slice(0, 80)}
                            </Text>
                          ) : null}
                        </Checkbox>
                      ))}
                    </Checkbox.Group>
                  </Space>
                </Card>
              )}

              <Divider style={{ margin: "12px 0" }} />
              <Form.Item label="API 鉴权方式">
                <Radio.Group
                  optionType="button"
                  buttonStyle="solid"
                  value={oaValues.auth_mode}
                  onChange={(e) => setOaValues((p) => ({ ...p, auth_mode: e.target.value }))}
                  options={[
                    { label: "无鉴权", value: "none" },
                    { label: "Bearer Token", value: "bearer" },
                    { label: "API Key 请求头", value: "api_key_header" },
                    { label: "自定义请求头", value: "custom_headers" },
                  ]}
                />
              </Form.Item>
              {oaValues.auth_mode === "bearer" && (
                <Form.Item label="Bearer Token">
                  <Input.Password
                    placeholder="sk-..."
                    value={oaValues.bearer_token}
                    onChange={(e) => setOaValues((p) => ({ ...p, bearer_token: e.target.value }))}
                  />
                </Form.Item>
              )}
              {oaValues.auth_mode === "api_key_header" && (
                <Row gutter={12}>
                  <Col span={10}>
                    <Form.Item label="请求头名称">
                      <Input
                        value={oaValues.api_key_header_name}
                        onChange={(e) =>
                          setOaValues((p) => ({ ...p, api_key_header_name: e.target.value }))
                        }
                      />
                    </Form.Item>
                  </Col>
                  <Col span={14}>
                    <Form.Item label="API Key 值">
                      <Input.Password
                        value={oaValues.api_key_value}
                        onChange={(e) =>
                          setOaValues((p) => ({ ...p, api_key_value: e.target.value }))
                        }
                      />
                    </Form.Item>
                  </Col>
                </Row>
              )}
              {oaValues.auth_mode === "custom_headers" && (
                <Form.Item label="自定义请求头">
                  <KeyValueEditor
                    rows={oaValues.headers}
                    onChange={(headers) => setOaValues((p) => ({ ...p, headers }))}
                    addText="添加请求头"
                  />
                </Form.Item>
              )}
              <Space align="center" style={{ marginBottom: 12 }}>
                <Switch
                  checked={oaValues.forward_app_headers}
                  onChange={(v) => setOaValues((p) => ({ ...p, forward_app_headers: v }))}
                />
                <Text>透传应用与用户身份请求头（X-App-Id / X-User-Id / X-User-Sub）</Text>
              </Space>

              <Collapse
                size="small"
                items={[
                  {
                    key: "oa-adv",
                    label: "高级选项（工具名前缀、过滤）",
                    children: (
                      <Row gutter={12}>
                        <Col span={8}>
                          <Form.Item label="tool_name_prefix">
                            <Input
                              placeholder="crm"
                              value={oaValues.tool_name_prefix}
                              onChange={(e) =>
                                setOaValues((p) => ({ ...p, tool_name_prefix: e.target.value }))
                              }
                            />
                          </Form.Item>
                        </Col>
                        <Col span={16}>
                          <Form.Item label="tool_filter">
                            <Select
                              mode="tags"
                              style={{ width: "100%" }}
                              placeholder="留空则开放规格中的所有接口"
                              value={oaValues.tool_filter}
                              onChange={(v) => setOaValues((p) => ({ ...p, tool_filter: v }))}
                            />
                          </Form.Item>
                        </Col>
                      </Row>
                    ),
                  },
                ]}
              />
            </div>
          )}

          {/* ==================== SKILL PANEL ==================== */}
          {selectedKind === "skill" && !rawJsonMode && (
            <div>
              <Tabs
                activeKey={skillTab}
                onChange={setSkillTab}
                items={[
                  {
                    key: "builtin",
                    label: `平台内置技能库 (${builtinSkills.length})`,
                    children: (
                      <Space direction="vertical" style={{ width: "100%" }} size={12}>
                        <Alert
                          type="info"
                          showIcon
                          message="可直接引用平台官方预置 Skill（跟随平台自动升级），也可复制一份到编辑器按自己业务改写。"
                        />
                        {builtinSkillRef && (
                          <Alert
                            type="success"
                            showIcon
                            message={`当前已选择直接引用平台内置技能：${builtinSkillRef}`}
                          />
                        )}
                        {builtinSkillsLoading ? (
                          <Card loading size="small" />
                        ) : builtinSkills.length === 0 ? (
                          <Alert
                            type="warning"
                            showIcon
                            message="当前服务端暂未配置可用的平台内置技能，可切换至「上传 SKILL.md / .zip」或「编辑 SKILL.md」自建。"
                          />
                        ) : (
                          <Row gutter={[12, 12]}>
                            {builtinSkills.map((sk) => {
                              const selected = builtinSkillRef === sk.name;
                              return (
                                <Col span={24} key={sk.name}>
                                  <Card
                                    size="small"
                                    style={
                                      selected
                                        ? { borderColor: "#52c41a", background: "#f6ffed" }
                                        : undefined
                                    }
                                    title={
                                      <Space>
                                        <ThunderboltOutlined style={{ color: "#722ed1" }} />
                                        <code>{sk.name}</code>
                                        {selected && <Tag color="green">已引用</Tag>}
                                        {sk.license && <Tag>{sk.license}</Tag>}
                                      </Space>
                                    }
                                    extra={
                                      <Space>
                                        <Button
                                          size="small"
                                          type={selected ? "default" : "primary"}
                                          onClick={() => handleSelectBuiltinSkillRef(sk)}
                                        >
                                          {selected ? "已选中引用" : "直接引用（跟随平台更新）"}
                                        </Button>
                                        <Button
                                          size="small"
                                          loading={copyingBuiltinName === sk.name}
                                          onClick={() => void handleCopyBuiltinSkill(sk)}
                                        >
                                          复制并自定义
                                        </Button>
                                      </Space>
                                    }
                                  >
                                    <Paragraph style={{ marginBottom: 8, fontSize: 13 }}>
                                      {sk.description}
                                    </Paragraph>
                                    <Space wrap size={[4, 6]}>
                                      {sk.references.map((f) => (
                                        <Tag key={`bref-${f}`} color="blue">
                                          references/{f}
                                        </Tag>
                                      ))}
                                      {sk.assets.map((f) => (
                                        <Tag key={`basset-${f}`} color="cyan">
                                          assets/{f}
                                        </Tag>
                                      ))}
                                      {sk.scripts.map((f) => (
                                        <Tag key={`bscript-${f}`} color="orange">
                                          scripts/{f}
                                        </Tag>
                                      ))}
                                      {sk.references.length === 0 &&
                                        sk.assets.length === 0 &&
                                        sk.scripts.length === 0 && (
                                          <Text type="secondary" style={{ fontSize: 12 }}>
                                            纯指令 Skill（无附加资源）
                                          </Text>
                                        )}
                                    </Space>
                                  </Card>
                                </Col>
                              );
                            })}
                          </Row>
                        )}
                      </Space>
                    ),
                  },
                  {
                    key: "upload",
                    label: "上传 SKILL.md / .zip",
                    children: (
                      <Space direction="vertical" style={{ width: "100%" }} size={12}>
                        <Upload.Dragger
                          accept=".md,.markdown,.zip"
                          multiple={false}
                          showUploadList={false}
                          disabled={skillParsing}
                          beforeUpload={(file) => {
                            void handleSkillFileUpload(file);
                            return false;
                          }}
                        >
                          <p className="ant-upload-drag-icon">
                            <InboxOutlined />
                          </p>
                          <p className="ant-upload-text">
                            {skillParsing
                              ? "正在解析并校验技能包..."
                              : "点击或拖拽上传 SKILL.md 或 .zip Agent Skill 技能包"}
                          </p>
                          <p className="ant-upload-hint">
                            支持 agentskills.io 标准目录结构：SKILL.md + 可选 references/、assets/、scripts/（单包 ≤10MB）
                          </p>
                        </Upload.Dragger>

                        {skillParsed && (
                          <Card
                            size="small"
                            title={
                              <Space>
                                <CheckCircleOutlined style={{ color: "#52c41a" }} />
                                <span>已解析：{skillParsed.name}</span>
                                <Tag color="purple">{skillParsed.suggested_slug}</Tag>
                              </Space>
                            }
                          >
                            <Space direction="vertical" style={{ width: "100%" }} size={8}>
                              <div>
                                <Text strong>L1 触发描述：</Text>
                                <Text>{skillParsed.description}</Text>
                              </div>
                              {skillParsed.license && (
                                <div>
                                  <Text strong>License：</Text>
                                  <Tag>{skillParsed.license}</Tag>
                                </div>
                              )}
                              <div>
                                <Text strong>L2 指令预览：</Text>
                                <pre
                                  style={{
                                    maxHeight: 140,
                                    overflow: "auto",
                                    background: "#fafafa",
                                    border: "1px solid #f0f0f0",
                                    borderRadius: 6,
                                    padding: 8,
                                    marginTop: 4,
                                    fontSize: 12,
                                    whiteSpace: "pre-wrap",
                                  }}
                                >
                                  {skillParsed.instructions.slice(0, 800)}
                                  {skillParsed.instructions.length > 800 ? "\n..." : ""}
                                </pre>
                              </div>
                              <Space wrap>
                                <Text strong>L3 资源：</Text>
                                {skillParsed.references.map((f) => (
                                  <Tag key={`ref-${f}`} color="blue">
                                    references/{f}
                                  </Tag>
                                ))}
                                {skillParsed.assets.map((f) => (
                                  <Tag key={`asset-${f}`} color="cyan">
                                    assets/{f}
                                  </Tag>
                                ))}
                                {skillParsed.scripts.map((f) => (
                                  <Tag key={`script-${f}`} color="orange">
                                    scripts/{f}
                                  </Tag>
                                ))}
                                {skillParsed.references.length === 0 &&
                                  skillParsed.assets.length === 0 &&
                                  skillParsed.scripts.length === 0 && (
                                    <Text type="secondary">无附加资源</Text>
                                  )}
                              </Space>
                              {skillParsed.warnings.map((w, idx) => (
                                <Alert key={idx} type="warning" showIcon message={w} />
                              ))}
                              {skillParsed.skipped_binary_assets.length > 0 && (
                                <Text type="secondary" style={{ fontSize: 12 }}>
                                  已跳过二进制文件：{skillParsed.skipped_binary_assets.join("、")}
                                </Text>
                              )}
                            </Space>
                          </Card>
                        )}
                      </Space>
                    ),
                  },
                  {
                    key: "markdown",
                    label: "编辑 SKILL.md",
                    children: (
                      <Space direction="vertical" style={{ width: "100%" }} size={8}>
                        <Space>
                          <Button
                            size="small"
                            onClick={() =>
                              setSkillValues((p) => ({
                                ...p,
                                markdown: DEFAULT_SKILL_MARKDOWN_TEMPLATE,
                              }))
                            }
                          >
                            插入标准模板
                          </Button>
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            顶部 YAML 必须包含 <code>name</code>（小写 kebab-case）和{" "}
                            <code>description</code>
                          </Text>
                        </Space>
                        <Input.TextArea
                          rows={12}
                          style={{ fontFamily: "monospace" }}
                          placeholder={DEFAULT_SKILL_MARKDOWN_TEMPLATE}
                          value={skillValues.markdown}
                          onChange={(e) =>
                            setSkillValues((p) => ({ ...p, markdown: e.target.value }))
                          }
                        />
                      </Space>
                    ),
                  },
                  {
                    key: "guided",
                    label: "表单向导",
                    children: (
                      <Space direction="vertical" style={{ width: "100%" }} size={8}>
                        <Row gutter={12}>
                          <Col span={10}>
                            <Form.Item
                              label="Skill 名称"
                              required
                              extra="将自动规范化为小写 kebab-case"
                              style={{ marginBottom: 8 }}
                            >
                              <Input
                                placeholder="invoice-review"
                                value={skillValues.name}
                                onChange={(e) =>
                                  setSkillValues((p) => ({ ...p, name: e.target.value }))
                                }
                              />
                            </Form.Item>
                          </Col>
                          <Col span={14}>
                            <Form.Item
                              label="触发描述（Description）"
                              required
                              extra="决定模型何时自动加载此技能"
                              style={{ marginBottom: 8 }}
                            >
                              <Input
                                placeholder="当用户要求审核发票、核对税号或报销金额时使用"
                                value={skillValues.description}
                                onChange={(e) =>
                                  setSkillValues((p) => ({ ...p, description: e.target.value }))
                                }
                              />
                            </Form.Item>
                          </Col>
                        </Row>
                        <Form.Item label="执行步骤指令（Markdown 正文）" style={{ marginBottom: 8 }}>
                          <Input.TextArea
                            rows={6}
                            placeholder="1. 检查发票抬头与金额&#10;2. 核对税号格式&#10;3. 输出审核结论"
                            value={skillValues.instructions}
                            onChange={(e) =>
                              setSkillValues((p) => ({ ...p, instructions: e.target.value }))
                            }
                          />
                        </Form.Item>
                        <Collapse
                          size="small"
                          items={[
                            {
                              key: "skill-l3",
                              label: "可选：L3 附加资源（references / assets / scripts）",
                              children: (
                                <Space direction="vertical" style={{ width: "100%" }} size={12}>
                                  <div>
                                    <Text strong style={{ display: "block", marginBottom: 6 }}>
                                      references/（参考文档）
                                    </Text>
                                    <KeyValueEditor
                                      rows={skillValues.resources.references}
                                      onChange={(references) =>
                                        setSkillValues((p) => ({
                                          ...p,
                                          resources: { ...p.resources, references },
                                        }))
                                      }
                                      keyPlaceholder="rules.md"
                                      valuePlaceholder="参考文档文本内容..."
                                      addText="添加参考文档"
                                      multilineValue
                                    />
                                  </div>
                                  <div>
                                    <Text strong style={{ display: "block", marginBottom: 6 }}>
                                      assets/（文本模板 / Schema）
                                    </Text>
                                    <KeyValueEditor
                                      rows={skillValues.resources.assets}
                                      onChange={(assets) =>
                                        setSkillValues((p) => ({
                                          ...p,
                                          resources: { ...p.resources, assets },
                                        }))
                                      }
                                      keyPlaceholder="template.json"
                                      valuePlaceholder="模板文本内容..."
                                      addText="添加资源"
                                      multilineValue
                                    />
                                  </div>
                                  <div>
                                    <Text strong style={{ display: "block", marginBottom: 6 }}>
                                      scripts/（脚本 · 仅在 Agent 开启 Sandbox 后可执行）
                                    </Text>
                                    <KeyValueEditor
                                      rows={skillValues.resources.scripts}
                                      onChange={(scripts) =>
                                        setSkillValues((p) => ({
                                          ...p,
                                          resources: { ...p.resources, scripts },
                                        }))
                                      }
                                      keyPlaceholder="check.py"
                                      valuePlaceholder="脚本源代码..."
                                      addText="添加脚本"
                                      multilineValue
                                    />
                                  </div>
                                </Space>
                              ),
                            },
                          ]}
                        />
                      </Space>
                    ),
                  },
                ]}
              />
            </div>
          )}

          {/* ==================== LEGACY BUILTIN PANEL ==================== */}
          {selectedKind === "builtin" && !rawJsonMode && (
            <Form.Item
              label="关联内置工具名称"
              extra="说明：新的内置工具建议直接在 Agent 编辑页的「启用工具」中勾选；此处仅用于兼容维护已有记录。"
            >
              <Select
                showSearch
                placeholder="选择内置工具"
                value={builtinToolName || undefined}
                onChange={setBuiltinToolName}
                options={builtinOptions}
              />
            </Form.Item>
          )}

          {/* ==================== ADVANCED JSON ==================== */}
          <Divider style={{ margin: "12px 0" }} />
          <Collapse
            size="small"
            items={[
              {
                key: "raw-json",
                label: (
                  <Space>
                    <span>高级 JSON 预览 / 直接编辑</span>
                    {rawJsonMode && <Tag color="orange">手动编辑中</Tag>}
                  </Space>
                ),
                children: (
                  <Space direction="vertical" style={{ width: "100%" }} size={8}>
                    <Space>
                      <Switch checked={rawJsonMode} onChange={handleToggleRawJson} />
                      <Text>手动编辑原始 Config JSON（开启后以文本框内容为准）</Text>
                    </Space>
                    <Input.TextArea
                      rows={8}
                      readOnly={!rawJsonMode}
                      style={{
                        fontFamily: "monospace",
                        background: rawJsonMode ? undefined : "#fafafa",
                      }}
                      value={rawJsonMode ? rawJsonText : JSON.stringify(generatedConfig, null, 2)}
                      onChange={(e) => setRawJsonText(e.target.value)}
                    />
                  </Space>
                ),
              },
            ]}
          />
        </Form>
      )}
    </Modal>
  );
}
