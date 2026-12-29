package com.saasagent.sdk.transport

import com.saasagent.sdk.error.SaasAgentNetworkException
import com.saasagent.sdk.error.SaasAgentProtocolException
import com.saasagent.sdk.protocol.AguiEvent
import com.saasagent.sdk.protocol.AguiEventParser
import com.saasagent.sdk.protocol.RunAgentInput
import com.saasagent.sdk.protocol.SaasAgentJson
import com.saasagent.sdk.protocol.WsTicketResponse
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.channels.BufferOverflow
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.longOrNull
import kotlinx.serialization.json.put
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import okio.ByteString.Companion.toByteString
import java.io.Closeable
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.Base64

enum class WsConnectionState {
    DISCONNECTED,
    CONNECTING,
    CONNECTED,
    CLOSED,
}

sealed interface WsServerMessage {
    data class RunCreated(
        val runId: String,
        val conversationId: String,
        val status: String,
    ) : WsServerMessage

    data class AguiEventMessage(
        val runId: String,
        val seq: Long,
        val event: AguiEvent,
    ) : WsServerMessage

    data class RunStatusMessage(
        val runId: String,
        val status: String,
    ) : WsServerMessage

    data class LiveStarted(
        val liveId: String,
        val runId: String,
        val conversationId: String,
        val liveArchitecture: String? = null,
        val audioTransport: String? = null,
    ) : WsServerMessage

    data class LiveAguiEventMessage(
        val liveId: String,
        val runId: String,
        val seq: Long,
        val event: AguiEvent,
        val ephemeral: Boolean = false,
    ) : WsServerMessage

    data class LiveAudioFrame(
        val liveId: String,
        val sampleRateHz: Int,
        val pcmBytes: ByteArray,
    ) : WsServerMessage

    data class LiveStopped(
        val liveId: String,
        val metrics: JsonObject? = null,
    ) : WsServerMessage

    data class LiveError(
        val liveId: String,
        val runId: String? = null,
        val code: String,
        val message: String,
    ) : WsServerMessage

    data class Unknown(
        val type: String,
        val raw: JsonObject,
    ) : WsServerMessage
}

data class DecodedLiveAudioFrame(
    val kind: Int,
    val sampleRateHz: Int,
    val liveId: String,
    val pcmBytes: ByteArray,
)

/**
 * 8-byte header + UTF-8 liveId + raw PCM binary WebSocket frame codec matching `ws.py`.
 *
 * Layout (big-endian): `[version:1B=1][kind:1B][sample_rate_hz:4B][live_id_len:2B][live_id][pcm]`
 */
object LiveAudioBinaryFrame {
    const val VERSION: Int = 1
    const val KIND_CLIENT_AUDIO: Int = 1
    const val KIND_AGENT_AUDIO: Int = 2
    private const val HEADER_BYTES = 8

    fun encode(
        kind: Int,
        sampleRateHz: Int,
        liveId: String,
        pcmBytes: ByteArray,
    ): ByteArray {
        val liveIdBytes = liveId.toByteArray(Charsets.UTF_8)
        require(liveIdBytes.size <= 65535) { "liveId exceeds uint16 length limit" }
        require(sampleRateHz > 0) { "sampleRateHz must be positive" }
        val buf = ByteBuffer.allocate(HEADER_BYTES + liveIdBytes.size + pcmBytes.size)
            .order(ByteOrder.BIG_ENDIAN)
        buf.put(VERSION.toByte())
        buf.put(kind.toByte())
        buf.putInt(sampleRateHz)
        buf.putShort(liveIdBytes.size.toShort())
        buf.put(liveIdBytes)
        buf.put(pcmBytes)
        return buf.array()
    }

    fun decode(bytes: ByteArray): DecodedLiveAudioFrame {
        require(bytes.size >= HEADER_BYTES) { "Binary live audio frame shorter than 8-byte header" }
        val buf = ByteBuffer.wrap(bytes).order(ByteOrder.BIG_ENDIAN)
        val version = buf.get().toInt() and 0xFF
        require(version == VERSION) { "Unsupported binary live audio frame version: $version" }
        val kind = buf.get().toInt() and 0xFF
        require(kind == KIND_CLIENT_AUDIO || kind == KIND_AGENT_AUDIO) {
            "Unsupported binary live audio frame kind: $kind"
        }
        val sampleRate = buf.getInt()
        require(sampleRate > 0) { "Invalid sampleRateHz: $sampleRate" }
        val liveIdLen = buf.getShort().toInt() and 0xFFFF
        require(bytes.size >= HEADER_BYTES + liveIdLen) { "Binary live audio frame truncated inside liveId" }
        val liveIdBytes = ByteArray(liveIdLen)
        buf.get(liveIdBytes)
        val pcmBytes = ByteArray(bytes.size - HEADER_BYTES - liveIdLen)
        buf.get(pcmBytes)
        return DecodedLiveAudioFrame(
            kind = kind,
            sampleRateHz = sampleRate,
            liveId = String(liveIdBytes, Charsets.UTF_8),
            pcmBytes = pcmBytes,
        )
    }
}

/**
 * Bidirectional WebSocket client for `/v1/ws/conversations/{conversationId}`.
 *
 * Authenticates via a single-use ticket (`POST /v1/auth/ws-ticket`) passed in
 * `Sec-WebSocket-Protocol: ticket.<ticket>` so long-lived JWTs never appear in URLs.
 */
class ConversationWebSocketClient(
    private val httpClient: SaasAgentHttpClient,
    val conversationId: String,
) : Closeable {
    private val _state = MutableStateFlow(WsConnectionState.DISCONNECTED)
    val connectionState: StateFlow<WsConnectionState> = _state.asStateFlow()

    private val _messages = MutableSharedFlow<WsServerMessage>(
        replay = 0,
        extraBufferCapacity = 256,
        onBufferOverflow = BufferOverflow.SUSPEND,
    )
    val messages: SharedFlow<WsServerMessage> = _messages.asSharedFlow()

    private val _audioFrames = MutableSharedFlow<WsServerMessage.LiveAudioFrame>(
        replay = 0,
        extraBufferCapacity = 256,
        onBufferOverflow = BufferOverflow.DROP_OLDEST,
    )
    val audioFrames: SharedFlow<WsServerMessage.LiveAudioFrame> = _audioFrames.asSharedFlow()

    private val _errors = MutableSharedFlow<Throwable>(
        replay = 0,
        extraBufferCapacity = 32,
        onBufferOverflow = BufferOverflow.DROP_OLDEST,
    )
    val errors: SharedFlow<Throwable> = _errors.asSharedFlow()

    companion object {
        const val MAX_REALTIME_OUTBOUND_QUEUE_BYTES: Long = 256L * 1024L
    }

    @Volatile
    private var webSocket: WebSocket? = null

    suspend fun connect() {
        if (_state.value == WsConnectionState.CONNECTED) return
        _state.value = WsConnectionState.CONNECTING

        try {
            val ticketResp: WsTicketResponse = httpClient.postJson("/v1/auth/ws-ticket", emptyMap<String, String>())
            val wsUrl = toWsUrl("${httpClient.baseUrl}/v1/ws/conversations/$conversationId")
            val request = Request.Builder()
                .url(wsUrl)
                .header("Sec-WebSocket-Protocol", "ticket.${ticketResp.ticket}")
                .build()

            val openSignal = CompletableDeferred<Unit>()
            webSocket = httpClient.okHttpClient.newWebSocket(
                request,
                object : WebSocketListener() {
                    override fun onOpen(webSocket: WebSocket, response: Response) {
                        _state.value = WsConnectionState.CONNECTED
                        openSignal.complete(Unit)
                    }

                    override fun onMessage(webSocket: WebSocket, text: String) {
                        runCatching { parseServerMessage(text) }
                            .onSuccess { _messages.tryEmit(it) }
                            .onFailure { _errors.tryEmit(SaasAgentProtocolException("Invalid WS message: ${it.message}", it)) }
                    }

                    override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
                        runCatching { parseBinaryMessage(bytes.toByteArray()) }
                            .onSuccess { msg ->
                                if (msg is WsServerMessage.LiveAudioFrame) {
                                    _audioFrames.tryEmit(msg)
                                } else {
                                    _messages.tryEmit(msg)
                                }
                            }
                            .onFailure { _errors.tryEmit(SaasAgentProtocolException("Invalid WS binary frame: ${it.message}", it)) }
                    }

                    override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                        webSocket.close(code, reason)
                    }

                    override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                        _state.value = WsConnectionState.CLOSED
                    }

                    override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                        _state.value = WsConnectionState.DISCONNECTED
                        val err = SaasAgentNetworkException("WebSocket failure: ${t.message}", t)
                        if (!openSignal.isCompleted) {
                            openSignal.completeExceptionally(err)
                        } else {
                            _errors.tryEmit(err)
                        }
                    }
                },
            )
            openSignal.await()
        } catch (t: Throwable) {
            _state.value = WsConnectionState.DISCONNECTED
            throw t
        }
    }

    fun startRun(
        message: String? = null,
        aguiInput: RunAgentInput? = null,
        autoResumeOnCrash: Boolean = false,
        afterSeq: Long = 0L,
    ): Boolean {
        val payload = buildJsonObject {
            put("action", "start_run")
            put("auto_resume_on_crash", autoResumeOnCrash)
            put("after_seq", afterSeq)
            if (message != null) put("message", message)
            if (aguiInput != null) {
                put("agui_input", SaasAgentJson.parseToJsonElement(SaasAgentJson.encodeToString(aguiInput)))
            }
        }
        return sendJson(payload)
    }

    fun subscribeRun(runId: String, afterSeq: Long = 0L): Boolean {
        val payload = buildJsonObject {
            put("action", "subscribe_run")
            put("run_id", runId)
            put("after_seq", afterSeq)
        }
        return sendJson(payload)
    }

    fun cancelRun(runId: String): Boolean {
        val payload = buildJsonObject {
            put("action", "cancel_run")
            put("run_id", runId)
        }
        return sendJson(payload)
    }

    fun resumeRun(
        runId: String,
        confirmed: Boolean = true,
        payload: JsonObject = JsonObject(emptyMap()),
    ): Boolean {
        val msg = buildJsonObject {
            put("action", "resume_run")
            put("run_id", runId)
            put("confirmed", confirmed)
            put("payload", payload)
        }
        return sendJson(msg)
    }

    fun liveStart(
        liveId: String? = null,
        runConfig: JsonObject? = null,
        audioTransport: String? = null,
    ): Boolean {
        val msg = buildJsonObject {
            put("action", "live_start")
            if (liveId != null) put("live_id", liveId)
            if (runConfig != null) put("run_config", runConfig)
            if (audioTransport != null) put("audio_transport", audioTransport)
        }
        return sendJson(msg)
    }

    fun liveInputBinaryPcm(
        liveId: String,
        pcmBytes: ByteArray,
        sampleRateHz: Int = 16_000,
    ): Boolean {
        val ws = webSocket ?: return false
        if (ws.queueSize() > MAX_REALTIME_OUTBOUND_QUEUE_BYTES) {
            return false
        }
        val frame = LiveAudioBinaryFrame.encode(
            kind = LiveAudioBinaryFrame.KIND_CLIENT_AUDIO,
            sampleRateHz = sampleRateHz,
            liveId = liveId,
            pcmBytes = pcmBytes,
        )
        return ws.send(frame.toByteString())
    }

    fun liveInputRealtimeBytes(
        liveId: String,
        bytes: ByteArray,
        mimeType: String = "audio/pcm",
    ): Boolean {
        val ws = webSocket ?: return false
        if (ws.queueSize() > MAX_REALTIME_OUTBOUND_QUEUE_BYTES) {
            return false
        }
        val encoded = Base64.getEncoder().encodeToString(bytes)
        val msg = buildJsonObject {
            put("action", "live_input")
            put("live_id", liveId)
            put("mime_type", mimeType)
            put("blob_base64", encoded)
        }
        return ws.send(SaasAgentJson.encodeToString(msg))
    }

    fun liveInputText(
        liveId: String,
        text: String,
        partial: Boolean = false,
    ): Boolean {
        val msg = buildJsonObject {
            put("action", "live_input")
            put("live_id", liveId)
            put("text", text)
            put("partial", partial)
        }
        return sendJson(msg)
    }

    fun liveInputImageFrame(
        liveId: String,
        jpegBytes: ByteArray,
        mimeType: String = "image/jpeg",
    ): Boolean = liveInputRealtimeBytes(liveId = liveId, bytes = jpegBytes, mimeType = mimeType)

    fun liveInputStateDelta(
        liveId: String,
        stateDelta: JsonObject,
    ): Boolean {
        val msg = buildJsonObject {
            put("action", "live_input")
            put("live_id", liveId)
            put("state_delta", stateDelta)
        }
        return sendJson(msg)
    }

    fun liveSignal(
        liveId: String,
        activityStart: Boolean = false,
        activityEnd: Boolean = false,
        audioStreamEnd: Boolean = false,
    ): Boolean {
        val msg = buildJsonObject {
            put("action", "live_input")
            put("live_id", liveId)
            if (activityStart) put("activity_start", true)
            if (activityEnd) put("activity_end", true)
            if (audioStreamEnd) put("audio_stream_end", true)
        }
        return sendJson(msg)
    }

    fun liveStop(liveId: String): Boolean {
        val msg = buildJsonObject {
            put("action", "live_stop")
            put("live_id", liveId)
        }
        return sendJson(msg)
    }

    fun sendJson(obj: JsonObject): Boolean {
        val ws = webSocket ?: return false
        return ws.send(SaasAgentJson.encodeToString(obj))
    }

    fun sendBytes(bytes: ByteArray): Boolean {
        val ws = webSocket ?: return false
        return ws.send(bytes.toByteString())
    }

    override fun close() {
        webSocket?.close(1000, "Client closed")
        webSocket = null
        _state.value = WsConnectionState.CLOSED
    }

    internal fun parseServerMessage(raw: String): WsServerMessage {
        val obj = SaasAgentJson.parseToJsonElement(raw).jsonObject
        val type = (obj["type"] as? JsonPrimitive)?.contentOrNull.orEmpty()
        return when (type) {
            "run_created" -> WsServerMessage.RunCreated(
                runId = obj.str("run_id").orEmpty(),
                conversationId = obj.str("conversation_id").orEmpty(),
                status = obj.str("status").orEmpty(),
            )
            "agui_event" -> WsServerMessage.AguiEventMessage(
                runId = obj.str("run_id").orEmpty(),
                seq = (obj["seq"] as? JsonPrimitive)?.longOrNull ?: 0L,
                event = AguiEventParser.parse(obj["event"]?.jsonObject ?: JsonObject(emptyMap())),
            )
            "run_status" -> WsServerMessage.RunStatusMessage(
                runId = obj.str("run_id").orEmpty(),
                status = obj.str("status").orEmpty(),
            )
            "live_started" -> WsServerMessage.LiveStarted(
                liveId = obj.str("live_id").orEmpty(),
                runId = obj.str("run_id").orEmpty(),
                conversationId = obj.str("conversation_id").orEmpty(),
                liveArchitecture = obj.str("live_architecture"),
                audioTransport = obj.str("audio_transport"),
            )
            "live_agui_event" -> WsServerMessage.LiveAguiEventMessage(
                liveId = obj.str("live_id").orEmpty(),
                runId = obj.str("run_id").orEmpty(),
                seq = (obj["seq"] as? JsonPrimitive)?.longOrNull ?: 0L,
                event = AguiEventParser.parse(obj["event"]?.jsonObject ?: JsonObject(emptyMap())),
                ephemeral = (obj["ephemeral"] as? JsonPrimitive)?.booleanOrNull ?: false,
            )
            "live_stopped" -> WsServerMessage.LiveStopped(
                liveId = obj.str("live_id").orEmpty(),
                metrics = obj["metrics"] as? JsonObject,
            )
            "live_error" -> WsServerMessage.LiveError(
                liveId = obj.str("live_id").orEmpty(),
                runId = obj.str("run_id"),
                code = obj.str("code").orEmpty(),
                message = obj.str("message").orEmpty(),
            )
            else -> WsServerMessage.Unknown(type = type, raw = obj)
        }
    }

    internal fun parseBinaryMessage(bytes: ByteArray): WsServerMessage {
        val decoded = LiveAudioBinaryFrame.decode(bytes)
        return WsServerMessage.LiveAudioFrame(
            liveId = decoded.liveId,
            sampleRateHz = decoded.sampleRateHz,
            pcmBytes = decoded.pcmBytes,
        )
    }

    private fun JsonObject.str(key: String): String? =
        (this[key] as? JsonPrimitive)?.contentOrNull

    private fun toWsUrl(httpUrl: String): String {
        return when {
            httpUrl.startsWith("https://") -> "wss://" + httpUrl.removePrefix("https://")
            httpUrl.startsWith("http://") -> "ws://" + httpUrl.removePrefix("http://")
            else -> httpUrl
        }
    }
}
