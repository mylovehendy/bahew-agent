import Foundation

public struct RunCheckpoint: Codable, Sendable, Equatable {
    public let localTurnId: String
    public let conversationId: String
    public let idempotencyKey: String
    public let runId: String?
    public let lastSeq: Int
    public let status: String
    public let updatedAtEpochMs: Int64

    public init(
        localTurnId: String,
        conversationId: String,
        idempotencyKey: String,
        runId: String?,
        lastSeq: Int,
        status: String,
        updatedAtEpochMs: Int64 = Int64(Date().timeIntervalSince1970 * 1000)
    ) {
        self.localTurnId = localTurnId
        self.conversationId = conversationId
        self.idempotencyKey = idempotencyKey
        self.runId = runId
        self.lastSeq = lastSeq
        self.status = status
        self.updatedAtEpochMs = updatedAtEpochMs
    }
}

public protocol RunCheckpointStore: Sendable {
    func upsert(_ checkpoint: RunCheckpoint) async
    func getByLocalTurnId(_ localTurnId: String) async -> RunCheckpoint?
    func getByRunId(_ runId: String) async -> RunCheckpoint?
    func listPending(conversationId: String?) async -> [RunCheckpoint]
    func updateProgress(runId: String, lastSeq: Int, status: String) async
    func delete(_ localTurnId: String) async
}

private let terminalStatuses: Set<String> = ["completed", "failed", "cancelled"]

public actor InMemoryRunCheckpointStore: RunCheckpointStore {
    private var items: [String: RunCheckpoint] = [:]

    public init() {}

    public func upsert(_ checkpoint: RunCheckpoint) {
        items[checkpoint.localTurnId] = checkpoint
    }

    public func getByLocalTurnId(_ localTurnId: String) -> RunCheckpoint? {
        items[localTurnId]
    }

    public func getByRunId(_ runId: String) -> RunCheckpoint? {
        items.values.first { $0.runId == runId }
    }

    public func listPending(conversationId: String?) -> [RunCheckpoint] {
        items.values.filter { cp in
            (conversationId == nil || cp.conversationId == conversationId) && !terminalStatuses.contains(cp.status)
        }
    }

    public func updateProgress(runId: String, lastSeq: Int, status: String) {
        guard let existing = items.values.first(where: { $0.runId == runId }) else { return }
        items[existing.localTurnId] = RunCheckpoint(
            localTurnId: existing.localTurnId,
            conversationId: existing.conversationId,
            idempotencyKey: existing.idempotencyKey,
            runId: existing.runId,
            lastSeq: max(existing.lastSeq, lastSeq),
            status: status,
            updatedAtEpochMs: Int64(Date().timeIntervalSince1970 * 1000)
        )
    }

    public func delete(_ localTurnId: String) {
        items.removeValue(forKey: localTurnId)
    }
}

public protocol NetworkMonitor: Sendable {
    var isOnline: Bool { get }
    func waitUntilOnline() async
}

public final class AlwaysOnlineNetworkMonitor: NetworkMonitor, Sendable {
    public init() {}
    public var isOnline: Bool { true }
    public func waitUntilOnline() async {}
}

public struct ResiliencePolicy: Sendable, Equatable {
    public let maxStreamReconnectAttempts: Int
    public let initialBackoffMs: UInt64
    public let maxBackoffMs: UInt64
    public let createRunRetriesOnNetworkError: Int

    public init(
        maxStreamReconnectAttempts: Int = 12,
        initialBackoffMs: UInt64 = 500,
        maxBackoffMs: UInt64 = 15_000,
        createRunRetriesOnNetworkError: Int = 3
    ) {
        self.maxStreamReconnectAttempts = maxStreamReconnectAttempts
        self.initialBackoffMs = initialBackoffMs
        self.maxBackoffMs = maxBackoffMs
        self.createRunRetriesOnNetworkError = createRunRetriesOnNetworkError
    }
}

/// Coordinates decoupled Run execution, idempotency, `after_seq` reconnection,
/// LRO run-chain following, HITL resume, and post-restart reconciliation.
public final class ResilientRunController: Sendable {
    private let httpClient: SaasAgentHTTPClient
    private let checkpointStore: RunCheckpointStore
    private let networkMonitor: NetworkMonitor
    private let policy: ResiliencePolicy

    public init(
        httpClient: SaasAgentHTTPClient,
        checkpointStore: RunCheckpointStore = InMemoryRunCheckpointStore(),
        networkMonitor: NetworkMonitor = AlwaysOnlineNetworkMonitor(),
        policy: ResiliencePolicy = ResiliencePolicy()
    ) {
        self.httpClient = httpClient
        self.checkpointStore = checkpointStore
        self.networkMonitor = networkMonitor
        self.policy = policy
    }

    public func sendMessageAndStream(
        conversationId: String,
        request: CreateRunRequest,
        localTurnId: String? = nil,
        idempotencyKey: String? = nil
    ) -> AsyncThrowingStream<AguiSseFrame, Error> {
        let turnId = localTurnId ?? UUID().uuidString.lowercased()
        let idemKey = idempotencyKey ?? UUID().uuidString.lowercased()
        return AsyncThrowingStream { continuation in
            let task = Task {
                do {
                    let initial = RunCheckpoint(
                        localTurnId: turnId,
                        conversationId: conversationId,
                        idempotencyKey: idemKey,
                        runId: nil,
                        lastSeq: 0,
                        status: "queued_local"
                    )
                    await checkpointStore.upsert(initial)
                    let info = try await createRunIdempotent(conversationId: conversationId, request: request, idempotencyKey: idemKey)
                    await checkpointStore.upsert(
                        RunCheckpoint(
                            localTurnId: turnId,
                            conversationId: conversationId,
                            idempotencyKey: idemKey,
                            runId: info.id,
                            lastSeq: 0,
                            status: info.status
                        )
                    )
                    try await streamAndPersist(runId: info.id, startAfterSeq: 0, continuation: continuation)
                    continuation.finish()
                } catch {
                    continuation.finish(throwing: error)
                }
            }
            continuation.onTermination = { _ in task.cancel() }
        }
    }

    public func streamRunWithReconnect(runId: String, afterSeq: Int = 0) -> AsyncThrowingStream<AguiSseFrame, Error> {
        AsyncThrowingStream { continuation in
            let task = Task {
                do {
                    try await streamAndPersist(runId: runId, startAfterSeq: afterSeq, continuation: continuation)
                    continuation.finish()
                } catch {
                    continuation.finish(throwing: error)
                }
            }
            continuation.onTermination = { _ in task.cancel() }
        }
    }

    public func followRunChain(runId: String, afterSeq: Int = 0) -> AsyncThrowingStream<AguiSseFrame, Error> {
        AsyncThrowingStream { continuation in
            let task = Task {
                do {
                    var visited = Set<String>()
                    var currentRunId: String? = runId
                    var currentAfter = afterSeq

                    while let rid = currentRunId, !visited.contains(rid) {
                        visited.insert(rid)
                        try await streamAndPersist(runId: rid, startAfterSeq: currentAfter, continuation: continuation)
                        guard let latest: RunInfo = try? await httpClient.getJSON("/v1/runs/\(rid)") else {
                            break
                        }
                        if let nextId = latest.resumedByRunId, !nextId.isEmpty, !visited.contains(nextId) {
                            await checkpointStore.updateProgress(runId: rid, lastSeq: latest.lastEventSeq ?? 0, status: RunStatus.completed.rawValue)
                            if await checkpointStore.getByRunId(nextId) == nil {
                                await checkpointStore.upsert(
                                    RunCheckpoint(
                                        localTurnId: UUID().uuidString.lowercased(),
                                        conversationId: latest.conversationId,
                                        idempotencyKey: "resume-chain-\(nextId)",
                                        runId: nextId,
                                        lastSeq: 0,
                                        status: RunStatus.running.rawValue
                                    )
                                )
                            }
                            currentRunId = nextId
                            currentAfter = 0
                        } else {
                            currentRunId = nil
                        }
                    }
                    continuation.finish()
                } catch {
                    continuation.finish(throwing: error)
                }
            }
            continuation.onTermination = { _ in task.cancel() }
        }
    }

    public func resumeRunAndStream(
        pausedRunId: String,
        request: ResumeRunRequest,
        idempotencyKey: String? = nil
    ) -> AsyncThrowingStream<AguiSseFrame, Error> {
        let idemKey = idempotencyKey ?? UUID().uuidString.lowercased()
        return AsyncThrowingStream { continuation in
            let task = Task {
                do {
                    let resumed: RunInfo = try await httpClient.postJSON(
                        "/v1/runs/\(pausedRunId)/resume",
                        body: request,
                        headers: ["Idempotency-Key": idemKey]
                    )
                    let existing = await checkpointStore.getByRunId(pausedRunId)
                    await checkpointStore.upsert(
                        RunCheckpoint(
                            localTurnId: UUID().uuidString.lowercased(),
                            conversationId: resumed.conversationId,
                            idempotencyKey: idemKey,
                            runId: resumed.id,
                            lastSeq: 0,
                            status: resumed.status
                        )
                    )
                    if let existing {
                        await checkpointStore.updateProgress(runId: pausedRunId, lastSeq: existing.lastSeq, status: RunStatus.completed.rawValue)
                    }
                    try await streamAndPersist(runId: resumed.id, startAfterSeq: 0, continuation: continuation)
                    continuation.finish()
                } catch {
                    continuation.finish(throwing: error)
                }
            }
            continuation.onTermination = { _ in task.cancel() }
        }
    }

    public func reconcilePendingRuns(conversationId: String? = nil) async -> [RunInfo] {
        let pending = await checkpointStore.listPending(conversationId: conversationId)
        var results: [RunInfo] = []
        var seen = Set<String>()

        for cp in pending {
            var currentId = cp.runId
            var currentSeq = cp.lastSeq
            var visited = Set<String>()

            while let rid = currentId, !visited.contains(rid) {
                visited.insert(rid)
                guard let latest: RunInfo = try? await httpClient.getJSON("/v1/runs/\(rid)") else {
                    break
                }
                if let nextId = latest.resumedByRunId, !nextId.isEmpty, !visited.contains(nextId) {
                    await checkpointStore.updateProgress(
                        runId: rid,
                        lastSeq: max(currentSeq, latest.lastEventSeq ?? 0),
                        status: RunStatus.completed.rawValue
                    )
                    if let existingChild = await checkpointStore.getByRunId(nextId) {
                        currentSeq = existingChild.lastSeq
                    } else {
                        await checkpointStore.upsert(
                            RunCheckpoint(
                                localTurnId: UUID().uuidString.lowercased(),
                                conversationId: latest.conversationId,
                                idempotencyKey: "reconcile-child-\(nextId)",
                                runId: nextId,
                                lastSeq: 0,
                                status: RunStatus.running.rawValue
                            )
                        )
                        currentSeq = 0
                    }
                    currentId = nextId
                } else {
                    await checkpointStore.updateProgress(runId: rid, lastSeq: currentSeq, status: latest.status)
                    let norm = RunStatus.normalize(latest.status)
                    if (!norm.isTerminal || (latest.lastEventSeq ?? 0) > currentSeq) && !seen.contains(latest.id) {
                        seen.insert(latest.id)
                        results.append(latest)
                    }
                    currentId = nil
                }
            }
        }
        return results
    }

    public func observeReducedState(
        _ frames: AsyncThrowingStream<AguiSseFrame, Error>,
        initialState: RunUiState = RunUiState()
    ) -> AsyncThrowingStream<RunUiState, Error> {
        AsyncThrowingStream { continuation in
            let task = Task {
                let reducer = AguiEventReducer(initialState: initialState)
                do {
                    for try await frame in frames {
                        continuation.yield(reducer.apply(seq: frame.seq, event: frame.event))
                    }
                    continuation.finish()
                } catch {
                    continuation.finish(throwing: error)
                }
            }
            continuation.onTermination = { _ in task.cancel() }
        }
    }

    private func createRunIdempotent(
        conversationId: String,
        request: CreateRunRequest,
        idempotencyKey: String
    ) async throws -> RunInfo {
        var attempt = 0
        while true {
            do {
                return try await httpClient.postJSON(
                    "/v1/conversations/\(conversationId)/runs",
                    body: request,
                    query: ["stream": "false"],
                    headers: ["Idempotency-Key": idempotencyKey]
                )
            } catch let err as SaasAgentError {
                if !err.isRetryable || attempt >= policy.createRunRetriesOnNetworkError {
                    throw err
                }
                attempt += 1
                try await waitOnlineOrBackoff(attempt: attempt)
            }
        }
    }

    private func streamAndPersist(
        runId: String,
        startAfterSeq: Int,
        continuation: AsyncThrowingStream<AguiSseFrame, Error>.Continuation
    ) async throws {
        var watermark = startAfterSeq
        var attempts = 0
        var sawTerminal = false

        while !sawTerminal {
            try Task.checkCancellation()
            do {
                let stream = httpClient.streamSSE(
                    "/v1/runs/\(runId)/events",
                    method: "GET",
                    query: ["after_seq": String(watermark)],
                    headers: ["Last-Event-ID": String(watermark)]
                )
                for try await frame in stream {
                    attempts = 0
                    if let seq = frame.seq, seq <= watermark && watermark > 0 { continue }
                    if let seq = frame.seq, seq > watermark { watermark = seq }

                    switch frame.event {
                    case .runFinished(_, _, _, let outcome, _, _, _):
                        sawTerminal = true
                        let st: String
                        if outcome?.type == "interrupt" {
                            st = RunStatus.paused.rawValue
                        } else if outcome?.type == "cancelled" {
                            st = RunStatus.cancelled.rawValue
                        } else {
                            st = RunStatus.completed.rawValue
                        }
                        await checkpointStore.updateProgress(runId: runId, lastSeq: watermark, status: st)
                    case .runError:
                        sawTerminal = true
                        await checkpointStore.updateProgress(runId: runId, lastSeq: watermark, status: RunStatus.failed.rawValue)
                    default:
                        await checkpointStore.updateProgress(runId: runId, lastSeq: watermark, status: RunStatus.running.rawValue)
                    }
                    continuation.yield(frame)
                }

                if !sawTerminal {
                    let info: RunInfo = try await httpClient.getJSON("/v1/runs/\(runId)")
                    await checkpointStore.updateProgress(runId: runId, lastSeq: watermark, status: info.status)
                    let norm = RunStatus.normalize(info.status)
                    if norm.isTerminal || norm == .paused {
                        sawTerminal = true
                    } else {
                        attempts += 1
                        if attempts > policy.maxStreamReconnectAttempts {
                            throw SaasAgentError.network("SSE stream ended before terminal state for run \(runId)")
                        }
                        try await waitOnlineOrBackoff(attempt: attempts)
                    }
                }
            } catch let err as SaasAgentError {
                if !err.isRetryable || attempts >= policy.maxStreamReconnectAttempts {
                    throw err
                }
                attempts += 1
                try await waitOnlineOrBackoff(attempt: attempts)
            }
        }
    }

    private func waitOnlineOrBackoff(attempt: Int) async throws {
        if !networkMonitor.isOnline {
            await networkMonitor.waitUntilOnline()
            return
        }
        let expMs = policy.initialBackoffMs << min(attempt - 1, 6)
        let cappedMs = min(expMs, policy.maxBackoffMs)
        let jitter = UInt64.random(in: 0...max(50, cappedMs / 4))
        try await Task.sleep(nanoseconds: (cappedMs + jitter) * 1_000_000)
    }
}
