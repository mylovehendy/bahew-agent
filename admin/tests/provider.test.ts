import assert from "node:assert/strict";
import test from "node:test";
import {
  BUILTIN_TOOL_GROUPS,
  BUILTIN_TOOL_NAMES,
  appendPluginPresetToJson,
  extractVisualConfigFromJson,
  mergeVisualConfigIntoJson,
} from "../src/lib/agentConfigHelpers.ts";
import {
  filterResourcesForSession,
  hasPlatformAdminAccess,
  isPlatformSuperadmin,
} from "../src/lib/adminAccess.ts";
import { apiRequest, ApiClientError, parseApiError } from "../src/lib/apiClient.ts";
import { authStore } from "../src/lib/authStore.ts";
import {
  computePlanCreditBreakdown,
  resolvePaymentReadiness,
  resolvePlanActionState,
} from "../src/lib/billingHelpers.ts";
import { serializeToCsv, serializeToJson } from "../src/lib/exportData.ts";
import { getCustomData, getCustomList } from "../src/lib/refineHelpers.ts";
import { themeStore } from "../src/lib/themeStore.ts";
import {
  clearImpersonationCache,
  requestAsEndUser,
} from "../src/lib/userImpersonation.ts";
import { authProvider } from "../src/providers/authProvider.ts";
import {
  applyClientFilters,
  applyClientPagination,
  applyClientSorters,
  inferPlaneForUrl,
  saasAgentDataProvider,
} from "../src/providers/dataProvider.ts";

test("parseApiError extracts structured domain error and FastAPI detail", () => {
  const err1 = parseApiError(429, JSON.stringify({ error: { code: "QUOTA_EXCEEDED", message: "TPM limit" } }));
  assert.equal(err1.statusCode, 429);
  assert.equal(err1.code, "QUOTA_EXCEEDED");
  assert.equal(err1.message, "TPM limit");

  const err2 = parseApiError(401, JSON.stringify({ detail: "Invalid token" }));
  assert.equal(err2.statusCode, 401);
  assert.equal(err2.message, "Invalid token");

  const err3 = parseApiError(422, JSON.stringify({ detail: [{ loc: ["body", "slug"], msg: "field required" }] }));
  assert.equal(err3.message, "body.slug: field required");
});

test("client filter, sorter, and pagination helpers work deterministically", () => {
  const rows = [
    { id: "1", name: "Beta", status: "active" },
    { id: "2", name: "Alpha", status: "disabled" },
    { id: "3", name: "Gamma", status: "active" },
  ];

  const filtered = applyClientFilters(rows, [{ field: "status", operator: "eq", value: "active" }]);
  assert.deepEqual(
    filtered.map((r) => r.id),
    ["1", "3"],
  );

  const sorted = applyClientSorters(filtered, [{ field: "name", order: "desc" }]);
  assert.deepEqual(
    sorted.map((r) => r.name),
    ["Gamma", "Beta"],
  );

  const page2 = applyClientPagination(rows, { currentPage: 2, pageSize: 2, mode: "server" });
  assert.deepEqual(
    page2.map((r) => r.id),
    ["3"],
  );
});

test("inferPlaneForUrl routes platform, app, and platform_admin paths accurately", () => {
  assert.equal(inferPlaneForUrl("/v1/platform/dashboard/overview"), "platform");
  assert.equal(inferPlaneForUrl("/v1/apps"), "platform");
  assert.equal(inferPlaneForUrl("/v1/apps/123/agents"), "platform");
  assert.equal(inferPlaneForUrl("/v1/apps/users"), "app");
  assert.equal(inferPlaneForUrl("/v1/apps/api-keys"), "app");
  assert.equal(inferPlaneForUrl("/v1/apps/media/models"), "app");
  assert.equal(inferPlaneForUrl("/v1/apps/media/gateways/sync-openai-models"), "app");
  assert.equal(inferPlaneForUrl("/v1/agents"), "app");
  assert.equal(inferPlaneForUrl("/v1/platform/media/models"), "platform_admin");
  assert.equal(inferPlaneForUrl("/v1/platform/admin/users"), "platform_admin");
  assert.equal(inferPlaneForUrl("/v1/platform/admin/gateways"), "platform_admin");
  assert.equal(inferPlaneForUrl("/v1/platform/admin/gateways/probe"), "platform_admin");
  assert.equal(inferPlaneForUrl("/v1/platform/plans"), "platform_admin");
  assert.equal(inferPlaneForUrl("/v1/billing/plans"), "none");
  assert.equal(inferPlaneForUrl("/v1/billing/payment-providers"), "none");
});

test("saasAgentDataProvider normalizes App creation response and credential delete path", async () => {
  const originalFetch = globalThis.fetch;
  const calls: Array<{ url: string; method: string; headers: Record<string, string> }> = [];

  authStore.setPlatformSession({
    accessToken: "plat-jwt-123",
    refreshToken: "plat-rt-123",
    user: {
      id: "u1",
      email: "dev@example.com",
      display_name: "Dev",
      status: "active",
      email_verified: true,
      created_at: "2026-12-01T00:00:00Z",
      updated_at: "2026-12-01T00:00:00Z",
    },
  });
  authStore.setActiveApp({
    id: "app-1",
    slug: "demo",
    name: "Demo",
    appToken: "app-jwt-123",
  });

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method || "GET";
    const headers = (init?.headers || {}) as Record<string, string>;
    calls.push({ url, method, headers });

    if (url.endsWith("/v1/apps") && method === "POST") {
      return new Response(
        JSON.stringify({
          app_id: "app-new-99",
          app_slug: "new-app",
          app_name: "New App",
          default_user_id: "u-svc",
          access_token: "tok",
          api_key: "sk-app-secret",
          api_key_prefix: "sk-app-sec",
        }),
        { status: 201, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(null, { status: 204 });
  }) as typeof fetch;

  try {
    const created = await saasAgentDataProvider.create({
      resource: "apps",
      variables: { slug: "new-app", name: "New App" },
    });
    assert.equal(created.data.id, "app-new-99");
    assert.equal(calls[0].headers["Authorization"], "Bearer plat-jwt-123");

    await saasAgentDataProvider.deleteOne({
      resource: "credentials",
      id: "cred-uuid",
      meta: { provider: "openai_native" },
    });
    assert.ok(calls[1].url.endsWith("/v1/credentials/openai_native"));
    assert.equal(calls[1].method, "DELETE");
    assert.equal(calls[1].headers["Authorization"], "Bearer app-jwt-123");
  } finally {
    globalThis.fetch = originalFetch;
    authStore.clearSession();
  }
});

test("getCustomData and getCustomList ignore Refine v5 EMPTY_OBJECT while loading", () => {
  const emptyObj = Object.freeze({}) as Record<string, unknown>;
  const loadingHook = {
    query: { data: undefined },
    result: { data: emptyObj },
  };
  assert.equal(getCustomData(loadingHook), undefined);
  assert.deepEqual(getCustomList(loadingHook as unknown as { query?: { data?: { data?: unknown[] } }; result?: { data?: unknown[] } }), []);

  const loadedHook = {
    query: { data: { data: { usage: { total_tokens: 42 } } } },
    result: { data: { usage: { total_tokens: 42 } } },
  };
  assert.equal(getCustomData(loadedHook)?.usage.total_tokens, 42);

  const listHook = {
    query: { data: { data: [{ id: "r1" }] } },
    result: { data: [{ id: "r1" }] },
  };
  assert.deepEqual(getCustomList(listHook), [{ id: "r1" }]);
});

test("superadmin platform session authorizes platform_admin requests without X-Platform-Admin-Key", async () => {
  const originalFetch = globalThis.fetch;
  const calls: Array<{ url: string; headers: Record<string, string> }> = [];

  authStore.setPlatformSession({
    accessToken: "super-jwt-999",
    refreshToken: "super-rt-999",
    user: {
      id: "sa-1",
      email: "admin@saasagent.local",
      display_name: "Super Admin",
      role: "superadmin",
      status: "active",
      email_verified: true,
      created_at: "2026-12-04T00:00:00Z",
      updated_at: "2026-12-04T00:00:00Z",
    },
  });

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    calls.push({
      url: String(input),
      headers: (init?.headers || {}) as Record<string, string>,
    });
    return new Response(JSON.stringify([]), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  }) as typeof fetch;

  try {
    await saasAgentDataProvider.getList({ resource: "platform-users" });
    assert.ok(calls[0].url.endsWith("/v1/platform/admin/users"));
    assert.equal(calls[0].headers["Authorization"], "Bearer super-jwt-999");
  } finally {
    globalThis.fetch = originalFetch;
    authStore.clearSession();
  }
});

test("saasAgentDataProvider routes routines CRUD requests properly", async () => {
  const originalFetch = globalThis.fetch;
  const calls: Array<{ url: string; method: string }> = [];

  authStore.setActiveApp({
    id: "app-r1",
    slug: "routine-app",
    name: "Routine App",
    appToken: "app-jwt-routine",
  });

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method || "GET";
    calls.push({ url, method });
    if (method === "DELETE") return new Response(null, { status: 204 });
    if (method === "GET") {
      return new Response(JSON.stringify([]), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({ id: "rt-1", name: "Daily" }), {
      status: method === "POST" ? 201 : 200,
      headers: { "Content-Type": "application/json" },
    });
  }) as typeof fetch;

  try {
    await saasAgentDataProvider.getList({
      resource: "routines",
      filters: [{ field: "status", operator: "eq", value: "active" }],
    });
    assert.ok(calls[0].url.includes("/v1/routines?"));
    assert.ok(calls[0].url.includes("status=active"));
    assert.equal(calls[0].method, "GET");

    await saasAgentDataProvider.create({
      resource: "routines",
      variables: { name: "Daily", prompt: "hi", cron_expression: "0 9 * * *" },
    });
    assert.ok(calls[1].url.endsWith("/v1/routines"));
    assert.equal(calls[1].method, "POST");

    await saasAgentDataProvider.update({
      resource: "routines",
      id: "rt-1",
      variables: { status: "paused" },
    });
    assert.ok(calls[2].url.endsWith("/v1/routines/rt-1"));
    assert.equal(calls[2].method, "PATCH");

    await saasAgentDataProvider.deleteOne({ resource: "routines", id: "rt-1" });
    assert.ok(calls[3].url.endsWith("/v1/routines/rt-1"));
    assert.equal(calls[3].method, "DELETE");
  } finally {
    globalThis.fetch = originalFetch;
    authStore.clearSession();
  }
});

test("serializeToCsv adds UTF-8 BOM and escapes commas, quotes, and newlines", () => {
  const rows = [
    { name: 'Alice, "A"', note: "line1\nline2", count: 3 },
    { name: "中文测试", note: null, count: 0 },
  ];
  const csv = serializeToCsv(rows, [
    { header: "名称", value: (r) => r.name },
    { header: "备注", value: (r) => r.note },
    { header: "次数", value: (r) => r.count },
  ]);
  assert.ok(csv.startsWith("\uFEFF名称,备注,次数\r\n"));
  assert.ok(csv.includes('"Alice, ""A""","line1\nline2",3'));
  assert.ok(csv.includes("中文测试,,0"));

  const jsonText = serializeToJson([{ a: 1 }]);
  assert.deepEqual(JSON.parse(jsonText), [{ a: 1 }]);
});

test("themeStore toggles between light and dark and notifies subscribers", () => {
  const seen: string[] = [];
  const unsub = themeStore.subscribe((mode) => seen.push(mode));
  try {
    themeStore.setMode("light");
    const next1 = themeStore.toggle();
    const next2 = themeStore.toggle();
    assert.equal(next1, "dark");
    assert.equal(next2, "light");
    assert.deepEqual(seen.slice(-2), ["dark", "light"]);
  } finally {
    unsub();
  }
});

test("agentConfigHelpers syncs registered_tool_slugs and preserves unknown keys", () => {
  const initial = JSON.stringify({
    workflow: { nodes: [{ name: "a" }] },
    sub_agents: [{ name: "helper" }],
    knowledge_base_ids: ["kb-1"],
    registered_tool_slugs: ["weather-mcp"],
    capabilities: { reasoning: { supported: true, encrypted: false } },
    a2ui: { enabled: true, catalog: "universal" },
  });

  const extracted = extractVisualConfigFromJson(initial);
  assert.deepEqual(extracted.knowledge_base_ids, ["kb-1"]);
  assert.deepEqual(extracted.registered_tool_slugs, ["weather-mcp"]);
  assert.equal(extracted.reasoning_supported, true);
  assert.equal(extracted.a2ui_enabled, true);
  assert.equal(extracted.enable_agui_frontend_tools, true);

  const merged = mergeVisualConfigIntoJson(initial, {
    registered_tool_slugs: ["weather-mcp", "search-api"],
    artifacts_enabled: true,
    fallback_models: ["openai/gpt-4o-mini"],
    reasoning_supported: false,
  });
  const parsed = JSON.parse(merged) as Record<string, unknown>;
  assert.deepEqual(parsed.workflow, { nodes: [{ name: "a" }] });
  assert.deepEqual(parsed.sub_agents, [{ name: "helper" }]);
  assert.deepEqual(parsed.registered_tool_slugs, ["weather-mcp", "search-api"]);
  assert.equal("registered_tool_ids" in parsed, false);
  assert.equal(parsed.artifacts_enabled, true);
  assert.deepEqual(parsed.fallback_models, ["openai/gpt-4o-mini"]);
  assert.deepEqual(
    (parsed.capabilities as { reasoning: { supported: boolean } }).reasoning,
    { supported: false, encrypted: false },
  );
  assert.deepEqual(parsed.a2ui, { enabled: true, catalog: "universal" });
});

test("requestAsEndUser caches minted JWT and attaches Authorization header", async () => {
  const originalFetch = globalThis.fetch;
  const calls: Array<{ url: string; headers: Record<string, string> }> = [];
  let tokenMintCount = 0;

  clearImpersonationCache();
  authStore.setActiveApp({
    id: "app-u1",
    slug: "imp-app",
    name: "Imp App",
    appToken: "app-mgmt-token",
  });

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const headers = (init?.headers || {}) as Record<string, string>;
    calls.push({ url, headers });
    if (url.endsWith("/v1/apps/users/user-42/token")) {
      tokenMintCount += 1;
      return new Response(JSON.stringify({ access_token: `user-jwt-${tokenMintCount}` }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify([]), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  }) as typeof fetch;

  try {
    await requestAsEndUser({
      appId: "app-u1",
      userId: "user-42",
      path: "/v1/conversations",
    });
    await requestAsEndUser({
      appId: "app-u1",
      userId: "user-42",
      path: "/v1/memories",
    });
    assert.equal(tokenMintCount, 1);
    assert.equal(calls[1].headers["Authorization"], "Bearer user-jwt-1");
    assert.equal(calls[2].headers["Authorization"], "Bearer user-jwt-1");
  } finally {
    clearImpersonationCache();
    globalThis.fetch = originalFetch;
    authStore.clearSession();
  }
});

test("BUILTIN_TOOL_GROUPS covers canonical backend builtin and native tools", () => {
  assert.ok(BUILTIN_TOOL_GROUPS.length >= 5);
  for (const required of [
    "web_search",
    "code_interpreter",
    "preload_memory",
    "load_memory",
    "google_search",
    "model_consult",
    "request_sensitive_action_approval",
  ]) {
    assert.ok(BUILTIN_TOOL_NAMES.includes(required), `Missing tool: ${required}`);
  }
});

test("agentConfigHelpers round-trips provider_tools, model_config, compaction, runtime behavior, and a2ui", () => {
  const initial = JSON.stringify({
    provider_tools: [
      { type: "web_search_preview", search_context_size: "low", user_location: { country: "CN" } },
      { type: "file_search", vector_store_ids: ["vs_1"] },
      { type: "remote_mcp", server_label: "docs", server_url: "https://mcp.example.com" },
    ],
    model_config: {
      reasoning_effort: "low",
      reasoning_summary: "concise",
      tool_turn_reasoning_effort: "none",
      max_tokens: 4096,
      service_tier: "auto",
      reasoning_budget_tokens: 512,
    },
    mode: "chat",
    include_contents: "default",
    code_executor: { type: "e2b", timeout_seconds: 30 },
    require_confirmation_tools: ["request_sensitive_action_approval"],
    allow_scoped_state_keys: ["user:locale"],
    a2ui: { enabled: true, mode: "hybrid", catalog: "universal" },
  });

  const extracted = extractVisualConfigFromJson(initial);
  assert.deepEqual(extracted.provider_tool_types, ["web_search"]);
  assert.equal(extracted.web_search_context_size, "low");
  assert.equal(extracted.reasoning_effort, "low");
  assert.equal(extracted.reasoning_summary, "concise");
  assert.equal(extracted.tool_turn_reasoning_effort, "none");
  assert.equal(extracted.max_tokens, 4096);
  assert.equal(extracted.service_tier, "auto");
  assert.equal(extracted.agent_mode, "chat");
  assert.equal(extracted.include_contents, "default");
  assert.equal(extracted.code_executor, ""); // custom e2b object is not overwritten as built_in
  assert.deepEqual(extracted.require_confirmation_tools, ["request_sensitive_action_approval"]);
  assert.deepEqual(extracted.allow_scoped_state_keys, ["user:locale"]);
  assert.equal(extracted.compaction_enabled, false);
  assert.equal(extracted.a2ui_mode, "hybrid");
  assert.equal(extracted.a2ui_catalog, "universal");

  const updated = mergeVisualConfigIntoJson(initial, {
    provider_tool_types: ["web_search", "code_interpreter"],
    web_search_context_size: "high",
    max_tokens: 8192,
    service_tier: "",
    code_executor: "", // must preserve custom e2b object
    compaction_enabled: true,
    pre_compaction_memory_flush: true,
    a2ui_mode: "tool",
    a2ui_catalog: "basic",
  });
  const parsed = JSON.parse(updated) as Record<string, unknown>;
  assert.deepEqual(parsed.provider_tools, [
    { type: "web_search", search_context_size: "high", user_location: { country: "CN" } },
    { type: "code_interpreter" },
    { type: "file_search", vector_store_ids: ["vs_1"] },
    { type: "remote_mcp", server_label: "docs", server_url: "https://mcp.example.com" },
  ]);
  assert.deepEqual(parsed.model_config, {
    reasoning_effort: "low",
    reasoning_summary: "concise",
    tool_turn_reasoning_effort: "none",
    max_tokens: 8192,
    reasoning_budget_tokens: 512,
  });
  assert.deepEqual(parsed.code_executor, { type: "e2b", timeout_seconds: 30 });
  assert.deepEqual(parsed.events_compaction, {
    enabled: true,
    compaction_interval: 16,
    overlap_size: 4,
    pre_compaction_memory_flush: true,
  });
  assert.deepEqual(parsed.a2ui, {
    enabled: true,
    mode: "tool",
    catalog: "basic",
  });

  // Clearing compaction_interval drops overlap_size so EventsCompactionSpec stays valid
  const clearedInterval = mergeVisualConfigIntoJson(updated, {
    compaction_interval: null,
  });
  const parsedCleared = JSON.parse(clearedInterval) as Record<string, unknown>;
  assert.deepEqual(parsedCleared.events_compaction, {
    enabled: true,
    pre_compaction_memory_flush: true,
  });

  // Clearing code_executor removes simple built_in value
  const withBuiltIn = mergeVisualConfigIntoJson("{}", { code_executor: "built_in" });
  assert.equal((JSON.parse(withBuiltIn) as Record<string, unknown>).code_executor, "built_in");
  const clearedBuiltIn = mergeVisualConfigIntoJson(withBuiltIn, { code_executor: "" });
  assert.equal("code_executor" in JSON.parse(clearedBuiltIn), false);
});

test("appendPluginPresetToJson deduplicates string and object specs", () => {
  const initial = JSON.stringify([
    "logging",
    { type: "runtime_guardrails", strict: true },
    { name: "exfil_guard" },
  ]);
  const deduped = appendPluginPresetToJson(initial, "logging");
  assert.equal(JSON.parse(deduped).length, 3);
  const dedupedObj = appendPluginPresetToJson(initial, "runtime_guardrails");
  assert.equal(JSON.parse(dedupedObj).length, 3);
  const dedupedName = appendPluginPresetToJson(initial, "EXFIL_GUARD");
  assert.equal(JSON.parse(dedupedName).length, 3);
  const added = appendPluginPresetToJson(initial, "auto_tracing");
  assert.deepEqual(JSON.parse(added), [
    "logging",
    { type: "runtime_guardrails", strict: true },
    { name: "exfil_guard" },
    "auto_tracing",
  ]);
});

test("filterResourcesForSession hides superadmin-only sections and renames group_platform for non-superadmins", () => {
  const input = [
    { name: "dashboard", meta: { label: "平台总览" } },
    { name: "group_platform", meta: { label: "计费与平台运营" } },
    { name: "billing", meta: { label: "计费、钱包与用量", parent: "group_platform" } },
    { name: "media-admin", meta: { label: "平台媒体目录 (超管)", parent: "group_platform" } },
    { name: "platform-gateways", meta: { label: "平台内置网关 (超管)", parent: "group_platform" } },
    { name: "platform-cors", meta: { label: "全局 CORS 白名单 (超管)", parent: "group_platform" } },
    { name: "platform-users", meta: { label: "平台账号管理", parent: "group_platform" } },
  ];

  const devSession = {
    mode: "platform" as const,
    platformUser: {
      id: "u-dev",
      email: "dev@example.com",
      display_name: "Dev",
      role: "developer",
      status: "active",
      email_verified: true,
      created_at: "2026-12-26T00:00:00Z",
      updated_at: "2026-12-26T00:00:00Z",
    },
  };
  const apiKeySession = { mode: "api_key" as const, platformUser: null };
  const loggedOutSession = { mode: null, platformUser: null };
  const superSession = {
    mode: "platform" as const,
    platformUser: { ...devSession.platformUser, id: "u-sa", role: "superadmin" },
  };

  for (const s of [devSession, apiKeySession, loggedOutSession]) {
    assert.equal(isPlatformSuperadmin(s), false);
    assert.equal(hasPlatformAdminAccess(s), false);
    const filtered = filterResourcesForSession(input, s);
    assert.deepEqual(
      filtered.map((r) => r.name),
      ["dashboard", "group_platform", "billing"],
    );
    assert.equal(filtered[1].meta?.label, "计费与用量");
    // Must not mutate source objects
    assert.equal(input[1].meta.label, "计费与平台运营");
  }

  assert.equal(isPlatformSuperadmin(superSession), true);
  assert.equal(hasPlatformAdminAccess(superSession), true);
  const superFiltered = filterResourcesForSession(input, superSession);
  assert.deepEqual(
    superFiltered.map((r) => r.name),
    input.map((r) => r.name),
  );
  assert.equal(superFiltered[1].meta?.label, "计费与平台运营");
});

test("authStore clears and blocks platformAdminKey for non-superadmin sessions and logout", () => {
  const superUser = {
    id: "sa-1",
    email: "admin@saasagent.local",
    display_name: "Super Admin",
    role: "superadmin",
    status: "active",
    email_verified: true,
    created_at: "2026-12-26T00:00:00Z",
    updated_at: "2026-12-26T00:00:00Z",
  };
  const devUser = {
    ...superUser,
    id: "dev-1",
    email: "dev@example.com",
    display_name: "Dev",
    role: "developer",
  };

  try {
    authStore.clearSession();
    authStore.setPlatformAdminKey("should-be-ignored");
    assert.equal(authStore.getState().platformAdminKey, null);

    authStore.setPlatformSession({
      accessToken: "dev-jwt",
      refreshToken: "dev-rt",
      user: devUser,
    });
    authStore.setPlatformAdminKey("dev-cannot-set-admin-key");
    assert.equal(authStore.getState().platformAdminKey, null);

    authStore.setPlatformSession({
      accessToken: "sa-jwt",
      refreshToken: "sa-rt",
      user: superUser,
    });
    authStore.setPlatformAdminKey("  secret-admin-key  ");
    assert.equal(authStore.getState().platformAdminKey, "secret-admin-key");

    // Switching to developer clears platformAdminKey
    authStore.setPlatformSession({
      accessToken: "dev-jwt-2",
      refreshToken: "dev-rt-2",
      user: devUser,
    });
    assert.equal(authStore.getState().platformAdminKey, null);

    // Superadmin sets again, then api_key session clears it
    authStore.setPlatformSession({
      accessToken: "sa-jwt-2",
      refreshToken: "sa-rt-2",
      user: superUser,
    });
    authStore.setPlatformAdminKey("secret-admin-key-2");
    assert.equal(authStore.getState().platformAdminKey, "secret-admin-key-2");

    authStore.setApiKeySession({
      apiKey: "sk-app-123",
      app: { id: "app-1", slug: "demo", name: "Demo" },
    });
    assert.equal(authStore.getState().platformAdminKey, null);
    authStore.setPlatformAdminKey("api-key-cannot-set");
    assert.equal(authStore.getState().platformAdminKey, null);

    // Superadmin sets again, then logout clears it
    authStore.setPlatformSession({
      accessToken: "sa-jwt-3",
      refreshToken: "sa-rt-3",
      user: superUser,
    });
    authStore.setPlatformAdminKey("secret-admin-key-3");
    authStore.clearSession();
    assert.equal(authStore.getState().platformAdminKey, null);
  } finally {
    authStore.clearSession();
  }
});

test("apiClient and dataProvider block platform_admin requests for developer and api_key sessions without calling fetch", async () => {
  const originalFetch = globalThis.fetch;
  let fetchCalled = 0;
  globalThis.fetch = (async () => {
    fetchCalled += 1;
    return new Response("[]", { status: 200 });
  }) as typeof fetch;

  const devUser = {
    id: "dev-1",
    email: "dev@example.com",
    display_name: "Dev",
    role: "developer",
    status: "active",
    email_verified: true,
    created_at: "2026-12-26T00:00:00Z",
    updated_at: "2026-12-26T00:00:00Z",
  };

  try {
    const scenarios = [
      () =>
        authStore.setPlatformSession({
          accessToken: "dev-jwt",
          refreshToken: "dev-rt",
          user: devUser,
        }),
      () =>
        authStore.setApiKeySession({
          apiKey: "sk-app-123",
          app: { id: "app-1", slug: "demo", name: "Demo" },
        }),
    ];

    for (const setup of scenarios) {
      setup();
      await assert.rejects(
        () => saasAgentDataProvider.getList({ resource: "platform-users" }),
        (err: unknown) =>
          err instanceof ApiClientError && err.statusCode === 403 && err.code === "FORBIDDEN",
      );
      await assert.rejects(
        () => apiRequest("/v1/platform/media/models", { plane: "platform_admin" }),
        (err: unknown) =>
          err instanceof ApiClientError && err.statusCode === 403 && err.code === "FORBIDDEN",
      );
      await assert.rejects(
        () => apiRequest("/v1/platform/admin/gateways", { plane: "platform_admin" }),
        (err: unknown) =>
          err instanceof ApiClientError && err.statusCode === 403 && err.code === "FORBIDDEN",
      );
    }
    assert.equal(fetchCalled, 0);
  } finally {
    globalThis.fetch = originalFetch;
    authStore.clearSession();
  }
});

test("authStore.setPlatformSession preserves activeApp for same user and clears it on user switch", () => {
  const userA = {
    id: "user-a",
    email: "a@example.com",
    display_name: "User A",
    role: "developer",
    status: "active",
    email_verified: true,
    created_at: "2026-12-26T00:00:00Z",
    updated_at: "2026-12-26T00:00:00Z",
  };
  const userB = { ...userA, id: "user-b", email: "b@example.com", display_name: "User B" };

  try {
    authStore.clearSession();
    authStore.setPlatformSession({
      accessToken: "jwt-a-1",
      refreshToken: "rt-a-1",
      user: userA,
    });
    authStore.setActiveApp({
      id: "app-a",
      slug: "app-a",
      name: "App A",
      appToken: "tok-a",
    });

    // Same user refresh preserves activeApp
    authStore.setPlatformSession({
      accessToken: "jwt-a-2",
      refreshToken: "rt-a-2",
      user: userA,
    });
    assert.equal(authStore.getState().activeApp?.id, "app-a");

    // Different user clears activeApp
    authStore.setPlatformSession({
      accessToken: "jwt-b-1",
      refreshToken: "rt-b-1",
      user: userB,
    });
    assert.equal(authStore.getState().activeApp, null);
  } finally {
    authStore.clearSession();
  }
});

test("apiRequest deduplicates concurrent 404 /token recovery for missing appToken and expired appToken", async () => {
  const originalFetch = globalThis.fetch;
  const user = {
    id: "u-rec",
    email: "rec@example.com",
    display_name: "Rec",
    role: "developer",
    status: "active",
    email_verified: true,
    created_at: "2026-12-26T00:00:00Z",
    updated_at: "2026-12-26T00:00:00Z",
  };

  const makeFetchMock = (counts: Record<string, number>) =>
    (async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const auth = ((init?.headers || {}) as Record<string, string>)["Authorization"] || "";
      counts[url] = (counts[url] || 0) + 1;

      if (url.endsWith("/v1/apps/stale-app/token")) {
        return new Response(
          JSON.stringify({ error: { code: "NOT_FOUND", message: "App 'stale-app' not found" } }),
          { status: 404, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.endsWith("/v1/apps")) {
        return new Response(
          JSON.stringify([
            {
              id: "valid-app",
              slug: "valid",
              name: "Valid App",
              status: "active",
              rpm_limit: 120,
              tpm_limit: 200000,
              max_concurrent_runs: 10,
              settings: {},
              created_at: "2026-12-26T00:00:00Z",
              updated_at: "2026-12-26T00:00:00Z",
            },
          ]),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.endsWith("/v1/apps/valid-app/token")) {
        return new Response(JSON.stringify({ access_token: "fresh-valid-tok" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.startsWith("/v1/billing/")) {
        if (auth === "Bearer expired-stale-tok") {
          return new Response(JSON.stringify({ detail: "Expired" }), { status: 401 });
        }
        assert.equal(auth, "Bearer fresh-valid-tok");
        return new Response(JSON.stringify({ ok: true, url }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(null, { status: 404 });
    }) as typeof fetch;

  try {
    // Case 1: missing appToken triggers single-flight /token 404 -> /v1/apps -> valid /token
    const counts1: Record<string, number> = {};
    globalThis.fetch = makeFetchMock(counts1);
    authStore.clearSession();
    authStore.setPlatformSession({ accessToken: "plat-tok", refreshToken: "plat-rt", user });
    authStore.setActiveApp({ id: "stale-app", slug: "stale", name: "Stale", appToken: null });

    const results1 = await Promise.all([
      apiRequest("/v1/billing/wallet", { plane: "app" }),
      apiRequest("/v1/billing/subscription", { plane: "app" }),
      apiRequest("/v1/billing/ledger", { plane: "app" }),
      apiRequest("/v1/billing/analytics", { plane: "app" }),
    ]);
    assert.equal(results1.length, 4);
    assert.equal(counts1["/v1/apps/stale-app/token"], 1);
    assert.equal(counts1["/v1/apps"], 1);
    assert.equal(counts1["/v1/apps/valid-app/token"], 1);
    assert.equal(authStore.getState().activeApp?.id, "valid-app");
    assert.equal(authStore.getState().activeApp?.appToken, "fresh-valid-tok");

    // Case 2: expired appToken triggers 401 retry -> single-flight /token 404 -> /v1/apps -> valid /token
    const counts2: Record<string, number> = {};
    globalThis.fetch = makeFetchMock(counts2);
    authStore.setActiveApp({
      id: "stale-app",
      slug: "stale",
      name: "Stale",
      appToken: "expired-stale-tok",
    });

    const results2 = await Promise.all([
      apiRequest("/v1/billing/wallet", { plane: "app" }),
      apiRequest("/v1/billing/subscription", { plane: "app" }),
      apiRequest("/v1/billing/ledger", { plane: "app" }),
      apiRequest("/v1/billing/analytics", { plane: "app" }),
    ]);
    assert.equal(results2.length, 4);
    assert.equal(counts2["/v1/apps/stale-app/token"], 1);
    assert.equal(counts2["/v1/apps"], 1);
    assert.equal(counts2["/v1/apps/valid-app/token"], 1);
    assert.equal(authStore.getState().activeApp?.id, "valid-app");
    assert.equal(authStore.getState().activeApp?.appToken, "fresh-valid-tok");
  } finally {
    globalThis.fetch = originalFetch;
    authStore.clearSession();
  }
});

test("apiRequest clears activeApp when /token returns 404 and GET /v1/apps is empty", async () => {
  const originalFetch = globalThis.fetch;
  authStore.clearSession();
  authStore.setPlatformSession({
    accessToken: "plat-tok",
    refreshToken: "plat-rt",
    user: {
      id: "u-empty",
      email: "empty@example.com",
      display_name: "Empty",
      role: "developer",
      status: "active",
      email_verified: true,
      created_at: "2026-12-26T00:00:00Z",
      updated_at: "2026-12-26T00:00:00Z",
    },
  });
  authStore.setActiveApp({ id: "deleted-app", slug: "del", name: "Del", appToken: null });

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/v1/apps/deleted-app/token")) {
      return new Response(
        JSON.stringify({ error: { code: "NOT_FOUND", message: "App not found" } }),
        { status: 404, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.endsWith("/v1/apps")) {
      return new Response(JSON.stringify([]), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(null, { status: 404 });
  }) as typeof fetch;

  try {
    await assert.rejects(
      () => apiRequest("/v1/billing/wallet", { plane: "app" }),
      (err: unknown) => err instanceof ApiClientError && err.code === "NO_ACTIVE_APP",
    );
    assert.equal(authStore.getState().activeApp, null);
  } finally {
    globalThis.fetch = originalFetch;
    authStore.clearSession();
  }
});

test("apiRequest recovers on 403 App is deleted and does not switch on 403 App is suspended", async () => {
  const originalFetch = globalThis.fetch;
  let appsFetchCount = 0;

  authStore.clearSession();
  authStore.setPlatformSession({
    accessToken: "plat-tok",
    refreshToken: "plat-rt",
    user: {
      id: "u-403",
      email: "u403@example.com",
      display_name: "U403",
      role: "developer",
      status: "active",
      email_verified: true,
      created_at: "2026-12-26T00:00:00Z",
      updated_at: "2026-12-26T00:00:00Z",
    },
  });

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const auth = ((init?.headers || {}) as Record<string, string>)["Authorization"] || "";

    if (url.endsWith("/v1/billing/wallet")) {
      if (auth === "Bearer tok-deleted") {
        return new Response(JSON.stringify({ detail: "App is deleted" }), {
          status: 403,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (auth === "Bearer tok-suspended") {
        return new Response(JSON.stringify({ detail: "App is suspended" }), {
          status: 403,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (auth === "Bearer tok-good") {
        return new Response(JSON.stringify({ balance_micros: 100 }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
    }
    if (url.endsWith("/v1/apps")) {
      appsFetchCount += 1;
      return new Response(
        JSON.stringify([
          {
            id: "good-app",
            slug: "good",
            name: "Good App",
            status: "active",
            rpm_limit: 120,
            tpm_limit: 200000,
            max_concurrent_runs: 10,
            settings: {},
            created_at: "2026-12-26T00:00:00Z",
            updated_at: "2026-12-26T00:00:00Z",
          },
        ]),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.endsWith("/v1/apps/good-app/token")) {
      return new Response(JSON.stringify({ access_token: "tok-good" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(null, { status: 404 });
  }) as typeof fetch;

  try {
    // 403 "App is deleted" recovers to good-app
    authStore.setActiveApp({
      id: "deleted-app",
      slug: "del",
      name: "Deleted",
      appToken: "tok-deleted",
    });
    const res = await apiRequest<{ balance_micros: number }>("/v1/billing/wallet", {
      plane: "app",
    });
    assert.equal(res.balance_micros, 100);
    assert.equal(authStore.getState().activeApp?.id, "good-app");
    assert.equal(appsFetchCount, 1);

    // 403 "App is suspended" must NOT auto-switch apps
    authStore.setActiveApp({
      id: "suspended-app",
      slug: "susp",
      name: "Suspended",
      appToken: "tok-suspended",
    });
    await assert.rejects(
      () => apiRequest("/v1/billing/wallet", { plane: "app" }),
      (err: unknown) => err instanceof ApiClientError && err.statusCode === 403,
    );
    assert.equal(authStore.getState().activeApp?.id, "suspended-app");
    assert.equal(appsFetchCount, 1);
  } finally {
    globalThis.fetch = originalFetch;
    authStore.clearSession();
  }
});

test("authProvider.check reconciles stale activeApp before authenticated pages mount", async () => {
  const originalFetch = globalThis.fetch;
  const user = {
    id: "u-check",
    email: "check@example.com",
    display_name: "Check User",
    role: "developer",
    status: "active",
    email_verified: true,
    created_at: "2026-12-26T00:00:00Z",
    updated_at: "2026-12-26T00:00:00Z",
  };

  authStore.clearSession();
  authStore.setPlatformSession({ accessToken: "plat-tok", refreshToken: "plat-rt", user });
  authStore.setActiveApp({
    id: "stale-cached-id",
    slug: "stale",
    name: "Stale",
    appToken: "stale-tok",
  });

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/v1/platform/auth/me")) {
      return new Response(JSON.stringify(user), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.endsWith("/v1/apps")) {
      return new Response(
        JSON.stringify([
          {
            id: "active-app-1",
            slug: "active-1",
            name: "Active App 1",
            status: "active",
            rpm_limit: 120,
            tpm_limit: 200000,
            max_concurrent_runs: 10,
            settings: {},
            created_at: "2026-12-26T00:00:00Z",
            updated_at: "2026-12-26T00:00:00Z",
          },
        ]),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.endsWith("/v1/apps/active-app-1/token")) {
      return new Response(JSON.stringify({ access_token: "minted-tok-1" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(null, { status: 404 });
  }) as typeof fetch;

  try {
    const res = await authProvider.check();
    assert.equal(res.authenticated, true);
    assert.equal(authStore.getState().activeApp?.id, "active-app-1");
    assert.equal(authStore.getState().activeApp?.appToken, "minted-tok-1");
  } finally {
    globalThis.fetch = originalFetch;
    authStore.clearSession();
  }
});

test("saasAgentDataProvider.deleteOne clears and reconciles activeApp when deleting active app", async () => {
  const originalFetch = globalThis.fetch;
  const user = {
    id: "u-del",
    email: "del@example.com",
    display_name: "Del User",
    role: "developer",
    status: "active",
    email_verified: true,
    created_at: "2026-12-26T00:00:00Z",
    updated_at: "2026-12-26T00:00:00Z",
  };

  authStore.clearSession();
  authStore.setPlatformSession({ accessToken: "plat-tok", refreshToken: "plat-rt", user });
  authStore.setActiveApp({
    id: "app-to-delete",
    slug: "del-me",
    name: "Delete Me",
    appToken: "tok-del",
  });

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method || "GET";
    if (url.endsWith("/v1/apps/app-to-delete") && method === "DELETE") {
      return new Response(null, { status: 204 });
    }
    if (url.endsWith("/v1/apps") && method === "GET") {
      return new Response(
        JSON.stringify([
          {
            id: "fallback-app",
            slug: "fallback",
            name: "Fallback App",
            status: "active",
            rpm_limit: 120,
            tpm_limit: 200000,
            max_concurrent_runs: 10,
            settings: {},
            created_at: "2026-12-26T00:00:00Z",
            updated_at: "2026-12-26T00:00:00Z",
          },
        ]),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.endsWith("/v1/apps/fallback-app/token")) {
      return new Response(JSON.stringify({ access_token: "fallback-tok" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(null, { status: 404 });
  }) as typeof fetch;

  try {
    await saasAgentDataProvider.deleteOne({ resource: "apps", id: "app-to-delete" });
    assert.equal(authStore.getState().activeApp?.id, "fallback-app");
    assert.equal(authStore.getState().activeApp?.appToken, "fallback-tok");
  } finally {
    globalThis.fetch = originalFetch;
    authStore.clearSession();
  }
});

test("getCustomData normalizes null responses to undefined", () => {
  assert.equal(
    getCustomData<{ id: string }>({ query: { data: { data: null as unknown as { id: string } } } }),
    undefined,
  );
  assert.equal(
    getCustomData<{ id: string }>({ result: { data: null as unknown as { id: string } } }),
    undefined,
  );
  assert.deepEqual(
    getCustomData<{ id: string }>({ query: { data: { data: { id: "sub-1" } } } }),
    { id: "sub-1" },
  );
});

test("resolvePaymentReadiness and resolvePlanActionState support Alipay/WeChat without Stripe", () => {
  // 1. Alipay + WeChat ready, Stripe not ready
  const cnReadiness = resolvePaymentReadiness(
    {
      providers: [],
      alipay_ready: true,
      wechat_pay_ready: true,
      stripe_ready: false,
      any_provider_ready: true,
      usd_cny_rate: 7.2,
      order_expire_minutes: 15,
    },
    {
      id: "w1",
      balance_micros: 0,
      currency: "USD",
      enforce_balance: true,
      updated_at: "2026-12-28T00:00:00Z",
      verified_payment_required: true,
      stripe_checkout_enabled: false,
      alipay_checkout_enabled: true,
      wechat_pay_checkout_enabled: true,
    },
  );
  assert.equal(cnReadiness.wechatPayReady, true);
  assert.equal(cnReadiness.alipayReady, true);
  assert.equal(cnReadiness.stripeReady, false);
  assert.equal(cnReadiness.anyOnlinePaymentEnabled, true);
  assert.equal(cnReadiness.defaultProvider, "wechat_pay");

  const paidBtnCn = resolvePlanActionState({
    isPlatformAdmin: false,
    isCurrent: false,
    priceCentsMonthly: 1900,
    verifiedPaymentRequired: true,
    anyOnlinePaymentEnabled: cnReadiness.anyOnlinePaymentEnabled,
  });
  assert.equal(paidBtnCn.needsCheckout, true);
  assert.equal(paidBtnCn.disabled, false);
  assert.equal(paidBtnCn.label, "前往支付开通");

  // Only Alipay ready -> defaultProvider is alipay
  const alipayOnly = resolvePaymentReadiness({
    providers: [],
    alipay_ready: true,
    wechat_pay_ready: false,
    stripe_ready: false,
    any_provider_ready: true,
    usd_cny_rate: 7.2,
    order_expire_minutes: 15,
  });
  assert.equal(alipayOnly.defaultProvider, "alipay");
  assert.equal(alipayOnly.anyOnlinePaymentEnabled, true);

  // 2. Fallback to wallet flags when providersStatus has not loaded yet
  const fallbackReadiness = resolvePaymentReadiness(undefined, {
    id: "w2",
    balance_micros: 0,
    currency: "USD",
    enforce_balance: true,
    updated_at: "2026-12-28T00:00:00Z",
    verified_payment_required: true,
    stripe_checkout_enabled: false,
    alipay_checkout_enabled: true,
    wechat_pay_checkout_enabled: false,
  });
  assert.equal(fallbackReadiness.alipayReady, true);
  assert.equal(fallbackReadiness.wechatPayReady, false);
  assert.equal(fallbackReadiness.anyOnlinePaymentEnabled, true);
  assert.equal(fallbackReadiness.defaultProvider, "alipay");

  // 3. No providers ready + verified_payment_required + regular developer
  const noneReadiness = resolvePaymentReadiness(
    {
      providers: [],
      alipay_ready: false,
      wechat_pay_ready: false,
      stripe_ready: false,
      any_provider_ready: false,
      usd_cny_rate: 7.2,
      order_expire_minutes: 15,
    },
    undefined,
  );
  assert.equal(noneReadiness.anyOnlinePaymentEnabled, false);
  assert.deepEqual(
    resolvePlanActionState({
      isPlatformAdmin: false,
      isCurrent: false,
      priceCentsMonthly: 1900,
      verifiedPaymentRequired: true,
      anyOnlinePaymentEnabled: noneReadiness.anyOnlinePaymentEnabled,
    }),
    { needsCheckout: true, disabled: true, label: "请联系超管开通" },
  );
  assert.deepEqual(
    resolvePlanActionState({
      isPlatformAdmin: false,
      isCurrent: false,
      priceCentsMonthly: 0,
      verifiedPaymentRequired: true,
      anyOnlinePaymentEnabled: noneReadiness.anyOnlinePaymentEnabled,
    }),
    { needsCheckout: false, disabled: false, label: "切换到此套餐" },
  );

  // 4. Platform superadmin bypasses checkout restrictions
  assert.deepEqual(
    resolvePlanActionState({
      isPlatformAdmin: true,
      isCurrent: false,
      priceCentsMonthly: 4900,
      verifiedPaymentRequired: true,
      anyOnlinePaymentEnabled: false,
    }),
    { needsCheckout: false, disabled: false, label: "切换到此套餐" },
  );
  assert.deepEqual(
    resolvePlanActionState({
      isPlatformAdmin: true,
      isCurrent: true,
      priceCentsMonthly: 4900,
      verifiedPaymentRequired: true,
      anyOnlinePaymentEnabled: true,
    }),
    { needsCheckout: false, disabled: false, label: "续期 / 重应用" },
  );
});

test("computePlanCreditBreakdown returns plan price + extra bonus = total wallet credit", () => {
  assert.deepEqual(
    computePlanCreditBreakdown({ price_cents_monthly: 0, monthly_credits_micros: 0 }),
    { priceMicros: 0, bonusMicros: 0, totalMicros: 0 },
  );
  assert.deepEqual(
    computePlanCreditBreakdown({ price_cents_monthly: 1900, monthly_credits_micros: 4_000_000 }),
    { priceMicros: 19_000_000, bonusMicros: 4_000_000, totalMicros: 23_000_000 },
  );
  assert.deepEqual(
    computePlanCreditBreakdown({ price_cents_monthly: 4900, monthly_credits_micros: 10_000_000 }),
    { priceMicros: 49_000_000, bonusMicros: 10_000_000, totalMicros: 59_000_000 },
  );
  assert.deepEqual(
    computePlanCreditBreakdown({ price_cents_monthly: 29900, monthly_credits_micros: 60_000_000 }),
    { priceMicros: 299_000_000, bonusMicros: 60_000_000, totalMicros: 359_000_000 },
  );
  assert.deepEqual(
    computePlanCreditBreakdown({ price_cents_monthly: 1000, monthly_credits_micros: 0 }),
    { priceMicros: 10_000_000, bonusMicros: 0, totalMicros: 10_000_000 },
  );
  assert.deepEqual(
    computePlanCreditBreakdown({ price_cents_monthly: -500, monthly_credits_micros: -100 }),
    { priceMicros: 0, bonusMicros: 0, totalMicros: 0 },
  );
});
