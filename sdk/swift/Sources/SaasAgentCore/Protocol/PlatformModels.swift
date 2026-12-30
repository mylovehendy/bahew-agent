import Foundation

// MARK: - Auth

public struct TokenSession: Codable, Sendable, Equatable {
    public let accessToken: String
    public let refreshToken: String?
    public let tokenType: String?
    public let expiresIn: Int?
    public let expiresAtEpochSeconds: Int64?
    public let userId: String?
    public let appId: String?
    public let scopes: [String]?

    enum CodingKeys: String, CodingKey {
        case accessToken = "access_token"
        case refreshToken = "refresh_token"
        case tokenType = "token_type"
        case expiresIn = "expires_in"
        case expiresAtEpochSeconds = "expires_at_epoch_seconds"
        case userId = "user_id"
        case appId = "app_id"
        case scopes
    }

    public init(
        accessToken: String,
        refreshToken: String? = nil,
        tokenType: String? = "bearer",
        expiresIn: Int? = nil,
        expiresAtEpochSeconds: Int64? = nil,
        userId: String? = nil,
        appId: String? = nil,
        scopes: [String]? = nil
    ) {
        self.accessToken = accessToken
        self.refreshToken = refreshToken
        self.tokenType = tokenType
        self.expiresIn = expiresIn
        self.expiresAtEpochSeconds = expiresAtEpochSeconds
        self.userId = userId
        self.appId = appId
        self.scopes = scopes
    }

    public func isExpiringSoon(
        nowEpochSeconds: Int64 = Int64(Date().timeIntervalSince1970),
        leewaySeconds: Int64 = 60
    ) -> Bool {
        guard let exp = expiresAtEpochSeconds else { return false }
        return nowEpochSeconds + leewaySeconds >= exp
    }
}

public struct RuntimeRefreshRequest: Codable, Sendable {
    public let refreshToken: String
    public let expiresInMinutes: Int?

    enum CodingKeys: String, CodingKey {
        case refreshToken = "refresh_token"
        case expiresInMinutes = "expires_in_minutes"
    }

    public init(refreshToken: String, expiresInMinutes: Int? = nil) {
        self.refreshToken = refreshToken
        self.expiresInMinutes = expiresInMinutes
    }
}

public struct RuntimeLogoutRequest: Codable, Sendable {
    public let refreshToken: String?
    public let revokeAll: Bool

    enum CodingKeys: String, CodingKey {
        case refreshToken = "refresh_token"
        case revokeAll = "revoke_all"
    }

    public init(refreshToken: String? = nil, revokeAll: Bool = false) {
        self.refreshToken = refreshToken
        self.revokeAll = revokeAll
    }
}

public struct WsTicketResponse: Codable, Sendable, Equatable {
    public let ticket: String
    public let expiresIn: Int

    enum CodingKeys: String, CodingKey {
        case ticket
        case expiresIn = "expires_in"
    }
}

// MARK: - Users & Apps

public struct UserProfile: Codable, Sendable, Equatable {
    public let id: String
    public let appId: String
    public let externalSub: String
    public let displayName: String
    public let email: String?
    public let status: String
    public let authType: String
    public let isAppClient: Bool
    public let delegated: Bool
    public let scopes: [String]
    public let createdAt: String
    public let updatedAt: String

    enum CodingKeys: String, CodingKey {
        case id, email, status, delegated, scopes
        case appId = "app_id"
        case externalSub = "external_sub"
        case displayName = "display_name"
        case authType = "auth_type"
        case isAppClient = "is_app_client"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
    }
}

public struct UpdateMyProfileRequest: Codable, Sendable {
    public let displayName: String?
    public let email: String?

    enum CodingKeys: String, CodingKey {
        case displayName = "display_name"
        case email
    }

    public init(displayName: String? = nil, email: String? = nil) {
        self.displayName = displayName
        self.email = email
    }
}

public struct AppInfo: Codable, Sendable, Equatable {
    public let id: String
    public let slug: String
    public let name: String
    public let status: String
    public let rpmLimit: Int
    public let tpmLimit: Int
    public let maxConcurrentRuns: Int
    public let currentUserId: String
    public let authType: String
    public let isAppClient: Bool

    enum CodingKeys: String, CodingKey {
        case id, slug, name, status
        case rpmLimit = "rpm_limit"
        case tpmLimit = "tpm_limit"
        case maxConcurrentRuns = "max_concurrent_runs"
        case currentUserId = "current_user_id"
        case authType = "auth_type"
        case isAppClient = "is_app_client"
    }
}

public struct BoundAgent: Codable, Sendable, Equatable {
    public let id: String
    public let appId: String
    public let agentId: String
    public let agentSlug: String
    public let agentName: String
    public let agentOwnerAppId: String
    public let isEnabled: Bool
    public let allowedToolsOverride: [String]?
    public let configOverride: JSONObject
    public let createdAt: String
    public let updatedAt: String

    enum CodingKeys: String, CodingKey {
        case id
        case appId = "app_id"
        case agentId = "agent_id"
        case agentSlug = "agent_slug"
        case agentName = "agent_name"
        case agentOwnerAppId = "agent_owner_app_id"
        case isEnabled = "is_enabled"
        case allowedToolsOverride = "allowed_tools_override"
        case configOverride = "config_override"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
    }
}

// MARK: - Conversations

public struct CreateConversationRequest: Codable, Sendable {
    public let agentId: String
    public let title: String
    public let metadata: JSONObject

    enum CodingKeys: String, CodingKey {
        case agentId = "agent_id"
        case title, metadata
    }

    public init(agentId: String, title: String = "New Conversation", metadata: JSONObject = [:]) {
        self.agentId = agentId
        self.title = title
        self.metadata = metadata
    }
}

public struct UpdateConversationRequest: Codable, Sendable {
    public let title: String?
    public let status: String?
    public let metadata: JSONObject?

    public init(title: String? = nil, status: String? = nil, metadata: JSONObject? = nil) {
        self.title = title
        self.status = status
        self.metadata = metadata
    }
}

public struct Conversation: Codable, Sendable, Equatable {
    public let id: String
    public let appId: String
    public let userId: String
    public let agentId: String
    public let title: String
    public let status: String
    public let activeAdkSessionId: String?
    public let sessionGeneration: Int
    public let metadata: JSONObject
    public let createdAt: String
    public let updatedAt: String

    enum CodingKeys: String, CodingKey {
        case id, title, status, metadata
        case appId = "app_id"
        case userId = "user_id"
        case agentId = "agent_id"
        case activeAdkSessionId = "active_adk_session_id"
        case sessionGeneration = "session_generation"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
    }
}

public struct ConversationState: Codable, Sendable, Equatable {
    public let conversationId: String
    public let adkSessionId: String
    public let state: JSONObject
    public let userState: JSONObject
    public let messages: [JSONObject]
    public let eventCount: Int
    public let compactionCount: Int?
    public let compactions: [JSONObject]?

    enum CodingKeys: String, CodingKey {
        case state, messages, compactions
        case conversationId = "conversation_id"
        case adkSessionId = "adk_session_id"
        case userState = "user_state"
        case eventCount = "event_count"
        case compactionCount = "compaction_count"
    }
}

public struct RewindConversationRequest: Codable, Sendable {
    public let rewindBeforeInvocationId: String

    enum CodingKeys: String, CodingKey {
        case rewindBeforeInvocationId = "rewind_before_invocation_id"
    }

    public init(rewindBeforeInvocationId: String) {
        self.rewindBeforeInvocationId = rewindBeforeInvocationId
    }
}

// MARK: - Runs

public enum RunStatus: String, Sendable, Codable, CaseIterable {
    case queued
    case running
    case paused
    case cancelling
    case cancelled
    case completed
    case failed

    public static func normalize(_ value: String) -> RunStatus {
        RunStatus(rawValue: value.lowercased()) ?? .failed
    }

    public var isTerminal: Bool {
        self == .completed || self == .failed || self == .cancelled
    }

    public var isActive: Bool {
        self == .queued || self == .running || self == .cancelling
    }
}

public struct CreateRunRequest: Codable, Sendable {
    public let message: String?
    public let state: JSONObject?
    public let aguiInput: RunAgentInput?
    public let forwardedProps: JSONObject?
    public let fileIds: [String]?
    public let autoResumeOnCrash: Bool

    enum CodingKeys: String, CodingKey {
        case message, state
        case aguiInput = "agui_input"
        case forwardedProps = "forwarded_props"
        case fileIds = "file_ids"
        case autoResumeOnCrash = "auto_resume_on_crash"
    }

    public init(
        message: String? = nil,
        state: JSONObject? = nil,
        aguiInput: RunAgentInput? = nil,
        forwardedProps: JSONObject? = nil,
        fileIds: [String]? = nil,
        autoResumeOnCrash: Bool = false
    ) {
        self.message = message
        self.state = state
        self.aguiInput = aguiInput
        self.forwardedProps = forwardedProps
        self.fileIds = fileIds
        self.autoResumeOnCrash = autoResumeOnCrash
    }
}

public struct ResumeRunRequest: Codable, Sendable {
    public let confirmed: Bool
    public let payload: JSONObject
    public let interruptId: String?
    public let toolCallId: String?
    public let status: String?

    enum CodingKeys: String, CodingKey {
        case confirmed, payload, status
        case interruptId = "interrupt_id"
        case toolCallId = "tool_call_id"
    }

    public init(
        confirmed: Bool = true,
        payload: JSONObject = [:],
        interruptId: String? = nil,
        toolCallId: String? = nil,
        status: String? = nil
    ) {
        self.confirmed = confirmed
        self.payload = payload
        self.interruptId = interruptId
        self.toolCallId = toolCallId
        self.status = status
    }
}

public struct RunInfo: Codable, Sendable, Equatable {
    public let id: String
    public let parentRunId: String?
    public let resumedByRunId: String?
    public let appId: String?
    public let userId: String?
    public let conversationId: String
    public let agentId: String?
    public let adkSessionId: String?
    public let adkInvocationId: String?
    public let idempotencyKey: String?
    public let status: String
    public let workerId: String?
    public let checkpointSeq: Int?
    public let lastEventSeq: Int?
    public let interruptPayload: JSONObject?
    public let autoResumeOnCrash: Bool?
    public let errorCode: String?
    public let errorMessage: String?
    public let createdAt: String?
    public let startedAt: String?
    public let finishedAt: String?

    enum CodingKeys: String, CodingKey {
        case id, status
        case parentRunId = "parent_run_id"
        case resumedByRunId = "resumed_by_run_id"
        case appId = "app_id"
        case userId = "user_id"
        case conversationId = "conversation_id"
        case agentId = "agent_id"
        case adkSessionId = "adk_session_id"
        case adkInvocationId = "adk_invocation_id"
        case idempotencyKey = "idempotency_key"
        case workerId = "worker_id"
        case checkpointSeq = "checkpoint_seq"
        case lastEventSeq = "last_event_seq"
        case interruptPayload = "interrupt_payload"
        case autoResumeOnCrash = "auto_resume_on_crash"
        case errorCode = "error_code"
        case errorMessage = "error_message"
        case createdAt = "created_at"
        case startedAt = "started_at"
        case finishedAt = "finished_at"
    }
}

public struct RunEventHistoryItem: Codable, Sendable, Equatable {
    public let seq: Int
    public let eventType: String
    public let payload: JSONObject
    public let isCheckpoint: Bool
    public let createdAt: String

    enum CodingKeys: String, CodingKey {
        case seq, payload
        case eventType = "event_type"
        case isCheckpoint = "is_checkpoint"
        case createdAt = "created_at"
    }
}

public struct RunStepsSummary: Codable, Sendable, Equatable {
    public let runId: String
    public let conversationId: String
    public let agentId: String
    public let status: String
    public let totalEvents: Int
    public let eventCounts: [String: Int]
    public let steps: [JSONObject]
    public let usage: JSONObject
    public let startedAt: String?
    public let finishedAt: String?
    public let errorCode: String?
    public let errorMessage: String?

    enum CodingKeys: String, CodingKey {
        case status, steps, usage
        case runId = "run_id"
        case conversationId = "conversation_id"
        case agentId = "agent_id"
        case totalEvents = "total_events"
        case eventCounts = "event_counts"
        case startedAt = "started_at"
        case finishedAt = "finished_at"
        case errorCode = "error_code"
        case errorMessage = "error_message"
    }
}

// MARK: - Files

public struct FileMetadata: Codable, Sendable, Equatable {
    public let id: String
    public let appId: String
    public let userId: String
    public let filename: String
    public let contentType: String
    public let sizeBytes: Int
    public let sha256: String
    public let storageBackend: String
    public let purpose: String
    public let metadata: JSONObject
    public let createdAt: String

    enum CodingKeys: String, CodingKey {
        case id, filename, sha256, purpose, metadata
        case appId = "app_id"
        case userId = "user_id"
        case contentType = "content_type"
        case sizeBytes = "size_bytes"
        case storageBackend = "storage_backend"
        case createdAt = "created_at"
    }
}

// MARK: - Memories

public struct UpsertMemoryRequest: Codable, Sendable {
    public let content: String
    public let category: String
    public let importance: Double
    public let agentId: String?
    public let metadata: JSONObject

    enum CodingKeys: String, CodingKey {
        case content, category, importance, metadata
        case agentId = "agent_id"
    }

    public init(content: String, category: String = "general", importance: Double = 1.0, agentId: String? = nil, metadata: JSONObject = [:]) {
        self.content = content
        self.category = category
        self.importance = importance
        self.agentId = agentId
        self.metadata = metadata
    }
}

public struct UpdateMemoryRequest: Codable, Sendable {
    public let content: String
    public let category: String?
    public let importance: Double?
    public let metadata: JSONObject?

    public init(content: String, category: String? = nil, importance: Double? = nil, metadata: JSONObject? = nil) {
        self.content = content
        self.category = category
        self.importance = importance
        self.metadata = metadata
    }
}

public struct SearchMemoryRequest: Codable, Sendable {
    public let query: String
    public let topK: Int
    public let category: String?
    public let agentId: String?

    enum CodingKeys: String, CodingKey {
        case query, category
        case topK = "top_k"
        case agentId = "agent_id"
    }

    public init(query: String, topK: Int = 5, category: String? = nil, agentId: String? = nil) {
        self.query = query
        self.topK = topK
        self.category = category
        self.agentId = agentId
    }
}

public struct MergeMemoriesRequest: Codable, Sendable {
    public let memoryIds: [String]
    public let mergedContent: String?
    public let category: String?
    public let importance: Double?

    enum CodingKeys: String, CodingKey {
        case category, importance
        case memoryIds = "memory_ids"
        case mergedContent = "merged_content"
    }

    public init(memoryIds: [String], mergedContent: String? = nil, category: String? = nil, importance: Double? = nil) {
        self.memoryIds = memoryIds
        self.mergedContent = mergedContent
        self.category = category
        self.importance = importance
    }
}

public struct MemoryItem: Codable, Sendable, Equatable {
    public let id: String
    public let appId: String
    public let userId: String
    public let agentId: String?
    public let content: String
    public let contentHash: String
    public let category: String
    public let importance: Double
    public let metadata: JSONObject
    public let deduplicated: Bool?
    public let score: Double?
    public let createdAt: String
    public let updatedAt: String

    enum CodingKeys: String, CodingKey {
        case id, content, category, importance, metadata, deduplicated, score
        case appId = "app_id"
        case userId = "user_id"
        case agentId = "agent_id"
        case contentHash = "content_hash"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
    }
}

public struct UserMemoryProfileData: Codable, Sendable, Equatable {
    public let summary: String
    public let role: String
    public let workingStyle: String
    public let interests: [String]
    public let durableFacts: [String]

    enum CodingKeys: String, CodingKey {
        case summary, role, interests
        case workingStyle = "working_style"
        case durableFacts = "durable_facts"
    }
}

public struct UpsertUserMemoryProfileRequest: Codable, Sendable {
    public let summary: String?
    public let role: String?
    public let workingStyle: String?
    public let interests: [String]?
    public let durableFacts: [String]?

    enum CodingKeys: String, CodingKey {
        case summary, role, interests
        case workingStyle = "working_style"
        case durableFacts = "durable_facts"
    }

    public init(summary: String? = nil, role: String? = nil, workingStyle: String? = nil, interests: [String]? = nil, durableFacts: [String]? = nil) {
        self.summary = summary
        self.role = role
        self.workingStyle = workingStyle
        self.interests = interests
        self.durableFacts = durableFacts
    }
}

public struct UserMemoryProfileResponse: Codable, Sendable, Equatable {
    public let exists: Bool
    public let profile: UserMemoryProfileData?
    public let renderedMarkdown: String?

    enum CodingKeys: String, CodingKey {
        case exists, profile
        case renderedMarkdown = "rendered_markdown"
    }
}

public struct RunDreamReviewRequest: Codable, Sendable {
    public let lookbackHours: Int?
    public let memoryLimit: Int?
    public let consolidate: Bool?

    enum CodingKeys: String, CodingKey {
        case consolidate
        case lookbackHours = "lookback_hours"
        case memoryLimit = "memory_limit"
    }

    public init(lookbackHours: Int? = nil, memoryLimit: Int? = nil, consolidate: Bool? = nil) {
        self.lookbackHours = lookbackHours
        self.memoryLimit = memoryLimit
        self.consolidate = consolidate
    }
}

public struct DreamReviewResponse: Codable, Sendable, Equatable {
    public let status: String
    public let reason: String?
    public let appId: String
    public let userId: String
    public let profileUpdated: Bool
    public let merged: Int
    public let deleted: Int
    public let reviewedCount: Int

    enum CodingKeys: String, CodingKey {
        case status, reason, merged, deleted
        case appId = "app_id"
        case userId = "user_id"
        case profileUpdated = "profile_updated"
        case reviewedCount = "reviewed_count"
    }
}

// MARK: - Knowledge

public struct KnowledgeSearchRequest: Codable, Sendable {
    public let query: String
    public let topK: Int
    public let filters: JSONObject?
    public let fusionMode: String?
    public let rrfK: Int?
    public let expandNeighbors: Bool?
    public let scoreThreshold: Double?
    public let rerank: Bool?

    enum CodingKeys: String, CodingKey {
        case query, filters, rerank
        case topK = "top_k"
        case fusionMode = "fusion_mode"
        case rrfK = "rrf_k"
        case expandNeighbors = "expand_neighbors"
        case scoreThreshold = "score_threshold"
    }

    public init(query: String, topK: Int = 5, filters: JSONObject? = nil, fusionMode: String? = nil, rrfK: Int? = nil, expandNeighbors: Bool? = nil, scoreThreshold: Double? = nil, rerank: Bool? = nil) {
        self.query = query
        self.topK = topK
        self.filters = filters
        self.fusionMode = fusionMode
        self.rrfK = rrfK
        self.expandNeighbors = expandNeighbors
        self.scoreThreshold = scoreThreshold
        self.rerank = rerank
    }
}

public struct KnowledgeMultiSearchRequest: Codable, Sendable {
    public let kbIds: [String]?
    public let query: String
    public let topK: Int
    public let filters: JSONObject?
    public let fusionMode: String?
    public let rrfK: Int?
    public let expandNeighbors: Bool?
    public let scoreThreshold: Double?
    public let synthesizeAnswer: Bool
    public let rerank: Bool?

    enum CodingKeys: String, CodingKey {
        case query, filters, rerank
        case kbIds = "kb_ids"
        case topK = "top_k"
        case fusionMode = "fusion_mode"
        case rrfK = "rrf_k"
        case expandNeighbors = "expand_neighbors"
        case scoreThreshold = "score_threshold"
        case synthesizeAnswer = "synthesize_answer"
    }

    public init(kbIds: [String]? = nil, query: String, topK: Int = 5, filters: JSONObject? = nil, fusionMode: String? = nil, rrfK: Int? = nil, expandNeighbors: Bool? = nil, scoreThreshold: Double? = nil, synthesizeAnswer: Bool = false, rerank: Bool? = nil) {
        self.kbIds = kbIds
        self.query = query
        self.topK = topK
        self.filters = filters
        self.fusionMode = fusionMode
        self.rrfK = rrfK
        self.expandNeighbors = expandNeighbors
        self.scoreThreshold = scoreThreshold
        self.synthesizeAnswer = synthesizeAnswer
        self.rerank = rerank
    }
}

public struct KnowledgeCitation: Codable, Sendable, Equatable {
    public let index: Int
    public let chunkId: String?
    public let documentId: String?
    public let title: String?
    public let score: Double?

    enum CodingKeys: String, CodingKey {
        case index, title, score
        case chunkId = "chunk_id"
        case documentId = "document_id"
    }
}

public struct KnowledgeSearchHit: Codable, Sendable, Equatable {
    public let chunkId: String?
    public let documentId: String?
    public let title: String?
    public let content: String
    public let score: Double?
    public let metadata: JSONObject
    public let prevChunk: String?
    public let nextChunk: String?

    enum CodingKeys: String, CodingKey {
        case title, content, score, metadata
        case chunkId = "chunk_id"
        case documentId = "document_id"
        case prevChunk = "prev_chunk"
        case nextChunk = "next_chunk"
    }
}

public struct KnowledgeMultiSearchResponse: Codable, Sendable, Equatable {
    public let results: [KnowledgeSearchHit]
    public let count: Int
    public let answer: String?
    public let citations: [KnowledgeCitation]
    public let synthesized: Bool
}

public struct KnowledgeChunkItem: Codable, Sendable, Equatable {
    public let id: String
    public let appId: String
    public let knowledgeBaseId: String
    public let documentId: String
    public let chunkIndex: Int
    public let content: String
    public let tokenEstimate: Int
    public let metadata: JSONObject
    public let createdAt: String?

    enum CodingKeys: String, CodingKey {
        case id, content, metadata
        case appId = "app_id"
        case knowledgeBaseId = "knowledge_base_id"
        case documentId = "document_id"
        case chunkIndex = "chunk_index"
        case tokenEstimate = "token_estimate"
        case createdAt = "created_at"
    }
}

// MARK: - A2UI

public struct A2uiCatalogListResponse: Codable, Sendable, Equatable {
    public let catalogs: [JSONObject]
    public let count: Int
}

// MARK: - Usage & Credits

public struct UserUsageSummary: Codable, Sendable, Equatable {
    public let appId: String
    public let userId: String
    public let totalBilledRuns: Int
    public let promptTokens: Int
    public let completionTokens: Int
    public let totalTokens: Int
    public let costUsdMicros: Int

    enum CodingKeys: String, CodingKey {
        case appId = "app_id"
        case userId = "user_id"
        case totalBilledRuns = "total_billed_runs"
        case promptTokens = "prompt_tokens"
        case completionTokens = "completion_tokens"
        case totalTokens = "total_tokens"
        case costUsdMicros = "cost_usd_micros"
    }
}

public struct UserCreditWallet: Codable, Sendable, Equatable {
    public let walletId: String
    public let appId: String
    public let userId: String
    public let balanceCredits: Int
    public let enforceBalance: Bool
    public let updatedAt: String

    enum CodingKeys: String, CodingKey {
        case walletId = "wallet_id"
        case appId = "app_id"
        case userId = "user_id"
        case balanceCredits = "balance_credits"
        case enforceBalance = "enforce_balance"
        case updatedAt = "updated_at"
    }
}

public struct UserCreditLedgerEntry: Codable, Sendable, Equatable {
    public let id: String
    public let entryType: String
    public let amountCredits: Int
    public let balanceAfterCredits: Int
    public let referenceType: String?
    public let referenceId: String?
    public let modelKey: String?
    public let gatewayProvider: String?
    public let specsJson: JSONObject
    public let description: String?
    public let createdAt: String

    enum CodingKeys: String, CodingKey {
        case id, description
        case entryType = "entry_type"
        case amountCredits = "amount_credits"
        case balanceAfterCredits = "balance_after_credits"
        case referenceType = "reference_type"
        case referenceId = "reference_id"
        case modelKey = "model_key"
        case gatewayProvider = "gateway_provider"
        case specsJson = "specs_json"
        case createdAt = "created_at"
    }
}

// MARK: - Media Generation

public struct MediaPricingRuleSummary: Codable, Sendable, Equatable {
    public let id: String
    public let appId: String?
    public let billingMode: String
    public let resolution: String
    public let quality: String
    public let creditsPerUnit: Int

    enum CodingKeys: String, CodingKey {
        case id, resolution, quality
        case appId = "app_id"
        case billingMode = "billing_mode"
        case creditsPerUnit = "credits_per_unit"
    }
}

public struct MediaGatewayBindingSummary: Codable, Sendable, Equatable {
    public let id: String
    public let appId: String?
    public let scope: String?
    public let gatewayProvider: String
    public let upstreamModelName: String
    public let priority: Int

    enum CodingKeys: String, CodingKey {
        case id, scope, priority
        case appId = "app_id"
        case gatewayProvider = "gateway_provider"
        case upstreamModelName = "upstream_model_name"
    }
}

public struct MediaModelCatalogItem: Codable, Sendable, Equatable {
    public let appId: String?
    public let scope: String?
    public let modelKey: String
    public let modality: String
    public let displayName: String
    public let description: String?
    public let capabilities: JSONObject
    public let isActive: Bool
    public let pricingRules: [MediaPricingRuleSummary]
    public let gatewayBindings: [MediaGatewayBindingSummary]

    enum CodingKeys: String, CodingKey {
        case scope, modality, description, capabilities
        case appId = "app_id"
        case modelKey = "model_key"
        case displayName = "display_name"
        case isActive = "is_active"
        case pricingRules = "pricing_rules"
        case gatewayBindings = "gateway_bindings"
    }
}

public struct GenerateImageRequest: Codable, Sendable {
    public let prompt: String
    public let model: String?
    public let size: String
    public let quality: String?
    public let n: Int
    public let referenceArtifactFilenames: [String]?
    public let conversationId: String?

    enum CodingKeys: String, CodingKey {
        case prompt, model, size, quality, n
        case referenceArtifactFilenames = "reference_artifact_filenames"
        case conversationId = "conversation_id"
    }

    public init(prompt: String, model: String? = nil, size: String = "1024x1024", quality: String? = nil, n: Int = 1, referenceArtifactFilenames: [String]? = nil, conversationId: String? = nil) {
        self.prompt = prompt
        self.model = model
        self.size = size
        self.quality = quality
        self.n = n
        self.referenceArtifactFilenames = referenceArtifactFilenames
        self.conversationId = conversationId
    }
}

public struct GeneratedImageArtifact: Codable, Sendable, Equatable {
    public let filename: String
    public let version: Int
    public let mimeType: String
    public let mediaUrl: String
    public let revisedPrompt: String?

    enum CodingKeys: String, CodingKey {
        case filename, version
        case mimeType = "mime_type"
        case mediaUrl = "media_url"
        case revisedPrompt = "revised_prompt"
    }
}

public struct GenerateImageResponse: Codable, Sendable, Equatable {
    public let status: String
    public let taskId: String
    public let modelKey: String
    public let gatewayProvider: String
    public let creditsCharged: Int
    public let filename: String
    public let version: Int
    public let mediaUrl: String
    public let artifacts: [GeneratedImageArtifact]
    public let a2uiOperations: [JSONObject]

    enum CodingKeys: String, CodingKey {
        case status, filename, version, artifacts
        case taskId = "task_id"
        case modelKey = "model_key"
        case gatewayProvider = "gateway_provider"
        case creditsCharged = "credits_charged"
        case mediaUrl = "media_url"
        case a2uiOperations = "a2ui_operations"
    }
}

public struct GenerateVideoRequest: Codable, Sendable {
    public let prompt: String
    public let model: String?
    public let duration: Int
    public let resolution: String
    public let aspectRatio: String?
    public let firstFrameUrl: String?
    public let lastFrameUrl: String?
    public let firstFrameArtifact: String?
    public let firstFrameVersion: Int?
    public let lastFrameArtifact: String?
    public let lastFrameVersion: Int?
    public let conversationId: String?

    enum CodingKeys: String, CodingKey {
        case prompt, model, duration, resolution
        case aspectRatio = "aspect_ratio"
        case firstFrameUrl = "first_frame_url"
        case lastFrameUrl = "last_frame_url"
        case firstFrameArtifact = "first_frame_artifact"
        case firstFrameVersion = "first_frame_version"
        case lastFrameArtifact = "last_frame_artifact"
        case lastFrameVersion = "last_frame_version"
        case conversationId = "conversation_id"
    }

    public init(prompt: String, model: String? = nil, duration: Int = 5, resolution: String = "768P", aspectRatio: String? = "16:9", firstFrameUrl: String? = nil, lastFrameUrl: String? = nil, firstFrameArtifact: String? = nil, firstFrameVersion: Int? = nil, lastFrameArtifact: String? = nil, lastFrameVersion: Int? = nil, conversationId: String? = nil) {
        self.prompt = prompt
        self.model = model
        self.duration = duration
        self.resolution = resolution
        self.aspectRatio = aspectRatio
        self.firstFrameUrl = firstFrameUrl
        self.lastFrameUrl = lastFrameUrl
        self.firstFrameArtifact = firstFrameArtifact
        self.firstFrameVersion = firstFrameVersion
        self.lastFrameArtifact = lastFrameArtifact
        self.lastFrameVersion = lastFrameVersion
        self.conversationId = conversationId
    }
}

public struct GenerateVideoResponse: Codable, Sendable, Equatable {
    public let status: String
    public let taskId: String
    public let upstreamTaskId: String?
    public let modelKey: String
    public let resolution: String
    public let duration: Int
    public let reservedCredits: Int
    public let a2uiOperations: [JSONObject]

    enum CodingKeys: String, CodingKey {
        case status, resolution, duration
        case taskId = "task_id"
        case upstreamTaskId = "upstream_task_id"
        case modelKey = "model_key"
        case reservedCredits = "reserved_credits"
        case a2uiOperations = "a2ui_operations"
    }
}

public struct MediaTaskResponse: Codable, Sendable, Equatable {
    public let taskId: String
    public let upstreamTaskId: String?
    public let modality: String
    public let modelKey: String
    public let gatewayProvider: String?
    public let status: String
    public let progress: Int
    public let reservedCredits: Int
    public let chargedCredits: Int
    public let filename: String?
    public let version: Int?
    public let mediaUrl: String?
    public let errorCode: String?
    public let errorMessage: String?
    public let a2uiOperations: [JSONObject]
    public let createdAt: String
    public let completedAt: String?

    enum CodingKeys: String, CodingKey {
        case modality, status, progress, filename, version
        case taskId = "task_id"
        case upstreamTaskId = "upstream_task_id"
        case modelKey = "model_key"
        case gatewayProvider = "gateway_provider"
        case reservedCredits = "reserved_credits"
        case chargedCredits = "charged_credits"
        case mediaUrl = "media_url"
        case errorCode = "error_code"
        case errorMessage = "error_message"
        case a2uiOperations = "a2ui_operations"
        case createdAt = "created_at"
        case completedAt = "completed_at"
    }
}

// MARK: - Routines & Triggers

public struct CreateRoutineRequest: Codable, Sendable {
    public let agentId: String
    public let name: String
    public let prompt: String
    public let cronExpression: String
    public let timezone: String
    public let description: String?
    public let conversationId: String?
    public let allowedSecretKeys: [String]
    public let config: JSONObject
    public let status: String
    public let userId: String?

    enum CodingKeys: String, CodingKey {
        case name, prompt, timezone, description, config, status
        case agentId = "agent_id"
        case cronExpression = "cron_expression"
        case conversationId = "conversation_id"
        case allowedSecretKeys = "allowed_secret_keys"
        case userId = "user_id"
    }

    public init(agentId: String, name: String, prompt: String, cronExpression: String, timezone: String = "UTC", description: String? = nil, conversationId: String? = nil, allowedSecretKeys: [String] = [], config: JSONObject = [:], status: String = "active", userId: String? = nil) {
        self.agentId = agentId
        self.name = name
        self.prompt = prompt
        self.cronExpression = cronExpression
        self.timezone = timezone
        self.description = description
        self.conversationId = conversationId
        self.allowedSecretKeys = allowedSecretKeys
        self.config = config
        self.status = status
        self.userId = userId
    }
}

public struct UpdateRoutineRequest: Codable, Sendable {
    public let name: String?
    public let prompt: String?
    public let cronExpression: String?
    public let timezone: String?
    public let status: String?
    public let allowedSecretKeys: [String]?
    public let config: JSONObject?

    enum CodingKeys: String, CodingKey {
        case name, prompt, timezone, status, config
        case cronExpression = "cron_expression"
        case allowedSecretKeys = "allowed_secret_keys"
    }

    public init(name: String? = nil, prompt: String? = nil, cronExpression: String? = nil, timezone: String? = nil, status: String? = nil, allowedSecretKeys: [String]? = nil, config: JSONObject? = nil) {
        self.name = name
        self.prompt = prompt
        self.cronExpression = cronExpression
        self.timezone = timezone
        self.status = status
        self.allowedSecretKeys = allowedSecretKeys
        self.config = config
    }
}

public struct RoutineResponse: Codable, Sendable, Equatable {
    public let id: String
    public let appId: String
    public let userId: String
    public let agentId: String
    public let conversationId: String?
    public let name: String
    public let description: String?
    public let prompt: String
    public let cronExpression: String
    public let timezone: String
    public let status: String
    public let allowedSecretKeys: [String]
    public let config: JSONObject
    public let nextRunAt: String?
    public let lastRunAt: String?
    public let lastRunId: String?
    public let lastStatus: String?
    public let lastError: String?
    public let runCount: Int
    public let createdAt: String
    public let updatedAt: String

    enum CodingKeys: String, CodingKey {
        case id, name, description, prompt, timezone, status, config
        case appId = "app_id"
        case userId = "user_id"
        case agentId = "agent_id"
        case conversationId = "conversation_id"
        case cronExpression = "cron_expression"
        case allowedSecretKeys = "allowed_secret_keys"
        case nextRunAt = "next_run_at"
        case lastRunAt = "last_run_at"
        case lastRunId = "last_run_id"
        case lastStatus = "last_status"
        case lastError = "last_error"
        case runCount = "run_count"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
    }
}

public struct TriggerRoutineResponse: Codable, Sendable, Equatable {
    public let routineId: String
    public let runId: String
    public let conversationId: String
    public let status: String
    public let createdAt: String

    enum CodingKeys: String, CodingKey {
        case status
        case routineId = "routine_id"
        case runId = "run_id"
        case conversationId = "conversation_id"
        case createdAt = "created_at"
    }
}

public struct TriggerAgentRequest: Codable, Sendable {
    public let eventType: String
    public let eventId: String?
    public let source: String?
    public let message: String?
    public let payload: JSONObject
    public let conversationId: String?
    public let title: String?
    public let state: JSONObject?
    public let fileIds: [String]?
    public let headless: Bool
    public let allowedSecretKeys: [String]
    public let autoResumeOnCrash: Bool

    enum CodingKeys: String, CodingKey {
        case source, message, payload, title, state, headless
        case eventType = "event_type"
        case eventId = "event_id"
        case conversationId = "conversation_id"
        case fileIds = "file_ids"
        case allowedSecretKeys = "allowed_secret_keys"
        case autoResumeOnCrash = "auto_resume_on_crash"
    }

    public init(eventType: String = "event", eventId: String? = nil, source: String? = nil, message: String? = nil, payload: JSONObject = [:], conversationId: String? = nil, title: String? = nil, state: JSONObject? = nil, fileIds: [String]? = nil, headless: Bool = true, allowedSecretKeys: [String] = [], autoResumeOnCrash: Bool = true) {
        self.eventType = eventType
        self.eventId = eventId
        self.source = source
        self.message = message
        self.payload = payload
        self.conversationId = conversationId
        self.title = title
        self.state = state
        self.fileIds = fileIds
        self.headless = headless
        self.allowedSecretKeys = allowedSecretKeys
        self.autoResumeOnCrash = autoResumeOnCrash
    }
}

public struct TriggerAgentResponse: Codable, Sendable, Equatable {
    public let runId: String
    public let conversationId: String
    public let agentId: String
    public let status: String
    public let eventType: String
    public let eventId: String?
    public let deduplicated: Bool
    public let createdAt: String

    enum CodingKeys: String, CodingKey {
        case status, deduplicated
        case runId = "run_id"
        case conversationId = "conversation_id"
        case agentId = "agent_id"
        case eventType = "event_type"
        case eventId = "event_id"
        case createdAt = "created_at"
    }
}

// MARK: - User Tool Credentials

public struct UpsertUserCredentialRequest: Codable, Sendable {
    public let authType: String
    public let accessToken: String?
    public let refreshToken: String?
    public let expiresAt: Int64?
    public let clientId: String?
    public let apiKey: String?

    enum CodingKeys: String, CodingKey {
        case authType = "auth_type"
        case accessToken = "access_token"
        case refreshToken = "refresh_token"
        case expiresAt = "expires_at"
        case clientId = "client_id"
        case apiKey = "api_key"
    }

    public init(authType: String = "oauth2", accessToken: String? = nil, refreshToken: String? = nil, expiresAt: Int64? = nil, clientId: String? = nil, apiKey: String? = nil) {
        self.authType = authType
        self.accessToken = accessToken
        self.refreshToken = refreshToken
        self.expiresAt = expiresAt
        self.clientId = clientId
        self.apiKey = apiKey
    }
}

public struct UserCredentialSummaryResponse: Codable, Sendable, Equatable {
    public let credentialKey: String
    public let authType: String
    public let hasRefreshToken: Bool
    public let expiresAt: Int64?
    public let createdAt: String
    public let updatedAt: String

    enum CodingKeys: String, CodingKey {
        case credentialKey = "credential_key"
        case authType = "auth_type"
        case hasRefreshToken = "has_refresh_token"
        case expiresAt = "expires_at"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
    }
}

// MARK: - User Token & Usage Records

public struct IssueTokenRequest: Codable, Sendable {
    public let expiresInMinutes: Int?

    enum CodingKeys: String, CodingKey {
        case expiresInMinutes = "expires_in_minutes"
    }

    public init(expiresInMinutes: Int? = nil) {
        self.expiresInMinutes = expiresInMinutes
    }
}

public struct UserUsageRecordItem: Codable, Sendable, Equatable {
    public let id: String
    public let runId: String
    public let conversationId: String
    public let agentId: String
    public let modelProvider: String
    public let modelName: String
    public let promptTokens: Int
    public let completionTokens: Int
    public let totalTokens: Int
    public let costUsdMicros: Int
    public let createdAt: String

    enum CodingKeys: String, CodingKey {
        case id
        case runId = "run_id"
        case conversationId = "conversation_id"
        case agentId = "agent_id"
        case modelProvider = "model_provider"
        case modelName = "model_name"
        case promptTokens = "prompt_tokens"
        case completionTokens = "completion_tokens"
        case totalTokens = "total_tokens"
        case costUsdMicros = "cost_usd_micros"
        case createdAt = "created_at"
    }
}

// MARK: - ADK Session Bindings & Artifacts

public struct AdkSessionBinding: Codable, Sendable, Equatable {
    public let id: String
    public let appId: String
    public let userId: String
    public let conversationId: String
    public let agentId: String
    public let adkAppName: String
    public let adkUserId: String
    public let adkSessionId: String
    public let generation: Int
    public let status: String
    public let createdAt: String

    enum CodingKeys: String, CodingKey {
        case id, generation, status
        case appId = "app_id"
        case userId = "user_id"
        case conversationId = "conversation_id"
        case agentId = "agent_id"
        case adkAppName = "adk_app_name"
        case adkUserId = "adk_user_id"
        case adkSessionId = "adk_session_id"
        case createdAt = "created_at"
    }
}

public struct SaveArtifactRequest: Codable, Sendable {
    public let filename: String
    public let mimeType: String
    public let contentText: String?
    public let contentBase64: String?
    public let scope: String
    public let customMetadata: JSONObject?

    enum CodingKeys: String, CodingKey {
        case filename, scope
        case mimeType = "mime_type"
        case contentText = "content_text"
        case contentBase64 = "content_base64"
        case customMetadata = "custom_metadata"
    }

    public init(
        filename: String,
        mimeType: String = "text/plain",
        contentText: String? = nil,
        contentBase64: String? = nil,
        scope: String = "session",
        customMetadata: JSONObject? = nil
    ) {
        self.filename = filename
        self.mimeType = mimeType
        self.contentText = contentText
        self.contentBase64 = contentBase64
        self.scope = scope
        self.customMetadata = customMetadata
    }
}

public struct ArtifactVersionInfo: Codable, Sendable, Equatable {
    public let filename: String
    public let version: Int
    public let mimeType: String
    public let canonicalUri: String
    public let customMetadata: JSONObject

    enum CodingKeys: String, CodingKey {
        case filename, version
        case mimeType = "mime_type"
        case canonicalUri = "canonical_uri"
        case customMetadata = "custom_metadata"
    }
}

public struct ArtifactDetail: Codable, Sendable, Equatable {
    public let filename: String
    public let version: Int
    public let mimeType: String
    public let contentText: String?
    public let contentBase64: String
    public let canonicalUri: String
    public let customMetadata: JSONObject

    enum CodingKeys: String, CodingKey {
        case filename, version
        case mimeType = "mime_type"
        case contentText = "content_text"
        case contentBase64 = "content_base64"
        case canonicalUri = "canonical_uri"
        case customMetadata = "custom_metadata"
    }
}

// MARK: - Model Catalog

public struct ModelProviderInfo: Codable, Sendable, Equatable {
    public let provider: String
    public let displayName: String
    public let models: [String]
    public let platformConfigured: Bool
    public let byokConfigured: Bool
    public let byokAllowedModels: [String]
    public let supportsByok: Bool
    public let supportsLiveBidi: Bool

    enum CodingKeys: String, CodingKey {
        case provider, models
        case displayName = "display_name"
        case platformConfigured = "platform_configured"
        case byokConfigured = "byok_configured"
        case byokAllowedModels = "byok_allowed_models"
        case supportsByok = "supports_byok"
        case supportsLiveBidi = "supports_live_bidi"
    }
}

public struct ModelCatalogResponse: Codable, Sendable, Equatable {
    public let defaultProvider: String
    public let defaultModel: String
    public let providers: [ModelProviderInfo]

    enum CodingKeys: String, CodingKey {
        case providers
        case defaultProvider = "default_provider"
        case defaultModel = "default_model"
    }
}

// MARK: - Knowledge Base & Documents

public struct KnowledgeBase: Codable, Sendable, Equatable {
    public let id: String
    public let appId: String
    public let name: String
    public let description: String?
    public let chunkSize: Int
    public let chunkOverlap: Int
    public let embeddingDim: Int
    public let embeddingProvider: String?
    public let embeddingModel: String?
    public let isActive: Bool
    public let createdAt: String
    public let updatedAt: String

    enum CodingKeys: String, CodingKey {
        case id, name, description
        case appId = "app_id"
        case chunkSize = "chunk_size"
        case chunkOverlap = "chunk_overlap"
        case embeddingDim = "embedding_dim"
        case embeddingProvider = "embedding_provider"
        case embeddingModel = "embedding_model"
        case isActive = "is_active"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
    }
}

public struct KnowledgeDocument: Codable, Sendable, Equatable {
    public let id: String
    public let appId: String
    public let knowledgeBaseId: String
    public let title: String
    public let sourceType: String
    public let sourceFileId: String?
    public let ownerUserId: String?
    public let visibility: String
    public let contentHash: String
    public let status: String
    public let chunkCount: Int
    public let metadata: JSONObject
    public let createdAt: String
    public let updatedAt: String

    enum CodingKeys: String, CodingKey {
        case id, title, visibility, status, metadata
        case appId = "app_id"
        case knowledgeBaseId = "knowledge_base_id"
        case sourceType = "source_type"
        case sourceFileId = "source_file_id"
        case ownerUserId = "owner_user_id"
        case contentHash = "content_hash"
        case chunkCount = "chunk_count"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
    }
}

// MARK: - Sandboxes

public struct SandboxInfo: Codable, Sendable, Equatable {
    public let id: String
    public let appId: String
    public let userId: String
    public let conversationId: String?
    public let agentId: String?
    public let adkSessionId: String
    public let scope: String
    public let envKey: String
    public let backendType: String
    public let externalSandboxId: String?
    public let image: String?
    public let workingDir: String
    public let status: String
    public let ttlSeconds: Int
    public let expiresAt: String
    public let lastActiveAt: String
    public let resourceLimits: JSONObject
    public let policySnapshot: JSONObject
    public let recoveryCount: Int
    public let lastError: String?
    public let closedAt: String?
    public let createdAt: String
    public let updatedAt: String

    enum CodingKeys: String, CodingKey {
        case id, scope, image, status
        case appId = "app_id"
        case userId = "user_id"
        case conversationId = "conversation_id"
        case agentId = "agent_id"
        case adkSessionId = "adk_session_id"
        case envKey = "env_key"
        case backendType = "backend_type"
        case externalSandboxId = "external_sandbox_id"
        case workingDir = "working_dir"
        case ttlSeconds = "ttl_seconds"
        case expiresAt = "expires_at"
        case lastActiveAt = "last_active_at"
        case resourceLimits = "resource_limits"
        case policySnapshot = "policy_snapshot"
        case recoveryCount = "recovery_count"
        case lastError = "last_error"
        case closedAt = "closed_at"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
    }
}

public struct RenewSandboxRequest: Codable, Sendable {
    public let ttlSeconds: Int?

    enum CodingKeys: String, CodingKey {
        case ttlSeconds = "ttl_seconds"
    }

    public init(ttlSeconds: Int? = nil) {
        self.ttlSeconds = ttlSeconds
    }
}

public struct SandboxAuditLog: Codable, Sendable, Equatable {
    public let id: String
    public let appId: String
    public let actorUserId: String?
    public let action: String
    public let resourceType: String
    public let resourceId: String
    public let details: JSONObject
    public let createdAt: String

    enum CodingKeys: String, CodingKey {
        case id, action, details
        case appId = "app_id"
        case actorUserId = "actor_user_id"
        case resourceType = "resource_type"
        case resourceId = "resource_id"
        case createdAt = "created_at"
    }
}

// MARK: - Agent Catalog & Declarative App Blueprints

public struct AgentPresetSummary: Codable, Sendable, Equatable {
    public let id: String
    public let name: String
    public let category: String
    public let description: String
    public let templateType: String
    public let parametersSchema: JSONObject

    enum CodingKeys: String, CodingKey {
        case id, name, category, description
        case templateType = "template_type"
        case parametersSchema = "parameters_schema"
    }
}

public struct BlueprintApplySummary: Codable, Sendable, Equatable {
    public let knowledgeBasesCreated: Int
    public let knowledgeBasesUpdated: Int
    public let knowledgeBasesUnchanged: Int
    public let toolsCreated: Int
    public let toolsUpdated: Int
    public let toolsUnchanged: Int
    public let agentsCreated: Int
    public let agentsUpdated: Int
    public let agentsUnchanged: Int
    public let routinesCreated: Int
    public let routinesUpdated: Int
    public let routinesUnchanged: Int
    public let documentsIngested: Int

    enum CodingKeys: String, CodingKey {
        case knowledgeBasesCreated = "knowledge_bases_created"
        case knowledgeBasesUpdated = "knowledge_bases_updated"
        case knowledgeBasesUnchanged = "knowledge_bases_unchanged"
        case toolsCreated = "tools_created"
        case toolsUpdated = "tools_updated"
        case toolsUnchanged = "tools_unchanged"
        case agentsCreated = "agents_created"
        case agentsUpdated = "agents_updated"
        case agentsUnchanged = "agents_unchanged"
        case routinesCreated = "routines_created"
        case routinesUpdated = "routines_updated"
        case routinesUnchanged = "routines_unchanged"
        case documentsIngested = "documents_ingested"
    }
}

public struct BlueprintItemResult: Codable, Sendable, Equatable {
    public let id: String?
    public let key: String
    public let action: String
    public let version: Int?
    public let publishedVersion: Int?

    enum CodingKeys: String, CodingKey {
        case id, key, action, version
        case publishedVersion = "published_version"
    }
}

public struct AppBlueprintApplyResponse: Codable, Sendable, Equatable {
    public let schemaVersion: String
    public let dryRun: Bool
    public let valid: Bool
    public let summary: BlueprintApplySummary
    public let knowledgeBases: [BlueprintItemResult]
    public let tools: [BlueprintItemResult]
    public let agents: [BlueprintItemResult]
    public let routines: [BlueprintItemResult]
    public let agentIdsBySlug: [String: String]
    public let warnings: [String]

    enum CodingKeys: String, CodingKey {
        case valid, summary, tools, agents, routines, warnings
        case schemaVersion = "schema_version"
        case dryRun = "dry_run"
        case knowledgeBases = "knowledge_bases"
        case agentIdsBySlug = "agent_ids_by_slug"
    }
}
