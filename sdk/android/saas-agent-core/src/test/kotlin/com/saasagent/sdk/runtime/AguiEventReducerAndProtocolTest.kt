package com.saasagent.sdk.runtime

import com.saasagent.sdk.auth.InMemoryTokenStore
import com.saasagent.sdk.auth.TokenSession
import com.saasagent.sdk.SaasAgentClient
import com.saasagent.sdk.SaasAgentConfig
import com.saasagent.sdk.protocol.AguiEvent
import com.saasagent.sdk.protocol.AguiEventParser
import com.saasagent.sdk.transport.ConversationWebSocketClient
import com.saasagent.sdk.transport.WsServerMessage
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class AguiEventReducerAndProtocolTest {
    @Test
    fun reducesFullAgui10LifecycleReasoningSubagentA2uiStatePatchAndInterrupt() {
        val reducer = AguiEventReducer()

        val events = listOf(
            1L to """{"type":"RUN_STARTED","threadId":"conv-1","runId":"run-1"}""",
            2L to """{"type":"REASONING_START","messageId":"r-1"}""",
            3L to """{"type":"REASONING_MESSAGE_CONTENT","messageId":"r-1","delta":"Checking tools..."}""",
            4L to """{"type":"REASONING_END","messageId":"r-1"}""",
            5L to """{"type":"SUBAGENT_STARTED","subagentRunId":"sub-1","name":"researcher"}""",
            6L to """{"type":"ACTIVITY_SNAPSHOT","messageId":"act-1","activityType":"a2ui-surface","content":{"surfaceId":"s1","components":[]},"replace":true}""",
            7L to """{"type":"TOOL_CALL_START","toolCallId":"tc-1","toolCallName":"approve_transfer","parentMessageId":"m-1"}""",
            8L to """{"type":"TOOL_CALL_ARGS","toolCallId":"tc-1","delta":"{\"amount\":100}"}""",
            9L to """{"type":"TOOL_CALL_END","toolCallId":"tc-1"}""",
            10L to """{"type":"STATE_SNAPSHOT","snapshot":{"user:step":1,"user:tags":["a"]}}""",
            11L to """{"type":"STATE_DELTA","delta":[{"op":"replace","path":"/user:step","value":2},{"op":"add","path":"/user:tags/-","value":"b"}]}""",
            12L to """{"type":"TEXT_MESSAGE_START","messageId":"m-1","role":"assistant"}""",
            13L to """{"type":"TEXT_MESSAGE_CONTENT","messageId":"m-1","delta":"Please confirm."}""",
            14L to """{"type":"TEXT_MESSAGE_END","messageId":"m-1"}""",
            15L to """{"type":"SUBAGENT_FINISHED","subagentRunId":"sub-1"}""",
            16L to """{"type":"RUN_FINISHED","threadId":"conv-1","runId":"run-1","outcome":{"type":"interrupt","interrupts":[{"id":"int-1","reason":"human_approval","toolCallId":"tc-1"}]}}""",
        )

        for ((seq, raw) in events) {
            reducer.apply(seq, AguiEventParser.parse(raw))
        }

        val state = reducer.snapshot()
        assertEquals(RunPhase.INTERRUPTED, state.phase)
        assertEquals(16L, state.lastSeq)
        assertEquals("Checking tools...", state.reasoningMessages.single().text)
        assertTrue(state.reasoningMessages.single().isComplete)
        assertEquals("Please confirm.", state.messages.single().text)
        assertEquals("finished", state.subagents["sub-1"]?.status)
        assertEquals(1, state.a2uiSurfaces.size)
        assertEquals("2", state.sharedState.jsonObject["user:step"]?.jsonPrimitive?.content)
        assertEquals("int-1", state.interrupts.single().id)
        assertEquals("tc-1", state.interrupts.single().toolCallId)
        assertTrue(state.isAwaitingHumanApproval)
        assertTrue(!state.isAwaitingBackgroundTool)
    }

    @Test
    fun distinguishesBackgroundLroToolInterruptFromHumanApproval() {
        val reducer = AguiEventReducer()
        reducer.apply(1L, AguiEventParser.parse("""{"type":"RUN_STARTED","threadId":"c1","runId":"r1"}"""))
        reducer.apply(
            2L,
            AguiEventParser.parse(
                """{"type":"RUN_FINISHED","threadId":"c1","runId":"r1","outcome":{"type":"interrupt","interrupts":[{"id":"lro-1","reason":"long_running_tool","toolCallId":"tc-vid"}]}}""",
            ),
        )
        val state = reducer.snapshot()
        assertEquals(RunPhase.INTERRUPTED, state.phase)
        assertTrue(state.isAwaitingBackgroundTool)
        assertTrue(!state.isAwaitingHumanApproval)
    }

    @Test
    fun parsesUnknownEventAndWebSocketServerMessagesSafely() {
        val unknown = AguiEventParser.parse("""{"type":"FUTURE_AGUI_EVENT","foo":"bar"}""")
        assertTrue(unknown is AguiEvent.Unknown)

        val client = SaasAgentClient(
            SaasAgentConfig(
                baseUrl = "https://agent.example.com",
                tokenStore = InMemoryTokenStore(TokenSession("tok")),
            ),
        )
        val ws = ConversationWebSocketClient(client.httpClient, "conv-1")
        val liveEvt = ws.parseServerMessage(
            """{"type":"live_agui_event","live_id":"live_1","run_id":"run-9","seq":7,"event":{"type":"TEXT_MESSAGE_CHUNK","messageId":"m9","delta":"Hi"}}""",
        )
        assertTrue(liveEvt is WsServerMessage.LiveAguiEventMessage)
        val parsed = liveEvt as WsServerMessage.LiveAguiEventMessage
        assertEquals("live_1", parsed.liveId)
        assertEquals(7L, parsed.seq)
        assertTrue(parsed.event is AguiEvent.TextMessageChunk)
        assertTrue(!parsed.ephemeral)
        assertNull((unknown as AguiEvent.Unknown).subagentRunId)

        val liveStarted = ws.parseServerMessage(
            """{"type":"live_started","live_id":"live_1","run_id":"run-9","conversation_id":"conv-1","live_architecture":"cascade"}""",
        ) as WsServerMessage.LiveStarted
        assertEquals("cascade", liveStarted.liveArchitecture)

        val ephemeralAudio = ws.parseServerMessage(
            """{"type":"live_agui_event","live_id":"live_1","run_id":"run-9","seq":0,"ephemeral":true,"event":{"type":"CUSTOM","name":"adk_live_audio","value":{"mime_type":"audio/pcm;rate=24000","data_base64":"AAE="}}}""",
        ) as WsServerMessage.LiveAguiEventMessage
        assertEquals(0L, ephemeralAudio.seq)
        assertTrue(ephemeralAudio.ephemeral)

        val liveStopped = ws.parseServerMessage(
            """{"type":"live_stopped","live_id":"live_1","metrics":{"live_architecture":"cascade","duration_seconds":1.5,"audio_in_bytes":3200,"audio_out_bytes":4800,"audio_out_chunks":2}}""",
        ) as WsServerMessage.LiveStopped
        assertEquals("cascade", liveStopped.metrics?.get("live_architecture")?.jsonPrimitive?.content)

        val liveError = ws.parseServerMessage(
            """{"type":"live_error","live_id":"live_1","run_id":null,"code":"QUOTA_EXCEEDED","message":"User max concurrent live sessions limit exceeded"}""",
        ) as WsServerMessage.LiveError
        assertEquals("QUOTA_EXCEEDED", liveError.code)
        assertNull(liveError.runId)
    }
}
