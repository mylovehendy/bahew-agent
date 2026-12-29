package com.saasagent.sdk.runtime

import com.saasagent.sdk.protocol.AguiEvent
import com.saasagent.sdk.protocol.AguiInterrupt
import com.saasagent.sdk.protocol.AguiTokenUsage
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject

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
    private val subagentsById = linkedMapOf<String, SubagentBranchState>()
    private val activitiesById = linkedMapOf<String, ActivitySurfaceState>()
    private val activeSteps = linkedSetOf<String>()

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

            is AguiEvent.MessagesSnapshot,
            is AguiEvent.ReasoningEncryptedValue,
            is AguiEvent.Custom,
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
}
