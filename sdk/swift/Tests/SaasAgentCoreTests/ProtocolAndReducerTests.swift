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

    func testReducerAppliesAdkToolDisplayNames() {
        let reducer = AguiEventReducer()
        _ = reducer.apply(seq: 1, event: .toolCallStart(toolCallId: "tc_1", toolCallName: "fetch_orders", parentMessageId: nil, timestamp: nil, subagentRunId: nil))
        let s1 = reducer.apply(
            seq: 2,
            event: .custom(
                name: "adk_tool_display_names",
                value: .object(["tool_display_names": .object(["fetch_orders": .string("Fetch Orders"), "list_items": .string("List Items")])]),
                timestamp: nil,
                subagentRunId: nil
            )
        )
        XCTAssertEqual(s1.toolDisplayNames["fetch_orders"], "Fetch Orders")
        XCTAssertEqual(s1.toolCalls[0].displayName, "Fetch Orders")

        let s2 = reducer.apply(seq: 3, event: .toolCallStart(toolCallId: "tc_2", toolCallName: "list_items", parentMessageId: nil, timestamp: nil, subagentRunId: nil))
        XCTAssertEqual(s2.toolCalls[1].displayName, "List Items")
    }

    func testReducerAppliesProviderNativeToolProgressAndResult() {
        let reducer = AguiEventReducer()
        let s1 = reducer.apply(
            seq: 1,
            event: .custom(
                name: "provider_native_tool_progress",
                value: .object([
                    "tool_type": .string("web_search"),
                    "phase": .string("searching"),
                    "item_id": .string("ws_1"),
                    "output_index": .int(0),
                ]),
                timestamp: nil,
                subagentRunId: nil
            )
        )
        XCTAssertEqual(s1.providerNativeTools.count, 1)
        XCTAssertEqual(s1.providerNativeTools[0].callId, "ws_1")
        XCTAssertEqual(s1.providerNativeTools[0].status, "in_progress")
        XCTAssertFalse(s1.providerNativeTools[0].isFinished)

        let sAnn = reducer.apply(
            seq: 2,
            event: .custom(
                name: "provider_native_tool_progress",
                value: .object([
                    "tool_type": .string("annotation"),
                    "phase": .string("added"),
                ]),
                timestamp: nil,
                subagentRunId: nil
            )
        )
        XCTAssertEqual(sAnn.providerNativeTools.count, 1)

        _ = reducer.apply(
            seq: 3,
            event: .custom(
                name: "provider_native_tool_progress",
                value: .object([
                    "tool_type": .string("code_interpreter"),
                    "phase": .string("code_delta"),
                    "item_id": .string("ci_1"),
                    "delta": .string("print("),
                ]),
                timestamp: nil,
                subagentRunId: nil
            )
        )
        let sCode = reducer.apply(
            seq: 4,
            event: .custom(
                name: "provider_native_tool_progress",
                value: .object([
                    "tool_type": .string("code_interpreter"),
                    "phase": .string("code_delta"),
                    "item_id": .string("ci_1"),
                    "delta": .string("42)"),
                ]),
                timestamp: nil,
                subagentRunId: nil
            )
        )
        XCTAssertEqual(sCode.providerNativeTools.first(where: { $0.callId == "ci_1" })?.code, "print(42)")

        let sDone = reducer.apply(
            seq: 5,
            event: .custom(
                name: "provider_native_tool_progress",
                value: .object([
                    "tool_type": .string("web_search"),
                    "phase": .string("done"),
                    "item": .object([
                        "id": .string("ws_1"),
                        "status": .string("completed"),
                        "action": .object([
                            "query": .string("adk python"),
                            "sources": .array([.object(["url": .string("https://example.com"), "title": .string("Ex")])]),
                        ]),
                    ]),
                ]),
                timestamp: nil,
                subagentRunId: nil
            )
        )
        let ws = sDone.providerNativeTools.first(where: { $0.callId == "ws_1" })
        XCTAssertEqual(ws?.query, "adk python")
        XCTAssertEqual(ws?.sources.count, 1)
        XCTAssertEqual(ws?.isFinished, true)

        let sRes = reducer.apply(
            seq: 6,
            event: .custom(
                name: "provider_native_tool_result",
                value: .object([
                    "tool_type": .string("web_search"),
                    "call_id": .string("ws_1"),
                    "status": .string("completed"),
                    "action": .object([
                        "query": .string("adk python"),
                        "sources": .array([.object(["url": .string("https://example.com"), "title": .string("Ex")])]),
                    ]),
                ]),
                timestamp: nil,
                subagentRunId: nil
            )
        )
        XCTAssertEqual(sRes.providerNativeTools.first(where: { $0.callId == "ws_1" })?.sources.count, 1)
        XCTAssertNotNil(sRes.providerNativeTools.first(where: { $0.callId == "ws_1" })?.result)

        let hydrated = AguiEventReducer(initialState: sRes)
        XCTAssertEqual(hydrated.snapshot().providerNativeTools.count, 2)
    }

    func testReducerReplaysBackendGoldenNativeToolsTape() throws {
        var dir = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
        var tapeURL: URL?
        for _ in 0..<8 {
            let cand = dir.appendingPathComponent("tests/fixtures/agui_golden_streams/openai_responses_native_tools.jsonl")
            if FileManager.default.fileExists(atPath: cand.path) {
                tapeURL = cand
                break
            }
            dir = dir.deletingLastPathComponent()
        }
        let resolvedURL = try XCTUnwrap(tapeURL, "Golden event tape fixture not found")
        let content = try String(contentsOf: resolvedURL, encoding: .utf8)
        let reducer = AguiEventReducer()

        for line in content.split(separator: "\n") {
            let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
            if trimmed.isEmpty { continue }
            let rawObj = try JSONSerialization.jsonObject(with: Data(trimmed.utf8)) as? [String: Any]
            let seq = (rawObj?["seq"] as? NSNumber)?.intValue
            let evDict = try XCTUnwrap(rawObj?["event"] as? [String: Any])
            let evData = try JSONSerialization.data(withJSONObject: evDict)
            let event = AguiEventParser.parse(data: evData)
            if case .unknown = event {
                XCTFail("Unexpected unknown event: \(trimmed)")
            }
            _ = reducer.apply(seq: seq, event: event)
        }

        let state = reducer.snapshot()
        XCTAssertEqual(state.phase, .completed)
        XCTAssertEqual(state.messages.count, 1)
        XCTAssertEqual(state.messages[0].text, "Here are the results.")
        XCTAssertTrue(state.messages[0].isComplete)

        XCTAssertEqual(state.providerNativeTools.count, 2)
        let ws = try XCTUnwrap(state.providerNativeTools.first(where: { $0.callId == "ws_e2e_1" }))
        XCTAssertEqual(ws.toolType, "web_search")
        XCTAssertEqual(ws.query, "ADK streaming events")
        XCTAssertEqual(ws.sources.count, 1)
        XCTAssertNotNil(ws.result)
        XCTAssertTrue(ws.isFinished)

        let ci = try XCTUnwrap(state.providerNativeTools.first(where: { $0.callId == "ci_e2e_1" }))
        XCTAssertEqual(ci.toolType, "code_interpreter")
        XCTAssertEqual(ci.code, "x = 1\nprint(x + 1)")
        XCTAssertNotNil(ci.result)
        XCTAssertTrue(ci.isFinished)

        XCTAssertFalse(state.progressActivities.isEmpty)
        XCTAssertEqual(state.toolDisplayNames["fetch_orders"], "Fetch Orders")
    }
}
