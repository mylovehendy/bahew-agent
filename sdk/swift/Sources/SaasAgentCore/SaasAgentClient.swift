import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

private let pathSegmentAllowed: CharacterSet = {
    var set = CharacterSet.alphanumerics
    set.insert(charactersIn: "-._~")
    return set
}()

private func encodePathSegment(_ value: String) -> String {
    value.addingPercentEncoding(withAllowedCharacters: pathSegmentAllowed) ?? value
}

private func encodePathSegments(_ pathValue: String) -> String {
    pathValue
        .split(separator: "/", omittingEmptySubsequences: false)
        .map { String($0).addingPercentEncoding(withAllowedCharacters: pathSegmentAllowed) ?? String($0) }
        .joined(separator: "/")
}

public struct SaasAgentConfig: Sendable {
    public let baseUrl: String
    public let token: String?
    public let platformAdminKey: String?
    public let tokenStore: TokenStore
    public let checkpointStore: RunCheckpointStore
    public let networkMonitor: NetworkMonitor
    public let authOptions: RuntimeAuthOptions
    public let resiliencePolicy: ResiliencePolicy
    public let transport: HTTPTransport
    public let wsConnector: WebSocketConnector?

    public init(
        baseUrl: String,
        token: String? = nil,
        platformAdminKey: String? = nil,
        tokenStore: TokenStore? = nil,
        checkpointStore: RunCheckpointStore? = nil,
        networkMonitor: NetworkMonitor? = nil,
        authOptions: RuntimeAuthOptions = RuntimeAuthOptions(),
        resiliencePolicy: ResiliencePolicy = ResiliencePolicy(),
        transport: HTTPTransport = URLSessionHTTPTransport(),
        wsConnector: WebSocketConnector? = nil
    ) {
        self.baseUrl = baseUrl
        self.token = token
        self.platformAdminKey = platformAdminKey
        self.tokenStore = tokenStore ?? InMemoryTokenStore(initial: token.map { TokenSession(accessToken: $0) })
        self.checkpointStore = checkpointStore ?? InMemoryRunCheckpointStore()
        self.networkMonitor = networkMonitor ?? AlwaysOnlineNetworkMonitor()
        self.authOptions = authOptions
        self.resiliencePolicy = resiliencePolicy
        self.transport = transport
        self.wsConnector = wsConnector
    }
}

/// Main entry point for the official Swift SaaS Agent SDK (iOS 15+ / macOS 12+ / Linux).
public final class SaasAgentClient: Sendable {
    public let config: SaasAgentConfig
    public let authCoordinator: AuthCoordinator
    public let httpClient: SaasAgentHTTPClient
    public let runController: ResilientRunController
    public let tokenStore: TokenStore
    public let checkpointStore: RunCheckpointStore
    public let networkMonitor: NetworkMonitor

    public let auth: AuthAPI
    public let users: UsersAPI
    public let apps: AppsAPI
    public let conversations: ConversationsAPI
    public let runs: RunsAPI
    public let files: FilesAPI
    public let media: MediaAPI
    public let memories: MemoriesAPI
    public let knowledge: KnowledgeAPI
    public let routines: RoutinesAPI
    public let sandboxes: SandboxesAPI
    public let userCredentials: UserCredentialsAPI

    public init(config: SaasAgentConfig) {
        self.config = config
        self.tokenStore = config.tokenStore
        self.checkpointStore = config.checkpointStore
        self.networkMonitor = config.networkMonitor

        final class HTTPBox: @unchecked Sendable {
            var client: SaasAgentHTTPClient?
        }
        let box = HTTPBox()
        let coordinator = AuthCoordinator(
            tokenStore: config.tokenStore,
            refresher: { refreshToken in
                guard let client = box.client else {
                    throw SaasAgentError.protocolError("HTTP client not initialized")
                }
                return try await client.postUnauthenticatedJSON(
                    "/v1/auth/refresh",
                    body: RuntimeRefreshRequest(refreshToken: refreshToken)
                )
            },
            options: config.authOptions
        )
        let http = SaasAgentHTTPClient(
            baseUrl: config.baseUrl,
            authCoordinator: coordinator,
            authOptions: config.authOptions,
            platformAdminKey: config.platformAdminKey,
            transport: config.transport
        )
        box.client = http

        let controller = ResilientRunController(
            httpClient: http,
            checkpointStore: config.checkpointStore,
            networkMonitor: config.networkMonitor,
            policy: config.resiliencePolicy
        )

        self.authCoordinator = coordinator
        self.httpClient = http
        self.runController = controller
        self.auth = AuthAPI(http: http, coordinator: coordinator)
        self.users = UsersAPI(http: http)
        self.apps = AppsAPI(http: http)
        self.conversations = ConversationsAPI(http: http)
        self.runs = RunsAPI(http: http, controller: controller)
        self.files = FilesAPI(http: http)
        self.media = MediaAPI(http: http)
        self.memories = MemoriesAPI(http: http)
        self.knowledge = KnowledgeAPI(http: http)
        self.routines = RoutinesAPI(http: http)
        self.sandboxes = SandboxesAPI(http: http)
        self.userCredentials = UserCredentialsAPI(http: http)
    }

    public convenience init(baseUrl: String, token: String? = nil) {
        self.init(config: SaasAgentConfig(baseUrl: baseUrl, token: token))
    }

    public func setTokenSession(_ session: TokenSession) async {
        await authCoordinator.setSession(session)
    }

    public func clearTokenSession() async {
        await authCoordinator.clearSession()
    }

    public func resolveMediaURL(_ pathOrUrl: String) -> String {
        let trimmed = pathOrUrl.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.hasPrefix("http://") || trimmed.hasPrefix("https://") {
            return trimmed
        }
        let normalized = trimmed.hasPrefix("/") ? trimmed : "/\(trimmed)"
        return "\(httpClient.baseUrl)\(normalized)"
    }

    public func openWebSocket(conversationId: String) -> ConversationWebSocketClient {
        ConversationWebSocketClient(
            httpClient: httpClient,
            conversationId: conversationId,
            connector: config.wsConnector
        )
    }
}

// MARK: - API Namespaces

public struct AuthAPI: Sendable {
    let http: SaasAgentHTTPClient
    let coordinator: AuthCoordinator

    public func refresh(refreshToken: String, expiresInMinutes: Int? = nil) async throws -> TokenSession {
        let session: TokenSession = try await http.postUnauthenticatedJSON(
            "/v1/auth/refresh",
            body: RuntimeRefreshRequest(refreshToken: refreshToken, expiresInMinutes: expiresInMinutes)
        )
        await coordinator.setSession(session)
        return session
    }

    public func logout(refreshToken: String? = nil, revokeAll: Bool = false) async {
        let existing = await coordinator.getSession()
        let rt = refreshToken ?? existing?.refreshToken
        try? await http.postNoContent("/v1/auth/logout", body: RuntimeLogoutRequest(refreshToken: rt, revokeAll: revokeAll))
        await coordinator.clearSession()
    }

    public func createWsTicket() async throws -> WsTicketResponse {
        try await http.postEmptyJSON("/v1/auth/ws-ticket")
    }
}

public struct UsersAPI: Sendable {
    let http: SaasAgentHTTPClient

    public func getMyProfile() async throws -> UserProfile {
        try await http.getJSON("/v1/users/me")
    }

    public func updateMyProfile(displayName: String? = nil, email: String? = nil) async throws -> UserProfile {
        try await http.patchJSON("/v1/users/me", body: UpdateMyProfileRequest(displayName: displayName, email: email))
    }

    public func issueMyToken(expiresInMinutes: Int? = nil) async throws -> TokenSession {
        try await http.postJSON("/v1/users/me/token", body: IssueTokenRequest(expiresInMinutes: expiresInMinutes))
    }

    public func getMyUsageSummary() async throws -> UserUsageSummary {
        try await http.getJSON("/v1/users/me/usage")
    }

    public func listMyUsageRecords(limit: Int = 50) async throws -> [UserUsageRecordItem] {
        try await http.getJSON("/v1/users/me/usage/records", query: ["limit": String(limit)])
    }

    public func getMyCredits() async throws -> UserCreditWallet {
        try await http.getJSON("/v1/users/me/credits")
    }

    public func getMyCreditLedger(limit: Int = 50) async throws -> [UserCreditLedgerEntry] {
        try await http.getJSON("/v1/users/me/credits/ledger", query: ["limit": String(limit)])
    }
}

public struct AppsAPI: Sendable {
    let http: SaasAgentHTTPClient

    public func getMyApp() async throws -> AppInfo {
        try await http.getJSON("/v1/apps/me")
    }

    public func listBoundAgents() async throws -> [BoundAgent] {
        try await http.getJSON("/v1/apps/me/agents")
    }

    public func listModels() async throws -> ModelCatalogResponse {
        try await http.getJSON("/v1/models")
    }

    public func getAgentCapabilities(agentId: String) async throws -> JSONObject {
        try await http.getJSON("/v1/agents/\(agentId)/agui/capabilities")
    }

    public func getAgentCatalog() async throws -> JSONObject {
        try await http.getJSON("/v1/agents/catalog")
    }

    public func listAgentPresets() async throws -> [AgentPresetSummary] {
        try await http.getJSON("/v1/agents/presets")
    }

    public func exportBlueprint() async throws -> JSONObject {
        try await http.getJSON("/v1/apps/me/blueprint")
    }

    public func applyBlueprint(_ request: JSONObject) async throws -> AppBlueprintApplyResponse {
        try await http.postJSON("/v1/apps/me/blueprint/apply", body: request)
    }

    public func listA2uiCatalogs() async throws -> A2uiCatalogListResponse {
        try await http.getJSON("/v1/a2ui/catalogs")
    }

    public func getA2uiCatalog(catalogKind: String, version: String = "1.0") async throws -> JSONObject {
        try await http.getJSON("/v1/a2ui/catalogs/\(catalogKind)", query: ["version": version])
    }

    public func triggerAgent(
        agentId: String,
        request: TriggerAgentRequest,
        idempotencyKey: String? = nil
    ) async throws -> TriggerAgentResponse {
        let hdrs = idempotencyKey.map { ["Idempotency-Key": $0] } ?? [:]
        return try await http.postJSON("/v1/agents/\(agentId)/trigger", body: request, headers: hdrs)
    }
}

public struct ConversationsAPI: Sendable {
    let http: SaasAgentHTTPClient

    public func create(agentId: String, title: String = "New Conversation", metadata: JSONObject = [:]) async throws -> Conversation {
        try await http.postJSON("/v1/conversations", body: CreateConversationRequest(agentId: agentId, title: title, metadata: metadata))
    }

    public func list() async throws -> [Conversation] {
        try await http.getJSON("/v1/conversations")
    }

    public func get(_ conversationId: String) async throws -> Conversation {
        try await http.getJSON("/v1/conversations/\(conversationId)")
    }

    public func update(_ conversationId: String, request: UpdateConversationRequest) async throws -> Conversation {
        try await http.patchJSON("/v1/conversations/\(conversationId)", body: request)
    }

    public func delete(_ conversationId: String) async throws {
        try await http.delete("/v1/conversations/\(conversationId)")
    }

    public func getMessages(_ conversationId: String) async throws -> [JSONObject] {
        try await http.getJSON("/v1/conversations/\(conversationId)/messages")
    }

    public func getState(_ conversationId: String) async throws -> ConversationState {
        try await http.getJSON("/v1/conversations/\(conversationId)/state")
    }

    public func rotateSession(_ conversationId: String) async throws -> Conversation {
        try await http.postEmptyJSON("/v1/conversations/\(conversationId)/rotate-session")
    }

    public func rewind(_ conversationId: String, rewindBeforeInvocationId: String) async throws -> ConversationState {
        try await http.postJSON(
            "/v1/conversations/\(conversationId)/rewind",
            body: RewindConversationRequest(rewindBeforeInvocationId: rewindBeforeInvocationId)
        )
    }

    public func listAdkSessions(_ conversationId: String) async throws -> [AdkSessionBinding] {
        try await http.getJSON("/v1/conversations/\(conversationId)/adk-sessions")
    }

    public func saveArtifact(_ conversationId: String, request: SaveArtifactRequest) async throws -> ArtifactVersionInfo {
        try await http.postJSON("/v1/conversations/\(conversationId)/artifacts", body: request)
    }

    public func listArtifacts(_ conversationId: String) async throws -> [String] {
        try await http.getJSON("/v1/conversations/\(conversationId)/artifacts")
    }

    public func listArtifactVersions(_ conversationId: String, filename: String) async throws -> [ArtifactVersionInfo] {
        let encoded = encodePathSegments(filename)
        return try await http.getJSON("/v1/conversations/\(conversationId)/artifacts/\(encoded)/versions")
    }

    public func getArtifact(_ conversationId: String, filename: String, version: Int? = nil) async throws -> ArtifactDetail {
        let encoded = encodePathSegments(filename)
        return try await http.getJSON(
            "/v1/conversations/\(conversationId)/artifacts/\(encoded)",
            query: ["version": version.map { String($0) }]
        )
    }

    public func deleteArtifact(_ conversationId: String, filename: String) async throws {
        let encoded = encodePathSegments(filename)
        try await http.delete("/v1/conversations/\(conversationId)/artifacts/\(encoded)")
    }
}

public struct RunsAPI: Sendable {
    let http: SaasAgentHTTPClient
    let controller: ResilientRunController

    public func create(
        conversationId: String,
        request: CreateRunRequest,
        idempotencyKey: String? = nil
    ) async throws -> RunInfo {
        let key = idempotencyKey ?? UUID().uuidString.lowercased()
        return try await http.postJSON(
            "/v1/conversations/\(conversationId)/runs",
            body: request,
            query: ["stream": "false"],
            headers: ["Idempotency-Key": key]
        )
    }

    public func list(conversationId: String? = nil, status: String? = nil, limit: Int = 50, offset: Int = 0) async throws -> [RunInfo] {
        let path = conversationId.map { "/v1/conversations/\($0)/runs" } ?? "/v1/runs"
        return try await http.getJSON(path, query: ["status": status, "limit": String(limit), "offset": String(offset)])
    }

    public func get(_ runId: String) async throws -> RunInfo {
        try await http.getJSON("/v1/runs/\(runId)")
    }

    public func getEventsHistory(_ runId: String, afterSeq: Int = 0) async throws -> [RunEventHistoryItem] {
        try await http.getJSON("/v1/runs/\(runId)/events/history", query: ["after_seq": String(afterSeq)])
    }

    public func getSteps(_ runId: String) async throws -> RunStepsSummary {
        try await http.getJSON("/v1/runs/\(runId)/steps")
    }

    public func cancel(_ runId: String) async throws -> RunInfo {
        try await http.postEmptyJSON("/v1/runs/\(runId)/cancel")
    }

    public func resume(_ runId: String, request: ResumeRunRequest, idempotencyKey: String? = nil) async throws -> RunInfo {
        let key = idempotencyKey ?? UUID().uuidString.lowercased()
        return try await http.postJSON("/v1/runs/\(runId)/resume", body: request, headers: ["Idempotency-Key": key])
    }

    public func streamEventsRaw(_ runId: String, afterSeq: Int = 0) -> AsyncThrowingStream<AguiSseFrame, Error> {
        http.streamSSE(
            "/v1/runs/\(runId)/events",
            method: "GET",
            query: ["after_seq": String(afterSeq)],
            headers: ["Last-Event-ID": String(afterSeq)]
        )
    }

    public func sendMessageAndStream(
        conversationId: String,
        message: String? = nil,
        fileIds: [String]? = nil,
        state: JSONObject? = nil,
        aguiInput: RunAgentInput? = nil,
        forwardedProps: JSONObject? = nil,
        autoResumeOnCrash: Bool = false,
        idempotencyKey: String? = nil,
        localTurnId: String? = nil
    ) -> AsyncThrowingStream<AguiSseFrame, Error> {
        controller.sendMessageAndStream(
            conversationId: conversationId,
            request: CreateRunRequest(
                message: message,
                state: state,
                aguiInput: aguiInput,
                forwardedProps: forwardedProps,
                fileIds: fileIds,
                autoResumeOnCrash: autoResumeOnCrash
            ),
            localTurnId: localTurnId,
            idempotencyKey: idempotencyKey
        )
    }

    public func streamWithReconnect(_ runId: String, afterSeq: Int = 0) -> AsyncThrowingStream<AguiSseFrame, Error> {
        controller.streamRunWithReconnect(runId: runId, afterSeq: afterSeq)
    }

    public func followRunChain(_ runId: String, afterSeq: Int = 0) -> AsyncThrowingStream<AguiSseFrame, Error> {
        controller.followRunChain(runId: runId, afterSeq: afterSeq)
    }

    public func resumeAndStream(
        pausedRunId: String,
        confirmed: Bool = true,
        payload: JSONObject = [:],
        interruptId: String? = nil,
        toolCallId: String? = nil,
        status: String? = nil,
        idempotencyKey: String? = nil
    ) -> AsyncThrowingStream<AguiSseFrame, Error> {
        controller.resumeRunAndStream(
            pausedRunId: pausedRunId,
            request: ResumeRunRequest(confirmed: confirmed, payload: payload, interruptId: interruptId, toolCallId: toolCallId, status: status),
            idempotencyKey: idempotencyKey
        )
    }

    public func observeUiState(_ frames: AsyncThrowingStream<AguiSseFrame, Error>, initialState: RunUiState = RunUiState()) -> AsyncThrowingStream<RunUiState, Error> {
        controller.observeReducedState(frames, initialState: initialState)
    }

    public func reconcilePending(conversationId: String? = nil) async -> [RunInfo] {
        await controller.reconcilePendingRuns(conversationId: conversationId)
    }
}

public struct FilesAPI: Sendable {
    let http: SaasAgentHTTPClient

    public func upload(
        filename: String,
        contentType: String,
        data: Data,
        purpose: String = "attachment",
        metadata: JSONObject? = nil
    ) async throws -> FileMetadata {
        let metaStr = metadata.map { JSONValue.object($0).toJSONString() }
        return try await http.postMultipartFile(
            "/v1/files",
            filename: filename,
            contentType: contentType,
            data: data,
            purpose: purpose,
            metadataJson: metaStr
        )
    }

    public func list(purpose: String? = nil, limit: Int = 50, offset: Int = 0) async throws -> [FileMetadata] {
        try await http.getJSON("/v1/files", query: ["purpose": purpose, "limit": String(limit), "offset": String(offset)])
    }

    public func getMetadata(_ fileId: String) async throws -> FileMetadata {
        try await http.getJSON("/v1/files/\(fileId)")
    }

    public func downloadBytes(_ fileId: String) async throws -> Data {
        try await http.downloadBytes("/v1/files/\(fileId)/content")
    }

    public func delete(_ fileId: String) async throws {
        try await http.delete("/v1/files/\(fileId)")
    }
}

public struct MediaAPI: Sendable {
    let http: SaasAgentHTTPClient

    public func listModels(modality: String? = nil) async throws -> [MediaModelCatalogItem] {
        try await http.getJSON("/v1/media/models", query: ["modality": modality])
    }

    public func generateImages(_ request: GenerateImageRequest) async throws -> GenerateImageResponse {
        try await http.postJSON("/v1/media/images/generate", body: request)
    }

    public func generateVideo(_ request: GenerateVideoRequest) async throws -> GenerateVideoResponse {
        try await http.postJSON("/v1/media/videos/generate", body: request)
    }

    public func getTask(_ taskId: String, sync: Bool = true) async throws -> MediaTaskResponse {
        try await http.getJSON("/v1/media/tasks/\(taskId)", query: ["sync": sync ? "true" : "false"])
    }

    public func cancelTask(_ taskId: String) async throws -> MediaTaskResponse {
        try await http.postEmptyJSON("/v1/media/tasks/\(taskId)/cancel")
    }
}

public struct MemoriesAPI: Sendable {
    let http: SaasAgentHTTPClient

    public func upsert(_ request: UpsertMemoryRequest) async throws -> MemoryItem {
        try await http.postJSON("/v1/memories", body: request)
    }

    public func list(category: String? = nil, limit: Int = 50) async throws -> [MemoryItem] {
        try await http.getJSON("/v1/memories", query: ["category": category, "limit": String(limit)])
    }

    public func search(_ request: SearchMemoryRequest) async throws -> [MemoryItem] {
        try await http.postJSON("/v1/memories/search", body: request)
    }

    public func merge(_ request: MergeMemoriesRequest) async throws -> MemoryItem {
        try await http.postJSON("/v1/memories/merge", body: request)
    }

    public func update(_ memoryId: String, request: UpdateMemoryRequest) async throws -> MemoryItem {
        try await http.putJSON("/v1/memories/\(memoryId)", body: request)
    }

    public func delete(_ memoryId: String) async throws {
        try await http.delete("/v1/memories/\(memoryId)")
    }

    public func getProfile() async throws -> UserMemoryProfileResponse {
        try await http.getJSON("/v1/memories/profile")
    }

    public func updateProfile(_ request: UpsertUserMemoryProfileRequest) async throws -> UserMemoryProfileResponse {
        try await http.putJSON("/v1/memories/profile", body: request)
    }

    public func runDreamReview(_ request: RunDreamReviewRequest = RunDreamReviewRequest()) async throws -> DreamReviewResponse {
        try await http.postJSON("/v1/memories/dream-review", body: request)
    }
}

public struct KnowledgeAPI: Sendable {
    let http: SaasAgentHTTPClient

    public func list(limit: Int = 50, offset: Int = 0) async throws -> [KnowledgeBase] {
        try await http.getJSON("/v1/knowledge-bases", query: ["limit": String(limit), "offset": String(offset)])
    }

    public func get(_ kbId: String) async throws -> KnowledgeBase {
        try await http.getJSON("/v1/knowledge-bases/\(kbId)")
    }

    public func listDocuments(kbId: String, limit: Int = 50, offset: Int = 0) async throws -> [KnowledgeDocument] {
        try await http.getJSON(
            "/v1/knowledge-bases/\(kbId)/documents",
            query: ["limit": String(limit), "offset": String(offset)]
        )
    }

    public func getDocument(kbId: String, documentId: String) async throws -> KnowledgeDocument {
        try await http.getJSON("/v1/knowledge-bases/\(kbId)/documents/\(documentId)")
    }

    public func search(kbId: String, request: KnowledgeSearchRequest) async throws -> [KnowledgeSearchHit] {
        try await http.postJSON("/v1/knowledge-bases/\(kbId)/search", body: request)
    }

    public func searchMulti(_ request: KnowledgeMultiSearchRequest) async throws -> KnowledgeMultiSearchResponse {
        try await http.postJSON("/v1/knowledge-bases/search", body: request)
    }

    public func listDocumentChunks(kbId: String, documentId: String, limit: Int = 50, offset: Int = 0) async throws -> [KnowledgeChunkItem] {
        try await http.getJSON(
            "/v1/knowledge-bases/\(kbId)/documents/\(documentId)/chunks",
            query: ["limit": String(limit), "offset": String(offset)]
        )
    }
}

public struct RoutinesAPI: Sendable {
    let http: SaasAgentHTTPClient

    public func create(_ request: CreateRoutineRequest) async throws -> RoutineResponse {
        try await http.postJSON("/v1/routines", body: request)
    }

    public func list(userId: String? = nil, status: String? = nil, limit: Int = 50) async throws -> [RoutineResponse] {
        try await http.getJSON("/v1/routines", query: ["user_id": userId, "status": status, "limit": String(limit)])
    }

    public func get(_ routineId: String) async throws -> RoutineResponse {
        try await http.getJSON("/v1/routines/\(routineId)")
    }

    public func update(_ routineId: String, request: UpdateRoutineRequest) async throws -> RoutineResponse {
        try await http.patchJSON("/v1/routines/\(routineId)", body: request)
    }

    public func delete(_ routineId: String) async throws {
        try await http.delete("/v1/routines/\(routineId)")
    }

    public func triggerNow(_ routineId: String) async throws -> TriggerRoutineResponse {
        try await http.postEmptyJSON("/v1/routines/\(routineId)/trigger")
    }
}

public struct SandboxesAPI: Sendable {
    let http: SaasAgentHTTPClient

    public func list(
        userId: String? = nil,
        conversationId: String? = nil,
        status: String? = nil,
        limit: Int = 50,
        offset: Int = 0
    ) async throws -> [SandboxInfo] {
        try await http.getJSON(
            "/v1/sandboxes",
            query: [
                "user_id": userId,
                "conversation_id": conversationId,
                "status": status,
                "limit": String(limit),
                "offset": String(offset),
            ]
        )
    }

    public func get(_ sandboxId: String) async throws -> SandboxInfo {
        try await http.getJSON("/v1/sandboxes/\(sandboxId)")
    }

    public func renew(_ sandboxId: String, ttlSeconds: Int? = nil) async throws -> SandboxInfo {
        try await http.postJSON("/v1/sandboxes/\(sandboxId)/renew", body: RenewSandboxRequest(ttlSeconds: ttlSeconds))
    }

    public func delete(_ sandboxId: String) async throws {
        try await http.delete("/v1/sandboxes/\(sandboxId)")
    }

    public func listAuditLogs(_ sandboxId: String, limit: Int = 100, offset: Int = 0) async throws -> [SandboxAuditLog] {
        try await http.getJSON(
            "/v1/sandboxes/\(sandboxId)/audit-logs",
            query: ["limit": String(limit), "offset": String(offset)]
        )
    }
}

public struct UserCredentialsAPI: Sendable {
    let http: SaasAgentHTTPClient

    public func list() async throws -> [UserCredentialSummaryResponse] {
        try await http.getJSON("/v1/user-credentials")
    }

    public func upsert(credentialKey: String, request: UpsertUserCredentialRequest) async throws -> UserCredentialSummaryResponse {
        let encoded = encodePathSegment(credentialKey)
        return try await http.putJSON("/v1/user-credentials/\(encoded)", body: request)
    }

    public func delete(credentialKey: String) async throws {
        let encoded = encodePathSegment(credentialKey)
        try await http.delete("/v1/user-credentials/\(encoded)")
    }
}
