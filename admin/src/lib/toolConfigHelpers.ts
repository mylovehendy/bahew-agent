import type { ToolRecord } from "../types/api";

export type PrimaryToolKind = "mcp_server" | "openapi" | "skill";

export interface ToolKindCardInfo {
  kind: PrimaryToolKind;
  title: string;
  badge: string;
  color: string;
  subtitle: string;
  examples: string;
}

export const PRIMARY_TOOL_KIND_CARDS: ToolKindCardInfo[] = [
  {
    kind: "mcp_server",
    title: "远程 MCP Server",
    badge: "mcp_server",
    color: "blue",
    subtitle: "连接第三方或自建的远程 MCP 服务（Streamable HTTP / SSE），一键测试连接并勾选要开放的工具。",
    examples: "例：GitHub MCP、高德地图 MCP、Notion MCP、企业内部 MCP",
  },
  {
    kind: "openapi",
    title: "REST API / OpenAPI",
    badge: "openapi",
    color: "green",
    subtitle: "把现有 HTTP 接口变成 Agent 工具。支持上传 Swagger/OpenAPI 文件、URL 导入或单接口快捷向导。",
    examples: "例：查询订单状态、创建工单、提交业务表单",
  },
  {
    kind: "skill",
    title: "Agent Skill 技能包",
    badge: "skill",
    color: "purple",
    subtitle: "上传 SKILL.md / .zip 技能包或在线编写业务 SOP、参考文档与脚本，Agent 按需加载执行。",
    examples: "例：合同审核规范、客服排障流程、周报生成模板",
  },
];

export const TOOL_KIND_LABELS: Record<string, { label: string; color: string }> = {
  mcp_server: { label: "远程 MCP", color: "blue" },
  openapi: { label: "REST API", color: "green" },
  skill: { label: "Agent Skill", color: "purple" },
  builtin: { label: "内置工具", color: "default" },
};

export const DEFAULT_SKILL_MARKDOWN_TEMPLATE = `---
name: my-custom-skill
description: 当用户需要执行特定业务流程或参考内部规范时使用此技能。
---

# 技能执行步骤

1. 先理解用户的具体目标与约束条件。
2. 严格按照以下业务规则进行处理与核验。
3. 若缺少关键信息，先向用户简明提问确认。
4. 用清晰、结构化的格式输出最终结果。
`;

export const SAMPLE_OPENAPI_SPEC_JSON = JSON.stringify(
  {
    openapi: "3.0.3",
    info: {
      title: "示例订单 API",
      version: "1.0.0",
    },
    servers: [{ url: "https://api.example.com" }],
    paths: {
      "/orders/{order_id}": {
        get: {
          operationId: "get_order",
          summary: "根据订单号查询订单详情",
          parameters: [
            {
              name: "order_id",
              in: "path",
              required: true,
              schema: { type: "string" },
              description: "订单编号",
            },
          ],
          responses: {
            "200": { description: "成功返回订单详情" },
          },
        },
      },
    },
  },
  null,
  2,
);

export interface KeyValueRow {
  key: string;
  value: string;
}

export function slugifyToolName(raw: string): string {
  const cleaned = raw
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 64)
    .replace(/-+$/g, "");
  return cleaned;
}

export function recordToKvList(raw: unknown): KeyValueRow[] {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return [];
  return Object.entries(raw as Record<string, unknown>)
    .filter(([k]) => Boolean(k))
    .map(([key, value]) => ({
      key,
      value: value === null || value === undefined ? "" : String(value),
    }));
}

export function kvListToRecord(rows: KeyValueRow[] | undefined): Record<string, string> {
  const result: Record<string, string> = {};
  if (!Array.isArray(rows)) return result;
  for (const row of rows) {
    const k = (row?.key || "").trim();
    if (!k) continue;
    result[k] = row?.value ?? "";
  }
  return result;
}

/* ==================== MCP Helpers ==================== */

export type McpAuthMode = "none" | "bearer" | "headers" | "oauth";

export interface McpFormValues {
  url: string;
  transport: "auto" | "streamable_http" | "sse";
  auth_mode: McpAuthMode;
  bearer_token: string;
  headers: KeyValueRow[];
  credential_key: string;
  credential_header_name: string;
  credential_header_prefix: string;
  forward_app_headers: boolean;
  tool_filter: string[];
  tool_name_prefix: string;
  require_confirmation: boolean;
  use_mcp_resources: boolean;
  timeout: number;
}

function normalizeBearerToken(raw: string): string {
  return raw.trim().replace(/^bearer\s+/i, "").trim();
}

export function extractMcpFormValues(config: Record<string, unknown> | null | undefined): McpFormValues {
  const cfg = config || {};
  const headers = recordToKvList(cfg.headers);
  const hasOAuth = Boolean(cfg.inject_credential_bearer && cfg.credential_key);
  const rawTransport = String(cfg.transport || "").trim().toLowerCase();
  const transport: McpFormValues["transport"] =
    rawTransport === "sse"
      ? "sse"
      : rawTransport === "streamable_http"
        ? "streamable_http"
        : "auto";
  const isSingleBearerHeader =
    !hasOAuth &&
    headers.length === 1 &&
    headers[0].key.toLowerCase() === "authorization" &&
    /^bearer\s+\S+/i.test(headers[0].value.trim());
  const auth_mode: McpAuthMode = hasOAuth
    ? "oauth"
    : isSingleBearerHeader
      ? "bearer"
      : headers.length > 0
        ? "headers"
        : "none";
  const bearer_token = isSingleBearerHeader ? normalizeBearerToken(headers[0].value) : "";

  return {
    url: String(cfg.url || ""),
    transport,
    auth_mode,
    bearer_token,
    headers,
    credential_key: String(cfg.credential_key || ""),
    credential_header_name: String(cfg.credential_header_name || "Authorization"),
    credential_header_prefix:
      cfg.credential_header_prefix !== undefined && cfg.credential_header_prefix !== null
        ? String(cfg.credential_header_prefix)
        : "Bearer ",
    forward_app_headers: Boolean(cfg.forward_app_headers),
    tool_filter: Array.isArray(cfg.tool_filter)
      ? cfg.tool_filter.map((v) => String(v)).filter(Boolean)
      : [],
    tool_name_prefix: String(cfg.tool_name_prefix || ""),
    require_confirmation: Boolean(cfg.require_confirmation),
    use_mcp_resources: Boolean(cfg.use_mcp_resources),
    timeout: typeof cfg.timeout === "number" && Number.isFinite(cfg.timeout) ? cfg.timeout : 10,
  };
}

export function resolveMcpDiscoverHeaders(
  values: McpFormValues,
  oauthTestToken?: string,
): Record<string, string> | undefined {
  if (values.auth_mode === "bearer") {
    const token = normalizeBearerToken(values.bearer_token || "");
    return token ? { Authorization: `Bearer ${token}` } : undefined;
  }
  if (values.auth_mode === "headers") {
    const rec = kvListToRecord(values.headers);
    return Object.keys(rec).length > 0 ? rec : undefined;
  }
  if (values.auth_mode === "oauth") {
    const rawToken = (oauthTestToken || "").trim();
    if (!rawToken) return undefined;
    const headerName = (values.credential_header_name || "").trim() || "Authorization";
    const prefix =
      values.credential_header_prefix !== undefined && values.credential_header_prefix !== null
        ? values.credential_header_prefix
        : "Bearer ";
    const trimmedPrefix = prefix.trim();
    let finalValue = `${prefix}${rawToken}`;
    if (trimmedPrefix) {
      const escapedPrefix = trimmedPrefix.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      if (new RegExp(`^${escapedPrefix}\\s+`, "i").test(rawToken)) {
        finalValue = rawToken;
      }
    }
    return { [headerName]: finalValue };
  }
  return undefined;
}

export function buildMcpConfig(
  values: McpFormValues,
  baseConfig: Record<string, unknown> = {},
): Record<string, unknown> {
  const next: Record<string, unknown> = { ...baseConfig };

  // Remove managed keys first so switching modes leaves no stale fields.
  for (const key of [
    "url",
    "transport",
    "headers",
    "inject_credential_bearer",
    "credential_key",
    "credential_header_name",
    "credential_header_prefix",
    "forward_app_headers",
    "tool_filter",
    "tool_name_prefix",
    "require_confirmation",
    "use_mcp_resources",
    "timeout",
  ]) {
    delete next[key];
  }

  const cleanUrl = (values.url || "").trim();
  if (cleanUrl) next.url = cleanUrl;
  if (values.transport && values.transport !== "auto") {
    next.transport = values.transport;
  }

  if (values.auth_mode === "bearer") {
    const token = normalizeBearerToken(values.bearer_token || "");
    if (token) next.headers = { Authorization: `Bearer ${token}` };
  } else if (values.auth_mode === "headers") {
    const rec = kvListToRecord(values.headers);
    if (Object.keys(rec).length > 0) next.headers = rec;
  } else if (values.auth_mode === "oauth") {
    const ck = (values.credential_key || "").trim();
    if (ck) {
      next.inject_credential_bearer = true;
      next.credential_key = ck;
      const hn = (values.credential_header_name || "").trim();
      if (hn && hn !== "Authorization") next.credential_header_name = hn;
      if (
        values.credential_header_prefix !== undefined &&
        values.credential_header_prefix !== "Bearer "
      ) {
        next.credential_header_prefix = values.credential_header_prefix;
      }
    }
  }

  if (values.forward_app_headers) next.forward_app_headers = true;
  if (values.tool_filter.length > 0) next.tool_filter = [...values.tool_filter];
  const prefix = (values.tool_name_prefix || "").trim();
  if (prefix) next.tool_name_prefix = prefix;
  if (values.require_confirmation) next.require_confirmation = true;
  if (values.use_mcp_resources) next.use_mcp_resources = true;
  if (typeof values.timeout === "number" && Number.isFinite(values.timeout) && values.timeout > 0) {
    next.timeout = values.timeout;
  }

  return next;
}

/* ==================== OpenAPI Helpers ==================== */

export type OpenApiAuthMode = "none" | "bearer" | "api_key_header" | "custom_headers";

export interface OpenApiFormValues {
  spec_dict: Record<string, unknown> | null;
  spec_str: string;
  spec_str_type: "json" | "yaml";
  auth_mode: OpenApiAuthMode;
  bearer_token: string;
  api_key_header_name: string;
  api_key_value: string;
  headers: KeyValueRow[];
  forward_app_headers: boolean;
  tool_name_prefix: string;
  tool_filter: string[];
}

export interface SingleEndpointParam {
  name: string;
  location: "query" | "path" | "body";
  type: "string" | "number" | "integer" | "boolean";
  required: boolean;
  description: string;
}

export interface SingleEndpointInput {
  serverUrl: string;
  method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  path: string;
  operationId: string;
  summary: string;
  params: SingleEndpointParam[];
}

export function extractOpenApiFormValues(
  config: Record<string, unknown> | null | undefined,
): OpenApiFormValues {
  const cfg = config || {};
  const headersRec =
    cfg.headers && typeof cfg.headers === "object" && !Array.isArray(cfg.headers)
      ? (cfg.headers as Record<string, unknown>)
      : {};
  const entries = Object.entries(headersRec).map(([k, v]) => [k, String(v ?? "")] as const);

  let auth_mode: OpenApiAuthMode = "none";
  let bearer_token = "";
  let api_key_header_name = "X-API-Key";
  let api_key_value = "";

  if (entries.length === 1) {
    const [k, v] = entries[0];
    if (k.toLowerCase() === "authorization" && /^bearer\s+/i.test(v)) {
      auth_mode = "bearer";
      bearer_token = v.replace(/^bearer\s+/i, "");
    } else if (k.toLowerCase().includes("api-key") || k.toLowerCase().includes("apikey")) {
      auth_mode = "api_key_header";
      api_key_header_name = k;
      api_key_value = v;
    } else {
      auth_mode = "custom_headers";
    }
  } else if (entries.length > 1) {
    auth_mode = "custom_headers";
  }

  return {
    spec_dict:
      cfg.spec_dict && typeof cfg.spec_dict === "object" && !Array.isArray(cfg.spec_dict)
        ? (cfg.spec_dict as Record<string, unknown>)
        : null,
    spec_str: typeof cfg.spec_str === "string" ? cfg.spec_str : "",
    spec_str_type: String(cfg.spec_str_type || "json").toLowerCase() === "yaml" ? "yaml" : "json",
    auth_mode,
    bearer_token,
    api_key_header_name,
    api_key_value,
    headers: recordToKvList(cfg.headers),
    forward_app_headers: Boolean(cfg.forward_app_headers),
    tool_name_prefix: String(cfg.tool_name_prefix || ""),
    tool_filter: Array.isArray(cfg.tool_filter)
      ? cfg.tool_filter.map((v) => String(v)).filter(Boolean)
      : [],
  };
}

export function buildOpenApiConfig(
  values: OpenApiFormValues,
  baseConfig: Record<string, unknown> = {},
): Record<string, unknown> {
  const next: Record<string, unknown> = { ...baseConfig };

  for (const key of [
    "spec_dict",
    "spec_str",
    "spec_str_type",
    "headers",
    "forward_app_headers",
    "tool_name_prefix",
    "tool_filter",
  ]) {
    delete next[key];
  }

  if (values.spec_dict && typeof values.spec_dict === "object") {
    next.spec_dict = values.spec_dict;
  } else if (values.spec_str.trim()) {
    next.spec_str = values.spec_str;
    next.spec_str_type = values.spec_str_type;
  }

  if (values.auth_mode === "bearer" && values.bearer_token.trim()) {
    next.headers = { Authorization: `Bearer ${values.bearer_token.trim()}` };
  } else if (
    values.auth_mode === "api_key_header" &&
    values.api_key_header_name.trim() &&
    values.api_key_value.trim()
  ) {
    next.headers = { [values.api_key_header_name.trim()]: values.api_key_value.trim() };
  } else if (values.auth_mode === "custom_headers") {
    const rec = kvListToRecord(values.headers);
    if (Object.keys(rec).length > 0) next.headers = rec;
  }

  if (values.forward_app_headers) next.forward_app_headers = true;
  const prefix = (values.tool_name_prefix || "").trim();
  if (prefix) next.tool_name_prefix = prefix;
  if (values.tool_filter.length > 0) next.tool_filter = [...values.tool_filter];

  return next;
}

export function buildSingleEndpointOpenApiSpec(
  input: SingleEndpointInput,
): Record<string, unknown> {
  const rawServer = (input.serverUrl || "").trim().replace(/\/+$/, "");
  const rawPath = (input.path || "/").trim();
  const normalizedPath = rawPath.startsWith("/") ? rawPath : `/${rawPath}`;
  const method = input.method.toLowerCase();
  const opId =
    (input.operationId || "").trim() ||
    `${method}_${normalizedPath.replace(/[^a-zA-Z0-9]+/g, "_").replace(/^_+|_+$/g, "") || "endpoint"}`;

  const parameters: Array<Record<string, unknown>> = [];
  const bodyProps: Record<string, unknown> = {};
  const bodyRequired: string[] = [];

  for (const p of input.params || []) {
    const pname = (p.name || "").trim();
    if (!pname) continue;
    const schema = { type: p.type || "string" };
    if (p.location === "body") {
      bodyProps[pname] = {
        ...schema,
        ...(p.description?.trim() ? { description: p.description.trim() } : {}),
      };
      if (p.required) bodyRequired.push(pname);
    } else {
      parameters.push({
        name: pname,
        in: p.location === "path" ? "path" : "query",
        required: p.location === "path" ? true : Boolean(p.required),
        schema,
        ...(p.description?.trim() ? { description: p.description.trim() } : {}),
      });
    }
  }

  const operation: Record<string, unknown> = {
    operationId: opId,
    summary: (input.summary || "").trim() || opId,
    responses: {
      "200": { description: "OK" },
    },
  };
  if (parameters.length > 0) {
    operation.parameters = parameters;
  }
  if (Object.keys(bodyProps).length > 0 && ["post", "put", "patch"].includes(method)) {
    const bodySchema: Record<string, unknown> = {
      type: "object",
      properties: bodyProps,
    };
    if (bodyRequired.length > 0) bodySchema.required = bodyRequired;
    operation.requestBody = {
      required: bodyRequired.length > 0,
      content: {
        "application/json": {
          schema: bodySchema,
        },
      },
    };
  }

  return {
    openapi: "3.0.3",
    info: {
      title: (input.summary || "").trim() || opId,
      version: "1.0.0",
    },
    servers: rawServer ? [{ url: rawServer }] : [],
    paths: {
      [normalizedPath]: {
        [method]: operation,
      },
    },
  };
}

/* ==================== Skill Helpers ==================== */

export interface SkillResourceMap {
  references: KeyValueRow[];
  assets: KeyValueRow[];
  scripts: KeyValueRow[];
}

export interface SkillFormValues {
  name: string;
  description: string;
  license: string;
  compatibility: string;
  instructions: string;
  markdown: string;
  resources: SkillResourceMap;
}

export function composeSkillMarkdown(input: {
  name: string;
  description: string;
  instructions: string;
  license?: string;
  compatibility?: string;
}): string {
  const safeName = slugifyToolName(input.name) || "custom-skill";
  const yamlQuote = (v: string) => JSON.stringify(v.replace(/\r?\n/g, " ").trim());
  const lines = [
    "---",
    `name: ${safeName}`,
    `description: ${yamlQuote(input.description || `Specialized skill ${safeName}`)}`,
  ];
  if (input.license?.trim()) {
    lines.push(`license: ${yamlQuote(input.license)}`);
  }
  if (input.compatibility?.trim()) {
    lines.push(`compatibility: ${yamlQuote(input.compatibility)}`);
  }
  lines.push("---", "", (input.instructions || "").trim());
  return lines.join("\n").trimEnd() + "\n";
}

function parseFrontmatterQuick(markdown: string): {
  name: string;
  description: string;
  license: string;
  compatibility: string;
  instructions: string;
} {
  const match = markdown.match(/^---[ \t]*\r?\n([\s\S]*?)^---[ \t]*\r?\n?([\s\S]*)$/m);
  if (!match) {
    return { name: "", description: "", license: "", compatibility: "", instructions: markdown.trim() };
  }
  const fmText = match[1];
  const body = match[2].trim();
  const readKey = (key: string): string => {
    const m = fmText.match(new RegExp(`^${key}\\s*:\\s*(.+)$`, "m"));
    if (!m) return "";
    const raw = m[1].trim();
    if ((raw.startsWith('"') && raw.endsWith('"')) || (raw.startsWith("'") && raw.endsWith("'"))) {
      return raw.slice(1, -1);
    }
    return raw;
  };
  return {
    name: readKey("name"),
    description: readKey("description"),
    license: readKey("license"),
    compatibility: readKey("compatibility"),
    instructions: body,
  };
}

export function extractSkillFormValues(
  config: Record<string, unknown> | null | undefined,
): SkillFormValues {
  const cfg = config || {};
  const rawMd = String(cfg.markdown || cfg.skill_markdown || "");
  const parsed = rawMd ? parseFrontmatterQuick(rawMd) : null;
  const rawResources =
    cfg.resources && typeof cfg.resources === "object" && !Array.isArray(cfg.resources)
      ? (cfg.resources as Record<string, unknown>)
      : {};
  return {
    name: String(cfg.name || parsed?.name || ""),
    description: String(cfg.description || parsed?.description || ""),
    license: String(cfg.license || parsed?.license || ""),
    compatibility: String(cfg.compatibility || parsed?.compatibility || ""),
    instructions: String(cfg.instructions || parsed?.instructions || ""),
    markdown: rawMd,
    resources: {
      references: recordToKvList(rawResources.references),
      assets: recordToKvList(rawResources.assets),
      scripts: recordToKvList(rawResources.scripts),
    },
  };
}

export function buildBuiltinSkillRefConfig(
  builtinName: string,
  baseConfig: Record<string, unknown> = {},
): Record<string, unknown> {
  const next: Record<string, unknown> = { ...baseConfig };
  for (const key of [
    "source",
    "markdown",
    "skill_markdown",
    "name",
    "description",
    "license",
    "compatibility",
    "instructions",
    "resources",
    "builtin_name",
  ]) {
    delete next[key];
  }
  next.source = "builtin_skill";
  next.builtin_name = builtinName.trim();
  return next;
}

export function buildSkillConfig(
  mode: "markdown" | "guided",
  values: SkillFormValues,
  baseConfig: Record<string, unknown> = {},
): Record<string, unknown> {
  const next: Record<string, unknown> = { ...baseConfig };
  for (const key of [
    "source",
    "markdown",
    "skill_markdown",
    "name",
    "description",
    "license",
    "compatibility",
    "instructions",
    "resources",
  ]) {
    delete next[key];
  }

  const md =
    mode === "markdown"
      ? values.markdown
      : composeSkillMarkdown({
          name: values.name,
          description: values.description,
          instructions: values.instructions,
          license: values.license,
          compatibility: values.compatibility,
        });

  next.source = "markdown";
  next.markdown = md;

  const references = kvListToRecord(values.resources?.references);
  const assets = kvListToRecord(values.resources?.assets);
  const scripts = kvListToRecord(values.resources?.scripts);
  const resources: Record<string, Record<string, string>> = {};
  if (Object.keys(references).length > 0) resources.references = references;
  if (Object.keys(assets).length > 0) resources.assets = assets;
  if (Object.keys(scripts).length > 0) resources.scripts = scripts;
  if (Object.keys(resources).length > 0) {
    next.resources = resources;
  }

  return next;
}

/* ==================== Table Summary ==================== */

export function summarizeToolRecord(record: Pick<ToolRecord, "kind" | "slug" | "config">): string {
  const cfg = record.config || {};
  if (record.kind === "mcp_server") {
    const url = String(cfg.url || cfg.command || "").trim() || "未配置地址";
    const filterCount = Array.isArray(cfg.tool_filter) ? cfg.tool_filter.length : 0;
    const parts = [url];
    if (filterCount > 0) parts.push(`已限定 ${filterCount} 个工具`);
    if (cfg.inject_credential_bearer && cfg.credential_key) {
      parts.push(`OAuth: ${String(cfg.credential_key)}`);
    }
    return parts.join(" · ");
  }

  if (record.kind === "openapi") {
    const spec =
      cfg.spec_dict && typeof cfg.spec_dict === "object" && !Array.isArray(cfg.spec_dict)
        ? (cfg.spec_dict as Record<string, unknown>)
        : null;
    if (spec) {
      const servers = Array.isArray(spec.servers) ? spec.servers : [];
      const firstServer =
        servers[0] && typeof servers[0] === "object"
          ? String((servers[0] as Record<string, unknown>).url || "")
          : "";
      const pathsObj =
        spec.paths && typeof spec.paths === "object" && !Array.isArray(spec.paths)
          ? (spec.paths as Record<string, unknown>)
          : {};
      const pathCount = Object.keys(pathsObj).length;
      const parts: string[] = [];
      if (firstServer) parts.push(firstServer);
      parts.push(`${pathCount} 个路径`);
      const filterCount = Array.isArray(cfg.tool_filter) ? cfg.tool_filter.length : 0;
      if (filterCount > 0) parts.push(`筛选 ${filterCount} 个`);
      return parts.join(" · ");
    }
    if (typeof cfg.spec_str === "string" && cfg.spec_str.trim()) {
      return `${String(cfg.spec_str_type || "json").toUpperCase()} 内联规格`;
    }
    return "未配置 OpenAPI 规格";
  }

  if (record.kind === "skill") {
    if (String(cfg.source || "").toLowerCase() === "builtin_skill" && cfg.builtin_name) {
      return `平台内置: ${String(cfg.builtin_name)}（跟随平台更新）`;
    }
    const res =
      cfg.resources && typeof cfg.resources === "object" && !Array.isArray(cfg.resources)
        ? (cfg.resources as Record<string, unknown>)
        : {};
    const countOf = (obj: unknown) =>
      obj && typeof obj === "object" && !Array.isArray(obj) ? Object.keys(obj).length : 0;
    const refs = countOf(res.references);
    const assets = countOf(res.assets);
    const scripts = countOf(res.scripts);
    const parts: string[] = [cfg.markdown || cfg.skill_markdown ? "SKILL.md" : "内联 Skill"];
    if (refs > 0) parts.push(`${refs} 参考文档`);
    if (assets > 0) parts.push(`${assets} 资源`);
    if (scripts > 0) parts.push(`${scripts} 脚本`);
    return parts.join(" · ");
  }

  if (record.kind === "builtin") {
    return `工具名: ${String(cfg.tool_name || record.slug)}`;
  }

  return "-";
}
