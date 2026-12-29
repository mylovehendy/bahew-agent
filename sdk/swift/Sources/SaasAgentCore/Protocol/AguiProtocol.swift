import Foundation

// MARK: - AG-UI 1.0 Input Models

public struct AguiTool: Codable, Sendable, Equatable {
    public let name: String
    public let description: String
    public let parameters: JSONObject

    public init(name: String, description: String, parameters: JSONObject) {
        self.name = name
        self.description = description
        self.parameters = parameters
    }
}

public struct AguiContext: Codable, Sendable, Equatable {
    public let description: String
    public let value: String

    public init(description: String, value: String) {
        self.description = description
        self.value = value
    }
}

public struct BinaryInputContent: Codable, Sendable, Equatable {
    public let type: String
    public let mimeType: String
    public let id: String?
    public let url: String?
    public let data: String?
    public let filename: String?

    public init(
        mimeType: String,
        id: String? = nil,
        url: String? = nil,
        data: String? = nil,
        filename: String? = nil
    ) {
        self.type = "binary"
        self.mimeType = mimeType
        self.id = id
        self.url = url
        self.data = data
        self.filename = filename
    }
}

public struct RunAgentInput: Codable, Sendable, Equatable {
    public let threadId: String
    public let runId: String
    public let protocolVersion: String?
    public let parentRunId: String?
    public let state: JSONValue?
    public let messages: [JSONObject]?
    public let tools: [AguiTool]?
    public let context: [AguiContext]?
    public let forwardedProps: JSONObject?
    public let resume: [JSONObject]?

    public init(
        threadId: String,
        runId: String,
        protocolVersion: String? = nil,
        parentRunId: String? = nil,
        state: JSONValue? = nil,
        messages: [JSONObject]? = nil,
        tools: [AguiTool]? = nil,
        context: [AguiContext]? = nil,
        forwardedProps: JSONObject? = nil,
        resume: [JSONObject]? = nil
    ) {
        self.threadId = threadId
        self.runId = runId
        self.protocolVersion = protocolVersion
        self.parentRunId = parentRunId
        self.state = state
        self.messages = messages
        self.tools = tools
        self.context = context
        self.forwardedProps = forwardedProps
        self.resume = resume
    }
}

// MARK: - Shared Structures

public struct AguiInterrupt: Codable, Sendable, Equatable {
    public let id: String
    public let reason: String
    public let message: String?
    public let toolCallId: String?
    public let responseSchema: JSONObject?
    public let expiresAt: String?
    public let subagentRunId: String?
    public let metadata: JSONObject?

    public init(
        id: String,
        reason: String,
        message: String? = nil,
        toolCallId: String? = nil,
        responseSchema: JSONObject? = nil,
        expiresAt: String? = nil,
        subagentRunId: String? = nil,
        metadata: JSONObject? = nil
    ) {
        self.id = id
        self.reason = reason
        self.message = message
        self.toolCallId = toolCallId
        self.responseSchema = responseSchema
        self.expiresAt = expiresAt
        self.subagentRunId = subagentRunId
        self.metadata = metadata
    }
}

public struct AguiTokenUsage: Codable, Sendable, Equatable {
    public let provider: String?
    public let model: String?
    public let inputTokens: Double?
    public let outputTokens: Double?
    public let totalTokens: Double?
    public let reasoningTokens: Double?
    public let cachedInputTokens: Double?
    public let cacheWriteInputTokens: Double?

    public init(
        provider: String? = nil,
        model: String? = nil,
        inputTokens: Double? = nil,
        outputTokens: Double? = nil,
        totalTokens: Double? = nil,
        reasoningTokens: Double? = nil,
        cachedInputTokens: Double? = nil,
        cacheWriteInputTokens: Double? = nil
    ) {
        self.provider = provider
        self.model = model
        self.inputTokens = inputTokens
        self.outputTokens = outputTokens
        self.totalTokens = totalTokens
        self.reasoningTokens = reasoningTokens
        self.cachedInputTokens = cachedInputTokens
        self.cacheWriteInputTokens = cacheWriteInputTokens
    }
}

public struct RunFinishedOutcome: Codable, Sendable, Equatable {
    public let type: String
    public let interrupts: [AguiInterrupt]
    public let result: JSONValue?
    public let reason: String?

    public init(
        type: String,
        interrupts: [AguiInterrupt] = [],
        result: JSONValue? = nil,
        reason: String? = nil
    ) {
        self.type = type
        self.interrupts = interrupts
        self.result = result
        self.reason = reason
    }
}

public struct JsonPatchOperation: Codable, Sendable, Equatable {
    public let op: String
    public let path: String
    public let value: JSONValue?
    public let from: String?

    public init(op: String, path: String, value: JSONValue? = nil, from: String? = nil) {
        self.op = op
        self.path = path
        self.value = value
        self.from = from
    }
}

// MARK: - AG-UI 1.0 Event Union

public enum AguiEvent: Sendable, Equatable {
    case runStarted(threadId: String, runId: String, parentRunId: String?, timestamp: Double?, subagentRunId: String?)
    case runFinished(threadId: String, runId: String, result: JSONValue?, outcome: RunFinishedOutcome?, usage: [AguiTokenUsage], timestamp: Double?, subagentRunId: String?)
    case runError(message: String, code: String?, timestamp: Double?, subagentRunId: String?)
    case stepStarted(stepName: String, timestamp: Double?, subagentRunId: String?)
    case stepFinished(stepName: String, timestamp: Double?, subagentRunId: String?)
    case textMessageStart(messageId: String, role: String, name: String?, timestamp: Double?, subagentRunId: String?)
    case textMessageContent(messageId: String, delta: String, timestamp: Double?, subagentRunId: String?)
    case textMessageEnd(messageId: String, timestamp: Double?, subagentRunId: String?)
    case textMessageChunk(messageId: String?, role: String?, delta: String?, timestamp: Double?, subagentRunId: String?)
    case reasoningStart(messageId: String, timestamp: Double?, subagentRunId: String?)
    case reasoningMessageStart(messageId: String, role: String, timestamp: Double?, subagentRunId: String?)
    case reasoningMessageContent(messageId: String, delta: String, timestamp: Double?, subagentRunId: String?)
    case reasoningMessageEnd(messageId: String, timestamp: Double?, subagentRunId: String?)
    case reasoningMessageChunk(messageId: String?, delta: String?, timestamp: Double?, subagentRunId: String?)
    case reasoningEnd(messageId: String, timestamp: Double?, subagentRunId: String?)
    case reasoningEncryptedValue(subtype: String, entityId: String, encryptedValue: String, timestamp: Double?, subagentRunId: String?)
    case toolCallStart(toolCallId: String, toolCallName: String, parentMessageId: String?, timestamp: Double?, subagentRunId: String?)
    case toolCallArgs(toolCallId: String, delta: String, timestamp: Double?, subagentRunId: String?)
    case toolCallEnd(toolCallId: String, timestamp: Double?, subagentRunId: String?)
    case toolCallResult(messageId: String, toolCallId: String, content: JSONValue, role: String?, timestamp: Double?, subagentRunId: String?)
    case stateSnapshot(snapshot: JSONValue, timestamp: Double?, subagentRunId: String?)
    case stateDelta(delta: [JsonPatchOperation], timestamp: Double?, subagentRunId: String?)
    case messagesSnapshot(messages: [JSONObject], timestamp: Double?, subagentRunId: String?)
    case activitySnapshot(messageId: String, activityType: String, content: JSONObject, replace: Bool, timestamp: Double?, subagentRunId: String?)
    case activityDelta(messageId: String, activityType: String, patch: [JsonPatchOperation], timestamp: Double?, subagentRunId: String?)
    case subagentStarted(subagentRunId: String, name: String, description: String?, parentSubagentRunId: String?, timestamp: Double?)
    case subagentFinished(subagentRunId: String, result: JSONValue?, outcome: JSONObject?, timestamp: Double?)
    case subagentError(subagentRunId: String, message: String, code: String?, timestamp: Double?)
    case custom(name: String, value: JSONValue?, timestamp: Double?, subagentRunId: String?)
    case raw(event: JSONValue, source: String?, timestamp: Double?, subagentRunId: String?)
    case unknown(originalType: String, raw: JSONObject, timestamp: Double?, subagentRunId: String?)

    public var eventType: String {
        switch self {
        case .runStarted: return "RUN_STARTED"
        case .runFinished: return "RUN_FINISHED"
        case .runError: return "RUN_ERROR"
        case .stepStarted: return "STEP_STARTED"
        case .stepFinished: return "STEP_FINISHED"
        case .textMessageStart: return "TEXT_MESSAGE_START"
        case .textMessageContent: return "TEXT_MESSAGE_CONTENT"
        case .textMessageEnd: return "TEXT_MESSAGE_END"
        case .textMessageChunk: return "TEXT_MESSAGE_CHUNK"
        case .reasoningStart: return "REASONING_START"
        case .reasoningMessageStart: return "REASONING_MESSAGE_START"
        case .reasoningMessageContent: return "REASONING_MESSAGE_CONTENT"
        case .reasoningMessageEnd: return "REASONING_MESSAGE_END"
        case .reasoningMessageChunk: return "REASONING_MESSAGE_CHUNK"
        case .reasoningEnd: return "REASONING_END"
        case .reasoningEncryptedValue: return "REASONING_ENCRYPTED_VALUE"
        case .toolCallStart: return "TOOL_CALL_START"
        case .toolCallArgs: return "TOOL_CALL_ARGS"
        case .toolCallEnd: return "TOOL_CALL_END"
        case .toolCallResult: return "TOOL_CALL_RESULT"
        case .stateSnapshot: return "STATE_SNAPSHOT"
        case .stateDelta: return "STATE_DELTA"
        case .messagesSnapshot: return "MESSAGES_SNAPSHOT"
        case .activitySnapshot: return "ACTIVITY_SNAPSHOT"
        case .activityDelta: return "ACTIVITY_DELTA"
        case .subagentStarted: return "SUBAGENT_STARTED"
        case .subagentFinished: return "SUBAGENT_FINISHED"
        case .subagentError: return "SUBAGENT_ERROR"
        case .custom: return "CUSTOM"
        case .raw: return "RAW"
        case .unknown(let originalType, _, _, _): return originalType
        }
    }
}

public struct AguiSseFrame: Sendable, Equatable {
    public let seq: Int?
    public let event: AguiEvent
    public let data: JSONObject
    public let rawJson: String

    public init(seq: Int?, event: AguiEvent, data: JSONObject, rawJson: String) {
        self.seq = seq
        self.event = event
        self.data = data
        self.rawJson = rawJson
    }
}

public enum AguiEventParser {
    public static func parse(jsonString: String) throws -> AguiEvent {
        let val = try JSONValue.from(jsonString: jsonString)
        return parse(object: val.objectValue ?? [:])
    }

    public static func parse(object rec: JSONObject) -> AguiEvent {
        let type = rec["type"]?.stringValue ?? "UNKNOWN"
        let ts = rec["timestamp"]?.doubleValue
        let subId = rec["subagentRunId"]?.stringValue

        switch type {
        case "RUN_STARTED":
            return .runStarted(
                threadId: rec["threadId"]?.stringValue ?? "",
                runId: rec["runId"]?.stringValue ?? "",
                parentRunId: rec["parentRunId"]?.stringValue,
                timestamp: ts,
                subagentRunId: subId
            )
        case "RUN_FINISHED":
            return .runFinished(
                threadId: rec["threadId"]?.stringValue ?? "",
                runId: rec["runId"]?.stringValue ?? "",
                result: rec["result"],
                outcome: parseOutcome(rec["outcome"]),
                usage: parseUsageList(rec["usage"]),
                timestamp: ts,
                subagentRunId: subId
            )
        case "RUN_ERROR":
            return .runError(
                message: rec["message"]?.stringValue ?? "Run failed",
                code: rec["code"]?.stringValue,
                timestamp: ts,
                subagentRunId: subId
            )
        case "STEP_STARTED":
            return .stepStarted(stepName: rec["stepName"]?.stringValue ?? "", timestamp: ts, subagentRunId: subId)
        case "STEP_FINISHED":
            return .stepFinished(stepName: rec["stepName"]?.stringValue ?? "", timestamp: ts, subagentRunId: subId)
        case "TEXT_MESSAGE_START":
            return .textMessageStart(
                messageId: rec["messageId"]?.stringValue ?? "",
                role: rec["role"]?.stringValue ?? "assistant",
                name: rec["name"]?.stringValue,
                timestamp: ts,
                subagentRunId: subId
            )
        case "TEXT_MESSAGE_CONTENT":
            return .textMessageContent(
                messageId: rec["messageId"]?.stringValue ?? "",
                delta: rec["delta"]?.stringValue ?? "",
                timestamp: ts,
                subagentRunId: subId
            )
        case "TEXT_MESSAGE_END":
            return .textMessageEnd(messageId: rec["messageId"]?.stringValue ?? "", timestamp: ts, subagentRunId: subId)
        case "TEXT_MESSAGE_CHUNK":
            return .textMessageChunk(
                messageId: rec["messageId"]?.stringValue,
                role: rec["role"]?.stringValue,
                delta: rec["delta"]?.stringValue,
                timestamp: ts,
                subagentRunId: subId
            )
        case "REASONING_START":
            return .reasoningStart(messageId: rec["messageId"]?.stringValue ?? "", timestamp: ts, subagentRunId: subId)
        case "REASONING_MESSAGE_START":
            return .reasoningMessageStart(
                messageId: rec["messageId"]?.stringValue ?? "",
                role: rec["role"]?.stringValue ?? "reasoning",
                timestamp: ts,
                subagentRunId: subId
            )
        case "REASONING_MESSAGE_CONTENT":
            return .reasoningMessageContent(
                messageId: rec["messageId"]?.stringValue ?? "",
                delta: rec["delta"]?.stringValue ?? "",
                timestamp: ts,
                subagentRunId: subId
            )
        case "REASONING_MESSAGE_END":
            return .reasoningMessageEnd(messageId: rec["messageId"]?.stringValue ?? "", timestamp: ts, subagentRunId: subId)
        case "REASONING_MESSAGE_CHUNK":
            return .reasoningMessageChunk(
                messageId: rec["messageId"]?.stringValue,
                delta: rec["delta"]?.stringValue,
                timestamp: ts,
                subagentRunId: subId
            )
        case "REASONING_END":
            return .reasoningEnd(messageId: rec["messageId"]?.stringValue ?? "", timestamp: ts, subagentRunId: subId)
        case "REASONING_ENCRYPTED_VALUE":
            return .reasoningEncryptedValue(
                subtype: rec["subtype"]?.stringValue ?? "message",
                entityId: rec["entityId"]?.stringValue ?? "",
                encryptedValue: rec["encryptedValue"]?.stringValue ?? "",
                timestamp: ts,
                subagentRunId: subId
            )
        case "TOOL_CALL_START":
            return .toolCallStart(
                toolCallId: rec["toolCallId"]?.stringValue ?? "",
                toolCallName: rec["toolCallName"]?.stringValue ?? "",
                parentMessageId: rec["parentMessageId"]?.stringValue,
                timestamp: ts,
                subagentRunId: subId
            )
        case "TOOL_CALL_ARGS":
            return .toolCallArgs(
                toolCallId: rec["toolCallId"]?.stringValue ?? "",
                delta: rec["delta"]?.stringValue ?? "",
                timestamp: ts,
                subagentRunId: subId
            )
        case "TOOL_CALL_END":
            return .toolCallEnd(toolCallId: rec["toolCallId"]?.stringValue ?? "", timestamp: ts, subagentRunId: subId)
        case "TOOL_CALL_RESULT":
            return .toolCallResult(
                messageId: rec["messageId"]?.stringValue ?? "",
                toolCallId: rec["toolCallId"]?.stringValue ?? "",
                content: rec["content"] ?? .string(""),
                role: rec["role"]?.stringValue,
                timestamp: ts,
                subagentRunId: subId
            )
        case "STATE_SNAPSHOT":
            return .stateSnapshot(snapshot: rec["snapshot"] ?? .object([:]), timestamp: ts, subagentRunId: subId)
        case "STATE_DELTA":
            return .stateDelta(delta: parsePatches(rec["delta"]), timestamp: ts, subagentRunId: subId)
        case "MESSAGES_SNAPSHOT":
            let msgs = rec["messages"]?.arrayValue?.compactMap { $0.objectValue } ?? []
            return .messagesSnapshot(messages: msgs, timestamp: ts, subagentRunId: subId)
        case "ACTIVITY_SNAPSHOT":
            return .activitySnapshot(
                messageId: rec["messageId"]?.stringValue ?? "",
                activityType: rec["activityType"]?.stringValue ?? "",
                content: rec["content"]?.objectValue ?? [:],
                replace: rec["replace"]?.boolValue ?? true,
                timestamp: ts,
                subagentRunId: subId
            )
        case "ACTIVITY_DELTA":
            return .activityDelta(
                messageId: rec["messageId"]?.stringValue ?? "",
                activityType: rec["activityType"]?.stringValue ?? "",
                patch: parsePatches(rec["patch"]),
                timestamp: ts,
                subagentRunId: subId
            )
        case "SUBAGENT_STARTED":
            return .subagentStarted(
                subagentRunId: subId ?? "",
                name: rec["name"]?.stringValue ?? "",
                description: rec["description"]?.stringValue,
                parentSubagentRunId: rec["parentSubagentRunId"]?.stringValue,
                timestamp: ts
            )
        case "SUBAGENT_FINISHED":
            return .subagentFinished(
                subagentRunId: subId ?? "",
                result: rec["result"],
                outcome: rec["outcome"]?.objectValue,
                timestamp: ts
            )
        case "SUBAGENT_ERROR":
            return .subagentError(
                subagentRunId: subId ?? "",
                message: rec["message"]?.stringValue ?? "Subagent error",
                code: rec["code"]?.stringValue,
                timestamp: ts
            )
        case "CUSTOM":
            return .custom(
                name: rec["name"]?.stringValue ?? "",
                value: rec["value"],
                timestamp: ts,
                subagentRunId: subId
            )
        case "RAW":
            return .raw(
                event: rec["event"] ?? .object([:]),
                source: rec["source"]?.stringValue,
                timestamp: ts,
                subagentRunId: subId
            )
        default:
            return .unknown(originalType: type, raw: rec, timestamp: ts, subagentRunId: subId)
        }
    }

    private static func parsePatches(_ value: JSONValue?) -> [JsonPatchOperation] {
        guard let arr = value?.arrayValue else { return [] }
        return arr.compactMap { item in
            guard let obj = item.objectValue,
                  let op = obj["op"]?.stringValue,
                  let path = obj["path"]?.stringValue else { return nil }
            return JsonPatchOperation(op: op, path: path, value: obj["value"], from: obj["from"]?.stringValue)
        }
    }

    private static func parseInterrupts(_ value: JSONValue?) -> [AguiInterrupt] {
        guard let arr = value?.arrayValue else { return [] }
        return arr.compactMap { item in
            guard let obj = item.objectValue else { return nil }
            return AguiInterrupt(
                id: obj["id"]?.stringValue ?? "",
                reason: obj["reason"]?.stringValue ?? "",
                message: obj["message"]?.stringValue,
                toolCallId: obj["toolCallId"]?.stringValue,
                responseSchema: obj["responseSchema"]?.objectValue,
                expiresAt: obj["expiresAt"]?.stringValue,
                subagentRunId: obj["subagentRunId"]?.stringValue,
                metadata: obj["metadata"]?.objectValue
            )
        }
    }

    private static func parseOutcome(_ value: JSONValue?) -> RunFinishedOutcome? {
        guard let value else { return nil }
        if let str = value.stringValue {
            return RunFinishedOutcome(type: str)
        }
        guard let obj = value.objectValue, let type = obj["type"]?.stringValue else { return nil }
        return RunFinishedOutcome(
            type: type,
            interrupts: parseInterrupts(obj["interrupts"]),
            result: obj["result"],
            reason: obj["reason"]?.stringValue
        )
    }

    private static func parseUsageList(_ value: JSONValue?) -> [AguiTokenUsage] {
        guard let arr = value?.arrayValue else { return [] }
        return arr.compactMap { item in
            guard let obj = item.objectValue else { return nil }
            return AguiTokenUsage(
                provider: obj["provider"]?.stringValue,
                model: obj["model"]?.stringValue,
                inputTokens: obj["inputTokens"]?.doubleValue,
                outputTokens: obj["outputTokens"]?.doubleValue,
                totalTokens: obj["totalTokens"]?.doubleValue,
                reasoningTokens: obj["reasoningTokens"]?.doubleValue,
                cachedInputTokens: obj["cachedInputTokens"]?.doubleValue,
                cacheWriteInputTokens: obj["cacheWriteInputTokens"]?.doubleValue
            )
        }
    }
}
