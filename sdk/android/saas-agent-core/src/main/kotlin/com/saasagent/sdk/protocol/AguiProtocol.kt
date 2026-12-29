@file:OptIn(kotlinx.serialization.ExperimentalSerializationApi::class)

package com.saasagent.sdk.protocol

import kotlinx.serialization.EncodeDefault
import kotlinx.serialization.ExperimentalSerializationApi
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.decodeFromJsonElement
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.longOrNull

@OptIn(ExperimentalSerializationApi::class)
val SaasAgentJson: Json = Json {
    ignoreUnknownKeys = true
    encodeDefaults = false
    explicitNulls = false
    isLenient = true
}

// --- AG-UI 1.0 Input Models ---

@Serializable
data class RunAgentInput(
    val threadId: String,
    val runId: String,
    val protocolVersion: String? = "1.0",
    val parentRunId: String? = null,
    val state: JsonElement? = null,
    val messages: List<JsonObject> = emptyList(),
    val tools: List<AguiTool> = emptyList(),
    val context: List<AguiContext> = emptyList(),
    val forwardedProps: JsonObject? = null,
    val resume: List<JsonObject>? = null,
)

@Serializable
data class AguiTool(
    val name: String,
    val description: String,
    val parameters: JsonObject,
)

@Serializable
data class AguiContext(
    val description: String,
    val value: String,
)

@Serializable
data class BinaryInputContent(
    @EncodeDefault(EncodeDefault.Mode.ALWAYS)
    val type: String = "binary",
    val mimeType: String,
    val id: String? = null,
    val url: String? = null,
    val data: String? = null,
    val filename: String? = null,
)

// --- AG-UI 1.0 Event Models ---

@Serializable
data class AguiInterrupt(
    val id: String,
    val reason: String,
    val message: String? = null,
    val toolCallId: String? = null,
    val responseSchema: JsonObject? = null,
    val expiresAt: String? = null,
    val subagentRunId: String? = null,
    val metadata: JsonObject? = null,
)

@Serializable
data class AguiTokenUsage(
    val provider: String? = null,
    val model: String? = null,
    val inputTokens: Long? = null,
    val outputTokens: Long? = null,
    val totalTokens: Long? = null,
    val reasoningTokens: Long? = null,
    val cachedInputTokens: Long? = null,
    val cacheWriteInputTokens: Long? = null,
)

@Serializable
data class RunFinishedOutcome(
    val type: String,
    val interrupts: List<AguiInterrupt> = emptyList(),
    val result: JsonElement? = null,
    val reason: String? = null,
)

@Serializable
data class JsonPatchOperation(
    val op: String,
    val path: String,
    val value: JsonElement? = null,
    val from: String? = null,
)

/**
 * Strongly-typed AG-UI 1.0 event hierarchy aligned with `ag_ui.core` and `saasagent` extensions.
 */
sealed interface AguiEvent {
    val type: String
    val timestamp: Long?
    val subagentRunId: String?

    data class RunStarted(
        override val type: String = "RUN_STARTED",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val threadId: String,
        val runId: String,
        val parentRunId: String? = null,
    ) : AguiEvent

    data class RunFinished(
        override val type: String = "RUN_FINISHED",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val threadId: String,
        val runId: String,
        val result: JsonElement? = null,
        val outcome: RunFinishedOutcome? = null,
        val usage: List<AguiTokenUsage> = emptyList(),
    ) : AguiEvent

    data class RunError(
        override val type: String = "RUN_ERROR",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val message: String,
        val code: String? = null,
    ) : AguiEvent

    data class StepStarted(
        override val type: String = "STEP_STARTED",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val stepName: String,
    ) : AguiEvent

    data class StepFinished(
        override val type: String = "STEP_FINISHED",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val stepName: String,
    ) : AguiEvent

    data class TextMessageStart(
        override val type: String = "TEXT_MESSAGE_START",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val messageId: String,
        val role: String = "assistant",
        val name: String? = null,
    ) : AguiEvent

    data class TextMessageContent(
        override val type: String = "TEXT_MESSAGE_CONTENT",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val messageId: String,
        val delta: String,
    ) : AguiEvent

    data class TextMessageEnd(
        override val type: String = "TEXT_MESSAGE_END",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val messageId: String,
    ) : AguiEvent

    data class TextMessageChunk(
        override val type: String = "TEXT_MESSAGE_CHUNK",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val messageId: String? = null,
        val role: String? = null,
        val delta: String? = null,
    ) : AguiEvent

    data class ReasoningStart(
        override val type: String = "REASONING_START",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val messageId: String,
    ) : AguiEvent

    data class ReasoningMessageStart(
        override val type: String = "REASONING_MESSAGE_START",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val messageId: String,
        val role: String = "reasoning",
    ) : AguiEvent

    data class ReasoningMessageContent(
        override val type: String = "REASONING_MESSAGE_CONTENT",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val messageId: String,
        val delta: String,
    ) : AguiEvent

    data class ReasoningMessageEnd(
        override val type: String = "REASONING_MESSAGE_END",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val messageId: String,
    ) : AguiEvent

    data class ReasoningMessageChunk(
        override val type: String = "REASONING_MESSAGE_CHUNK",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val messageId: String? = null,
        val delta: String? = null,
    ) : AguiEvent

    data class ReasoningEnd(
        override val type: String = "REASONING_END",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val messageId: String,
    ) : AguiEvent

    data class ReasoningEncryptedValue(
        override val type: String = "REASONING_ENCRYPTED_VALUE",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val subtype: String,
        val entityId: String,
        val encryptedValue: String,
    ) : AguiEvent

    data class ToolCallStart(
        override val type: String = "TOOL_CALL_START",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val toolCallId: String,
        val toolCallName: String,
        val parentMessageId: String? = null,
    ) : AguiEvent

    data class ToolCallArgs(
        override val type: String = "TOOL_CALL_ARGS",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val toolCallId: String,
        val delta: String,
    ) : AguiEvent

    data class ToolCallEnd(
        override val type: String = "TOOL_CALL_END",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val toolCallId: String,
    ) : AguiEvent

    data class ToolCallResult(
        override val type: String = "TOOL_CALL_RESULT",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val messageId: String,
        val toolCallId: String,
        val content: JsonElement,
        val role: String? = "tool",
    ) : AguiEvent

    data class StateSnapshot(
        override val type: String = "STATE_SNAPSHOT",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val snapshot: JsonElement,
    ) : AguiEvent

    data class StateDelta(
        override val type: String = "STATE_DELTA",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val delta: List<JsonPatchOperation>,
    ) : AguiEvent

    data class MessagesSnapshot(
        override val type: String = "MESSAGES_SNAPSHOT",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val messages: List<JsonObject>,
    ) : AguiEvent

    data class ActivitySnapshot(
        override val type: String = "ACTIVITY_SNAPSHOT",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val messageId: String,
        val activityType: String,
        val content: JsonObject,
        val replace: Boolean = true,
    ) : AguiEvent

    data class ActivityDelta(
        override val type: String = "ACTIVITY_DELTA",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val messageId: String,
        val activityType: String,
        val patch: List<JsonPatchOperation>,
    ) : AguiEvent

    data class SubagentStarted(
        override val type: String = "SUBAGENT_STARTED",
        override val timestamp: Long? = null,
        override val subagentRunId: String,
        val name: String,
        val description: String? = null,
        val parentSubagentRunId: String? = null,
    ) : AguiEvent

    data class SubagentFinished(
        override val type: String = "SUBAGENT_FINISHED",
        override val timestamp: Long? = null,
        override val subagentRunId: String,
        val result: JsonElement? = null,
        val outcome: JsonObject? = null,
    ) : AguiEvent

    data class SubagentError(
        override val type: String = "SUBAGENT_ERROR",
        override val timestamp: Long? = null,
        override val subagentRunId: String,
        val message: String,
        val code: String? = null,
    ) : AguiEvent

    data class Custom(
        override val type: String = "CUSTOM",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val name: String,
        val value: JsonElement? = null,
    ) : AguiEvent

    data class Raw(
        override val type: String = "RAW",
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val event: JsonElement,
        val source: String? = null,
    ) : AguiEvent

    data class Unknown(
        override val type: String,
        override val timestamp: Long? = null,
        override val subagentRunId: String? = null,
        val raw: JsonObject,
    ) : AguiEvent
}

data class AguiSseFrame(
    val seq: Long?,
    val event: AguiEvent,
    val rawJson: String,
)

object AguiEventParser {
    fun parse(rawJson: String): AguiEvent {
        val obj = SaasAgentJson.parseToJsonElement(rawJson).jsonObject
        return parse(obj)
    }

    fun parse(obj: JsonObject): AguiEvent {
        val type = obj.str("type") ?: "UNKNOWN"
        val ts = obj["timestamp"]?.jsonPrimitive?.longOrNull
        val subId = obj.str("subagentRunId")

        return when (type) {
            "RUN_STARTED" -> AguiEvent.RunStarted(
                timestamp = ts,
                subagentRunId = subId,
                threadId = obj.str("threadId").orEmpty(),
                runId = obj.str("runId").orEmpty(),
                parentRunId = obj.str("parentRunId"),
            )

            "RUN_FINISHED" -> {
                val outcomeEl = obj["outcome"]
                val outcome = when {
                    outcomeEl is JsonObject -> SaasAgentJson.decodeFromJsonElement<RunFinishedOutcome>(outcomeEl)
                    outcomeEl is JsonPrimitive && outcomeEl.isString -> RunFinishedOutcome(type = outcomeEl.content)
                    else -> null
                }
                val usage = (obj["usage"] as? JsonArray)?.mapNotNull { el ->
                    runCatching { SaasAgentJson.decodeFromJsonElement<AguiTokenUsage>(el) }.getOrNull()
                } ?: emptyList()
                AguiEvent.RunFinished(
                    timestamp = ts,
                    subagentRunId = subId,
                    threadId = obj.str("threadId").orEmpty(),
                    runId = obj.str("runId").orEmpty(),
                    result = obj["result"],
                    outcome = outcome,
                    usage = usage,
                )
            }

            "RUN_ERROR" -> AguiEvent.RunError(
                timestamp = ts,
                subagentRunId = subId,
                message = obj.str("message") ?: "Run failed",
                code = obj.str("code"),
            )

            "STEP_STARTED" -> AguiEvent.StepStarted(
                timestamp = ts,
                subagentRunId = subId,
                stepName = obj.str("stepName").orEmpty(),
            )

            "STEP_FINISHED" -> AguiEvent.StepFinished(
                timestamp = ts,
                subagentRunId = subId,
                stepName = obj.str("stepName").orEmpty(),
            )

            "TEXT_MESSAGE_START" -> AguiEvent.TextMessageStart(
                timestamp = ts,
                subagentRunId = subId,
                messageId = obj.str("messageId").orEmpty(),
                role = obj.str("role") ?: "assistant",
                name = obj.str("name"),
            )

            "TEXT_MESSAGE_CONTENT" -> AguiEvent.TextMessageContent(
                timestamp = ts,
                subagentRunId = subId,
                messageId = obj.str("messageId").orEmpty(),
                delta = obj.str("delta").orEmpty(),
            )

            "TEXT_MESSAGE_END" -> AguiEvent.TextMessageEnd(
                timestamp = ts,
                subagentRunId = subId,
                messageId = obj.str("messageId").orEmpty(),
            )

            "TEXT_MESSAGE_CHUNK" -> AguiEvent.TextMessageChunk(
                timestamp = ts,
                subagentRunId = subId,
                messageId = obj.str("messageId"),
                role = obj.str("role"),
                delta = obj.str("delta"),
            )

            "REASONING_START" -> AguiEvent.ReasoningStart(
                timestamp = ts,
                subagentRunId = subId,
                messageId = obj.str("messageId").orEmpty(),
            )

            "REASONING_MESSAGE_START" -> AguiEvent.ReasoningMessageStart(
                timestamp = ts,
                subagentRunId = subId,
                messageId = obj.str("messageId").orEmpty(),
                role = obj.str("role") ?: "reasoning",
            )

            "REASONING_MESSAGE_CONTENT" -> AguiEvent.ReasoningMessageContent(
                timestamp = ts,
                subagentRunId = subId,
                messageId = obj.str("messageId").orEmpty(),
                delta = obj.str("delta").orEmpty(),
            )

            "REASONING_MESSAGE_END" -> AguiEvent.ReasoningMessageEnd(
                timestamp = ts,
                subagentRunId = subId,
                messageId = obj.str("messageId").orEmpty(),
            )

            "REASONING_MESSAGE_CHUNK" -> AguiEvent.ReasoningMessageChunk(
                timestamp = ts,
                subagentRunId = subId,
                messageId = obj.str("messageId"),
                delta = obj.str("delta"),
            )

            "REASONING_END" -> AguiEvent.ReasoningEnd(
                timestamp = ts,
                subagentRunId = subId,
                messageId = obj.str("messageId").orEmpty(),
            )

            "REASONING_ENCRYPTED_VALUE" -> AguiEvent.ReasoningEncryptedValue(
                timestamp = ts,
                subagentRunId = subId,
                subtype = obj.str("subtype") ?: "message",
                entityId = obj.str("entityId").orEmpty(),
                encryptedValue = obj.str("encryptedValue").orEmpty(),
            )

            "TOOL_CALL_START" -> AguiEvent.ToolCallStart(
                timestamp = ts,
                subagentRunId = subId,
                toolCallId = obj.str("toolCallId").orEmpty(),
                toolCallName = obj.str("toolCallName").orEmpty(),
                parentMessageId = obj.str("parentMessageId"),
            )

            "TOOL_CALL_ARGS" -> AguiEvent.ToolCallArgs(
                timestamp = ts,
                subagentRunId = subId,
                toolCallId = obj.str("toolCallId").orEmpty(),
                delta = obj.str("delta").orEmpty(),
            )

            "TOOL_CALL_END" -> AguiEvent.ToolCallEnd(
                timestamp = ts,
                subagentRunId = subId,
                toolCallId = obj.str("toolCallId").orEmpty(),
            )

            "TOOL_CALL_RESULT" -> AguiEvent.ToolCallResult(
                timestamp = ts,
                subagentRunId = subId,
                messageId = obj.str("messageId").orEmpty(),
                toolCallId = obj.str("toolCallId").orEmpty(),
                content = obj["content"] ?: JsonPrimitive(""),
                role = obj.str("role"),
            )

            "STATE_SNAPSHOT" -> AguiEvent.StateSnapshot(
                timestamp = ts,
                subagentRunId = subId,
                snapshot = obj["snapshot"] ?: JsonObject(emptyMap()),
            )

            "STATE_DELTA" -> AguiEvent.StateDelta(
                timestamp = ts,
                subagentRunId = subId,
                delta = parsePatches(obj["delta"]),
            )

            "MESSAGES_SNAPSHOT" -> AguiEvent.MessagesSnapshot(
                timestamp = ts,
                subagentRunId = subId,
                messages = (obj["messages"] as? JsonArray)?.mapNotNull { it as? JsonObject } ?: emptyList(),
            )

            "ACTIVITY_SNAPSHOT" -> AguiEvent.ActivitySnapshot(
                timestamp = ts,
                subagentRunId = subId,
                messageId = obj.str("messageId").orEmpty(),
                activityType = obj.str("activityType").orEmpty(),
                content = (obj["content"] as? JsonObject) ?: JsonObject(emptyMap()),
                replace = obj["replace"]?.jsonPrimitive?.booleanOrNull ?: true,
            )

            "ACTIVITY_DELTA" -> AguiEvent.ActivityDelta(
                timestamp = ts,
                subagentRunId = subId,
                messageId = obj.str("messageId").orEmpty(),
                activityType = obj.str("activityType").orEmpty(),
                patch = parsePatches(obj["patch"]),
            )

            "SUBAGENT_STARTED" -> AguiEvent.SubagentStarted(
                timestamp = ts,
                subagentRunId = subId.orEmpty(),
                name = obj.str("name").orEmpty(),
                description = obj.str("description"),
                parentSubagentRunId = obj.str("parentSubagentRunId"),
            )

            "SUBAGENT_FINISHED" -> AguiEvent.SubagentFinished(
                timestamp = ts,
                subagentRunId = subId.orEmpty(),
                result = obj["result"],
                outcome = obj["outcome"] as? JsonObject,
            )

            "SUBAGENT_ERROR" -> AguiEvent.SubagentError(
                timestamp = ts,
                subagentRunId = subId.orEmpty(),
                message = obj.str("message") ?: "Subagent error",
                code = obj.str("code"),
            )

            "CUSTOM" -> AguiEvent.Custom(
                timestamp = ts,
                subagentRunId = subId,
                name = obj.str("name").orEmpty(),
                value = obj["value"],
            )

            "RAW" -> AguiEvent.Raw(
                timestamp = ts,
                subagentRunId = subId,
                event = obj["event"] ?: JsonObject(emptyMap()),
                source = obj.str("source"),
            )

            else -> AguiEvent.Unknown(
                type = type,
                timestamp = ts,
                subagentRunId = subId,
                raw = obj,
            )
        }
    }

    private fun parsePatches(el: JsonElement?): List<JsonPatchOperation> {
        val arr = el as? JsonArray ?: return emptyList()
        return arr.mapNotNull { item ->
            runCatching { SaasAgentJson.decodeFromJsonElement<JsonPatchOperation>(item) }.getOrNull()
        }
    }

    private fun JsonObject.str(key: String): String? =
        (this[key] as? JsonPrimitive)?.contentOrNull
}
