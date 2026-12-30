package com.saasagent.sdk.protocol

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject

// --- Runtime Auth ---

@Serializable
data class RuntimeRefreshRequest(
    @SerialName("refresh_token")
    val refreshToken: String,
    @SerialName("expires_in_minutes")
    val expiresInMinutes: Int? = null,
)

@Serializable
data class RuntimeLogoutRequest(
    @SerialName("refresh_token")
    val refreshToken: String? = null,
    @SerialName("revoke_all")
    val revokeAll: Boolean = false,
)

@Serializable
data class WsTicketResponse(
    val ticket: String,
    @SerialName("expires_in")
    val expiresIn: Int,
)

// --- Users & Apps ---

@Serializable
data class UserProfile(
    val id: String,
    @SerialName("app_id")
    val appId: String,
    @SerialName("external_sub")
    val externalSub: String,
    @SerialName("display_name")
    val displayName: String,
    val email: String? = null,
    val status: String,
    @SerialName("auth_type")
    val authType: String,
    @SerialName("is_app_client")
    val isAppClient: Boolean,
    val delegated: Boolean,
    val scopes: List<String> = emptyList(),
    @SerialName("created_at")
    val createdAt: String,
    @SerialName("updated_at")
    val updatedAt: String,
)

@Serializable
data class UpdateMyProfileRequest(
    @SerialName("display_name")
    val displayName: String? = null,
    val email: String? = null,
)

@Serializable
data class AppInfo(
    val id: String,
    val slug: String,
    val name: String,
    val status: String,
    @SerialName("rpm_limit")
    val rpmLimit: Int,
    @SerialName("tpm_limit")
    val tpmLimit: Int,
    @SerialName("max_concurrent_runs")
    val maxConcurrentRuns: Int,
    @SerialName("current_user_id")
    val currentUserId: String,
    @SerialName("auth_type")
    val authType: String,
    @SerialName("is_app_client")
    val isAppClient: Boolean,
)

@Serializable
data class BoundAgent(
    val id: String,
    @SerialName("app_id")
    val appId: String,
    @SerialName("agent_id")
    val agentId: String,
    @SerialName("agent_slug")
    val agentSlug: String,
    @SerialName("agent_name")
    val agentName: String,
    @SerialName("agent_owner_app_id")
    val agentOwnerAppId: String,
    @SerialName("is_enabled")
    val isEnabled: Boolean,
    @SerialName("allowed_tools_override")
    val allowedToolsOverride: List<String>? = null,
    @SerialName("config_override")
    val configOverride: JsonObject = JsonObject(emptyMap()),
    @SerialName("created_at")
    val createdAt: String,
    @SerialName("updated_at")
    val updatedAt: String,
)

// --- Conversations ---

@Serializable
data class CreateConversationRequest(
    @SerialName("agent_id")
    val agentId: String,
    val title: String = "New Conversation",
    val metadata: JsonObject = JsonObject(emptyMap()),
)

@Serializable
data class UpdateConversationRequest(
    val title: String? = null,
    val status: String? = null,
    val metadata: JsonObject? = null,
)

@Serializable
data class Conversation(
    val id: String,
    @SerialName("app_id")
    val appId: String,
    @SerialName("user_id")
    val userId: String,
    @SerialName("agent_id")
    val agentId: String,
    val title: String,
    val status: String,
    @SerialName("active_adk_session_id")
    val activeAdkSessionId: String? = null,
    @SerialName("session_generation")
    val sessionGeneration: Int = 1,
    val metadata: JsonObject = JsonObject(emptyMap()),
    @SerialName("created_at")
    val createdAt: String,
    @SerialName("updated_at")
    val updatedAt: String,
)

@Serializable
data class ConversationState(
    @SerialName("conversation_id")
    val conversationId: String,
    @SerialName("adk_session_id")
    val adkSessionId: String,
    val state: JsonObject = JsonObject(emptyMap()),
    @SerialName("user_state")
    val userState: JsonObject = JsonObject(emptyMap()),
    val messages: List<JsonObject> = emptyList(),
    @SerialName("event_count")
    val eventCount: Int = 0,
    @SerialName("compaction_count")
    val compactionCount: Int = 0,
    val compactions: List<JsonObject> = emptyList(),
)

@Serializable
data class RewindConversationRequest(
    @SerialName("rewind_before_invocation_id")
    val rewindBeforeInvocationId: String,
)

// --- Runs ---

@Serializable
enum class RunStatus {
    @SerialName("queued")
    QUEUED,
    @SerialName("running")
    RUNNING,
    @SerialName("paused")
    PAUSED,
    @SerialName("cancelling")
    CANCELLING,
    @SerialName("cancelled")
    CANCELLED,
    @SerialName("completed")
    COMPLETED,
    @SerialName("failed")
    FAILED;

    val isTerminal: Boolean
        get() = this == COMPLETED || this == FAILED || this == CANCELLED

    val isActive: Boolean
        get() = this == QUEUED || this == RUNNING || this == CANCELLING

    companion object {
        fun fromWire(value: String): RunStatus {
            return entries.firstOrNull { it.name.equals(value, ignoreCase = true) } ?: FAILED
        }
    }
}

@Serializable
data class CreateRunRequest(
    val message: String? = null,
    val state: JsonObject? = null,
    @SerialName("agui_input")
    val aguiInput: RunAgentInput? = null,
    @SerialName("forwarded_props")
    val forwardedProps: JsonObject? = null,
    @SerialName("file_ids")
    val fileIds: List<String> = emptyList(),
    @SerialName("auto_resume_on_crash")
    val autoResumeOnCrash: Boolean = false,
)

@Serializable
data class ResumeRunRequest(
    val confirmed: Boolean = true,
    val payload: JsonObject = JsonObject(emptyMap()),
    @SerialName("interrupt_id")
    val interruptId: String? = null,
    @SerialName("tool_call_id")
    val toolCallId: String? = null,
    val status: String? = null,
)

@Serializable
data class RunInfo(
    val id: String,
    @SerialName("parent_run_id")
    val parentRunId: String? = null,
    @SerialName("resumed_by_run_id")
    val resumedByRunId: String? = null,
    @SerialName("app_id")
    val appId: String,
    @SerialName("user_id")
    val userId: String,
    @SerialName("conversation_id")
    val conversationId: String,
    @SerialName("agent_id")
    val agentId: String,
    @SerialName("adk_session_id")
    val adkSessionId: String,
    @SerialName("adk_invocation_id")
    val adkInvocationId: String? = null,
    @SerialName("idempotency_key")
    val idempotencyKey: String? = null,
    val status: String,
    @SerialName("worker_id")
    val workerId: String? = null,
    @SerialName("checkpoint_seq")
    val checkpointSeq: Int = 0,
    @SerialName("last_event_seq")
    val lastEventSeq: Int = 0,
    @SerialName("interrupt_payload")
    val interruptPayload: JsonObject? = null,
    @SerialName("auto_resume_on_crash")
    val autoResumeOnCrash: Boolean = false,
    @SerialName("error_code")
    val errorCode: String? = null,
    @SerialName("error_message")
    val errorMessage: String? = null,
    @SerialName("created_at")
    val createdAt: String,
    @SerialName("started_at")
    val startedAt: String? = null,
    @SerialName("finished_at")
    val finishedAt: String? = null,
) {
    val runStatus: RunStatus
        get() = RunStatus.fromWire(status)
}

@Serializable
data class RunEventHistoryItem(
    val seq: Int,
    @SerialName("event_type")
    val eventType: String,
    val payload: JsonObject,
    @SerialName("is_checkpoint")
    val isCheckpoint: Boolean = false,
    @SerialName("created_at")
    val createdAt: String,
)

@Serializable
data class RunStepsSummary(
    @SerialName("run_id")
    val runId: String,
    @SerialName("conversation_id")
    val conversationId: String,
    @SerialName("agent_id")
    val agentId: String,
    val status: String,
    @SerialName("total_events")
    val totalEvents: Int,
    @SerialName("event_counts")
    val eventCounts: Map<String, Int> = emptyMap(),
    val steps: List<JsonObject> = emptyList(),
    val usage: JsonObject = JsonObject(emptyMap()),
    @SerialName("started_at")
    val startedAt: String? = null,
    @SerialName("finished_at")
    val finishedAt: String? = null,
    @SerialName("error_code")
    val errorCode: String? = null,
    @SerialName("error_message")
    val errorMessage: String? = null,
)

// --- Files ---

@Serializable
data class FileMetadata(
    val id: String,
    @SerialName("app_id")
    val appId: String,
    @SerialName("user_id")
    val userId: String,
    val filename: String,
    @SerialName("content_type")
    val contentType: String,
    @SerialName("size_bytes")
    val sizeBytes: Long,
    val sha256: String,
    @SerialName("storage_backend")
    val storageBackend: String,
    val purpose: String,
    val metadata: JsonObject = JsonObject(emptyMap()),
    @SerialName("created_at")
    val createdAt: String,
)

// --- Memories ---

@Serializable
data class UpsertMemoryRequest(
    val content: String,
    val category: String = "general",
    val importance: Double = 1.0,
    @SerialName("agent_id")
    val agentId: String? = null,
    val metadata: JsonObject = JsonObject(emptyMap()),
)

@Serializable
data class UpdateMemoryRequest(
    val content: String,
    val category: String? = null,
    val importance: Double? = null,
    val metadata: JsonObject? = null,
)

@Serializable
data class SearchMemoryRequest(
    val query: String,
    @SerialName("top_k")
    val topK: Int = 5,
    val category: String? = null,
    @SerialName("agent_id")
    val agentId: String? = null,
)

@Serializable
data class MergeMemoriesRequest(
    @SerialName("memory_ids")
    val memoryIds: List<String>,
    @SerialName("merged_content")
    val mergedContent: String? = null,
    val category: String? = null,
    val importance: Double? = null,
)

@Serializable
data class MemoryItem(
    val id: String,
    @SerialName("app_id")
    val appId: String,
    @SerialName("user_id")
    val userId: String,
    @SerialName("agent_id")
    val agentId: String? = null,
    val content: String,
    @SerialName("content_hash")
    val contentHash: String,
    val category: String,
    val importance: Double,
    val metadata: JsonObject = JsonObject(emptyMap()),
    val deduplicated: Boolean = false,
    val score: Double? = null,
    @SerialName("created_at")
    val createdAt: String,
    @SerialName("updated_at")
    val updatedAt: String,
)

@Serializable
data class UserMemoryProfileData(
    val summary: String = "",
    val role: String = "",
    @SerialName("working_style")
    val workingStyle: String = "",
    val interests: List<String> = emptyList(),
    @SerialName("durable_facts")
    val durableFacts: List<String> = emptyList(),
)

@Serializable
data class UpsertUserMemoryProfileRequest(
    val summary: String = "",
    val role: String = "",
    @SerialName("working_style")
    val workingStyle: String = "",
    val interests: List<String> = emptyList(),
    @SerialName("durable_facts")
    val durableFacts: List<String> = emptyList(),
)

@Serializable
data class UserMemoryProfileResponse(
    val exists: Boolean = false,
    val profile: UserMemoryProfileData? = null,
    @SerialName("rendered_markdown")
    val renderedMarkdown: String? = null,
)

@Serializable
data class RunDreamReviewRequest(
    @SerialName("lookback_hours")
    val lookbackHours: Int = 24,
    @SerialName("memory_limit")
    val memoryLimit: Int = 100,
    val consolidate: Boolean = true,
)

@Serializable
data class DreamReviewResponse(
    val status: String,
    val reason: String? = null,
    @SerialName("app_id")
    val appId: String,
    @SerialName("user_id")
    val userId: String,
    @SerialName("profile_updated")
    val profileUpdated: Boolean = false,
    val merged: Int = 0,
    val deleted: Int = 0,
    @SerialName("reviewed_count")
    val reviewedCount: Int = 0,
)

// --- Knowledge ---

@Serializable
data class KnowledgeSearchRequest(
    val query: String,
    @SerialName("top_k")
    val topK: Int = 5,
    val filters: JsonObject? = null,
    @SerialName("fusion_mode")
    val fusionMode: String? = null,
    @SerialName("rrf_k")
    val rrfK: Int? = null,
    @SerialName("expand_neighbors")
    val expandNeighbors: Boolean? = null,
    @SerialName("score_threshold")
    val scoreThreshold: Double? = null,
    val rerank: Boolean? = null,
)

@Serializable
data class KnowledgeMultiSearchRequest(
    @SerialName("kb_ids")
    val kbIds: List<String> = listOf("*"),
    val query: String,
    @SerialName("top_k")
    val topK: Int = 8,
    val filters: JsonObject? = null,
    @SerialName("fusion_mode")
    val fusionMode: String? = null,
    @SerialName("rrf_k")
    val rrfK: Int? = null,
    @SerialName("expand_neighbors")
    val expandNeighbors: Boolean? = null,
    @SerialName("score_threshold")
    val scoreThreshold: Double? = null,
    @SerialName("synthesize_answer")
    val synthesizeAnswer: Boolean = false,
    val rerank: Boolean? = null,
)

@Serializable
data class KnowledgeCitation(
    val index: Int = 0,
    @SerialName("chunk_id")
    val chunkId: String? = null,
    @SerialName("document_id")
    val documentId: String? = null,
    val title: String? = null,
    val score: Double? = null,
)

@Serializable
data class KnowledgeMultiSearchResponse(
    val results: List<KnowledgeSearchHit> = emptyList(),
    val count: Int = 0,
    val answer: String? = null,
    val citations: List<KnowledgeCitation> = emptyList(),
    val synthesized: Boolean = false,
)

@Serializable
data class KnowledgeChunkItem(
    val id: String,
    @SerialName("app_id")
    val appId: String,
    @SerialName("knowledge_base_id")
    val knowledgeBaseId: String,
    @SerialName("document_id")
    val documentId: String,
    @SerialName("chunk_index")
    val chunkIndex: Int,
    val content: String = "",
    @SerialName("token_estimate")
    val tokenEstimate: Int = 0,
    val metadata: JsonObject = JsonObject(emptyMap()),
    @SerialName("created_at")
    val createdAt: String? = null,
)

@Serializable
data class KnowledgeSearchHit(
    @SerialName("chunk_id")
    val chunkId: String? = null,
    @SerialName("document_id")
    val documentId: String? = null,
    val title: String? = null,
    val content: String = "",
    val score: Double? = null,
    val metadata: JsonObject = JsonObject(emptyMap()),
    @SerialName("prev_chunk")
    val prevChunk: String? = null,
    @SerialName("next_chunk")
    val nextChunk: String? = null,
)

// --- A2UI ---

@Serializable
data class A2uiCatalogListResponse(
    val catalogs: List<JsonObject> = emptyList(),
    val count: Int = 0,
)

// --- User Usage & Credits ---

@Serializable
data class UserUsageSummary(
    @SerialName("app_id")
    val appId: String,
    @SerialName("user_id")
    val userId: String,
    @SerialName("total_billed_runs")
    val totalBilledRuns: Int = 0,
    @SerialName("prompt_tokens")
    val promptTokens: Long = 0,
    @SerialName("completion_tokens")
    val completionTokens: Long = 0,
    @SerialName("total_tokens")
    val totalTokens: Long = 0,
    @SerialName("cost_usd_micros")
    val costUsdMicros: Long = 0,
)

@Serializable
data class UserCreditWallet(
    @SerialName("wallet_id")
    val walletId: String,
    @SerialName("app_id")
    val appId: String,
    @SerialName("user_id")
    val userId: String,
    @SerialName("balance_credits")
    val balanceCredits: Long = 0L,
    @SerialName("enforce_balance")
    val enforceBalance: Boolean = true,
    @SerialName("updated_at")
    val updatedAt: String,
)

@Serializable
data class UserCreditLedgerEntry(
    val id: String,
    @SerialName("entry_type")
    val entryType: String,
    @SerialName("amount_credits")
    val amountCredits: Long,
    @SerialName("balance_after_credits")
    val balanceAfterCredits: Long,
    @SerialName("reference_type")
    val referenceType: String? = null,
    @SerialName("reference_id")
    val referenceId: String? = null,
    @SerialName("model_key")
    val modelKey: String? = null,
    @SerialName("gateway_provider")
    val gatewayProvider: String? = null,
    @SerialName("specs_json")
    val specsJson: JsonObject = JsonObject(emptyMap()),
    val description: String? = null,
    @SerialName("created_at")
    val createdAt: String,
)

// --- Media Generation & Tasks ---

@Serializable
data class MediaPricingRuleSummary(
    val id: String,
    @SerialName("app_id")
    val appId: String? = null,
    @SerialName("billing_mode")
    val billingMode: String,
    val resolution: String,
    val quality: String,
    @SerialName("credits_per_unit")
    val creditsPerUnit: Long,
)

@Serializable
data class MediaGatewayBindingSummary(
    val id: String,
    @SerialName("app_id")
    val appId: String? = null,
    val scope: String? = null,
    @SerialName("gateway_provider")
    val gatewayProvider: String,
    @SerialName("upstream_model_name")
    val upstreamModelName: String,
    val priority: Int,
)

@Serializable
data class MediaModelCatalogItem(
    @SerialName("app_id")
    val appId: String? = null,
    val scope: String? = null,
    @SerialName("model_key")
    val modelKey: String,
    val modality: String,
    @SerialName("display_name")
    val displayName: String,
    val description: String? = null,
    val capabilities: JsonObject = JsonObject(emptyMap()),
    @SerialName("is_active")
    val isActive: Boolean = true,
    @SerialName("pricing_rules")
    val pricingRules: List<MediaPricingRuleSummary> = emptyList(),
    @SerialName("gateway_bindings")
    val gatewayBindings: List<MediaGatewayBindingSummary> = emptyList(),
)

@Serializable
data class GenerateImageRequest(
    val prompt: String,
    val model: String? = null,
    val size: String = "1024x1024",
    val quality: String? = null,
    val n: Int = 1,
    @SerialName("reference_artifact_filenames")
    val referenceArtifactFilenames: List<String> = emptyList(),
    @SerialName("conversation_id")
    val conversationId: String? = null,
)

@Serializable
data class GeneratedImageArtifact(
    val filename: String,
    val version: Int,
    @SerialName("mime_type")
    val mimeType: String,
    @SerialName("media_url")
    val mediaUrl: String,
    @SerialName("revised_prompt")
    val revisedPrompt: String? = null,
)

@Serializable
data class GenerateImageResponse(
    val status: String,
    @SerialName("task_id")
    val taskId: String,
    @SerialName("model_key")
    val modelKey: String,
    @SerialName("gateway_provider")
    val gatewayProvider: String,
    @SerialName("credits_charged")
    val creditsCharged: Long = 0L,
    val filename: String,
    val version: Int,
    @SerialName("media_url")
    val mediaUrl: String,
    val artifacts: List<GeneratedImageArtifact> = emptyList(),
    @SerialName("a2ui_operations")
    val a2uiOperations: List<JsonObject> = emptyList(),
)

@Serializable
data class GenerateVideoRequest(
    val prompt: String,
    val model: String? = null,
    val duration: Int = 5,
    val resolution: String = "768P",
    @SerialName("aspect_ratio")
    val aspectRatio: String? = "16:9",
    @SerialName("first_frame_url")
    val firstFrameUrl: String? = null,
    @SerialName("last_frame_url")
    val lastFrameUrl: String? = null,
    @SerialName("first_frame_artifact")
    val firstFrameArtifact: String? = null,
    @SerialName("first_frame_version")
    val firstFrameVersion: Int? = null,
    @SerialName("last_frame_artifact")
    val lastFrameArtifact: String? = null,
    @SerialName("last_frame_version")
    val lastFrameVersion: Int? = null,
    @SerialName("conversation_id")
    val conversationId: String? = null,
)

@Serializable
data class GenerateVideoResponse(
    val status: String,
    @SerialName("task_id")
    val taskId: String,
    @SerialName("upstream_task_id")
    val upstreamTaskId: String? = null,
    @SerialName("model_key")
    val modelKey: String,
    val resolution: String,
    val duration: Int,
    @SerialName("reserved_credits")
    val reservedCredits: Long = 0L,
    @SerialName("a2ui_operations")
    val a2uiOperations: List<JsonObject> = emptyList(),
)

@Serializable
data class MediaTaskResponse(
    @SerialName("task_id")
    val taskId: String,
    @SerialName("upstream_task_id")
    val upstreamTaskId: String? = null,
    val modality: String,
    @SerialName("model_key")
    val modelKey: String,
    @SerialName("gateway_provider")
    val gatewayProvider: String? = null,
    val status: String,
    val progress: Int = 0,
    @SerialName("reserved_credits")
    val reservedCredits: Long = 0L,
    @SerialName("charged_credits")
    val chargedCredits: Long = 0L,
    val filename: String? = null,
    val version: Int? = null,
    @SerialName("media_url")
    val mediaUrl: String? = null,
    @SerialName("error_code")
    val errorCode: String? = null,
    @SerialName("error_message")
    val errorMessage: String? = null,
    @SerialName("a2ui_operations")
    val a2uiOperations: List<JsonObject> = emptyList(),
    @SerialName("created_at")
    val createdAt: String,
    @SerialName("completed_at")
    val completedAt: String? = null,
)

@Serializable
data class CreateRoutineRequest(
    @SerialName("agent_id")
    val agentId: String,
    val name: String,
    val prompt: String,
    @SerialName("cron_expression")
    val cronExpression: String,
    val timezone: String = "UTC",
    val description: String? = null,
    @SerialName("conversation_id")
    val conversationId: String? = null,
    @SerialName("allowed_secret_keys")
    val allowedSecretKeys: List<String> = emptyList(),
    val config: JsonObject = JsonObject(emptyMap()),
    val status: String = "active",
    @SerialName("user_id")
    val userId: String? = null,
)

@Serializable
data class UpdateRoutineRequest(
    val name: String? = null,
    val prompt: String? = null,
    @SerialName("cron_expression")
    val cronExpression: String? = null,
    val timezone: String? = null,
    val status: String? = null,
    @SerialName("allowed_secret_keys")
    val allowedSecretKeys: List<String>? = null,
    val config: JsonObject? = null,
)

@Serializable
data class RoutineResponse(
    val id: String,
    @SerialName("app_id")
    val appId: String,
    @SerialName("user_id")
    val userId: String,
    @SerialName("agent_id")
    val agentId: String,
    @SerialName("conversation_id")
    val conversationId: String? = null,
    val name: String,
    val description: String? = null,
    val prompt: String,
    @SerialName("cron_expression")
    val cronExpression: String,
    val timezone: String,
    val status: String,
    @SerialName("allowed_secret_keys")
    val allowedSecretKeys: List<String> = emptyList(),
    val config: JsonObject = JsonObject(emptyMap()),
    @SerialName("next_run_at")
    val nextRunAt: String? = null,
    @SerialName("last_run_at")
    val lastRunAt: String? = null,
    @SerialName("last_run_id")
    val lastRunId: String? = null,
    @SerialName("last_status")
    val lastStatus: String? = null,
    @SerialName("last_error")
    val lastError: String? = null,
    @SerialName("run_count")
    val runCount: Int = 0,
    @SerialName("created_at")
    val createdAt: String,
    @SerialName("updated_at")
    val updatedAt: String,
)

@Serializable
data class TriggerRoutineResponse(
    @SerialName("routine_id")
    val routineId: String,
    @SerialName("run_id")
    val runId: String,
    @SerialName("conversation_id")
    val conversationId: String,
    val status: String,
    @SerialName("created_at")
    val createdAt: String,
)

@Serializable
data class TriggerAgentRequest(
    @SerialName("event_type")
    val eventType: String = "event",
    @SerialName("event_id")
    val eventId: String? = null,
    val source: String? = null,
    val message: String? = null,
    val payload: JsonObject = JsonObject(emptyMap()),
    @SerialName("conversation_id")
    val conversationId: String? = null,
    val title: String? = null,
    val state: JsonObject? = null,
    @SerialName("file_ids")
    val fileIds: List<String>? = null,
    val headless: Boolean = true,
    @SerialName("allowed_secret_keys")
    val allowedSecretKeys: List<String> = emptyList(),
    @SerialName("auto_resume_on_crash")
    val autoResumeOnCrash: Boolean = true,
)

@Serializable
data class TriggerAgentResponse(
    @SerialName("run_id")
    val runId: String,
    @SerialName("conversation_id")
    val conversationId: String,
    @SerialName("agent_id")
    val agentId: String,
    val status: String,
    @SerialName("event_type")
    val eventType: String,
    @SerialName("event_id")
    val eventId: String? = null,
    val deduplicated: Boolean = false,
    @SerialName("created_at")
    val createdAt: String,
)

@Serializable
data class UpsertUserCredentialRequest(
    @SerialName("auth_type")
    val authType: String = "oauth2",
    @SerialName("access_token")
    val accessToken: String? = null,
    @SerialName("refresh_token")
    val refreshToken: String? = null,
    @SerialName("expires_at")
    val expiresAt: Long? = null,
    @SerialName("client_id")
    val clientId: String? = null,
    @SerialName("api_key")
    val apiKey: String? = null,
)

@Serializable
data class UserCredentialSummaryResponse(
    @SerialName("credential_key")
    val credentialKey: String,
    @SerialName("auth_type")
    val authType: String,
    @SerialName("has_refresh_token")
    val hasRefreshToken: Boolean = false,
    @SerialName("expires_at")
    val expiresAt: Long? = null,
    @SerialName("created_at")
    val createdAt: String,
    @SerialName("updated_at")
    val updatedAt: String,
)

// --- User Token & Usage Records ---

@Serializable
data class IssueTokenRequest(
    @SerialName("expires_in_minutes")
    val expiresInMinutes: Int? = null,
)

@Serializable
data class UserUsageRecordItem(
    val id: String,
    @SerialName("run_id")
    val runId: String,
    @SerialName("conversation_id")
    val conversationId: String,
    @SerialName("agent_id")
    val agentId: String,
    @SerialName("model_provider")
    val modelProvider: String,
    @SerialName("model_name")
    val modelName: String,
    @SerialName("prompt_tokens")
    val promptTokens: Long = 0,
    @SerialName("completion_tokens")
    val completionTokens: Long = 0,
    @SerialName("total_tokens")
    val totalTokens: Long = 0,
    @SerialName("cost_usd_micros")
    val costUsdMicros: Long = 0,
    @SerialName("created_at")
    val createdAt: String,
)

// --- ADK Session Bindings & Artifacts ---

@Serializable
data class AdkSessionBinding(
    val id: String,
    @SerialName("app_id")
    val appId: String,
    @SerialName("user_id")
    val userId: String,
    @SerialName("conversation_id")
    val conversationId: String,
    @SerialName("agent_id")
    val agentId: String,
    @SerialName("adk_app_name")
    val adkAppName: String,
    @SerialName("adk_user_id")
    val adkUserId: String,
    @SerialName("adk_session_id")
    val adkSessionId: String,
    val generation: Int = 1,
    val status: String,
    @SerialName("created_at")
    val createdAt: String,
)

@Serializable
data class SaveArtifactRequest(
    val filename: String,
    @SerialName("mime_type")
    val mimeType: String = "text/plain",
    @SerialName("content_text")
    val contentText: String? = null,
    @SerialName("content_base64")
    val contentBase64: String? = null,
    val scope: String = "session",
    @SerialName("custom_metadata")
    val customMetadata: JsonObject? = null,
)

@Serializable
data class ArtifactVersionInfo(
    val filename: String,
    val version: Int,
    @SerialName("mime_type")
    val mimeType: String,
    @SerialName("canonical_uri")
    val canonicalUri: String = "",
    @SerialName("custom_metadata")
    val customMetadata: JsonObject = JsonObject(emptyMap()),
)

@Serializable
data class ArtifactDetail(
    val filename: String,
    val version: Int,
    @SerialName("mime_type")
    val mimeType: String,
    @SerialName("content_text")
    val contentText: String? = null,
    @SerialName("content_base64")
    val contentBase64: String,
    @SerialName("canonical_uri")
    val canonicalUri: String = "",
    @SerialName("custom_metadata")
    val customMetadata: JsonObject = JsonObject(emptyMap()),
)

// --- Model Catalog ---

@Serializable
data class ModelProviderInfo(
    val provider: String,
    @SerialName("display_name")
    val displayName: String,
    val models: List<String> = emptyList(),
    @SerialName("platform_configured")
    val platformConfigured: Boolean = false,
    @SerialName("byok_configured")
    val byokConfigured: Boolean = false,
    @SerialName("byok_allowed_models")
    val byokAllowedModels: List<String> = emptyList(),
    @SerialName("supports_byok")
    val supportsByok: Boolean = true,
    @SerialName("supports_live_bidi")
    val supportsLiveBidi: Boolean = false,
)

@Serializable
data class ModelCatalogResponse(
    @SerialName("default_provider")
    val defaultProvider: String,
    @SerialName("default_model")
    val defaultModel: String,
    val providers: List<ModelProviderInfo> = emptyList(),
)

// --- Knowledge Base & Documents ---

@Serializable
data class KnowledgeBase(
    val id: String,
    @SerialName("app_id")
    val appId: String,
    val name: String,
    val description: String? = null,
    @SerialName("chunk_size")
    val chunkSize: Int = 800,
    @SerialName("chunk_overlap")
    val chunkOverlap: Int = 120,
    @SerialName("embedding_dim")
    val embeddingDim: Int = 64,
    @SerialName("embedding_provider")
    val embeddingProvider: String? = null,
    @SerialName("embedding_model")
    val embeddingModel: String? = null,
    @SerialName("is_active")
    val isActive: Boolean = true,
    @SerialName("created_at")
    val createdAt: String,
    @SerialName("updated_at")
    val updatedAt: String,
)

@Serializable
data class KnowledgeDocument(
    val id: String,
    @SerialName("app_id")
    val appId: String,
    @SerialName("knowledge_base_id")
    val knowledgeBaseId: String,
    val title: String,
    @SerialName("source_type")
    val sourceType: String = "text",
    @SerialName("source_file_id")
    val sourceFileId: String? = null,
    @SerialName("owner_user_id")
    val ownerUserId: String? = null,
    val visibility: String = "app",
    @SerialName("content_hash")
    val contentHash: String,
    val status: String,
    @SerialName("chunk_count")
    val chunkCount: Int = 0,
    val metadata: JsonObject = JsonObject(emptyMap()),
    @SerialName("created_at")
    val createdAt: String,
    @SerialName("updated_at")
    val updatedAt: String,
)

// --- Sandboxes ---

@Serializable
data class SandboxInfo(
    val id: String,
    @SerialName("app_id")
    val appId: String,
    @SerialName("user_id")
    val userId: String,
    @SerialName("conversation_id")
    val conversationId: String? = null,
    @SerialName("agent_id")
    val agentId: String? = null,
    @SerialName("adk_session_id")
    val adkSessionId: String,
    val scope: String,
    @SerialName("env_key")
    val envKey: String,
    @SerialName("backend_type")
    val backendType: String,
    @SerialName("external_sandbox_id")
    val externalSandboxId: String? = null,
    val image: String? = null,
    @SerialName("working_dir")
    val workingDir: String,
    val status: String,
    @SerialName("ttl_seconds")
    val ttlSeconds: Int,
    @SerialName("expires_at")
    val expiresAt: String,
    @SerialName("last_active_at")
    val lastActiveAt: String,
    @SerialName("resource_limits")
    val resourceLimits: JsonObject = JsonObject(emptyMap()),
    @SerialName("policy_snapshot")
    val policySnapshot: JsonObject = JsonObject(emptyMap()),
    @SerialName("recovery_count")
    val recoveryCount: Int = 0,
    @SerialName("last_error")
    val lastError: String? = null,
    @SerialName("closed_at")
    val closedAt: String? = null,
    @SerialName("created_at")
    val createdAt: String,
    @SerialName("updated_at")
    val updatedAt: String,
)

@Serializable
data class RenewSandboxRequest(
    @SerialName("ttl_seconds")
    val ttlSeconds: Int? = null,
)

@Serializable
data class SandboxAuditLog(
    val id: String,
    @SerialName("app_id")
    val appId: String,
    @SerialName("actor_user_id")
    val actorUserId: String? = null,
    val action: String,
    @SerialName("resource_type")
    val resourceType: String,
    @SerialName("resource_id")
    val resourceId: String,
    val details: JsonObject = JsonObject(emptyMap()),
    @SerialName("created_at")
    val createdAt: String,
)

// --- Agent Catalog & Declarative App Blueprints ---

@Serializable
data class AgentPresetSummary(
    val id: String,
    val name: String,
    val category: String,
    val description: String,
    @SerialName("template_type")
    val templateType: String,
    @SerialName("parameters_schema")
    val parametersSchema: JsonObject = JsonObject(emptyMap()),
)

@Serializable
data class BlueprintApplySummary(
    @SerialName("knowledge_bases_created")
    val knowledgeBasesCreated: Int = 0,
    @SerialName("knowledge_bases_updated")
    val knowledgeBasesUpdated: Int = 0,
    @SerialName("knowledge_bases_unchanged")
    val knowledgeBasesUnchanged: Int = 0,
    @SerialName("tools_created")
    val toolsCreated: Int = 0,
    @SerialName("tools_updated")
    val toolsUpdated: Int = 0,
    @SerialName("tools_unchanged")
    val toolsUnchanged: Int = 0,
    @SerialName("agents_created")
    val agentsCreated: Int = 0,
    @SerialName("agents_updated")
    val agentsUpdated: Int = 0,
    @SerialName("agents_unchanged")
    val agentsUnchanged: Int = 0,
    @SerialName("routines_created")
    val routinesCreated: Int = 0,
    @SerialName("routines_updated")
    val routinesUpdated: Int = 0,
    @SerialName("routines_unchanged")
    val routinesUnchanged: Int = 0,
    @SerialName("documents_ingested")
    val documentsIngested: Int = 0,
)

@Serializable
data class BlueprintItemResult(
    val id: String? = null,
    val key: String,
    val action: String,
    val version: Int? = null,
    @SerialName("published_version")
    val publishedVersion: Int? = null,
)

@Serializable
data class AppBlueprintApplyResponse(
    @SerialName("schema_version")
    val schemaVersion: String = "1.0",
    @SerialName("dry_run")
    val dryRun: Boolean = false,
    val valid: Boolean = true,
    val summary: BlueprintApplySummary = BlueprintApplySummary(),
    @SerialName("knowledge_bases")
    val knowledgeBases: List<BlueprintItemResult> = emptyList(),
    val tools: List<BlueprintItemResult> = emptyList(),
    val agents: List<BlueprintItemResult> = emptyList(),
    val routines: List<BlueprintItemResult> = emptyList(),
    @SerialName("agent_ids_by_slug")
    val agentIdsBySlug: Map<String, String> = emptyMap(),
    val warnings: List<String> = emptyList(),
)
