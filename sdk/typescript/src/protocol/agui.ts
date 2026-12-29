/**
 * Strongly-typed AG-UI 1.0 event hierarchy and parser aligned with `ag_ui.core`
 * and `saasagent` extensions.
 */

export type JsonPrimitive = string | number | boolean | null;
export type JsonValue = JsonPrimitive | JsonObject | JsonArray;
export interface JsonObject {
  [key: string]: JsonValue | undefined;
}
export type JsonArray = JsonValue[];

// --- AG-UI 1.0 Input Models ---

export interface AguiTool {
  name: string;
  description: string;
  parameters: JsonObject;
}

export interface AguiContext {
  description: string;
  value: string;
}

export interface BinaryInputContent {
  type: "binary";
  mimeType: string;
  id?: string;
  url?: string;
  data?: string;
  filename?: string;
}

export interface RunAgentInput {
  threadId: string;
  runId: string;
  protocolVersion?: string | null;
  parentRunId?: string | null;
  state?: JsonValue;
  messages?: JsonObject[];
  tools?: AguiTool[];
  context?: AguiContext[];
  forwardedProps?: JsonObject | null;
  resume?: JsonObject[] | null;
}

// --- AG-UI 1.0 Shared Structures ---

export interface AguiInterrupt {
  id: string;
  reason: string;
  message?: string | null;
  toolCallId?: string | null;
  responseSchema?: JsonObject | null;
  expiresAt?: string | null;
  subagentRunId?: string | null;
  metadata?: JsonObject | null;
}

export interface AguiTokenUsage {
  provider?: string | null;
  model?: string | null;
  inputTokens?: number | null;
  outputTokens?: number | null;
  totalTokens?: number | null;
  reasoningTokens?: number | null;
  cachedInputTokens?: number | null;
  cacheWriteInputTokens?: number | null;
}

export interface RunFinishedOutcome {
  type: string;
  interrupts?: AguiInterrupt[];
  result?: JsonValue;
  reason?: string | null;
}

export interface JsonPatchOperation {
  op: string;
  path: string;
  value?: JsonValue;
  from?: string;
}

// --- AG-UI 1.0 Discriminated Union Events ---

export interface AguiEventBase {
  type: string;
  timestamp?: number | null;
  subagentRunId?: string | null;
}

export interface RunStartedEvent extends AguiEventBase {
  type: "RUN_STARTED";
  threadId: string;
  runId: string;
  parentRunId?: string | null;
}

export interface RunFinishedEvent extends AguiEventBase {
  type: "RUN_FINISHED";
  threadId: string;
  runId: string;
  result?: JsonValue;
  outcome?: RunFinishedOutcome | null;
  usage: AguiTokenUsage[];
}

export interface RunErrorEvent extends AguiEventBase {
  type: "RUN_ERROR";
  message: string;
  code?: string | null;
}

export interface StepStartedEvent extends AguiEventBase {
  type: "STEP_STARTED";
  stepName: string;
}

export interface StepFinishedEvent extends AguiEventBase {
  type: "STEP_FINISHED";
  stepName: string;
}

export interface TextMessageStartEvent extends AguiEventBase {
  type: "TEXT_MESSAGE_START";
  messageId: string;
  role: string;
  name?: string | null;
}

export interface TextMessageContentEvent extends AguiEventBase {
  type: "TEXT_MESSAGE_CONTENT";
  messageId: string;
  delta: string;
}

export interface TextMessageEndEvent extends AguiEventBase {
  type: "TEXT_MESSAGE_END";
  messageId: string;
}

export interface TextMessageChunkEvent extends AguiEventBase {
  type: "TEXT_MESSAGE_CHUNK";
  messageId?: string | null;
  role?: string | null;
  delta?: string | null;
}

export interface ReasoningStartEvent extends AguiEventBase {
  type: "REASONING_START";
  messageId: string;
}

export interface ReasoningMessageStartEvent extends AguiEventBase {
  type: "REASONING_MESSAGE_START";
  messageId: string;
  role: string;
}

export interface ReasoningMessageContentEvent extends AguiEventBase {
  type: "REASONING_MESSAGE_CONTENT";
  messageId: string;
  delta: string;
}

export interface ReasoningMessageEndEvent extends AguiEventBase {
  type: "REASONING_MESSAGE_END";
  messageId: string;
}

export interface ReasoningMessageChunkEvent extends AguiEventBase {
  type: "REASONING_MESSAGE_CHUNK";
  messageId?: string | null;
  delta?: string | null;
}

export interface ReasoningEndEvent extends AguiEventBase {
  type: "REASONING_END";
  messageId: string;
}

export interface ReasoningEncryptedValueEvent extends AguiEventBase {
  type: "REASONING_ENCRYPTED_VALUE";
  subtype: string;
  entityId: string;
  encryptedValue: string;
}

export interface ToolCallStartEvent extends AguiEventBase {
  type: "TOOL_CALL_START";
  toolCallId: string;
  toolCallName: string;
  parentMessageId?: string | null;
}

export interface ToolCallArgsEvent extends AguiEventBase {
  type: "TOOL_CALL_ARGS";
  toolCallId: string;
  delta: string;
}

export interface ToolCallEndEvent extends AguiEventBase {
  type: "TOOL_CALL_END";
  toolCallId: string;
}

export interface ToolCallResultEvent extends AguiEventBase {
  type: "TOOL_CALL_RESULT";
  messageId: string;
  toolCallId: string;
  content: JsonValue;
  role?: string | null;
}

export interface StateSnapshotEvent extends AguiEventBase {
  type: "STATE_SNAPSHOT";
  snapshot: JsonValue;
}

export interface StateDeltaEvent extends AguiEventBase {
  type: "STATE_DELTA";
  delta: JsonPatchOperation[];
}

export interface MessagesSnapshotEvent extends AguiEventBase {
  type: "MESSAGES_SNAPSHOT";
  messages: JsonObject[];
}

export interface ActivitySnapshotEvent extends AguiEventBase {
  type: "ACTIVITY_SNAPSHOT";
  messageId: string;
  activityType: string;
  content: JsonObject;
  replace: boolean;
}

export interface ActivityDeltaEvent extends AguiEventBase {
  type: "ACTIVITY_DELTA";
  messageId: string;
  activityType: string;
  patch: JsonPatchOperation[];
}

export interface SubagentStartedEvent extends AguiEventBase {
  type: "SUBAGENT_STARTED";
  subagentRunId: string;
  name: string;
  description?: string | null;
  parentSubagentRunId?: string | null;
}

export interface SubagentFinishedEvent extends AguiEventBase {
  type: "SUBAGENT_FINISHED";
  subagentRunId: string;
  result?: JsonValue;
  outcome?: JsonObject | null;
}

export interface SubagentErrorEvent extends AguiEventBase {
  type: "SUBAGENT_ERROR";
  subagentRunId: string;
  message: string;
  code?: string | null;
}

export interface CustomEvent extends AguiEventBase {
  type: "CUSTOM";
  name: string;
  value?: JsonValue;
}

export interface RawEvent extends AguiEventBase {
  type: "RAW";
  event: JsonValue;
  source?: string | null;
}

export interface UnknownEvent extends AguiEventBase {
  type: "UNKNOWN";
  originalType: string;
  raw: JsonObject;
}

export type AguiEvent =
  | RunStartedEvent
  | RunFinishedEvent
  | RunErrorEvent
  | StepStartedEvent
  | StepFinishedEvent
  | TextMessageStartEvent
  | TextMessageContentEvent
  | TextMessageEndEvent
  | TextMessageChunkEvent
  | ReasoningStartEvent
  | ReasoningMessageStartEvent
  | ReasoningMessageContentEvent
  | ReasoningMessageEndEvent
  | ReasoningMessageChunkEvent
  | ReasoningEndEvent
  | ReasoningEncryptedValueEvent
  | ToolCallStartEvent
  | ToolCallArgsEvent
  | ToolCallEndEvent
  | ToolCallResultEvent
  | StateSnapshotEvent
  | StateDeltaEvent
  | MessagesSnapshotEvent
  | ActivitySnapshotEvent
  | ActivityDeltaEvent
  | SubagentStartedEvent
  | SubagentFinishedEvent
  | SubagentErrorEvent
  | CustomEvent
  | RawEvent
  | UnknownEvent;

/**
 * SSE frame carrying both new strongly-typed fields (`seq`, `event`, `rawJson`)
 * and backward-compatible fields (`id`, `data`).
 */
export interface AguiSseFrame<T = Record<string, unknown>> {
  seq: number | null;
  id: number | null;
  event: AguiEvent;
  data: T;
  rawJson: string;
}

function asObject(val: unknown): JsonObject | null {
  return val !== null && typeof val === "object" && !Array.isArray(val) ? (val as JsonObject) : null;
}

function asString(val: unknown): string | null {
  return typeof val === "string" ? val : null;
}

function asNumber(val: unknown): number | null {
  return typeof val === "number" && Number.isFinite(val) ? val : null;
}

function asBoolean(val: unknown): boolean | null {
  return typeof val === "boolean" ? val : null;
}

function parsePatches(val: unknown): JsonPatchOperation[] {
  if (!Array.isArray(val)) return [];
  const out: JsonPatchOperation[] = [];
  for (const item of val) {
    const obj = asObject(item);
    if (!obj) continue;
    const op = asString(obj.op);
    const path = asString(obj.path);
    if (!op || path === null) continue;
    const entry: JsonPatchOperation = { op, path };
    if ("value" in obj) entry.value = obj.value as JsonValue;
    const from = asString(obj.from);
    if (from !== null) entry.from = from;
    out.push(entry);
  }
  return out;
}

function parseInterrupts(val: unknown): AguiInterrupt[] {
  if (!Array.isArray(val)) return [];
  const out: AguiInterrupt[] = [];
  for (const item of val) {
    const obj = asObject(item);
    if (!obj) continue;
    const id = asString(obj.id) ?? "";
    const reason = asString(obj.reason) ?? "";
    out.push({
      id,
      reason,
      message: asString(obj.message),
      toolCallId: asString(obj.toolCallId),
      responseSchema: asObject(obj.responseSchema),
      expiresAt: asString(obj.expiresAt),
      subagentRunId: asString(obj.subagentRunId),
      metadata: asObject(obj.metadata),
    });
  }
  return out;
}

function parseOutcome(val: unknown): RunFinishedOutcome | null {
  if (typeof val === "string") {
    return { type: val, interrupts: [] };
  }
  const obj = asObject(val);
  if (!obj) return null;
  const type = asString(obj.type);
  if (!type) return null;
  return {
    type,
    interrupts: parseInterrupts(obj.interrupts),
    result: "result" in obj ? (obj.result as JsonValue) : undefined,
    reason: asString(obj.reason),
  };
}

function parseUsageList(val: unknown): AguiTokenUsage[] {
  if (!Array.isArray(val)) return [];
  const out: AguiTokenUsage[] = [];
  for (const item of val) {
    const obj = asObject(item);
    if (!obj) continue;
    out.push({
      provider: asString(obj.provider),
      model: asString(obj.model),
      inputTokens: asNumber(obj.inputTokens),
      outputTokens: asNumber(obj.outputTokens),
      totalTokens: asNumber(obj.totalTokens),
      reasoningTokens: asNumber(obj.reasoningTokens),
      cachedInputTokens: asNumber(obj.cachedInputTokens),
      cacheWriteInputTokens: asNumber(obj.cacheWriteInputTokens),
    });
  }
  return out;
}

export const AguiEventParser = {
  parse(raw: string | JsonObject): AguiEvent {
    const obj = typeof raw === "string" ? (JSON.parse(raw) as unknown) : raw;
    const rec = asObject(obj);
    if (!rec) {
      return {
        type: "UNKNOWN",
        originalType: "UNKNOWN",
        timestamp: null,
        subagentRunId: null,
        raw: {},
      };
    }

    const type = asString(rec.type) ?? "UNKNOWN";
    const timestamp = asNumber(rec.timestamp);
    const subagentRunId = asString(rec.subagentRunId);

    switch (type) {
      case "RUN_STARTED":
        return {
          type: "RUN_STARTED",
          timestamp,
          subagentRunId,
          threadId: asString(rec.threadId) ?? "",
          runId: asString(rec.runId) ?? "",
          parentRunId: asString(rec.parentRunId),
        };
      case "RUN_FINISHED":
        return {
          type: "RUN_FINISHED",
          timestamp,
          subagentRunId,
          threadId: asString(rec.threadId) ?? "",
          runId: asString(rec.runId) ?? "",
          result: "result" in rec ? (rec.result as JsonValue) : undefined,
          outcome: parseOutcome(rec.outcome),
          usage: parseUsageList(rec.usage),
        };
      case "RUN_ERROR":
        return {
          type: "RUN_ERROR",
          timestamp,
          subagentRunId,
          message: asString(rec.message) ?? "Run failed",
          code: asString(rec.code),
        };
      case "STEP_STARTED":
        return {
          type: "STEP_STARTED",
          timestamp,
          subagentRunId,
          stepName: asString(rec.stepName) ?? "",
        };
      case "STEP_FINISHED":
        return {
          type: "STEP_FINISHED",
          timestamp,
          subagentRunId,
          stepName: asString(rec.stepName) ?? "",
        };
      case "TEXT_MESSAGE_START":
        return {
          type: "TEXT_MESSAGE_START",
          timestamp,
          subagentRunId,
          messageId: asString(rec.messageId) ?? "",
          role: asString(rec.role) ?? "assistant",
          name: asString(rec.name),
        };
      case "TEXT_MESSAGE_CONTENT":
        return {
          type: "TEXT_MESSAGE_CONTENT",
          timestamp,
          subagentRunId,
          messageId: asString(rec.messageId) ?? "",
          delta: asString(rec.delta) ?? "",
        };
      case "TEXT_MESSAGE_END":
        return {
          type: "TEXT_MESSAGE_END",
          timestamp,
          subagentRunId,
          messageId: asString(rec.messageId) ?? "",
        };
      case "TEXT_MESSAGE_CHUNK":
        return {
          type: "TEXT_MESSAGE_CHUNK",
          timestamp,
          subagentRunId,
          messageId: asString(rec.messageId),
          role: asString(rec.role),
          delta: asString(rec.delta),
        };
      case "REASONING_START":
        return {
          type: "REASONING_START",
          timestamp,
          subagentRunId,
          messageId: asString(rec.messageId) ?? "",
        };
      case "REASONING_MESSAGE_START":
        return {
          type: "REASONING_MESSAGE_START",
          timestamp,
          subagentRunId,
          messageId: asString(rec.messageId) ?? "",
          role: asString(rec.role) ?? "reasoning",
        };
      case "REASONING_MESSAGE_CONTENT":
        return {
          type: "REASONING_MESSAGE_CONTENT",
          timestamp,
          subagentRunId,
          messageId: asString(rec.messageId) ?? "",
          delta: asString(rec.delta) ?? "",
        };
      case "REASONING_MESSAGE_END":
        return {
          type: "REASONING_MESSAGE_END",
          timestamp,
          subagentRunId,
          messageId: asString(rec.messageId) ?? "",
        };
      case "REASONING_MESSAGE_CHUNK":
        return {
          type: "REASONING_MESSAGE_CHUNK",
          timestamp,
          subagentRunId,
          messageId: asString(rec.messageId),
          delta: asString(rec.delta),
        };
      case "REASONING_END":
        return {
          type: "REASONING_END",
          timestamp,
          subagentRunId,
          messageId: asString(rec.messageId) ?? "",
        };
      case "REASONING_ENCRYPTED_VALUE":
        return {
          type: "REASONING_ENCRYPTED_VALUE",
          timestamp,
          subagentRunId,
          subtype: asString(rec.subtype) ?? "message",
          entityId: asString(rec.entityId) ?? "",
          encryptedValue: asString(rec.encryptedValue) ?? "",
        };
      case "TOOL_CALL_START":
        return {
          type: "TOOL_CALL_START",
          timestamp,
          subagentRunId,
          toolCallId: asString(rec.toolCallId) ?? "",
          toolCallName: asString(rec.toolCallName) ?? "",
          parentMessageId: asString(rec.parentMessageId),
        };
      case "TOOL_CALL_ARGS":
        return {
          type: "TOOL_CALL_ARGS",
          timestamp,
          subagentRunId,
          toolCallId: asString(rec.toolCallId) ?? "",
          delta: asString(rec.delta) ?? "",
        };
      case "TOOL_CALL_END":
        return {
          type: "TOOL_CALL_END",
          timestamp,
          subagentRunId,
          toolCallId: asString(rec.toolCallId) ?? "",
        };
      case "TOOL_CALL_RESULT":
        return {
          type: "TOOL_CALL_RESULT",
          timestamp,
          subagentRunId,
          messageId: asString(rec.messageId) ?? "",
          toolCallId: asString(rec.toolCallId) ?? "",
          content: "content" in rec ? (rec.content as JsonValue) : "",
          role: asString(rec.role),
        };
      case "STATE_SNAPSHOT":
        return {
          type: "STATE_SNAPSHOT",
          timestamp,
          subagentRunId,
          snapshot: "snapshot" in rec ? (rec.snapshot as JsonValue) : {},
        };
      case "STATE_DELTA":
        return {
          type: "STATE_DELTA",
          timestamp,
          subagentRunId,
          delta: parsePatches(rec.delta),
        };
      case "MESSAGES_SNAPSHOT":
        return {
          type: "MESSAGES_SNAPSHOT",
          timestamp,
          subagentRunId,
          messages: Array.isArray(rec.messages)
            ? rec.messages.map((m) => asObject(m)).filter((m): m is JsonObject => m !== null)
            : [],
        };
      case "ACTIVITY_SNAPSHOT":
        return {
          type: "ACTIVITY_SNAPSHOT",
          timestamp,
          subagentRunId,
          messageId: asString(rec.messageId) ?? "",
          activityType: asString(rec.activityType) ?? "",
          content: asObject(rec.content) ?? {},
          replace: asBoolean(rec.replace) ?? true,
        };
      case "ACTIVITY_DELTA":
        return {
          type: "ACTIVITY_DELTA",
          timestamp,
          subagentRunId,
          messageId: asString(rec.messageId) ?? "",
          activityType: asString(rec.activityType) ?? "",
          patch: parsePatches(rec.patch),
        };
      case "SUBAGENT_STARTED":
        return {
          type: "SUBAGENT_STARTED",
          timestamp,
          subagentRunId: subagentRunId ?? "",
          name: asString(rec.name) ?? "",
          description: asString(rec.description),
          parentSubagentRunId: asString(rec.parentSubagentRunId),
        };
      case "SUBAGENT_FINISHED":
        return {
          type: "SUBAGENT_FINISHED",
          timestamp,
          subagentRunId: subagentRunId ?? "",
          result: "result" in rec ? (rec.result as JsonValue) : undefined,
          outcome: asObject(rec.outcome),
        };
      case "SUBAGENT_ERROR":
        return {
          type: "SUBAGENT_ERROR",
          timestamp,
          subagentRunId: subagentRunId ?? "",
          message: asString(rec.message) ?? "Subagent error",
          code: asString(rec.code),
        };
      case "CUSTOM":
        return {
          type: "CUSTOM",
          timestamp,
          subagentRunId,
          name: asString(rec.name) ?? "",
          value: "value" in rec ? (rec.value as JsonValue) : undefined,
        };
      case "RAW":
        return {
          type: "RAW",
          timestamp,
          subagentRunId,
          event: "event" in rec ? (rec.event as JsonValue) : {},
          source: asString(rec.source),
        };
      default:
        return {
          type: "UNKNOWN",
          originalType: type,
          timestamp,
          subagentRunId,
          raw: rec,
        };
    }
  },
} as const;
