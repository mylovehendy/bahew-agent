package com.saasagent.sdk.runtime

import com.saasagent.sdk.protocol.AguiEvent
import com.saasagent.sdk.protocol.AguiInterrupt
import com.saasagent.sdk.protocol.AguiTokenUsage
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.contentOrNull

data class StreamingTextMessage(
    val messageId: String,
    val role: String = "assistant",
    val text: String = "",
    val isComplete: Boolean = false,
    val subagentRunId: String? = null,
)

data class StreamingReasoningMessage(
    val messageId: String,
    val text: String = "",
    val isComplete: Boolean = false,
    val subagentRunId: String? = null,
)

data class ToolCallState(
    val toolCallId: String,
    val toolCallName: String,
    val parentMessageId: String? = null,
    val argsJson: String = "",
    val result: JsonElement? = null,
    val isFinished: Boolean = false,
    val subagentRunId: String? = null,
    val displayName: String? = null,
)

data class ProviderNativeToolState(
    val callId: String,
    val toolType: String,
    val phase: String = "in_progress",
    val status: String = "in_progress",
    val query: String? = null,
    val queries: List<String> = emptyList(),
    val sources: List<JsonObject> = emptyList(),
    val code: String? = null,
    val arguments: String? = null,
    val serverLabel: String? = null,
    val toolName: String? = null,
    val result: JsonObject? = null,
    val isFinished: Boolean = false,
    val subagentRunId: String? = null,
)

data class SubagentBranchState(
    val subagentRunId: String,
    val name: String,
    val description: String? = null,
    val parentSubagentRunId: String? = null,
    val status: String = "running",
    val errorMessage: String? = null,
)

data class ActivitySurfaceState(
    val messageId: String,
    val activityType: String,
    val content: JsonObject,
    val subagentRunId: String? = null,
)

enum class RunPhase {
    IDLE,
    QUEUED_LOCAL,
    STARTING,
    STREAMING,
    THINKING,
    INTERRUPTED,
    COMPLETED,
    CANCELLED,
    FAILED,
}

data class RunUiState(
    val runId: String? = null,
    val threadId: String? = null,
    val lastSeq: Long = 0L,
    val phase: RunPhase = RunPhase.IDLE,
    val activeSteps: Set<String> = emptySet(),
    val messages: List<StreamingTextMessage> = emptyList(),
    val reasoningMessages: List<StreamingReasoningMessage> = emptyList(),
    val toolCalls: List<ToolCallState> = emptyList(),
    val toolDisplayNames: Map<String, String> = emptyMap(),
    val providerNativeTools: List<ProviderNativeToolState> = emptyList(),
    val subagents: Map<String, SubagentBranchState> = emptyMap(),
    val activities: Map<String, ActivitySurfaceState> = emptyMap(),
    val sharedState: JsonElement = JsonObject(emptyMap()),
    val interrupts: List<AguiInterrupt> = emptyList(),
    val usage: List<AguiTokenUsage> = emptyList(),
    val errorCode: String? = null,
    val errorMessage: String? = null,
) {
    /**
     * Convenience lookup for `a2ui-surface` activities emitted by `saasagent` A2UI service.
     */
    val a2uiSurfaces: List<ActivitySurfaceState>
        get() = activities.values.filter { it.activityType == "a2ui-surface" }

    /**
     * Parsed and reduced A2UI v1.0 / v0.9 surface models from [a2uiSurfaces].
     */
    val parsedA2uiSurfaces: List<A2uiSurfaceModel>
        get() = A2uiSurfaceEngine.fromActivities(a2uiSurfaces)

    /**
     * Convenience lookup for `PROGRESS` heartbeat snapshots emitted by `AguiProtocolBridgePlugin`.
     */
    val progressActivities: List<ActivitySurfaceState>
        get() = activities.values.filter { it.activityType == "PROGRESS" }

    /**
     * True when the Run paused for an async background LRO tool (e.g. `generate_video`
     * with `reason == "long_running_tool"`) that the server resumes automatically.
     */
    val isAwaitingBackgroundTool: Boolean
        get() = phase == RunPhase.INTERRUPTED &&
            interrupts.isNotEmpty() &&
            interrupts.all { it.reason == "long_running_tool" }

    /**
     * True when the Run paused for interactive human confirmation/approval (HITL).
     */
    val isAwaitingHumanApproval: Boolean
        get() = phase == RunPhase.INTERRUPTED && !isAwaitingBackgroundTool
}

/**
 * Pure deterministic reducer folding AG-UI 1.0 events into [RunUiState].
 *
 * Designed to run on a background actor/dispatcher with optional UI frame coalescing.
 */
class AguiEventReducer(initialState: RunUiState = RunUiState()) {
    private var state: RunUiState = initialState
    private val messageOrder = mutableListOf<String>()
    private val messagesById = linkedMapOf<String, StreamingTextMessage>()
    private val reasoningById = linkedMapOf<String, StreamingReasoningMessage>()
    private val toolsById = linkedMapOf<String, ToolCallState>()
    private val toolDisplayNames = linkedMapOf<String, String>()
    private val providerNativeToolsById = linkedMapOf<String, ProviderNativeToolState>()
    private val subagentsById = linkedMapOf<String, SubagentBranchState>()
    private val activitiesById = linkedMapOf<String, ActivitySurfaceState>()
    private val activeSteps = linkedSetOf<String>()

    init {
        for (m in initialState.messages) {
            messageOrder.add(m.messageId)
            messagesById[m.messageId] = m
        }
        for (r in initialState.reasoningMessages) {
            reasoningById[r.messageId] = r
        }
        for (t in initialState.toolCalls) {
            toolsById[t.toolCallId] = t
        }
        toolDisplayNames.putAll(initialState.toolDisplayNames)
        for (pnt in initialState.providerNativeTools) {
            providerNativeToolsById[pnt.callId] = pnt
        }
        subagentsById.putAll(initialState.subagents)
        activitiesById.putAll(initialState.activities)
        activeSteps.addAll(initialState.activeSteps)
    }

    fun snapshot(): RunUiState = state

    fun apply(seq: Long?, event: AguiEvent): RunUiState {
        if (seq != null && seq <= state.lastSeq && state.lastSeq > 0L) {
            return state
        }
        val nextSeq = if (seq != null && seq > state.lastSeq) seq else state.lastSeq

        var runId = state.runId
        var threadId = state.threadId
        var phase = state.phase
        var sharedState = state.sharedState
        var interrupts = state.interrupts
        var usage = state.usage
        var errorCode = state.errorCode
        var errorMessage = state.errorMessage

        when (event) {
            is AguiEvent.RunStarted -> {
                runId = event.runId.ifBlank { runId }
                threadId = event.threadId.ifBlank { threadId }
                phase = RunPhase.STREAMING
                errorCode = null
                errorMessage = null
            }

            is AguiEvent.StepStarted -> {
                activeSteps.add(event.stepName)
                if (event.stepName == "thinking" && phase == RunPhase.STREAMING) {
                    phase = RunPhase.THINKING
                }
            }

            is AguiEvent.StepFinished -> {
                activeSteps.remove(event.stepName)
                if (event.stepName == "thinking" && phase == RunPhase.THINKING) {
                    phase = RunPhase.STREAMING
                }
            }

            is AguiEvent.TextMessageStart -> {
                if (phase == RunPhase.THINKING) phase = RunPhase.STREAMING
                val existing = messagesById[event.messageId]
                if (existing == null) {
                    messageOrder.add(event.messageId)
                    messagesById[event.messageId] = StreamingTextMessage(
                        messageId = event.messageId,
                        role = event.role,
                        subagentRunId = event.subagentRunId,
                    )
                }
            }

            is AguiEvent.TextMessageContent -> {
                if (phase == RunPhase.THINKING) phase = RunPhase.STREAMING
                val prev = messagesById[event.messageId] ?: StreamingTextMessage(
                    messageId = event.messageId,
                    subagentRunId = event.subagentRunId,
                ).also { messageOrder.add(event.messageId) }
                messagesById[event.messageId] = prev.copy(text = prev.text + event.delta)
            }

            is AguiEvent.TextMessageEnd -> {
                val prev = messagesById[event.messageId]
                if (prev != null) {
                    messagesById[event.messageId] = prev.copy(isComplete = true)
                }
            }

            is AguiEvent.TextMessageChunk -> {
                val id = event.messageId ?: "chunk_${messageOrder.size}"
                val prev = messagesById[id] ?: StreamingTextMessage(
                    messageId = id,
                    role = event.role ?: "assistant",
                    subagentRunId = event.subagentRunId,
                ).also { messageOrder.add(id) }
                messagesById[id] = prev.copy(text = prev.text + event.delta.orEmpty())
            }

            is AguiEvent.ReasoningStart -> {
                phase = RunPhase.THINKING
                reasoningById.putIfAbsent(
                    event.messageId,
                    StreamingReasoningMessage(
                        messageId = event.messageId,
                        subagentRunId = event.subagentRunId,
                    ),
                )
            }

            is AguiEvent.ReasoningMessageStart -> {
                phase = RunPhase.THINKING
                reasoningById.putIfAbsent(
                    event.messageId,
                    StreamingReasoningMessage(
                        messageId = event.messageId,
                        subagentRunId = event.subagentRunId,
                    ),
                )
            }

            is AguiEvent.ReasoningMessageContent -> {
                val prev = reasoningById[event.messageId] ?: StreamingReasoningMessage(
                    messageId = event.messageId,
                    subagentRunId = event.subagentRunId,
                )
                reasoningById[event.messageId] = prev.copy(text = prev.text + event.delta)
            }

            is AguiEvent.ReasoningMessageChunk -> {
                val id = event.messageId ?: "reasoning_${reasoningById.size}"
                val prev = reasoningById[id] ?: StreamingReasoningMessage(
                    messageId = id,
                    subagentRunId = event.subagentRunId,
                )
                reasoningById[id] = prev.copy(text = prev.text + event.delta.orEmpty())
            }

            is AguiEvent.ReasoningMessageEnd, is AguiEvent.ReasoningEnd -> {
                val id = when (event) {
                    is AguiEvent.ReasoningMessageEnd -> event.messageId
                    is AguiEvent.ReasoningEnd -> event.messageId
                    else -> ""
                }
                reasoningById[id]?.let { reasoningById[id] = it.copy(isComplete = true) }
            }

            is AguiEvent.ToolCallStart -> {
                toolsById[event.toolCallId] = ToolCallState(
                    toolCallId = event.toolCallId,
                    toolCallName = event.toolCallName,
                    parentMessageId = event.parentMessageId,
                    subagentRunId = event.subagentRunId,
                    displayName = toolDisplayNames[event.toolCallName],
                )
            }

            is AguiEvent.ToolCallArgs -> {
                val prev = toolsById[event.toolCallId] ?: ToolCallState(
                    toolCallId = event.toolCallId,
                    toolCallName = "",
                    subagentRunId = event.subagentRunId,
                )
                toolsById[event.toolCallId] = prev.copy(argsJson = prev.argsJson + event.delta)
            }

            is AguiEvent.ToolCallEnd -> {
                toolsById[event.toolCallId]?.let {
                    toolsById[event.toolCallId] = it.copy(isFinished = true)
                }
            }

            is AguiEvent.ToolCallResult -> {
                val prev = toolsById[event.toolCallId] ?: ToolCallState(
                    toolCallId = event.toolCallId,
                    toolCallName = "",
                    subagentRunId = event.subagentRunId,
                )
                toolsById[event.toolCallId] = prev.copy(result = event.content, isFinished = true)
            }

            is AguiEvent.StateSnapshot -> {
                sharedState = event.snapshot
            }

            is AguiEvent.StateDelta -> {
                sharedState = JsonPatchApplier.apply(sharedState, event.delta)
            }

            is AguiEvent.ActivitySnapshot -> {
                val existing = activitiesById[event.messageId]
                if (event.replace || existing == null) {
                    activitiesById[event.messageId] = ActivitySurfaceState(
                        messageId = event.messageId,
                        activityType = event.activityType,
                        content = event.content,
                        subagentRunId = event.subagentRunId,
                    )
                }
            }

            is AguiEvent.ActivityDelta -> {
                val existing = activitiesById[event.messageId]
                if (existing != null) {
                    val patched = JsonPatchApplier.apply(existing.content, event.patch) as? JsonObject
                    if (patched != null) {
                        activitiesById[event.messageId] = existing.copy(content = patched)
                    }
                }
            }

            is AguiEvent.SubagentStarted -> {
                subagentsById[event.subagentRunId] = SubagentBranchState(
                    subagentRunId = event.subagentRunId,
                    name = event.name,
                    description = event.description,
                    parentSubagentRunId = event.parentSubagentRunId,
                    status = "running",
                )
            }

            is AguiEvent.SubagentFinished -> {
                subagentsById[event.subagentRunId]?.let {
                    subagentsById[event.subagentRunId] = it.copy(status = "finished")
                }
            }

            is AguiEvent.SubagentError -> {
                subagentsById[event.subagentRunId]?.let {
                    subagentsById[event.subagentRunId] = it.copy(
                        status = "error",
                        errorMessage = event.message,
                    )
                }
            }

            is AguiEvent.RunFinished -> {
                usage = event.usage
                when (event.outcome?.type) {
                    "interrupt" -> {
                        phase = RunPhase.INTERRUPTED
                        interrupts = event.outcome.interrupts
                    }
                    "cancelled" -> {
                        phase = RunPhase.CANCELLED
                    }
                    else -> {
                        phase = RunPhase.COMPLETED
                    }
                }
            }

            is AguiEvent.RunError -> {
                phase = RunPhase.FAILED
                errorCode = event.code
                errorMessage = event.message
            }

            is AguiEvent.Custom -> {
                when (event.name) {
                    "adk_tool_display_names" -> {
                        val rawMap = (event.value as? JsonObject)?.get("tool_display_names") as? JsonObject
                        if (rawMap != null) {
                            for ((k, v) in rawMap) {
                                val prim = v as? JsonPrimitive
                                val title = if (prim != null && prim.isString) prim.content.trim() else null
                                if (!title.isNullOrEmpty()) {
                                    toolDisplayNames[k] = title
                                }
                            }
                            for ((tcId, tc) in toolsById.entries.toList()) {
                                val title = toolDisplayNames[tc.toolCallName]
                                if (title != null) {
                                    toolsById[tcId] = tc.copy(displayName = title)
                                }
                            }
                        }
                    }

                    "provider_native_tool_progress" -> {
                        val payload = event.value as? JsonObject
                        if (payload != null) {
                            applyProviderNativeToolEvent(
                                payload = payload,
                                isResult = false,
                                subagentRunId = event.subagentRunId,
                            )
                        }
                    }

                    "provider_native_tool_result" -> {
                        val payload = event.value as? JsonObject
                        if (payload != null) {
                            applyProviderNativeToolEvent(
                                payload = payload,
                                isResult = true,
                                subagentRunId = event.subagentRunId,
                            )
                        }
                    }
                }
            }

            is AguiEvent.MessagesSnapshot,
            is AguiEvent.ReasoningEncryptedValue,
            is AguiEvent.Raw,
            is AguiEvent.Unknown -> Unit
        }

        state = RunUiState(
            runId = runId,
            threadId = threadId,
            lastSeq = nextSeq,
            phase = phase,
            activeSteps = activeSteps.toSet(),
            messages = messageOrder.mapNotNull { messagesById[it] },
            reasoningMessages = reasoningById.values.toList(),
            toolCalls = toolsById.values.toList(),
            toolDisplayNames = toolDisplayNames.toMap(),
            providerNativeTools = providerNativeToolsById.values.toList(),
            subagents = subagentsById.toMap(),
            activities = activitiesById.toMap(),
            sharedState = sharedState,
            interrupts = interrupts,
            usage = usage,
            errorCode = errorCode,
            errorMessage = errorMessage,
        )
        return state
    }

    private fun applyProviderNativeToolEvent(
        payload: JsonObject,
        isResult: Boolean,
        subagentRunId: String?,
    ) {
        fun nonEmptyString(el: JsonElement?): String? {
            val prim = el as? JsonPrimitive ?: return null
            if (!prim.isString) return null
            return prim.content.trim().ifEmpty { null }
        }

        val toolType = nonEmptyString(payload["tool_type"]) ?: return
        if (!isResult && toolType == "annotation") return

        val item = (payload["item"] as? JsonObject) ?: JsonObject(emptyMap())
        val action = (payload["action"] as? JsonObject) ?: JsonObject(emptyMap())
        val itemAction = (item["action"] as? JsonObject) ?: JsonObject(emptyMap())

        val callId = if (isResult) {
            nonEmptyString(payload["call_id"])
                ?: nonEmptyString(payload["approval_request_id"])
                ?: nonEmptyString(payload["item_id"])
                ?: providerNativeToolsById.values.firstOrNull { it.toolType == toolType && it.result == null }?.callId
        } else {
            val outIdxStr = (payload["output_index"] as? JsonPrimitive)?.contentOrNull?.takeIf { it.isNotBlank() }
            nonEmptyString(payload["call_id"])
                ?: nonEmptyString(payload["item_id"])
                ?: nonEmptyString(item["id"])
                ?: nonEmptyString(payload["approval_request_id"])
                ?: outIdxStr?.let { "${toolType}_$it" }
                ?: providerNativeToolsById.values.firstOrNull { it.toolType == toolType && !it.isFinished }?.callId
        } ?: "${toolType}_${providerNativeToolsById.size}"

        val prev = providerNativeToolsById[callId]

        val queries = prev?.queries?.toMutableList() ?: mutableListOf()
        fun addQuery(el: JsonElement?) {
            when (el) {
                is JsonPrimitive -> if (el.isString) {
                    val q = el.content.trim()
                    if (q.isNotEmpty() && q !in queries) queries.add(q)
                }
                is JsonArray -> for (entry in el) {
                    val prim = entry as? JsonPrimitive
                    if (prim != null && prim.isString) {
                        val q = prim.content.trim()
                        if (q.isNotEmpty() && q !in queries) queries.add(q)
                    }
                }
                else -> Unit
            }
        }
        addQuery(payload["query"])
        addQuery(payload["queries"])
        addQuery(action["query"])
        addQuery(action["queries"])
        addQuery(itemAction["query"])
        addQuery(itemAction["queries"])
        addQuery(item["queries"])

        val sources = prev?.sources?.toMutableList() ?: mutableListOf()
        fun sourceKey(obj: JsonObject): String =
            nonEmptyString(obj["url"]) ?: nonEmptyString(obj["file_id"]) ?: obj.toString()
        val seenSourceKeys = sources.map { sourceKey(it) }.toMutableSet()
        fun addSources(el: JsonElement?) {
            val arr = el as? JsonArray ?: return
            for (entry in arr) {
                val obj = entry as? JsonObject ?: continue
                val sk = sourceKey(obj)
                if (seenSourceKeys.add(sk)) {
                    sources.add(obj)
                }
            }
        }
        addSources(payload["sources"])
        addSources(action["sources"])
        addSources(itemAction["sources"])
        addSources(item["results"])

        val rawPhase = nonEmptyString(payload["phase"]) ?: if (isResult) "completed" else "in_progress"
        val deltaStr = (payload["delta"] as? JsonPrimitive)?.takeIf { it.isString }?.content

        val code = when {
            rawPhase == "code_delta" && deltaStr != null -> (prev?.code ?: "") + deltaStr
            (payload["code"] as? JsonPrimitive)?.isString == true -> (payload["code"] as JsonPrimitive).content
            (item["code"] as? JsonPrimitive)?.isString == true -> (item["code"] as JsonPrimitive).content
            else -> prev?.code
        }

        val arguments = when {
            rawPhase == "arguments_delta" && deltaStr != null -> (prev?.arguments ?: "") + deltaStr
            (payload["arguments"] as? JsonPrimitive)?.isString == true -> (payload["arguments"] as JsonPrimitive).content
            (item["arguments"] as? JsonPrimitive)?.isString == true -> (item["arguments"] as JsonPrimitive).content
            else -> prev?.arguments
        }

        val serverLabel = nonEmptyString(payload["server_label"])
            ?: nonEmptyString(item["server_label"])
            ?: prev?.serverLabel
        val toolName = nonEmptyString(payload["name"])
            ?: nonEmptyString(item["name"])
            ?: prev?.toolName

        val rawStatus = nonEmptyString(payload["status"])?.lowercase().orEmpty()
        val status: String
        val phase: String
        var result: JsonObject? = prev?.result
        val isFinished: Boolean

        if (isResult) {
            status = rawStatus.ifEmpty { "completed" }
            phase = if (status == "failed") "failed" else "completed"
            result = payload
            isFinished = true
        } else {
            status = when {
                rawPhase == "failed" || rawStatus == "failed" -> "failed"
                rawPhase == "completed" || rawPhase == "done" || rawStatus == "completed" -> "completed"
                prev?.isFinished == true -> prev.status
                else -> "in_progress"
            }
            phase = rawPhase
            isFinished = (prev?.isFinished == true) ||
                phase in setOf("completed", "done", "failed") ||
                status in setOf("completed", "failed")
            if (phase == "done" && item.isNotEmpty() && result == null) {
                result = item
            }
        }

        providerNativeToolsById[callId] = ProviderNativeToolState(
            callId = callId,
            toolType = toolType,
            phase = phase,
            status = status,
            query = queries.firstOrNull(),
            queries = queries,
            sources = sources,
            code = code,
            arguments = arguments,
            serverLabel = serverLabel,
            toolName = toolName,
            result = result,
            isFinished = isFinished,
            subagentRunId = prev?.subagentRunId ?: subagentRunId,
        )
    }
}
