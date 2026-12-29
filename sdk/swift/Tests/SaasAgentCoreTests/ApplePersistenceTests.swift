import Foundation
import XCTest
@testable import SaasAgentApple
@testable import SaasAgentCore

final class ApplePersistenceTests: XCTestCase {
    func testFileRunCheckpointStorePersistsAcrossInstances() async throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("saas-cp-\(UUID().uuidString)", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let fileURL = dir.appendingPathComponent("checkpoints.json")

        let store1 = FileRunCheckpointStore(fileURL: fileURL)
        await store1.upsert(RunCheckpoint(
            localTurnId: "turn-1",
            conversationId: "conv-1",
            idempotencyKey: "idem-1",
            runId: "run-1",
            lastSeq: 5,
            status: "running"
        ))

        let store2 = FileRunCheckpointStore(fileURL: fileURL)
        let pending = await store2.listPending(conversationId: "conv-1")
        XCTAssertEqual(pending.count, 1)
        XCTAssertEqual(pending[0].runId, "run-1")
        XCTAssertEqual(pending[0].lastSeq, 5)

        await store2.updateProgress(runId: "run-1", lastSeq: 9, status: "completed")
        let store3 = FileRunCheckpointStore(fileURL: fileURL)
        let pendingAfter = await store3.listPending(conversationId: "conv-1")
        XCTAssertTrue(pendingAfter.isEmpty)
        let fetched = await store3.getByRunId("run-1")
        XCTAssertEqual(fetched?.lastSeq, 9)
        XCTAssertEqual(fetched?.status, "completed")
    }

    func testSaasAgentAppleFactoryAndAttachmentValidation() async throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("saas-apple-\(UUID().uuidString)", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: dir) }

        let apple = SaasAgentApple.create(
            baseUrl: "https://agent.example.com",
            checkpointFileURL: dir.appendingPathComponent("cp.json")
        )
        defer { apple.close() }

        XCTAssertEqual(apple.attachments.inferMimeType(for: URL(fileURLWithPath: "/tmp/photo.png")), "image/png")
        XCTAssertEqual(apple.client.resolveMediaURL("/v1/media/artifacts/t"), "https://agent.example.com/v1/media/artifacts/t")

        await apple.tokenStore.saveSession(TokenSession(accessToken: "jwt-1", refreshToken: "rt-1"))
        let loaded = await apple.tokenStore.getSession()
        XCTAssertEqual(loaded?.accessToken, "jwt-1")

        let session = apple.openLiveVoiceSession(conversationId: "conv-1")
        XCTAssertEqual(session.state.phase, .idle)
    }
}
