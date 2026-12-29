import assert from "node:assert/strict";
import test from "node:test";
import {
  buildBuiltinSkillRefConfig,
  buildMcpConfig,
  buildOpenApiConfig,
  buildSingleEndpointOpenApiSpec,
  buildSkillConfig,
  composeSkillMarkdown,
  extractMcpFormValues,
  extractOpenApiFormValues,
  extractSkillFormValues,
  resolveMcpDiscoverHeaders,
  slugifyToolName,
  summarizeToolRecord,
} from "../src/lib/toolConfigHelpers.ts";
import {
  extractVisualConfigFromJson,
  mergeVisualConfigIntoJson,
} from "../src/lib/agentConfigHelpers.ts";

test("slugifyToolName normalizes names into ADK kebab-case", () => {
  assert.equal(slugifyToolName("Weather MCP Server!"), "weather-mcp-server");
  assert.equal(slugifyToolName("  Invoice_Review  v2  "), "invoice-review-v2");
  assert.equal(slugifyToolName("中文名称"), "");
  assert.equal(slugifyToolName("a".repeat(90)).length, 64);
});

test("MCP config round-trips none, bearer, headers, and oauth modes cleanly", () => {
  const oauthCfg = buildMcpConfig({
    url: "https://mcp.example.com/mcp",
    transport: "streamable_http",
    auth_mode: "oauth",
    bearer_token: "",
    headers: [{ key: "X-Ignored", value: "1" }],
    credential_key: "github_oauth",
    credential_header_name: "Authorization",
    credential_header_prefix: "Bearer ",
    forward_app_headers: true,
    tool_filter: ["search_issues", "get_pr"],
    tool_name_prefix: "gh",
    require_confirmation: true,
    use_mcp_resources: true,
    timeout: 15,
  });
  assert.equal(oauthCfg.url, "https://mcp.example.com/mcp");
  assert.equal(oauthCfg.headers, undefined);
  assert.equal(oauthCfg.inject_credential_bearer, true);
  assert.equal(oauthCfg.credential_key, "github_oauth");
  assert.deepEqual(oauthCfg.tool_filter, ["search_issues", "get_pr"]);

  const extracted = extractMcpFormValues(oauthCfg);
  assert.equal(extracted.auth_mode, "oauth");
  assert.equal(extracted.bearer_token, "");
  assert.equal(extracted.transport, "streamable_http");
  assert.equal(extracted.forward_app_headers, true);
  assert.equal(extracted.require_confirmation, true);

  // Bearer mode with raw token and with pasted "Bearer " prefix
  const bearerFromRaw = buildMcpConfig(
    { ...extracted, auth_mode: "bearer", bearer_token: "  vie-prod-abc  " },
    oauthCfg,
  );
  assert.equal(bearerFromRaw.inject_credential_bearer, undefined);
  assert.equal(bearerFromRaw.credential_key, undefined);
  assert.deepEqual(bearerFromRaw.headers, { Authorization: "Bearer vie-prod-abc" });

  const bearerFromPrefixed = buildMcpConfig(
    { ...extracted, auth_mode: "bearer", bearer_token: "Bearer vie-prod-abc" },
    oauthCfg,
  );
  assert.deepEqual(bearerFromPrefixed.headers, { Authorization: "Bearer vie-prod-abc" });

  // Single Authorization: Bearer header extracts back as bearer mode
  const extractedBearer = extractMcpFormValues(bearerFromRaw);
  assert.equal(extractedBearer.auth_mode, "bearer");
  assert.equal(extractedBearer.bearer_token, "vie-prod-abc");

  // Non-Bearer single header or multiple headers stay in headers mode
  const extractedApiKey = extractMcpFormValues({
    url: "https://mcp.example.com/mcp",
    headers: { "X-API-Key": "k-123" },
  });
  assert.equal(extractedApiKey.auth_mode, "headers");
  assert.equal(extractedApiKey.bearer_token, "");

  const extractedMulti = extractMcpFormValues({
    url: "https://mcp.example.com/mcp",
    headers: { Authorization: "Bearer vie-prod-abc", "X-Custom": "1" },
  });
  assert.equal(extractedMulti.auth_mode, "headers");
  assert.equal(extractedMulti.bearer_token, "");

  const headerCfg = buildMcpConfig(
    {
      ...extractedBearer,
      auth_mode: "headers",
      headers: [{ key: "Authorization", value: "Bearer secret" }],
    },
    oauthCfg,
  );
  assert.equal(headerCfg.inject_credential_bearer, undefined);
  assert.equal(headerCfg.credential_key, undefined);
  assert.deepEqual(headerCfg.headers, { Authorization: "Bearer secret" });

  const noneCfg = buildMcpConfig(
    { ...extractMcpFormValues(headerCfg), auth_mode: "none" },
    headerCfg,
  );
  assert.equal(noneCfg.headers, undefined);
});

test("resolveMcpDiscoverHeaders handles none, bearer, headers, and oauth test tokens", () => {
  const base = {
    url: "https://mcp.example.com/mcp",
    transport: "auto" as const,
    auth_mode: "none" as const,
    bearer_token: "",
    headers: [],
    credential_key: "github_oauth",
    credential_header_name: "Authorization",
    credential_header_prefix: "Bearer ",
    forward_app_headers: false,
    tool_filter: [],
    tool_name_prefix: "",
    require_confirmation: false,
    use_mcp_resources: false,
    timeout: 10,
  };

  assert.equal(resolveMcpDiscoverHeaders(base), undefined);
  assert.equal(resolveMcpDiscoverHeaders({ ...base, auth_mode: "bearer", bearer_token: "   " }), undefined);
  assert.deepEqual(
    resolveMcpDiscoverHeaders({ ...base, auth_mode: "bearer", bearer_token: "tok-123" }),
    { Authorization: "Bearer tok-123" },
  );
  assert.deepEqual(
    resolveMcpDiscoverHeaders({ ...base, auth_mode: "bearer", bearer_token: "bearer tok-123" }),
    { Authorization: "Bearer tok-123" },
  );

  assert.equal(resolveMcpDiscoverHeaders({ ...base, auth_mode: "headers", headers: [] }), undefined);
  assert.deepEqual(
    resolveMcpDiscoverHeaders({
      ...base,
      auth_mode: "headers",
      headers: [{ key: " X-API-Key ", value: "k-1" }, { key: "", value: "ignored" }],
    }),
    { "X-API-Key": "k-1" },
  );

  assert.equal(resolveMcpDiscoverHeaders({ ...base, auth_mode: "oauth" }), undefined);
  assert.deepEqual(
    resolveMcpDiscoverHeaders({ ...base, auth_mode: "oauth" }, "tmp-tok"),
    { Authorization: "Bearer tmp-tok" },
  );
  assert.deepEqual(
    resolveMcpDiscoverHeaders({ ...base, auth_mode: "oauth" }, "Bearer tmp-tok"),
    { Authorization: "Bearer tmp-tok" },
  );
  assert.deepEqual(
    resolveMcpDiscoverHeaders(
      {
        ...base,
        auth_mode: "oauth",
        credential_header_name: "X-Custom-Auth",
        credential_header_prefix: "Token ",
      },
      "Token abc",
    ),
    { "X-Custom-Auth": "Token abc" },
  );
});

test("buildSingleEndpointOpenApiSpec creates valid GET and POST OpenAPI 3.0.3 specs", () => {
  const getSpec = buildSingleEndpointOpenApiSpec({
    serverUrl: "https://api.example.com/",
    method: "GET",
    path: "orders/{id}",
    operationId: "get_order",
    summary: "查询订单",
    params: [
      { name: "id", location: "path", type: "string", required: false, description: "订单号" },
      { name: "verbose", location: "query", type: "boolean", required: false, description: "详情" },
    ],
  });
  assert.equal(getSpec.openapi, "3.0.3");
  assert.deepEqual(getSpec.servers, [{ url: "https://api.example.com" }]);
  const getOp = (getSpec.paths as Record<string, Record<string, Record<string, unknown>>>)["/orders/{id}"].get;
  const params = getOp.parameters as Array<Record<string, unknown>>;
  assert.equal(params.length, 2);
  assert.equal(params[0].required, true); // path params are always required
  assert.equal(params[1].in, "query");
  assert.equal(getOp.requestBody, undefined);

  const postSpec = buildSingleEndpointOpenApiSpec({
    serverUrl: "https://api.example.com",
    method: "POST",
    path: "/tickets",
    operationId: "create_ticket",
    summary: "创建工单",
    params: [
      { name: "title", location: "body", type: "string", required: true, description: "标题" },
      { name: "priority", location: "body", type: "integer", required: false, description: "优先级" },
    ],
  });
  const postOp = (postSpec.paths as Record<string, Record<string, Record<string, unknown>>>)["/tickets"].post;
  const reqBody = postOp.requestBody as { required: boolean; content: Record<string, { schema: { required: string[]; properties: Record<string, unknown> } }> };
  assert.equal(reqBody.required, true);
  assert.deepEqual(reqBody.content["application/json"].schema.required, ["title"]);
  assert.ok("priority" in reqBody.content["application/json"].schema.properties);
});

test("OpenAPI auth config round-trips bearer, api_key_header, and custom_headers", () => {
  const bearerCfg = buildOpenApiConfig({
    spec_dict: { openapi: "3.0.3", servers: [{ url: "https://api.example.com" }], paths: { "/ping": {} } },
    spec_str: "",
    spec_str_type: "json",
    auth_mode: "bearer",
    bearer_token: "tok-123",
    api_key_header_name: "X-API-Key",
    api_key_value: "",
    headers: [],
    forward_app_headers: true,
    tool_name_prefix: "crm",
    tool_filter: ["ping"],
  });
  assert.deepEqual(bearerCfg.headers, { Authorization: "Bearer tok-123" });
  const parsedBearer = extractOpenApiFormValues(bearerCfg);
  assert.equal(parsedBearer.auth_mode, "bearer");
  assert.equal(parsedBearer.bearer_token, "tok-123");

  const apiKeyCfg = buildOpenApiConfig(
    { ...parsedBearer, auth_mode: "api_key_header", api_key_header_name: "X-API-Key", api_key_value: "k-456" },
    bearerCfg,
  );
  assert.deepEqual(apiKeyCfg.headers, { "X-API-Key": "k-456" });
  assert.equal(extractOpenApiFormValues(apiKeyCfg).auth_mode, "api_key_header");
});

test("Skill markdown composer and round-trip preserve L3 resources", () => {
  const md = composeSkillMarkdown({
    name: "Invoice Review",
    description: "审核供应商发票",
    instructions: "1. 核对金额\n2. 核对税号",
    license: "MIT",
  });
  assert.ok(md.includes("name: invoice-review"));
  assert.ok(md.includes('description: "审核供应商发票"'));
  assert.ok(md.includes("1. 核对金额"));

  const cfg = buildSkillConfig("guided", {
    name: "Invoice Review",
    description: "审核供应商发票",
    license: "MIT",
    compatibility: "",
    instructions: "1. 核对金额",
    markdown: "",
    resources: {
      references: [{ key: "rules.md", value: "# Rules" }],
      assets: [],
      scripts: [{ key: "check.py", value: "print('ok')" }],
    },
  });
  assert.equal(cfg.source, "markdown");
  const back = extractSkillFormValues(cfg);
  assert.equal(back.name, "invoice-review");
  assert.equal(back.description, "审核供应商发票");
  assert.equal(back.resources.references.length, 1);
  assert.equal(back.resources.scripts.length, 1);
  assert.equal(back.resources.assets.length, 0);
});

test("summarizeToolRecord produces concise summaries for all four tool kinds", () => {
  assert.equal(
    summarizeToolRecord({
      kind: "mcp_server",
      slug: "gh",
      config: { url: "https://mcp.example.com/mcp", tool_filter: ["a", "b"] },
    }),
    "https://mcp.example.com/mcp · 已限定 2 个工具",
  );
  assert.equal(
    summarizeToolRecord({
      kind: "openapi",
      slug: "crm",
      config: {
        spec_dict: {
          servers: [{ url: "https://api.example.com" }],
          paths: { "/a": {}, "/b": {} },
        },
      },
    }),
    "https://api.example.com · 2 个路径",
  );
  assert.equal(
    summarizeToolRecord({
      kind: "skill",
      slug: "inv",
      config: {
        markdown: "---\nname: inv\n---\nbody",
        resources: { references: { "a.md": "1", "b.md": "2" }, scripts: { "run.py": "x" } },
      },
    }),
    "SKILL.md · 2 参考文档 · 1 脚本",
  );
  assert.equal(
    summarizeToolRecord({
      kind: "builtin",
      slug: "calc",
      config: { tool_name: "calculate_math" },
    }),
    "工具名: calculate_math",
  );
  const refCfg = buildBuiltinSkillRefConfig("imagegen", {
    source: "markdown",
    markdown: "old",
    extra_flag: true,
  });
  assert.deepEqual(refCfg, {
    extra_flag: true,
    source: "builtin_skill",
    builtin_name: "imagegen",
  });
  assert.equal(
    summarizeToolRecord({
      kind: "skill",
      slug: "img",
      config: refCfg,
    }),
    "平台内置: imagegen（跟随平台更新）",
  );
});

test("agentConfigHelpers round-trips app_postgres skill_registry without clobbering gcp", () => {
  const enabledJson = mergeVisualConfigIntoJson("{}", {
    app_skill_registry_enabled: true,
    app_skill_registry_include_builtin: true,
  });
  assert.deepEqual(JSON.parse(enabledJson), {
    skill_registry: {
      type: "app_postgres",
      include_builtin_skills: true,
    },
  });
  const parsed = extractVisualConfigFromJson(enabledJson);
  assert.equal(parsed.app_skill_registry_enabled, true);
  assert.equal(parsed.app_skill_registry_include_builtin, true);

  const disabledJson = mergeVisualConfigIntoJson(enabledJson, {
    app_skill_registry_enabled: false,
    app_skill_registry_include_builtin: false,
  });
  assert.deepEqual(JSON.parse(disabledJson), {});

  const gcpJson = JSON.stringify({
    skill_registry: { type: "gcp", project_id: "p1", location: "us-central1" },
  });
  assert.equal(extractVisualConfigFromJson(gcpJson).app_skill_registry_enabled, false);
  const afterToggleOff = mergeVisualConfigIntoJson(gcpJson, {
    app_skill_registry_enabled: false,
  });
  assert.deepEqual(JSON.parse(afterToggleOff), {
    skill_registry: { type: "gcp", project_id: "p1", location: "us-central1" },
  });
});
