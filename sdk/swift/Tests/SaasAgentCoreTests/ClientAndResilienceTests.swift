import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif
import XCTest
@testable import SaasAgentCore

private final class MockHTTPTransport: HTTPTransport, @unchecked Sendable {
    let sendHandler: @Sendable (URLRequest) async throws -> HTTPResponse
    let streamHandler: @Sendable (URLRequest) async throws -> HTTPStreamResponse

    init(
        sendHandler: @escaping @Sendable (URLRequest) async throws -> HTTPResponse,
        streamHandler: (@Sendable (URLRequest) async throws -> HTTPStreamResponse)? = nil
    ) {
        self.sendHandler = sendHandler
        self.streamHandler = streamHandler ?? { _ in
            HTTPStreamResponse(statusCode: 404, bodyChunks: AsyncThrowingStream { $0.finish() })
        }
    }

    func send(_ request: URLRequest) async throws -> HTTPResponse {
        try await sendHandler(request)
    }

    func stream(_ request: URLRequest) async throws -> HTTPStreamResponse {
        try await streamHandler(request)
    }
}

private actor Counter {
    var value = 0
    func inc() -> Int { value += 1; return value }
    func get() -> Int { value }
}

final class ClientAndResilienceTests: XCTestCase {
    func testSingleFlight401RefreshAndRetry() async throws {
        let refreshCalls = Counter()
        let transport = MockHTTPTransport { req in
            let path = req.url?.path ?? ""
            if path == "/v1/auth/refresh" {
                _ = await refreshCalls.inc()
                try await Task.sleep(nanoseconds: 50_000_000)
                return HTTPResponse(
                    statusCode: 200,
                    body: Data(#"{"access_token":"tok_new","refresh_token":"rt_new","expires_in":3600}"#.utf8)
                )
            }
            if req.value(forHTTPHeaderField: "Authorization") == "Bearer tok_new" {
                if path == "/v1/users/me/credits" {
                    return HTTPResponse(statusCode: 200, body: Data(#"{"wallet_id":"w1","app_id":"a1","user_id":"u1","balance_credits":100,"enforce_balance":true,"updated_at":"2026-01-01T00:00:00Z"}"#.utf8))
                }
                return HTTPResponse(statusCode: 200, body: Data(#"{"id":"a1","slug":"app","name":"App","status":"active","rpm_limit":60,"tpm_limit":10000,"max_concurrent_runs":5,"current_user_id":"u1","auth_type":"jwt","is_app_client":false}"#.utf8))
            }
            return HTTPResponse(statusCode: 401, body: Data(#"{"error":{"code":"UNAUTHENTICATED","message":"Expired"}}"#.utf8))
        }

        let store = InMemoryTokenStore(initial: TokenSession(accessToken: "tok_old", refreshToken: "rt_old"))
        let client = SaasAgentClient(config: SaasAgentConfig(baseUrl: "http://test.local", tokenStore: store, transport: transport))

        async let appRes = client.apps.getMyApp()
        async let creditsRes = client.users.getMyCredits()
        async let appRes2 = client.apps.getMyApp()
        let (a1, c1, a2) = try await (appRes, creditsRes, appRes2)

        XCTAssertEqual(a1.id, "a1")
        XCTAssertEqual(a2.id, "a1")
        XCTAssertEqual(c1.balanceCredits, 100)
        let count = await refreshCalls.get()
        XCTAssertEqual(count, 1)
        let saved = await store.getSession()
        XCTAssertEqual(saved?.accessToken, "tok_new")
        XCTAssertEqual(saved?.refreshToken, "rt_new")
    }

    func testResilientStreamReconnectAndFollowChain() async throws {
        let streamCalls = Counter()
        let transport = MockHTTPTransport(
            sendHandler: { req in
                let path = req.url?.path ?? ""
                if path == "/v1/conversations/conv-1/runs" && req.httpMethod == "POST" {
                    return HTTPResponse(statusCode: 202, body: Data(#"{"id":"run-1","conversation_id":"conv-1","status":"queued"}"#.utf8))
                }
                if path == "/v1/runs/run-1" {
                    let sc = await streamCalls.get()
                    if sc == 1 {
                        return HTTPResponse(statusCode: 200, body: Data(#"{"id":"run-1","conversation_id":"conv-1","status":"running","last_event_seq":2}"#.utf8))
                    }
                    return HTTPResponse(statusCode: 200, body: Data(#"{"id":"run-1","conversation_id":"conv-1","status":"paused","last_event_seq":4,"resumed_by_run_id":"run-2"}"#.utf8))
                }
                if path == "/v1/runs/run-2" {
                    return HTTPResponse(statusCode: 200, body: Data(#"{"id":"run-2","conversation_id":"conv-1","status":"completed","last_event_seq":3}"#.utf8))
                }
                return HTTPResponse(statusCode: 404, body: Data(#"{"error":{"code":"NOT_FOUND","message":"missing"}}"#.utf8))
            },
            streamHandler: { req in
                let path = req.url?.path ?? ""
                let comps = URLComponents(url: req.url!, resolvingAgainstBaseURL: false)
                let after = comps?.queryItems?.first(where: { $0.name == "after_seq" })?.value ?? "0"
                _ = await streamCalls.inc()

                let sse: String
                if path == "/v1/runs/run-1/events" && after == "0" {
                    sse = "id: 1\ndata: {\"type\":\"RUN_STARTED\",\"threadId\":\"conv-1\",\"runId\":\"run-1\"}\n\nid: 2\ndata: {\"type\":\"TEXT_MESSAGE_CONTENT\",\"messageId\":\"m1\",\"delta\":\"Part1 \"}\n\n"
                } else if path == "/v1/runs/run-1/events" {
                    sse = "id: 3\ndata: {\"type\":\"TEXT_MESSAGE_CONTENT\",\"messageId\":\"m1\",\"delta\":\"Part2\"}\n\nid: 4\ndata: {\"type\":\"RUN_FINISHED\",\"threadId\":\"conv-1\",\"runId\":\"run-1\",\"outcome\":{\"type\":\"interrupt\",\"interrupts\":[{\"id\":\"int1\",\"reason\":\"long_running_tool\"}]}}\n\n"
                } else {
                    sse = "id: 1\ndata: {\"type\":\"RUN_STARTED\",\"threadId\":\"conv-1\",\"runId\":\"run-2\"}\n\nid: 2\ndata: {\"type\":\"TEXT_MESSAGE_CONTENT\",\"messageId\":\"m2\",\"delta\":\"Done\"}\n\nid: 3\ndata: {\"type\":\"RUN_FINISHED\",\"threadId\":\"conv-1\",\"runId\":\"run-2\"}\n\n"
                }
                return HTTPStreamResponse(statusCode: 200, bodyChunks: AsyncThrowingStream { cont in
                    cont.yield(Data(sse.utf8))
                    cont.finish()
                })
            }
        )

        let client = SaasAgentClient(config: SaasAgentConfig(
            baseUrl: "http://test.local",
            token: "tok",
            resiliencePolicy: ResiliencePolicy(initialBackoffMs: 10, maxBackoffMs: 50),
            transport: transport
        ))
        let stream = client.runs.sendMessageAndStream(conversationId: "conv-1", message: "hi", fileIds: ["f1"])
        var frames: [AguiSseFrame] = []
        for try await f in stream {
            frames.append(f)
        }
        XCTAssertEqual(frames.count, 4)
        XCTAssertEqual(client.resolveMediaURL("/v1/media/artifacts/x"), "http://test.local/v1/media/artifacts/x")

        let chain = client.runs.followRunChain("run-1", afterSeq: 2)
        var lastState = RunUiState()
        for try await st in client.runs.observeUiState(chain) {
            lastState = st
        }
        XCTAssertEqual(lastState.phase, .completed)
    }

    func testSyncedDefaultsAndEndUserEndpoints() async throws {
        // Verify fixed backend-aligned defaults
        let vidReq = GenerateVideoRequest(prompt: "pan")
        XCTAssertEqual(vidReq.resolution, "768P")
        XCTAssertEqual(vidReq.aspectRatio, "16:9")

        let trigReq = TriggerAgentRequest(message: "ping")
        XCTAssertEqual(trigReq.eventType, "event")
        XCTAssertTrue(trigReq.autoResumeOnCrash)

        let credReq = UpsertUserCredentialRequest(authType: "oauth2", accessToken: "at", expiresAt: 1_900_000_000)
        XCTAssertEqual(credReq.expiresAt, 1_900_000_000)

        let transport = MockHTTPTransport(
            sendHandler: { req in
                let method = req.httpMethod ?? "GET"
                let urlStr = req.url?.absoluteString ?? ""
                let rawPath = req.url?.path ?? ""
                switch (method, rawPath) {
                case ("POST", "/v1/users/me/token"):
                    return HTTPResponse(statusCode: 200, body: Data(#"{"access_token":"jwt-fresh","refresh_token":"rt-fresh","token_type":"bearer","expires_in":1800,"user_id":"u1","app_id":"a1","scopes":["runs:write"]}"#.utf8))
                case ("GET", "/v1/users/me/usage/records"):
                    return HTTPResponse(statusCode: 200, body: Data(#"[{"id":"ur1","run_id":"r1","conversation_id":"c1","agent_id":"ag1","model_provider":"openai","model_name":"gpt-4o","prompt_tokens":10,"completion_tokens":20,"total_tokens":30,"cost_usd_micros":123,"created_at":"2026-12-26T00:00:00Z"}]"#.utf8))
                case ("GET", "/v1/models"):
                    return HTTPResponse(statusCode: 200, body: Data(#"{"default_provider":"gemini","default_model":"gemini-2.5-flash","providers":[{"provider":"gemini","display_name":"Google Gemini","models":["gemini-2.5-flash"],"platform_configured":true,"byok_configured":false,"byok_allowed_models":[],"supports_byok":true,"supports_live_bidi":true}]}"#.utf8))
                case ("POST", "/v1/conversations/c1/rotate-session"):
                    return HTTPResponse(statusCode: 200, body: Data(#"{"id":"c1","app_id":"a1","user_id":"u1","agent_id":"ag1","title":"Rotated","status":"active","active_adk_session_id":"s2","session_generation":2,"metadata":{},"created_at":"2026-12-26T00:00:00Z","updated_at":"2026-12-26T00:00:01Z"}"#.utf8))
                case ("GET", "/v1/conversations/c1/adk-sessions"):
                    return HTTPResponse(statusCode: 200, body: Data(#"[{"id":"b1","app_id":"a1","user_id":"u1","conversation_id":"c1","agent_id":"ag1","adk_app_name":"app_a","adk_user_id":"app_u","adk_session_id":"s2","generation":2,"status":"active","created_at":"2026-12-26T00:00:01Z"}]"#.utf8))
                case ("POST", "/v1/conversations/c1/artifacts"):
                    return HTTPResponse(statusCode: 201, body: Data(#"{"filename":"user:report.png","version":1,"mime_type":"image/png","canonical_uri":"artifact://user:report.png#1","custom_metadata":{}}"#.utf8))
                case ("GET", "/v1/conversations/c1/artifacts"):
                    return HTTPResponse(statusCode: 200, body: Data(#"["user:report.png"]"#.utf8))
                case ("GET", "/v1/conversations/c1/artifacts/user:report.png/versions"):
                    XCTAssertTrue(urlStr.contains("user%3Areport.png/versions"))
                    return HTTPResponse(statusCode: 200, body: Data(#"[{"filename":"user:report.png","version":1,"mime_type":"image/png","canonical_uri":"artifact://user:report.png#1","custom_metadata":{}}]"#.utf8))
                case ("GET", "/v1/conversations/c1/artifacts/charts/q1 2026.png"):
                    XCTAssertTrue(urlStr.contains("charts/q1%202026.png"))
                    return HTTPResponse(statusCode: 200, body: Data(#"{"filename":"charts/q1 2026.png","version":1,"mime_type":"image/png","content_text":null,"content_base64":"AAEC","canonical_uri":"artifact://charts/q1 2026.png#1","custom_metadata":{}}"#.utf8))
                case ("DELETE", "/v1/conversations/c1/artifacts/user:report.png"):
                    return HTTPResponse(statusCode: 204, body: Data())
                case ("GET", "/v1/knowledge-bases"):
                    return HTTPResponse(statusCode: 200, body: Data(#"[{"id":"kb1","app_id":"a1","name":"Docs","chunk_size":800,"chunk_overlap":120,"embedding_dim":64,"is_active":true,"created_at":"2026-12-26T00:00:00Z","updated_at":"2026-12-26T00:00:00Z"}]"#.utf8))
                case ("GET", "/v1/knowledge-bases/kb1"):
                    return HTTPResponse(statusCode: 200, body: Data(#"{"id":"kb1","app_id":"a1","name":"Docs","chunk_size":800,"chunk_overlap":120,"embedding_dim":64,"is_active":true,"created_at":"2026-12-26T00:00:00Z","updated_at":"2026-12-26T00:00:00Z"}"#.utf8))
                case ("GET", "/v1/knowledge-bases/kb1/documents"):
                    return HTTPResponse(statusCode: 200, body: Data(#"[{"id":"d1","app_id":"a1","knowledge_base_id":"kb1","title":"Guide","source_type":"text","visibility":"app","content_hash":"h1","status":"indexed","chunk_count":3,"metadata":{},"created_at":"2026-12-26T00:00:00Z","updated_at":"2026-12-26T00:00:00Z"}]"#.utf8))
                case ("GET", "/v1/knowledge-bases/kb1/documents/d1"):
                    return HTTPResponse(statusCode: 200, body: Data(#"{"id":"d1","app_id":"a1","knowledge_base_id":"kb1","title":"Guide","source_type":"text","visibility":"app","content_hash":"h1","status":"indexed","chunk_count":3,"metadata":{},"created_at":"2026-12-26T00:00:00Z","updated_at":"2026-12-26T00:00:00Z"}"#.utf8))
                case ("GET", "/v1/sandboxes"):
                    return HTTPResponse(statusCode: 200, body: Data(#"[{"id":"sbx1","app_id":"a1","user_id":"u1","adk_session_id":"s1","scope":"session","env_key":"default","backend_type":"e2b","working_dir":"/workspace","status":"active","ttl_seconds":600,"expires_at":"2026-12-26T01:00:00Z","last_active_at":"2026-12-26T00:00:00Z","resource_limits":{},"policy_snapshot":{},"recovery_count":0,"created_at":"2026-12-26T00:00:00Z","updated_at":"2026-12-26T00:00:00Z"}]"#.utf8))
                case ("GET", "/v1/sandboxes/sbx1"):
                    return HTTPResponse(statusCode: 200, body: Data(#"{"id":"sbx1","app_id":"a1","user_id":"u1","adk_session_id":"s1","scope":"session","env_key":"default","backend_type":"e2b","working_dir":"/workspace","status":"active","ttl_seconds":600,"expires_at":"2026-12-26T01:00:00Z","last_active_at":"2026-12-26T00:00:00Z","resource_limits":{},"policy_snapshot":{},"recovery_count":0,"created_at":"2026-12-26T00:00:00Z","updated_at":"2026-12-26T00:00:00Z"}"#.utf8))
                case ("POST", "/v1/sandboxes/sbx1/renew"):
                    return HTTPResponse(statusCode: 200, body: Data(#"{"id":"sbx1","app_id":"a1","user_id":"u1","adk_session_id":"s1","scope":"session","env_key":"default","backend_type":"e2b","working_dir":"/workspace","status":"active","ttl_seconds":900,"expires_at":"2026-12-26T01:15:00Z","last_active_at":"2026-12-26T00:00:00Z","resource_limits":{},"policy_snapshot":{},"recovery_count":0,"created_at":"2026-12-26T00:00:00Z","updated_at":"2026-12-26T00:00:00Z"}"#.utf8))
                case ("DELETE", "/v1/sandboxes/sbx1"):
                    return HTTPResponse(statusCode: 204, body: Data())
                case ("GET", "/v1/sandboxes/sbx1/audit-logs"):
                    return HTTPResponse(statusCode: 200, body: Data(#"[{"id":"al1","app_id":"a1","action":"sandbox.exec","resource_type":"sandbox","resource_id":"sbx1","details":{},"created_at":"2026-12-26T00:00:00Z"}]"#.utf8))
                case ("PUT", "/v1/user-credentials/gdrive/auth"), ("PUT", "/v1/user-credentials/gdrive%2Fauth"):
                    XCTAssertTrue(urlStr.contains("gdrive%2Fauth"))
                    return HTTPResponse(statusCode: 200, body: Data(#"{"credential_key":"gdrive/auth","auth_type":"oauth2","has_refresh_token":false,"expires_at":1900000000,"created_at":"2026-12-26T00:00:00Z","updated_at":"2026-12-26T00:00:00Z"}"#.utf8))
                case ("POST", "/v1/runs/run-p/resume"):
                    let bodyStr = req.httpBody.map { String(decoding: $0, as: UTF8.self) } ?? ""
                    XCTAssertTrue(bodyStr.contains("\"status\":\"completed\""))
                    return HTTPResponse(statusCode: 200, body: Data(#"{"id":"run-c","conversation_id":"c1","status":"queued"}"#.utf8))
                default:
                    return HTTPResponse(statusCode: 404, body: Data(#"{"error":{"code":"NOT_FOUND","message":"\#(method) \#(rawPath)"}}"#.utf8))
                }
            },
            streamHandler: { _ in
                let sse = "id: 1\ndata: {\"type\":\"RUN_FINISHED\",\"threadId\":\"c1\",\"runId\":\"run-c\"}\n\n"
                return HTTPStreamResponse(statusCode: 200, bodyChunks: AsyncThrowingStream { cont in
                    cont.yield(Data(sse.utf8))
                    cont.finish()
                })
            }
        )

        let client = SaasAgentClient(config: SaasAgentConfig(baseUrl: "http://test.local", token: "tok", transport: transport))

        let tok = try await client.users.issueMyToken(expiresInMinutes: 30)
        XCTAssertEqual(tok.accessToken, "jwt-fresh")
        let recs = try await client.users.listMyUsageRecords(limit: 15)
        XCTAssertEqual(recs.first?.totalTokens, 30)
        let models = try await client.apps.listModels()
        XCTAssertEqual(models.defaultProvider, "gemini")

        let rotated = try await client.conversations.rotateSession("c1")
        XCTAssertEqual(rotated.sessionGeneration, 2)
        let sessions = try await client.conversations.listAdkSessions("c1")
        XCTAssertEqual(sessions.first?.adkSessionId, "s2")
        let saved = try await client.conversations.saveArtifact("c1", request: SaveArtifactRequest(filename: "user:report.png", mimeType: "image/png", contentBase64: "AAEC", scope: "user"))
        XCTAssertEqual(saved.version, 1)
        let keys = try await client.conversations.listArtifacts("c1")
        XCTAssertEqual(keys, ["user:report.png"])
        let vers = try await client.conversations.listArtifactVersions("c1", filename: "user:report.png")
        XCTAssertEqual(vers.count, 1)
        let detail = try await client.conversations.getArtifact("c1", filename: "charts/q1 2026.png", version: 1)
        XCTAssertEqual(detail.contentBase64, "AAEC")
        try await client.conversations.deleteArtifact("c1", filename: "user:report.png")

        let kbs = try await client.knowledge.list(limit: 10, offset: 0)
        XCTAssertEqual(kbs.first?.name, "Docs")
        let kb = try await client.knowledge.get("kb1")
        XCTAssertEqual(kb.id, "kb1")
        let docs = try await client.knowledge.listDocuments(kbId: "kb1", limit: 10, offset: 0)
        XCTAssertEqual(docs.first?.title, "Guide")
        let doc = try await client.knowledge.getDocument(kbId: "kb1", documentId: "d1")
        XCTAssertEqual(doc.id, "d1")

        let sbxList = try await client.sandboxes.list(limit: 10, offset: 0)
        XCTAssertEqual(sbxList.first?.id, "sbx1")
        let sbx = try await client.sandboxes.get("sbx1")
        XCTAssertEqual(sbx.backendType, "e2b")
        let renewed = try await client.sandboxes.renew("sbx1", ttlSeconds: 900)
        XCTAssertEqual(renewed.ttlSeconds, 900)
        let logs = try await client.sandboxes.listAuditLogs("sbx1", limit: 20, offset: 0)
        XCTAssertEqual(logs.first?.action, "sandbox.exec")
        try await client.sandboxes.delete("sbx1")

        let cred = try await client.userCredentials.upsert(credentialKey: "gdrive/auth", request: credReq)
        XCTAssertEqual(cred.expiresAt, 1_900_000_000)

        var resumeFrames = 0
        for try await _ in client.runs.resumeAndStream(pausedRunId: "run-p", confirmed: true, status: "completed") {
            resumeFrames += 1
        }
        XCTAssertEqual(resumeFrames, 1)
    }

    func testPaymentErrorCodesDifferentiateUserCreditsAndAppBilling() {
        let appCodes = [
            "APP_WALLET_EXHAUSTED",
            "DEVELOPER_WALLET_EXHAUSTED",
            "APP_BUDGET_EXCEEDED",
            "TRIAL_MODEL_RESTRICTED",
            "TRIAL_MEDIA_RESTRICTED",
        ]
        for code in appCodes {
            XCTAssertEqual(apiErrorKindFromStatus(statusCode: 0, code: code), .paymentRequired)
            let err = SaasAgentError.apiError(statusCode: 402, code: code, message: "blocked")
            XCTAssertTrue(err.isAppBillingError)
            XCTAssertFalse(err.isUserCreditsInsufficient)
        }
        let userErr = SaasAgentError.apiError(
            statusCode: 402,
            code: "USER_CREDITS_INSUFFICIENT",
            message: "low user credits"
        )
        XCTAssertEqual(apiErrorKindFromStatus(statusCode: 0, code: "USER_CREDITS_INSUFFICIENT"), .paymentRequired)
        XCTAssertTrue(userErr.isUserCreditsInsufficient)
        XCTAssertFalse(userErr.isAppBillingError)
        XCTAssertEqual(apiErrorKindFromStatus(statusCode: 400, code: "DISPOSABLE_EMAIL_NOT_ALLOWED"), .domainError)
        XCTAssertEqual(apiErrorKindFromStatus(statusCode: 400, code: "TURNSTILE_REQUIRED"), .domainError)
        XCTAssertEqual(apiErrorKindFromStatus(statusCode: 400, code: "INVALID_EMAIL"), .domainError)

        XCTAssertEqual(apiErrorKindFromStatus(statusCode: 0, code: "PLAN_FEATURE_DISABLED"), .permissionDenied)
        let planErr = SaasAgentError.apiError(statusCode: 403, code: "PLAN_FEATURE_DISABLED", message: "disabled")
        if case .api(_, _, _, let kind) = planErr {
            XCTAssertEqual(kind, .permissionDenied)
        } else {
            XCTFail("Expected .api error")
        }
        XCTAssertTrue(planErr.isPlanFeatureDisabled)
        XCTAssertFalse(planErr.isAppBillingError)
    }

    func testAgentCatalogPresetsAndBlueprintEndpoints() async throws {
        let transport = MockHTTPTransport { req in
            let path = req.url?.path ?? ""
            if path == "/v1/agents/catalog" {
                return HTTPResponse(statusCode: 200, body: Data(#"{"adk_version":"2.0","builtin_tools":[]}"#.utf8))
            }
            if path == "/v1/agents/presets" {
                return HTTPResponse(statusCode: 200, body: Data(#"[{"id":"knowledge_rag","name":"RAG","category":"rag","description":"d","template_type":"llm_assistant","parameters_schema":{}}]"#.utf8))
            }
            if path == "/v1/apps/me/blueprint" {
                return HTTPResponse(statusCode: 200, body: Data(#"{"schema_version":"1.0","app_id":"a1","app_slug":"demo","app_name":"Demo","knowledge_bases":[],"tools":[],"agents":[],"routines":[]}"#.utf8))
            }
            if path == "/v1/apps/me/blueprint/apply" {
                let body = #"{"schema_version":"1.0","dry_run":true,"valid":true,"summary":{"knowledge_bases_created":0,"knowledge_bases_updated":0,"knowledge_bases_unchanged":0,"tools_created":0,"tools_updated":0,"tools_unchanged":0,"agents_created":1,"agents_updated":0,"agents_unchanged":0,"routines_created":0,"routines_updated":0,"routines_unchanged":0,"documents_ingested":0},"knowledge_bases":[],"tools":[],"agents":[{"id":null,"key":"coach","action":"created","version":null,"published_version":null}],"routines":[],"agent_ids_by_slug":{},"warnings":[]}"#
                return HTTPResponse(statusCode: 200, body: Data(body.utf8))
            }
            return HTTPResponse(statusCode: 404, body: Data("{}".utf8))
        }

        let client = SaasAgentClient(config: SaasAgentConfig(baseUrl: "http://test.local", token: "sk-app-test", transport: transport))
        let catalog = try await client.apps.getAgentCatalog()
        XCTAssertEqual(catalog["adk_version"], .string("2.0"))
        let presets = try await client.apps.listAgentPresets()
        XCTAssertEqual(presets.first?.id, "knowledge_rag")
        let exported = try await client.apps.exportBlueprint()
        XCTAssertEqual(exported["schema_version"], .string("1.0"))
        let applied = try await client.apps.applyBlueprint(["dry_run": .bool(true)])
        XCTAssertTrue(applied.valid)
        XCTAssertTrue(applied.dryRun)
        XCTAssertEqual(applied.summary.agentsCreated, 1)
    }
}
