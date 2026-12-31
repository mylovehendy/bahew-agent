import type {
  MediaFallbackGatewayDraft,
  MediaFallbackGatewayItem,
  PlatformGatewaySettingItem,
} from "../types/api";

export type ProbeTarget =
  | "openai"
  | "gemini"
  | "anthropic"
  | "deepseek"
  | "image_gateway"
  | "video_gateway"
  | "embedding"
  | "dashscope"
  | "elevenlabs"
  | "e2b"
  | "alipay"
  | "wechat_pay"
  | "stripe";

export type GatewayCategoryKey =
  | "llm"
  | "media"
  | "embedding"
  | "speech_sandbox"
  | "payment";

export interface GatewayOption {
  value: string;
  label: string;
  description?: string;
}

export interface GatewayGroupDefinition {
  id: string;
  category: GatewayCategoryKey | string;
  title: string;
  subtitle: string;
  keys: string[];
  primarySecretKey?: string;
  baseUrlKey?: string;
  modelKey?: string;
  probeTarget?: ProbeTarget;
  probeBaseKey?: string;
  probeKeyKey?: string;
  probeEmbeddingProviderKey?: string;
  supportsMediaBindingSync?: boolean;
  mediaModality?: "image" | "video";
  providerAliases?: string[];
  isPolicyCard?: boolean;
}

export interface GatewayGroupStatus {
  configured: boolean;
  ready: boolean;
  tone: "success" | "warning" | "default";
  badgeText: string;
  source: "database" | "default";
  sourceLabel: string;
  dbOverrideCount: number;
  latestUpdatedAt: string | null;
}

export interface DefaultProviderReadiness {
  ready: boolean;
  targetGroupId: string | null;
  targetGroupLabel: string | null;
  reason: string;
}

export interface GatewayPatchResult {
  values: Record<string, unknown>;
  changedKeys: string[];
}

export interface ProbePayloadResult {
  payload: {
    target: ProbeTarget;
    api_base?: string;
    api_key?: string;
    embedding_provider?: string;
  };
  usingDraftCredentials: boolean;
}

export const LLM_PROVIDER_OPTIONS: GatewayOption[] = [
  {
    value: "gemini",
    label: "Google Gemini (Native)",
    description: "原生 Gemini API，支持 Live BIDI 实时语音",
  },
  {
    value: "openai_native",
    label: "OpenAI Chat Completions (Native)",
    description: "标准 Chat Completions 协议及兼容网关",
  },
  {
    value: "openai_responses",
    label: "OpenAI Responses API (Native Tools)",
    description: "支持原生 web_search / code_interpreter / MCP",
  },
  {
    value: "azure_openai_responses",
    label: "Azure OpenAI Responses API",
    description: "Azure OpenAI Responses 端点",
  },
  {
    value: "openai",
    label: "OpenAI (LiteLLM)",
    description: "经由 LiteLLM 调用 OpenAI 协议模型",
  },
  {
    value: "anthropic_native",
    label: "Anthropic Claude (Native)",
    description: "原生 Anthropic Messages API",
  },
  {
    value: "anthropic",
    label: "Anthropic Claude (LiteLLM)",
    description: "经由 LiteLLM 调用 Claude 模型",
  },
  {
    value: "deepseek",
    label: "DeepSeek",
    description: "DeepSeek 官方或兼容网关",
  },
  {
    value: "openai_compatible",
    label: "OpenAI-Compatible Custom",
    description: "通用 OpenAI 兼容自定义网关（需配置 Base URL 与 Key）",
  },
  {
    value: "gemma",
    label: "Google Gemma (Gemini API)",
    description: "通过 Gemini API 调用 Gemma 模型",
  },
  {
    value: "gemma3_ollama",
    label: "Gemma 3 (Ollama Local)",
    description: "本地 Ollama 运行，无需云端 API Key",
  },
];

export const PROVIDER_SUGGESTED_MODELS: Record<string, string[]> = {
  gemini: ["gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.0-flash"],
  gemma: ["gemma-3-27b-it", "gemma-3-12b-it"],
  gemma3_ollama: ["gemma3", "gemma3:12b", "gemma3:27b"],
  openai_native: ["gpt-4o", "gpt-4o-mini", "gpt-4.1", "o3-mini"],
  openai_responses: ["gpt-4o", "gpt-4.1", "gpt-5", "o3-mini"],
  azure_openai_responses: ["gpt-4o", "gpt-4.1", "gpt-5"],
  openai: ["gpt-4o", "gpt-4o-mini", "gpt-4.1"],
  anthropic_native: ["claude-sonnet-4-20250514", "claude-3-7-sonnet-latest"],
  anthropic: ["claude-sonnet-4-20250514", "claude-3-5-haiku-latest"],
  deepseek: ["deepseek-chat", "deepseek-reasoner"],
  openai_compatible: [],
};

export const REASONING_EFFORT_OPTIONS: GatewayOption[] = [
  { value: "none", label: "none · 关闭推理思考" },
  { value: "minimal", label: "minimal · 极低开销" },
  { value: "low", label: "low · 低强度（推荐默认）" },
  { value: "medium", label: "medium · 中等强度" },
  { value: "high", label: "high · 高强度推理" },
  { value: "xhigh", label: "xhigh · 最高强度" },
];

export const REASONING_SUMMARY_OPTIONS: GatewayOption[] = [
  { value: "auto", label: "auto · 自动决定摘要策略" },
  { value: "concise", label: "concise · 简洁摘要（推荐）" },
  { value: "detailed", label: "detailed · 详细推理摘要" },
];

export const EMBEDDING_PROVIDER_OPTIONS: GatewayOption[] = [
  {
    value: "local",
    label: "local · 本地内置哈希向量（无需密钥）",
    description: "零外部依赖，适合本地开发或低成本部署",
  },
  {
    value: "gemini",
    label: "gemini · Google Gemini Embedding",
    description: "默认复用 Google Gemini 网关与密钥",
  },
  {
    value: "openai",
    label: "openai · OpenAI Embedding",
    description: "默认复用 OpenAI 网关与密钥",
  },
  {
    value: "openai_compatible",
    label: "openai_compatible · 兼容网关 Embedding",
    description: "如硅基流动、vLLM 等 OpenAI 兼容 /embeddings 端点",
  },
  {
    value: "litellm",
    label: "litellm · LiteLLM 统一嵌入",
    description: "经由 LiteLLM 路由到任意 Embedding 模型",
  },
];

export const DEFAULT_GATEWAY_ENDPOINTS: Record<string, string> = {
  openai_api_base: "https://api.openai.com/v1",
  google_api_base: "https://generativelanguage.googleapis.com",
  anthropic_api_base: "https://api.anthropic.com",
  deepseek_api_base: "https://api.deepseek.com/v1",
  embedding_api_base: "https://api.openai.com/v1",
  dashscope_api_base: "https://dashscope.aliyuncs.com/compatible-mode/v1",
};

export const CATEGORY_LABELS: Record<string, string> = {
  llm: "语言模型",
  media: "媒体生成",
  embedding: "向量嵌入",
  speech_sandbox: "语音与沙箱",
  payment: "支付网关",
};

export const GATEWAY_GROUPS: GatewayGroupDefinition[] = [
  {
    id: "llm_defaults",
    category: "llm",
    title: "默认语言模型与推理策略",
    subtitle: "应用未配置私有 BYOK 时使用的平台默认模型路由与熔断冷却",
    keys: [
      "default_model_provider",
      "default_model_name",
      "default_reasoning_effort",
      "default_reasoning_summary",
      "llm_gateway_cooldown_seconds",
    ],
    modelKey: "default_model_name",
    isPolicyCard: true,
  },
  {
    id: "llm_openai",
    category: "llm",
    title: "OpenAI / 兼容网关",
    subtitle: "Chat Completions、Responses 与多网关容灾备用池",
    keys: ["openai_api_base", "openai_api_key", "openai_api_fallbacks"],
    primarySecretKey: "openai_api_key",
    baseUrlKey: "openai_api_base",
    probeTarget: "openai",
    probeBaseKey: "openai_api_base",
    probeKeyKey: "openai_api_key",
    providerAliases: [
      "openai",
      "openai_native",
      "openai_responses",
      "azure_openai_responses",
      "openai_compatible",
      "openai_realtime",
    ],
  },
  {
    id: "llm_gemini",
    category: "llm",
    title: "Google Gemini 网关",
    subtitle: "Gemini / Gemma 对话、Live BIDI 与多网关容灾备用池",
    keys: ["google_api_base", "google_api_key", "google_api_fallbacks"],
    primarySecretKey: "google_api_key",
    baseUrlKey: "google_api_base",
    probeTarget: "gemini",
    probeBaseKey: "google_api_base",
    probeKeyKey: "google_api_key",
    providerAliases: ["gemini", "gemma"],
  },
  {
    id: "llm_anthropic",
    category: "llm",
    title: "Anthropic Claude 网关",
    subtitle: "Claude 原生 Messages API、LiteLLM 与多网关容灾备用池",
    keys: ["anthropic_api_base", "anthropic_api_key", "anthropic_api_fallbacks"],
    primarySecretKey: "anthropic_api_key",
    baseUrlKey: "anthropic_api_base",
    probeTarget: "anthropic",
    probeBaseKey: "anthropic_api_base",
    probeKeyKey: "anthropic_api_key",
    providerAliases: ["anthropic", "anthropic_native"],
  },
  {
    id: "llm_deepseek",
    category: "llm",
    title: "DeepSeek 网关",
    subtitle: "DeepSeek Chat / Reasoner 与多网关容灾备用池",
    keys: ["deepseek_api_base", "deepseek_api_key", "deepseek_api_fallbacks"],
    primarySecretKey: "deepseek_api_key",
    baseUrlKey: "deepseek_api_base",
    probeTarget: "deepseek",
    probeBaseKey: "deepseek_api_base",
    probeKeyKey: "deepseek_api_key",
    providerAliases: ["deepseek"],
  },
  {
    id: "media_image",
    category: "media",
    title: "内置图片生成网关",
    subtitle: "OpenAI Images 主备网关容灾池、默认模型与请求超时",
    keys: [
      "image_gateway_base_url",
      "image_gateway_api_key",
      "default_image_model",
      "image_request_timeout_seconds",
      "image_gateway_fallbacks",
    ],
    primarySecretKey: "image_gateway_api_key",
    baseUrlKey: "image_gateway_base_url",
    modelKey: "default_image_model",
    probeTarget: "image_gateway",
    probeBaseKey: "image_gateway_base_url",
    probeKeyKey: "image_gateway_api_key",
    supportsMediaBindingSync: true,
    mediaModality: "image",
  },
  {
    id: "media_video",
    category: "media",
    title: "内置视频生成网关",
    subtitle: "异步视频主备网关容灾池、默认模型与轮询/总超时策略",
    keys: [
      "video_gateway_base_url",
      "video_gateway_api_key",
      "default_video_model",
      "media_task_poll_interval_seconds",
      "media_task_timeout_seconds",
      "video_gateway_fallbacks",
    ],
    primarySecretKey: "video_gateway_api_key",
    baseUrlKey: "video_gateway_base_url",
    modelKey: "default_video_model",
    probeTarget: "video_gateway",
    probeBaseKey: "video_gateway_base_url",
    probeKeyKey: "video_gateway_api_key",
    supportsMediaBindingSync: true,
    mediaModality: "video",
  },
  {
    id: "media_webhook",
    category: "media",
    title: "媒体异步回调与熔断策略",
    subtitle: "视频异步任务回调签名与媒体多网关故障冷却配置",
    keys: [
      "apimart_webhook_base_url",
      "apimart_webhook_secrets",
      "media_gateway_cooldown_seconds",
    ],
    primarySecretKey: "apimart_webhook_secrets",
    baseUrlKey: "apimart_webhook_base_url",
    isPolicyCard: true,
  },
  {
    id: "embedding_main",
    category: "embedding",
    title: "向量嵌入服务（记忆 & RAG）",
    subtitle: "长期记忆检索与知识库文档向量化服务",
    keys: [
      "embedding_provider",
      "embedding_model",
      "embedding_api_base",
      "embedding_api_key",
    ],
    primarySecretKey: "embedding_api_key",
    baseUrlKey: "embedding_api_base",
    modelKey: "embedding_model",
    probeTarget: "embedding",
    probeBaseKey: "embedding_api_base",
    probeKeyKey: "embedding_api_key",
    probeEmbeddingProviderKey: "embedding_provider",
  },
  {
    id: "speech_dashscope",
    category: "speech_sandbox",
    title: "阿里云 DashScope",
    subtitle: "通义千问 Omni 实时语音 WebSocket / 兼容接口",
    keys: ["dashscope_api_base", "dashscope_api_key"],
    primarySecretKey: "dashscope_api_key",
    baseUrlKey: "dashscope_api_base",
    probeTarget: "dashscope",
    probeBaseKey: "dashscope_api_base",
    probeKeyKey: "dashscope_api_key",
    providerAliases: ["qwen_realtime"],
  },
  {
    id: "speech_elevenlabs",
    category: "speech_sandbox",
    title: "ElevenLabs 实时 STT / TTS",
    subtitle: "级联实时语音转写与语音合成凭据",
    keys: ["elevenlabs_api_key"],
    primarySecretKey: "elevenlabs_api_key",
    probeTarget: "elevenlabs",
    probeKeyKey: "elevenlabs_api_key",
  },
  {
    id: "sandbox_e2b",
    category: "speech_sandbox",
    title: "E2B 代码沙箱执行环境",
    subtitle: "平台默认远程安全代码沙箱 API Key",
    keys: ["e2b_api_key"],
    primarySecretKey: "e2b_api_key",
    probeTarget: "e2b",
    probeKeyKey: "e2b_api_key",
  },
  {
    id: "payment_general",
    category: "payment",
    title: "支付通用参数与汇率",
    subtitle: "公网回调基址、USD/CNY 折算汇率与订单过期时间",
    keys: [
      "billing_checkout_base_url",
      "billing_usd_cny_rate",
      "billing_order_expire_minutes",
    ],
    baseUrlKey: "billing_checkout_base_url",
    isPolicyCard: true,
  },
  {
    id: "payment_alipay",
    category: "payment",
    title: "支付宝支付（RSA2 电脑网站）",
    subtitle: "配置支付宝 AppID、网关地址、应用私钥与支付宝公钥",
    keys: [
      "alipay_enabled",
      "alipay_app_id",
      "alipay_gateway_url",
      "alipay_seller_id",
      "alipay_app_private_key",
      "alipay_public_key",
    ],
    primarySecretKey: "alipay_app_private_key",
    baseUrlKey: "alipay_gateway_url",
    probeTarget: "alipay",
  },
  {
    id: "payment_wechat",
    category: "payment",
    title: "微信支付 v3（Native 扫码）",
    subtitle: "配置 AppID、商户号、API v3 密钥与商户/平台证书",
    keys: [
      "wechat_pay_enabled",
      "wechat_pay_app_id",
      "wechat_pay_mch_id",
      "wechat_pay_gateway_url",
      "wechat_pay_merchant_certificate_serial_no",
      "wechat_pay_merchant_private_key",
      "wechat_pay_api_v3_key",
      "wechat_pay_platform_certificate_serial_no",
      "wechat_pay_platform_public_key",
    ],
    primarySecretKey: "wechat_pay_api_v3_key",
    baseUrlKey: "wechat_pay_gateway_url",
    probeTarget: "wechat_pay",
  },
  {
    id: "payment_stripe",
    category: "payment",
    title: "Stripe Checkout（国际卡 / 钱包）",
    subtitle: "支持国际信用卡，可选同步开启 Alipay / WeChat Pay（留空回退 .env）",
    keys: [
      "stripe_secret_key",
      "stripe_webhook_secret",
      "stripe_allow_cn_wallets",
    ],
    primarySecretKey: "stripe_secret_key",
    probeTarget: "stripe",
    probeKeyKey: "stripe_secret_key",
  },
];

export function normalizeProviderName(provider?: string | null): string {
  return (provider ?? "").trim().toLowerCase().replace(/-/g, "_");
}

export function buildGatewayGroupsWithFallback(
  items: PlatformGatewaySettingItem[],
): GatewayGroupDefinition[] {
  const registered = new Set<string>();
  for (const g of GATEWAY_GROUPS) {
    for (const k of g.keys) {
      registered.add(k);
    }
  }
  const extraByCategory = new Map<string, string[]>();
  for (const item of items) {
    if (!registered.has(item.key)) {
      const cat = item.category || "llm";
      const list = extraByCategory.get(cat) ?? [];
      list.push(item.key);
      extraByCategory.set(cat, list);
    }
  }
  if (extraByCategory.size === 0) {
    return GATEWAY_GROUPS;
  }
  const fallbackGroups: GatewayGroupDefinition[] = [];
  for (const [category, keys] of extraByCategory.entries()) {
    fallbackGroups.push({
      id: `extra_${category}`,
      category,
      title: `其他 ${CATEGORY_LABELS[category] ?? category} 配置`,
      subtitle: "后端新增且尚未归入预设卡片的配置项",
      keys,
      isPolicyCard: true,
    });
  }
  return [...GATEWAY_GROUPS, ...fallbackGroups];
}

export function cloneFallbackItemsToDrafts(
  value: unknown,
): MediaFallbackGatewayDraft[] {
  if (!Array.isArray(value)) return [];
  return value
    .filter((item): item is MediaFallbackGatewayItem => Boolean(item && typeof item === "object"))
    .map((item) => {
      const adapterCfg =
        item.adapter_config && typeof item.adapter_config === "object"
          ? { ...item.adapter_config }
          : {};
      return {
        id: String(item.id || ""),
        name: String(item.name || item.id || ""),
        gateway_provider: String(item.gateway_provider ?? ""),
        api_base: String(item.api_base || ""),
        api_key: "",
        priority: Number(item.priority ?? 200),
        enabled: item.enabled !== false,
        model_map:
          item.model_map && typeof item.model_map === "object" ? { ...item.model_map } : {},
        adapter_config: adapterCfg,
        adapter_config_text:
          Object.keys(adapterCfg).length > 0 ? JSON.stringify(adapterCfg, null, 2) : "",
        has_api_key: Boolean(item.has_api_key),
        masked_api_key: item.masked_api_key ?? null,
      };
    });
}

function normalizeModelMap(raw: unknown): Record<string, string> {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return {};
  const entries = Object.entries(raw as Record<string, unknown>)
    .map(([k, v]) => [k.trim(), typeof v === "string" ? v.trim() : String(v ?? "").trim()] as const)
    .filter(([k, v]) => Boolean(k && v))
    .sort(([a], [b]) => a.localeCompare(b));
  return Object.fromEntries(entries);
}

function stableStringify(value: unknown): string {
  if (Array.isArray(value)) {
    return `[${value.map((v) => stableStringify(v)).join(",")}]`;
  }
  if (value && typeof value === "object") {
    const sorted = Object.keys(value as Record<string, unknown>)
      .sort()
      .map((k) => `${JSON.stringify(k)}:${stableStringify((value as Record<string, unknown>)[k])}`);
    return `{${sorted.join(",")}}`;
  }
  return JSON.stringify(value);
}

function serializeFallbackDraftForCompare(entry: Partial<MediaFallbackGatewayDraft>) {
  return {
    id: String(entry.id || "").trim(),
    name: String(entry.name || "").trim(),
    gateway_provider: String(entry.gateway_provider || "").trim().toLowerCase(),
    api_base: String(entry.api_base || "").trim().replace(/\/+$/, ""),
    priority: Number(entry.priority ?? 200),
    enabled: entry.enabled !== false,
    model_map: normalizeModelMap(entry.model_map),
    adapter_config: entry.adapter_config ?? {},
  };
}

function serializeFallbackDraftForPayload(entry: MediaFallbackGatewayDraft): Record<string, unknown> {
  const out: Record<string, unknown> = {
    id: String(entry.id || "").trim(),
    name: String(entry.name || "").trim() || String(entry.id || "").trim(),
    gateway_provider: String(entry.gateway_provider || "").trim().toLowerCase(),
    api_base: String(entry.api_base || "").trim().replace(/\/+$/, ""),
    priority: Number(entry.priority ?? 200),
    enabled: entry.enabled !== false,
    model_map: normalizeModelMap(entry.model_map),
    adapter_config: entry.adapter_config ?? {},
  };
  const trimmedKey = typeof entry.api_key === "string" ? entry.api_key.trim() : "";
  if (trimmedKey) {
    out.api_key = trimmedKey;
  }
  return out;
}

export function buildGroupDraftFromSnapshot(
  group: GatewayGroupDefinition,
  itemsByKey: Record<string, PlatformGatewaySettingItem>,
): Record<string, unknown> {
  const draft: Record<string, unknown> = {};
  for (const key of group.keys) {
    const item = itemsByKey[key];
    if (!item) continue;
    if (item.value_type === "gateway_endpoint_list") {
      draft[key] = cloneFallbackItemsToDrafts(item.value);
    } else if (item.is_secret) {
      draft[key] = "";
    } else {
      draft[key] = item.value ?? undefined;
    }
  }
  return draft;
}

function normalizeSecretList(raw: string): string[] {
  const parts = raw
    .split(/[\n,]/)
    .map((s) => s.trim())
    .filter(Boolean);
  const seen = new Set<string>();
  const deduped: string[] = [];
  for (const p of parts) {
    if (!seen.has(p)) {
      seen.add(p);
      deduped.push(p);
    }
  }
  return deduped;
}

export function computeGatewayPatch(
  itemsByKey: Record<string, PlatformGatewaySettingItem>,
  draftValues: Record<string, unknown>,
  scopeKeys: string[],
): GatewayPatchResult {
  const values: Record<string, unknown> = {};
  const changedKeys: string[] = [];

  for (const key of scopeKeys) {
    if (!Object.prototype.hasOwnProperty.call(draftValues, key)) {
      continue;
    }
    const item = itemsByKey[key];
    if (!item) {
      continue;
    }
    const raw = draftValues[key];

    if (item.value_type === "gateway_endpoint_list") {
      const nextEntries = Array.isArray(raw) ? (raw as MediaFallbackGatewayDraft[]) : [];
      const prevEntries = cloneFallbackItemsToDrafts(item.value);
      const hasNewSecret = nextEntries.some(
        (e) => typeof e.api_key === "string" && e.api_key.trim().length > 0,
      );
      const nextNorm = nextEntries.map(serializeFallbackDraftForCompare);
      const prevNorm = prevEntries.map(serializeFallbackDraftForCompare);
      if (hasNewSecret || stableStringify(nextNorm) !== stableStringify(prevNorm)) {
        values[key] = nextEntries.map(serializeFallbackDraftForPayload);
        changedKeys.push(key);
      }
      continue;
    }

    if (item.is_secret) {
      if (typeof raw !== "string") continue;
      const trimmed = raw.trim();
      if (!trimmed) continue;
      if (item.value_type === "secret_str_list") {
        const list = normalizeSecretList(trimmed);
        if (list.length === 0) continue;
        values[key] = list;
        changedKeys.push(key);
      } else {
        values[key] = trimmed;
        changedKeys.push(key);
      }
      continue;
    }

    if (item.value_type === "int" || item.value_type === "float") {
      const nextNum =
        raw === undefined || raw === null || raw === "" ? null : Number(raw);
      const prevNum =
        item.value === undefined || item.value === null || item.value === ""
          ? null
          : Number(item.value);
      if (nextNum !== prevNum) {
        values[key] = nextNum;
        changedKeys.push(key);
      }
      continue;
    }

    if (item.value_type === "url") {
      const nextUrl =
        typeof raw === "string" ? raw.trim().replace(/\/+$/, "") : "";
      const prevUrl =
        typeof item.value === "string"
          ? item.value.trim().replace(/\/+$/, "")
          : "";
      if (nextUrl !== prevUrl) {
        values[key] = nextUrl || null;
        changedKeys.push(key);
      }
      continue;
    }

    // str | optional_str
    const nextStr = typeof raw === "string" ? raw.trim() : "";
    const prevStr = typeof item.value === "string" ? item.value.trim() : "";
    if (nextStr !== prevStr) {
      values[key] = nextStr ? nextStr : item.required ? "" : null;
      changedKeys.push(key);
    }
  }

  return { values, changedKeys };
}

export function mergeSnapshotIntoDraft(
  prevDraft: Record<string, unknown>,
  dirtyKeys: ReadonlySet<string>,
  nextItemsByKey: Record<string, PlatformGatewaySettingItem>,
  refreshKeys: readonly string[],
): Record<string, unknown> {
  const refreshSet = new Set(refreshKeys);
  const next: Record<string, unknown> = { ...prevDraft };

  for (const key of Object.keys(prevDraft)) {
    const item = nextItemsByKey[key];
    if (!item) continue;
    if (refreshSet.has(key) || !dirtyKeys.has(key)) {
      if (item.value_type === "gateway_endpoint_list") {
        next[key] = cloneFallbackItemsToDrafts(item.value);
      } else {
        next[key] = item.is_secret ? "" : (item.value ?? undefined);
      }
    }
  }

  for (const key of refreshSet) {
    if (!Object.prototype.hasOwnProperty.call(next, key)) {
      const item = nextItemsByKey[key];
      if (!item) continue;
      if (item.value_type === "gateway_endpoint_list") {
        next[key] = cloneFallbackItemsToDrafts(item.value);
      } else {
        next[key] = item.is_secret ? "" : (item.value ?? undefined);
      }
    }
  }

  return next;
}

export function findGroupIdForProvider(provider?: string | null): string | null {
  const norm = normalizeProviderName(provider);
  if (!norm) return null;
  for (const g of GATEWAY_GROUPS) {
    if (g.providerAliases?.includes(norm)) {
      return g.id;
    }
  }
  return null;
}

export function checkDefaultProviderReadiness(
  provider: string | null | undefined,
  itemsByKey: Record<string, PlatformGatewaySettingItem>,
): DefaultProviderReadiness {
  const p = normalizeProviderName(provider);
  const hasKey = (k: string) => Boolean(itemsByKey[k]?.is_configured);
  const hasEnabledFallback = (k: string) => {
    const val = itemsByKey[k]?.value;
    if (!Array.isArray(val)) return false;
    return val.some(
      (entry) =>
        entry &&
        typeof entry === "object" &&
        (entry as MediaFallbackGatewayItem).enabled !== false &&
        Boolean((entry as MediaFallbackGatewayItem).has_api_key),
    );
  };
  const getBase = (k: string) =>
    typeof itemsByKey[k]?.value === "string"
      ? (itemsByKey[k].value as string).trim()
      : "";

  if (!p) {
    return {
      ready: false,
      targetGroupId: "llm_defaults",
      targetGroupLabel: "默认语言模型与推理策略",
      reason: "尚未设置默认 Provider",
    };
  }

  if (p === "gemma3_ollama") {
    return {
      ready: true,
      targetGroupId: null,
      targetGroupLabel: null,
      reason: "本地 Ollama 运行，无需云端 API Key",
    };
  }

  if (p === "gemini" || p === "gemma") {
    const ok = hasKey("google_api_key") || hasEnabledFallback("google_api_fallbacks");
    return {
      ready: ok,
      targetGroupId: "llm_gemini",
      targetGroupLabel: "Google Gemini 网关",
      reason: ok ? "Google Gemini 密钥已就绪" : "缺少 Google Gemini API Key",
    };
  }

  if (
    p === "openai" ||
    p === "openai_native" ||
    p === "openai_responses" ||
    p === "azure_openai_responses" ||
    p === "openai_realtime"
  ) {
    const ok = hasKey("openai_api_key") || hasEnabledFallback("openai_api_fallbacks");
    return {
      ready: ok,
      targetGroupId: "llm_openai",
      targetGroupLabel: "OpenAI / 兼容网关",
      reason: ok ? "OpenAI / 兼容网关密钥已就绪" : "缺少 OpenAI / 兼容网关 API Key",
    };
  }

  if (p === "qwen_realtime") {
    const ok = hasKey("dashscope_api_key");
    return {
      ready: ok,
      targetGroupId: "speech_dashscope",
      targetGroupLabel: "阿里云 DashScope",
      reason: ok ? "DashScope 密钥已就绪" : "缺少 DashScope API Key",
    };
  }

  if (p === "anthropic" || p === "anthropic_native") {
    const ok = hasKey("anthropic_api_key") || hasEnabledFallback("anthropic_api_fallbacks");
    return {
      ready: ok,
      targetGroupId: "llm_anthropic",
      targetGroupLabel: "Anthropic Claude 网关",
      reason: ok ? "Anthropic 密钥已就绪" : "缺少 Anthropic Claude API Key",
    };
  }

  if (p === "deepseek") {
    const viaOpenAiBase =
      hasKey("openai_api_key") &&
      getBase("openai_api_base").toLowerCase().includes("deepseek");
    const ok =
      hasKey("deepseek_api_key") ||
      viaOpenAiBase ||
      hasEnabledFallback("deepseek_api_fallbacks");
    return {
      ready: ok,
      targetGroupId: "llm_deepseek",
      targetGroupLabel: "DeepSeek 网关",
      reason: ok
        ? viaOpenAiBase && !hasKey("deepseek_api_key")
          ? "已复用 OpenAI 兼容网关中的 DeepSeek 配置"
          : "DeepSeek 密钥已就绪"
        : "缺少 DeepSeek API Key",
    };
  }

  // Fallback mirrors model_router.py::platform_has_provider_key
  const ok =
    (hasKey("openai_api_key") && Boolean(getBase("openai_api_base"))) ||
    hasEnabledFallback("openai_api_fallbacks");
  return {
    ready: ok,
    targetGroupId: "llm_openai",
    targetGroupLabel: "OpenAI / 兼容网关",
    reason: ok
      ? "将通过 OpenAI 兼容网关（Base URL + Key）路由"
      : "自定义/兼容 Provider 需要同时配置 OpenAI Base URL 与 API Key",
  };
}

export function evaluateGatewayGroupStatus(
  group: GatewayGroupDefinition,
  itemsByKey: Record<string, PlatformGatewaySettingItem>,
): GatewayGroupStatus {
  let dbOverrideCount = 0;
  let latestUpdatedAt: string | null = null;

  for (const key of group.keys) {
    const item = itemsByKey[key];
    if (!item) continue;
    if (item.source === "database") dbOverrideCount += 1;
    if (item.updated_at && (!latestUpdatedAt || item.updated_at > latestUpdatedAt)) {
      latestUpdatedAt = item.updated_at;
    }
  }

  const source: GatewayGroupStatus["source"] = dbOverrideCount > 0 ? "database" : "default";
  const sourceLabel = dbOverrideCount > 0 ? "后台已配置" : "系统默认";

  if (group.id === "llm_defaults") {
    const provider = String(itemsByKey["default_model_provider"]?.value ?? "").trim();
    const model = String(itemsByKey["default_model_name"]?.value ?? "").trim();
    const readiness = checkDefaultProviderReadiness(provider, itemsByKey);
    const hasDefaults = Boolean(provider && model);
    if (!hasDefaults) {
      return {
        configured: false,
        ready: false,
        tone: "warning",
        badgeText: "未设默认模型",
        source,
        sourceLabel,
        dbOverrideCount,
        latestUpdatedAt,
      };
    }
    return {
      configured: true,
      ready: readiness.ready,
      tone: readiness.ready ? "success" : "warning",
      badgeText: readiness.ready ? "已就绪" : "缺对应密钥",
      source,
      sourceLabel,
      dbOverrideCount,
      latestUpdatedAt,
    };
  }

  if (group.id === "embedding_main") {
    const embProvider = String(
      itemsByKey["embedding_provider"]?.value ?? "local",
    )
      .trim()
      .toLowerCase();
    if (embProvider === "local") {
      return {
        configured: true,
        ready: true,
        tone: "success",
        badgeText: "本地内置",
        source,
        sourceLabel,
        dbOverrideCount,
        latestUpdatedAt,
      };
    }
    const hasDirectKey = Boolean(itemsByKey["embedding_api_key"]?.is_configured);
    const hasFallbackKey =
      embProvider === "gemini"
        ? Boolean(itemsByKey["google_api_key"]?.is_configured)
        : Boolean(itemsByKey["openai_api_key"]?.is_configured);
    const ok = hasDirectKey || hasFallbackKey;
    return {
      configured: ok,
      ready: ok,
      tone: ok ? "success" : "warning",
      badgeText: hasDirectKey
        ? "已配置"
        : hasFallbackKey
          ? "复用平台密钥"
          : "缺少密钥",
      source,
      sourceLabel,
      dbOverrideCount,
      latestUpdatedAt,
    };
  }

  if (group.id === "media_webhook") {
    const hasBase = Boolean(itemsByKey["apimart_webhook_base_url"]?.is_configured);
    const secretCount = itemsByKey["apimart_webhook_secrets"]?.secret_count ?? 0;
    if (hasBase && secretCount > 0) {
      return {
        configured: true,
        ready: true,
        tone: "success",
        badgeText: `已启用 (${secretCount} 密钥)`,
        source,
        sourceLabel,
        dbOverrideCount,
        latestUpdatedAt,
      };
    }
    if (hasBase || secretCount > 0) {
      return {
        configured: true,
        ready: false,
        tone: "warning",
        badgeText: "配置不完整",
        source,
        sourceLabel,
        dbOverrideCount,
        latestUpdatedAt,
      };
    }
    return {
      configured: false,
      ready: false,
      tone: "default",
      badgeText: "未配置",
      source,
      sourceLabel,
      dbOverrideCount,
      latestUpdatedAt,
    };
  }

  const fallbackKeyByGroupId: Record<string, string> = {
    media_image: "image_gateway_fallbacks",
    media_video: "video_gateway_fallbacks",
    llm_openai: "openai_api_fallbacks",
    llm_gemini: "google_api_fallbacks",
    llm_anthropic: "anthropic_api_fallbacks",
    llm_deepseek: "deepseek_api_fallbacks",
  };
  if (fallbackKeyByGroupId[group.id]) {
    const primaryConfigured = Boolean(
      group.primarySecretKey && itemsByKey[group.primarySecretKey]?.is_configured,
    );
    const fbKey = fallbackKeyByGroupId[group.id];
    const fbList = Array.isArray(itemsByKey[fbKey]?.value)
      ? (itemsByKey[fbKey].value as MediaFallbackGatewayItem[])
      : [];
    const enabledFallbackCount = fbList.filter((e) => e.enabled !== false && e.has_api_key).length;
    const configured = primaryConfigured || enabledFallbackCount > 0;
    const badgeText = primaryConfigured
      ? enabledFallbackCount > 0
        ? `已配置 (+${enabledFallbackCount} 备用)`
        : "已配置"
      : enabledFallbackCount > 0
        ? `仅备用 (${enabledFallbackCount})`
        : "未配置";
    return {
      configured,
      ready: configured,
      tone: configured ? (primaryConfigured ? "success" : "warning") : "default",
      badgeText,
      source,
      sourceLabel,
      dbOverrideCount,
      latestUpdatedAt,
    };
  }

  if (group.primarySecretKey) {
    const configured = Boolean(itemsByKey[group.primarySecretKey]?.is_configured);
    return {
      configured,
      ready: configured,
      tone: configured ? "success" : "default",
      badgeText: configured ? "已配置" : "未配置",
      source,
      sourceLabel,
      dbOverrideCount,
      latestUpdatedAt,
    };
  }

  const anyConfigured = group.keys.some((k) => Boolean(itemsByKey[k]?.is_configured));
  return {
    configured: anyConfigured,
    ready: anyConfigured,
    tone: anyConfigured ? "success" : "default",
    badgeText: anyConfigured ? "已配置" : "未配置",
    source,
    sourceLabel,
    dbOverrideCount,
    latestUpdatedAt,
  };
}

export function buildApimartWebhookCallbackUrl(
  baseUrl?: string | null,
  fallbackOrigin?: string | null,
): string | null {
  const raw = (baseUrl ?? "").trim() || (fallbackOrigin ?? "").trim();
  if (!raw) return null;
  const cleaned = raw.replace(/\/+$/, "");
  return `${cleaned}/v1/webhooks/media/apimart/callback`;
}

export function buildPaymentWebhookUrl(
  provider: "alipay" | "wechat_pay",
  baseUrl?: string | null,
  fallbackOrigin?: string | null,
): string | null {
  const raw = (baseUrl ?? "").trim() || (fallbackOrigin ?? "").trim();
  if (!raw) return null;
  const cleaned = raw.replace(/\/+$/, "");
  const suffix =
    provider === "alipay"
      ? "/v1/billing/webhooks/alipay"
      : "/v1/billing/webhooks/wechat";
  return `${cleaned}${suffix}`;
}

export function buildProbePayloadForGroup(
  group: GatewayGroupDefinition,
  draftValues: Record<string, unknown>,
  itemsByKey: Record<string, PlatformGatewaySettingItem>,
): ProbePayloadResult | null {
  if (!group.probeTarget) return null;

  let usingDraftCredentials = false;
  let apiBase: string | undefined;
  let apiKey: string | undefined;
  let embeddingProvider: string | undefined;

  if (group.probeBaseKey) {
    if (Object.prototype.hasOwnProperty.call(draftValues, group.probeBaseKey)) {
      const draftBase =
        typeof draftValues[group.probeBaseKey] === "string"
          ? (draftValues[group.probeBaseKey] as string).trim().replace(/\/+$/, "")
          : "";
      const savedBase =
        typeof itemsByKey[group.probeBaseKey]?.value === "string"
          ? (itemsByKey[group.probeBaseKey].value as string).trim().replace(/\/+$/, "")
          : "";
      if (draftBase) {
        apiBase = draftBase;
      }
      if (draftBase !== savedBase) {
        usingDraftCredentials = true;
      }
    }
  }

  if (group.probeKeyKey) {
    const draftKey =
      typeof draftValues[group.probeKeyKey] === "string"
        ? (draftValues[group.probeKeyKey] as string).trim()
        : "";
    if (draftKey) {
      apiKey = draftKey;
      usingDraftCredentials = true;
    }
  }

  if (group.probeEmbeddingProviderKey) {
    const draftProv =
      typeof draftValues[group.probeEmbeddingProviderKey] === "string"
        ? (draftValues[group.probeEmbeddingProviderKey] as string).trim()
        : "";
    const savedProv =
      typeof itemsByKey[group.probeEmbeddingProviderKey]?.value === "string"
        ? (itemsByKey[group.probeEmbeddingProviderKey].value as string).trim()
        : "";
    if (draftProv) {
      embeddingProvider = draftProv;
      if (draftProv !== savedProv) {
        usingDraftCredentials = true;
      }
    } else if (savedProv) {
      embeddingProvider = savedProv;
    }
  }

  const payload: ProbePayloadResult["payload"] = {
    target: group.probeTarget,
  };
  if (apiBase) payload.api_base = apiBase;
  if (apiKey) payload.api_key = apiKey;
  if (embeddingProvider) payload.embedding_provider = embeddingProvider;

  return { payload, usingDraftCredentials };
}
