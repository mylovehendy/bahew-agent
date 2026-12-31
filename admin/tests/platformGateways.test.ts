import assert from "node:assert/strict";
import test from "node:test";
import {
  GATEWAY_GROUPS,
  buildApimartWebhookCallbackUrl,
  buildGatewayGroupsWithFallback,
  buildGroupDraftFromSnapshot,
  buildProbePayloadForGroup,
  checkDefaultProviderReadiness,
  computeGatewayPatch,
  evaluateGatewayGroupStatus,
  mergeSnapshotIntoDraft,
} from "../src/lib/platformGatewayHelpers.ts";
import type { PlatformGatewaySettingItem } from "../src/types/api.ts";

const BACKEND_CANONICAL_KEYS = [
  // LLM (17)
  "default_model_provider",
  "default_model_name",
  "default_reasoning_effort",
  "default_reasoning_summary",
  "openai_api_base",
  "openai_api_key",
  "openai_api_fallbacks",
  "google_api_base",
  "google_api_key",
  "google_api_fallbacks",
  "anthropic_api_base",
  "anthropic_api_key",
  "anthropic_api_fallbacks",
  "deepseek_api_base",
  "deepseek_api_key",
  "deepseek_api_fallbacks",
  "llm_gateway_cooldown_seconds",
  // Media (14)
  "image_gateway_base_url",
  "image_gateway_api_key",
  "image_gateway_fallbacks",
  "default_image_model",
  "image_request_timeout_seconds",
  "video_gateway_base_url",
  "video_gateway_api_key",
  "video_gateway_fallbacks",
  "default_video_model",
  "apimart_webhook_base_url",
  "apimart_webhook_secrets",
  "media_gateway_cooldown_seconds",
  "media_task_poll_interval_seconds",
  "media_task_timeout_seconds",
  // Embedding (4)
  "embedding_provider",
  "embedding_model",
  "embedding_api_base",
  "embedding_api_key",
  // Speech & Sandbox (4)
  "dashscope_api_base",
  "dashscope_api_key",
  "elevenlabs_api_key",
  "e2b_api_key",
  // Payment Gateways (21: 18 DB-only + 3 env-fallback)
  "billing_checkout_base_url",
  "billing_usd_cny_rate",
  "billing_order_expire_minutes",
  "alipay_enabled",
  "alipay_app_id",
  "alipay_gateway_url",
  "alipay_seller_id",
  "alipay_app_private_key",
  "alipay_public_key",
  "wechat_pay_enabled",
  "wechat_pay_app_id",
  "wechat_pay_mch_id",
  "wechat_pay_gateway_url",
  "wechat_pay_merchant_certificate_serial_no",
  "wechat_pay_merchant_private_key",
  "wechat_pay_api_v3_key",
  "wechat_pay_platform_certificate_serial_no",
  "wechat_pay_platform_public_key",
  "stripe_secret_key",
  "stripe_webhook_secret",
  "stripe_allow_cn_wallets",
];

function makeItem(
  overrides: Partial<PlatformGatewaySettingItem> & { key: string },
): PlatformGatewaySettingItem {
  const isSecret = overrides.is_secret ?? overrides.key.endsWith("_key");
  return {
    category: "llm",
    value_type: isSecret ? "secret_str" : "str",
    is_secret: isSecret,
    label: overrides.key,
    description: overrides.key,
    required: false,
    value: isSecret ? null : "",
    is_configured: false,
    masked_value: null,
    secret_count: isSecret ? 0 : null,
    source: "default",
    updated_at: null,
    ...overrides,
  };
}

function buildMap(items: PlatformGatewaySettingItem[]) {
  const map: Record<string, PlatformGatewaySettingItem> = {};
  for (const item of items) {
    map[item.key] = item;
  }
  return map;
}

test("GATEWAY_GROUPS covers all 60 backend keys without omissions or duplicates", () => {
  const seen = new Set<string>();
  for (const g of GATEWAY_GROUPS) {
    for (const key of g.keys) {
      assert.equal(seen.has(key), false, `Duplicate key in GATEWAY_GROUPS: ${key}`);
      seen.add(key);
    }
  }
  assert.equal(seen.size, 60);
  for (const key of BACKEND_CANONICAL_KEYS) {
    assert.ok(seen.has(key), `Missing canonical key: ${key}`);
  }
});

test("buildGatewayGroupsWithFallback creates fallback group for unknown backend keys", () => {
  const items = [
    makeItem({ key: "openai_api_key" }),
    makeItem({ key: "future_gateway_flag", category: "speech_sandbox", value_type: "str", is_secret: false }),
  ];
  const groups = buildGatewayGroupsWithFallback(items);
  const extra = groups.find((g) => g.id === "extra_speech_sandbox");
  assert.ok(extra);
  assert.deepEqual(extra.keys, ["future_gateway_flag"]);
});

test("computeGatewayPatch only includes changed fields inside scopeKeys and never nulls unmounted keys", () => {
  const itemsByKey = buildMap([
    makeItem({ key: "default_model_provider", value: "gemini", required: true }),
    makeItem({ key: "default_model_name", value: "gemini-2.5-flash", required: true }),
    makeItem({ key: "default_image_model", value: "gpt-image-2", required: true }),
    makeItem({ key: "openai_api_base", value_type: "url", value: "https://old.example/v1" }),
    makeItem({ key: "openai_api_key", value_type: "secret_str", is_secret: true, is_configured: true, masked_value: "sk-***12" }),
    makeItem({ key: "apimart_webhook_secrets", value_type: "secret_str_list", is_secret: true, is_configured: true, secret_count: 1 }),
    makeItem({ key: "image_request_timeout_seconds", value_type: "float", value: 120 }),
  ]);

  // Saving LLM defaults must NOT touch default_image_model or openai_api_base
  const draft = {
    default_model_provider: "openai_native",
    default_model_name: "gemini-2.5-flash",
  };
  const patch = computeGatewayPatch(itemsByKey, draft, [
    "default_model_provider",
    "default_model_name",
    "default_image_model",
  ]);
  assert.deepEqual(patch.changedKeys, ["default_model_provider"]);
  assert.deepEqual(patch.values, { default_model_provider: "openai_native" });
  assert.equal("default_image_model" in patch.values, false);

  // Secret empty / whitespace string preserves existing secret
  const secretNoop = computeGatewayPatch(
    itemsByKey,
    { openai_api_key: "   ", apimart_webhook_secrets: "\n , " },
    ["openai_api_key", "apimart_webhook_secrets"],
  );
  assert.deepEqual(secretNoop.changedKeys, []);
  assert.deepEqual(secretNoop.values, {});

  // Secret list splits by newline/comma and deduplicates
  const secretUpdate = computeGatewayPatch(
    itemsByKey,
    {
      openai_api_key: "  sk-new-secret  ",
      apimart_webhook_secrets: "whsec_a, whsec_b\nwhsec_a\n  whsec_c  ",
    },
    ["openai_api_key", "apimart_webhook_secrets"],
  );
  assert.deepEqual(secretUpdate.changedKeys, ["openai_api_key", "apimart_webhook_secrets"]);
  assert.deepEqual(secretUpdate.values, {
    openai_api_key: "sk-new-secret",
    apimart_webhook_secrets: ["whsec_a", "whsec_b", "whsec_c"],
  });

  // Trailing slash normalized URL treated as unchanged; cleared URL becomes null
  assert.deepEqual(
    computeGatewayPatch(itemsByKey, { openai_api_base: "https://old.example/v1/" }, ["openai_api_base"]).changedKeys,
    [],
  );
  assert.deepEqual(
    computeGatewayPatch(itemsByKey, { openai_api_base: "   " }, ["openai_api_base"]).values,
    { openai_api_base: null },
  );

  // Numeric comparison handles string/number equivalents
  assert.deepEqual(
    computeGatewayPatch(itemsByKey, { image_request_timeout_seconds: 120 }, ["image_request_timeout_seconds"]).changedKeys,
    [],
  );
  assert.deepEqual(
    computeGatewayPatch(itemsByKey, { image_request_timeout_seconds: 180.5 }, ["image_request_timeout_seconds"]).values,
    { image_request_timeout_seconds: 180.5 },
  );
});

test("mergeSnapshotIntoDraft preserves dirty edits while refreshing targeted reset/cleared keys", () => {
  const nextItems = buildMap([
    makeItem({ key: "openai_api_base", value_type: "url", value: "https://default.example/v1", source: "default" }),
    makeItem({ key: "openai_api_key", value_type: "secret_str", is_secret: true, is_configured: false, source: "default" }),
    makeItem({ key: "default_model_name", value: "gpt-4o", source: "default" }),
  ]);
  const prevDraft = {
    openai_api_base: "https://unsaved-draft.example/v1",
    openai_api_key: "sk-unsaved-secret",
    default_model_name: "gpt-4o-mini",
  };
  const dirtyKeys = new Set(["openai_api_base", "openai_api_key"]);
  const merged = mergeSnapshotIntoDraft(prevDraft, dirtyKeys, nextItems, ["openai_api_key"]);
  assert.equal(merged.openai_api_base, "https://unsaved-draft.example/v1");
  assert.equal(merged.openai_api_key, "");
  assert.equal(merged.default_model_name, "gpt-4o");
});

test("checkDefaultProviderReadiness mirrors backend platform_has_provider_key logic", () => {
  const baseItems = () =>
    buildMap([
      makeItem({ key: "google_api_key", is_configured: false }),
      makeItem({ key: "openai_api_key", is_configured: false }),
      makeItem({ key: "openai_api_base", value_type: "url", value: "" }),
      makeItem({ key: "anthropic_api_key", is_configured: false }),
      makeItem({ key: "deepseek_api_key", is_configured: false }),
      makeItem({ key: "dashscope_api_key", is_configured: false }),
    ]);

  // gemma3_ollama never requires key
  assert.equal(checkDefaultProviderReadiness("gemma3_ollama", baseItems()).ready, true);

  // gemini requires google_api_key
  assert.equal(checkDefaultProviderReadiness("gemini", baseItems()).ready, false);
  const gemItems = baseItems();
  gemItems.google_api_key.is_configured = true;
  assert.equal(checkDefaultProviderReadiness("gemini", gemItems).ready, true);
  assert.equal(checkDefaultProviderReadiness("gemma", gemItems).ready, true);

  // deepseek accepts deepseek_api_key OR openai_api_key + deepseek base url
  assert.equal(checkDefaultProviderReadiness("deepseek", baseItems()).ready, false);
  const dsFallbackItems = baseItems();
  dsFallbackItems.openai_api_key.is_configured = true;
  dsFallbackItems.openai_api_base.value = "https://api.deepseek.com/v1";
  assert.equal(checkDefaultProviderReadiness("deepseek", dsFallbackItems).ready, true);

  // openai_compatible requires both openai_api_key and openai_api_base
  const compatItems = baseItems();
  compatItems.openai_api_key.is_configured = true;
  assert.equal(checkDefaultProviderReadiness("openai_compatible", compatItems).ready, false);
  compatItems.openai_api_base.value = "https://relay.example/v1";
  assert.equal(checkDefaultProviderReadiness("openai_compatible", compatItems).ready, true);

  // qwen_realtime checks dashscope_api_key
  const qwenItems = baseItems();
  assert.equal(checkDefaultProviderReadiness("qwen_realtime", qwenItems).ready, false);
  qwenItems.dashscope_api_key.is_configured = true;
  assert.equal(checkDefaultProviderReadiness("qwen_realtime", qwenItems).ready, true);
});

test("evaluateGatewayGroupStatus handles local embedding and webhook completeness", () => {
  const embGroup = GATEWAY_GROUPS.find((g) => g.id === "embedding_main")!;
  const localEmbMap = buildMap([
    makeItem({ key: "embedding_provider", value: "local", source: "default" }),
    makeItem({ key: "embedding_model", value: null }),
    makeItem({ key: "embedding_api_base", value_type: "url", value: null }),
    makeItem({ key: "embedding_api_key", is_configured: false }),
  ]);
  const localStatus = evaluateGatewayGroupStatus(embGroup, localEmbMap);
  assert.equal(localStatus.configured, true);
  assert.equal(localStatus.ready, true);
  assert.equal(localStatus.badgeText, "本地内置");

  const whGroup = GATEWAY_GROUPS.find((g) => g.id === "media_webhook")!;
  const partialWh = buildMap([
    makeItem({ key: "apimart_webhook_base_url", value_type: "url", value: "https://agent.bahew.com", is_configured: true, source: "database" }),
    makeItem({ key: "apimart_webhook_secrets", value_type: "secret_str_list", is_secret: true, is_configured: false, secret_count: 0 }),
  ]);
  const partialStatus = evaluateGatewayGroupStatus(whGroup, partialWh);
  assert.equal(partialStatus.ready, false);
  assert.equal(partialStatus.badgeText, "配置不完整");
  assert.equal(partialStatus.source, "database");
  assert.equal(partialStatus.sourceLabel, "后台已配置");
  assert.equal(localStatus.source, "default");
  assert.equal(localStatus.sourceLabel, "系统默认");
});

test("buildApimartWebhookCallbackUrl and buildProbePayloadForGroup format accurately", () => {
  assert.equal(
    buildApimartWebhookCallbackUrl("https://agent.bahew.com///"),
    "https://agent.bahew.com/v1/webhooks/media/apimart/callback",
  );
  assert.equal(
    buildApimartWebhookCallbackUrl("", "https://fallback.bahew.com/"),
    "https://fallback.bahew.com/v1/webhooks/media/apimart/callback",
  );
  assert.equal(buildApimartWebhookCallbackUrl("", ""), null);

  const openaiGroup = GATEWAY_GROUPS.find((g) => g.id === "llm_openai")!;
  const itemsByKey = buildMap([
    makeItem({ key: "openai_api_base", value_type: "url", value: "https://saved.example/v1" }),
    makeItem({ key: "openai_api_key", is_configured: true }),
  ]);
  const savedDraft = buildGroupDraftFromSnapshot(openaiGroup, itemsByKey);
  const builtSaved = buildProbePayloadForGroup(openaiGroup, savedDraft, itemsByKey)!;
  assert.equal(builtSaved.usingDraftCredentials, false);
  assert.deepEqual(builtSaved.payload, {
    target: "openai",
    api_base: "https://saved.example/v1",
  });

  const builtOverride = buildProbePayloadForGroup(
    openaiGroup,
    { openai_api_base: "https://draft.example/v1/", openai_api_key: "  sk-draft  " },
    itemsByKey,
  )!;
  assert.equal(builtOverride.usingDraftCredentials, true);
  assert.deepEqual(builtOverride.payload, {
    target: "openai",
    api_base: "https://draft.example/v1",
    api_key: "sk-draft",
  });
});

test("gateway_endpoint_list handles draft cloning, blank api_key preservation, model_map diff, and status badges", () => {
  const imgGroup = GATEWAY_GROUPS.find((g) => g.id === "media_image")!;
  const itemsByKey = buildMap([
    makeItem({ key: "image_gateway_api_key", is_configured: false }),
    makeItem({
      key: "image_gateway_fallbacks",
      category: "media",
      value_type: "gateway_endpoint_list",
      is_secret: true,
      is_configured: true,
      secret_count: 1,
      value: [
        {
          id: "img-bk-1",
          name: "Backup 1",
          gateway_provider: "openai_images",
          api_base: "https://bk1.example/v1",
          priority: 200,
          enabled: true,
          model_map: { "gpt-image-2": "flux-pro" },
          adapter_config: {},
          has_api_key: true,
          masked_api_key: "sk-***99",
        },
      ],
    }),
  ]);

  // Status reflects fallback-only configuration
  const fbOnlyStatus = evaluateGatewayGroupStatus(imgGroup, itemsByKey);
  assert.equal(fbOnlyStatus.configured, true);
  assert.equal(fbOnlyStatus.badgeText, "仅备用 (1)");

  // Primary + fallback shows backup count
  const bothItems = {
    ...itemsByKey,
    image_gateway_api_key: makeItem({ key: "image_gateway_api_key", is_configured: true }),
  };
  const bothStatus = evaluateGatewayGroupStatus(imgGroup, bothItems);
  assert.equal(bothStatus.badgeText, "已配置 (+1 备用)");

  // Unchanged draft produces empty patch
  const draft = buildGroupDraftFromSnapshot(imgGroup, itemsByKey);
  assert.deepEqual(
    computeGatewayPatch(itemsByKey, draft, ["image_gateway_fallbacks"]).changedKeys,
    [],
  );

  // Editing model_map with blank api_key emits patch omitting api_key so backend preserves secret
  const editedDraft = {
    ...draft,
    image_gateway_fallbacks: [
      {
        ...(draft.image_gateway_fallbacks as Array<Record<string, unknown>>)[0],
        model_map: { "gpt-image-2": "flux-pro-v2", "*": "default-img" },
        api_key: "   ",
      },
    ],
  };
  const patch = computeGatewayPatch(itemsByKey, editedDraft, ["image_gateway_fallbacks"]);
  assert.deepEqual(patch.changedKeys, ["image_gateway_fallbacks"]);
  const patchedList = patch.values.image_gateway_fallbacks as Array<Record<string, unknown>>;
  assert.equal(patchedList.length, 1);
  assert.equal("api_key" in patchedList[0], false);
  assert.deepEqual(patchedList[0].model_map, { "*": "default-img", "gpt-image-2": "flux-pro-v2" });
});

test("LLM fallback pools support fallback-only readiness, optional api_base, and empty gateway_provider", () => {
  const oaiGroup = GATEWAY_GROUPS.find((g) => g.id === "llm_openai")!;
  const itemsByKey = buildMap([
    makeItem({ key: "openai_api_key", is_configured: false }),
    makeItem({ key: "openai_api_base", value_type: "url", value: "" }),
    makeItem({ key: "google_api_key", is_configured: false }),
    makeItem({ key: "anthropic_api_key", is_configured: false }),
    makeItem({ key: "deepseek_api_key", is_configured: false }),
    makeItem({ key: "dashscope_api_key", is_configured: false }),
    makeItem({
      key: "openai_api_fallbacks",
      category: "llm",
      value_type: "gateway_endpoint_list",
      is_secret: true,
      is_configured: true,
      secret_count: 1,
      value: [
        {
          id: "oai-gw-1",
          name: "OpenAI Backup",
          gateway_provider: "",
          api_base: "",
          priority: 200,
          enabled: true,
          model_map: { "gpt-5": "gpt-4.1" },
          adapter_config: {},
          has_api_key: true,
          masked_api_key: "sk-***11",
        },
      ],
    }),
  ]);

  assert.equal(checkDefaultProviderReadiness("openai_responses", itemsByKey).ready, true);
  assert.equal(evaluateGatewayGroupStatus(oaiGroup, itemsByKey).badgeText, "仅备用 (1)");

  const draft = buildGroupDraftFromSnapshot(oaiGroup, itemsByKey);
  const firstEntry = (draft.openai_api_fallbacks as Array<Record<string, unknown>>)[0];
  assert.equal(firstEntry.gateway_provider, "");
  assert.equal(firstEntry.api_base, "");
  assert.deepEqual(computeGatewayPatch(itemsByKey, draft, ["openai_api_fallbacks"]).changedKeys, []);
});
