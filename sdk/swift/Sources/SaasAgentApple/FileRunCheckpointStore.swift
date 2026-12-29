import Foundation
import SaasAgentCore

private let terminalCheckpointStatuses: Set<String> = ["completed", "failed", "cancelled"]

/// Crash-safe persistent `RunCheckpointStore` backed by an atomically written JSON file.
/// Works identically across iOS, macOS, and Linux with zero C/SQLite dependencies.
public actor FileRunCheckpointStore: RunCheckpointStore {
    private let fileURL: URL
    private var cache: [String: RunCheckpoint] = [:]
    private var loaded = false

    public init(fileURL: URL) {
        self.fileURL = fileURL
    }

    public static func defaultURL(appFolderName: String = "SaasAgentSDK") -> URL {
        let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
            ?? FileManager.default.temporaryDirectory
        return base
            .appendingPathComponent(appFolderName, isDirectory: true)
            .appendingPathComponent("run_checkpoints.json", isDirectory: false)
    }

    private func ensureLoaded() {
        guard !loaded else { return }
        loaded = true
        guard let data = try? Data(contentsOf: fileURL),
              let decoded = try? JSONDecoder().decode([String: RunCheckpoint].self, from: data) else {
            cache = [:]
            return
        }
        cache = decoded
    }

    private func persist() {
        let dir = fileURL.deletingLastPathComponent()
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        guard let data = try? JSONEncoder().encode(cache) else { return }
        try? data.write(to: fileURL, options: .atomic)
    }

    public func upsert(_ checkpoint: RunCheckpoint) {
        ensureLoaded()
        cache[checkpoint.localTurnId] = checkpoint
        persist()
    }

    public func getByLocalTurnId(_ localTurnId: String) -> RunCheckpoint? {
        ensureLoaded()
        return cache[localTurnId]
    }

    public func getByRunId(_ runId: String) -> RunCheckpoint? {
        ensureLoaded()
        return cache.values.first { $0.runId == runId }
    }

    public func listPending(conversationId: String?) -> [RunCheckpoint] {
        ensureLoaded()
        return cache.values.filter { cp in
            (conversationId == nil || cp.conversationId == conversationId)
                && !terminalCheckpointStatuses.contains(cp.status)
        }
    }

    public func updateProgress(runId: String, lastSeq: Int, status: String) {
        ensureLoaded()
        guard let existing = cache.values.first(where: { $0.runId == runId }) else { return }
        cache[existing.localTurnId] = RunCheckpoint(
            localTurnId: existing.localTurnId,
            conversationId: existing.conversationId,
            idempotencyKey: existing.idempotencyKey,
            runId: existing.runId,
            lastSeq: max(existing.lastSeq, lastSeq),
            status: status,
            updatedAtEpochMs: Int64(Date().timeIntervalSince1970 * 1000)
        )
        persist()
    }

    public func delete(_ localTurnId: String) {
        ensureLoaded()
        cache.removeValue(forKey: localTurnId)
        persist()
    }
}
