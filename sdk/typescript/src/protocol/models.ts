/**
 * Strongly-typed REST DTOs matching FastAPI wire `snake_case` contracts
 * and Android SDK `PlatformModels.kt` 1:1.
 */

import type { JsonObject, RunAgentInput } from "./agui.ts";

// --- Runtime Auth ---

export interface RuntimeRefreshRequest {
  refresh_token: string;
  expires_in_minutes?: number;
}

export interface RuntimeLogoutRequest {
  refresh_token?: string | null;
  revoke_all?: boolean;
}

export interface WsTicketResponse {
  ticket: string;
  expires_in: number;
}

// --- Users & Apps ---

export interface UserProfile {
  id: string;
  app_id: string;
  external_sub: string;
  display_name: string;
  email?: string | null;
  status: string;
  auth_type: string;
  is_app_client: boolean;
  delegated: boolean;
  scopes: string[];
  created_at: string;
  updated_at: string;
}

export interface UpdateMyProfileRequest {
  display_name?: string | null;
  email?: string | null;
}

export interface AppInfo {
  id: string;
  slug: string;
  name: string;
  status: string;
  rpm_limit: number;
  tpm_limit: number;
  max_concurrent_runs: number;
  current_user_id: string;
  auth_type: string;
  is_app_client: boolean;
}

export interface BoundAgent {
  id: string;
  app_id: string;
  agent_id: string;
  agent_slug: string;
  agent_name: string;
  agent_owner_app_id: string;
  is_enabled: boolean;
  allowed_tools_override?: string[] | null;
  config_override: JsonObject;
  created_at: string;
  updated_at: string;
}

// --- Conversations ---

export interface CreateConversationRequest {
  agent_id: string;
  title?: string;
  metadata?: JsonObject;
}

export interface UpdateConversationRequest {
  title?: string | null;
  status?: string | null;
  metadata?: JsonObject | null;
}

export interface Conversation {
  id: string;
  app_id: string;
  user_id: string;
  agent_id: string;
  title: string;
  status: string;
  active_adk_session_id?: string | null;
  session_generation: number;
  metadata: JsonObject;
  created_at: string;
  updated_at: string;
}

export interface ConversationState {
  conversation_id: string;
  adk_session_id: string;
  state: JsonObject;
  user_state: JsonObject;
  messages: JsonObject[];
  event_count: number;
  compaction_count: number;
  compactions: JsonObject[];
}

export interface RewindConversationRequest {
  rewind_before_invocation_id: string;
}

// --- Runs ---

export const RunStatus = {
  QUEUED: "queued",
  RUNNING: "running",
  PAUSED: "paused",
  CANCELLING: "cancelling",
  CANCELLED: "cancelled",
  COMPLETED: "completed",
  FAILED: "failed",
} as const;

export type RunStatus = (typeof RunStatus)[keyof typeof RunStatus];

export function normalizeRunStatus(value: string): RunStatus {
  const lower = value.toLowerCase();
  switch (lower) {
    case RunStatus.QUEUED:
    case RunStatus.RUNNING:
    case RunStatus.PAUSED:
    case RunStatus.CANCELLING:
    case RunStatus.CANCELLED:
    case RunStatus.COMPLETED:
    case RunStatus.FAILED:
      return lower;
    default:
      return RunStatus.FAILED;
  }
}

export function isRunStatusTerminal(status: string): boolean {
  const s = normalizeRunStatus(status);
  return s === RunStatus.COMPLETED || s === RunStatus.FAILED || s === RunStatus.CANCELLED;
}

export function isRunStatusActive(status: string): boolean {
  const s = normalizeRunStatus(status);
  return s === RunStatus.QUEUED || s === RunStatus.RUNNING || s === RunStatus.CANCELLING;
}

export interface CreateRunRequest {
  message?: string | null;
  state?: JsonObject | null;
  agui_input?: RunAgentInput | null;
  forwarded_props?: JsonObject | null;
  file_ids?: string[];
  auto_resume_on_crash?: boolean;
}

export interface ResumeRunRequest {
  confirmed?: boolean;
  payload?: JsonObject;
  interrupt_id?: string | null;
  tool_call_id?: string | null;
  status?: string | null;
}

export interface RunInfo {
  id: string;
  parent_run_id?: string | null;
  resumed_by_run_id?: string | null;
  app_id: string;
  user_id: string;
  conversation_id: string;
  agent_id: string;
  adk_session_id: string;
  adk_invocation_id?: string | null;
  idempotency_key?: string | null;
  status: string;
  worker_id?: string | null;
  checkpoint_seq: number;
  last_event_seq: number;
  interrupt_payload?: JsonObject | null;
  auto_resume_on_crash: boolean;
  error_code?: string | null;
  error_message?: string | null;
  created_at: string;
  started_at?: string | null;
  finished_at?: string | null;
}

export interface RunEventHistoryItem {
  seq: number;
  event_type: string;
  payload: JsonObject;
  is_checkpoint: boolean;
  created_at: string;
}

export interface RunStepsSummary {
  run_id: string;
  conversation_id: string;
  agent_id: string;
  status: string;
  total_events: number;
  event_counts: Record<string, number>;
  steps: JsonObject[];
  usage: JsonObject;
  started_at?: string | null;
  finished_at?: string | null;
  error_code?: string | null;
  error_message?: string | null;
}

// --- Files ---

export interface FileMetadata {
  id: string;
  app_id: string;
  user_id: string;
  filename: string;
  content_type: string;
  size_bytes: number;
  sha256: string;
  storage_backend: string;
  purpose: string;
  metadata: JsonObject;
  created_at: string;
}

// --- Memories ---

export interface UpsertMemoryRequest {
  content: string;
  category?: string;
  importance?: number;
  agent_id?: string | null;
  metadata?: JsonObject;
}

export interface UpdateMemoryRequest {
  content: string;
  category?: string | null;
  importance?: number | null;
  metadata?: JsonObject | null;
}

export interface SearchMemoryRequest {
  query: string;
  top_k?: number;
  category?: string | null;
  agent_id?: string | null;
}

export interface MergeMemoriesRequest {
  memory_ids: string[];
  merged_content?: string | null;
  category?: string | null;
  importance?: number | null;
}

export interface MemoryItem {
  id: string;
  app_id: string;
  user_id: string;
  agent_id?: string | null;
  content: string;
  content_hash: string;
  category: string;
  importance: number;
  metadata: JsonObject;
  deduplicated?: boolean;
  score?: number | null;
  created_at: string;
  updated_at: string;
}

export interface UserMemoryProfileData {
  summary: string;
  role: string;
  working_style: string;
  interests: string[];
  durable_facts: string[];
}

export interface UpsertUserMemoryProfileRequest {
  summary?: string;
  role?: string;
  working_style?: string;
  interests?: string[];
  durable_facts?: string[];
}

export interface UserMemoryProfileResponse {
  exists: boolean;
  profile?: UserMemoryProfileData | null;
  rendered_markdown?: string | null;
}

export interface RunDreamReviewRequest {
  lookback_hours?: number;
  memory_limit?: number;
  consolidate?: boolean;
}

export interface DreamReviewResponse {
  status: string;
  reason?: string | null;
  app_id: string;
  user_id: string;
  profile_updated: boolean;
  merged: number;
  deleted: number;
  reviewed_count: number;
}

// --- Knowledge ---

export interface KnowledgeSearchRequest {
  query: string;
  top_k?: number;
  filters?: JsonObject | null;
  fusion_mode?: string | null;
  rrf_k?: number | null;
  expand_neighbors?: boolean | null;
  score_threshold?: number | null;
  rerank?: boolean | null;
}

export interface KnowledgeMultiSearchRequest {
  kb_ids?: string[];
  query: string;
  top_k?: number;
  filters?: JsonObject | null;
  fusion_mode?: string | null;
  rrf_k?: number | null;
  expand_neighbors?: boolean | null;
  score_threshold?: number | null;
  synthesize_answer?: boolean;
  rerank?: boolean | null;
}

export interface KnowledgeCitation {
  index: number;
  chunk_id?: string | null;
  document_id?: string | null;
  title?: string | null;
  score?: number | null;
}

export interface KnowledgeSearchHit {
  chunk_id?: string | null;
  document_id?: string | null;
  title?: string | null;
  content: string;
  score?: number | null;
  metadata: JsonObject;
  prev_chunk?: string | null;
  next_chunk?: string | null;
}

export interface KnowledgeMultiSearchResponse {
  results: KnowledgeSearchHit[];
  count: number;
  answer?: string | null;
  citations: KnowledgeCitation[];
  synthesized: boolean;
}

export interface KnowledgeChunkItem {
  id: string;
  app_id: string;
  knowledge_base_id: string;
  document_id: string;
  chunk_index: number;
  content: string;
  token_estimate: number;
  metadata: JsonObject;
  created_at?: string | null;
}

// --- A2UI ---

export interface A2uiCatalogListResponse {
  catalogs: JsonObject[];
  count: number;
}

// --- User Usage & Credits ---

export interface UserUsageSummary {
  app_id: string;
  user_id: string;
  total_billed_runs: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  cost_usd_micros: number;
}

export interface UserCreditWallet {
  wallet_id: string;
  app_id: string;
  user_id: string;
  balance_credits: number;
  enforce_balance: boolean;
  updated_at: string;
}

export interface UserCreditLedgerEntry {
  id: string;
  entry_type: string;
  amount_credits: number;
  balance_after_credits: number;
  reference_type?: string | null;
  reference_id?: string | null;
  model_key?: string | null;
  gateway_provider?: string | null;
  specs_json: JsonObject;
  description?: string | null;
  created_at: string;
}

// --- Media Generation & Tasks ---

export interface MediaPricingRuleSummary {
  id: string;
  app_id?: string | null;
  billing_mode: string;
  resolution: string;
  quality: string;
  credits_per_unit: number;
}

export interface MediaGatewayBindingSummary {
  id: string;
  app_id?: string | null;
  scope?: string | null;
  gateway_provider: string;
  upstream_model_name: string;
  priority: number;
}

export interface MediaModelCatalogItem {
  app_id?: string | null;
  scope?: string | null;
  model_key: string;
  modality: string;
  display_name: string;
  description?: string | null;
  capabilities: JsonObject;
  is_active: boolean;
  pricing_rules: MediaPricingRuleSummary[];
  gateway_bindings: MediaGatewayBindingSummary[];
}

export interface GenerateImageRequest {
  prompt: string;
  model?: string | null;
  size?: string;
  quality?: string | null;
  n?: number;
  reference_artifact_filenames?: string[];
  conversation_id?: string | null;
}

export interface GeneratedImageArtifact {
  filename: string;
  version: number;
  mime_type: string;
  media_url: string;
  revised_prompt?: string | null;
}

export interface GenerateImageResponse {
  status: string;
  task_id: string;
  model_key: string;
  gateway_provider: string;
  credits_charged: number;
  filename: string;
  version: number;
  media_url: string;
  artifacts: GeneratedImageArtifact[];
  a2ui_operations: JsonObject[];
}

export interface GenerateVideoRequest {
  prompt: string;
  model?: string | null;
  duration?: number;
  resolution?: string;
  aspect_ratio?: string | null;
  first_frame_url?: string | null;
  last_frame_url?: string | null;
  first_frame_artifact?: string | null;
  first_frame_version?: number | null;
  last_frame_artifact?: string | null;
  last_frame_version?: number | null;
  conversation_id?: string | null;
}

export interface GenerateVideoResponse {
  status: string;
  task_id: string;
  upstream_task_id?: string | null;
  model_key: string;
  resolution: string;
  duration: number;
  reserved_credits: number;
  a2ui_operations: JsonObject[];
}

export interface MediaTaskResponse {
  task_id: string;
  upstream_task_id?: string | null;
  modality: string;
  model_key: string;
  gateway_provider?: string | null;
  status: string;
  progress: number;
  reserved_credits: number;
  charged_credits: number;
  filename?: string | null;
  version?: number | null;
  media_url?: string | null;
  error_code?: string | null;
  error_message?: string | null;
  a2ui_operations: JsonObject[];
  created_at: string;
  completed_at?: string | null;
}

// --- Routines & Inbound Triggers ---

export interface CreateRoutineRequest {
  agent_id: string;
  name: string;
  prompt: string;
  cron_expression: string;
  timezone?: string;
  description?: string | null;
  conversation_id?: string | null;
  allowed_secret_keys?: string[];
  config?: JsonObject;
  status?: string;
  user_id?: string | null;
}

export interface UpdateRoutineRequest {
  name?: string | null;
  prompt?: string | null;
  cron_expression?: string | null;
  timezone?: string | null;
  status?: string | null;
  allowed_secret_keys?: string[] | null;
  config?: JsonObject | null;
}

export interface RoutineResponse {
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
  status: string;
  allowed_secret_keys: string[];
  config: JsonObject;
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

export interface TriggerAgentRequest {
  event_type?: string;
  event_id?: string | null;
  source?: string | null;
  message?: string | null;
  payload?: JsonObject;
  conversation_id?: string | null;
  title?: string | null;
  state?: JsonObject | null;
  file_ids?: string[] | null;
  headless?: boolean;
  allowed_secret_keys?: string[];
  auto_resume_on_crash?: boolean;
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

// --- End-User Tool Credentials ---

export interface UpsertUserCredentialRequest {
  auth_type?: string;
  access_token?: string | null;
  refresh_token?: string | null;
  expires_at?: number | null;
  client_id?: string | null;
  api_key?: string | null;
}

export interface UserCredentialSummaryResponse {
  credential_key: string;
  auth_type: string;
  has_refresh_token: boolean;
  expires_at?: number | null;
  created_at: string;
  updated_at: string;
}

// --- User Usage Records ---

export interface UserUsageRecordItem {
  id: string;
  run_id: string;
  conversation_id: string;
  agent_id: string;
  model_provider: string;
  model_name: string;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  cost_usd_micros: number;
  created_at: string;
}

// --- ADK Session Bindings & Artifacts ---

export interface AdkSessionBinding {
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

export interface SaveArtifactRequest {
  filename: string;
  mime_type?: string;
  content_text?: string | null;
  content_base64?: string | null;
  scope?: "session" | "user" | string;
  custom_metadata?: JsonObject | null;
}

export interface ArtifactVersionInfo {
  filename: string;
  version: number;
  mime_type: string;
  canonical_uri: string;
  custom_metadata: JsonObject;
}

export interface ArtifactDetail {
  filename: string;
  version: number;
  mime_type: string;
  content_text?: string | null;
  content_base64: string;
  canonical_uri: string;
  custom_metadata: JsonObject;
}

// --- Model Catalog ---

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

// --- Knowledge Base & Documents ---

export interface KnowledgeBase {
  id: string;
  app_id: string;
  name: string;
  description?: string | null;
  chunk_size: number;
  chunk_overlap: number;
  embedding_dim: number;
  embedding_provider?: string | null;
  embedding_model?: string | null;
  is_active: boolean;
  created_at: string;
  updated_at: string;
}

export interface KnowledgeDocument {
  id: string;
  app_id: string;
  knowledge_base_id: string;
  title: string;
  source_type: string;
  source_file_id?: string | null;
  owner_user_id?: string | null;
  visibility: string;
  content_hash: string;
  status: string;
  chunk_count: number;
  metadata: JsonObject;
  created_at: string;
  updated_at: string;
}

// --- Sandboxes ---

export interface SandboxInfo {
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
  resource_limits: JsonObject;
  policy_snapshot: JsonObject;
  recovery_count: number;
  last_error?: string | null;
  closed_at?: string | null;
  created_at: string;
  updated_at: string;
}

export interface RenewSandboxRequest {
  ttl_seconds?: number | null;
}

export interface SandboxAuditLog {
  id: string;
  app_id: string;
  actor_user_id?: string | null;
  action: string;
  resource_type: string;
  resource_id: string;
  details: JsonObject;
  created_at: string;
}

// --- Agent Catalog & Declarative App Blueprints ---

export interface AgentPresetSummary {
  id: string;
  name: string;
  category: string;
  description: string;
  template_type: string;
  parameters_schema: JsonObject;
}

export interface AppBlueprintExport {
  schema_version: string;
  app_id: string;
  app_slug: string;
  app_name: string;
  knowledge_bases: JsonObject[];
  tools: JsonObject[];
  agents: JsonObject[];
  routines: JsonObject[];
}

export interface AppBlueprintApplyRequest {
  schema_version?: "1.0";
  dry_run?: boolean;
  publish_agents?: boolean;
  knowledge_bases?: JsonObject[];
  tools?: JsonObject[];
  agents?: JsonObject[];
  routines?: JsonObject[];
}

export interface BlueprintApplySummary {
  knowledge_bases_created: number;
  knowledge_bases_updated: number;
  knowledge_bases_unchanged: number;
  tools_created: number;
  tools_updated: number;
  tools_unchanged: number;
  agents_created: number;
  agents_updated: number;
  agents_unchanged: number;
  routines_created: number;
  routines_updated: number;
  routines_unchanged: number;
  documents_ingested: number;
}

export interface BlueprintItemResult {
  id?: string | null;
  key: string;
  action: "created" | "updated" | "unchanged";
  version?: number | null;
  published_version?: number | null;
}

export interface AppBlueprintApplyResponse {
  schema_version: string;
  dry_run: boolean;
  valid: boolean;
  summary: BlueprintApplySummary;
  knowledge_bases: BlueprintItemResult[];
  tools: BlueprintItemResult[];
  agents: BlueprintItemResult[];
  routines: BlueprintItemResult[];
  agent_ids_by_slug: Record<string, string>;
  warnings: string[];
}
