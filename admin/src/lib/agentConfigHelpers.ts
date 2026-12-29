export interface SelectOption {
  label: string;
  value: string;
}

export interface SelectOptionGroup {
  label: string;
  options: SelectOption[];
}

export const BUILTIN_TOOL_GROUPS: SelectOptionGroup[] = [
  {
    label: "Provider 原生 / 联网搜索与代码",
    options: [
      { label: "web_search（联网搜索 · OpenAI Responses / Gemini）", value: "web_search" },
      { label: "code_interpreter（代码解释器 · OpenAI Responses）", value: "code_interpreter" },
      { label: "google_search（Google 搜索 · Gemini）", value: "google_search" },
      { label: "google_search_multi（Google 多工具搜索 · Gemini）", value: "google_search_multi" },
      { label: "enterprise_web_search（企业联网搜索）", value: "enterprise_web_search" },
      { label: "url_context（网页 URL 上下文读取）", value: "url_context" },
      { label: "google_maps_grounding（Google 地图接地）", value: "google_maps_grounding" },
      { label: "load_web_page（抓取网页内容）", value: "load_web_page" },
    ],
  },
  {
    label: "基础、记忆与工件",
    options: [
      { label: "get_current_time（获取当前 UTC 时间）", value: "get_current_time" },
      { label: "calculate_math（安全数学计算）", value: "calculate_math" },
      { label: "preload_memory（预加载长期记忆）", value: "preload_memory" },
      { label: "load_memory（按需检索长期记忆）", value: "load_memory" },
      { label: "load_artifacts（读取会话工件）", value: "load_artifacts" },
    ],
  },
  {
    label: "多模态生成与长任务",
    options: [
      { label: "generate_image（图像生成）", value: "generate_image" },
      { label: "generate_video（视频生成 · 长任务）", value: "generate_video" },
      { label: "start_long_running_export（异步导出任务）", value: "start_long_running_export" },
    ],
  },
  {
    label: "人工确认 (HITL) 与流程控制",
    options: [
      { label: "request_input（请求用户输入）", value: "request_input" },
      { label: "get_user_choice（让用户单选/多选）", value: "get_user_choice" },
      { label: "request_sensitive_action_approval（敏感操作审批）", value: "request_sensitive_action_approval" },
      { label: "exit_loop（退出循环工作流）", value: "exit_loop" },
      { label: "stop_streaming（停止流式工具）", value: "stop_streaming" },
    ],
  },
  {
    label: "多 Agent 协作、子代理与顾问",
    options: [
      { label: "spawn_subagent（动态派生子代理）", value: "spawn_subagent" },
      { label: "call_registered_agent（调用已注册 Agent）", value: "call_registered_agent" },
      { label: "list_registered_agents（列出已注册 Agent）", value: "list_registered_agents" },
      { label: "subagent_list（列出子代理）", value: "subagent_list" },
      { label: "subagent_status（查询子代理状态）", value: "subagent_status" },
      { label: "subagent_wait（等待子代理完成）", value: "subagent_wait" },
      { label: "subagent_cancel（取消子代理）", value: "subagent_cancel" },
      { label: "ask_parent（子代理询问父代理）", value: "ask_parent" },
      { label: "transfer_to_agent（转移给其他 Agent）", value: "transfer_to_agent" },
      { label: "model_consult（顾问模型会诊）", value: "model_consult" },
    ],
  },
];

export const BUILTIN_TOOL_NAMES: string[] = BUILTIN_TOOL_GROUPS.flatMap((g) =>
  g.options.map((o) => o.value),
);

export const PROVIDER_NATIVE_TOOL_OPTIONS: SelectOption[] = [
  { label: "web_search（联网搜索）", value: "web_search" },
  { label: "code_interpreter（代码解释器）", value: "code_interpreter" },
  { label: "image_generation（图像生成）", value: "image_generation" },
];

export const ADK_PLUGIN_PRESETS: SelectOption[] = [
  { label: "logging（基础调用日志）", value: "logging" },
  { label: "reflect_retry_tool（工具失败反思重试）", value: "reflect_retry_tool" },
  { label: "reflect_retry_model（模型失败反思重试）", value: "reflect_retry_model" },
  { label: "tool_call_integrity（工具调用完整性保护）", value: "tool_call_integrity" },
  { label: "auto_tracing（自动链路追踪）", value: "auto_tracing" },
  { label: "debug_logging（详细调试日志）", value: "debug_logging" },
  { label: "tool_output_pruning（工具输出裁剪）", value: "tool_output_pruning" },
  { label: "save_files_as_artifacts（文件自动存为工件）", value: "save_files_as_artifacts" },
  { label: "multimodal_tool_results（多模态工具结果转换）", value: "multimodal_tool_results" },
  { label: "runtime_guardrails（运行时护栏）", value: "runtime_guardrails" },
  { label: "exfil_guard（数据外泄防护）", value: "exfil_guard" },
  { label: "signed_url_redaction（签名 URL 脱敏）", value: "signed_url_redaction" },
  { label: "llm_safety_judge（LLM 安全裁判）", value: "llm_safety_judge" },
  { label: "context_filter（上下文过滤）", value: "context_filter" },
  { label: "model_consult_observability（顾问会诊可观测）", value: "model_consult_observability" },
];

const MANAGED_PROVIDER_TOOL_TYPES = new Set([
  "web_search",
  "web_search_preview",
  "code_interpreter",
  "image_generation",
]);

export interface AgentVisualConfig {
  knowledge_base_ids: string[];
  registered_tool_slugs: string[];
  fallback_models: string[];
  enable_agui_frontend_tools: boolean;
  artifacts_enabled: boolean;
  reasoning_supported: boolean;
  a2ui_enabled: boolean;
  provider_tool_types: string[];
  web_search_context_size: string;
  reasoning_effort: string;
  reasoning_summary: string;
  tool_turn_reasoning_effort: string;
  max_tokens: number | null;
  service_tier: string;
  agent_mode: string;
  include_contents: string;
  code_executor: string;
  require_confirmation_tools: string[];
  allow_scoped_state_keys: string[];
  compaction_enabled: boolean;
  compaction_interval: number | null;
  compaction_overlap_size: number | null;
  pre_compaction_memory_flush: boolean;
  a2ui_mode: string;
  a2ui_catalog: string;
  app_skill_registry_enabled: boolean;
  app_skill_registry_include_builtin: boolean;
}

export const DEFAULT_AGENT_VISUAL_CONFIG: AgentVisualConfig = {
  knowledge_base_ids: [],
  registered_tool_slugs: [],
  fallback_models: [],
  enable_agui_frontend_tools: true,
  artifacts_enabled: false,
  reasoning_supported: false,
  a2ui_enabled: false,
  provider_tool_types: [],
  web_search_context_size: "",
  reasoning_effort: "",
  reasoning_summary: "",
  tool_turn_reasoning_effort: "",
  max_tokens: null,
  service_tier: "",
  agent_mode: "",
  include_contents: "",
  code_executor: "",
  require_confirmation_tools: [],
  allow_scoped_state_keys: [],
  compaction_enabled: false,
  compaction_interval: null,
  compaction_overlap_size: null,
  pre_compaction_memory_flush: false,
  a2ui_mode: "",
  a2ui_catalog: "",
  app_skill_registry_enabled: false,
  app_skill_registry_include_builtin: false,
};

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function toStringArray(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value
    .map((item) => {
      if (typeof item === "string") return item.trim();
      return String(item ?? "").trim();
    })
    .filter(Boolean);
}

function toOptionalNumber(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  return null;
}

function toOptionalString(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

function normalizeProviderToolType(entry: unknown): string {
  const raw =
    typeof entry === "string"
      ? entry
      : isPlainObject(entry)
        ? String(entry.type ?? "")
        : "";
  const lowered = raw.trim().toLowerCase();
  if (lowered === "web_search_preview") return "web_search";
  return lowered;
}

const APP_SKILL_REGISTRY_TYPES = new Set([
  "app",
  "app_postgres",
  "postgres",
  "saas",
  "saas_app",
]);

function isAppSkillRegistryEntry(raw: unknown): boolean {
  if (raw === true) return true;
  if (!isPlainObject(raw)) return false;
  const regType = toOptionalString(raw.type || raw.provider).toLowerCase();
  return APP_SKILL_REGISTRY_TYPES.has(regType);
}

function isSimpleBuiltInCodeExecutor(value: unknown): boolean {
  if (value === "built_in") return true;
  if (isPlainObject(value)) {
    const t = toOptionalString(value.type || value.mode).toLowerCase();
    const keys = Object.keys(value);
    return t === "built_in" && keys.every((k) => k === "type" || k === "mode");
  }
  return false;
}

export function extractVisualConfigFromJson(
  configJson: string | undefined,
): AgentVisualConfig {
  if (!configJson || !configJson.trim()) {
    return { ...DEFAULT_AGENT_VISUAL_CONFIG };
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(configJson);
  } catch {
    return { ...DEFAULT_AGENT_VISUAL_CONFIG };
  }
  if (!isPlainObject(parsed)) {
    return { ...DEFAULT_AGENT_VISUAL_CONFIG };
  }

  const capabilities = isPlainObject(parsed.capabilities)
    ? parsed.capabilities
    : undefined;
  const reasoning =
    capabilities && isPlainObject(capabilities.reasoning)
      ? capabilities.reasoning
      : undefined;
  const a2ui = isPlainObject(parsed.a2ui) ? parsed.a2ui : undefined;
  const modelConfig = isPlainObject(parsed.model_config)
    ? parsed.model_config
    : undefined;
  const compaction = isPlainObject(parsed.events_compaction)
    ? parsed.events_compaction
    : undefined;

  const providerToolTypes: string[] = [];
  let webSearchContextSize = "";
  if (Array.isArray(parsed.provider_tools)) {
    for (const entry of parsed.provider_tools) {
      if (isPlainObject(entry) && entry.enabled === false) continue;
      const t = normalizeProviderToolType(entry);
      if (
        (t === "web_search" || t === "code_interpreter" || t === "image_generation") &&
        !providerToolTypes.includes(t)
      ) {
        providerToolTypes.push(t);
      }
      if (t === "web_search" && isPlainObject(entry)) {
        const size = toOptionalString(entry.search_context_size);
        if (size) webSearchContextSize = size;
      }
    }
  }

  const rawCodeExec = parsed.code_executor;
  const codeExecutor = isSimpleBuiltInCodeExecutor(rawCodeExec) ? "built_in" : "";

  const rawSkillReg = parsed.skill_registry;
  const appSkillRegEnabled =
    rawSkillReg === true ||
    (isAppSkillRegistryEntry(rawSkillReg) &&
      (!isPlainObject(rawSkillReg) || rawSkillReg.enabled !== false));
  const appSkillRegIncludeBuiltin =
    isAppSkillRegistryEntry(rawSkillReg) &&
    isPlainObject(rawSkillReg) &&
    Boolean(rawSkillReg.include_builtin_skills);

  return {
    knowledge_base_ids: toStringArray(parsed.knowledge_base_ids),
    registered_tool_slugs: toStringArray(parsed.registered_tool_slugs),
    fallback_models: toStringArray(parsed.fallback_models),
    enable_agui_frontend_tools:
      typeof parsed.enable_agui_frontend_tools === "boolean"
        ? parsed.enable_agui_frontend_tools
        : true,
    artifacts_enabled: Boolean(parsed.artifacts_enabled),
    reasoning_supported: Boolean(reasoning?.supported),
    a2ui_enabled: Boolean(a2ui?.enabled),
    provider_tool_types: providerToolTypes,
    web_search_context_size: webSearchContextSize,
    reasoning_effort: toOptionalString(modelConfig?.reasoning_effort),
    reasoning_summary: toOptionalString(modelConfig?.reasoning_summary),
    tool_turn_reasoning_effort: toOptionalString(modelConfig?.tool_turn_reasoning_effort),
    max_tokens: toOptionalNumber(modelConfig?.max_tokens),
    service_tier: toOptionalString(modelConfig?.service_tier),
    agent_mode: toOptionalString(parsed.mode),
    include_contents: toOptionalString(parsed.include_contents),
    code_executor: codeExecutor,
    require_confirmation_tools: toStringArray(parsed.require_confirmation_tools),
    allow_scoped_state_keys: toStringArray(parsed.allow_scoped_state_keys),
    compaction_enabled: Boolean(compaction?.enabled),
    compaction_interval: toOptionalNumber(compaction?.compaction_interval),
    compaction_overlap_size: toOptionalNumber(compaction?.overlap_size),
    pre_compaction_memory_flush: Boolean(compaction?.pre_compaction_memory_flush),
    a2ui_mode: toOptionalString(a2ui?.mode),
    a2ui_catalog: toOptionalString(a2ui?.catalog),
    app_skill_registry_enabled: appSkillRegEnabled,
    app_skill_registry_include_builtin: appSkillRegIncludeBuiltin,
  };
}

export function mergeVisualConfigIntoJson(
  configJson: string | undefined,
  visual: Partial<AgentVisualConfig>,
): string {
  let base: Record<string, unknown> = {};
  if (configJson && configJson.trim()) {
    try {
      const parsed = JSON.parse(configJson);
      if (isPlainObject(parsed)) {
        base = { ...parsed };
      }
    } catch {
      base = {};
    }
  }

  if (visual.knowledge_base_ids !== undefined) {
    const cleaned = toStringArray(visual.knowledge_base_ids);
    if (cleaned.length > 0) {
      base.knowledge_base_ids = cleaned;
    } else {
      delete base.knowledge_base_ids;
    }
  }

  if (visual.registered_tool_slugs !== undefined) {
    const cleaned = toStringArray(visual.registered_tool_slugs);
    if (cleaned.length > 0) {
      base.registered_tool_slugs = cleaned;
    } else {
      delete base.registered_tool_slugs;
    }
  }

  if (visual.fallback_models !== undefined) {
    const existing = Array.isArray(base.fallback_models)
      ? base.fallback_models
      : [];
    const cleaned = toStringArray(visual.fallback_models);
    if (cleaned.length > 0) {
      const hasObjects = existing.some((item) => isPlainObject(item));
      if (hasObjects) {
        const retainedObjects = existing.filter((item) => isPlainObject(item));
        base.fallback_models = [...retainedObjects, ...cleaned];
      } else {
        base.fallback_models = cleaned;
      }
    } else {
      delete base.fallback_models;
    }
  }

  if (visual.enable_agui_frontend_tools !== undefined) {
    if (visual.enable_agui_frontend_tools === false) {
      base.enable_agui_frontend_tools = false;
    } else if ("enable_agui_frontend_tools" in base) {
      base.enable_agui_frontend_tools = true;
    }
  }

  if (visual.artifacts_enabled !== undefined) {
    if (visual.artifacts_enabled) {
      base.artifacts_enabled = true;
    } else {
      delete base.artifacts_enabled;
    }
  }

  if (visual.reasoning_supported !== undefined) {
    const prevCaps = isPlainObject(base.capabilities)
      ? { ...base.capabilities }
      : {};
    const prevReasoning = isPlainObject(prevCaps.reasoning)
      ? { ...prevCaps.reasoning }
      : {};
    if (visual.reasoning_supported) {
      prevReasoning.supported = true;
      prevCaps.reasoning = prevReasoning;
      base.capabilities = prevCaps;
    } else if ("reasoning" in prevCaps) {
      prevReasoning.supported = false;
      const otherKeys = Object.keys(prevReasoning).filter(
        (k) => k !== "supported",
      );
      if (otherKeys.length > 0) {
        prevCaps.reasoning = prevReasoning;
      } else {
        delete prevCaps.reasoning;
      }
      if (Object.keys(prevCaps).length > 0) {
        base.capabilities = prevCaps;
      } else {
        delete base.capabilities;
      }
    }
  }

  if (
    visual.a2ui_enabled !== undefined ||
    visual.a2ui_mode !== undefined ||
    visual.a2ui_catalog !== undefined
  ) {
    const prevA2ui = isPlainObject(base.a2ui) ? { ...base.a2ui } : {};
    if (visual.a2ui_enabled !== undefined) {
      if (visual.a2ui_enabled) {
        prevA2ui.enabled = true;
      } else if ("a2ui" in base) {
        const otherKeys = Object.keys(prevA2ui).filter((k) => k !== "enabled");
        if (otherKeys.length > 0) {
          prevA2ui.enabled = false;
        } else {
          delete prevA2ui.enabled;
        }
      }
    }
    if (visual.a2ui_mode !== undefined) {
      const m = visual.a2ui_mode.trim();
      if (m) prevA2ui.mode = m;
      else delete prevA2ui.mode;
    }
    if (visual.a2ui_catalog !== undefined) {
      const c = visual.a2ui_catalog.trim();
      if (c) prevA2ui.catalog = c;
      else delete prevA2ui.catalog;
    }
    if (Object.keys(prevA2ui).length > 0) {
      base.a2ui = prevA2ui;
    } else {
      delete base.a2ui;
    }
  }

  if (
    visual.provider_tool_types !== undefined ||
    visual.web_search_context_size !== undefined
  ) {
    const existingList = Array.isArray(base.provider_tools) ? base.provider_tools : [];
    const retainedOther: unknown[] = [];
    const existingManagedByType = new Map<string, Record<string, unknown>>();

    for (const entry of existingList) {
      const rawType =
        typeof entry === "string"
          ? entry.trim().toLowerCase()
          : isPlainObject(entry)
            ? toOptionalString(entry.type).toLowerCase()
            : "";
      if (!MANAGED_PROVIDER_TOOL_TYPES.has(rawType)) {
        retainedOther.push(entry);
        continue;
      }
      const normType = rawType === "web_search_preview" ? "web_search" : rawType;
      if (isPlainObject(entry)) {
        existingManagedByType.set(normType, { ...entry, type: normType });
      } else if (!existingManagedByType.has(normType)) {
        existingManagedByType.set(normType, { type: normType });
      }
    }

    const desiredTypes =
      visual.provider_tool_types !== undefined
        ? Array.from(
            new Set(
              toStringArray(visual.provider_tool_types).map((t) => {
                const low = t.toLowerCase();
                return low === "web_search_preview" ? "web_search" : low;
              }),
            ),
          )
        : Array.from(existingManagedByType.keys());

    const desiredContextSize =
      visual.web_search_context_size !== undefined
        ? visual.web_search_context_size.trim()
        : undefined;

    const managedOut: Record<string, unknown>[] = [];
    for (const t of desiredTypes) {
      const prev = existingManagedByType.get(t);
      const next: Record<string, unknown> = prev ? { ...prev, type: t } : { type: t };
      if (t === "web_search" && desiredContextSize !== undefined) {
        if (desiredContextSize) {
          next.search_context_size = desiredContextSize;
        } else {
          delete next.search_context_size;
        }
      }
      managedOut.push(next);
    }

    const combined = [...managedOut, ...retainedOther];
    if (combined.length > 0) {
      base.provider_tools = combined;
    } else {
      delete base.provider_tools;
    }
  }

  if (
    visual.reasoning_effort !== undefined ||
    visual.reasoning_summary !== undefined ||
    visual.tool_turn_reasoning_effort !== undefined ||
    visual.max_tokens !== undefined ||
    visual.service_tier !== undefined
  ) {
    const prevMc = isPlainObject(base.model_config) ? { ...base.model_config } : {};
    if (visual.reasoning_effort !== undefined) {
      const v = visual.reasoning_effort.trim();
      if (v) prevMc.reasoning_effort = v;
      else delete prevMc.reasoning_effort;
    }
    if (visual.reasoning_summary !== undefined) {
      const v = visual.reasoning_summary.trim();
      if (v) prevMc.reasoning_summary = v;
      else delete prevMc.reasoning_summary;
    }
    if (visual.tool_turn_reasoning_effort !== undefined) {
      const v = visual.tool_turn_reasoning_effort.trim();
      if (v) prevMc.tool_turn_reasoning_effort = v;
      else delete prevMc.tool_turn_reasoning_effort;
    }
    if (visual.max_tokens !== undefined) {
      if (typeof visual.max_tokens === "number" && Number.isFinite(visual.max_tokens)) {
        prevMc.max_tokens = Math.round(visual.max_tokens);
      } else {
        delete prevMc.max_tokens;
      }
    }
    if (visual.service_tier !== undefined) {
      const v = visual.service_tier.trim();
      if (v) prevMc.service_tier = v;
      else delete prevMc.service_tier;
    }
    if (Object.keys(prevMc).length > 0) {
      base.model_config = prevMc;
    } else {
      delete base.model_config;
    }
  }

  if (visual.agent_mode !== undefined) {
    const v = visual.agent_mode.trim();
    if (v) base.mode = v;
    else delete base.mode;
  }

  if (visual.include_contents !== undefined) {
    const v = visual.include_contents.trim();
    if (v) base.include_contents = v;
    else delete base.include_contents;
  }

  if (visual.code_executor !== undefined) {
    const v = visual.code_executor.trim();
    if (v === "built_in") {
      base.code_executor = "built_in";
    } else if (!v && isSimpleBuiltInCodeExecutor(base.code_executor)) {
      delete base.code_executor;
    }
  }

  if (visual.require_confirmation_tools !== undefined) {
    const cleaned = toStringArray(visual.require_confirmation_tools);
    if (cleaned.length > 0) {
      base.require_confirmation_tools = cleaned;
    } else {
      delete base.require_confirmation_tools;
    }
  }

  if (visual.allow_scoped_state_keys !== undefined) {
    const cleaned = toStringArray(visual.allow_scoped_state_keys);
    if (cleaned.length > 0) {
      base.allow_scoped_state_keys = cleaned;
    } else {
      delete base.allow_scoped_state_keys;
    }
  }

  if (
    visual.compaction_enabled !== undefined ||
    visual.compaction_interval !== undefined ||
    visual.compaction_overlap_size !== undefined ||
    visual.pre_compaction_memory_flush !== undefined
  ) {
    const prevComp = isPlainObject(base.events_compaction)
      ? { ...base.events_compaction }
      : {};
    if (visual.compaction_interval !== undefined) {
      if (
        typeof visual.compaction_interval === "number" &&
        Number.isFinite(visual.compaction_interval) &&
        visual.compaction_interval > 0
      ) {
        prevComp.compaction_interval = Math.round(visual.compaction_interval);
      } else {
        delete prevComp.compaction_interval;
        delete prevComp.overlap_size;
      }
    }
    if (visual.compaction_overlap_size !== undefined) {
      if (
        typeof visual.compaction_overlap_size === "number" &&
        Number.isFinite(visual.compaction_overlap_size) &&
        visual.compaction_overlap_size >= 0 &&
        prevComp.compaction_interval !== undefined
      ) {
        prevComp.overlap_size = Math.round(visual.compaction_overlap_size);
      } else {
        delete prevComp.overlap_size;
      }
    }
    if (visual.pre_compaction_memory_flush !== undefined) {
      if (visual.pre_compaction_memory_flush) {
        prevComp.pre_compaction_memory_flush = true;
      } else {
        delete prevComp.pre_compaction_memory_flush;
      }
    }
    if (visual.compaction_enabled !== undefined) {
      if (visual.compaction_enabled) {
        prevComp.enabled = true;
        const hasTrigger =
          prevComp.compaction_interval !== undefined ||
          prevComp.token_threshold !== undefined ||
          prevComp.window_fraction !== undefined;
        if (!hasTrigger) {
          prevComp.compaction_interval = 16;
          if (prevComp.overlap_size === undefined) {
            prevComp.overlap_size = 4;
          }
        }
      } else if ("events_compaction" in base || Object.keys(prevComp).length > 0) {
        const otherKeys = Object.keys(prevComp).filter((k) => k !== "enabled");
        if (otherKeys.length > 0) {
          prevComp.enabled = false;
        } else {
          delete prevComp.enabled;
        }
      }
    }
    if (Object.keys(prevComp).length > 0) {
      base.events_compaction = prevComp;
    } else {
      delete base.events_compaction;
    }
  }

  if (
    visual.app_skill_registry_enabled !== undefined ||
    visual.app_skill_registry_include_builtin !== undefined
  ) {
    const existingRaw = base.skill_registry;
    const existingIsApp = isAppSkillRegistryEntry(existingRaw);
    const prevAppReg =
      existingIsApp && isPlainObject(existingRaw) ? { ...existingRaw } : {};
    const nextEnabled =
      visual.app_skill_registry_enabled !== undefined
        ? visual.app_skill_registry_enabled
        : existingRaw === true || (existingIsApp && prevAppReg.enabled !== false);
    const nextIncludeBuiltin =
      visual.app_skill_registry_include_builtin !== undefined
        ? visual.app_skill_registry_include_builtin
        : Boolean(prevAppReg.include_builtin_skills);

    if (nextEnabled) {
      prevAppReg.type = "app_postgres";
      delete prevAppReg.enabled;
      if (nextIncludeBuiltin) {
        prevAppReg.include_builtin_skills = true;
      } else {
        delete prevAppReg.include_builtin_skills;
      }
      base.skill_registry = prevAppReg;
    } else if (existingIsApp) {
      delete base.skill_registry;
    }
  }

  return JSON.stringify(base, null, 2);
}

export function appendPluginPresetToJson(
  pluginsJson: string | undefined,
  pluginType: string,
): string {
  const target = pluginType.trim();
  let list: unknown[] = [];
  if (pluginsJson && pluginsJson.trim()) {
    try {
      const parsed = JSON.parse(pluginsJson);
      if (Array.isArray(parsed)) {
        list = [...parsed];
      }
    } catch {
      list = [];
    }
  }
  if (!target) {
    return JSON.stringify(list, null, 2);
  }
  const lowered = target.toLowerCase();
  const exists = list.some((entry) => {
    if (typeof entry === "string") {
      return entry.trim().toLowerCase() === lowered;
    }
    if (isPlainObject(entry)) {
      const raw = entry.type ?? entry.name ?? entry.plugin;
      return typeof raw === "string" && raw.trim().toLowerCase() === lowered;
    }
    return false;
  });
  if (!exists) {
    list.push(target);
  }
  return JSON.stringify(list, null, 2);
}
