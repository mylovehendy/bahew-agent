package com.saasagent.sdk

import com.saasagent.sdk.auth.InMemoryTokenStore
import com.saasagent.sdk.auth.TokenSession
import com.saasagent.sdk.error.ApiErrorKind
import com.saasagent.sdk.error.SaasAgentApiException
import com.saasagent.sdk.protocol.AguiEvent
import com.saasagent.sdk.runtime.InMemoryRunCheckpointStore
import com.saasagent.sdk.runtime.ResiliencePolicy
import com.saasagent.sdk.runtime.RunCheckpoint
import com.saasagent.sdk.runtime.RunPhase
import com.sun.net.httpserver.HttpServer
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.flow.toList
import kotlinx.coroutines.test.runTest
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import java.net.InetSocketAddress
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicInteger

class SaasAgentClientIntegrationTest {
    private lateinit var server: HttpServer
    private lateinit var baseUrl: String

    @Before
    fun setUp() {
        server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        server.executor = Executors.newCachedThreadPool()
        server.start()
        baseUrl = "http://127.0.0.1:${server.address.port}"
    }

    @After
    fun tearDown() {
        server.stop(0)
    }

    @Test
    fun singleFlightTokenRefreshPreventsConcurrentRefreshTokenReuse() = runTest {
        val refreshCalls = AtomicInteger(0)

        server.createContext("/v1/auth/refresh") { exchange ->
            val count = refreshCalls.incrementAndGet()
            Thread.sleep(40)
            val body = """
                {
                  "access_token": "jwt-new-$count",
                  "refresh_token": "rt-new-$count",
                  "token_type": "bearer",
                  "expires_in": 3600,
                  "user_id": "u-1",
                  "app_id": "a-1",
                  "scopes": ["runs:write"]
                }
            """.trimIndent().toByteArray()
            exchange.responseHeaders.add("Content-Type", "application/json")
            exchange.sendResponseHeaders(200, body.size.toLong())
            exchange.responseBody.use { it.write(body) }
        }

        server.createContext("/v1/apps/me") { exchange ->
            val auth = exchange.requestHeaders.getFirst("Authorization")
            if (auth == "Bearer jwt-expired") {
                val err = """{"error":{"code":"UNAUTHENTICATED","message":"Expired"}}""".toByteArray()
                exchange.responseHeaders.add("Content-Type", "application/json")
                exchange.sendResponseHeaders(401, err.size.toLong())
                exchange.responseBody.use { it.write(err) }
                return@createContext
            }
            val ok = """
                {
                  "id": "a-1",
                  "slug": "diary",
                  "name": "AI Diary",
                  "status": "active",
                  "rpm_limit": 60,
                  "tpm_limit": 100000,
                  "max_concurrent_runs": 10,
                  "current_user_id": "u-1",
                  "auth_type": "jwt",
                  "is_app_client": false
                }
            """.trimIndent().toByteArray()
            exchange.responseHeaders.add("Content-Type", "application/json")
            exchange.sendResponseHeaders(200, ok.size.toLong())
            exchange.responseBody.use { it.write(ok) }
        }

        val store = InMemoryTokenStore(
            TokenSession(
                accessToken = "jwt-expired",
                refreshToken = "rt-initial",
                expiresInSeconds = 3600,
            ),
        )
        val client = SaasAgentClient(SaasAgentConfig(baseUrl = baseUrl, tokenStore = store))

        val results = (1..8).map {
            async { client.apps.getMyApp() }
        }.awaitAll()

        assertEquals(1, refreshCalls.get())
        assertTrue(results.all { it.slug == "diary" })
        assertEquals("jwt-new-1", store.getSession()?.accessToken)
        assertEquals("rt-new-1", store.getSession()?.refreshToken)
    }

    @Test
    fun decoupledRunReconnectsWithAfterSeqAndDeduplicatesEvents() = runTest {
        val streamCalls = AtomicInteger(0)
        var capturedIdempotencyKey: String? = null
        var capturedSecondAfterSeq: String? = null
        var capturedLastEventId: String? = null

        server.createContext("/v1/conversations/conv-1/runs") { exchange ->
            capturedIdempotencyKey = exchange.requestHeaders.getFirst("Idempotency-Key")
            val body = """
                {
                  "id": "run-123",
                  "app_id": "a-1",
                  "user_id": "u-1",
                  "conversation_id": "conv-1",
                  "agent_id": "ag-1",
                  "adk_session_id": "adk-1",
                  "status": "queued",
                  "checkpoint_seq": 0,
                  "last_event_seq": 0,
                  "auto_resume_on_crash": false,
                  "created_at": "2026-12-02T00:00:00Z"
                }
            """.trimIndent().toByteArray()
            exchange.responseHeaders.add("Content-Type", "application/json")
            exchange.sendResponseHeaders(202, body.size.toLong())
            exchange.responseBody.use { it.write(body) }
        }

        server.createContext("/v1/runs/run-123/events") { exchange ->
            val call = streamCalls.incrementAndGet()
            if (call == 1) {
                val sse = buildString {
                    append("id: 1\ndata: {\"type\":\"RUN_STARTED\",\"threadId\":\"conv-1\",\"runId\":\"run-123\"}\n\n")
                    append("id: 2\ndata: {\"type\":\"TEXT_MESSAGE_CONTENT\",\"messageId\":\"m1\",\"delta\":\"Hello \"}\n\n")
                }.toByteArray()
                exchange.responseHeaders.add("Content-Type", "text/event-stream")
                exchange.sendResponseHeaders(200, sse.size.toLong())
                exchange.responseBody.use { it.write(sse) }
            } else {
                capturedSecondAfterSeq = exchange.requestURI.query
                capturedLastEventId = exchange.requestHeaders.getFirst("Last-Event-ID")
                // Deliberately replay id=2 to verify client-side deduplication
                val sse = buildString {
                    append("id: 2\ndata: {\"type\":\"TEXT_MESSAGE_CONTENT\",\"messageId\":\"m1\",\"delta\":\"Hello \"}\n\n")
                    append("id: 3\ndata: {\"type\":\"TEXT_MESSAGE_CONTENT\",\"messageId\":\"m1\",\"delta\":\"Android!\"}\n\n")
                    append("id: 4\ndata: {\"type\":\"RUN_FINISHED\",\"threadId\":\"conv-1\",\"runId\":\"run-123\"}\n\n")
                }.toByteArray()
                exchange.responseHeaders.add("Content-Type", "text/event-stream")
                exchange.sendResponseHeaders(200, sse.size.toLong())
                exchange.responseBody.use { it.write(sse) }
            }
        }

        server.createContext("/v1/runs/run-123") { exchange ->
            val runStatus = if (streamCalls.get() >= 2) "completed" else "running"
            val body = """
                {
                  "id": "run-123",
                  "app_id": "a-1",
                  "user_id": "u-1",
                  "conversation_id": "conv-1",
                  "agent_id": "ag-1",
                  "adk_session_id": "adk-1",
                  "status": "$runStatus",
                  "checkpoint_seq": 2,
                  "last_event_seq": 4,
                  "auto_resume_on_crash": false,
                  "created_at": "2026-12-02T00:00:00Z"
                }
            """.trimIndent().toByteArray()
            exchange.responseHeaders.add("Content-Type", "application/json")
            exchange.sendResponseHeaders(200, body.size.toLong())
            exchange.responseBody.use { it.write(body) }
        }

        val checkpoints = InMemoryRunCheckpointStore()
        val client = SaasAgentClient(
            SaasAgentConfig(
                baseUrl = baseUrl,
                tokenStore = InMemoryTokenStore(TokenSession(accessToken = "jwt-ok")),
                checkpointStore = checkpoints,
                resiliencePolicy = ResiliencePolicy(initialBackoffMs = 10L, maxBackoffMs = 20L),
            ),
        )

        val frames = client.runs.sendMessageAndStream(
            conversationId = "conv-1",
            message = "Hi",
            fileIds = listOf("file-1"),
            idempotencyKey = "idem-turn-1",
        ).toList()

        assertEquals("idem-turn-1", capturedIdempotencyKey)
        assertEquals("after_seq=2", capturedSecondAfterSeq)
        assertEquals("2", capturedLastEventId)
        assertEquals(listOf(1L, 2L, 3L, 4L), frames.map { it.seq })

        val states = client.runs.observeUiState(
            kotlinx.coroutines.flow.flowOf(*frames.toTypedArray()),
            coalesceWindowMs = 0L,
        ).toList()
        val last = states.last()
        assertEquals(RunPhase.COMPLETED, last.phase)
        assertEquals("Hello Android!", last.messages.single().text)

        val cp = checkpoints.getByRunId("run-123")
        assertEquals(4L, cp?.lastSeq)
        assertEquals("completed", cp?.status)
    }

    @Test
    fun typedErrorMappingAndMultipartUploadAndReconcilePendingRuns() = runTest {
        var uploadedBody = ""
        server.createContext("/v1/files") { exchange ->
            uploadedBody = exchange.requestBody.readBytes().toString(Charsets.UTF_8)
            val body = """
                {
                  "id": "file-99",
                  "app_id": "a-1",
                  "user_id": "u-1",
                  "filename": "photo.jpg",
                  "content_type": "image/jpeg",
                  "size_bytes": 5,
                  "sha256": "abc",
                  "storage_backend": "postgres",
                  "purpose": "attachment",
                  "metadata": {},
                  "created_at": "2026-12-02T00:00:00Z"
                }
            """.trimIndent().toByteArray()
            exchange.responseHeaders.add("Content-Type", "application/json")
            exchange.sendResponseHeaders(201, body.size.toLong())
            exchange.responseBody.use { it.write(body) }
        }

        server.createContext("/v1/conversations/conv-err/runs") { exchange ->
            val err = """{"error":{"code":"PAYMENT_REQUIRED","message":"Wallet empty"}}""".toByteArray()
            exchange.responseHeaders.add("Content-Type", "application/json")
            exchange.sendResponseHeaders(402, err.size.toLong())
            exchange.responseBody.use { it.write(err) }
        }

        server.createContext("/v1/runs/run-paused") { exchange ->
            val body = """
                {
                  "id": "run-paused",
                  "app_id": "a-1",
                  "user_id": "u-1",
                  "conversation_id": "conv-1",
                  "agent_id": "ag-1",
                  "adk_session_id": "adk-1",
                  "status": "paused",
                  "checkpoint_seq": 3,
                  "last_event_seq": 5,
                  "interrupt_payload": {"reason": "approval"},
                  "auto_resume_on_crash": false,
                  "created_at": "2026-12-02T00:00:00Z"
                }
            """.trimIndent().toByteArray()
            exchange.responseHeaders.add("Content-Type", "application/json")
            exchange.sendResponseHeaders(200, body.size.toLong())
            exchange.responseBody.use { it.write(body) }
        }

        val checkpoints = InMemoryRunCheckpointStore().apply {
            upsert(
                RunCheckpoint(
                    localTurnId = "turn-old",
                    conversationId = "conv-1",
                    idempotencyKey = "idem-old",
                    runId = "run-paused",
                    lastSeq = 2L,
                    status = "running",
                ),
            )
        }
        val client = SaasAgentClient(
            SaasAgentConfig(
                baseUrl = baseUrl,
                tokenStore = InMemoryTokenStore(TokenSession(accessToken = "jwt-ok")),
                checkpointStore = checkpoints,
            ),
        )

        val meta = client.files.upload("photo.jpg", "image/jpeg", "hello".toByteArray())
        assertEquals("file-99", meta.id)
        assertTrue(uploadedBody.contains("photo.jpg"))

        val reconciled = client.runs.reconcilePending("conv-1")
        assertEquals(1, reconciled.size)
        assertEquals("paused", reconciled.single().status)

        var caught: SaasAgentApiException? = null
        try {
            client.runs.create("conv-err", com.saasagent.sdk.protocol.CreateRunRequest(message = "hi"))
        } catch (e: SaasAgentApiException) {
            caught = e
        }
        assertEquals(402, caught?.statusCode)
        assertEquals(ApiErrorKind.PAYMENT_REQUIRED, caught?.kind)
        assertEquals("PAYMENT_REQUIRED", caught?.code)
    }

    @Test
    fun mediaCatalogGenerationCreditsAndLroResumedRunChain() = runTest {
        server.createContext("/v1/users/me/credits") { exchange ->
            val path = exchange.requestURI.path
            val body = if (path.endsWith("/ledger")) {
                """
                [
                  {
                    "id": "led-1",
                    "entry_type": "grant",
                    "amount_credits": 100,
                    "balance_after_credits": 100,
                    "reference_type": "signup_bonus",
                    "description": "Welcome credits",
                    "created_at": "2026-12-02T00:00:00Z"
                  }
                ]
                """.trimIndent().toByteArray()
            } else {
                """
                {
                  "wallet_id": "wal-1",
                  "app_id": "a-1",
                  "user_id": "u-1",
                  "balance_credits": 100,
                  "enforce_balance": true,
                  "updated_at": "2026-12-02T00:00:00Z"
                }
                """.trimIndent().toByteArray()
            }
            exchange.responseHeaders.add("Content-Type", "application/json")
            exchange.sendResponseHeaders(200, body.size.toLong())
            exchange.responseBody.use { it.write(body) }
        }

        server.createContext("/v1/media/models") { exchange ->
            val body = """
                [
                  {
                    "model_key": "gpt-image-2",
                    "modality": "image",
                    "display_name": "GPT Image 2",
                    "is_active": true,
                    "pricing_rules": [
                      {"id": "pr-1", "billing_mode": "per_image", "resolution": "1024x1024", "quality": "*", "credits_per_unit": 10}
                    ],
                    "gateway_bindings": [
                      {"id": "gb-1", "gateway_provider": "openai_images", "upstream_model_name": "gpt-image-2", "priority": 100}
                    ]
                  }
                ]
            """.trimIndent().toByteArray()
            exchange.responseHeaders.add("Content-Type", "application/json")
            exchange.sendResponseHeaders(200, body.size.toLong())
            exchange.responseBody.use { it.write(body) }
        }

        server.createContext("/v1/media/images/generate") { exchange ->
            val body = """
                {
                  "status": "completed",
                  "task_id": "task-img-1",
                  "model_key": "gpt-image-2",
                  "gateway_provider": "openai_images",
                  "credits_charged": 10,
                  "filename": "img_1.png",
                  "version": 0,
                  "media_url": "/v1/media/artifacts/tok123.sig",
                  "artifacts": [
                    {"filename": "img_1.png", "version": 0, "mime_type": "image/png", "media_url": "/v1/media/artifacts/tok123.sig"}
                  ],
                  "a2ui_operations": []
                }
            """.trimIndent().toByteArray()
            exchange.responseHeaders.add("Content-Type", "application/json")
            exchange.sendResponseHeaders(200, body.size.toLong())
            exchange.responseBody.use { it.write(body) }
        }

        server.createContext("/v1/media/videos/generate") { exchange ->
            val body = """
                {
                  "status": "pending",
                  "task_id": "task-vid-1",
                  "upstream_task_id": "up-1",
                  "model_key": "MiniMax-H3-Lite",
                  "resolution": "768P",
                  "duration": 5,
                  "reserved_credits": 50,
                  "a2ui_operations": []
                }
            """.trimIndent().toByteArray()
            exchange.responseHeaders.add("Content-Type", "application/json")
            exchange.sendResponseHeaders(202, body.size.toLong())
            exchange.responseBody.use { it.write(body) }
        }

        server.createContext("/v1/media/tasks/task-vid-1") { exchange ->
            val isCancel = exchange.requestURI.path.endsWith("/cancel")
            val statusVal = if (isCancel) "cancelled" else "completed"
            val body = """
                {
                  "task_id": "task-vid-1",
                  "upstream_task_id": "up-1",
                  "modality": "video",
                  "model_key": "MiniMax-H3-Lite",
                  "gateway_provider": "apimart_video",
                  "status": "$statusVal",
                  "progress": 100,
                  "reserved_credits": 50,
                  "charged_credits": ${if (isCancel) 0 else 50},
                  "media_url": ${if (isCancel) "null" else "\"/v1/media/artifacts/vid.sig\""},
                  "a2ui_operations": [],
                  "created_at": "2026-12-02T00:00:00Z"
                }
            """.trimIndent().toByteArray()
            exchange.responseHeaders.add("Content-Type", "application/json")
            exchange.sendResponseHeaders(200, body.size.toLong())
            exchange.responseBody.use { it.write(body) }
        }

        server.createContext("/v1/runs/run-lro-parent") { exchange ->
            val path = exchange.requestURI.path
            if (path.endsWith("/events")) {
                val sse = buildString {
                    append("id: 1\ndata: {\"type\":\"RUN_STARTED\",\"threadId\":\"conv-lro\",\"runId\":\"run-lro-parent\"}\n\n")
                    append("id: 2\ndata: {\"type\":\"RUN_FINISHED\",\"threadId\":\"conv-lro\",\"runId\":\"run-lro-parent\",\"outcome\":{\"type\":\"interrupt\",\"interrupts\":[{\"id\":\"lro-1\",\"reason\":\"long_running_tool\",\"toolCallId\":\"tc-vid\"}]}}\n\n")
                }.toByteArray()
                exchange.responseHeaders.add("Content-Type", "text/event-stream")
                exchange.sendResponseHeaders(200, sse.size.toLong())
                exchange.responseBody.use { it.write(sse) }
                return@createContext
            }
            val body = """
                {
                  "id": "run-lro-parent",
                  "resumed_by_run_id": "run-lro-child",
                  "app_id": "a-1",
                  "user_id": "u-1",
                  "conversation_id": "conv-lro",
                  "agent_id": "ag-1",
                  "adk_session_id": "adk-1",
                  "status": "paused",
                  "checkpoint_seq": 2,
                  "last_event_seq": 2,
                  "auto_resume_on_crash": false,
                  "created_at": "2026-12-02T00:00:00Z"
                }
            """.trimIndent().toByteArray()
            exchange.responseHeaders.add("Content-Type", "application/json")
            exchange.sendResponseHeaders(200, body.size.toLong())
            exchange.responseBody.use { it.write(body) }
        }

        server.createContext("/v1/runs/run-lro-child") { exchange ->
            val path = exchange.requestURI.path
            if (path.endsWith("/events")) {
                val sse = buildString {
                    append("id: 1\ndata: {\"type\":\"TEXT_MESSAGE_START\",\"messageId\":\"m-child\",\"role\":\"assistant\"}\n\n")
                    append("id: 2\ndata: {\"type\":\"TEXT_MESSAGE_CONTENT\",\"messageId\":\"m-child\",\"delta\":\"Video ready!\"}\n\n")
                    append("id: 3\ndata: {\"type\":\"RUN_FINISHED\",\"threadId\":\"conv-lro\",\"runId\":\"run-lro-child\"}\n\n")
                }.toByteArray()
                exchange.responseHeaders.add("Content-Type", "text/event-stream")
                exchange.sendResponseHeaders(200, sse.size.toLong())
                exchange.responseBody.use { it.write(sse) }
                return@createContext
            }
            val body = """
                {
                  "id": "run-lro-child",
                  "parent_run_id": "run-lro-parent",
                  "app_id": "a-1",
                  "user_id": "u-1",
                  "conversation_id": "conv-lro",
                  "agent_id": "ag-1",
                  "adk_session_id": "adk-1",
                  "status": "running",
                  "checkpoint_seq": 0,
                  "last_event_seq": 3,
                  "auto_resume_on_crash": false,
                  "created_at": "2026-12-02T00:00:00Z"
                }
            """.trimIndent().toByteArray()
            exchange.responseHeaders.add("Content-Type", "application/json")
            exchange.sendResponseHeaders(200, body.size.toLong())
            exchange.responseBody.use { it.write(body) }
        }

        val checkpoints = InMemoryRunCheckpointStore().apply {
            upsert(
                RunCheckpoint(
                    localTurnId = "turn-lro",
                    conversationId = "conv-lro",
                    idempotencyKey = "idem-lro",
                    runId = "run-lro-parent",
                    lastSeq = 1L,
                    status = "paused",
                ),
            )
        }
        val client = SaasAgentClient(
            SaasAgentConfig(
                baseUrl = baseUrl,
                tokenStore = InMemoryTokenStore(TokenSession(accessToken = "jwt-ok")),
                checkpointStore = checkpoints,
            ),
        )

        val wallet = client.users.getMyCredits()
        assertEquals(100L, wallet.balanceCredits)
        val ledger = client.users.getMyCreditLedger()
        assertEquals("signup_bonus", ledger.single().referenceType)

        val models = client.media.listModels(modality = "image")
        assertEquals("gpt-image-2", models.single().modelKey)

        val imgRes = client.media.generateImages(com.saasagent.sdk.protocol.GenerateImageRequest(prompt = "cat"))
        assertEquals(10L, imgRes.creditsCharged)
        assertEquals("$baseUrl/v1/media/artifacts/tok123.sig", client.resolveMediaUrl(imgRes.mediaUrl))

        val vidRes = client.media.generateVideo(com.saasagent.sdk.protocol.GenerateVideoRequest(prompt = "cat running"))
        assertEquals("pending", vidRes.status)
        val taskDone = client.media.getTask("task-vid-1")
        assertEquals("completed", taskDone.status)
        val taskCancelled = client.media.cancelTask("task-vid-1")
        assertEquals("cancelled", taskCancelled.status)

        // reconcilePending advances paused LRO parent to its resumedByRunId child
        val reconciled = client.runs.reconcilePending("conv-lro")
        assertEquals("run-lro-child", reconciled.single().id)

        // followRunChain seamlessly streams parent LRO interrupt -> auto-resumed child Run
        val chainFrames = client.runs.followRunChain("run-lro-parent").toList()
        assertTrue(chainFrames.any { (it.event as? AguiEvent.TextMessageContent)?.delta == "Video ready!" })
    }

    @Test
    fun memoryUpdateUsesPutAndParsesMemoryItem() = runTest {
        var capturedMethod = ""
        server.createContext("/v1/memories/mem-1") { exchange ->
            capturedMethod = exchange.requestMethod
            val body = """
                {
                  "id": "mem-1",
                  "app_id": "a-1",
                  "user_id": "u-1",
                  "content": "Updated reflection",
                  "content_hash": "hash-2",
                  "category": "profile",
                  "importance": 2.5,
                  "metadata": {},
                  "deduplicated": false,
                  "created_at": "2026-12-04T00:00:00Z",
                  "updated_at": "2026-12-04T01:00:00Z"
                }
            """.trimIndent().toByteArray()
            exchange.responseHeaders.add("Content-Type", "application/json")
            exchange.sendResponseHeaders(200, body.size.toLong())
            exchange.responseBody.use { it.write(body) }
        }

        val client = SaasAgentClient(
            SaasAgentConfig(
                baseUrl = baseUrl,
                tokenStore = InMemoryTokenStore(TokenSession(accessToken = "jwt-ok")),
            ),
        )
        val updated = client.memories.update(
            memoryId = "mem-1",
            request = com.saasagent.sdk.protocol.UpdateMemoryRequest(
                content = "Updated reflection",
                category = "profile",
                importance = 2.5,
            ),
        )
        assertEquals("PUT", capturedMethod)
        assertEquals("mem-1", updated.id)
        assertEquals("Updated reflection", updated.content)
        assertEquals("profile", updated.category)
    }

    @Test
    fun memoryProfileAndDreamReviewEndpointsMatchServerContract() = runTest {
        server.createContext("/v1/memories/profile") { exchange ->
            val body = if (exchange.requestMethod == "GET") {
                """{"exists":false,"profile":null,"rendered_markdown":null}"""
            } else {
                """
                {
                  "exists": true,
                  "profile": {
                    "summary": "Mobile developer",
                    "role": "Android Lead",
                    "working_style": "Direct",
                    "interests": ["Kotlin"],
                    "durable_facts": []
                  },
                  "rendered_markdown": "## User Profile\nMobile developer"
                }
                """.trimIndent()
            }
            val bytes = body.toByteArray()
            exchange.responseHeaders.add("Content-Type", "application/json")
            exchange.sendResponseHeaders(200, bytes.size.toLong())
            exchange.responseBody.use { it.write(bytes) }
        }
        server.createContext("/v1/memories/dream-review") { exchange ->
            val bytes = """
                {
                  "status": "completed",
                  "app_id": "a-1",
                  "user_id": "u-1",
                  "profile_updated": true,
                  "merged": 2,
                  "deleted": 1,
                  "reviewed_count": 6
                }
            """.trimIndent().toByteArray()
            exchange.responseHeaders.add("Content-Type", "application/json")
            exchange.sendResponseHeaders(200, bytes.size.toLong())
            exchange.responseBody.use { it.write(bytes) }
        }

        val client = SaasAgentClient(
            SaasAgentConfig(
                baseUrl = baseUrl,
                tokenStore = InMemoryTokenStore(TokenSession(accessToken = "jwt-ok")),
            ),
        )
        val initial = client.memories.getProfile()
        assertEquals(false, initial.exists)

        val updated = client.memories.updateProfile(
            com.saasagent.sdk.protocol.UpsertUserMemoryProfileRequest(
                summary = "Mobile developer",
                role = "Android Lead",
                workingStyle = "Direct",
                interests = listOf("Kotlin"),
            ),
        )
        assertEquals(true, updated.exists)
        assertEquals("Android Lead", updated.profile?.role)

        val dr = client.memories.runDreamReview(
            com.saasagent.sdk.protocol.RunDreamReviewRequest(lookbackHours = 48, consolidate = true),
        )
        assertEquals("completed", dr.status)
        assertEquals(true, dr.profileUpdated)
        assertEquals(2, dr.merged)
        assertEquals(1, dr.deleted)
    }

    @Test
    fun routinesCrudAndInboundTriggerWork() = runTest {
        var capturedTriggerIdemKey: String? = null
        var capturedRoutineMethod: String? = null

        val routineJson = """
            {
              "id": "rtn-1",
              "app_id": "app-1",
              "user_id": "usr-1",
              "agent_id": "agt-1",
              "name": "Morning Brief",
              "prompt": "Summarize updates",
              "cron_expression": "0 9 * * *",
              "timezone": "UTC",
              "status": "active",
              "allowed_secret_keys": [],
              "config": {},
              "run_count": 0,
              "created_at": "2026-12-19T00:00:00Z",
              "updated_at": "2026-12-19T00:00:00Z"
            }
        """.trimIndent().toByteArray()

        server.createContext("/v1/routines") { exchange ->
            capturedRoutineMethod = exchange.requestMethod
            val path = exchange.requestURI.path
            when {
                path == "/v1/routines/rtn-1/trigger" && exchange.requestMethod == "POST" -> {
                    val body = """
                        {
                          "routine_id": "rtn-1",
                          "run_id": "run-r1",
                          "conversation_id": "conv-r1",
                          "status": "queued",
                          "created_at": "2026-12-19T01:00:00Z"
                        }
                    """.trimIndent().toByteArray()
                    exchange.responseHeaders.add("Content-Type", "application/json")
                    exchange.sendResponseHeaders(202, body.size.toLong())
                    exchange.responseBody.use { it.write(body) }
                }
                path == "/v1/routines/rtn-1" && exchange.requestMethod == "DELETE" -> {
                    exchange.sendResponseHeaders(204, -1)
                }
                path == "/v1/routines" && exchange.requestMethod == "GET" -> {
                    val arr = "[${String(routineJson)}]".toByteArray()
                    exchange.responseHeaders.add("Content-Type", "application/json")
                    exchange.sendResponseHeaders(200, arr.size.toLong())
                    exchange.responseBody.use { it.write(arr) }
                }
                else -> {
                    val statusCode = if (exchange.requestMethod == "POST") 201 else 200
                    exchange.responseHeaders.add("Content-Type", "application/json")
                    exchange.sendResponseHeaders(statusCode, routineJson.size.toLong())
                    exchange.responseBody.use { it.write(routineJson) }
                }
            }
        }

        server.createContext("/v1/agents/agt-1/trigger") { exchange ->
            capturedTriggerIdemKey = exchange.requestHeaders.getFirst("Idempotency-Key")
            val body = """
                {
                  "run_id": "run-evt-1",
                  "conversation_id": "conv-evt-1",
                  "agent_id": "agt-1",
                  "status": "queued",
                  "event_type": "expense.submitted",
                  "event_id": "evt-100",
                  "deduplicated": true,
                  "created_at": "2026-12-19T02:00:00Z"
                }
            """.trimIndent().toByteArray()
            exchange.responseHeaders.add("Content-Type", "application/json")
            exchange.sendResponseHeaders(202, body.size.toLong())
            exchange.responseBody.use { it.write(body) }
        }

        val client = SaasAgentClient(
            SaasAgentConfig(
                baseUrl = baseUrl,
                tokenStore = InMemoryTokenStore(TokenSession(accessToken = "jwt-ok")),
            ),
        )
        val created = client.routines.create(
            com.saasagent.sdk.protocol.CreateRoutineRequest(
                agentId = "agt-1",
                name = "Morning Brief",
                prompt = "Summarize updates",
                cronExpression = "0 9 * * *",
            ),
        )
        assertEquals("rtn-1", created.id)
        assertEquals("POST", capturedRoutineMethod)

        assertEquals(1, client.routines.list(status = "active").size)
        assertEquals("rtn-1", client.routines.get("rtn-1").id)
        assertEquals(
            "rtn-1",
            client.routines.update(
                "rtn-1",
                com.saasagent.sdk.protocol.UpdateRoutineRequest(status = "paused"),
            ).id,
        )
        assertEquals("PATCH", capturedRoutineMethod)

        val trig = client.routines.triggerNow("rtn-1")
        assertEquals("run-r1", trig.runId)

        client.routines.delete("rtn-1")
        assertEquals("DELETE", capturedRoutineMethod)

        val evtRes = client.apps.triggerAgent(
            agentId = "agt-1",
            request = com.saasagent.sdk.protocol.TriggerAgentRequest(
                eventType = "expense.submitted",
                eventId = "evt-100",
                payload = kotlinx.serialization.json.buildJsonObject {
                    put("amount", kotlinx.serialization.json.JsonPrimitive(250))
                },
            ),
            idempotencyKey = "idem-evt-100",
        )
        assertEquals("idem-evt-100", capturedTriggerIdemKey)
        assertEquals("run-evt-1", evtRes.runId)
        assertEquals(true, evtRes.deduplicated)
    }

    @Test
    fun userCredentialsCrudUsesMetadataOnlyContract() = runTest {
        var lastMethod = ""
        server.createContext("/v1/user-credentials") { exchange ->
            lastMethod = exchange.requestMethod
            val path = exchange.requestURI.path
            when {
                exchange.requestMethod == "GET" && path == "/v1/user-credentials" -> {
                    val body = """
                        [
                          {
                            "credential_key": "gdrive-auth",
                            "auth_type": "oauth2",
                            "has_refresh_token": true,
                            "expires_at": 1900000000,
                            "created_at": "2026-12-19T00:00:00Z",
                            "updated_at": "2026-12-19T00:00:00Z"
                          }
                        ]
                    """.trimIndent().toByteArray()
                    exchange.responseHeaders.add("Content-Type", "application/json")
                    exchange.sendResponseHeaders(200, body.size.toLong())
                    exchange.responseBody.use { it.write(body) }
                }
                exchange.requestMethod == "PUT" && path == "/v1/user-credentials/gdrive-auth" -> {
                    val body = """
                        {
                          "credential_key": "gdrive-auth",
                          "auth_type": "oauth2",
                          "has_refresh_token": true,
                          "expires_at": 1900000000,
                          "created_at": "2026-12-19T00:00:00Z",
                          "updated_at": "2026-12-19T00:01:00Z"
                        }
                    """.trimIndent().toByteArray()
                    exchange.responseHeaders.add("Content-Type", "application/json")
                    exchange.sendResponseHeaders(200, body.size.toLong())
                    exchange.responseBody.use { it.write(body) }
                }
                exchange.requestMethod == "DELETE" && path == "/v1/user-credentials/gdrive-auth" -> {
                    exchange.sendResponseHeaders(204, -1)
                    exchange.close()
                }
                else -> {
                    exchange.sendResponseHeaders(404, -1)
                    exchange.close()
                }
            }
        }

        val client = SaasAgentClient(
            SaasAgentConfig(
                baseUrl = baseUrl,
                tokenStore = InMemoryTokenStore(TokenSession(accessToken = "jwt-ok")),
            ),
        )
        val saved = client.userCredentials.upsert(
            credentialKey = "gdrive-auth",
            request = com.saasagent.sdk.protocol.UpsertUserCredentialRequest(
                authType = "oauth2",
                accessToken = "ya29.test",
                refreshToken = "1//refresh",
                expiresAt = 1900000000L,
            ),
        )
        assertEquals("PUT", lastMethod)
        assertEquals("gdrive-auth", saved.credentialKey)
        assertEquals(true, saved.hasRefreshToken)

        val listed = client.userCredentials.list()
        assertEquals("GET", lastMethod)
        assertEquals(1, listed.size)
        assertEquals("oauth2", listed.single().authType)

        client.userCredentials.delete("gdrive-auth")
        assertEquals("DELETE", lastMethod)
    }

    @Test
    fun `knowledge search, searchMulti, and listDocumentChunks match server contract`() = runTest {
        var lastMethod = ""
        var lastPath = ""
        var lastBody = ""
        server.createContext("/") { exchange ->
            lastMethod = exchange.requestMethod
            lastPath = exchange.requestURI.rawPath + (exchange.requestURI.rawQuery?.let { "?$it" } ?: "")
            lastBody = exchange.requestBody.bufferedReader().readText()
            when {
                exchange.requestMethod == "POST" && exchange.requestURI.rawPath == "/v1/knowledge-bases/kb-1/search" -> {
                    val body = """
                        [{"chunk_id":"c-1","document_id":"d-1","content":"Matched chunk","score":0.88,"metadata":{"title":"Guide"}}]
                    """.trimIndent().toByteArray()
                    exchange.responseHeaders.add("Content-Type", "application/json")
                    exchange.sendResponseHeaders(200, body.size.toLong())
                    exchange.responseBody.use { it.write(body) }
                }
                exchange.requestMethod == "POST" && exchange.requestURI.rawPath == "/v1/knowledge-bases/search" -> {
                    val body = """
                        {"results":[{"chunk_id":"c-1","document_id":"d-1","content":"Matched chunk","score":0.88}],"count":1,"answer":"Grounded [1]","citations":[{"index":1,"chunk_id":"c-1","document_id":"d-1","title":"Guide","score":0.88}],"synthesized":true}
                    """.trimIndent().toByteArray()
                    exchange.responseHeaders.add("Content-Type", "application/json")
                    exchange.sendResponseHeaders(200, body.size.toLong())
                    exchange.responseBody.use { it.write(body) }
                }
                exchange.requestMethod == "GET" && exchange.requestURI.rawPath == "/v1/knowledge-bases/kb-1/documents/d-1/chunks" -> {
                    val body = """
                        [{"id":"c-1","app_id":"a-1","knowledge_base_id":"kb-1","document_id":"d-1","chunk_index":0,"content":"Chunk 0","token_estimate":2,"metadata":{"title":"Guide"}}]
                    """.trimIndent().toByteArray()
                    exchange.responseHeaders.add("Content-Type", "application/json")
                    exchange.sendResponseHeaders(200, body.size.toLong())
                    exchange.responseBody.use { it.write(body) }
                }
                else -> {
                    exchange.sendResponseHeaders(404, -1)
                    exchange.close()
                }
            }
        }
        val client = SaasAgentClient(
            SaasAgentConfig(
                baseUrl = baseUrl,
                tokenStore = InMemoryTokenStore(TokenSession(accessToken = "jwt-ok")),
            ),
        )
        val hits = client.knowledge.search(
            kbId = "kb-1",
            query = "sla",
            topK = 5,
            fusionMode = "rrf",
            scoreThreshold = 0.01,
        )
        assertEquals("POST", lastMethod)
        assertEquals("/v1/knowledge-bases/kb-1/search", lastPath)
        assertTrue(lastBody.contains("\"fusion_mode\":\"rrf\""))
        assertEquals(1, hits.size)

        val multi = client.knowledge.searchMulti(
            com.saasagent.sdk.protocol.KnowledgeMultiSearchRequest(
                kbIds = listOf("*"),
                query = "sla",
                synthesizeAnswer = true,
            ),
        )
        assertEquals(true, multi.synthesized)
        assertEquals("Grounded [1]", multi.answer)
        assertEquals(1, multi.citations.size)

        val chunks = client.knowledge.listDocumentChunks(kbId = "kb-1", documentId = "d-1", limit = 20, offset = 0)
        assertEquals("GET", lastMethod)
        assertEquals("/v1/knowledge-bases/kb-1/documents/d-1/chunks?limit=20&offset=0", lastPath)
        assertEquals(1, chunks.size)
        assertEquals(0, chunks.single().chunkIndex)
    }

    @Test
    fun `synced end-user endpoints cover tokens, usage records, models, artifacts, adk-sessions, knowledge reads, sandboxes, and resume status`() = runTest {
        val seen = mutableListOf<String>()
        server.createContext("/") { exchange ->
            val method = exchange.requestMethod
            val rawPath = exchange.requestURI.rawPath
            val reqBody = exchange.requestBody.bufferedReader().readText()
            seen.add("$method $rawPath")
            val jsonResp: String? = when {
                method == "POST" && rawPath == "/v1/users/me/token" ->
                    """{"access_token":"jwt-fresh","refresh_token":"rt-fresh","token_type":"bearer","expires_in":1800,"user_id":"u-1","app_id":"a-1","scopes":["runs:write"]}"""
                method == "GET" && rawPath == "/v1/users/me/usage/records" ->
                    """[{"id":"ur-1","run_id":"r-1","conversation_id":"c-1","agent_id":"ag-1","model_provider":"openai","model_name":"gpt-4o","prompt_tokens":10,"completion_tokens":20,"total_tokens":30,"cost_usd_micros":123,"created_at":"2026-12-26T00:00:00Z"}]"""
                method == "GET" && rawPath == "/v1/models" ->
                    """{"default_provider":"gemini","default_model":"gemini-2.5-flash","providers":[{"provider":"gemini","display_name":"Google Gemini","models":["gemini-2.5-flash"],"platform_configured":true,"byok_configured":false,"byok_allowed_models":[],"supports_byok":true,"supports_live_bidi":true}]}"""
                method == "POST" && rawPath == "/v1/conversations/c-1/rotate-session" ->
                    """{"id":"c-1","app_id":"a-1","user_id":"u-1","agent_id":"ag-1","title":"Rotated","status":"active","active_adk_session_id":"sess-2","session_generation":2,"metadata":{},"created_at":"2026-12-26T00:00:00Z","updated_at":"2026-12-26T00:00:01Z"}"""
                method == "GET" && rawPath == "/v1/conversations/c-1/adk-sessions" ->
                    """[{"id":"b-1","app_id":"a-1","user_id":"u-1","conversation_id":"c-1","agent_id":"ag-1","adk_app_name":"app_a","adk_user_id":"app_u","adk_session_id":"sess-2","generation":2,"status":"active","created_at":"2026-12-26T00:00:01Z"}]"""
                method == "POST" && rawPath == "/v1/conversations/c-1/artifacts" ->
                    """{"filename":"user:report.png","version":1,"mime_type":"image/png","canonical_uri":"artifact://user:report.png#1","custom_metadata":{}}"""
                method == "GET" && rawPath == "/v1/conversations/c-1/artifacts" ->
                    """["user:report.png"]"""
                method == "GET" && rawPath == "/v1/conversations/c-1/artifacts/user%3Areport.png/versions" ->
                    """[{"filename":"user:report.png","version":1,"mime_type":"image/png","canonical_uri":"artifact://user:report.png#1","custom_metadata":{}}]"""
                method == "GET" && rawPath == "/v1/conversations/c-1/artifacts/charts/q1%202026.png" ->
                    """{"filename":"charts/q1 2026.png","version":1,"mime_type":"image/png","content_text":null,"content_base64":"AAEC","canonical_uri":"artifact://charts/q1 2026.png#1","custom_metadata":{}}"""
                method == "DELETE" && rawPath == "/v1/conversations/c-1/artifacts/user%3Areport.png" -> null
                method == "GET" && rawPath == "/v1/knowledge-bases" ->
                    """[{"id":"kb-1","app_id":"a-1","name":"Docs","chunk_size":800,"chunk_overlap":120,"embedding_dim":64,"is_active":true,"created_at":"2026-12-26T00:00:00Z","updated_at":"2026-12-26T00:00:00Z"}]"""
                method == "GET" && rawPath == "/v1/knowledge-bases/kb-1" ->
                    """{"id":"kb-1","app_id":"a-1","name":"Docs","chunk_size":800,"chunk_overlap":120,"embedding_dim":64,"is_active":true,"created_at":"2026-12-26T00:00:00Z","updated_at":"2026-12-26T00:00:00Z"}"""
                method == "GET" && rawPath == "/v1/knowledge-bases/kb-1/documents" ->
                    """[{"id":"d-1","app_id":"a-1","knowledge_base_id":"kb-1","title":"Guide","source_type":"text","visibility":"app","content_hash":"h1","status":"indexed","chunk_count":3,"metadata":{},"created_at":"2026-12-26T00:00:00Z","updated_at":"2026-12-26T00:00:00Z"}]"""
                method == "GET" && rawPath == "/v1/knowledge-bases/kb-1/documents/d-1" ->
                    """{"id":"d-1","app_id":"a-1","knowledge_base_id":"kb-1","title":"Guide","source_type":"text","visibility":"app","content_hash":"h1","status":"indexed","chunk_count":3,"metadata":{},"created_at":"2026-12-26T00:00:00Z","updated_at":"2026-12-26T00:00:00Z"}"""
                method == "GET" && rawPath == "/v1/sandboxes" ->
                    """[{"id":"sbx-1","app_id":"a-1","user_id":"u-1","adk_session_id":"s-1","scope":"session","env_key":"default","backend_type":"e2b","working_dir":"/workspace","status":"active","ttl_seconds":600,"expires_at":"2026-12-26T01:00:00Z","last_active_at":"2026-12-26T00:00:00Z","resource_limits":{},"policy_snapshot":{},"recovery_count":0,"created_at":"2026-12-26T00:00:00Z","updated_at":"2026-12-26T00:00:00Z"}]"""
                method == "GET" && rawPath == "/v1/sandboxes/sbx-1" ->
                    """{"id":"sbx-1","app_id":"a-1","user_id":"u-1","adk_session_id":"s-1","scope":"session","env_key":"default","backend_type":"e2b","working_dir":"/workspace","status":"active","ttl_seconds":600,"expires_at":"2026-12-26T01:00:00Z","last_active_at":"2026-12-26T00:00:00Z","resource_limits":{},"policy_snapshot":{},"recovery_count":0,"created_at":"2026-12-26T00:00:00Z","updated_at":"2026-12-26T00:00:00Z"}"""
                method == "POST" && rawPath == "/v1/sandboxes/sbx-1/renew" -> {
                    assertTrue(reqBody.contains("\"ttl_seconds\":900"))
                    """{"id":"sbx-1","app_id":"a-1","user_id":"u-1","adk_session_id":"s-1","scope":"session","env_key":"default","backend_type":"e2b","working_dir":"/workspace","status":"active","ttl_seconds":900,"expires_at":"2026-12-26T01:15:00Z","last_active_at":"2026-12-26T00:00:00Z","resource_limits":{},"policy_snapshot":{},"recovery_count":0,"created_at":"2026-12-26T00:00:00Z","updated_at":"2026-12-26T00:00:00Z"}"""
                }
                method == "DELETE" && rawPath == "/v1/sandboxes/sbx-1" -> null
                method == "GET" && rawPath == "/v1/sandboxes/sbx-1/audit-logs" ->
                    """[{"id":"al-1","app_id":"a-1","action":"sandbox.exec","resource_type":"sandbox","resource_id":"sbx-1","details":{},"created_at":"2026-12-26T00:00:00Z"}]"""
                method == "POST" && rawPath == "/v1/runs/run-p/resume" -> {
                    assertTrue(reqBody.contains("\"status\":\"completed\""))
                    """{"id":"run-c","app_id":"a-1","user_id":"u-1","conversation_id":"c-1","agent_id":"ag-1","adk_session_id":"s-1","status":"queued","checkpoint_seq":0,"last_event_seq":0,"auto_resume_on_crash":false,"created_at":"2026-12-26T00:00:00Z"}"""
                }
                method == "GET" && rawPath == "/v1/runs/run-c/events" -> {
                    val sse = "id: 1\ndata: {\"type\":\"RUN_FINISHED\",\"threadId\":\"c-1\",\"runId\":\"run-c\"}\n\n".toByteArray()
                    exchange.responseHeaders.add("Content-Type", "text/event-stream")
                    exchange.sendResponseHeaders(200, sse.size.toLong())
                    exchange.responseBody.use { it.write(sse) }
                    return@createContext
                }
                else -> {
                    exchange.sendResponseHeaders(404, -1)
                    exchange.close()
                    return@createContext
                }
            }
            if (jsonResp == null) {
                exchange.sendResponseHeaders(204, -1)
                exchange.close()
            } else {
                val bytes = jsonResp.toByteArray()
                exchange.responseHeaders.add("Content-Type", "application/json")
                exchange.sendResponseHeaders(200, bytes.size.toLong())
                exchange.responseBody.use { it.write(bytes) }
            }
        }

        val client = SaasAgentClient(
            SaasAgentConfig(
                baseUrl = baseUrl,
                tokenStore = InMemoryTokenStore(TokenSession(accessToken = "jwt-ok")),
            ),
        )
        assertEquals("jwt-fresh", client.users.issueMyToken(30).accessToken)
        assertEquals(30L, client.users.listMyUsageRecords(15).single().totalTokens)
        assertEquals("gemini", client.apps.listModels().defaultProvider)
        assertEquals(2, client.conversations.rotateSession("c-1").sessionGeneration)
        assertEquals("sess-2", client.conversations.listAdkSessions("c-1").single().adkSessionId)
        assertEquals(
            1,
            client.conversations.saveArtifact(
                "c-1",
                com.saasagent.sdk.protocol.SaveArtifactRequest(
                    filename = "user:report.png",
                    mimeType = "image/png",
                    contentBase64 = "AAEC",
                    scope = "user",
                ),
            ).version,
        )
        assertEquals(listOf("user:report.png"), client.conversations.listArtifacts("c-1"))
        assertEquals(1, client.conversations.listArtifactVersions("c-1", "user:report.png").size)
        assertEquals("AAEC", client.conversations.getArtifact("c-1", "charts/q1 2026.png", version = 1).contentBase64)
        client.conversations.deleteArtifact("c-1", "user:report.png")

        assertEquals("Docs", client.knowledge.list(limit = 10, offset = 0).single().name)
        assertEquals("kb-1", client.knowledge.get("kb-1").id)
        assertEquals("Guide", client.knowledge.listDocuments("kb-1", limit = 10, offset = 0).single().title)
        assertEquals("d-1", client.knowledge.getDocument("kb-1", "d-1").id)

        assertEquals("sbx-1", client.sandboxes.list(limit = 10, offset = 0).single().id)
        assertEquals("e2b", client.sandboxes.get("sbx-1").backendType)
        assertEquals(900, client.sandboxes.renew("sbx-1", ttlSeconds = 900).ttlSeconds)
        assertEquals("sandbox.exec", client.sandboxes.listAuditLogs("sbx-1", limit = 20, offset = 0).single().action)
        client.sandboxes.delete("sbx-1")

        val frames = client.runs.resumeAndStream("run-p", confirmed = true, status = "completed").toList()
        assertEquals(1, frames.size)
        assertTrue(seen.contains("GET /v1/conversations/c-1/artifacts/charts/q1%202026.png"))
        assertTrue(seen.contains("DELETE /v1/conversations/c-1/artifacts/user%3Areport.png"))
    }

    @Test
    fun paymentErrorCodesDifferentiateUserCreditsAndAppBilling() {
        val appCodes = listOf(
            "APP_WALLET_EXHAUSTED",
            "DEVELOPER_WALLET_EXHAUSTED",
            "APP_BUDGET_EXCEEDED",
            "TRIAL_MODEL_RESTRICTED",
            "TRIAL_MEDIA_RESTRICTED",
        )
        for (code in appCodes) {
            assertEquals(ApiErrorKind.PAYMENT_REQUIRED, ApiErrorKind.fromStatus(0, code))
            val ex = SaasAgentApiException(402, code, "blocked")
            assertEquals(ApiErrorKind.PAYMENT_REQUIRED, ex.kind)
            assertTrue(ex.isAppBillingError)
            assertFalse(ex.isUserCreditsInsufficient)
        }
        val userEx = SaasAgentApiException(402, "USER_CREDITS_INSUFFICIENT", "low user credits")
        assertEquals(ApiErrorKind.PAYMENT_REQUIRED, userEx.kind)
        assertEquals(ApiErrorKind.PAYMENT_REQUIRED, ApiErrorKind.fromStatus(0, "USER_CREDITS_INSUFFICIENT"))
        assertTrue(userEx.isUserCreditsInsufficient)
        assertFalse(userEx.isAppBillingError)
        assertEquals(ApiErrorKind.DOMAIN_ERROR, ApiErrorKind.fromStatus(400, "DISPOSABLE_EMAIL_NOT_ALLOWED"))
        assertEquals(ApiErrorKind.DOMAIN_ERROR, ApiErrorKind.fromStatus(400, "TURNSTILE_REQUIRED"))
        assertEquals(ApiErrorKind.DOMAIN_ERROR, ApiErrorKind.fromStatus(400, "INVALID_EMAIL"))

        assertEquals(ApiErrorKind.PERMISSION_DENIED, ApiErrorKind.fromStatus(0, "PLAN_FEATURE_DISABLED"))
        val planEx = SaasAgentApiException(403, "PLAN_FEATURE_DISABLED", "disabled")
        assertEquals(ApiErrorKind.PERMISSION_DENIED, planEx.kind)
        assertTrue(planEx.isPlanFeatureDisabled)
        assertFalse(planEx.isAppBillingError)
    }

    @Test
    fun agentCatalogPresetsAndBlueprintEndpointsWork() = runTest {
        server.createContext("/v1/agents/catalog") { ex ->
            val body = """{"adk_version":"2.0","builtin_tools":[]}""".toByteArray()
            ex.responseHeaders.add("Content-Type", "application/json")
            ex.sendResponseHeaders(200, body.size.toLong())
            ex.responseBody.use { it.write(body) }
        }
        server.createContext("/v1/agents/presets") { ex ->
            val body = """[{"id":"knowledge_rag","name":"RAG","category":"rag","description":"d","template_type":"llm_assistant","parameters_schema":{}}]""".toByteArray()
            ex.responseHeaders.add("Content-Type", "application/json")
            ex.sendResponseHeaders(200, body.size.toLong())
            ex.responseBody.use { it.write(body) }
        }
        server.createContext("/v1/apps/me/blueprint/apply") { ex ->
            val body = """{"schema_version":"1.0","dry_run":true,"valid":true,"summary":{"agents_created":1},"agents":[{"key":"coach","action":"created"}],"agent_ids_by_slug":{},"warnings":[]}""".toByteArray()
            ex.responseHeaders.add("Content-Type", "application/json")
            ex.sendResponseHeaders(200, body.size.toLong())
            ex.responseBody.use { it.write(body) }
        }
        server.createContext("/v1/apps/me/blueprint") { ex ->
            val body = """{"schema_version":"1.0","app_id":"a1","app_slug":"demo","app_name":"Demo","knowledge_bases":[],"tools":[],"agents":[],"routines":[]}""".toByteArray()
            ex.responseHeaders.add("Content-Type", "application/json")
            ex.sendResponseHeaders(200, body.size.toLong())
            ex.responseBody.use { it.write(body) }
        }

        val store = InMemoryTokenStore(TokenSession(accessToken = "sk-app-test"))
        val client = SaasAgentClient(SaasAgentConfig(baseUrl = baseUrl, tokenStore = store))

        assertEquals(JsonPrimitive("2.0"), client.apps.getAgentCatalog()["adk_version"])
        assertEquals("knowledge_rag", client.apps.listAgentPresets().single().id)
        assertEquals(JsonPrimitive("1.0"), client.apps.exportBlueprint()["schema_version"])
        val applied = client.apps.applyBlueprint(buildJsonObject { put("dry_run", true) })
        assertTrue(applied.valid)
        assertTrue(applied.dryRun)
        assertEquals(1, applied.summary.agentsCreated)
    }
}
