import Foundation

public enum RunPhase: String, Sendable, Equatable {
    case idle = "IDLE"
    case queuedLocal = "QUEUED_LOCAL"
    case starting = "STARTING"
    case streaming = "STREAMING"
    case thinking = "THINKING"
    case interrupted = "INTERRUPTED"
    case completed = "COMPLETED"
    case cancelled = "CANCELLED"
    case failed = "FAILED"
}

public struct StreamingTextMessage: Sendable, Equatable {
    public let messageId: String
    public let role: String
    public let text: String
    public let isComplete: Bool
    public let subagentRunId: String?

    public init(messageId: String, role: String, text: String, isComplete: Bool, subagentRunId: String? = nil) {
        self.messageId = messageId
        self.role = role
        self.text = text
        self.isComplete = isComplete
        self.subagentRunId = subagentRunId
    }
}

public struct StreamingReasoningMessage: Sendable, Equatable {
    public let messageId: String
    public let text: String
    public let isComplete: Bool
    public let subagentRunId: String?

    public init(messageId: String, text: String, isComplete: Bool, subagentRunId: String? = nil) {
        self.messageId = messageId
        self.text = text
        self.isComplete = isComplete
        self.subagentRunId = subagentRunId
    }
}

public struct ToolCallState: Sendable, Equatable {
    public let toolCallId: String
    public let toolCallName: String
    public let parentMessageId: String?
    public let argsJson: String
    public let result: JSONValue?
    public let isFinished: Bool
    public let subagentRunId: String?

    public init(
        toolCallId: String,
        toolCallName: String,
        parentMessageId: String? = nil,
        argsJson: String = "",
        result: JSONValue? = nil,
        isFinished: Bool = false,
        subagentRunId: String? = nil
    ) {
        self.toolCallId = toolCallId
        self.toolCallName = toolCallName
        self.parentMessageId = parentMessageId
        self.argsJson = argsJson
        self.result = result
        self.isFinished = isFinished
        self.subagentRunId = subagentRunId
    }
}

public struct SubagentBranchState: Sendable, Equatable {
    public let subagentRunId: String
    public let name: String
    public let description: String?
    public let parentSubagentRunId: String?
    public let status: String
    public let errorMessage: String?

    public init(
        subagentRunId: String,
        name: String,
        description: String? = nil,
        parentSubagentRunId: String? = nil,
        status: String = "running",
        errorMessage: String? = nil
    ) {
        self.subagentRunId = subagentRunId
        self.name = name
        self.description = description
        self.parentSubagentRunId = parentSubagentRunId
        self.status = status
        self.errorMessage = errorMessage
    }
}

public struct ActivitySurfaceState: Sendable, Equatable {
    public let messageId: String
    public let activityType: String
    public let content: JSONObject
    public let subagentRunId: String?

    public init(messageId: String, activityType: String, content: JSONObject, subagentRunId: String? = nil) {
        self.messageId = messageId
        self.activityType = activityType
        self.content = content
        self.subagentRunId = subagentRunId
    }
}

public struct RunUiState: Sendable, Equatable {
    public let runId: String?
    public let threadId: String?
    public let lastSeq: Int
    public let phase: RunPhase
    public let activeSteps: Set<String>
    public let messages: [StreamingTextMessage]
    public let reasoningMessages: [StreamingReasoningMessage]
    public let toolCalls: [ToolCallState]
    public let subagents: [String: SubagentBranchState]
    public let activities: [String: ActivitySurfaceState]
    public let sharedState: JSONValue
    public let interrupts: [AguiInterrupt]
    public let usage: [AguiTokenUsage]
    public let errorCode: String?
    public let errorMessage: String?

    public init(
        runId: String? = nil,
        threadId: String? = nil,
        lastSeq: Int = 0,
        phase: RunPhase = .idle,
        activeSteps: Set<String> = [],
        messages: [StreamingTextMessage] = [],
        reasoningMessages: [StreamingReasoningMessage] = [],
        toolCalls: [ToolCallState] = [],
        subagents: [String: SubagentBranchState] = [:],
        activities: [String: ActivitySurfaceState] = [:],
        sharedState: JSONValue = .object([:]),
        interrupts: [AguiInterrupt] = [],
        usage: [AguiTokenUsage] = [],
        errorCode: String? = nil,
        errorMessage: String? = nil
    ) {
        self.runId = runId
        self.threadId = threadId
        self.lastSeq = lastSeq
        self.phase = phase
        self.activeSteps = activeSteps
        self.messages = messages
        self.reasoningMessages = reasoningMessages
        self.toolCalls = toolCalls
        self.subagents = subagents
        self.activities = activities
        self.sharedState = sharedState
        self.interrupts = interrupts
        self.usage = usage
        self.errorCode = errorCode
        self.errorMessage = errorMessage
    }

    public var a2uiSurfaces: [ActivitySurfaceState] {
        activities.values.filter { $0.activityType == "a2ui-surface" }
    }

    public var parsedA2uiSurfaces: [A2uiSurfaceModel] {
        A2uiSurfaceEngine.fromActivities(a2uiSurfaces)
    }

    public var progressActivities: [ActivitySurfaceState] {
        activities.values.filter { $0.activityType == "PROGRESS" }
    }

    public var isAwaitingBackgroundTool: Bool {
        phase == .interrupted && !interrupts.isEmpty && interrupts.allSatisfy { $0.reason == "long_running_tool" }
    }

    public var isAwaitingHumanApproval: Bool {
        phase == .interrupted && !isAwaitingBackgroundTool
    }
}

/// Pure deterministic reducer folding AG-UI 1.0 events into immutable `RunUiState`.
public final class AguiEventReducer {
    private var state: RunUiState
    private var messageOrder: [String] = []
    private var messagesById: [String: StreamingTextMessage] = [:]
    private var reasoningOrder: [String] = []
    private var reasoningById: [String: StreamingReasoningMessage] = [:]
    private var toolOrder: [String] = []
    private var toolsById: [String: ToolCallState] = [:]
    private var subagentsById: [String: SubagentBranchState] = [:]
    private var activitiesById: [String: ActivitySurfaceState] = [:]
    private var activeSteps: Set<String> = []

    public init(initialState: RunUiState = RunUiState()) {
        self.state = initialState
        for m in initialState.messages {
            messageOrder.append(m.messageId)
            messagesById[m.messageId] = m
        }
        for r in initialState.reasoningMessages {
            reasoningOrder.append(r.messageId)
            reasoningById[r.messageId] = r
        }
        for t in initialState.toolCalls {
            toolOrder.append(t.toolCallId)
            toolsById[t.toolCallId] = t
        }
        subagentsById = initialState.subagents
        activitiesById = initialState.activities
        activeSteps = initialState.activeSteps
    }

    public func snapshot() -> RunUiState { state }

    @discardableResult
    public func apply(seq: Int?, event: AguiEvent) -> RunUiState {
        let isNewRunTransition: Bool
        if case .runStarted(_, let nextRunId, _, _, _) = event,
           !nextRunId.trimmingCharacters(in: .whitespaces).isEmpty,
           let currentRunId = state.runId,
           !currentRunId.isEmpty,
           nextRunId != currentRunId {
            isNewRunTransition = true
        } else {
            isNewRunTransition = false
        }

        if !isNewRunTransition, let seq, seq <= state.lastSeq && state.lastSeq > 0 {
            return state
        }
        let nextSeq: Int
        if isNewRunTransition {
            nextSeq = seq ?? 0
        } else {
            nextSeq = (seq ?? 0) > state.lastSeq ? (seq ?? state.lastSeq) : state.lastSeq
        }

        var runId = state.runId
        var threadId = state.threadId
        var phase = state.phase
        var sharedState = state.sharedState
        var interrupts = state.interrupts
        var usage = state.usage
        var errorCode = state.errorCode
        var errorMessage = state.errorMessage

        switch event {
        case .runStarted(let tId, let rId, _, _, _):
            if !rId.trimmingCharacters(in: .whitespaces).isEmpty { runId = rId }
            if !tId.trimmingCharacters(in: .whitespaces).isEmpty { threadId = tId }
            phase = .streaming
            errorCode = nil
            errorMessage = nil

        case .stepStarted(let name, _, _):
            activeSteps.insert(name)
            if name == "thinking" && phase == .streaming { phase = .thinking }

        case .stepFinished(let name, _, _):
            activeSteps.remove(name)
            if name == "thinking" && phase == .thinking { phase = .streaming }

        case .textMessageStart(let msgId, let role, _, _, let subId):
            if phase == .thinking { phase = .streaming }
            if messagesById[msgId] == nil {
                messageOrder.append(msgId)
                messagesById[msgId] = StreamingTextMessage(messageId: msgId, role: role, text: "", isComplete: false, subagentRunId: subId)
            }

        case .textMessageContent(let msgId, let delta, _, let subId):
            if phase == .thinking { phase = .streaming }
            let prev = messagesById[msgId] ?? {
                messageOrder.append(msgId)
                return StreamingTextMessage(messageId: msgId, role: "assistant", text: "", isComplete: false, subagentRunId: subId)
            }()
            messagesById[msgId] = StreamingTextMessage(messageId: prev.messageId, role: prev.role, text: prev.text + delta, isComplete: prev.isComplete, subagentRunId: prev.subagentRunId)

        case .textMessageEnd(let msgId, _, _):
            if let prev = messagesById[msgId] {
                messagesById[msgId] = StreamingTextMessage(messageId: prev.messageId, role: prev.role, text: prev.text, isComplete: true, subagentRunId: prev.subagentRunId)
            }

        case .textMessageChunk(let msgIdOpt, let roleOpt, let deltaOpt, _, let subId):
            let id = msgIdOpt ?? "chunk_\(messageOrder.count)"
            let prev = messagesById[id] ?? {
                messageOrder.append(id)
                return StreamingTextMessage(messageId: id, role: roleOpt ?? "assistant", text: "", isComplete: false, subagentRunId: subId)
            }()
            messagesById[id] = StreamingTextMessage(messageId: prev.messageId, role: prev.role, text: prev.text + (deltaOpt ?? ""), isComplete: prev.isComplete, subagentRunId: prev.subagentRunId)

        case .reasoningStart(let msgId, _, let subId),
             .reasoningMessageStart(let msgId, _, _, let subId):
            phase = .thinking
            if reasoningById[msgId] == nil {
                reasoningOrder.append(msgId)
                reasoningById[msgId] = StreamingReasoningMessage(messageId: msgId, text: "", isComplete: false, subagentRunId: subId)
            }

        case .reasoningMessageContent(let msgId, let delta, _, let subId):
            let prev = reasoningById[msgId] ?? {
                reasoningOrder.append(msgId)
                return StreamingReasoningMessage(messageId: msgId, text: "", isComplete: false, subagentRunId: subId)
            }()
            reasoningById[msgId] = StreamingReasoningMessage(messageId: prev.messageId, text: prev.text + delta, isComplete: prev.isComplete, subagentRunId: prev.subagentRunId)

        case .reasoningMessageChunk(let msgIdOpt, let deltaOpt, _, let subId):
            let id = msgIdOpt ?? "reasoning_\(reasoningOrder.count)"
            let prev = reasoningById[id] ?? {
                reasoningOrder.append(id)
                return StreamingReasoningMessage(messageId: id, text: "", isComplete: false, subagentRunId: subId)
            }()
            reasoningById[id] = StreamingReasoningMessage(messageId: prev.messageId, text: prev.text + (deltaOpt ?? ""), isComplete: prev.isComplete, subagentRunId: prev.subagentRunId)

        case .reasoningMessageEnd(let msgId, _, _),
             .reasoningEnd(let msgId, _, _):
            if let prev = reasoningById[msgId] {
                reasoningById[msgId] = StreamingReasoningMessage(messageId: prev.messageId, text: prev.text, isComplete: true, subagentRunId: prev.subagentRunId)
            }

        case .toolCallStart(let tcId, let tcName, let parentId, _, let subId):
            if toolsById[tcId] == nil { toolOrder.append(tcId) }
            toolsById[tcId] = ToolCallState(toolCallId: tcId, toolCallName: tcName, parentMessageId: parentId, subagentRunId: subId)

        case .toolCallArgs(let tcId, let delta, _, let subId):
            let prev = toolsById[tcId] ?? {
                toolOrder.append(tcId)
                return ToolCallState(toolCallId: tcId, toolCallName: "", subagentRunId: subId)
            }()
            toolsById[tcId] = ToolCallState(toolCallId: prev.toolCallId, toolCallName: prev.toolCallName, parentMessageId: prev.parentMessageId, argsJson: prev.argsJson + delta, result: prev.result, isFinished: prev.isFinished, subagentRunId: prev.subagentRunId)

        case .toolCallEnd(let tcId, _, _):
            if let prev = toolsById[tcId] {
                toolsById[tcId] = ToolCallState(toolCallId: prev.toolCallId, toolCallName: prev.toolCallName, parentMessageId: prev.parentMessageId, argsJson: prev.argsJson, result: prev.result, isFinished: true, subagentRunId: prev.subagentRunId)
            }

        case .toolCallResult(_, let tcId, let content, _, _, let subId):
            let prev = toolsById[tcId] ?? {
                toolOrder.append(tcId)
                return ToolCallState(toolCallId: tcId, toolCallName: "", subagentRunId: subId)
            }()
            toolsById[tcId] = ToolCallState(toolCallId: prev.toolCallId, toolCallName: prev.toolCallName, parentMessageId: prev.parentMessageId, argsJson: prev.argsJson, result: content, isFinished: true, subagentRunId: prev.subagentRunId)

        case .stateSnapshot(let snap, _, _):
            sharedState = snap

        case .stateDelta(let ops, _, _):
            sharedState = JsonPatchApplier.apply(target: sharedState, operations: ops)

        case .activitySnapshot(let msgId, let actType, let content, let replace, _, let subId):
            if replace || activitiesById[msgId] == nil {
                activitiesById[msgId] = ActivitySurfaceState(messageId: msgId, activityType: actType, content: content, subagentRunId: subId)
            }

        case .activityDelta(let msgId, _, let patch, _, _):
            if let existing = activitiesById[msgId],
               let patched = JsonPatchApplier.apply(target: .object(existing.content), operations: patch).objectValue {
                activitiesById[msgId] = ActivitySurfaceState(messageId: existing.messageId, activityType: existing.activityType, content: patched, subagentRunId: existing.subagentRunId)
            }

        case .subagentStarted(let subId, let name, let desc, let parentSubId, _):
            subagentsById[subId] = SubagentBranchState(subagentRunId: subId, name: name, description: desc, parentSubagentRunId: parentSubId, status: "running")

        case .subagentFinished(let subId, _, _, _):
            if let prev = subagentsById[subId] {
                subagentsById[subId] = SubagentBranchState(subagentRunId: prev.subagentRunId, name: prev.name, description: prev.description, parentSubagentRunId: prev.parentSubagentRunId, status: "finished", errorMessage: prev.errorMessage)
            }

        case .subagentError(let subId, let msg, _, _):
            if let prev = subagentsById[subId] {
                subagentsById[subId] = SubagentBranchState(subagentRunId: prev.subagentRunId, name: prev.name, description: prev.description, parentSubagentRunId: prev.parentSubagentRunId, status: "error", errorMessage: msg)
            }

        case .runFinished(let tId, let rId, _, let outcome, let usageList, _, _):
            if !rId.trimmingCharacters(in: .whitespaces).isEmpty { runId = rId }
            if !tId.trimmingCharacters(in: .whitespaces).isEmpty { threadId = tId }
            usage = usageList
            if outcome?.type == "interrupt" {
                phase = .interrupted
                interrupts = outcome?.interrupts ?? []
            } else if outcome?.type == "cancelled" {
                phase = .cancelled
            } else {
                phase = .completed
            }

        case .runError(let msg, let code, _, _):
            phase = .failed
            errorCode = code
            errorMessage = msg

        case .messagesSnapshot, .reasoningEncryptedValue, .custom, .raw, .unknown:
            break
        }

        state = RunUiState(
            runId: runId,
            threadId: threadId,
            lastSeq: nextSeq,
            phase: phase,
            activeSteps: activeSteps,
            messages: messageOrder.compactMap { messagesById[$0] },
            reasoningMessages: reasoningOrder.compactMap { reasoningById[$0] },
            toolCalls: toolOrder.compactMap { toolsById[$0] },
            subagents: subagentsById,
            activities: activitiesById,
            sharedState: sharedState,
            interrupts: interrupts,
            usage: usage,
            errorCode: errorCode,
            errorMessage: errorMessage
        )
        return state
    }
}
