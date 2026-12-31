export interface ApiErrorPayload {
  error?: {
    code?: string;
    message?: string;
  };
  detail?: string | Array<{ loc?: Array<string | number>; msg?: string; type?: string }>;
}

export interface PlatformUser {
  id: string;
  email: string;
  display_name: string;
  role?: "developer" | "superadmin" | string;
  status: string;
  email_verified: boolean;
  created_at: string;
  updated_at: string;
}

export interface PlatformAdminUserItem extends PlatformUser {
  apps_count: number;
}

export interface PlatformAuthTokenResponse {
  access_token: string;
  refresh_token: string;
  token_type: string;
  expires_in: number;
  user: PlatformUser;
  verification_token?: string | null;
}

export interface AppSummary {
  id: string;
  slug: string;
  name: string;
  status: "active" | "suspended" | "deleted" | string;
  owner_user_id?: string | null;
  owner_email?: string | null;
  rpm_limit: number;
  tpm_limit: number;
  max_concurrent_runs: number;
  settings: Record<string, unknown>;
  created_at: string;
  updated_at: string;
}

export interface AppBootstrapResponse {
  app_id: string;
  app_slug: string;
  app_name: string;
  owner_user_id?: string | null;
  default_user_id: string;
  access_token: string;
  api_key: string;
  api_key_prefix: string;
}

export interface DashboardOverview {
  platform_user_id: string;
  is_superadmin?: boolean;
  platform_users_count?: number;
  window_days: number;
  apps_count: number;
  users_count: number;
  agents_count: number;
  conversations_count: number;
  storage_bytes: number;
  runs: {
    total: number;
    active: number;
    failed: number;
    error_rate: number;
  };
  usage: {
    total_tokens: number;
    cost_usd_micros: number;
  };
  apps: Array<{
    id: string;
    slug: string;
    name: string;
    status: string;
    runs_in_window: number;
  }>;
}

export interface AppAnalytics {
  app_id: string;
  slug: string;
  window_days: number;
  total_runs: number;
  status_counts: Record<string, number>;
  error_rate: number;
  avg_latency_ms: number;
  total_tokens: number;
  total_cost_usd_micros: number;
  daily_usage: Array<{
    date: string;
    runs: number;
    total_tokens: number;
    cost_usd_micros: number;
  }>;
}

export interface AgentRecord {
  id: string;
  app_id: string;
  slug: string;
  name: string;
  description?: string | null;
  template_type: string;
  system_instruction: string;
  model_provider: string;
  model_name: string;
  temperature: number;
  enabled_tools: string[];
  mcp_servers: Array<Record<string, unknown>>;
  skills: Array<Record<string, unknown>>;
  plugins: Array<unknown>;
  memory_enabled: boolean;
  config: Record<string, unknown>;
  version: number;
  publish_status: "draft" | "published" | string;
  published_version?: number | null;
  is_active: boolean;
  created_at: string;
  updated_at: string;
}

export interface AgentVersionRecord {
  id: string;
  app_id: string;
  agent_id: string;
  version: number;
  snapshot: Record<string, unknown>;
  published_by_user_id?: string | null;
  created_at: string;
}

export interface AgentBindingRecord {
  id: string;
  app_id: string;
  agent_id: string;
  agent_slug: string;
  agent_name: string;
  agent_owner_app_id: string;
  is_enabled: boolean;
  allowed_tools_override?: string[] | null;
  config_override: Record<string, unknown>;
  created_at: string;
  updated_at: string;
}

export interface AppUserRecord {
  id: string;
  app_id: string;
  external_sub: string;
  display_name: string;
  email?: string | null;
  status: "active" | "disabled" | string;
  access_token?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface ApiKeyRecord {
  id: string;
  app_id: string;
  name: string;
  key_prefix: string;
  scopes: string[];
  default_user_id?: string | null;
  is_active: boolean;
  expires_at?: string | null;
  last_used_at?: string | null;
  created_at: string;
  raw_api_key?: string;
}

export interface ToolRecord {
  id: string;
  app_id: string;
  slug: string;
  name: string;
  kind: "builtin" | "mcp_server" | "openapi" | "skill" | string;
  description?: string | null;
  config: Record<string, unknown>;
  is_enabled: boolean;
  created_at: string;
  updated_at: string;
}

export interface BuiltinSkillSummary {
  name: string;
  description: string;
  license?: string | null;
  compatibility?: string | null;
  allowed_tools?: string | null;
  references: string[];
  assets: string[];
  scripts: string[];
  has_scripts: boolean;
}

export interface DiscoveredToolItem {
  name: string;
  description: string;
}

export interface SkillParseResponse {
  name: string;
  suggested_slug: string;
  description: string;
  instructions: string;
  license?: string | null;
  compatibility?: string | null;
  allowed_tools?: string | null;
  metadata: Record<string, unknown>;
  references: string[];
  assets: string[];
  scripts: string[];
  has_scripts: boolean;
  skipped_binary_assets: string[];
  warnings: string[];
  config: Record<string, unknown>;
}

export interface McpDiscoverResponse {
  ok: boolean;
  transport: string;
  latency_ms: number;
  tools: DiscoveredToolItem[];
  error?: string | null;
}

export interface OpenApiPreviewResponse {
  title?: string | null;
  version?: string | null;
  servers: string[];
  tools: DiscoveredToolItem[];
  spec_dict: Record<string, unknown>;
}

export interface CredentialRecord {
  id: string;
  app_id: string;
  provider: string;
  name?: string | null;
  priority?: number;
  model_map?: Record<string, string>;
  masked_api_key: string;
  api_base?: string | null;
  allowed_models: string[];
  is_active: boolean;
  health?: LlmGatewayHealthItem | null;
  created_at: string;
  updated_at: string;
}

export interface ProbeCredentialResponse {
  ok: boolean;
  provider: string;
  api_base?: string | null;
  probe_url: string;
  status_code?: number | null;
  latency_ms: number;
  discovered_models: string[];
  error_type?: string | null;
  error?: string | null;
}

export interface ModelProviderInfo {
  provider: string;
  display_name: string;
  models: string[];
  platform_configured: boolean;
  byok_configured: boolean;
  byok_allowed_models: string[];
  supports_byok: boolean;
  supports_live_bidi: boolean;
}

export interface ModelCatalogResponse {
  default_provider: string;
  default_model: string;
  providers: ModelProviderInfo[];
}

export interface KnowledgeBaseRecord {
  id: string;
  app_id: string;
  name: string;
  description?: string | null;
  chunk_size: number;
  chunk_overlap: number;
  embedding_dim?: number;
  embedding_provider?: string | null;
  embedding_model?: string | null;
  is_active: boolean;
  created_at: string;
  updated_at: string;
}

export interface KnowledgeDocumentRecord {
  id: string;
  app_id: string;
  knowledge_base_id: string;
  title: string;
  source_type: string;
  source_file_id?: string | null;
  owner_user_id?: string | null;
  visibility?: string;
  content_hash: string;
  status: string;
  chunk_count: number;
  metadata: Record<string, unknown>;
  created_at: string;
  updated_at: string;
}

export interface KnowledgeChunkRecord {
  id: string;
  app_id: string;
  knowledge_base_id: string;
  document_id: string;
  chunk_index: number;
  content: string;
  token_estimate: number;
  metadata: Record<string, unknown>;
  created_at: string;
}

export interface FileRecord {
  id: string;
  app_id: string;
  user_id: string;
  filename: string;
  content_type: string;
  size_bytes: number;
  sha256: string;
  storage_backend: string;
  purpose: string;
  metadata: Record<string, unknown>;
  created_at: string;
}

export interface WebhookRecord {
  id: string;
  app_id: string;
  url: string;
  description?: string | null;
  events: string[];
  is_active: boolean;
  signing_secret?: string | null;
  created_at: string;
  updated_at: string;
}

export interface WebhookDeliveryRecord {
  id: string;
  webhook_id: string;
  event_type: string;
  payload: Record<string, unknown>;
  status: string;
  attempt_count: number;
  max_attempts: number;
  last_status_code?: number | null;
  last_error?: string | null;
  delivered_at?: string | null;
  created_at: string;
}

export interface SandboxRecord {
  id: string;
  app_id: string;
  user_id: string;
  conversation_id?: string | null;
  agent_id?: string | null;
  adk_session_id: string;
  scope: string;
  env_key: string;
  backend_type: string;
  external_sandbox_id?: string | null;
  image?: string | null;
  working_dir: string;
  status: string;
  ttl_seconds: number;
  expires_at: string;
  last_active_at: string;
  resource_limits: Record<string, unknown>;
  policy_snapshot: Record<string, unknown>;
  recovery_count: number;
  last_error?: string | null;
  closed_at?: string | null;
  created_at: string;
  updated_at: string;
}

export interface AuditLogRecord {
  id: string;
  app_id: string;
  actor_user_id?: string | null;
  action: string;
  resource_type: string;
  resource_id: string;
  details: Record<string, unknown>;
  ip_address?: string | null;
  created_at: string;
}

export interface RunRecord {
  id: string;
  parent_run_id?: string | null;
  resumed_by_run_id?: string | null;
  app_id: string;
  user_id: string;
  conversation_id: string;
  agent_id: string;
  adk_session_id?: string;
  status: string;
  prompt_tokens?: number;
  completion_tokens?: number;
  checkpoint_seq?: number;
  last_event_seq?: number;
  interrupt_payload?: Record<string, unknown> | null;
  error_code?: string | null;
  error_message?: string | null;
  created_at: string;
  started_at?: string | null;
  finished_at?: string | null;
}

export interface BillingPlanRecord {
  id: string;
  slug: string;
  name: string;
  description?: string | null;
  price_cents_monthly: number;
  monthly_credits_micros: number;
  rpm_limit: number;
  tpm_limit: number;
  max_concurrent_runs: number;
  storage_quota_bytes: number;
  monthly_token_limit: number;
  max_apps?: number;
  monthly_run_limit?: number;
  retention_days?: number;
  sandbox_minutes_monthly?: number;
  features: Record<string, unknown>;
  is_active: boolean;
}

export interface SubscriptionRecord {
  id: string;
  app_id?: string | null;
  plan: BillingPlanRecord;
  status: string;
  current_period_start: string;
  current_period_end: string;
  scope?: "developer" | "app";
  owner_user_id?: string | null;
}

export interface DeveloperUsageQuotasRecord {
  platform_user_id: string;
  apps_count: number;
  max_apps: number;
  monthly_runs: number;
  monthly_run_limit: number;
  storage_bytes: number;
  storage_quota_bytes: number;
  sandbox_minutes_used: number;
  sandbox_minutes_monthly: number;
  sandbox_e2b_cost_micros_per_minute: number;
  routine_count: number;
  retention_days: number;
  wallet_balance_micros: number;
  monthly_spent_micros: number;
  plan?: BillingPlanRecord | null;
}

export interface WalletRecord {
  id: string;
  app_id?: string | null;
  balance_micros: number;
  currency: string;
  enforce_balance: boolean;
  updated_at: string;
  verified_payment_required?: boolean;
  stripe_checkout_enabled?: boolean;
  alipay_checkout_enabled?: boolean;
  wechat_pay_checkout_enabled?: boolean;
  billing_usd_cny_rate?: number;
  credit_usd_micros_rate?: number;
  wallet_scope?: "developer" | "app";
  owner_user_id?: string | null;
  paid_balance_micros?: number;
  trial_balance_micros?: number;
  trial_active_micros?: number;
  trial_expires_at?: string | null;
  trial_expired?: boolean;
  has_paid_topup?: boolean;
  is_trial_restricted?: boolean;
  monthly_budget_micros?: number;
  monthly_spent_micros?: number;
  trial_rpm_limit?: number | null;
  trial_daily_token_limit?: number | null;
  trial_allowed_model_patterns?: string[];
  trial_media_blocked?: boolean;
}

export interface LedgerEntryRecord {
  id: string;
  entry_type: string;
  amount_micros: number;
  balance_after_micros: number;
  app_id?: string | null;
  reference_type?: string | null;
  reference_id?: string | null;
  description?: string | null;
  created_at: string;
}

export interface MediaModelRecord {
  id: string;
  app_id?: string | null;
  scope?: "app" | "platform";
  model_key: string;
  modality: "image" | "video";
  display_name: string;
  description?: string | null;
  capabilities: Record<string, unknown>;
  is_active: boolean;
  sort_order: number;
}

export interface MediaPricingRuleRecord {
  id: string;
  model_key: string;
  app_id?: string | null;
  scope?: "app" | "platform";
  billing_mode: "per_image" | "per_second" | "fixed";
  resolution: string;
  quality: string;
  credits_per_unit: number;
  extra_rules: Record<string, unknown>;
  is_active: boolean;
}

export interface MediaGatewayHealthItem {
  channel_id: string;
  modality?: "image" | "video" | string;
  name?: string;
  source?: "platform_primary" | "platform_fallback" | string;
  fallback_id?: string | null;
  enabled?: boolean;
  status: "healthy" | "cooldown";
  cooldown_remaining_seconds: number;
  fail_count: number;
  failed_at?: string | null;
  last_error?: string | null;
}

export interface MediaGatewayHealthResponse {
  cooldown_seconds: number;
  items: MediaGatewayHealthItem[];
  cleared_count?: number | null;
}

export interface LlmGatewayHealthItem {
  channel_id: string;
  family?: "openai" | "gemini" | "anthropic" | "deepseek" | string;
  name?: string;
  source?: "platform_primary" | "platform_fallback" | string;
  fallback_id?: string | null;
  enabled?: boolean;
  status: "healthy" | "cooldown";
  cooldown_remaining_seconds: number;
  fail_count: number;
  failed_at?: string | null;
  last_error?: string | null;
}

export interface LlmGatewayHealthResponse {
  cooldown_seconds: number;
  items: LlmGatewayHealthItem[];
  cleared_count?: number | null;
}

export interface MediaFallbackGatewayItem {
  id: string;
  name: string;
  gateway_provider: string;
  api_base: string;
  priority: number;
  enabled: boolean;
  model_map: Record<string, string>;
  adapter_config: Record<string, unknown>;
  has_api_key: boolean;
  masked_api_key?: string | null;
}

export interface MediaFallbackGatewayDraft {
  id: string;
  name: string;
  gateway_provider: string;
  api_base: string;
  api_key: string;
  priority: number;
  enabled: boolean;
  model_map: Record<string, string>;
  adapter_config: Record<string, unknown>;
  adapter_config_text?: string;
  has_api_key?: boolean;
  masked_api_key?: string | null;
}

export interface MediaGatewayRecord {
  id: string;
  app_id?: string | null;
  scope?: "app" | "platform";
  model_key: string;
  gateway_provider: string;
  api_base?: string | null;
  upstream_model_name: string;
  credential_provider?: string | null;
  priority: number;
  weight: number;
  upstream_cost_spec: Record<string, unknown>;
  adapter_config?: Record<string, unknown>;
  is_active: boolean;
  health?: MediaGatewayHealthItem | null;
}

export interface MediaGatewayProbeResponse {
  ok: boolean;
  api_base: string;
  detected_vendor: string;
  recommended_image_provider: string;
  recommended_video_provider?: string | null;
  confidence: string;
  discovered_models: string[];
  probes: Record<string, unknown>;
  summary: string;
}

export interface AgentPresetSummary {
  id: string;
  name: string;
  category: string;
  description: string;
  template_type: string;
  parameters_schema: Record<string, unknown>;
}

export interface RoutineRecord {
  id: string;
  app_id: string;
  user_id: string;
  agent_id: string;
  conversation_id?: string | null;
  name: string;
  description?: string | null;
  prompt: string;
  cron_expression: string;
  timezone: string;
  status: "active" | "paused" | "disabled" | string;
  allowed_secret_keys: string[];
  config: Record<string, unknown>;
  next_run_at?: string | null;
  last_run_at?: string | null;
  last_run_id?: string | null;
  last_status?: string | null;
  last_error?: string | null;
  run_count: number;
  created_at: string;
  updated_at: string;
}

export interface TriggerRoutineResponse {
  routine_id: string;
  run_id: string;
  conversation_id: string;
  status: string;
  created_at: string;
}

export interface TriggerAgentResponse {
  run_id: string;
  conversation_id: string;
  agent_id: string;
  status: string;
  event_type: string;
  event_id?: string | null;
  deduplicated: boolean;
  created_at: string;
}

export interface ConversationRecord {
  id: string;
  app_id: string;
  user_id: string;
  agent_id: string;
  title: string;
  status: "active" | "archived" | string;
  active_adk_session_id?: string | null;
  session_generation: number;
  metadata: Record<string, unknown>;
  created_at: string;
  updated_at: string;
}

export interface AdkSessionBindingRecord {
  id: string;
  app_id: string;
  user_id: string;
  conversation_id: string;
  agent_id: string;
  adk_app_name: string;
  adk_user_id: string;
  adk_session_id: string;
  generation: number;
  status: string;
  created_at: string;
}

export interface CompactionSummaryInfo {
  event_id?: string | null;
  start_timestamp?: number | null;
  end_timestamp?: number | null;
  timestamp?: number | null;
}

export interface ConversationStateRecord {
  conversation_id: string;
  adk_session_id: string;
  state: Record<string, unknown>;
  user_state: Record<string, unknown>;
  messages: Array<Record<string, unknown>>;
  event_count: number;
  compaction_count: number;
  compactions: CompactionSummaryInfo[];
}

export interface ArtifactDetailRecord {
  filename: string;
  version: number;
  mime_type: string;
  content_text?: string | null;
  content_base64: string;
  canonical_uri: string;
  custom_metadata: Record<string, unknown>;
}

export interface MemoryItemRecord {
  id: string;
  app_id: string;
  user_id: string;
  agent_id?: string | null;
  content: string;
  content_hash: string;
  category: string;
  importance: number;
  metadata: Record<string, unknown>;
  deduplicated?: boolean;
  score?: number | null;
  created_at: string;
  updated_at: string;
}

export interface AgentPresetSummary {
  id: string;
  name: string;
  category: string;
  description: string;
  template_type: string;
  parameters_schema: Record<string, unknown>;
}

export interface SystemHealthStatus {
  healthzOk: boolean;
  readyStatus: "ready" | "degraded" | "error";
  postgresql: boolean | null;
  redis: boolean | null;
  latencyMs: number;
  checkedAt: string;
  error?: string;
}

export interface PlatformGatewayCategoryInfo {
  key: "llm" | "media" | "embedding" | "speech_sandbox" | string;
  label: string;
  description: string;
}

export interface PaymentProviderStatusItem {
  provider: "alipay" | "wechat_pay" | "stripe" | string;
  enabled: boolean;
  config_ready: boolean;
  missing: string[];
  invalid: string[];
  warnings?: string[];
  allow_cn_wallets?: boolean;
}

export interface PaymentProvidersStatusResponse {
  providers: PaymentProviderStatusItem[];
  alipay_ready: boolean;
  wechat_pay_ready: boolean;
  stripe_ready: boolean;
  any_provider_ready: boolean;
  usd_cny_rate: number;
  order_expire_minutes: number;
}

export interface PaymentOrderRecord {
  id: string;
  order_no: string;
  app_id: string;
  provider: "alipay" | "wechat_pay" | "stripe" | string;
  kind: "subscription" | "topup" | string;
  plan_slug?: string | null;
  amount_micros: number;
  display_amount_usd_cents: number;
  pay_amount_cny_fen: number;
  exchange_rate: number;
  currency: string;
  status: string;
  channel: string;
  checkout_url?: string | null;
  qr_code_url?: string | null;
  provider_trade_no?: string | null;
  expires_at: string;
  paid_at?: string | null;
  closed_at?: string | null;
  created_at: string;
  updated_at: string;
}

export interface PlatformGatewaySettingItem {
  key: string;
  category: string;
  value_type:
    | "str"
    | "optional_str"
    | "url"
    | "bool"
    | "secret_str"
    | "secret_str_list"
    | "gateway_endpoint_list"
    | "int"
    | "float"
    | string;
  is_secret: boolean;
  label: string;
  description: string;
  required?: boolean;
  value: unknown;
  is_configured: boolean;
  masked_value?: string | null;
  secret_count?: number | null;
  source: "database" | "default";
  updated_at?: string | null;
  allowed_values?: string[] | null;
  min_value?: number | null;
  max_value?: number | null;
}

export interface PlatformGatewaySettingsResponse {
  version: number;
  categories: PlatformGatewayCategoryInfo[];
  items: PlatformGatewaySettingItem[];
  synced_media_bindings?: number | null;
}

export interface PlatformGatewayProbeResponse {
  ok: boolean;
  target: string;
  api_base?: string | null;
  probe_url: string;
  status_code?: number | null;
  latency_ms: number;
  discovered_models: string[];
  error_type?: string | null;
  error?: string | null;
}

export interface PlatformCorsSettingsResponse {
  origins: string[];
  allow_localhost: boolean;
  source: "database" | "env";
  env_origins: string[];
  allow_credentials: boolean;
  allowed_headers: string[];
  exposed_headers: string[];
  updated_at?: string | null;
}
