import type {
  AguiEvent,
  AguiInterrupt,
  AguiTokenUsage,
  JsonObject,
  JsonValue,
} from "../protocol/agui.ts";
import { A2uiSurfaceEngine, type A2uiSurfaceModel } from "./a2ui.ts";
import { JsonPatchApplier } from "./jsonPatch.ts";

export interface StreamingTextMessage {
  messageId: string;
  role: string;
  text: string;
  isComplete: boolean;
  subagentRunId?: string | null;
}

export interface StreamingReasoningMessage {
  messageId: string;
  text: string;
  isComplete: boolean;
  subagentRunId?: string | null;
}

export interface ToolCallState {
  toolCallId: string;
  toolCallName: string;
  parentMessageId?: string | null;
  argsJson: string;
  result?: JsonValue;
  isFinished: boolean;
  subagentRunId?: string | null;
  displayName?: string | null;
}

export interface ProviderNativeToolState {
  callId: string;
  toolType: string;
  phase: string;
  status: string;
  query?: string | null;
  queries: string[];
  sources: JsonObject[];
  code?: string | null;
  arguments?: string | null;
  serverLabel?: string | null;
  toolName?: string | null;
  result?: JsonObject | null;
  isFinished: boolean;
  subagentRunId?: string | null;
}

export interface SubagentBranchState {
  subagentRunId: string;
  name: string;
  description?: string | null;
  parentSubagentRunId?: string | null;
  status: string;
  errorMessage?: string | null;
}

export interface ActivitySurfaceState {
  messageId: string;
  activityType: string;
  content: JsonObject;
  subagentRunId?: string | null;
}

export const RunPhase = {
  IDLE: "IDLE",
  QUEUED_LOCAL: "QUEUED_LOCAL",
  STARTING: "STARTING",
  STREAMING: "STREAMING",
  THINKING: "THINKING",
  INTERRUPTED: "INTERRUPTED",
  COMPLETED: "COMPLETED",
  CANCELLED: "CANCELLED",
  FAILED: "FAILED",
} as const;

export type RunPhase = (typeof RunPhase)[keyof typeof RunPhase];

export interface RunUiState {
  runId: string | null;
  threadId: string | null;
  lastSeq: number;
  phase: RunPhase;
  activeSteps: ReadonlySet<string>;
  messages: StreamingTextMessage[];
  reasoningMessages: StreamingReasoningMessage[];
  toolCalls: ToolCallState[];
  toolDisplayNames: Record<string, string>;
  providerNativeTools: ProviderNativeToolState[];
  subagents: Record<string, SubagentBranchState>;
  activities: Record<string, ActivitySurfaceState>;
  sharedState: JsonValue;
  interrupts: AguiInterrupt[];
  usage: AguiTokenUsage[];
  errorCode: string | null;
  errorMessage: string | null;
  /** Convenience lookup for `a2ui-surface` activities emitted by `saasagent` A2UI service. */
  readonly a2uiSurfaces: ActivitySurfaceState[];
  /** Parsed and reduced A2UI v1.0 / v0.9 surface models from `a2uiSurfaces`. */
  readonly parsedA2uiSurfaces: A2uiSurfaceModel[];
  /** Convenience lookup for `PROGRESS` heartbeat snapshots emitted by `AguiProtocolBridgePlugin`. */
  readonly progressActivities: ActivitySurfaceState[];
  /** True when paused for an async background LRO tool (`reason === "long_running_tool"`). */
  readonly isAwaitingBackgroundTool: boolean;
  /** True when paused for interactive human confirmation/approval (HITL). */
  readonly isAwaitingHumanApproval: boolean;
}

type RunUiStateData = Omit<
  RunUiState,
  | "a2uiSurfaces"
  | "parsedA2uiSurfaces"
  | "progressActivities"
  | "isAwaitingBackgroundTool"
  | "isAwaitingHumanApproval"
>;

function makeRunUiState(data: RunUiStateData): RunUiState {
  return {
    ...data,
    get a2uiSurfaces(): ActivitySurfaceState[] {
      return Object.values(this.activities).filter((a) => a.activityType === "a2ui-surface");
    },
    get parsedA2uiSurfaces(): A2uiSurfaceModel[] {
      return A2uiSurfaceEngine.fromActivities(this.a2uiSurfaces);
    },
    get progressActivities(): ActivitySurfaceState[] {
      return Object.values(this.activities).filter((a) => a.activityType === "PROGRESS");
    },
    get isAwaitingBackgroundTool(): boolean {
      return (
        this.phase === RunPhase.INTERRUPTED &&
        this.interrupts.length > 0 &&
        this.interrupts.every((i) => i.reason === "long_running_tool")
      );
    },
    get isAwaitingHumanApproval(): boolean {
      return this.phase === RunPhase.INTERRUPTED && !this.isAwaitingBackgroundTool;
    },
  };
}

export function createInitialRunUiState(overrides?: Partial<RunUiStateData>): RunUiState {
  return makeRunUiState({
    runId: overrides?.runId ?? null,
    threadId: overrides?.threadId ?? null,
    lastSeq: overrides?.lastSeq ?? 0,
    phase: overrides?.phase ?? RunPhase.IDLE,
    activeSteps: overrides?.activeSteps ?? new Set<string>(),
    messages: overrides?.messages ?? [],
    reasoningMessages: overrides?.reasoningMessages ?? [],
    toolCalls: overrides?.toolCalls ?? [],
    toolDisplayNames: overrides?.toolDisplayNames ?? {},
    providerNativeTools: overrides?.providerNativeTools ?? [],
    subagents: overrides?.subagents ?? {},
    activities: overrides?.activities ?? {},
    sharedState: overrides?.sharedState ?? {},
    interrupts: overrides?.interrupts ?? [],
    usage: overrides?.usage ?? [],
    errorCode: overrides?.errorCode ?? null,
    errorMessage: overrides?.errorMessage ?? null,
  });
}

function isPlainObject(val: JsonValue): val is JsonObject {
  return val !== null && typeof val === "object" && !Array.isArray(val);
}

/**
 * Pure deterministic reducer folding AG-UI 1.0 events into immutable `RunUiState`.
 */
export class AguiEventReducer {
  private state: RunUiState;
  private readonly messageOrder: string[] = [];
  private readonly messagesById = new Map<string, StreamingTextMessage>();
  private readonly reasoningById = new Map<string, StreamingReasoningMessage>();
  private readonly toolsById = new Map<string, ToolCallState>();
  private readonly toolDisplayNames = new Map<string, string>();
  private readonly providerNativeOrder: string[] = [];
  private readonly providerNativeById = new Map<string, ProviderNativeToolState>();
  private readonly subagentsById = new Map<string, SubagentBranchState>();
  private readonly activitiesById = new Map<string, ActivitySurfaceState>();
  private readonly activeSteps = new Set<string>();

  constructor(initialState: RunUiState = createInitialRunUiState()) {
    this.state = initialState;
    for (const msg of initialState.messages) {
      this.messageOrder.push(msg.messageId);
      this.messagesById.set(msg.messageId, msg);
    }
    for (const r of initialState.reasoningMessages) {
      this.reasoningById.set(r.messageId, r);
    }
    for (const tc of initialState.toolCalls) {
      this.toolsById.set(tc.toolCallId, tc);
    }
    for (const [k, v] of Object.entries(initialState.toolDisplayNames)) {
      this.toolDisplayNames.set(k, v);
    }
    for (const pnt of initialState.providerNativeTools) {
      this.providerNativeOrder.push(pnt.callId);
      this.providerNativeById.set(pnt.callId, pnt);
    }
    for (const [k, v] of Object.entries(initialState.subagents)) {
      this.subagentsById.set(k, v);
    }
    for (const [k, v] of Object.entries(initialState.activities)) {
      this.activitiesById.set(k, v);
    }
    for (const s of initialState.activeSteps) {
      this.activeSteps.add(s);
    }
  }

  snapshot(): RunUiState {
    return this.state;
  }

  apply(seq: number | null | undefined, event: AguiEvent): RunUiState {
    if (seq !== null && seq !== undefined && seq <= this.state.lastSeq && this.state.lastSeq > 0) {
      return this.state;
    }
    const nextSeq =
      seq !== null && seq !== undefined && seq > this.state.lastSeq ? seq : this.state.lastSeq;

    let runId = this.state.runId;
    let threadId = this.state.threadId;
    let phase: RunPhase = this.state.phase;
    let sharedState = this.state.sharedState;
    let interrupts = this.state.interrupts;
    let usage = this.state.usage;
    let errorCode = this.state.errorCode;
    let errorMessage = this.state.errorMessage;

    switch (event.type) {
      case "RUN_STARTED":
        runId = event.runId.trim().length > 0 ? event.runId : runId;
        threadId = event.threadId.trim().length > 0 ? event.threadId : threadId;
        phase = RunPhase.STREAMING;
        errorCode = null;
        errorMessage = null;
        break;

      case "STEP_STARTED":
        this.activeSteps.add(event.stepName);
        if (event.stepName === "thinking" && phase === RunPhase.STREAMING) {
          phase = RunPhase.THINKING;
        }
        break;

      case "STEP_FINISHED":
        this.activeSteps.delete(event.stepName);
        if (event.stepName === "thinking" && phase === RunPhase.THINKING) {
          phase = RunPhase.STREAMING;
        }
        break;

      case "TEXT_MESSAGE_START": {
        if (phase === RunPhase.THINKING) phase = RunPhase.STREAMING;
        if (!this.messagesById.has(event.messageId)) {
          this.messageOrder.push(event.messageId);
          this.messagesById.set(event.messageId, {
            messageId: event.messageId,
            role: event.role,
            text: "",
            isComplete: false,
            subagentRunId: event.subagentRunId,
          });
        }
        break;
      }

      case "TEXT_MESSAGE_CONTENT": {
        if (phase === RunPhase.THINKING) phase = RunPhase.STREAMING;
        let prev = this.messagesById.get(event.messageId);
        if (!prev) {
          prev = {
            messageId: event.messageId,
            role: "assistant",
            text: "",
            isComplete: false,
            subagentRunId: event.subagentRunId,
          };
          this.messageOrder.push(event.messageId);
        }
        this.messagesById.set(event.messageId, { ...prev, text: prev.text + event.delta });
        break;
      }

      case "TEXT_MESSAGE_END": {
        const prev = this.messagesById.get(event.messageId);
        if (prev) {
          this.messagesById.set(event.messageId, { ...prev, isComplete: true });
        }
        break;
      }

      case "TEXT_MESSAGE_CHUNK": {
        const id = event.messageId ?? `chunk_${this.messageOrder.length}`;
        let prev = this.messagesById.get(id);
        if (!prev) {
          prev = {
            messageId: id,
            role: event.role ?? "assistant",
            text: "",
            isComplete: false,
            subagentRunId: event.subagentRunId,
          };
          this.messageOrder.push(id);
        }
        this.messagesById.set(id, { ...prev, text: prev.text + (event.delta ?? "") });
        break;
      }

      case "REASONING_START":
      case "REASONING_MESSAGE_START": {
        phase = RunPhase.THINKING;
        if (!this.reasoningById.has(event.messageId)) {
          this.reasoningById.set(event.messageId, {
            messageId: event.messageId,
            text: "",
            isComplete: false,
            subagentRunId: event.subagentRunId,
          });
        }
        break;
      }

      case "REASONING_MESSAGE_CONTENT": {
        const prev = this.reasoningById.get(event.messageId) ?? {
          messageId: event.messageId,
          text: "",
          isComplete: false,
          subagentRunId: event.subagentRunId,
        };
        this.reasoningById.set(event.messageId, { ...prev, text: prev.text + event.delta });
        break;
      }

      case "REASONING_MESSAGE_CHUNK": {
        const id = event.messageId ?? `reasoning_${this.reasoningById.size}`;
        const prev = this.reasoningById.get(id) ?? {
          messageId: id,
          text: "",
          isComplete: false,
          subagentRunId: event.subagentRunId,
        };
        this.reasoningById.set(id, { ...prev, text: prev.text + (event.delta ?? "") });
        break;
      }

      case "REASONING_MESSAGE_END":
      case "REASONING_END": {
        const prev = this.reasoningById.get(event.messageId);
        if (prev) {
          this.reasoningById.set(event.messageId, { ...prev, isComplete: true });
        }
        break;
      }

      case "TOOL_CALL_START":
        this.toolsById.set(event.toolCallId, {
          toolCallId: event.toolCallId,
          toolCallName: event.toolCallName,
          parentMessageId: event.parentMessageId,
          argsJson: "",
          result: undefined,
          isFinished: false,
          subagentRunId: event.subagentRunId,
          displayName: this.toolDisplayNames.get(event.toolCallName) ?? null,
        });
        break;

      case "TOOL_CALL_ARGS": {
        const prev = this.toolsById.get(event.toolCallId) ?? {
          toolCallId: event.toolCallId,
          toolCallName: "",
          parentMessageId: null,
          argsJson: "",
          result: undefined,
          isFinished: false,
          subagentRunId: event.subagentRunId,
        };
        this.toolsById.set(event.toolCallId, { ...prev, argsJson: prev.argsJson + event.delta });
        break;
      }

      case "TOOL_CALL_END": {
        const prev = this.toolsById.get(event.toolCallId);
        if (prev) {
          this.toolsById.set(event.toolCallId, { ...prev, isFinished: true });
        }
        break;
      }

      case "TOOL_CALL_RESULT": {
        const prev = this.toolsById.get(event.toolCallId) ?? {
          toolCallId: event.toolCallId,
          toolCallName: "",
          parentMessageId: null,
          argsJson: "",
          result: undefined,
          isFinished: false,
          subagentRunId: event.subagentRunId,
        };
        this.toolsById.set(event.toolCallId, {
          ...prev,
          result: event.content,
          isFinished: true,
        });
        break;
      }

      case "STATE_SNAPSHOT":
        sharedState = event.snapshot;
        break;

      case "STATE_DELTA":
        sharedState = JsonPatchApplier.apply(sharedState, event.delta);
        break;

      case "ACTIVITY_SNAPSHOT": {
        const existing = this.activitiesById.get(event.messageId);
        if (event.replace || !existing) {
          this.activitiesById.set(event.messageId, {
            messageId: event.messageId,
            activityType: event.activityType,
            content: event.content,
            subagentRunId: event.subagentRunId,
          });
        }
        break;
      }

      case "ACTIVITY_DELTA": {
        const existing = this.activitiesById.get(event.messageId);
        if (existing) {
          const patched = JsonPatchApplier.apply(existing.content, event.patch);
          if (isPlainObject(patched)) {
            this.activitiesById.set(event.messageId, { ...existing, content: patched });
          }
        }
        break;
      }

      case "SUBAGENT_STARTED":
        this.subagentsById.set(event.subagentRunId, {
          subagentRunId: event.subagentRunId,
          name: event.name,
          description: event.description,
          parentSubagentRunId: event.parentSubagentRunId,
          status: "running",
          errorMessage: null,
        });
        break;

      case "SUBAGENT_FINISHED": {
        const prev = this.subagentsById.get(event.subagentRunId);
        if (prev) {
          this.subagentsById.set(event.subagentRunId, { ...prev, status: "finished" });
        }
        break;
      }

      case "SUBAGENT_ERROR": {
        const prev = this.subagentsById.get(event.subagentRunId);
        if (prev) {
          this.subagentsById.set(event.subagentRunId, {
            ...prev,
            status: "error",
            errorMessage: event.message,
          });
        }
        break;
      }

      case "RUN_FINISHED":
        usage = event.usage;
        if (event.outcome?.type === "interrupt") {
          phase = RunPhase.INTERRUPTED;
          interrupts = event.outcome.interrupts ?? [];
        } else if (event.outcome?.type === "cancelled") {
          phase = RunPhase.CANCELLED;
        } else {
          phase = RunPhase.COMPLETED;
        }
        break;

      case "RUN_ERROR":
        phase = RunPhase.FAILED;
        errorCode = event.code ?? null;
        errorMessage = event.message;
        break;

      case "CUSTOM": {
        if (event.name === "adk_tool_display_names" && event.value !== undefined && isPlainObject(event.value)) {
          const rawMap = event.value.tool_display_names;
          if (rawMap && typeof rawMap === "object" && !Array.isArray(rawMap)) {
            for (const [k, v] of Object.entries(rawMap)) {
              if (typeof v === "string" && v.trim().length > 0) {
                this.toolDisplayNames.set(k, v.trim());
              }
            }
            for (const [tcId, tc] of this.toolsById.entries()) {
              const title = this.toolDisplayNames.get(tc.toolCallName);
              if (title) {
                this.toolsById.set(tcId, { ...tc, displayName: title });
              }
            }
          }
        } else if (
          event.name === "provider_native_tool_progress" &&
          event.value !== undefined &&
          isPlainObject(event.value)
        ) {
          this.applyProviderNativeToolEvent(event.value, false, event.subagentRunId);
        } else if (
          event.name === "provider_native_tool_result" &&
          event.value !== undefined &&
          isPlainObject(event.value)
        ) {
          this.applyProviderNativeToolEvent(event.value, true, event.subagentRunId);
        }
        break;
      }

      case "MESSAGES_SNAPSHOT":
      case "REASONING_ENCRYPTED_VALUE":
      case "RAW":
      case "UNKNOWN":
        break;
    }

    const toolDisplayNames: Record<string, string> = {};
    for (const [k, v] of this.toolDisplayNames.entries()) {
      toolDisplayNames[k] = v;
    }
    const subagents: Record<string, SubagentBranchState> = {};
    for (const [k, v] of this.subagentsById.entries()) {
      subagents[k] = v;
    }
    const activities: Record<string, ActivitySurfaceState> = {};
    for (const [k, v] of this.activitiesById.entries()) {
      activities[k] = v;
    }
    const messages: StreamingTextMessage[] = [];
    for (const id of this.messageOrder) {
      const m = this.messagesById.get(id);
      if (m) messages.push(m);
    }

    const providerNativeTools: ProviderNativeToolState[] = [];
    for (const cid of this.providerNativeOrder) {
      const pnt = this.providerNativeById.get(cid);
      if (pnt) providerNativeTools.push(pnt);
    }

    this.state = makeRunUiState({
      runId,
      threadId,
      lastSeq: nextSeq,
      phase,
      activeSteps: new Set(this.activeSteps),
      messages,
      reasoningMessages: Array.from(this.reasoningById.values()),
      toolCalls: Array.from(this.toolsById.values()),
      toolDisplayNames,
      providerNativeTools,
      subagents,
      activities,
      sharedState,
      interrupts,
      usage,
      errorCode,
      errorMessage,
    });
    return this.state;
  }

  private applyProviderNativeToolEvent(
    payload: JsonObject,
    isResult: boolean,
    subagentRunId?: string | null,
  ): void {
    const nonEmptyStr = (val: JsonValue | undefined): string | null => {
      if (typeof val === "string") {
        const trimmed = val.trim();
        return trimmed.length > 0 ? trimmed : null;
      }
      return null;
    };

    const toolType = nonEmptyStr(payload.tool_type);
    if (!toolType) return;
    if (!isResult && toolType === "annotation") return;

    const item = payload.item !== undefined && isPlainObject(payload.item) ? payload.item : {};
    const action = payload.action !== undefined && isPlainObject(payload.action) ? payload.action : {};
    const itemAction = item.action !== undefined && isPlainObject(item.action) ? item.action : {};

    let callId: string | null = null;
    if (isResult) {
      callId =
        nonEmptyStr(payload.call_id) ??
        nonEmptyStr(payload.approval_request_id) ??
        nonEmptyStr(payload.item_id);
      if (!callId) {
        for (const cid of this.providerNativeOrder) {
          const cand = this.providerNativeById.get(cid);
          if (cand && cand.toolType === toolType && !cand.result) {
            callId = cid;
            break;
          }
        }
      }
    } else {
      callId =
        nonEmptyStr(payload.call_id) ??
        nonEmptyStr(payload.item_id) ??
        nonEmptyStr(item.id) ??
        nonEmptyStr(payload.approval_request_id);
      if (!callId && payload.output_index !== undefined && payload.output_index !== null) {
        callId = `${toolType}_${String(payload.output_index)}`;
      }
      if (!callId) {
        for (const cid of this.providerNativeOrder) {
          const cand = this.providerNativeById.get(cid);
          if (cand && cand.toolType === toolType && !cand.isFinished) {
            callId = cid;
            break;
          }
        }
      }
    }
    if (!callId) {
      callId = `${toolType}_${this.providerNativeOrder.length}`;
    }

    const prev = this.providerNativeById.get(callId);
    if (!prev) {
      this.providerNativeOrder.push(callId);
    }

    const queries = prev ? [...prev.queries] : [];
    const addQuery = (raw: JsonValue | undefined): void => {
      if (typeof raw === "string") {
        const q = raw.trim();
        if (q.length > 0 && !queries.includes(q)) queries.push(q);
      } else if (Array.isArray(raw)) {
        for (const entry of raw) {
          if (typeof entry === "string") {
            const q = entry.trim();
            if (q.length > 0 && !queries.includes(q)) queries.push(q);
          }
        }
      }
    };
    addQuery(payload.query);
    addQuery(payload.queries);
    addQuery(action.query);
    addQuery(action.queries);
    addQuery(itemAction.query);
    addQuery(itemAction.queries);
    addQuery(item.queries);

    const sources = prev ? [...prev.sources] : [];
    const sourceKey = (obj: JsonObject): string =>
      nonEmptyStr(obj.url) ?? nonEmptyStr(obj.file_id) ?? JSON.stringify(obj);
    const seenSourceKeys = new Set<string>(sources.map(sourceKey));
    const addSources = (raw: JsonValue | undefined): void => {
      if (!Array.isArray(raw)) return;
      for (const entry of raw) {
        if (isPlainObject(entry)) {
          const sk = sourceKey(entry);
          if (!seenSourceKeys.has(sk)) {
            seenSourceKeys.add(sk);
            sources.push({ ...entry });
          }
        }
      }
    };
    addSources(payload.sources);
    addSources(action.sources);
    addSources(itemAction.sources);
    addSources(item.results);

    const rawPhase = nonEmptyStr(payload.phase) ?? (isResult ? "completed" : "in_progress");
    let code: string | null = prev?.code ?? null;
    if (rawPhase === "code_delta" && typeof payload.delta === "string") {
      code = (code ?? "") + payload.delta;
    } else if (typeof payload.code === "string") {
      code = payload.code;
    } else if (typeof item.code === "string") {
      code = item.code;
    }

    let args: string | null = prev?.arguments ?? null;
    if (rawPhase === "arguments_delta" && typeof payload.delta === "string") {
      args = (args ?? "") + payload.delta;
    } else if (typeof payload.arguments === "string") {
      args = payload.arguments;
    } else if (typeof item.arguments === "string") {
      args = item.arguments;
    }

    const serverLabel =
      nonEmptyStr(payload.server_label) ?? nonEmptyStr(item.server_label) ?? prev?.serverLabel ?? null;
    const toolName =
      nonEmptyStr(payload.name) ?? nonEmptyStr(item.name) ?? prev?.toolName ?? null;

    const rawStatus = (nonEmptyStr(payload.status) ?? "").toLowerCase();
    let status: string;
    let phase: string;
    let result: JsonObject | null = prev?.result ?? null;
    let isFinished: boolean;

    if (isResult) {
      status = rawStatus.length > 0 ? rawStatus : "completed";
      phase = status === "failed" ? "failed" : "completed";
      result = { ...payload };
      isFinished = true;
    } else {
      if (rawPhase === "failed" || rawStatus === "failed") {
        status = "failed";
      } else if (rawPhase === "completed" || rawPhase === "done" || rawStatus === "completed") {
        status = "completed";
      } else if (prev?.isFinished) {
        status = prev.status;
      } else {
        status = "in_progress";
      }
      phase = rawPhase;
      isFinished =
        Boolean(prev?.isFinished) ||
        phase === "completed" ||
        phase === "done" ||
        phase === "failed" ||
        status === "completed" ||
        status === "failed";
      if (phase === "done" && Object.keys(item).length > 0 && !result) {
        result = { ...item };
      }
    }

    this.providerNativeById.set(callId, {
      callId,
      toolType,
      phase,
      status,
      query: queries[0] ?? null,
      queries,
      sources,
      code,
      arguments: args,
      serverLabel,
      toolName,
      result,
      isFinished,
      subagentRunId: prev?.subagentRunId ?? subagentRunId ?? null,
    });
  }
}
