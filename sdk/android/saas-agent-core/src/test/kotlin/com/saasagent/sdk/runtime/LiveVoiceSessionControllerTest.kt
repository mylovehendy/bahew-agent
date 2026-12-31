package com.saasagent.sdk.runtime

import com.saasagent.sdk.SaasAgentClient
import com.saasagent.sdk.SaasAgentConfig
import com.saasagent.sdk.auth.InMemoryTokenStore
import com.saasagent.sdk.auth.TokenSession
import com.saasagent.sdk.protocol.AguiEvent
import com.saasagent.sdk.transport.ConversationWebSocketClient
import com.saasagent.sdk.transport.LiveAudioBinaryFrame
import com.saasagent.sdk.transport.WsServerMessage
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.test.UnconfinedTestDispatcher
import kotlinx.coroutines.test.runTest
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.Base64
import kotlin.math.PI
import kotlin.math.sin

@OptIn(ExperimentalCoroutinesApi::class)
class LiveVoiceSessionControllerTest {

    private class FakeAudioEngine : LiveAudioEngine {
        var startedLiveId: String? = null
        var startedBinary: Boolean? = null
        var stopCount: Int = 0
        var flushCount: Int = 0
        var bargeInCount: Int = 0
        var startCaptureFailure: Throwable? = null
        val playedChunks: MutableList<Pair<ByteArray, Int>> = mutableListOf()

        val mutableMuted = MutableStateFlow(false)
        override val isMuted: StateFlow<Boolean> = mutableMuted.asStateFlow()

        val mutableActiveRoute = MutableStateFlow(LiveAudioRoute.SPEAKER)
        override val activeAudioRoute: StateFlow<LiveAudioRoute> = mutableActiveRoute.asStateFlow()

        val mutableAvailableRoutes = MutableStateFlow(setOf(LiveAudioRoute.SPEAKER, LiveAudioRoute.EARPIECE))
        override val availableAudioRoutes: StateFlow<Set<LiveAudioRoute>> = mutableAvailableRoutes.asStateFlow()

        val mutableInputLevel = MutableStateFlow(0f)
        override val inputAudioLevel: StateFlow<Float> = mutableInputLevel.asStateFlow()

        val mutableOutputLevel = MutableStateFlow(0f)
        override val outputAudioLevel: StateFlow<Float> = mutableOutputLevel.asStateFlow()

        override fun startCapture(liveId: String, useBinaryTransport: Boolean) {
            startCaptureFailure?.let { throw it }
            startedLiveId = liveId
            startedBinary = useBinaryTransport
        }

        override fun enqueuePlayback(pcm16Bytes: ByteArray, sampleRateHz: Int) {
            playedChunks.add(pcm16Bytes to sampleRateHz)
        }

        override fun flushPlayback() {
            flushCount += 1
            playedChunks.clear()
        }

        override fun stopCapture() {
            stopCount += 1
        }

        override fun bargeIn() {
            flushPlayback()
            bargeInCount += 1
        }

        override fun setMuted(muted: Boolean) {
            mutableMuted.value = muted
            if (muted) mutableInputLevel.value = 0f
        }

        override fun setAudioRoute(route: LiveAudioRoute) {
            mutableActiveRoute.value = route
        }

        override fun close() {
            stopCapture()
        }
    }

    @Test
    fun binaryAudioFrameCodecRoundTripsAccurately() {
        val pcm = byteArrayOf(1, 2, 3, 4, 5, 6)
        val encoded = LiveAudioBinaryFrame.encode(
            kind = LiveAudioBinaryFrame.KIND_CLIENT_AUDIO,
            sampleRateHz = 16_000,
            liveId = "live_bin_42",
            pcmBytes = pcm,
        )
        val decoded = LiveAudioBinaryFrame.decode(encoded)
        assertEquals(LiveAudioBinaryFrame.KIND_CLIENT_AUDIO, decoded.kind)
        assertEquals(16_000, decoded.sampleRateHz)
        assertEquals("live_bin_42", decoded.liveId)
        assertArrayEquals(pcm, decoded.pcmBytes)

        val client = SaasAgentClient(
            SaasAgentConfig(
                baseUrl = "https://agent.example.com",
                tokenStore = InMemoryTokenStore(TokenSession("tok")),
            ),
        )
        val ws = ConversationWebSocketClient(client.httpClient, "conv-1")
        val parsedMsg = ws.parseBinaryMessage(encoded) as WsServerMessage.LiveAudioFrame
        assertEquals("live_bin_42", parsedMsg.liveId)
        assertEquals(16_000, parsedMsg.sampleRateHz)
        assertArrayEquals(pcm, parsedMsg.pcmBytes)
    }

    @Test
    fun controllerHandlesBinaryAndJsonAudioBargeInCaptionsToolsAndMetrics() = runTest(UnconfinedTestDispatcher()) {
        val client = SaasAgentClient(
            SaasAgentConfig(
                baseUrl = "https://agent.example.com",
                tokenStore = InMemoryTokenStore(TokenSession("tok")),
            ),
        )
        val ws = ConversationWebSocketClient(client.httpClient, "conv-1")
        val fakeAudio = FakeAudioEngine()
        val controller = LiveVoiceSessionController(
            wsClient = ws,
            audioEngine = fakeAudio,
            preferBinaryAudio = true,
            scope = kotlinx.coroutines.CoroutineScope(UnconfinedTestDispatcher(testScheduler)),
        )

        // 1. LiveStarted negotiates binary transport and starts capture
        controller.handleServerMessage(
            WsServerMessage.LiveStarted(
                liveId = "live_1",
                runId = "run_1",
                conversationId = "conv-1",
                liveArchitecture = "qwen_realtime",
                audioTransport = "binary",
            ),
        )
        assertEquals("live_1", fakeAudio.startedLiveId)
        assertEquals(true, fakeAudio.startedBinary)
        assertEquals(LiveVoicePhase.LISTENING, controller.state.value.phase)

        // 2. Unified replace captions (Cascade/interim) & append captions
        controller.handleServerMessage(
            WsServerMessage.LiveAguiEventMessage(
                liveId = "live_1",
                runId = "run_1",
                seq = 0L,
                ephemeral = true,
                event = AguiEvent.Custom(
                    name = "adk_live_input_transcription",
                    value = buildJsonObject {
                        put("text", "Hello")
                        put("is_final", false)
                        put("update_mode", "replace")
                    },
                ),
            ),
        )
        controller.handleServerMessage(
            WsServerMessage.LiveAguiEventMessage(
                liveId = "live_1",
                runId = "run_1",
                seq = 1L,
                event = AguiEvent.Custom(
                    name = "adk_live_input_transcription",
                    value = buildJsonObject {
                        put("text", "Hello Hangzhou")
                        put("is_final", true)
                        put("update_mode", "replace")
                    },
                ),
            ),
        )
        assertEquals(1, controller.state.value.captions.size)
        assertEquals("Hello Hangzhou", controller.state.value.captions.single().text)
        assertTrue(controller.state.value.captions.single().isFinal)

        // 3. Tool call indicator
        controller.handleServerMessage(
            WsServerMessage.LiveAguiEventMessage(
                liveId = "live_1",
                runId = "run_1",
                seq = 2L,
                event = AguiEvent.ToolCallStart(toolCallId = "tc1", toolCallName = "get_weather"),
            ),
        )
        assertEquals(LiveVoicePhase.TOOL_RUNNING, controller.state.value.phase)
        assertEquals("get_weather", controller.state.value.activeToolName)

        // 4. Binary audio frame playback
        controller.handleServerMessage(
            WsServerMessage.LiveAudioFrame(
                liveId = "live_1",
                sampleRateHz = 24_000,
                pcmBytes = byteArrayOf(9, 8, 7),
            ),
        )
        assertEquals(LiveVoicePhase.SPEAKING, controller.state.value.phase)
        assertEquals(1, fakeAudio.playedChunks.size)

        // 5. Barge-in flushes playback automatically and returns to LISTENING
        controller.handleServerMessage(
            WsServerMessage.LiveAguiEventMessage(
                liveId = "live_1",
                runId = "run_1",
                seq = 3L,
                event = AguiEvent.Custom(name = "adk_live_interrupted"),
            ),
        )
        assertEquals(1, fakeAudio.flushCount)
        assertEquals(0, fakeAudio.playedChunks.size)
        assertEquals(LiveVoicePhase.LISTENING, controller.state.value.phase)

        // 6. JSON fallback adk_live_audio also plays back
        val b64 = Base64.getEncoder().encodeToString(byteArrayOf(4, 5, 6))
        controller.handleServerMessage(
            WsServerMessage.LiveAguiEventMessage(
                liveId = "live_1",
                runId = "run_1",
                seq = 0L,
                ephemeral = true,
                event = AguiEvent.Custom(
                    name = "adk_live_audio",
                    value = buildJsonObject {
                        put("mime_type", "audio/pcm;rate=24000")
                        put("data_base64", b64)
                    },
                ),
            ),
        )
        assertEquals(1, fakeAudio.playedChunks.size)
        assertEquals(24_000, fakeAudio.playedChunks.single().second)

        // 8. Speech-to-speech partial append + final replace caption deduplication + barge-in caption finalize
        controller.handleServerMessage(
            WsServerMessage.LiveAguiEventMessage(
                liveId = "live_1",
                runId = "run_1",
                seq = 0L,
                ephemeral = true,
                event = AguiEvent.Custom(
                    name = "adk_live_output_transcription",
                    value = buildJsonObject {
                        put("text", "Hello")
                        put("is_final", false)
                        put("update_mode", "append")
                    },
                ),
            ),
        )
        controller.handleServerMessage(
            WsServerMessage.LiveAguiEventMessage(
                liveId = "live_1",
                runId = "run_1",
                seq = 0L,
                ephemeral = true,
                event = AguiEvent.Custom(
                    name = "adk_live_output_transcription",
                    value = buildJsonObject {
                        put("text", " world")
                        put("is_final", false)
                        put("update_mode", "append")
                    },
                ),
            ),
        )
        controller.handleServerMessage(
            WsServerMessage.LiveAguiEventMessage(
                liveId = "live_1",
                runId = "run_1",
                seq = 4L,
                ephemeral = false,
                event = AguiEvent.Custom(
                    name = "adk_live_output_transcription",
                    value = buildJsonObject {
                        put("text", "Hello world")
                        put("is_final", true)
                        put("update_mode", "replace")
                    },
                ),
            ),
        )
        assertEquals("Hello world", controller.state.value.captions.last().text)
        assertTrue(controller.state.value.captions.last().isFinal)

        // Open assistant caption finalized on barge-in
        controller.handleServerMessage(
            WsServerMessage.LiveAguiEventMessage(
                liveId = "live_1",
                runId = "run_1",
                seq = 0L,
                ephemeral = true,
                event = AguiEvent.Custom(
                    name = "adk_live_output_transcription",
                    value = buildJsonObject {
                        put("text", "Partial reply...")
                        put("is_final", false)
                        put("update_mode", "append")
                    },
                ),
            ),
        )
        controller.handleServerMessage(
            WsServerMessage.LiveAguiEventMessage(
                liveId = "live_1",
                runId = "run_1",
                seq = 5L,
                event = AguiEvent.Custom(name = "adk_live_interrupted"),
            ),
        )
        assertTrue(controller.state.value.captions.last().isFinal)

        // 9. InteractionStatus IN_PROGRESS keeps SPEAKING across turn_complete, IDLE returns to LISTENING
        controller.handleServerMessage(
            WsServerMessage.LiveAudioFrame(
                liveId = "live_1",
                sampleRateHz = 24_000,
                pcmBytes = byteArrayOf(1, 2, 3),
            ),
        )
        controller.handleServerMessage(
            WsServerMessage.LiveAguiEventMessage(
                liveId = "live_1",
                runId = "run_1",
                seq = 6L,
                event = AguiEvent.Custom(
                    name = "adk_live_interaction_status",
                    value = buildJsonObject { put("interaction_status", "IN_PROGRESS") },
                ),
            ),
        )
        controller.handleServerMessage(
            WsServerMessage.LiveAguiEventMessage(
                liveId = "live_1",
                runId = "run_1",
                seq = 7L,
                event = AguiEvent.Custom(name = "adk_live_turn_complete"),
            ),
        )
        assertEquals(LiveVoicePhase.SPEAKING, controller.state.value.phase)
        controller.handleServerMessage(
            WsServerMessage.LiveAguiEventMessage(
                liveId = "live_1",
                runId = "run_1",
                seq = 8L,
                event = AguiEvent.Custom(
                    name = "adk_live_interaction_status",
                    value = buildJsonObject { put("interaction_status", "IDLE") },
                ),
            ),
        )
        assertEquals(LiveVoicePhase.LISTENING, controller.state.value.phase)

        // 10. Session resumption & GoAway & transient vs fatal adk_live_error
        controller.handleServerMessage(
            WsServerMessage.LiveAguiEventMessage(
                liveId = "live_1",
                runId = "run_1",
                seq = 9L,
                event = AguiEvent.Custom(
                    name = "adk_live_session_resumption",
                    value = buildJsonObject { put("new_handle", "resump_tok_99") },
                ),
            ),
        )
        controller.handleServerMessage(
            WsServerMessage.LiveAguiEventMessage(
                liveId = "live_1",
                runId = "run_1",
                seq = 10L,
                event = AguiEvent.Custom(name = "adk_live_go_away"),
            ),
        )
        assertEquals("resump_tok_99", controller.state.value.resumptionHandle)
        assertTrue(controller.state.value.goAwayWarning)

        controller.handleServerMessage(
            WsServerMessage.LiveAguiEventMessage(
                liveId = "live_1",
                runId = "run_1",
                seq = 11L,
                event = AguiEvent.Custom(
                    name = "adk_live_error",
                    value = buildJsonObject {
                        put("error_code", "UNAVAILABLE")
                        put("error_message", "Transient blip")
                    },
                ),
            ),
        )
        assertEquals(LiveVoicePhase.LISTENING, controller.state.value.phase)

        controller.handleServerMessage(
            WsServerMessage.LiveAguiEventMessage(
                liveId = "live_1",
                runId = "run_1",
                seq = 12L,
                event = AguiEvent.Custom(
                    name = "adk_live_error",
                    value = buildJsonObject {
                        put("error_code", "SAFETY")
                        put("error_message", "Blocked")
                    },
                ),
            ),
        )
        assertEquals(LiveVoicePhase.ERROR, controller.state.value.phase)

        controller.handleServerMessage(
            WsServerMessage.LiveAguiEventMessage(
                liveId = "live_1",
                runId = "run_1",
                seq = 13L,
                event = AguiEvent.Custom(
                    name = "adk_live_turn_complete",
                    value = buildJsonObject {
                        put("turn_complete", true)
                        put("turn_complete_reason", "RESPONSE_REJECTED")
                    },
                ),
            ),
        )
        controller.handleServerMessage(
            WsServerMessage.LiveAguiEventMessage(
                liveId = "live_1",
                runId = "run_1",
                seq = 14L,
                ephemeral = true,
                event = AguiEvent.Custom(
                    name = "adk_live_usage",
                    value = buildJsonObject {
                        put("prompt_tokens", 80)
                        put("output_tokens", 40)
                        put("total_tokens", 120)
                    },
                ),
            ),
        )
        controller.handleServerMessage(
            WsServerMessage.LiveAguiEventMessage(
                liveId = "live_1",
                runId = "run_1",
                seq = 15L,
                ephemeral = true,
                event = AguiEvent.Custom(
                    name = "adk_live_video",
                    value = buildJsonObject {
                        put("mime_type", "video/mp4")
                        put("data_base64", "AAAA")
                    },
                ),
            ),
        )
        assertEquals("RESPONSE_REJECTED", controller.state.value.lastTurnCompleteReason)
        assertEquals("120", (controller.state.value.lastUsage?.get("total_tokens") as? JsonPrimitive)?.content)
        assertEquals("video/mp4", (controller.state.value.lastVideoFrame?.get("mime_type") as? JsonPrimitive)?.content)
        assertEquals("SAFETY", controller.state.value.errorCode)

        // 11. Convenience helpers (no active WS returns false safely without throwing)
        controller.sendImageFrame(byteArrayOf(0xFF.toByte(), 0xD8.toByte()))
        controller.updateState(buildJsonObject { put("user:mood", "focused") })
        controller.startSpeaking()
        controller.stopSpeaking()

        // 12. LiveStopped settles metrics and stops capture
        controller.handleServerMessage(
            WsServerMessage.LiveStopped(
                liveId = "live_1",
                metrics = buildJsonObject { put("audio_in_bytes", 1024) },
            ),
        )
        assertEquals(LiveVoicePhase.STOPPED, controller.state.value.phase)
        assertEquals("1024", (controller.state.value.metrics?.get("audio_in_bytes") as? JsonPrimitive)?.content)
        assertTrue(fakeAudio.stopCount >= 1)

        // 13. LiveError transitions to ERROR
        controller.handleServerMessage(
            WsServerMessage.LiveError(
                liveId = "live_1",
                runId = "run_1",
                code = "LIVE_IDLE_TIMEOUT",
                message = "Idle timeout",
            ),
        )
        assertEquals(LiveVoicePhase.ERROR, controller.state.value.phase)
        assertEquals("LIVE_IDLE_TIMEOUT", controller.state.value.errorCode)
    }

    @Test
    fun pcmAudioMeterComputesRmsUiLevelSmoothingAndDecay() {
        val silence = ByteArray(640)
        assertEquals(0f, PcmAudioMeter.computeRmsNormalized(silence), 1e-6f)
        assertEquals(0f, PcmAudioMeter.computeUiLevel(silence), 1e-6f)

        // Generate 440 Hz sine wave at 50% full scale (16kHz, 40ms -> 640 samples)
        val samples = 640
        val sinePcm = ByteArray(samples * 2)
        for (i in 0 until samples) {
            val s = (sin(2.0 * PI * 440.0 * i / 16_000.0) * 16384.0).toInt().toShort()
            sinePcm[i * 2] = (s.toInt() and 0xFF).toByte()
            sinePcm[i * 2 + 1] = ((s.toInt() ushr 8) and 0xFF).toByte()
        }

        val rms = PcmAudioMeter.computeRmsNormalized(sinePcm)
        // Expected RMS of 0.5 * sin = 0.5 / sqrt(2) ~= 0.35355
        assertEquals(0.35355f, rms, 0.01f)

        val attackLevel = PcmAudioMeter.computeUiLevel(sinePcm, previousLevel = 0f)
        assertTrue("Expected attack level in (0.4, 1.0], got $attackLevel", attackLevel in 0.4f..1f)

        val releaseLevel = PcmAudioMeter.computeUiLevel(silence, previousLevel = attackLevel)
        assertTrue("Expected release level to drop smoothly below attack", releaseLevel < attackLevel && releaseLevel > 0f)

        var decayed = attackLevel
        repeat(10) {
            decayed = PcmAudioMeter.decayUiLevel(decayed)
        }
        assertEquals(0f, decayed, 1e-6f)
    }

    @Test
    fun controllerSupportsSoftMuteAudioRoutesLevelsErrorsAndResumptionMerge() = runTest(UnconfinedTestDispatcher()) {
        val client = SaasAgentClient(
            SaasAgentConfig(
                baseUrl = "https://agent.example.com",
                tokenStore = InMemoryTokenStore(TokenSession("tok")),
            ),
        )
        val ws = ConversationWebSocketClient(client.httpClient, "conv-2")
        val fakeAudio = FakeAudioEngine()
        val controller = LiveVoiceSessionController(
            wsClient = ws,
            audioEngine = fakeAudio,
            preferBinaryAudio = true,
            scope = CoroutineScope(UnconfinedTestDispatcher(testScheduler)),
        )
        controller.attachObserversForTesting()

        try {
            // Soft mute & toggle sync without stopping capture
            assertFalse(controller.state.value.isMuted)
            controller.setMuted(true)
            assertTrue(controller.isMuted.value)
            assertTrue(controller.state.value.isMuted)
            val toggled = controller.toggleMute()
            assertFalse(toggled)
            assertFalse(controller.state.value.isMuted)

            // Route switching & hardware hot-plug sync
            controller.setAudioRoute(LiveAudioRoute.EARPIECE)
            assertEquals(LiveAudioRoute.EARPIECE, controller.activeAudioRoute.value)
            assertEquals(LiveAudioRoute.EARPIECE, controller.state.value.activeAudioRoute)

            fakeAudio.mutableAvailableRoutes.value = setOf(
                LiveAudioRoute.SPEAKER,
                LiveAudioRoute.EARPIECE,
                LiveAudioRoute.BLUETOOTH,
            )
            fakeAudio.mutableActiveRoute.value = LiveAudioRoute.BLUETOOTH
            assertTrue(LiveAudioRoute.BLUETOOTH in controller.state.value.availableAudioRoutes)
            assertEquals(LiveAudioRoute.BLUETOOTH, controller.state.value.activeAudioRoute)

            // Direct RMS level delegation stays outside LiveVoiceUiState
            fakeAudio.mutableInputLevel.value = 0.63f
            fakeAudio.mutableOutputLevel.value = 0.42f
            assertEquals(0.63f, controller.inputAudioLevel.value, 1e-4f)
            assertEquals(0.42f, controller.outputAudioLevel.value, 1e-4f)

            // Audio permission failure surfaces AUDIO_PERMISSION_DENIED instead of crashing
            fakeAudio.startCaptureFailure = SecurityException("RECORD_AUDIO denied")
            controller.handleServerMessage(
                WsServerMessage.LiveStarted(
                    liveId = "live_perm",
                    runId = "run_perm",
                    conversationId = "conv-2",
                ),
            )
            assertEquals(LiveVoicePhase.ERROR, controller.state.value.phase)
            assertEquals("AUDIO_PERMISSION_DENIED", controller.state.value.errorCode)

            // Generic capture failure surfaces AUDIO_CAPTURE_ERROR
            fakeAudio.startCaptureFailure = IllegalStateException("AudioRecord init failed")
            controller.handleServerMessage(
                WsServerMessage.LiveStarted(
                    liveId = "live_err",
                    runId = "run_err",
                    conversationId = "conv-2",
                ),
            )
            assertEquals(LiveVoicePhase.ERROR, controller.state.value.phase)
            assertEquals("AUDIO_CAPTURE_ERROR", controller.state.value.errorCode)

            // stop() without an active WS connection settles immediately to STOPPED
            controller.stop()
            assertEquals(LiveVoicePhase.STOPPED, controller.state.value.phase)

            // Unexpected close while active transitions to WS_CLOSED_UNEXPECTEDLY
            fakeAudio.startCaptureFailure = null
            controller.handleServerMessage(
                WsServerMessage.LiveStarted(
                    liveId = "live_ok",
                    runId = "run_ok",
                    conversationId = "conv-2",
                ),
            )
            assertEquals(LiveVoicePhase.LISTENING, controller.state.value.phase)
            // Resumption handle merge preserves existing runConfig keys
            val merged = controller.mergeResumptionHandle(
                runConfig = buildJsonObject { put("response_modalities", "AUDIO") },
                resumptionHandle = "rh_abc123",
            )
            assertEquals("AUDIO", (merged?.get("response_modalities") as? JsonPrimitive)?.content)
            assertEquals(
                "rh_abc123",
                ((merged?.get("session_resumption") as? JsonObject)?.get("handle") as? JsonPrimitive)?.content,
            )

            // Preserve explicit handle if caller already passed one
            val preserved = controller.mergeResumptionHandle(
                runConfig = buildJsonObject {
                    put("session_resumption", buildJsonObject { put("handle", "explicit_handle") })
                },
                resumptionHandle = "rh_ignored",
            )
            assertEquals(
                "explicit_handle",
                ((preserved?.get("session_resumption") as? JsonObject)?.get("handle") as? JsonPrimitive)?.content,
            )
        } finally {
            controller.close()
        }
    }
}
