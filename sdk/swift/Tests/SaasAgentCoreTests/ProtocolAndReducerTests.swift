import XCTest
@testable import SaasAgentCore

final class ProtocolAndReducerTests: XCTestCase {
    func testJsonPatchRFC6902Operations() {
        let base: JSONValue = [
            "user": ["name": "Alice"],
            "items": ["a", "b"],
            "a/b": 1,
        ]
        let patched = JsonPatchApplier.apply(target: base, operations: [
            JsonPatchOperation(op: "replace", path: "/user/name", value: "Bob"),
            JsonPatchOperation(op: "add", path: "/items/-", value: "c"),
            JsonPatchOperation(op: "copy", path: "/user/alias", from: "/user/name"),
            JsonPatchOperation(op: "move", path: "/moved", from: "/a~1b"),
            JsonPatchOperation(op: "remove", path: "/items/0"),
        ])
        XCTAssertEqual(patched["user"]?["name"]?.stringValue, "Bob")
        XCTAssertEqual(patched["user"]?["alias"]?.stringValue, "Bob")
        XCTAssertEqual(patched["moved"]?.intValue, 1)
        XCTAssertEqual(patched["items"]?.arrayValue, [.string("b"), .string("c")])
        XCTAssertEqual(base["user"]?["name"]?.stringValue, "Alice")
    }

    func testAguiParserReducerSeqDedupAndA2ui() throws {
        let reducer = AguiEventReducer()
        reducer.apply(seq: 1, event: try AguiEventParser.parse(jsonString: #"{"type":"RUN_STARTED","threadId":"t1","runId":"r1"}"#))
        reducer.apply(seq: 2, event: .textMessageStart(messageId: "m1", role: "assistant", name: nil, timestamp: nil, subagentRunId: nil))
        reducer.apply(seq: 3, event: .textMessageContent(messageId: "m1", delta: "Hello ", timestamp: nil, subagentRunId: nil))
        // Duplicate seq must be ignored
        reducer.apply(seq: 3, event: .textMessageContent(messageId: "m1", delta: "DUP ", timestamp: nil, subagentRunId: nil))
        reducer.apply(seq: 4, event: .textMessageContent(messageId: "m1", delta: "Swift", timestamp: nil, subagentRunId: nil))
        reducer.apply(seq: 5, event: .stateSnapshot(snapshot: ["count": 1], timestamp: nil, subagentRunId: nil))
        reducer.apply(seq: 6, event: .stateDelta(delta: [JsonPatchOperation(op: "replace", path: "/count", value: 2)], timestamp: nil, subagentRunId: nil))
        reducer.apply(seq: 7, event: .activitySnapshot(
            messageId: "surf-1",
            activityType: "a2ui-surface",
            content: [
                "a2ui_operations": [
                    [
                        "version": "1.0",
                        "createSurface": [
                            "surfaceId": "kpi",
                            "components": [
                                ["id": "root", "component": "Text", "text": ["@path": "/title"]],
                                ["id": "btn", "component": "Button", "action": ["event": ["name": "confirm", "context": ["id": ["@path": "/id"]]]]],
                            ],
                            "dataModel": ["title": "Revenue", "id": "42"],
                        ],
                    ]
                ]
            ],
            replace: true,
            timestamp: nil,
            subagentRunId: nil
        ))
        let state = reducer.apply(seq: 8, event: try AguiEventParser.parse(jsonString: #"{"type":"RUN_FINISHED","threadId":"t1","runId":"r1","outcome":{"type":"interrupt","interrupts":[{"id":"i1","reason":"long_running_tool"}]}}"#))

        XCTAssertEqual(state.lastSeq, 8)
        XCTAssertEqual(state.messages.first?.text, "Hello Swift")
        XCTAssertEqual(state.sharedState["count"]?.intValue, 2)
        XCTAssertEqual(state.phase, .interrupted)
        XCTAssertTrue(state.isAwaitingBackgroundTool)
        XCTAssertFalse(state.isAwaitingHumanApproval)
        XCTAssertEqual(state.parsedA2uiSurfaces.count, 1)
        let surf = state.parsedA2uiSurfaces[0]
        XCTAssertEqual(A2uiSurfaceEngine.evalString(.object(["@path": "/title"]), dataModel: surf.dataModel), "Revenue")
        let action = A2uiSurfaceEngine.resolveAction(surfaceId: surf.surfaceId, actionEl: surf.components["btn"]?["action"], dataModel: surf.dataModel)
        XCTAssertEqual(action?.name, "confirm")
        XCTAssertEqual(action?.context["id"]?.stringValue, "42")
    }

    func testA2uiStripInlineTags() {
        let raw = "Summary:\n<a2ui-json>[{\"createSurface\":{\"surfaceId\":\"s1\",\"components\":[{\"id\":\"root\"}],\"dataModel\":{\"x\":1}}}]</a2ui-json>\n<a2ui-express>partial"
        let res = A2uiSurfaceEngine.extractAndStripFromText(raw)
        XCTAssertEqual(res.cleanText, "Summary:")
        XCTAssertEqual(res.extractedSurfaces.count, 1)
        XCTAssertEqual(res.extractedSurfaces[0].dataModel["x"]?.intValue, 1)
    }

    func testPcmAudioMeter() {
        let silence = Data(repeating: 0, count: 16)
        XCTAssertEqual(PcmAudioMeter.computeRmsNormalized(silence), 0)
        XCTAssertEqual(PcmAudioMeter.computeUiLevel(silence), 0)

        var loud = Data()
        for i in 0..<8 {
            let sample: Int16 = (i % 2 == 0) ? 16000 : -16000
            let le = sample.littleEndian
            withUnsafeBytes(of: le) { loud.append(contentsOf: $0) }
        }
        let rms = PcmAudioMeter.computeRmsNormalized(loud)
        XCTAssertGreaterThan(rms, 0.45)
        XCTAssertLessThan(rms, 0.55)
        XCTAssertGreaterThan(PcmAudioMeter.computeUiLevel(loud), 0.5)
        XCTAssertEqual(PcmAudioMeter.decayUiLevel(0.03), 0)
    }

    func testWebhookVerifierRFC4231AndSaasAgentFormat() {
        // Known SHA-256 test vector: "abc"
        let abcHash = WebhookVerifier.sha256(Array("abc".utf8)).map { String(format: "%02x", $0) }.joined()
        XCTAssertEqual(abcHash, "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")

        let body = Data(#"{"event":"run.completed"}"#.utf8)
        let ts: Int64 = 1_700_000_123
        let mac = WebhookVerifier.hmacSHA256(key: Data("sec".utf8), message: Data("\(ts).".utf8) + body)
            .map { String(format: "%02x", $0) }.joined()
        let header = "t=\(ts),v1=\(mac)"
        XCTAssertTrue(WebhookVerifier.verifySignature(secret: "sec", signatureHeader: header, timestamp: ts, rawBody: body))
        XCTAssertFalse(WebhookVerifier.verifySignature(secret: "bad", signatureHeader: header, timestamp: ts, rawBody: body))
    }
}
