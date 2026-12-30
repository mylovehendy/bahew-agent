package com.saasagent.sdk

import com.saasagent.sdk.auth.AuthCoordinator
import com.saasagent.sdk.auth.InMemoryTokenStore
import com.saasagent.sdk.auth.RuntimeAuthOptions
import com.saasagent.sdk.auth.TokenSession
import com.saasagent.sdk.auth.TokenStore
import com.saasagent.sdk.protocol.A2uiCatalogListResponse
import com.saasagent.sdk.protocol.AdkSessionBinding
import com.saasagent.sdk.protocol.AgentPresetSummary
import com.saasagent.sdk.protocol.AguiSseFrame
import com.saasagent.sdk.protocol.AppBlueprintApplyResponse
import com.saasagent.sdk.protocol.AppInfo
import com.saasagent.sdk.protocol.ArtifactDetail
import com.saasagent.sdk.protocol.ArtifactVersionInfo
import com.saasagent.sdk.protocol.BoundAgent
import com.saasagent.sdk.protocol.Conversation
import com.saasagent.sdk.protocol.ConversationState
import com.saasagent.sdk.protocol.CreateConversationRequest
import com.saasagent.sdk.protocol.CreateRoutineRequest
import com.saasagent.sdk.protocol.CreateRunRequest
import com.saasagent.sdk.protocol.FileMetadata
import com.saasagent.sdk.protocol.GenerateImageRequest
import com.saasagent.sdk.protocol.GenerateImageResponse
import com.saasagent.sdk.protocol.GenerateVideoRequest
import com.saasagent.sdk.protocol.GenerateVideoResponse
import com.saasagent.sdk.protocol.IssueTokenRequest
import com.saasagent.sdk.protocol.KnowledgeBase
import com.saasagent.sdk.protocol.KnowledgeChunkItem
import com.saasagent.sdk.protocol.KnowledgeDocument
import com.saasagent.sdk.protocol.KnowledgeMultiSearchRequest
import com.saasagent.sdk.protocol.KnowledgeMultiSearchResponse
import com.saasagent.sdk.protocol.KnowledgeSearchHit
import com.saasagent.sdk.protocol.KnowledgeSearchRequest
import com.saasagent.sdk.protocol.MediaModelCatalogItem
import com.saasagent.sdk.protocol.DreamReviewResponse
import com.saasagent.sdk.protocol.MediaTaskResponse
import com.saasagent.sdk.protocol.MemoryItem
import com.saasagent.sdk.protocol.MergeMemoriesRequest
import com.saasagent.sdk.protocol.ModelCatalogResponse
import com.saasagent.sdk.protocol.RenewSandboxRequest
import com.saasagent.sdk.protocol.ResumeRunRequest
import com.saasagent.sdk.protocol.RewindConversationRequest
import com.saasagent.sdk.protocol.RoutineResponse
import com.saasagent.sdk.protocol.RunAgentInput
import com.saasagent.sdk.protocol.RunDreamReviewRequest
import com.saasagent.sdk.protocol.RunEventHistoryItem
import com.saasagent.sdk.protocol.RunInfo
import com.saasagent.sdk.protocol.RunStepsSummary
import com.saasagent.sdk.protocol.RuntimeLogoutRequest
import com.saasagent.sdk.protocol.RuntimeRefreshRequest
import com.saasagent.sdk.protocol.SaasAgentJson
import com.saasagent.sdk.protocol.SandboxAuditLog
import com.saasagent.sdk.protocol.SandboxInfo
import com.saasagent.sdk.protocol.SaveArtifactRequest
import com.saasagent.sdk.protocol.SearchMemoryRequest
import com.saasagent.sdk.protocol.TriggerAgentRequest
import com.saasagent.sdk.protocol.TriggerAgentResponse
import com.saasagent.sdk.protocol.TriggerRoutineResponse
import com.saasagent.sdk.protocol.UpdateConversationRequest
import com.saasagent.sdk.protocol.UpdateMemoryRequest
import com.saasagent.sdk.protocol.UpdateMyProfileRequest
import com.saasagent.sdk.protocol.UpdateRoutineRequest
import com.saasagent.sdk.protocol.UpsertMemoryRequest
import com.saasagent.sdk.protocol.UpsertUserCredentialRequest
import com.saasagent.sdk.protocol.UpsertUserMemoryProfileRequest
import com.saasagent.sdk.protocol.UserCredentialSummaryResponse
import com.saasagent.sdk.protocol.UserCreditLedgerEntry
import com.saasagent.sdk.protocol.UserCreditWallet
import com.saasagent.sdk.protocol.UserMemoryProfileResponse
import com.saasagent.sdk.protocol.UserProfile
import com.saasagent.sdk.protocol.UserUsageRecordItem
import com.saasagent.sdk.protocol.UserUsageSummary
import com.saasagent.sdk.protocol.WsTicketResponse
import com.saasagent.sdk.runtime.AlwaysOnlineNetworkMonitor
import com.saasagent.sdk.runtime.InMemoryRunCheckpointStore
import com.saasagent.sdk.runtime.NetworkMonitor
import com.saasagent.sdk.runtime.ResiliencePolicy
import com.saasagent.sdk.runtime.ResilientRunController
import com.saasagent.sdk.runtime.RunCheckpointStore
import com.saasagent.sdk.runtime.RunUiState
import com.saasagent.sdk.transport.ConversationWebSocketClient
import com.saasagent.sdk.transport.SaasAgentHttpClient
import kotlinx.coroutines.flow.Flow
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.JsonObject
import okhttp3.OkHttpClient
import java.util.UUID

data class SaasAgentConfig(
    val baseUrl: String,
    val tokenStore: TokenStore = InMemoryTokenStore(),
    val checkpointStore: RunCheckpointStore = InMemoryRunCheckpointStore(),
    val networkMonitor: NetworkMonitor = AlwaysOnlineNetworkMonitor(),
    val authOptions: RuntimeAuthOptions = RuntimeAuthOptions(),
    val resiliencePolicy: ResiliencePolicy = ResiliencePolicy(),
    val okHttpClient: OkHttpClient = SaasAgentHttpClient.defaultOkHttpClient(),
)

/**
 * Main entry point for the Kotlin / Android SaaS Agent SDK.
 *
 * Wraps multi-app REST APIs, single-flight token rotation, decoupled Run execution with
 * `after_seq` reconnection, AG-UI 1.0 SSE streaming, and bidirectional WebSocket / Live BIDI.
 */
class SaasAgentClient(
    val config: SaasAgentConfig,
) {
    private lateinit var httpClientRef: SaasAgentHttpClient

    val authCoordinator: AuthCoordinator = AuthCoordinator(
        tokenStore = config.tokenStore,
        refresher = { refreshToken ->
            httpClientRef.postUnauthenticatedJson(
                path = "/v1/auth/refresh",
                body = RuntimeRefreshRequest(refreshToken = refreshToken),
            )
        },
        options = config.authOptions,
    )

    val httpClient: SaasAgentHttpClient = SaasAgentHttpClient(
        baseUrl = config.baseUrl,
        okHttpClient = config.okHttpClient,
        authCoordinator = authCoordinator,
        authOptions = config.authOptions,
    ).also { httpClientRef = it }

    val runController: ResilientRunController = ResilientRunController(
        httpClient = httpClient,
        checkpointStore = config.checkpointStore,
        networkMonitor = config.networkMonitor,
        policy = config.resiliencePolicy,
    )

    val auth = AuthApi()
    val users = UsersApi()
    val apps = AppsApi()
    val conversations = ConversationsApi()
    val runs = RunsApi()
    val files = FilesApi()
    val media = MediaApi()
    val memories = MemoriesApi()
    val knowledge = KnowledgeApi()
    val routines = RoutinesApi()
    val sandboxes = SandboxesApi()
    val userCredentials = UserCredentialsApi()

    private fun encodePathSegments(pathValue: String): String {
        return pathValue.split("/").joinToString("/") { segment ->
            java.net.URLEncoder.encode(segment, Charsets.UTF_8.name()).replace("+", "%20")
        }
    }

    /**
     * Resolves a relative signed media path (e.g. `/v1/media/artifacts/<token>`) against
     * [SaasAgentConfig.baseUrl] so Coil / ExoPlayer can stream HTTP 206 Range media directly.
     */
    fun resolveMediaUrl(pathOrUrl: String): String {
        val trimmed = pathOrUrl.trim()
        if (trimmed.startsWith("http://") || trimmed.startsWith("https://")) {
            return trimmed
        }
        val base = config.baseUrl.trimEnd('/')
        val normalized = if (trimmed.startsWith("/")) trimmed else "/$trimmed"
        return "$base$normalized"
    }

    suspend fun setTokenSession(session: TokenSession) {
        authCoordinator.setSession(session)
    }

    suspend fun clearTokenSession() {
        authCoordinator.clearSession()
    }

    fun openWebSocket(conversationId: String): ConversationWebSocketClient {
        return ConversationWebSocketClient(httpClient = httpClient, conversationId = conversationId)
    }

    inner class AuthApi {
        suspend fun refresh(refreshToken: String, expiresInMinutes: Int? = null): TokenSession {
            val session: TokenSession = httpClient.postUnauthenticatedJson(
                path = "/v1/auth/refresh",
                body = RuntimeRefreshRequest(refreshToken = refreshToken, expiresInMinutes = expiresInMinutes),
            )
            authCoordinator.setSession(session)
            return session
        }

        suspend fun logout(refreshToken: String? = null, revokeAll: Boolean = false) {
            val currentRefresh = refreshToken ?: config.tokenStore.getSession()?.refreshToken
            runCatching {
                httpClient.postJson<RuntimeLogoutRequest, Unit>(
                    path = "/v1/auth/logout",
                    body = RuntimeLogoutRequest(refreshToken = currentRefresh, revokeAll = revokeAll),
                )
            }
            authCoordinator.clearSession()
        }

        suspend fun createWsTicket(): WsTicketResponse {
            return httpClient.postJson("/v1/auth/ws-ticket", emptyMap<String, String>())
        }
    }

    inner class UsersApi {
        suspend fun getMyProfile(): UserProfile = httpClient.getJson("/v1/users/me")

        suspend fun updateMyProfile(displayName: String? = null, email: String? = null): UserProfile {
            return httpClient.patchJson(
                path = "/v1/users/me",
                body = UpdateMyProfileRequest(displayName = displayName, email = email),
            )
        }

        suspend fun issueMyToken(expiresInMinutes: Int? = null): TokenSession {
            return httpClient.postJson(
                path = "/v1/users/me/token",
                body = IssueTokenRequest(expiresInMinutes = expiresInMinutes),
            )
        }

        suspend fun getMyUsageSummary(): UserUsageSummary = httpClient.getJson("/v1/users/me/usage")

        suspend fun listMyUsageRecords(limit: Int = 50): List<UserUsageRecordItem> {
            return httpClient.getJson(
                path = "/v1/users/me/usage/records",
                query = mapOf("limit" to limit.toString()),
            )
        }

        suspend fun getMyCredits(): UserCreditWallet = httpClient.getJson("/v1/users/me/credits")

        suspend fun getMyCreditLedger(limit: Int = 50): List<UserCreditLedgerEntry> {
            return httpClient.getJson(
                path = "/v1/users/me/credits/ledger",
                query = mapOf("limit" to limit.toString()),
            )
        }
    }

    inner class AppsApi {
        suspend fun getMyApp(): AppInfo = httpClient.getJson("/v1/apps/me")

        suspend fun listBoundAgents(): List<BoundAgent> = httpClient.getJson("/v1/apps/me/agents")

        suspend fun listModels(): ModelCatalogResponse = httpClient.getJson("/v1/models")

        suspend fun getAgentCapabilities(agentId: String): JsonObject {
            return httpClient.getJson("/v1/agents/$agentId/agui/capabilities")
        }

        suspend fun getAgentCatalog(): JsonObject = httpClient.getJson("/v1/agents/catalog")

        suspend fun listAgentPresets(): List<AgentPresetSummary> = httpClient.getJson("/v1/agents/presets")

        suspend fun exportBlueprint(): JsonObject = httpClient.getJson("/v1/apps/me/blueprint")

        suspend fun applyBlueprint(request: JsonObject): AppBlueprintApplyResponse {
            return httpClient.postJson(path = "/v1/apps/me/blueprint/apply", body = request)
        }

        suspend fun listA2uiCatalogs(): A2uiCatalogListResponse = httpClient.getJson("/v1/a2ui/catalogs")

        suspend fun getA2uiCatalog(catalogKind: String, version: String = "1.0"): JsonObject {
            return httpClient.getJson(
                path = "/v1/a2ui/catalogs/$catalogKind",
                query = mapOf("version" to version),
            )
        }

        suspend fun triggerAgent(
            agentId: String,
            request: TriggerAgentRequest,
            idempotencyKey: String? = null,
        ): TriggerAgentResponse {
            val headers = if (!idempotencyKey.isNullOrBlank()) {
                mapOf("Idempotency-Key" to idempotencyKey)
            } else {
                emptyMap()
            }
            return httpClient.postJson(
                path = "/v1/agents/$agentId/trigger",
                body = request,
                headers = headers,
            )
        }
    }

    inner class ConversationsApi {
        suspend fun create(
            agentId: String,
            title: String = "New Conversation",
            metadata: JsonObject = JsonObject(emptyMap()),
        ): Conversation {
            return httpClient.postJson(
                path = "/v1/conversations",
                body = CreateConversationRequest(agentId = agentId, title = title, metadata = metadata),
            )
        }

        suspend fun list(): List<Conversation> = httpClient.getJson("/v1/conversations")

        suspend fun get(conversationId: String): Conversation {
            return httpClient.getJson("/v1/conversations/$conversationId")
        }

        suspend fun update(
            conversationId: String,
            title: String? = null,
            status: String? = null,
            metadata: JsonObject? = null,
        ): Conversation {
            return httpClient.patchJson(
                path = "/v1/conversations/$conversationId",
                body = UpdateConversationRequest(title = title, status = status, metadata = metadata),
            )
        }

        suspend fun delete(conversationId: String) {
            httpClient.delete("/v1/conversations/$conversationId")
        }

        suspend fun getMessages(conversationId: String): List<JsonObject> {
            return httpClient.getJson("/v1/conversations/$conversationId/messages")
        }

        suspend fun getState(conversationId: String): ConversationState {
            return httpClient.getJson("/v1/conversations/$conversationId/state")
        }

        suspend fun rotateSession(conversationId: String): Conversation {
            return httpClient.postJson("/v1/conversations/$conversationId/rotate-session", emptyMap<String, String>())
        }

        suspend fun rewind(conversationId: String, rewindBeforeInvocationId: String): ConversationState {
            return httpClient.postJson(
                path = "/v1/conversations/$conversationId/rewind",
                body = RewindConversationRequest(rewindBeforeInvocationId = rewindBeforeInvocationId),
            )
        }

        suspend fun listAdkSessions(conversationId: String): List<AdkSessionBinding> {
            return httpClient.getJson("/v1/conversations/$conversationId/adk-sessions")
        }

        suspend fun saveArtifact(
            conversationId: String,
            request: SaveArtifactRequest,
        ): ArtifactVersionInfo {
            return httpClient.postJson("/v1/conversations/$conversationId/artifacts", request)
        }

        suspend fun listArtifacts(conversationId: String): List<String> {
            return httpClient.getJson("/v1/conversations/$conversationId/artifacts")
        }

        suspend fun listArtifactVersions(
            conversationId: String,
            filename: String,
        ): List<ArtifactVersionInfo> {
            val encoded = encodePathSegments(filename)
            return httpClient.getJson("/v1/conversations/$conversationId/artifacts/$encoded/versions")
        }

        suspend fun getArtifact(
            conversationId: String,
            filename: String,
            version: Int? = null,
        ): ArtifactDetail {
            val encoded = encodePathSegments(filename)
            return httpClient.getJson(
                path = "/v1/conversations/$conversationId/artifacts/$encoded",
                query = mapOf("version" to version?.toString()),
            )
        }

        suspend fun deleteArtifact(conversationId: String, filename: String) {
            val encoded = encodePathSegments(filename)
            httpClient.delete("/v1/conversations/$conversationId/artifacts/$encoded")
        }
    }

    inner class RunsApi {
        suspend fun create(
            conversationId: String,
            request: CreateRunRequest,
            idempotencyKey: String? = UUID.randomUUID().toString(),
        ): RunInfo {
            val headers = if (idempotencyKey != null) {
                mapOf("Idempotency-Key" to idempotencyKey)
            } else {
                emptyMap()
            }
            return httpClient.postJson(
                path = "/v1/conversations/$conversationId/runs",
                body = request,
                query = mapOf("stream" to "false"),
                headers = headers,
            )
        }

        suspend fun list(
            conversationId: String? = null,
            status: String? = null,
            limit: Int = 50,
            offset: Int = 0,
        ): List<RunInfo> {
            val path = if (conversationId != null) {
                "/v1/conversations/$conversationId/runs"
            } else {
                "/v1/runs"
            }
            return httpClient.getJson(
                path = path,
                query = mapOf(
                    "status" to status,
                    "limit" to limit.toString(),
                    "offset" to offset.toString(),
                ),
            )
        }

        suspend fun get(runId: String): RunInfo = httpClient.getJson("/v1/runs/$runId")

        suspend fun getEventsHistory(runId: String, afterSeq: Long = 0L): List<RunEventHistoryItem> {
            return httpClient.getJson(
                path = "/v1/runs/$runId/events/history",
                query = mapOf("after_seq" to afterSeq.toString()),
            )
        }

        suspend fun getSteps(runId: String): RunStepsSummary {
            return httpClient.getJson("/v1/runs/$runId/steps")
        }

        suspend fun cancel(runId: String): RunInfo {
            return httpClient.postJson("/v1/runs/$runId/cancel", emptyMap<String, String>())
        }

        suspend fun resume(
            runId: String,
            request: ResumeRunRequest,
            idempotencyKey: String? = UUID.randomUUID().toString(),
        ): RunInfo {
            val headers = if (idempotencyKey != null) {
                mapOf("Idempotency-Key" to idempotencyKey)
            } else {
                emptyMap()
            }
            return httpClient.postJson(
                path = "/v1/runs/$runId/resume",
                body = request,
                headers = headers,
            )
        }

        fun streamEventsRaw(runId: String, afterSeq: Long = 0L): Flow<AguiSseFrame> {
            return httpClient.streamSse(
                method = "GET",
                path = "/v1/runs/$runId/events",
                query = mapOf("after_seq" to afterSeq.toString()),
                headers = mapOf("Last-Event-ID" to afterSeq.toString()),
            )
        }

        fun sendMessageAndStream(
            conversationId: String,
            message: String? = null,
            fileIds: List<String> = emptyList(),
            state: JsonObject? = null,
            aguiInput: RunAgentInput? = null,
            forwardedProps: JsonObject? = null,
            autoResumeOnCrash: Boolean = false,
            idempotencyKey: String = UUID.randomUUID().toString(),
        ): Flow<AguiSseFrame> {
            return runController.sendMessageAndStream(
                conversationId = conversationId,
                request = CreateRunRequest(
                    message = message,
                    state = state,
                    aguiInput = aguiInput,
                    forwardedProps = forwardedProps,
                    fileIds = fileIds,
                    autoResumeOnCrash = autoResumeOnCrash,
                ),
                idempotencyKey = idempotencyKey,
            )
        }

        fun streamWithReconnect(runId: String, afterSeq: Long = 0L): Flow<AguiSseFrame> {
            return runController.streamRunWithReconnect(runId = runId, afterSeq = afterSeq)
        }

        fun followRunChain(runId: String, afterSeq: Long = 0L): Flow<AguiSseFrame> {
            return runController.followRunChain(runId = runId, afterSeq = afterSeq)
        }

        fun resumeAndStream(
            pausedRunId: String,
            confirmed: Boolean = true,
            payload: JsonObject = JsonObject(emptyMap()),
            interruptId: String? = null,
            toolCallId: String? = null,
            status: String? = null,
            idempotencyKey: String = UUID.randomUUID().toString(),
        ): Flow<AguiSseFrame> {
            return runController.resumeRunAndStream(
                pausedRunId = pausedRunId,
                request = ResumeRunRequest(
                    confirmed = confirmed,
                    payload = payload,
                    interruptId = interruptId,
                    toolCallId = toolCallId,
                    status = status,
                ),
                idempotencyKey = idempotencyKey,
            )
        }

        fun observeUiState(frames: Flow<AguiSseFrame>, coalesceWindowMs: Long = 33L): Flow<RunUiState> {
            return runController.observeReducedState(frames = frames, coalesceWindowMs = coalesceWindowMs)
        }

        suspend fun reconcilePending(conversationId: String? = null): List<RunInfo> {
            return runController.reconcilePendingRuns(conversationId)
        }
    }

    inner class FilesApi {
        suspend fun upload(
            filename: String,
            contentType: String,
            bytes: ByteArray,
            purpose: String = "attachment",
            metadata: JsonObject? = null,
        ): FileMetadata {
            val metadataStr = metadata?.let { SaasAgentJson.encodeToString(it) }
            return httpClient.postMultipartFile(
                path = "/v1/files",
                filename = filename,
                contentType = contentType,
                bytes = bytes,
                purpose = purpose,
                metadataJson = metadataStr,
            )
        }

        suspend fun list(purpose: String? = null, limit: Int = 50, offset: Int = 0): List<FileMetadata> {
            return httpClient.getJson(
                path = "/v1/files",
                query = mapOf(
                    "purpose" to purpose,
                    "limit" to limit.toString(),
                    "offset" to offset.toString(),
                ),
            )
        }

        suspend fun getMetadata(fileId: String): FileMetadata = httpClient.getJson("/v1/files/$fileId")

        suspend fun downloadBytes(fileId: String): ByteArray = httpClient.downloadBytes("/v1/files/$fileId/content")

        suspend fun delete(fileId: String) = httpClient.delete("/v1/files/$fileId")
    }

    inner class MediaApi {
        suspend fun listModels(modality: String? = null): List<MediaModelCatalogItem> {
            return httpClient.getJson(
                path = "/v1/media/models",
                query = mapOf("modality" to modality),
            )
        }

        suspend fun generateImages(request: GenerateImageRequest): GenerateImageResponse {
            return httpClient.postJson("/v1/media/images/generate", request)
        }

        suspend fun generateVideo(request: GenerateVideoRequest): GenerateVideoResponse {
            return httpClient.postJson("/v1/media/videos/generate", request)
        }

        suspend fun getTask(taskId: String, sync: Boolean = true): MediaTaskResponse {
            return httpClient.getJson(
                path = "/v1/media/tasks/$taskId",
                query = mapOf("sync" to sync.toString()),
            )
        }

        suspend fun cancelTask(taskId: String): MediaTaskResponse {
            return httpClient.postJson("/v1/media/tasks/$taskId/cancel", emptyMap<String, String>())
        }
    }

    inner class MemoriesApi {
        suspend fun upsert(request: UpsertMemoryRequest): MemoryItem {
            return httpClient.postJson("/v1/memories", request)
        }

        suspend fun list(category: String? = null, limit: Int = 50): List<MemoryItem> {
            return httpClient.getJson(
                path = "/v1/memories",
                query = mapOf("category" to category, "limit" to limit.toString()),
            )
        }

        suspend fun search(request: SearchMemoryRequest): List<MemoryItem> {
            return httpClient.postJson("/v1/memories/search", request)
        }

        suspend fun merge(request: MergeMemoriesRequest): MemoryItem {
            return httpClient.postJson("/v1/memories/merge", request)
        }

        suspend fun update(memoryId: String, request: UpdateMemoryRequest): MemoryItem {
            return httpClient.putJson("/v1/memories/$memoryId", request)
        }

        suspend fun delete(memoryId: String) {
            httpClient.delete("/v1/memories/$memoryId")
        }

        suspend fun getProfile(): UserMemoryProfileResponse {
            return httpClient.getJson("/v1/memories/profile")
        }

        suspend fun updateProfile(request: UpsertUserMemoryProfileRequest): UserMemoryProfileResponse {
            return httpClient.putJson("/v1/memories/profile", request)
        }

        suspend fun runDreamReview(
            request: RunDreamReviewRequest = RunDreamReviewRequest(),
        ): DreamReviewResponse {
            return httpClient.postJson("/v1/memories/dream-review", request)
        }
    }

    inner class KnowledgeApi {
        suspend fun list(limit: Int = 50, offset: Int = 0): List<KnowledgeBase> {
            return httpClient.getJson(
                path = "/v1/knowledge-bases",
                query = mapOf("limit" to limit.toString(), "offset" to offset.toString()),
            )
        }

        suspend fun get(kbId: String): KnowledgeBase {
            return httpClient.getJson("/v1/knowledge-bases/$kbId")
        }

        suspend fun listDocuments(
            kbId: String,
            limit: Int = 50,
            offset: Int = 0,
        ): List<KnowledgeDocument> {
            return httpClient.getJson(
                path = "/v1/knowledge-bases/$kbId/documents",
                query = mapOf("limit" to limit.toString(), "offset" to offset.toString()),
            )
        }

        suspend fun getDocument(kbId: String, documentId: String): KnowledgeDocument {
            return httpClient.getJson("/v1/knowledge-bases/$kbId/documents/$documentId")
        }

        suspend fun search(
            kbId: String,
            query: String,
            topK: Int = 5,
            filters: JsonObject? = null,
            fusionMode: String? = null,
            rrfK: Int? = null,
            expandNeighbors: Boolean? = null,
            scoreThreshold: Double? = null,
            rerank: Boolean? = null,
        ): List<KnowledgeSearchHit> {
            return httpClient.postJson(
                path = "/v1/knowledge-bases/$kbId/search",
                body = KnowledgeSearchRequest(
                    query = query,
                    topK = topK,
                    filters = filters,
                    fusionMode = fusionMode,
                    rrfK = rrfK,
                    expandNeighbors = expandNeighbors,
                    scoreThreshold = scoreThreshold,
                    rerank = rerank,
                ),
            )
        }

        suspend fun searchMulti(
            request: KnowledgeMultiSearchRequest,
        ): KnowledgeMultiSearchResponse {
            return httpClient.postJson(
                path = "/v1/knowledge-bases/search",
                body = request,
            )
        }

        suspend fun listDocumentChunks(
            kbId: String,
            documentId: String,
            limit: Int = 50,
            offset: Int = 0,
        ): List<KnowledgeChunkItem> {
            return httpClient.getJson(
                path = "/v1/knowledge-bases/$kbId/documents/$documentId/chunks",
                query = mapOf(
                    "limit" to limit.toString(),
                    "offset" to offset.toString(),
                ),
            )
        }
    }

    inner class RoutinesApi {
        suspend fun create(request: CreateRoutineRequest): RoutineResponse {
            return httpClient.postJson("/v1/routines", request)
        }

        suspend fun list(
            userId: String? = null,
            status: String? = null,
            limit: Int = 50,
        ): List<RoutineResponse> {
            return httpClient.getJson(
                path = "/v1/routines",
                query = mapOf(
                    "user_id" to userId,
                    "status" to status,
                    "limit" to limit.toString(),
                ),
            )
        }

        suspend fun get(routineId: String): RoutineResponse {
            return httpClient.getJson("/v1/routines/$routineId")
        }

        suspend fun update(routineId: String, request: UpdateRoutineRequest): RoutineResponse {
            return httpClient.patchJson("/v1/routines/$routineId", request)
        }

        suspend fun delete(routineId: String) {
            httpClient.delete("/v1/routines/$routineId")
        }

        suspend fun triggerNow(routineId: String): TriggerRoutineResponse {
            return httpClient.postJson(
                path = "/v1/routines/$routineId/trigger",
                body = JsonObject(emptyMap()),
            )
        }
    }

    inner class SandboxesApi {
        suspend fun list(
            userId: String? = null,
            conversationId: String? = null,
            status: String? = null,
            limit: Int = 50,
            offset: Int = 0,
        ): List<SandboxInfo> {
            return httpClient.getJson(
                path = "/v1/sandboxes",
                query = mapOf(
                    "user_id" to userId,
                    "conversation_id" to conversationId,
                    "status" to status,
                    "limit" to limit.toString(),
                    "offset" to offset.toString(),
                ),
            )
        }

        suspend fun get(sandboxId: String): SandboxInfo {
            return httpClient.getJson("/v1/sandboxes/$sandboxId")
        }

        suspend fun renew(sandboxId: String, ttlSeconds: Int? = null): SandboxInfo {
            return httpClient.postJson(
                path = "/v1/sandboxes/$sandboxId/renew",
                body = RenewSandboxRequest(ttlSeconds = ttlSeconds),
            )
        }

        suspend fun delete(sandboxId: String) {
            httpClient.delete("/v1/sandboxes/$sandboxId")
        }

        suspend fun listAuditLogs(
            sandboxId: String,
            limit: Int = 100,
            offset: Int = 0,
        ): List<SandboxAuditLog> {
            return httpClient.getJson(
                path = "/v1/sandboxes/$sandboxId/audit-logs",
                query = mapOf("limit" to limit.toString(), "offset" to offset.toString()),
            )
        }
    }

    inner class UserCredentialsApi {
        suspend fun list(): List<UserCredentialSummaryResponse> {
            return httpClient.getJson("/v1/user-credentials")
        }

        suspend fun upsert(
            credentialKey: String,
            request: UpsertUserCredentialRequest,
        ): UserCredentialSummaryResponse {
            val encodedKey = java.net.URLEncoder.encode(credentialKey, Charsets.UTF_8.name())
            return httpClient.putJson("/v1/user-credentials/$encodedKey", request)
        }

        suspend fun delete(credentialKey: String) {
            val encodedKey = java.net.URLEncoder.encode(credentialKey, Charsets.UTF_8.name())
            httpClient.delete("/v1/user-credentials/$encodedKey")
        }
    }
}
