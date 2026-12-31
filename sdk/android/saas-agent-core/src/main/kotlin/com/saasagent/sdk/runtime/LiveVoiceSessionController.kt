package com.saasagent.sdk.runtime

import com.saasagent.sdk.protocol.AguiEvent
import com.saasagent.sdk.transport.ConversationWebSocketClient
import com.saasagent.sdk.transport.WsConnectionState
import com.saasagent.sdk.transport.WsServerMessage
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.put
import java.io.Closeable
import java.util.Base64

/**
 * Preferred or currently active audio output route for real-time voice calls.
 */
enum class LiveAudioRoute {
    AUTO,
    SPEAKER,
    EARPIECE,
    BLUETOOTH,
    WIRED_HEADSET,
}

private val DEFAULT_MUTE_FLOW: StateFlow<Boolean> = MutableStateFlow(false)
private val DEFAULT_ROUTE_FLOW: StateFlow<LiveAudioRoute> = MutableStateFlow(LiveAudioRoute.SPEAKER)
private val DEFAULT_AVAILABLE_ROUTES_FLOW: StateFlow<Set<LiveAudioRoute>> =
    MutableStateFlow(setOf(LiveAudioRoute.SPEAKER, LiveAudioRoute.EARPIECE))
private val DEFAULT_AUDIO_LEVEL_FLOW: StateFlow<Float> = MutableStateFlow(0f)

/**
 * Platform-agnostic full-duplex audio interface consumed by [LiveVoiceSessionController].
 */
interface LiveAudioEngine : Closeable {
    val isMuted: StateFlow<Boolean>
        get() = DEFAULT_MUTE_FLOW

    val activeAudioRoute: StateFlow<LiveAudioRoute>
        get() = DEFAULT_ROUTE_FLOW

    val availableAudioRoutes: StateFlow<Set<LiveAudioRoute>>
        get() = DEFAULT_AVAILABLE_ROUTES_FLOW

    val inputAudioLevel: StateFlow<Float>
        get() = DEFAULT_AUDIO_LEVEL_FLOW

    val outputAudioLevel: StateFlow<Float>
        get() = DEFAULT_AUDIO_LEVEL_FLOW

    fun startCapture(liveId: String, useBinaryTransport: Boolean = true)

    fun enqueuePlayback(pcm16Bytes: ByteArray, sampleRateHz: Int = 24_000)

    fun flushPlayback()

    fun stopCapture()

    fun bargeIn()

    fun setMuted(muted: Boolean) {}

    fun setAudioRoute(route: LiveAudioRoute) {}
}

enum class LiveVoicePhase {
    IDLE,
    CONNECTING,
    LISTENING,
    TOOL_RUNNING,
    SPEAKING,
    STOPPED,
    ERROR,
}

data class LiveCaptionEntry(
    val speaker: String, // "user" | "assistant"
    val text: String,
    val isFinal: Boolean,
)

data class LiveVoiceUiState(
    val phase: LiveVoicePhase = LiveVoicePhase.IDLE,
    val liveId: String? = null,
    val runId: String? = null,
    val liveArchitecture: String? = null,
    val audioTransport: String? = null,
    val interactionStatus: String? = null,
    val lastTurnCompleteReason: String? = null,
    val lastUsage: JsonObject? = null,
    val lastVideoFrame: JsonObject? = null,
    val resumptionHandle: String? = null,
    val goAwayWarning: Boolean = false,
    val isMuted: Boolean = false,
    val activeAudioRoute: LiveAudioRoute = LiveAudioRoute.SPEAKER,
    val availableAudioRoutes: Set<LiveAudioRoute> = setOf(LiveAudioRoute.SPEAKER, LiveAudioRoute.EARPIECE),
    val captions: List<LiveCaptionEntry> = emptyList(),
    val activeToolName: String? = null,
    val metrics: JsonObject? = null,
    val errorCode: String? = null,
    val errorMessage: String? = null,
)

private val FATAL_LIVE_ADK_ERROR_CODES = setOf(
    "SAFETY",
    "PROHIBITED_CONTENT",
    "BLOCKLIST",
    "MAX_TOKENS",
    "CANCELLED",
)

/**
 * Closed-loop real-time voice session controller unifying WebSocket signaling,
 * audio capture/playback, automatic barge-in flush, tool indicators, and captions.
 */
class LiveVoiceSessionController(
    private val wsClient: ConversationWebSocketClient,
    private val audioEngine: LiveAudioEngine,
    private val preferBinaryAudio: Boolean = true,
    private val scope: CoroutineScope = CoroutineScope(SupervisorJob() + Dispatchers.Default),
) : Closeable {
    private val _state = MutableStateFlow(
        LiveVoiceUiState(
            isMuted = audioEngine.isMuted.value,
            activeAudioRoute = audioEngine.activeAudioRoute.value,
            availableAudioRoutes = audioEngine.availableAudioRoutes.value,
        ),
    )
    val state: StateFlow<LiveVoiceUiState> = _state.asStateFlow()

    val inputAudioLevel: StateFlow<Float> get() = audioEngine.inputAudioLevel
    val outputAudioLevel: StateFlow<Float> get() = audioEngine.outputAudioLevel
    val isMuted: StateFlow<Boolean> get() = audioEngine.isMuted
    val activeAudioRoute: StateFlow<LiveAudioRoute> get() = audioEngine.activeAudioRoute
    val availableAudioRoutes: StateFlow<Set<LiveAudioRoute>> get() = audioEngine.availableAudioRoutes

    @Volatile
    private var stopping: Boolean = false

    private var collectJob: Job? = null
    private var audioCollectJob: Job? = null
    private var errorJob: Job? = null
    private var connectionStateJob: Job? = null
    private var muteStateJob: Job? = null
    private var routeStateJob: Job? = null
    private var availableRoutesJob: Job? = null

    suspend fun start(
        liveId: String? = null,
        runConfig: JsonObject? = null,
        resumptionHandle: String? = null,
    ) {
        stopping = false
        _state.value = LiveVoiceUiState(
            phase = LiveVoicePhase.CONNECTING,
            liveId = liveId,
            resumptionHandle = resumptionHandle?.takeIf { it.isNotBlank() },
            isMuted = audioEngine.isMuted.value,
            activeAudioRoute = audioEngine.activeAudioRoute.value,
            availableAudioRoutes = audioEngine.availableAudioRoutes.value,
        )
        startObserving()
        try {
            wsClient.connect()
        } catch (t: Throwable) {
            _state.update {
                it.copy(
                    phase = LiveVoicePhase.ERROR,
                    errorCode = "WS_CONNECT_ERROR",
                    errorMessage = t.message ?: "Failed to connect WebSocket",
                )
            }
            throw t
        }
        val effectiveRunConfig = mergeResumptionHandle(runConfig, resumptionHandle)
        val transport = if (preferBinaryAudio) "binary" else "json_base64"
        wsClient.liveStart(
            liveId = liveId,
            runConfig = effectiveRunConfig,
            audioTransport = transport,
        )
    }

    suspend fun resume(runConfig: JsonObject? = null) {
        start(
            runConfig = runConfig,
            resumptionHandle = _state.value.resumptionHandle,
        )
    }

    internal fun attachObserversForTesting() {
        startObserving()
    }

    private fun startObserving() {
        if (collectJob == null) {
            collectJob = scope.launch {
                wsClient.messages.collect { msg ->
                    handleServerMessage(msg)
                }
            }
        }
        if (audioCollectJob == null) {
            audioCollectJob = scope.launch {
                wsClient.audioFrames.collect { frame ->
                    handleServerMessage(frame)
                }
            }
        }
        if (errorJob == null) {
            errorJob = scope.launch {
                wsClient.errors.collect { err ->
                    audioEngine.stopCapture()
                    audioEngine.flushPlayback()
                    _state.update {
                        it.copy(
                            phase = LiveVoicePhase.ERROR,
                            errorCode = "WS_TRANSPORT_ERROR",
                            errorMessage = err.message ?: "WebSocket transport failure",
                        )
                    }
                }
            }
        }
        if (connectionStateJob == null) {
            connectionStateJob = scope.launch {
                var sawConnected = wsClient.connectionState.value == WsConnectionState.CONNECTED
                wsClient.connectionState.collect { wsState ->
                    if (wsState == WsConnectionState.CONNECTED) {
                        sawConnected = true
                        return@collect
                    }
                    if (!sawConnected) return@collect
                    val curPhase = _state.value.phase
                    val isActive = curPhase == LiveVoicePhase.CONNECTING ||
                        curPhase == LiveVoicePhase.LISTENING ||
                        curPhase == LiveVoicePhase.TOOL_RUNNING ||
                        curPhase == LiveVoicePhase.SPEAKING
                    if ((wsState == WsConnectionState.CLOSED || wsState == WsConnectionState.DISCONNECTED) &&
                        isActive &&
                        !stopping
                    ) {
                        audioEngine.stopCapture()
                        audioEngine.flushPlayback()
                        _state.update {
                            it.copy(
                                phase = LiveVoicePhase.ERROR,
                                errorCode = "WS_CLOSED_UNEXPECTEDLY",
                                errorMessage = "WebSocket closed unexpectedly",
                            )
                        }
                    }
                }
            }
        }
        if (muteStateJob == null) {
            muteStateJob = scope.launch {
                audioEngine.isMuted.collect { muted ->
                    _state.update { it.copy(isMuted = muted) }
                }
            }
        }
        if (routeStateJob == null) {
            routeStateJob = scope.launch {
                audioEngine.activeAudioRoute.collect { route ->
                    _state.update { it.copy(activeAudioRoute = route) }
                }
            }
        }
        if (availableRoutesJob == null) {
            availableRoutesJob = scope.launch {
                audioEngine.availableAudioRoutes.collect { routes ->
                    _state.update { it.copy(availableAudioRoutes = routes) }
                }
            }
        }
    }

    internal fun handleServerMessage(msg: WsServerMessage) {
        when (msg) {
            is WsServerMessage.LiveStarted -> {
                stopping = false
                val useBinary = (msg.audioTransport ?: if (preferBinaryAudio) "binary" else "json_base64") == "binary"
                _state.update {
                    it.copy(
                        phase = LiveVoicePhase.LISTENING,
                        liveId = msg.liveId,
                        runId = msg.runId,
                        liveArchitecture = msg.liveArchitecture,
                        audioTransport = msg.audioTransport ?: if (useBinary) "binary" else "json_base64",
                        errorCode = null,
                        errorMessage = null,
                    )
                }
                runCatching {
                    audioEngine.startCapture(msg.liveId, useBinaryTransport = useBinary)
                }.onFailure { err ->
                    wsClient.liveStop(msg.liveId)
                    audioEngine.stopCapture()
                    audioEngine.flushPlayback()
                    val code = if (err is SecurityException) {
                        "AUDIO_PERMISSION_DENIED"
                    } else {
                        "AUDIO_CAPTURE_ERROR"
                    }
                    _state.update {
                        it.copy(
                            phase = LiveVoicePhase.ERROR,
                            errorCode = code,
                            errorMessage = err.message ?: "Failed to start audio capture",
                        )
                    }
                }
            }

            is WsServerMessage.LiveAudioFrame -> {
                if (msg.pcmBytes.isNotEmpty()) {
                    _state.update { it.copy(phase = LiveVoicePhase.SPEAKING) }
                    audioEngine.enqueuePlayback(msg.pcmBytes, msg.sampleRateHz)
                }
            }

            is WsServerMessage.LiveAguiEventMessage -> {
                handleAguiEvent(msg.event)
            }

            is WsServerMessage.LiveError -> {
                audioEngine.stopCapture()
                audioEngine.flushPlayback()
                _state.update {
                    it.copy(
                        phase = LiveVoicePhase.ERROR,
                        errorCode = msg.code,
                        errorMessage = msg.message,
                    )
                }
            }

            is WsServerMessage.LiveStopped -> {
                audioEngine.stopCapture()
                _state.update {
                    it.copy(
                        phase = LiveVoicePhase.STOPPED,
                        metrics = msg.metrics ?: it.metrics,
                        activeToolName = null,
                    )
                }
            }

            else -> Unit
        }
    }

    private fun handleAguiEvent(event: AguiEvent) {
        when (event) {
            is AguiEvent.ToolCallStart -> {
                _state.update {
                    it.copy(
                        phase = LiveVoicePhase.TOOL_RUNNING,
                        activeToolName = event.toolCallName,
                    )
                }
            }

            is AguiEvent.ToolCallEnd -> {
                _state.update {
                    it.copy(
                        phase = if (it.phase == LiveVoicePhase.TOOL_RUNNING) LiveVoicePhase.LISTENING else it.phase,
                        activeToolName = null,
                    )
                }
            }

            is AguiEvent.Custom -> {
                val payload = event.value as? JsonObject
                when (event.name) {
                    "adk_live_audio" -> {
                        val b64 = (payload?.get("data_base64") as? JsonPrimitive)?.contentOrNull
                        if (!b64.isNullOrEmpty()) {
                            val pcm = Base64.getDecoder().decode(b64)
                            val mime = (payload["mime_type"] as? JsonPrimitive)?.contentOrNull
                            val rate = parseSampleRateHz(mime, defaultRate = 24_000)
                            _state.update { it.copy(phase = LiveVoicePhase.SPEAKING) }
                            audioEngine.enqueuePlayback(pcm, rate)
                        }
                    }

                    "adk_live_interrupted" -> {
                        audioEngine.flushPlayback()
                        _state.update { cur ->
                            val updatedCaptions = cur.captions.toMutableList()
                            val lastIdx = updatedCaptions.lastIndex
                            if (lastIdx >= 0 && updatedCaptions[lastIdx].speaker == "assistant" && !updatedCaptions[lastIdx].isFinal) {
                                updatedCaptions[lastIdx] = updatedCaptions[lastIdx].copy(isFinal = true)
                            }
                            cur.copy(
                                phase = LiveVoicePhase.LISTENING,
                                activeToolName = null,
                                interactionStatus = null,
                                captions = updatedCaptions,
                            )
                        }
                    }

                    "adk_live_interaction_status" -> {
                        val status = (payload?.get("interaction_status") as? JsonPrimitive)?.contentOrNull
                        _state.update { cur ->
                            val shouldListen = status == "IDLE" && cur.phase == LiveVoicePhase.SPEAKING
                            cur.copy(
                                interactionStatus = status,
                                phase = if (shouldListen) LiveVoicePhase.LISTENING else cur.phase,
                            )
                        }
                    }

                    "adk_live_turn_complete" -> {
                        val reason = (payload?.get("turn_complete_reason") as? JsonPrimitive)?.contentOrNull
                        _state.update { cur ->
                            val stillWorking = cur.interactionStatus == "IN_PROGRESS"
                            cur.copy(
                                phase = if (stillWorking) cur.phase else LiveVoicePhase.LISTENING,
                                activeToolName = if (stillWorking) cur.activeToolName else null,
                                interactionStatus = if (stillWorking) cur.interactionStatus else null,
                                lastTurnCompleteReason = reason ?: cur.lastTurnCompleteReason,
                            )
                        }
                    }

                    "adk_live_usage" -> {
                        if (payload != null) {
                            _state.update { it.copy(lastUsage = payload) }
                        }
                    }

                    "adk_live_video" -> {
                        if (payload != null) {
                            _state.update { it.copy(lastVideoFrame = payload) }
                        }
                    }

                    "adk_live_session_resumption" -> {
                        val handle = (payload?.get("new_handle") as? JsonPrimitive)?.contentOrNull
                            ?: (payload?.get("newHandle") as? JsonPrimitive)?.contentOrNull
                        if (!handle.isNullOrEmpty()) {
                            _state.update { it.copy(resumptionHandle = handle) }
                        }
                    }

                    "adk_live_go_away" -> {
                        _state.update { it.copy(goAwayWarning = true) }
                    }

                    "adk_live_error" -> {
                        val code = (payload?.get("error_code") as? JsonPrimitive)?.contentOrNull ?: "ADK_LIVE_ERROR"
                        val msgText = (payload?.get("error_message") as? JsonPrimitive)?.contentOrNull ?: "Live model error"
                        val isFatal = code.uppercase() in FATAL_LIVE_ADK_ERROR_CODES
                        if (isFatal) {
                            audioEngine.stopCapture()
                            audioEngine.flushPlayback()
                        }
                        _state.update {
                            it.copy(
                                phase = if (isFatal) LiveVoicePhase.ERROR else it.phase,
                                errorCode = code,
                                errorMessage = msgText,
                            )
                        }
                    }

                    "adk_live_input_transcription" -> {
                        applyCaptionUpdate(speaker = "user", payload = payload)
                    }

                    "adk_live_output_transcription" -> {
                        applyCaptionUpdate(speaker = "assistant", payload = payload)
                    }
                }
            }

            else -> Unit
        }
    }

    private fun applyCaptionUpdate(speaker: String, payload: JsonObject?) {
        if (payload == null) return
        val text = (payload["text"] as? JsonPrimitive)?.contentOrNull ?: return
        if (text.isEmpty()) return
        val isFinal = (payload["is_final"] as? JsonPrimitive)?.booleanOrNull
            ?: (payload["finished"] as? JsonPrimitive)?.booleanOrNull
            ?: false
        val updateMode = (payload["update_mode"] as? JsonPrimitive)?.contentOrNull ?: "append"

        _state.update { cur ->
            val list = cur.captions.toMutableList()
            val last = list.lastOrNull()
            if (last != null && last.speaker == speaker && !last.isFinal) {
                val mergedText = if (updateMode == "replace") text else (last.text + text)
                list[list.lastIndex] = last.copy(text = mergedText, isFinal = isFinal)
            } else {
                list.add(LiveCaptionEntry(speaker = speaker, text = text, isFinal = isFinal))
            }
            cur.copy(captions = list)
        }
    }

    fun sendText(text: String) {
        val lid = _state.value.liveId ?: return
        wsClient.liveInputText(liveId = lid, text = text)
    }

    fun sendImageFrame(jpegBytes: ByteArray, mimeType: String = "image/jpeg") {
        val lid = _state.value.liveId ?: return
        wsClient.liveInputImageFrame(liveId = lid, jpegBytes = jpegBytes, mimeType = mimeType)
    }

    fun updateState(stateDelta: JsonObject) {
        val lid = _state.value.liveId ?: return
        wsClient.liveInputStateDelta(liveId = lid, stateDelta = stateDelta)
    }

    fun startSpeaking() {
        val lid = _state.value.liveId ?: return
        wsClient.liveSignal(liveId = lid, activityStart = true)
    }

    fun stopSpeaking() {
        val lid = _state.value.liveId ?: return
        wsClient.liveSignal(liveId = lid, activityEnd = true)
    }

    fun setMuted(muted: Boolean) {
        audioEngine.setMuted(muted)
        _state.update { it.copy(isMuted = muted) }
    }

    fun toggleMute(): Boolean {
        val next = !audioEngine.isMuted.value
        setMuted(next)
        return next
    }

    fun setAudioRoute(route: LiveAudioRoute) {
        audioEngine.setAudioRoute(route)
        _state.update {
            it.copy(
                activeAudioRoute = audioEngine.activeAudioRoute.value,
                availableAudioRoutes = audioEngine.availableAudioRoutes.value,
            )
        }
    }

    fun bargeIn() {
        audioEngine.bargeIn()
        _state.update { it.copy(phase = LiveVoicePhase.LISTENING) }
    }

    fun stop() {
        stopping = true
        val lid = _state.value.liveId
        audioEngine.stopCapture()
        audioEngine.flushPlayback()
        val sent = if (lid != null) wsClient.liveStop(lid) else false
        if (lid == null || !sent) {
            _state.update {
                it.copy(
                    phase = LiveVoicePhase.STOPPED,
                    activeToolName = null,
                )
            }
        }
    }

    override fun close() {
        stop()
        collectJob?.cancel()
        audioCollectJob?.cancel()
        errorJob?.cancel()
        connectionStateJob?.cancel()
        muteStateJob?.cancel()
        routeStateJob?.cancel()
        availableRoutesJob?.cancel()
        collectJob = null
        audioCollectJob = null
        errorJob = null
        connectionStateJob = null
        muteStateJob = null
        routeStateJob = null
        availableRoutesJob = null
        audioEngine.close()
        wsClient.close()
        scope.cancel()
    }

    internal fun mergeResumptionHandle(
        runConfig: JsonObject?,
        resumptionHandle: String?,
    ): JsonObject? {
        val handle = resumptionHandle?.takeIf { it.isNotBlank() } ?: return runConfig
        val existingResumption = runConfig?.get("session_resumption") as? JsonObject
        val mergedResumption = if (existingResumption != null) {
            if (existingResumption.containsKey("handle")) {
                existingResumption
            } else {
                JsonObject(existingResumption + ("handle" to JsonPrimitive(handle)))
            }
        } else {
            buildJsonObject {
                put("handle", handle)
            }
        }
        return if (runConfig != null) {
            JsonObject(runConfig + ("session_resumption" to mergedResumption))
        } else {
            buildJsonObject {
                put("session_resumption", mergedResumption)
            }
        }
    }

    private fun parseSampleRateHz(mimeType: String?, defaultRate: Int): Int {
        if (mimeType.isNullOrBlank()) return defaultRate
        for (part in mimeType.lowercase().split(";").drop(1)) {
            val idx = part.indexOf('=')
            if (idx > 0 && part.substring(0, idx).trim() == "rate") {
                part.substring(idx + 1).trim().toIntOrNull()?.let { if (it > 0) return it }
            }
        }
        return defaultRate
    }
}
