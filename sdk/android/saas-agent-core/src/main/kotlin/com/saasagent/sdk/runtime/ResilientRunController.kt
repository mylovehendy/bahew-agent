package com.saasagent.sdk.runtime

import com.saasagent.sdk.error.SaasAgentApiException
import com.saasagent.sdk.error.SaasAgentNetworkException
import com.saasagent.sdk.protocol.AguiEvent
import com.saasagent.sdk.protocol.AguiSseFrame
import com.saasagent.sdk.protocol.CreateRunRequest
import com.saasagent.sdk.protocol.ResumeRunRequest
import com.saasagent.sdk.protocol.RunInfo
import com.saasagent.sdk.protocol.RunStatus
import com.saasagent.sdk.transport.SaasAgentHttpClient
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.channelFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.flow
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.JsonObject
import java.util.UUID
import kotlin.math.min
import kotlin.random.Random

@Serializable
data class RunCheckpoint(
    val localTurnId: String,
    val conversationId: String,
    val idempotencyKey: String,
    val runId: String? = null,
    val lastSeq: Long = 0L,
    val status: String = "queued_local",
    val updatedAtEpochMs: Long = System.currentTimeMillis(),
)

interface RunCheckpointStore {
    suspend fun upsert(checkpoint: RunCheckpoint)
    suspend fun getByLocalTurnId(localTurnId: String): RunCheckpoint?
    suspend fun getByRunId(runId: String): RunCheckpoint?
    suspend fun listPending(conversationId: String? = null): List<RunCheckpoint>
    suspend fun updateProgress(runId: String, lastSeq: Long, status: String)
    suspend fun delete(localTurnId: String)
}

class InMemoryRunCheckpointStore : RunCheckpointStore {
    private val mutex = Mutex()
    private val items = linkedMapOf<String, RunCheckpoint>()

    override suspend fun upsert(checkpoint: RunCheckpoint) {
        mutex.withLock { items[checkpoint.localTurnId] = checkpoint }
    }

    override suspend fun getByLocalTurnId(localTurnId: String): RunCheckpoint? =
        mutex.withLock { items[localTurnId] }

    override suspend fun getByRunId(runId: String): RunCheckpoint? =
        mutex.withLock { items.values.firstOrNull { it.runId == runId } }

    override suspend fun listPending(conversationId: String?): List<RunCheckpoint> = mutex.withLock {
        items.values.filter { cp ->
            (conversationId == null || cp.conversationId == conversationId) &&
                cp.status !in setOf("completed", "failed", "cancelled")
        }
    }

    override suspend fun updateProgress(runId: String, lastSeq: Long, status: String) {
        mutex.withLock {
            val match = items.values.firstOrNull { it.runId == runId } ?: return@withLock
            items[match.localTurnId] = match.copy(
                lastSeq = maxOf(match.lastSeq, lastSeq),
                status = status,
                updatedAtEpochMs = System.currentTimeMillis(),
            )
        }
    }

    override suspend fun delete(localTurnId: String) {
        mutex.withLock { items.remove(localTurnId) }
    }
}

interface NetworkMonitor {
    val isOnline: StateFlow<Boolean>
}

class AlwaysOnlineNetworkMonitor : NetworkMonitor {
    private val state = MutableStateFlow(true)
    override val isOnline: StateFlow<Boolean> = state.asStateFlow()
}

data class ResiliencePolicy(
    val maxStreamReconnectAttempts: Int = 12,
    val initialBackoffMs: Long = 500L,
    val maxBackoffMs: Long = 15_000L,
    val createRunRetriesOnNetworkError: Int = 3,
)

/**
 * Coordinates mobile-resilient decoupled Run execution, idempotency, `after_seq`
 * reconnection, HITL resume, and post-restart recovery.
 */
class ResilientRunController(
    private val httpClient: SaasAgentHttpClient,
    private val checkpointStore: RunCheckpointStore = InMemoryRunCheckpointStore(),
    private val networkMonitor: NetworkMonitor = AlwaysOnlineNetworkMonitor(),
    private val policy: ResiliencePolicy = ResiliencePolicy(),
) {
    /**
     * Executes a decoupled Run:
     * 1. Persists local checkpoint with deterministic `Idempotency-Key` BEFORE network call.
     * 2. Creates the Run (`POST /v1/conversations/{id}/runs`), retrying network errors safely.
     * 3. Streams `/v1/runs/{runId}/events?after_seq={lastSeq}` with automatic backoff + network-aware reconnect.
     */
    fun sendMessageAndStream(
        conversationId: String,
        request: CreateRunRequest,
        localTurnId: String = UUID.randomUUID().toString(),
        idempotencyKey: String = UUID.randomUUID().toString(),
    ): Flow<AguiSseFrame> = flow {
        val initialCheckpoint = RunCheckpoint(
            localTurnId = localTurnId,
            conversationId = conversationId,
            idempotencyKey = idempotencyKey,
            status = "queued_local",
        )
        checkpointStore.upsert(initialCheckpoint)

        val runInfo = createRunIdempotent(conversationId, request, idempotencyKey)
        checkpointStore.upsert(
            initialCheckpoint.copy(
                runId = runInfo.id,
                status = runInfo.status,
                updatedAtEpochMs = System.currentTimeMillis(),
            ),
        )

        streamAndPersist(runId = runInfo.id, startAfterSeq = 0L)
            .collect { emit(it) }
    }

    /**
     * Subscribes/reconnects to an existing Run from [afterSeq] with deduplication and auto-reconnect.
     */
    fun streamRunWithReconnect(
        runId: String,
        afterSeq: Long = 0L,
    ): Flow<AguiSseFrame> = streamAndPersist(runId = runId, startAfterSeq = afterSeq)

    /**
     * Streams [runId] from [afterSeq] and automatically continues into any child `resumed_by_run_id`
     * Run (for example when a server-side LRO video task finishes and auto-resumes a paused Run).
     */
    fun followRunChain(
        runId: String,
        afterSeq: Long = 0L,
    ): Flow<AguiSseFrame> = flow {
        val visited = mutableSetOf<String>()
        var currentRunId: String? = runId
        var currentAfterSeq = afterSeq

        while (currentRunId != null && visited.add(currentRunId)) {
            streamAndPersist(runId = currentRunId, startAfterSeq = currentAfterSeq)
                .collect { emit(it) }
            val latest = runCatching {
                httpClient.getJson<RunInfo>("/v1/runs/$currentRunId")
            }.getOrNull() ?: break
            val nextRunId = latest.resumedByRunId
            if (!nextRunId.isNullOrBlank() && nextRunId !in visited) {
                checkpointStore.updateProgress(currentRunId, latest.lastEventSeq.toLong(), "completed")
                if (checkpointStore.getByRunId(nextRunId) == null) {
                    checkpointStore.upsert(
                        RunCheckpoint(
                            localTurnId = UUID.randomUUID().toString(),
                            conversationId = latest.conversationId,
                            idempotencyKey = "resume-chain-$nextRunId",
                            runId = nextRunId,
                            lastSeq = 0L,
                            status = RunStatus.RUNNING.name.lowercase(),
                        ),
                    )
                }
                currentRunId = nextRunId
                currentAfterSeq = 0L
            } else {
                currentRunId = null
            }
        }
    }

    /**
     * Resumes a paused HITL Run and automatically streams the newly created child Run.
     */
    fun resumeRunAndStream(
        pausedRunId: String,
        request: ResumeRunRequest,
        idempotencyKey: String = UUID.randomUUID().toString(),
    ): Flow<AguiSseFrame> = flow {
        val resumed: RunInfo = httpClient.postJson(
            path = "/v1/runs/$pausedRunId/resume",
            body = request,
            headers = mapOf("Idempotency-Key" to idempotencyKey),
        )
        val existing = checkpointStore.getByRunId(pausedRunId)
        checkpointStore.upsert(
            RunCheckpoint(
                localTurnId = UUID.randomUUID().toString(),
                conversationId = resumed.conversationId,
                idempotencyKey = idempotencyKey,
                runId = resumed.id,
                lastSeq = 0L,
                status = resumed.status,
            ),
        )
        if (existing != null) {
            checkpointStore.updateProgress(pausedRunId, existing.lastSeq, "completed")
        }
        streamAndPersist(runId = resumed.id, startAfterSeq = 0L).collect { emit(it) }
    }

    /**
     * Inspects local checkpoints left unfinished before app suspension/kill and reconciles
     * their authoritative status from `GET /v1/runs/{run_id}`, automatically advancing any
     * paused LRO Run to its `resumedByRunId` child Run if the server has already resumed it.
     */
    suspend fun reconcilePendingRuns(conversationId: String? = null): List<RunInfo> {
        val pending = checkpointStore.listPending(conversationId)
        val activeOrPaused = mutableListOf<RunInfo>()
        val seenRunIds = mutableSetOf<String>()

        for (cp in pending) {
            var currentId: String? = cp.runId ?: continue
            var currentCheckpointSeq = cp.lastSeq
            val visited = mutableSetOf<String>()

            while (currentId != null && visited.add(currentId)) {
                val latest = runCatching {
                    httpClient.getJson<RunInfo>("/v1/runs/$currentId")
                }.getOrNull() ?: break

                val nextRunId = latest.resumedByRunId
                if (!nextRunId.isNullOrBlank() && nextRunId !in visited) {
                    checkpointStore.updateProgress(
                        currentId,
                        maxOf(currentCheckpointSeq, latest.lastEventSeq.toLong()),
                        "completed",
                    )
                    val existingChild = checkpointStore.getByRunId(nextRunId)
                    if (existingChild == null) {
                        checkpointStore.upsert(
                            RunCheckpoint(
                                localTurnId = UUID.randomUUID().toString(),
                                conversationId = latest.conversationId,
                                idempotencyKey = "reconcile-child-$nextRunId",
                                runId = nextRunId,
                                lastSeq = 0L,
                                status = RunStatus.RUNNING.name.lowercase(),
                            ),
                        )
                        currentCheckpointSeq = 0L
                    } else {
                        currentCheckpointSeq = existingChild.lastSeq
                    }
                    currentId = nextRunId
                } else {
                    checkpointStore.updateProgress(currentId, currentCheckpointSeq, latest.status)
                    if ((!latest.runStatus.isTerminal || latest.lastEventSeq > currentCheckpointSeq) &&
                        seenRunIds.add(latest.id)
                    ) {
                        activeOrPaused.add(latest)
                    }
                    currentId = null
                }
            }
        }
        return activeOrPaused
    }

    /**
     * Folds [AguiSseFrame] into [RunUiState] on a background channel with UI frame coalescing.
     */
    fun observeReducedState(
        frames: Flow<AguiSseFrame>,
        coalesceWindowMs: Long = 33L,
        initialState: RunUiState = RunUiState(),
    ): Flow<RunUiState> = channelFlow {
        val reducer = AguiEventReducer(initialState)
        var lastEmitAtMs = 0L
        var dirty = false

        frames.collect { frame ->
            val updated = reducer.apply(frame.seq, frame.event)
            val isBoundary = frame.event !is AguiEvent.TextMessageContent &&
                frame.event !is AguiEvent.ReasoningMessageContent &&
                frame.event !is AguiEvent.ToolCallArgs
            val now = System.currentTimeMillis()
            if (isBoundary || coalesceWindowMs <= 0L || (now - lastEmitAtMs) >= coalesceWindowMs) {
                send(updated)
                lastEmitAtMs = now
                dirty = false
            } else {
                dirty = true
            }
        }
        if (dirty) {
            send(reducer.snapshot())
        }
    }

    private suspend fun createRunIdempotent(
        conversationId: String,
        request: CreateRunRequest,
        idempotencyKey: String,
    ): RunInfo {
        var attempt = 0
        while (true) {
            try {
                return httpClient.postJson(
                    path = "/v1/conversations/$conversationId/runs",
                    body = request,
                    query = mapOf("stream" to "false"),
                    headers = mapOf("Idempotency-Key" to idempotencyKey),
                )
            } catch (e: SaasAgentNetworkException) {
                attempt++
                if (attempt > policy.createRunRetriesOnNetworkError) throw e
                waitOnlineOrBackoff(attempt)
            } catch (e: SaasAgentApiException) {
                if (!e.isRetryable || attempt >= policy.createRunRetriesOnNetworkError) throw e
                attempt++
                waitOnlineOrBackoff(attempt)
            }
        }
    }

    private fun streamAndPersist(
        runId: String,
        startAfterSeq: Long,
    ): Flow<AguiSseFrame> = flow {
        var watermark = startAfterSeq
        var attempts = 0
        var sawTerminal = false

        while (!sawTerminal) {
            try {
                httpClient.streamSse(
                    method = "GET",
                    path = "/v1/runs/$runId/events",
                    query = mapOf("after_seq" to watermark.toString()),
                    headers = mapOf("Last-Event-ID" to watermark.toString()),
                ).collect { frame ->
                    attempts = 0
                    val frameSeq = frame.seq
                    if (frameSeq != null && frameSeq <= watermark && watermark > 0L) {
                        return@collect
                    }
                    if (frameSeq != null && frameSeq > watermark) {
                        watermark = frameSeq
                    }
                    when (val ev = frame.event) {
                        is AguiEvent.RunFinished -> {
                            sawTerminal = true
                            val status = when (ev.outcome?.type) {
                                "interrupt" -> RunStatus.PAUSED.name.lowercase()
                                "cancelled" -> RunStatus.CANCELLED.name.lowercase()
                                else -> RunStatus.COMPLETED.name.lowercase()
                            }
                            checkpointStore.updateProgress(runId, watermark, status)
                        }
                        is AguiEvent.RunError -> {
                            sawTerminal = true
                            checkpointStore.updateProgress(runId, watermark, RunStatus.FAILED.name.lowercase())
                        }
                        else -> {
                            checkpointStore.updateProgress(runId, watermark, RunStatus.RUNNING.name.lowercase())
                        }
                    }
                    emit(frame)
                }

                if (!sawTerminal) {
                    val runInfo = httpClient.getJson<RunInfo>("/v1/runs/$runId")
                    checkpointStore.updateProgress(runId, watermark, runInfo.status)
                    if (runInfo.runStatus.isTerminal || runInfo.runStatus == RunStatus.PAUSED) {
                        sawTerminal = true
                    } else {
                        attempts++
                        if (attempts > policy.maxStreamReconnectAttempts) {
                            throw SaasAgentNetworkException("SSE stream ended before terminal state for run $runId")
                        }
                        waitOnlineOrBackoff(attempts)
                    }
                }
            } catch (e: CancellationException) {
                throw e
            } catch (e: SaasAgentNetworkException) {
                attempts++
                if (attempts > policy.maxStreamReconnectAttempts) throw e
                waitOnlineOrBackoff(attempts)
            } catch (e: SaasAgentApiException) {
                if (!e.isRetryable || attempts >= policy.maxStreamReconnectAttempts) throw e
                attempts++
                waitOnlineOrBackoff(attempts)
            }
        }
    }

    private suspend fun waitOnlineOrBackoff(attempt: Int) {
        if (!networkMonitor.isOnline.value) {
            networkMonitor.isOnline.first { it }
            return
        }
        val exp = policy.initialBackoffMs * (1L shl min(attempt - 1, 6))
        val capped = min(exp, policy.maxBackoffMs)
        val jitter = Random.nextLong(0L, maxOf(100L, capped / 4))
        delay(capped + jitter)
    }
}
