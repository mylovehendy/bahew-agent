import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif
import XCTest
@testable import SaasAgentCore

private final class FakeAudioEngine: LiveAudioEngine, @unchecked Sendable {
    let lock = NSLock()
    var started: [(String, Bool)] = []
    var played: [(Data, Int)] = []
    var flushed = 0
    var stopped = 0
    var muted = false
    var route: LiveAudioRoute = .speaker

    func startCapture(liveId: String, useBinaryTransport: Bool) async throws {
        lock.sync { started.append((liveId, useBinaryTransport)) }
    }
    func enqueuePlayback(pcm16Bytes: Data, sampleRateHz: Int) {
        lock.sync { played.append((pcm16Bytes, sampleRateHz)) }
    }
    func flushPlayback() { lock.sync { flushed += 1 } }
    func stopCapture() { lock.sync { stopped += 1 } }
    func bargeIn() { lock.sync { flushed += 1 } }
    func setMuted(_ muted: Bool) { lock.sync { self.muted = muted } }
    func setAudioRoute(_ route: LiveAudioRoute) { lock.sync { self.route = route } }
    func close() {}
}

private final class FakeWebSocketConnection: WebSocketConnection, @unchecked Sendable {
    private let lock = NSLock()
    var sent: [WebSocketPayload] = []
    private var incoming: [WebSocketPayload] = []
    private var waiter: CheckedContinuation<WebSocketPayload?, Error>?
    private var closed = false

    func send(_ payload: WebSocketPayload) async throws {
        lock.sync { sent.append(payload) }
    }

    func push(_ payload: WebSocketPayload) {
        let w = lock.sync { () -> CheckedContinuation<WebSocketPayload?, Error>? in
            if let existing = waiter {
                waiter = nil
                return existing
            }
            incoming.append(payload)
            return nil
        }
        w?.resume(returning: payload)
    }

    func receive() async throws -> WebSocketPayload? {
        try await withCheckedThrowingContinuation { cont in
            let next: WebSocketPayload?? = lock.sync {
                if !incoming.isEmpty { return .some(incoming.removeFirst()) }
                if closed { return .some(nil) }
                waiter = cont
                return nil
            }
            if let resolved = next {
                cont.resume(returning: resolved)
            }
        }
    }

    func close() async {
        let w = lock.sync { () -> CheckedContinuation<WebSocketPayload?, Error>? in
            closed = true
            let copy = waiter
            waiter = nil
            return copy
        }
        w?.resume(returning: nil)
    }
}

private final class FakeConnector: WebSocketConnector, @unchecked Sendable {
    let conn: FakeWebSocketConnection
    var lastProtocols: [String] = []

    init(conn: FakeWebSocketConnection) { self.conn = conn }

    func connect(url: URL, protocols: [String]) async throws -> WebSocketConnection {
        lastProtocols = protocols
        return conn
    }
}

private final class TicketTransport: HTTPTransport, @unchecked Sendable {
    func send(_ request: URLRequest) async throws -> HTTPResponse {
        HTTPResponse(statusCode: 200, body: Data(#"{"ticket":"wst_swift_123","expires_in":60}"#.utf8))
    }
    func stream(_ request: URLRequest) async throws -> HTTPStreamResponse {
        HTTPStreamResponse(statusCode: 404, bodyChunks: AsyncThrowingStream { $0.finish() })
    }
}

final class LiveVoiceSessionTests: XCTestCase {
    func testBinaryAudioFrameRoundtripAndExactHeader() throws {
        let pcm = Data([1, 2, 3, 4, 5, 6])
        let encoded = try LiveAudioBinaryFrame.encode(
            kind: LiveAudioBinaryFrame.kindClientAudio,
            sampleRateHz: 16_000,
            liveId: "live-abc",
            pcmBytes: pcm
        )
        XCTAssertEqual(Array(encoded.prefix(8)), [1, 1, 0, 0, 0x3E, 0x80, 0, 8])
        let decoded = try LiveAudioBinaryFrame.decode(encoded)
        XCTAssertEqual(decoded.kind, LiveAudioBinaryFrame.kindClientAudio)
        XCTAssertEqual(decoded.sampleRateHz, 16_000)
        XCTAssertEqual(decoded.liveId, "live-abc")
        XCTAssertEqual(decoded.pcmBytes, pcm)
    }

    func testLiveVoiceControllerLifecycleAndCaptions() async throws {
        let fakeConn = FakeWebSocketConnection()
        let connector = FakeConnector(conn: fakeConn)
        let audio = FakeAudioEngine()

        let client = SaasAgentClient(config: SaasAgentConfig(
            baseUrl: "http://test.local",
            token: "jwt",
            transport: TicketTransport(),
            wsConnector: connector
        ))
        let ws = client.openWebSocket(conversationId: "conv-1")
        let ctrl = LiveVoiceSessionController(wsClient: ws, audioEngine: audio, preferBinaryAudio: true)

        try await ctrl.start(resumptionHandle: "h-init")
        XCTAssertEqual(connector.lastProtocols, ["ticket.wst_swift_123"])

        fakeConn.push(.text(#"{"type":"live_started","live_id":"live-1","run_id":"r-1","conversation_id":"conv-1","live_architecture":"cascade","audio_transport":"binary"}"#))
        let agentFrame = try LiveAudioBinaryFrame.encode(kind: LiveAudioBinaryFrame.kindAgentAudio, sampleRateHz: 24_000, liveId: "live-1", pcmBytes: Data([0, 1, 2, 3]))
        fakeConn.push(.binary(agentFrame))
        fakeConn.push(.text(#"{"type":"live_agui_event","live_id":"live-1","run_id":"r-1","seq":2,"ephemeral":true,"event":{"type":"CUSTOM","name":"adk_live_output_transcription","value":{"text":"Hel","is_final":false,"update_mode":"append"}}}"#))
        fakeConn.push(.text(#"{"type":"live_agui_event","live_id":"live-1","run_id":"r-1","seq":3,"ephemeral":false,"event":{"type":"CUSTOM","name":"adk_live_output_transcription","value":{"text":"Hello!","is_final":true,"update_mode":"replace"}}}"#))
        fakeConn.push(.text(#"{"type":"live_agui_event","live_id":"live-1","run_id":"r-1","seq":4,"event":{"type":"CUSTOM","name":"adk_live_session_resumption","value":{"new_handle":"h-next"}}}"#))
        fakeConn.push(.text(#"{"type":"live_agui_event","live_id":"live-1","run_id":"r-1","seq":5,"event":{"type":"CUSTOM","name":"adk_live_interrupted"}}"#))

        try await Task.sleep(nanoseconds: 100_000_000)

        XCTAssertEqual(audio.started.first?.0, "live-1")
        XCTAssertEqual(audio.started.first?.1, true)
        XCTAssertEqual(audio.played.count, 1)
        XCTAssertEqual(audio.flushed, 1)
        XCTAssertEqual(ctrl.state.phase, .listening)
        XCTAssertEqual(ctrl.state.resumptionHandle, "h-next")
        XCTAssertEqual(ctrl.state.captions.count, 1)
        XCTAssertEqual(ctrl.state.captions[0].text, "Hello!")
        XCTAssertTrue(ctrl.state.captions[0].isFinal)
        XCTAssertTrue(ctrl.toggleMute())
        ctrl.setAudioRoute(.bluetooth)
        XCTAssertEqual(ctrl.state.activeAudioRoute, .bluetooth)

        fakeConn.push(.text(#"{"type":"live_agui_event","live_id":"live-1","run_id":"r-1","seq":6,"ephemeral":false,"event":{"type":"CUSTOM","name":"adk_live_turn_complete","value":{"turn_complete":true,"turn_complete_reason":"RESPONSE_REJECTED"}}}"#))
        fakeConn.push(.text(#"{"type":"live_agui_event","live_id":"live-1","run_id":"r-1","seq":7,"ephemeral":true,"event":{"type":"CUSTOM","name":"adk_live_usage","value":{"prompt_tokens":90,"output_tokens":30,"total_tokens":120}}}"#))
        fakeConn.push(.text(#"{"type":"live_agui_event","live_id":"live-1","run_id":"r-1","seq":8,"ephemeral":true,"event":{"type":"CUSTOM","name":"adk_live_video","value":{"mime_type":"video/mp4","data_base64":"AAAA"}}}"#))
        try await Task.sleep(nanoseconds: 100_000_000)
        XCTAssertEqual(ctrl.state.lastTurnCompleteReason, "RESPONSE_REJECTED")
        XCTAssertEqual(ctrl.state.lastUsage?["total_tokens"]?.doubleValue, 120)
        XCTAssertEqual(ctrl.state.lastVideoFrame?["mime_type"]?.stringValue, "video/mp4")

        await ctrl.close()
    }
}
