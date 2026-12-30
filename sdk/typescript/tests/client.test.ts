import assert from "node:assert/strict";
import test from "node:test";
import {
  APP_BILLING_ERROR_CODES,
  ApiErrorKind,
  PAYMENT_REQUIRED_ERROR_CODES,
  PERMISSION_DENIED_ERROR_CODES,
  SaasAgentApiError,
  SaasAgentClient,
  apiErrorKindFromStatus,
} from "../src/index.ts";

test("SaasAgentClient sends auth headers, parses SSE frames, and surfaces SaasAgentApiError", async () => {
  const seen: Array<{ url: string; method: string; auth: string | null }> = [];
  const mockFetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    const hdrs = new Headers(init?.headers);
    seen.push({ url, method: init?.method ?? "GET", auth: hdrs.get("Authorization") });

    if (url.endsWith("/v1/apps")) {
      return new Response(JSON.stringify([{ id: "app-1", slug: "diary" }]), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    if (url.includes("/events?")) {
      const sse =
        'id: 1\ndata: {"type":"RUN_STARTED"}\n\n' +
        'id: 2\ndata: {"type":"RUN_FINISHED"}\n\n';
      return new Response(sse, {
        status: 200,
        headers: { "content-type": "text/event-stream" },
      });
    }
    return new Response(
      JSON.stringify({ error: { code: "PAYMENT_REQUIRED", message: "Wallet empty" } }),
      { status: 402, headers: { "content-type": "application/json" } },
    );
  }) as typeof fetch;

  const client = new SaasAgentClient({
    baseUrl: "https://api.example.com",
    token: "sk-app-demo",
    fetchImpl: mockFetch,
  });

  const apps = await client.listApps();
  assert.equal(apps.length, 1);
  assert.equal(seen[0]?.auth, "Bearer sk-app-demo");

  const frames = [];
  for await (const frame of client.streamRunEvents("run-1", 0)) {
    frames.push(frame);
  }
  assert.equal(frames.length, 2);
  assert.equal(frames[0]?.id, 1);
  assert.equal(frames[1]?.data.type, "RUN_FINISHED");

  await assert.rejects(
    () => client.startRun("conv-1", "hi"),
    (err: unknown) => err instanceof SaasAgentApiError && err.statusCode === 402 && err.code === "PAYMENT_REQUIRED",
  );
});

test("memories profile and dream review endpoints", async () => {
  const calls: Array<{ method: string; url: string; body?: string }> = [];
  const mockFetch = (async (input: string | URL | Request, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
    const method = init?.method ?? "GET";
    calls.push({ method, url, body: typeof init?.body === "string" ? init.body : undefined });
    if (url.endsWith("/v1/memories/profile") && method === "GET") {
      return new Response(
        JSON.stringify({ exists: false, profile: null, rendered_markdown: null }),
        { status: 200, headers: { "content-type": "application/json" } },
      );
    }
    if (url.endsWith("/v1/memories/profile") && method === "PUT") {
      return new Response(
        JSON.stringify({
          exists: true,
          profile: { summary: "Backend engineer", role: "Architect", working_style: "Concise", interests: ["AI"], durable_facts: [] },
          rendered_markdown: "## User Profile\nBackend engineer",
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      );
    }
    if (url.endsWith("/v1/memories/dream-review") && method === "POST") {
      return new Response(
        JSON.stringify({
          status: "completed",
          app_id: "app-1",
          user_id: "user-1",
          profile_updated: true,
          merged: 1,
          deleted: 0,
          reviewed_count: 4,
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      );
    }
    return new Response("not found", { status: 404 });
  }) as typeof fetch;

  const client = new SaasAgentClient({
    baseUrl: "https://api.example.com",
    token: "jwt-demo",
    fetchImpl: mockFetch,
  });

  const empty = await client.memories.getProfile();
  assert.equal(empty.exists, false);

  const updated = await client.memories.updateProfile({
    summary: "Backend engineer",
    role: "Architect",
    working_style: "Concise",
    interests: ["AI"],
  });
  assert.equal(updated.exists, true);
  assert.equal(updated.profile?.role, "Architect");

  const dr = await client.memories.runDreamReview({ lookback_hours: 48, consolidate: true });
  assert.equal(dr.status, "completed");
  assert.equal(dr.profile_updated, true);
  assert.equal(dr.merged, 1);
  assert.equal(calls.length, 3);
});

test("billing error code helpers and developer wallet / auth config methods", async () => {
  for (const code of [
    "APP_WALLET_EXHAUSTED",
    "DEVELOPER_WALLET_EXHAUSTED",
    "APP_BUDGET_EXCEEDED",
    "TRIAL_MODEL_RESTRICTED",
    "TRIAL_MEDIA_RESTRICTED",
  ]) {
    assert.equal(APP_BILLING_ERROR_CODES.has(code), true);
    assert.equal(PAYMENT_REQUIRED_ERROR_CODES.has(code), true);
    assert.equal(apiErrorKindFromStatus(0, code), ApiErrorKind.PAYMENT_REQUIRED);
    const err = new SaasAgentApiError({ statusCode: 402, code, message: "blocked" });
    assert.equal(err.kind, ApiErrorKind.PAYMENT_REQUIRED);
    assert.equal(err.isAppBillingError, true);
    assert.equal(err.isUserCreditsInsufficient, false);
  }

  const userErr = new SaasAgentApiError({
    statusCode: 402,
    code: "USER_CREDITS_INSUFFICIENT",
    message: "low credits",
  });
  assert.equal(userErr.kind, ApiErrorKind.PAYMENT_REQUIRED);
  assert.equal(userErr.isUserCreditsInsufficient, true);
  assert.equal(userErr.isAppBillingError, false);
  assert.equal(
    apiErrorKindFromStatus(400, "DISPOSABLE_EMAIL_NOT_ALLOWED"),
    ApiErrorKind.DOMAIN_ERROR,
  );
  assert.equal(apiErrorKindFromStatus(400, "TURNSTILE_REQUIRED"), ApiErrorKind.DOMAIN_ERROR);
  assert.equal(apiErrorKindFromStatus(400, "INVALID_EMAIL"), ApiErrorKind.DOMAIN_ERROR);

  assert.equal(PERMISSION_DENIED_ERROR_CODES.has("PLAN_FEATURE_DISABLED"), true);
  assert.equal(apiErrorKindFromStatus(0, "PLAN_FEATURE_DISABLED"), ApiErrorKind.PERMISSION_DENIED);
  const planErr = new SaasAgentApiError({
    statusCode: 403,
    code: "PLAN_FEATURE_DISABLED",
    message: "disabled",
  });
  assert.equal(planErr.kind, ApiErrorKind.PERMISSION_DENIED);
  assert.equal(planErr.isPlanFeatureDisabled, true);
  assert.equal(planErr.isAppBillingError, false);

  const calls: Array<{ method: string; url: string; body?: string }> = [];
  const mockFetch = (async (input: string | URL | Request, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
    const method = init?.method ?? "GET";
    calls.push({ method, url, body: typeof init?.body === "string" ? init.body : undefined });
    if (url.includes("/ledger")) {
      return new Response(JSON.stringify([{ id: "l-1", entry_type: "trial_grant" }]), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    return new Response(JSON.stringify({ ok: true }), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  }) as typeof fetch;

  const client = new SaasAgentClient({
    baseUrl: "https://api.example.com",
    token: "dev-jwt",
    fetchImpl: mockFetch,
  });

  await client.getPlatformAuthConfig();
  await client.registerPlatformUser({
    email: "dev@example.com",
    password: "Password!123",
    display_name: "Dev",
    turnstile_token: "ts-tok",
  });
  await client.createApp({
    slug: "my-app",
    name: "My App",
    monthly_budget_micros: 500_000,
    initial_balance_micros: 2_000_000,
    enforce_balance: false,
  });
  await client.updateWallet(true);
  await client.listWalletLedger(20, 5);
  await client.getDeveloperWallet();
  await client.listDeveloperWalletLedger(10, 2);
  await client.topupDeveloperWallet("u/dev", 1_000_000, "bonus");
  await client.updateDeveloperWallet("u/dev", false);

  await client.listBillingPlans();
  await client.updateGlobalPlan("pro/custom", { retention_days: 180 });
  await client.getSubscription();
  await client.getDeveloperSubscription();
  await client.subscribeDeveloperPlan("indie", true);
  await client.getDeveloperUsageQuotas();
  await client.getPaymentProviders();
  await client.createPaymentOrder({
    provider: "alipay",
    kind: "topup",
    amount_micros: 10_000_000,
    channel: "pc",
  });
  await client.listPaymentOrders(20, 5);
  await client.getPaymentOrder("ORD/123", true);

  assert.ok(calls.some((c) => c.method === "GET" && c.url.endsWith("/v1/platform/auth/config")));
  assert.ok(calls.some((c) => c.method === "PATCH" && c.url.endsWith("/v1/billing/wallet")));
  assert.ok(calls.some((c) => c.method === "GET" && c.url.includes("/v1/billing/ledger?limit=20&offset=5")));
  assert.ok(calls.some((c) => c.method === "GET" && c.url.endsWith("/v1/platform/billing/wallet")));
  assert.ok(calls.some((c) => c.method === "GET" && c.url.includes("/v1/platform/billing/ledger?limit=10&offset=2")));
  assert.ok(calls.some((c) => c.method === "POST" && c.url.endsWith("/v1/platform/users/u%2Fdev/wallet/topup")));
  assert.ok(calls.some((c) => c.method === "PATCH" && c.url.endsWith("/v1/platform/users/u%2Fdev/wallet")));
  assert.ok(calls.some((c) => c.method === "GET" && c.url.endsWith("/v1/billing/plans")));
  assert.ok(calls.some((c) => c.method === "PATCH" && c.url.endsWith("/v1/platform/plans/pro%2Fcustom")));
  assert.ok(calls.some((c) => c.method === "GET" && c.url.endsWith("/v1/billing/subscription")));
  assert.ok(calls.some((c) => c.method === "GET" && c.url.endsWith("/v1/platform/billing/subscription")));
  assert.ok(calls.some((c) => c.method === "POST" && c.url.endsWith("/v1/platform/billing/subscription")));
  assert.ok(calls.some((c) => c.method === "GET" && c.url.endsWith("/v1/platform/billing/usage-quotas")));
  assert.ok(calls.some((c) => c.method === "GET" && c.url.endsWith("/v1/billing/payment-providers")));
  assert.ok(calls.some((c) => c.method === "POST" && c.url.endsWith("/v1/billing/orders")));
  assert.ok(calls.some((c) => c.method === "GET" && c.url.includes("/v1/billing/orders?limit=20&offset=5")));
  assert.ok(calls.some((c) => c.method === "GET" && c.url.includes("/v1/billing/orders/ORD%2F123?sync=true")));
  const orderCall = calls.find((c) => c.method === "POST" && c.url.endsWith("/v1/billing/orders"));
  assert.equal(JSON.parse(orderCall?.body ?? "{}").provider, "alipay");
  assert.equal(JSON.parse(orderCall?.body ?? "{}").amount_micros, 10_000_000);
  const devSubCall = calls.find((c) => c.method === "POST" && c.url.endsWith("/v1/platform/billing/subscription"));
  assert.equal(JSON.parse(devSubCall?.body ?? "{}").plan_slug, "indie");
  const regCall = calls.find((c) => c.url.endsWith("/v1/platform/auth/register"));
  assert.equal(JSON.parse(regCall?.body ?? "{}").turnstile_token, "ts-tok");
  const appCall = calls.find((c) => c.url.endsWith("/v1/apps"));
  assert.equal(JSON.parse(appCall?.body ?? "{}").monthly_budget_micros, 500_000);
});

test("agent catalog, presets, and blueprint export/apply endpoints", async () => {
  const calls: Array<{ method: string; url: string; body?: string }> = [];
  const mockFetch = (async (input: string | URL | Request, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
    const method = init?.method ?? "GET";
    calls.push({ method, url, body: typeof init?.body === "string" ? init.body : undefined });
    if (url.endsWith("/v1/agents/catalog")) {
      return new Response(JSON.stringify({ adk_version: "2.0", builtin_tools: [] }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    if (url.endsWith("/v1/agents/presets")) {
      return new Response(
        JSON.stringify([{ id: "knowledge_rag", name: "RAG", category: "rag", description: "d", template_type: "llm_assistant", parameters_schema: {} }]),
        { status: 200, headers: { "content-type": "application/json" } },
      );
    }
    if (url.endsWith("/v1/apps/me/blueprint") && method === "GET") {
      return new Response(
        JSON.stringify({ schema_version: "1.0", app_id: "a1", app_slug: "demo", app_name: "Demo", knowledge_bases: [], tools: [], agents: [], routines: [] }),
        { status: 200, headers: { "content-type": "application/json" } },
      );
    }
    if (url.endsWith("/v1/apps/me/blueprint/apply") && method === "POST") {
      return new Response(
        JSON.stringify({
          schema_version: "1.0",
          dry_run: true,
          valid: true,
          summary: {
            knowledge_bases_created: 0,
            knowledge_bases_updated: 0,
            knowledge_bases_unchanged: 0,
            tools_created: 0,
            tools_updated: 0,
            tools_unchanged: 0,
            agents_created: 1,
            agents_updated: 0,
            agents_unchanged: 0,
            routines_created: 0,
            routines_updated: 0,
            routines_unchanged: 0,
            documents_ingested: 0,
          },
          knowledge_bases: [],
          tools: [],
          agents: [{ id: null, key: "coach", action: "created" }],
          routines: [],
          agent_ids_by_slug: {},
          warnings: [],
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      );
    }
    return new Response("not found", { status: 404 });
  }) as typeof fetch;

  const client = new SaasAgentClient({
    baseUrl: "https://api.example.com",
    token: "sk-app-demo",
    fetchImpl: mockFetch,
  });

  const catalog = await client.apps.getAgentCatalog();
  assert.equal(catalog.adk_version, "2.0");
  const presets = await client.apps.listAgentPresets();
  assert.equal(presets[0]?.id, "knowledge_rag");
  const exported = await client.apps.exportBlueprint();
  assert.equal(exported.schema_version, "1.0");
  const applied = await client.apps.applyBlueprint({ dry_run: true, agents: [{ slug: "coach", name: "Coach" }] });
  assert.equal(applied.valid, true);
  assert.equal(applied.summary.agents_created, 1);

  assert.ok(calls.some((c) => c.method === "GET" && c.url.endsWith("/v1/agents/catalog")));
  assert.ok(calls.some((c) => c.method === "GET" && c.url.endsWith("/v1/agents/presets")));
  assert.ok(calls.some((c) => c.method === "GET" && c.url.endsWith("/v1/apps/me/blueprint")));
  assert.ok(calls.some((c) => c.method === "POST" && c.url.endsWith("/v1/apps/me/blueprint/apply")));
});
