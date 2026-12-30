import {
  AuthCoordinator,
  InMemoryTokenStore,
  type RuntimeAuthOptions,
  type TokenSession,
  type TokenStore,
} from "./auth.ts";
import type { AguiSseFrame, JsonObject, RunAgentInput } from "./protocol/agui.ts";
import type {
  A2uiCatalogListResponse,
  AdkSessionBinding,
  AgentPresetSummary,
  AppBlueprintApplyRequest,
  AppBlueprintApplyResponse,
  AppBlueprintExport,
  AppInfo,
  ArtifactDetail,
  ArtifactVersionInfo,
  BoundAgent,
  Conversation,
  ConversationState,
  CreateRoutineRequest,
  CreateRunRequest,
  FileMetadata,
  GenerateImageRequest,
  GenerateImageResponse,
  GenerateVideoRequest,
  GenerateVideoResponse,
  KnowledgeBase,
  KnowledgeChunkItem,
  KnowledgeDocument,
  KnowledgeMultiSearchRequest,
  KnowledgeMultiSearchResponse,
  KnowledgeSearchHit,
  MediaModelCatalogItem,
  MediaTaskResponse,
  MemoryItem,
  MergeMemoriesRequest,
  ModelCatalogResponse,
  DreamReviewResponse,
  ResumeRunRequest,
  RoutineResponse,
  RunDreamReviewRequest,
  RunEventHistoryItem,
  RunInfo,
  RunStepsSummary,
  SandboxAuditLog,
  SandboxInfo,
  SaveArtifactRequest,
  SearchMemoryRequest,
  TriggerAgentRequest,
  TriggerAgentResponse,
  TriggerRoutineResponse,
  UpdateMemoryRequest,
  UpdateRoutineRequest,
  UpsertMemoryRequest,
  UpsertUserCredentialRequest,
  UpsertUserMemoryProfileRequest,
  UserCreditLedgerEntry,
  UserCreditWallet,
  UserCredentialSummaryResponse,
  UserMemoryProfileData,
  UserMemoryProfileResponse,
  UserProfile,
  UserUsageRecordItem,
  UserUsageSummary,
  WsTicketResponse,
} from "./protocol/models.ts";
import type { RunUiState } from "./runtime/reducer.ts";
import {
  AlwaysOnlineNetworkMonitor,
  InMemoryRunCheckpointStore,
  ResilientRunController,
  type NetworkMonitor,
  type ResiliencePolicy,
  type RunCheckpointStore,
} from "./runtime/runController.ts";
import { SaasAgentHttpClient } from "./transport/httpClient.ts";
import {
  ConversationWebSocketClient,
  type WebSocketConstructor,
} from "./transport/websocket.ts";
import { generateUuid } from "./utils/encoding.ts";

function encodePathSegments(pathValue: string): string {
  return pathValue
    .split("/")
    .map((segment) => encodeURIComponent(segment))
    .join("/");
}

/**
 * Configuration for `SaasAgentClient`.
 * Backward-compatible superset of the original `ClientOptions`.
 */
export interface ClientOptions {
  baseUrl: string;
  /** Optional static token (App API key for backend scripts, or short-lived JWT). */
  token?: string;
  /** Optional platform admin key (server-side / scripts only). */
  platformAdminKey?: string;
  /** Custom `fetch` implementation (for tests or non-standard runtimes). */
  fetchImpl?: typeof fetch;
  /** Custom `WebSocket` constructor (for Node tests or polyfills). */
  webSocketImpl?: WebSocketConstructor;
  tokenStore?: TokenStore;
  checkpointStore?: RunCheckpointStore;
  networkMonitor?: NetworkMonitor;
  authOptions?: RuntimeAuthOptions;
  resiliencePolicy?: Partial<ResiliencePolicy>;
}

export type SaasAgentConfig = ClientOptions;

/**
 * Main entry point for the TypeScript SaaS Agent SDK.
 *
 * Works in Browser, Node 20+, Deno, Electron, and React Native with zero runtime dependencies.
 * Wraps multi-app REST APIs, single-flight token rotation, decoupled Run execution with
 * `after_seq` reconnection, AG-UI 1.0 SSE streaming, A2UI surfaces, and bidirectional
 * WebSocket / Live BIDI audio.
 */
export class SaasAgentClient {
  readonly config: SaasAgentConfig;
  readonly authCoordinator: AuthCoordinator;
  readonly httpClient: SaasAgentHttpClient;
  readonly runController: ResilientRunController;
  readonly tokenStore: TokenStore;
  readonly checkpointStore: RunCheckpointStore;
  readonly networkMonitor: NetworkMonitor;

  readonly auth: {
    refresh: (refreshToken: string, expiresInMinutes?: number) => Promise<TokenSession>;
    logout: (options?: { refreshToken?: string | null; revokeAll?: boolean }) => Promise<void>;
    createWsTicket: () => Promise<WsTicketResponse>;
  };

  readonly users: {
    getMyProfile: () => Promise<UserProfile>;
    updateMyProfile: (input: { displayName?: string | null; email?: string | null }) => Promise<UserProfile>;
    issueMyToken: (expiresInMinutes?: number) => Promise<TokenSession>;
    getMyUsageSummary: () => Promise<UserUsageSummary>;
    listMyUsageRecords: (limit?: number) => Promise<UserUsageRecordItem[]>;
    getMyCredits: () => Promise<UserCreditWallet>;
    getMyCreditLedger: (limit?: number) => Promise<UserCreditLedgerEntry[]>;
  };

  readonly apps: {
    getMyApp: () => Promise<AppInfo>;
    listBoundAgents: () => Promise<BoundAgent[]>;
    listModels: () => Promise<ModelCatalogResponse>;
    getAgentCapabilities: (agentId: string) => Promise<JsonObject>;
    getAgentCatalog: () => Promise<JsonObject>;
    listAgentPresets: () => Promise<AgentPresetSummary[]>;
    exportBlueprint: () => Promise<AppBlueprintExport>;
    applyBlueprint: (request: AppBlueprintApplyRequest) => Promise<AppBlueprintApplyResponse>;
    listA2uiCatalogs: () => Promise<A2uiCatalogListResponse>;
    getA2uiCatalog: (catalogKind: string, version?: string) => Promise<JsonObject>;
    triggerAgent: (
      agentId: string,
      request: TriggerAgentRequest,
      idempotencyKey?: string,
    ) => Promise<TriggerAgentResponse>;
  };

  readonly conversations: {
    create: (input: {
      agentId: string;
      title?: string;
      metadata?: JsonObject;
    }) => Promise<Conversation>;
    list: () => Promise<Conversation[]>;
    get: (conversationId: string) => Promise<Conversation>;
    update: (
      conversationId: string,
      input: { title?: string | null; status?: string | null; metadata?: JsonObject | null },
    ) => Promise<Conversation>;
    delete: (conversationId: string) => Promise<void>;
    getMessages: (conversationId: string) => Promise<JsonObject[]>;
    getState: (conversationId: string) => Promise<ConversationState>;
    rotateSession: (conversationId: string) => Promise<Conversation>;
    rewind: (conversationId: string, rewindBeforeInvocationId: string) => Promise<ConversationState>;
    listAdkSessions: (conversationId: string) => Promise<AdkSessionBinding[]>;
    saveArtifact: (
      conversationId: string,
      request: SaveArtifactRequest,
    ) => Promise<ArtifactVersionInfo>;
    listArtifacts: (conversationId: string) => Promise<string[]>;
    listArtifactVersions: (
      conversationId: string,
      filename: string,
    ) => Promise<ArtifactVersionInfo[]>;
    getArtifact: (
      conversationId: string,
      filename: string,
      version?: number | null,
    ) => Promise<ArtifactDetail>;
    deleteArtifact: (conversationId: string, filename: string) => Promise<void>;
  };

  readonly runs: {
    create: (
      conversationId: string,
      request: CreateRunRequest,
      idempotencyKey?: string | null,
      signal?: AbortSignal,
    ) => Promise<RunInfo>;
    list: (options?: {
      conversationId?: string | null;
      status?: string | null;
      limit?: number;
      offset?: number;
    }) => Promise<RunInfo[]>;
    get: (runId: string) => Promise<RunInfo>;
    getEventsHistory: (runId: string, afterSeq?: number) => Promise<RunEventHistoryItem[]>;
    getSteps: (runId: string) => Promise<RunStepsSummary>;
    cancel: (runId: string) => Promise<RunInfo>;
    resume: (
      runId: string,
      request: ResumeRunRequest,
      idempotencyKey?: string | null,
    ) => Promise<RunInfo>;
    streamEventsRaw: (
      runId: string,
      afterSeq?: number,
      signal?: AbortSignal,
    ) => AsyncGenerator<AguiSseFrame>;
    sendMessageAndStream: (
      conversationId: string,
      input: {
        message?: string | null;
        fileIds?: string[];
        state?: JsonObject | null;
        aguiInput?: RunAgentInput | null;
        forwardedProps?: JsonObject | null;
        autoResumeOnCrash?: boolean;
        idempotencyKey?: string;
        localTurnId?: string;
        signal?: AbortSignal;
      },
    ) => AsyncGenerator<AguiSseFrame>;
    streamWithReconnect: (
      runId: string,
      afterSeq?: number,
      signal?: AbortSignal,
    ) => AsyncGenerator<AguiSseFrame>;
    followRunChain: (
      runId: string,
      afterSeq?: number,
      signal?: AbortSignal,
    ) => AsyncGenerator<AguiSseFrame>;
    resumeAndStream: (
      pausedRunId: string,
      input?: {
        confirmed?: boolean;
        payload?: JsonObject;
        interruptId?: string | null;
        toolCallId?: string | null;
        status?: string | null;
        idempotencyKey?: string;
        signal?: AbortSignal;
      },
    ) => AsyncGenerator<AguiSseFrame>;
    observeUiState: (
      frames: AsyncIterable<AguiSseFrame>,
      options?: { coalesceWindowMs?: number; initialState?: RunUiState },
    ) => AsyncGenerator<RunUiState>;
    reconcilePending: (conversationId?: string | null, signal?: AbortSignal) => Promise<RunInfo[]>;
  };

  readonly files: {
    upload: (input: {
      filename: string;
      contentType: string;
      data: Blob | Uint8Array;
      purpose?: string;
      metadata?: JsonObject;
      signal?: AbortSignal;
    }) => Promise<FileMetadata>;
    list: (options?: { purpose?: string | null; limit?: number; offset?: number }) => Promise<FileMetadata[]>;
    getMetadata: (fileId: string) => Promise<FileMetadata>;
    downloadBytes: (fileId: string) => Promise<Uint8Array>;
    delete: (fileId: string) => Promise<void>;
  };

  readonly media: {
    listModels: (modality?: string | null) => Promise<MediaModelCatalogItem[]>;
    generateImages: (request: GenerateImageRequest) => Promise<GenerateImageResponse>;
    generateVideo: (request: GenerateVideoRequest) => Promise<GenerateVideoResponse>;
    getTask: (taskId: string, sync?: boolean) => Promise<MediaTaskResponse>;
    cancelTask: (taskId: string) => Promise<MediaTaskResponse>;
  };

  readonly memories: {
    upsert: (request: UpsertMemoryRequest) => Promise<MemoryItem>;
    list: (options?: { category?: string | null; limit?: number }) => Promise<MemoryItem[]>;
    search: (request: SearchMemoryRequest) => Promise<MemoryItem[]>;
    merge: (request: MergeMemoriesRequest) => Promise<MemoryItem>;
    update: (memoryId: string, request: UpdateMemoryRequest) => Promise<MemoryItem>;
    delete: (memoryId: string) => Promise<void>;
    getProfile: () => Promise<UserMemoryProfileResponse>;
    updateProfile: (request: UpsertUserMemoryProfileRequest) => Promise<UserMemoryProfileResponse>;
    runDreamReview: (request?: RunDreamReviewRequest) => Promise<DreamReviewResponse>;
  };

  readonly knowledge: {
    list: (options?: { limit?: number; offset?: number }) => Promise<KnowledgeBase[]>;
    get: (kbId: string) => Promise<KnowledgeBase>;
    listDocuments: (
      kbId: string,
      options?: { limit?: number; offset?: number },
    ) => Promise<KnowledgeDocument[]>;
    getDocument: (kbId: string, documentId: string) => Promise<KnowledgeDocument>;
    search: (
      kbId: string,
      query: string,
      options?: {
        topK?: number;
        filters?: JsonObject | null;
        fusionMode?: string | null;
        rrfK?: number | null;
        expandNeighbors?: boolean | null;
        scoreThreshold?: number | null;
        rerank?: boolean | null;
      },
    ) => Promise<KnowledgeSearchHit[]>;
    searchMulti: (request: KnowledgeMultiSearchRequest) => Promise<KnowledgeMultiSearchResponse>;
    listDocumentChunks: (
      kbId: string,
      documentId: string,
      options?: { limit?: number; offset?: number },
    ) => Promise<KnowledgeChunkItem[]>;
  };

  readonly sandboxes: {
    list: (options?: {
      userId?: string | null;
      conversationId?: string | null;
      status?: string | null;
      limit?: number;
      offset?: number;
    }) => Promise<SandboxInfo[]>;
    get: (sandboxId: string) => Promise<SandboxInfo>;
    renew: (sandboxId: string, ttlSeconds?: number | null) => Promise<SandboxInfo>;
    delete: (sandboxId: string) => Promise<void>;
    listAuditLogs: (
      sandboxId: string,
      options?: { limit?: number; offset?: number },
    ) => Promise<SandboxAuditLog[]>;
  };

  readonly routines: {
    create: (request: CreateRoutineRequest) => Promise<RoutineResponse>;
    list: (options?: {
      userId?: string | null;
      status?: string | null;
      limit?: number;
    }) => Promise<RoutineResponse[]>;
    get: (routineId: string) => Promise<RoutineResponse>;
    update: (routineId: string, request: UpdateRoutineRequest) => Promise<RoutineResponse>;
    delete: (routineId: string) => Promise<void>;
    triggerNow: (routineId: string) => Promise<TriggerRoutineResponse>;
  };

  readonly userCredentials: {
    list: () => Promise<UserCredentialSummaryResponse[]>;
    upsert: (
      credentialKey: string,
      request: UpsertUserCredentialRequest,
    ) => Promise<UserCredentialSummaryResponse>;
    delete: (credentialKey: string) => Promise<void>;
  };

  constructor(options: SaasAgentConfig) {
    this.config = options;
    const initialSession = options.token ? { access_token: options.token } : null;
    this.tokenStore = options.tokenStore ?? new InMemoryTokenStore(initialSession);
    this.checkpointStore = options.checkpointStore ?? new InMemoryRunCheckpointStore();
    this.networkMonitor = options.networkMonitor ?? new AlwaysOnlineNetworkMonitor();

    let httpRef: SaasAgentHttpClient;
    this.authCoordinator = new AuthCoordinator(
      this.tokenStore,
      (refreshToken) =>
        httpRef.postUnauthenticatedJson<TokenSession>("/v1/auth/refresh", {
          refresh_token: refreshToken,
        }),
      options.authOptions,
    );

    this.httpClient = new SaasAgentHttpClient({
      baseUrl: options.baseUrl,
      authCoordinator: this.authCoordinator,
      authOptions: options.authOptions,
      platformAdminKey: options.platformAdminKey,
      fetchImpl: options.fetchImpl,
    });
    httpRef = this.httpClient;

    this.runController = new ResilientRunController({
      httpClient: this.httpClient,
      checkpointStore: this.checkpointStore,
      networkMonitor: this.networkMonitor,
      policy: options.resiliencePolicy,
    });

    this.auth = {
      refresh: async (refreshToken, expiresInMinutes) => {
        const payload: Record<string, unknown> = { refresh_token: refreshToken };
        if (expiresInMinutes !== undefined) payload.expires_in_minutes = expiresInMinutes;
        const session = await this.httpClient.postUnauthenticatedJson<TokenSession>(
          "/v1/auth/refresh",
          payload,
        );
        await this.authCoordinator.setSession(session);
        return session;
      },
      logout: async (logoutOpts) => {
        const existing = await this.tokenStore.getSession();
        const refreshToken = logoutOpts?.refreshToken ?? existing?.refresh_token ?? null;
        try {
          await this.httpClient.postJson<void>("/v1/auth/logout", {
            refresh_token: refreshToken,
            revoke_all: logoutOpts?.revokeAll ?? false,
          });
        } catch {
          // Best-effort remote revoke; always clear local session
        }
        await this.authCoordinator.clearSession();
      },
      createWsTicket: () => this.httpClient.postJson<WsTicketResponse>("/v1/auth/ws-ticket", {}),
    };

    this.users = {
      getMyProfile: () => this.httpClient.getJson<UserProfile>("/v1/users/me"),
      updateMyProfile: (input) =>
        this.httpClient.patchJson<UserProfile>("/v1/users/me", {
          display_name: input.displayName,
          email: input.email,
        }),
      issueMyToken: async (expiresInMinutes) => {
        const body: Record<string, unknown> = {};
        if (expiresInMinutes !== undefined) body.expires_in_minutes = expiresInMinutes;
        return this.httpClient.postJson<TokenSession>("/v1/users/me/token", body);
      },
      getMyUsageSummary: () => this.httpClient.getJson<UserUsageSummary>("/v1/users/me/usage"),
      listMyUsageRecords: (limit = 50) =>
        this.httpClient.getJson<UserUsageRecordItem[]>("/v1/users/me/usage/records", {
          query: { limit },
        }),
      getMyCredits: () => this.httpClient.getJson<UserCreditWallet>("/v1/users/me/credits"),
      getMyCreditLedger: (limit = 50) =>
        this.httpClient.getJson<UserCreditLedgerEntry[]>("/v1/users/me/credits/ledger", {
          query: { limit },
        }),
    };

    this.apps = {
      getMyApp: () => this.httpClient.getJson<AppInfo>("/v1/apps/me"),
      listBoundAgents: () => this.httpClient.getJson<BoundAgent[]>("/v1/apps/me/agents"),
      listModels: () => this.httpClient.getJson<ModelCatalogResponse>("/v1/models"),
      getAgentCapabilities: (agentId) =>
        this.httpClient.getJson<JsonObject>(`/v1/agents/${agentId}/agui/capabilities`),
      getAgentCatalog: () => this.httpClient.getJson<JsonObject>("/v1/agents/catalog"),
      listAgentPresets: () => this.httpClient.getJson<AgentPresetSummary[]>("/v1/agents/presets"),
      exportBlueprint: () => this.httpClient.getJson<AppBlueprintExport>("/v1/apps/me/blueprint"),
      applyBlueprint: (request) =>
        this.httpClient.postJson<AppBlueprintApplyResponse>("/v1/apps/me/blueprint/apply", request),
      listA2uiCatalogs: () => this.httpClient.getJson<A2uiCatalogListResponse>("/v1/a2ui/catalogs"),
      getA2uiCatalog: (catalogKind, version = "1.0") =>
        this.httpClient.getJson<JsonObject>(`/v1/a2ui/catalogs/${catalogKind}`, {
          query: { version },
        }),
      triggerAgent: (agentId, request, idempotencyKey) =>
        this.httpClient.postJson<TriggerAgentResponse>(
          `/v1/agents/${agentId}/trigger`,
          request,
          idempotencyKey ? { headers: { "Idempotency-Key": idempotencyKey } } : undefined,
        ),
    };

    this.conversations = {
      create: (input) =>
        this.httpClient.postJson<Conversation>("/v1/conversations", {
          agent_id: input.agentId,
          title: input.title ?? "New Conversation",
          metadata: input.metadata ?? {},
        }),
      list: () => this.httpClient.getJson<Conversation[]>("/v1/conversations"),
      get: (conversationId) =>
        this.httpClient.getJson<Conversation>(`/v1/conversations/${conversationId}`),
      update: (conversationId, input) =>
        this.httpClient.patchJson<Conversation>(`/v1/conversations/${conversationId}`, {
          title: input.title,
          status: input.status,
          metadata: input.metadata,
        }),
      delete: (conversationId) => this.httpClient.delete(`/v1/conversations/${conversationId}`),
      getMessages: (conversationId) =>
        this.httpClient.getJson<JsonObject[]>(`/v1/conversations/${conversationId}/messages`),
      getState: (conversationId) =>
        this.httpClient.getJson<ConversationState>(`/v1/conversations/${conversationId}/state`),
      rotateSession: (conversationId) =>
        this.httpClient.postJson<Conversation>(`/v1/conversations/${conversationId}/rotate-session`, {}),
      rewind: (conversationId, rewindBeforeInvocationId) =>
        this.httpClient.postJson<ConversationState>(`/v1/conversations/${conversationId}/rewind`, {
          rewind_before_invocation_id: rewindBeforeInvocationId,
        }),
      listAdkSessions: (conversationId) =>
        this.httpClient.getJson<AdkSessionBinding[]>(
          `/v1/conversations/${conversationId}/adk-sessions`,
        ),
      saveArtifact: (conversationId, request) =>
        this.httpClient.postJson<ArtifactVersionInfo>(
          `/v1/conversations/${conversationId}/artifacts`,
          request,
        ),
      listArtifacts: (conversationId) =>
        this.httpClient.getJson<string[]>(`/v1/conversations/${conversationId}/artifacts`),
      listArtifactVersions: (conversationId, filename) =>
        this.httpClient.getJson<ArtifactVersionInfo[]>(
          `/v1/conversations/${conversationId}/artifacts/${encodePathSegments(filename)}/versions`,
        ),
      getArtifact: (conversationId, filename, version) =>
        this.httpClient.getJson<ArtifactDetail>(
          `/v1/conversations/${conversationId}/artifacts/${encodePathSegments(filename)}`,
          { query: { version } },
        ),
      deleteArtifact: (conversationId, filename) =>
        this.httpClient.delete(
          `/v1/conversations/${conversationId}/artifacts/${encodePathSegments(filename)}`,
        ),
    };

    this.runs = {
      create: (conversationId, request, idempotencyKey, signal) => {
        const key = idempotencyKey === undefined ? generateUuid() : idempotencyKey;
        return this.httpClient.postJson<RunInfo>(
          `/v1/conversations/${conversationId}/runs`,
          request,
          {
            query: { stream: "false" },
            headers: key ? { "Idempotency-Key": key } : undefined,
            signal,
          },
        );
      },
      list: (listOpts) => {
        const path = listOpts?.conversationId
          ? `/v1/conversations/${listOpts.conversationId}/runs`
          : "/v1/runs";
        return this.httpClient.getJson<RunInfo[]>(path, {
          query: {
            status: listOpts?.status,
            limit: listOpts?.limit ?? 50,
            offset: listOpts?.offset ?? 0,
          },
        });
      },
      get: (runId) => this.httpClient.getJson<RunInfo>(`/v1/runs/${runId}`),
      getEventsHistory: (runId, afterSeq = 0) =>
        this.httpClient.getJson<RunEventHistoryItem[]>(`/v1/runs/${runId}/events/history`, {
          query: { after_seq: afterSeq },
        }),
      getSteps: (runId) => this.httpClient.getJson<RunStepsSummary>(`/v1/runs/${runId}/steps`),
      cancel: (runId) => this.httpClient.postJson<RunInfo>(`/v1/runs/${runId}/cancel`, {}),
      resume: (runId, request, idempotencyKey) => {
        const key = idempotencyKey === undefined ? generateUuid() : idempotencyKey;
        return this.httpClient.postJson<RunInfo>(`/v1/runs/${runId}/resume`, request, {
          headers: key ? { "Idempotency-Key": key } : undefined,
        });
      },
      streamEventsRaw: (runId, afterSeq = 0, signal) =>
        this.httpClient.streamSse(`/v1/runs/${runId}/events`, {
          method: "GET",
          query: { after_seq: afterSeq },
          headers: { "Last-Event-ID": String(afterSeq) },
          signal,
        }),
      sendMessageAndStream: (conversationId, input) =>
        this.runController.sendMessageAndStream(
          conversationId,
          {
            message: input.message,
            state: input.state,
            agui_input: input.aguiInput,
            forwarded_props: input.forwardedProps,
            file_ids: input.fileIds ?? [],
            auto_resume_on_crash: input.autoResumeOnCrash ?? false,
          },
          {
            localTurnId: input.localTurnId,
            idempotencyKey: input.idempotencyKey,
            signal: input.signal,
          },
        ),
      streamWithReconnect: (runId, afterSeq = 0, signal) =>
        this.runController.streamRunWithReconnect(runId, afterSeq, signal),
      followRunChain: (runId, afterSeq = 0, signal) =>
        this.runController.followRunChain(runId, afterSeq, signal),
      resumeAndStream: (pausedRunId, input) =>
        this.runController.resumeRunAndStream(
          pausedRunId,
          {
            confirmed: input?.confirmed ?? true,
            payload: input?.payload ?? {},
            interrupt_id: input?.interruptId,
            tool_call_id: input?.toolCallId,
            status: input?.status,
          },
          {
            idempotencyKey: input?.idempotencyKey,
            signal: input?.signal,
          },
        ),
      observeUiState: (frames, observeOpts) =>
        this.runController.observeReducedState(frames, observeOpts),
      reconcilePending: (conversationId, signal) =>
        this.runController.reconcilePendingRuns(conversationId, signal),
    };

    this.files = {
      upload: (input) =>
        this.httpClient.postMultipartFile<FileMetadata>("/v1/files", {
          filename: input.filename,
          contentType: input.contentType,
          data: input.data,
          purpose: input.purpose ?? "attachment",
          metadataJson: input.metadata ? JSON.stringify(input.metadata) : undefined,
          signal: input.signal,
        }),
      list: (listOpts) =>
        this.httpClient.getJson<FileMetadata[]>("/v1/files", {
          query: {
            purpose: listOpts?.purpose,
            limit: listOpts?.limit ?? 50,
            offset: listOpts?.offset ?? 0,
          },
        }),
      getMetadata: (fileId) => this.httpClient.getJson<FileMetadata>(`/v1/files/${fileId}`),
      downloadBytes: (fileId) => this.httpClient.downloadBytes(`/v1/files/${fileId}/content`),
      delete: (fileId) => this.httpClient.delete(`/v1/files/${fileId}`),
    };

    this.media = {
      listModels: (modality) =>
        this.httpClient.getJson<MediaModelCatalogItem[]>("/v1/media/models", {
          query: { modality },
        }),
      generateImages: (request) =>
        this.httpClient.postJson<GenerateImageResponse>("/v1/media/images/generate", request),
      generateVideo: (request) =>
        this.httpClient.postJson<GenerateVideoResponse>("/v1/media/videos/generate", request),
      getTask: (taskId, sync = true) =>
        this.httpClient.getJson<MediaTaskResponse>(`/v1/media/tasks/${taskId}`, {
          query: { sync },
        }),
      cancelTask: (taskId) =>
        this.httpClient.postJson<MediaTaskResponse>(`/v1/media/tasks/${taskId}/cancel`, {}),
    };

    this.memories = {
      upsert: (request) => this.httpClient.postJson<MemoryItem>("/v1/memories", request),
      list: (listOpts) =>
        this.httpClient.getJson<MemoryItem[]>("/v1/memories", {
          query: { category: listOpts?.category, limit: listOpts?.limit ?? 50 },
        }),
      search: (request) => this.httpClient.postJson<MemoryItem[]>("/v1/memories/search", request),
      merge: (request) => this.httpClient.postJson<MemoryItem>("/v1/memories/merge", request),
      update: (memoryId, request) =>
        this.httpClient.putJson<MemoryItem>(`/v1/memories/${memoryId}`, request),
      delete: (memoryId) => this.httpClient.delete(`/v1/memories/${memoryId}`),
      getProfile: () => this.httpClient.getJson<UserMemoryProfileResponse>("/v1/memories/profile"),
      updateProfile: (request) =>
        this.httpClient.putJson<UserMemoryProfileResponse>("/v1/memories/profile", request),
      runDreamReview: (request) =>
        this.httpClient.postJson<DreamReviewResponse>("/v1/memories/dream-review", request ?? {}),
    };

    this.knowledge = {
      list: (listOpts) =>
        this.httpClient.getJson<KnowledgeBase[]>("/v1/knowledge-bases", {
          query: { limit: listOpts?.limit ?? 50, offset: listOpts?.offset ?? 0 },
        }),
      get: (kbId) => this.httpClient.getJson<KnowledgeBase>(`/v1/knowledge-bases/${kbId}`),
      listDocuments: (kbId, listOpts) =>
        this.httpClient.getJson<KnowledgeDocument[]>(`/v1/knowledge-bases/${kbId}/documents`, {
          query: { limit: listOpts?.limit ?? 50, offset: listOpts?.offset ?? 0 },
        }),
      getDocument: (kbId, documentId) =>
        this.httpClient.getJson<KnowledgeDocument>(
          `/v1/knowledge-bases/${kbId}/documents/${documentId}`,
        ),
      search: (kbId, query, searchOpts) =>
        this.httpClient.postJson<KnowledgeSearchHit[]>(`/v1/knowledge-bases/${kbId}/search`, {
          query,
          top_k: searchOpts?.topK ?? 5,
          filters: searchOpts?.filters,
          fusion_mode: searchOpts?.fusionMode,
          rrf_k: searchOpts?.rrfK,
          expand_neighbors: searchOpts?.expandNeighbors,
          score_threshold: searchOpts?.scoreThreshold,
          rerank: searchOpts?.rerank,
        }),
      searchMulti: (request) =>
        this.httpClient.postJson<KnowledgeMultiSearchResponse>("/v1/knowledge-bases/search", request),
      listDocumentChunks: (kbId, documentId, listOpts) =>
        this.httpClient.getJson<KnowledgeChunkItem[]>(
          `/v1/knowledge-bases/${kbId}/documents/${documentId}/chunks`,
          { query: { limit: listOpts?.limit ?? 50, offset: listOpts?.offset ?? 0 } },
        ),
    };

    this.sandboxes = {
      list: (listOpts) =>
        this.httpClient.getJson<SandboxInfo[]>("/v1/sandboxes", {
          query: {
            user_id: listOpts?.userId,
            conversation_id: listOpts?.conversationId,
            status: listOpts?.status,
            limit: listOpts?.limit ?? 50,
            offset: listOpts?.offset ?? 0,
          },
        }),
      get: (sandboxId) => this.httpClient.getJson<SandboxInfo>(`/v1/sandboxes/${sandboxId}`),
      renew: (sandboxId, ttlSeconds) => {
        const body: Record<string, unknown> = {};
        if (ttlSeconds !== undefined && ttlSeconds !== null) body.ttl_seconds = ttlSeconds;
        return this.httpClient.postJson<SandboxInfo>(`/v1/sandboxes/${sandboxId}/renew`, body);
      },
      delete: (sandboxId) => this.httpClient.delete(`/v1/sandboxes/${sandboxId}`),
      listAuditLogs: (sandboxId, listOpts) =>
        this.httpClient.getJson<SandboxAuditLog[]>(`/v1/sandboxes/${sandboxId}/audit-logs`, {
          query: { limit: listOpts?.limit ?? 100, offset: listOpts?.offset ?? 0 },
        }),
    };

    this.routines = {
      create: (request) => this.httpClient.postJson<RoutineResponse>("/v1/routines", request),
      list: (listOpts) =>
        this.httpClient.getJson<RoutineResponse[]>("/v1/routines", {
          query: {
            user_id: listOpts?.userId,
            status: listOpts?.status,
            limit: listOpts?.limit ?? 50,
          },
        }),
      get: (routineId) => this.httpClient.getJson<RoutineResponse>(`/v1/routines/${routineId}`),
      update: (routineId, request) =>
        this.httpClient.patchJson<RoutineResponse>(`/v1/routines/${routineId}`, request),
      delete: (routineId) => this.httpClient.delete(`/v1/routines/${routineId}`),
      triggerNow: (routineId) =>
        this.httpClient.postJson<TriggerRoutineResponse>(`/v1/routines/${routineId}/trigger`, {}),
    };

    this.userCredentials = {
      list: () => this.httpClient.getJson<UserCredentialSummaryResponse[]>("/v1/user-credentials"),
      upsert: (credentialKey, request) =>
        this.httpClient.putJson<UserCredentialSummaryResponse>(
          `/v1/user-credentials/${encodeURIComponent(credentialKey)}`,
          request,
        ),
      delete: (credentialKey) =>
        this.httpClient.delete(`/v1/user-credentials/${encodeURIComponent(credentialKey)}`),
    };
  }

  /**
   * Resolves a relative signed media path (e.g. `/v1/media/artifacts/<token>`) against
   * `baseUrl` so `<img>` / `<video>` elements can stream HTTP 206 Range media directly.
   */
  resolveMediaUrl(pathOrUrl: string): string {
    const trimmed = pathOrUrl.trim();
    if (trimmed.startsWith("http://") || trimmed.startsWith("https://")) {
      return trimmed;
    }
    const base = this.httpClient.baseUrl;
    const normalized = trimmed.startsWith("/") ? trimmed : `/${trimmed}`;
    return `${base}${normalized}`;
  }

  /**
   * Legacy helper: updates the active static bearer token synchronously/immediately.
   * For rotating JWT + refresh sessions, prefer `setTokenSession`.
   */
  setToken(token: string | undefined): void {
    if (token) {
      void this.tokenStore.saveSession({ access_token: token });
    } else {
      void this.tokenStore.clear();
    }
  }

  async setTokenSession(session: TokenSession): Promise<void> {
    await this.authCoordinator.setSession(session);
  }

  async clearTokenSession(): Promise<void> {
    await this.authCoordinator.clearSession();
  }

  openWebSocket(conversationId: string): ConversationWebSocketClient {
    return new ConversationWebSocketClient(this.httpClient, conversationId, {
      webSocketImpl: this.config.webSocketImpl,
    });
  }

  // --- Legacy Top-Level Methods (100% Backward Compatible) ---

  getPlatformAuthConfig() {
    return this.httpClient.getJson<Record<string, unknown>>("/v1/platform/auth/config");
  }

  registerPlatformUser(payload: {
    email: string;
    password: string;
    display_name: string;
    turnstile_token?: string;
  }) {
    return this.httpClient.postJson<Record<string, unknown>>("/v1/platform/auth/register", payload);
  }

  loginPlatformUser(payload: { email: string; password: string }) {
    return this.httpClient.postJson<Record<string, unknown>>("/v1/platform/auth/login", payload);
  }

  getDashboardOverview(days = 30) {
    return this.httpClient.getJson<Record<string, unknown>>("/v1/platform/dashboard/overview", {
      query: { days },
    });
  }

  createApp(payload: {
    slug: string;
    name: string;
    rpm_limit?: number;
    tpm_limit?: number;
    max_concurrent_runs?: number;
    monthly_budget_micros?: number;
    initial_balance_micros?: number;
    enforce_balance?: boolean;
  }) {
    return this.httpClient.postJson<Record<string, unknown>>("/v1/apps", payload);
  }

  listApps() {
    return this.httpClient.getJson<Array<Record<string, unknown>>>("/v1/apps");
  }

  createAgent(payload: Record<string, unknown>) {
    return this.httpClient.postJson<Record<string, unknown>>("/v1/agents", payload);
  }

  publishAgent(agentId: string, changelog?: string) {
    return this.httpClient.postJson<Record<string, unknown>>(
      `/v1/agents/${agentId}/publish`,
      changelog ? { changelog } : {},
    );
  }

  createConversation(payload: { agent_id: string; title?: string }) {
    return this.httpClient.postJson<Record<string, unknown>>("/v1/conversations", payload);
  }

  startRun(conversationId: string, message: string, idempotencyKey?: string) {
    return this.httpClient.postJson<Record<string, unknown>>(
      `/v1/conversations/${conversationId}/runs`,
      { message },
      { headers: idempotencyKey ? { "Idempotency-Key": idempotencyKey } : undefined },
    );
  }

  getRun(runId: string) {
    return this.httpClient.getJson<Record<string, unknown>>(`/v1/runs/${runId}`);
  }

  getRunSteps(runId: string) {
    return this.httpClient.getJson<Record<string, unknown>>(`/v1/runs/${runId}/steps`);
  }

  streamRunEvents(runId: string, afterSeq = 0): AsyncGenerator<AguiSseFrame> {
    return this.httpClient.streamSse(`/v1/runs/${runId}/events`, {
      method: "GET",
      query: { after_seq: afterSeq },
    });
  }

  uploadFile(file: Blob, filename: string, purpose = "attachment") {
    return this.httpClient.postMultipartFile<Record<string, unknown>>("/v1/files", {
      filename,
      contentType: file.type || "application/octet-stream",
      data: file,
      purpose,
    });
  }

  createKnowledgeBase(payload: { name: string; description?: string }) {
    return this.httpClient.postJson<Record<string, unknown>>("/v1/knowledge-bases", payload);
  }

  searchKnowledgeBase(
    kbId: string,
    query: string,
    topK = 5,
    filters?: Record<string, unknown>,
  ) {
    const body: Record<string, unknown> = { query, top_k: topK };
    if (filters !== undefined) {
      body.filters = filters;
    }
    return this.httpClient.postJson<Array<Record<string, unknown>>>(
      `/v1/knowledge-bases/${kbId}/search`,
      body,
    );
  }

  listBillingPlans() {
    return this.httpClient.getJson<Array<Record<string, unknown>>>("/v1/billing/plans");
  }

  updateGlobalPlan(slug: string, payload: Record<string, unknown>) {
    return this.httpClient.patchJson<Record<string, unknown>>(
      `/v1/platform/plans/${encodeURIComponent(slug)}`,
      payload,
    );
  }

  getSubscription() {
    return this.httpClient.getJson<Record<string, unknown> | null>("/v1/billing/subscription");
  }

  subscribePlan(planSlug: string, enforceBalance = true) {
    return this.httpClient.postJson<Record<string, unknown>>("/v1/billing/subscription", {
      plan_slug: planSlug,
      enforce_balance: enforceBalance,
    });
  }

  getDeveloperSubscription() {
    return this.httpClient.getJson<Record<string, unknown> | null>(
      "/v1/platform/billing/subscription",
    );
  }

  subscribeDeveloperPlan(planSlug: string, enforceBalance = true) {
    return this.httpClient.postJson<Record<string, unknown>>(
      "/v1/platform/billing/subscription",
      {
        plan_slug: planSlug,
        enforce_balance: enforceBalance,
      },
    );
  }

  getDeveloperUsageQuotas() {
    return this.httpClient.getJson<Record<string, unknown>>("/v1/platform/billing/usage-quotas");
  }

  getPaymentProviders() {
    return this.httpClient.getJson<Record<string, unknown>>("/v1/billing/payment-providers");
  }

  createPaymentOrder(payload: {
    provider: "alipay" | "wechat_pay" | "stripe";
    kind: "subscription" | "topup";
    plan_slug?: string;
    amount_micros?: number;
    amount_cents?: number;
    channel?: "pc" | "mobile" | "qr";
    enforce_balance?: boolean;
    success_url?: string;
    cancel_url?: string;
  }) {
    return this.httpClient.postJson<Record<string, unknown>>("/v1/billing/orders", payload);
  }

  listPaymentOrders(limit = 30, offset = 0) {
    return this.httpClient.getJson<Array<Record<string, unknown>>>("/v1/billing/orders", {
      query: { limit, offset },
    });
  }

  getPaymentOrder(orderNo: string, sync = false) {
    return this.httpClient.getJson<Record<string, unknown>>(
      `/v1/billing/orders/${encodeURIComponent(orderNo)}`,
      { query: { sync } },
    );
  }

  getWallet() {
    return this.httpClient.getJson<Record<string, unknown>>("/v1/billing/wallet");
  }

  updateWallet(enforceBalance: boolean) {
    return this.httpClient.patchJson<Record<string, unknown>>("/v1/billing/wallet", {
      enforce_balance: enforceBalance,
    });
  }

  listWalletLedger(limit = 50, offset = 0) {
    return this.httpClient.getJson<Array<Record<string, unknown>>>("/v1/billing/ledger", {
      query: { limit, offset },
    });
  }

  topupWallet(amountMicros: number, description = "Top-up") {
    return this.httpClient.postJson<Record<string, unknown>>("/v1/billing/wallet/topup", {
      amount_micros: amountMicros,
      description,
    });
  }

  getDeveloperWallet() {
    return this.httpClient.getJson<Record<string, unknown>>("/v1/platform/billing/wallet");
  }

  listDeveloperWalletLedger(limit = 50, offset = 0) {
    return this.httpClient.getJson<Array<Record<string, unknown>>>(
      "/v1/platform/billing/ledger",
      { query: { limit, offset } },
    );
  }

  topupDeveloperWallet(userId: string, amountMicros: number, description = "Top-up") {
    return this.httpClient.postJson<Record<string, unknown>>(
      `/v1/platform/users/${encodeURIComponent(userId)}/wallet/topup`,
      { amount_micros: amountMicros, description },
    );
  }

  updateDeveloperWallet(userId: string, enforceBalance: boolean) {
    return this.httpClient.patchJson<Record<string, unknown>>(
      `/v1/platform/users/${encodeURIComponent(userId)}/wallet`,
      { enforce_balance: enforceBalance },
    );
  }

  getUsageAnalytics(days = 30, groupBy: "day" | "agent" | "model" = "day") {
    return this.httpClient.getJson<Record<string, unknown>>("/v1/usage/analytics", {
      query: { days, group_by: groupBy },
    });
  }
}
