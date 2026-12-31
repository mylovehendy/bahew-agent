import type { AguiEvent, JsonObject, JsonValue } from "../protocol/agui.ts";
import {
  type ConversationWebSocketClient,
  WsConnectionState,
  type WsServerMessage,
} from "../transport/websocket.ts";
import { base64ToUint8Array } from "../utils/encoding.ts";
import { StateStore, type ReadonlyStateStore, type Unsubscribe } from "./observable.ts";

/**
 * Preferred or currently active audio output route for real-time voice calls.
 */
export const LiveAudioRoute = {
  AUTO: "AUTO",
  SPEAKER: "SPEAKER",
  EARPIECE: "EARPIECE",
  BLUETOOTH: "BLUETOOTH",
  WIRED_HEADSET: "WIRED_HEADSET",
} as const;

export type LiveAudioRoute = (typeof LiveAudioRoute)[keyof typeof LiveAudioRoute];

const DEFAULT_MUTE_STORE = new StateStore<boolean>(false).asReadonly();
const DEFAULT_ROUTE_STORE = new StateStore<LiveAudioRoute>(LiveAudioRoute.SPEAKER).asReadonly();
const DEFAULT_AVAILABLE_ROUTES_STORE = new StateStore<ReadonlySet<LiveAudioRoute>>(
  new Set<LiveAudioRoute>([LiveAudioRoute.SPEAKER]),
).asReadonly();
const DEFAULT_LEVEL_STORE = new StateStore<number>(0).asReadonly();

/**
 * Platform-agnostic full-duplex audio interface consumed by `LiveVoiceSessionController`.
 */
export interface LiveAudioEngine {
  readonly isMuted?: ReadonlyStateStore<boolean>;
  readonly activeAudioRoute?: ReadonlyStateStore<LiveAudioRoute>;
  readonly availableAudioRoutes?: ReadonlyStateStore<ReadonlySet<LiveAudioRoute>>;
  readonly inputAudioLevel?: ReadonlyStateStore<number>;
  readonly outputAudioLevel?: ReadonlyStateStore<number>;
  startCapture(liveId: string, useBinaryTransport?: boolean): void | Promise<void>;
  enqueuePlayback(pcm16Bytes: Uint8Array, sampleRateHz?: number): void;
  flushPlayback(): void;
  stopCapture(): void;
  bargeIn(): void;
  setMuted?(muted: boolean): void;
  setAudioRoute?(route: LiveAudioRoute): void;
  close(): void;
}

export const LiveVoicePhase = {
  IDLE: "IDLE",
  CONNECTING: "CONNECTING",
  LISTENING: "LISTENING",
  TOOL_RUNNING: "TOOL_RUNNING",
  SPEAKING: "SPEAKING",
  STOPPED: "STOPPED",
  ERROR: "ERROR",
} as const;

export type LiveVoicePhase = (typeof LiveVoicePhase)[keyof typeof LiveVoicePhase];

export interface LiveCaptionEntry {
  speaker: "user" | "assistant";
  text: string;
  isFinal: boolean;
}

export interface LiveVoiceUiState {
  phase: LiveVoicePhase;
  liveId: string | null;
  runId: string | null;
  liveArchitecture: string | null;
  audioTransport: string | null;
  interactionStatus: string | null;
  lastTurnCompleteReason: string | null;
  lastUsage: JsonObject | null;
  lastVideoFrame: JsonObject | null;
  resumptionHandle: string | null;
  goAwayWarning: boolean;
  isMuted: boolean;
  activeAudioRoute: LiveAudioRoute;
  availableAudioRoutes: ReadonlySet<LiveAudioRoute>;
  captions: LiveCaptionEntry[];
  activeToolName: string | null;
  metrics: JsonObject | null;
  errorCode: string | null;
  errorMessage: string | null;
}

const FATAL_LIVE_ADK_ERROR_CODES = new Set<string>([
  "SAFETY",
  "PROHIBITED_CONTENT",
  "BLOCKLIST",
  "MAX_TOKENS",
  "CANCELLED",
]);

function isJsonObject(val: JsonValue | undefined): val is JsonObject {
  return val !== null && typeof val === "object" && !Array.isArray(val);
}

function asStr(val: JsonValue | undefined): string | null {
  return typeof val === "string" ? val : null;
}

function asBool(val: JsonValue | undefined): boolean | null {
  return typeof val === "boolean" ? val : null;
}

function parseSampleRateHz(mimeType: string | null, defaultRate: number): number {
  if (!mimeType || mimeType.trim().length === 0) return defaultRate;
  const parts = mimeType.toLowerCase().split(";").slice(1);
  for (const part of parts) {
    const idx = part.indexOf("=");
    if (idx > 0 && part.slice(0, idx).trim() === "rate") {
      const parsed = Number.parseInt(part.slice(idx + 1).trim(), 10);
      if (Number.isFinite(parsed) && parsed > 0) return parsed;
    }
  }
  return defaultRate;
}

/**
 * Closed-loop real-time voice session controller unifying WebSocket signaling,
 * audio capture/playback, automatic barge-in flush, tool indicators, and captions.
 */
export class LiveVoiceSessionController {
  private readonly wsClient: ConversationWebSocketClient;
  private readonly audioEngine: LiveAudioEngine;
  private readonly preferBinaryAudio: boolean;
  private readonly stateStore: StateStore<LiveVoiceUiState>;
  private readonly unsubscribers: Unsubscribe[] = [];
  private observing = false;
  private stopping = false;

  constructor(options: {
    wsClient: ConversationWebSocketClient;
    audioEngine: LiveAudioEngine;
    preferBinaryAudio?: boolean;
  }) {
    this.wsClient = options.wsClient;
    this.audioEngine = options.audioEngine;
    this.preferBinaryAudio = options.preferBinaryAudio ?? true;
    this.stateStore = new StateStore<LiveVoiceUiState>({
      phase: LiveVoicePhase.IDLE,
      liveId: null,
      runId: null,
      liveArchitecture: null,
      audioTransport: null,
      interactionStatus: null,
      lastTurnCompleteReason: null,
      lastUsage: null,
      lastVideoFrame: null,
      resumptionHandle: null,
      goAwayWarning: false,
      isMuted: this.isMuted.value,
      activeAudioRoute: this.activeAudioRoute.value,
      availableAudioRoutes: this.availableAudioRoutes.value,
      captions: [],
      activeToolName: null,
      metrics: null,
      errorCode: null,
      errorMessage: null,
    });
  }

  get state(): ReadonlyStateStore<LiveVoiceUiState> {
    return this.stateStore.asReadonly();
  }

  get inputAudioLevel(): ReadonlyStateStore<number> {
    return this.audioEngine.inputAudioLevel ?? DEFAULT_LEVEL_STORE;
  }

  get outputAudioLevel(): ReadonlyStateStore<number> {
    return this.audioEngine.outputAudioLevel ?? DEFAULT_LEVEL_STORE;
  }

  get isMuted(): ReadonlyStateStore<boolean> {
    return this.audioEngine.isMuted ?? DEFAULT_MUTE_STORE;
  }

  get activeAudioRoute(): ReadonlyStateStore<LiveAudioRoute> {
    return this.audioEngine.activeAudioRoute ?? DEFAULT_ROUTE_STORE;
  }

  get availableAudioRoutes(): ReadonlyStateStore<ReadonlySet<LiveAudioRoute>> {
    return this.audioEngine.availableAudioRoutes ?? DEFAULT_AVAILABLE_ROUTES_STORE;
  }

  async start(options?: {
    liveId?: string | null;
    runConfig?: JsonObject | null;
    resumptionHandle?: string | null;
  }): Promise<void> {
    this.stopping = false;
    const handle =
      options?.resumptionHandle && options.resumptionHandle.trim().length > 0
        ? options.resumptionHandle
        : null;
    this.stateStore.set({
      phase: LiveVoicePhase.CONNECTING,
      liveId: options?.liveId ?? null,
      runId: null,
      liveArchitecture: null,
      audioTransport: null,
      interactionStatus: null,
      lastTurnCompleteReason: null,
      lastUsage: null,
      lastVideoFrame: null,
      resumptionHandle: handle,
      goAwayWarning: false,
      isMuted: this.isMuted.value,
      activeAudioRoute: this.activeAudioRoute.value,
      availableAudioRoutes: this.availableAudioRoutes.value,
      captions: [],
      activeToolName: null,
      metrics: null,
      errorCode: null,
      errorMessage: null,
    });
    this.startObserving();

    try {
      await this.wsClient.connect();
    } catch (err) {
      const msg = err instanceof Error ? err.message : "Failed to connect WebSocket";
      this.stateStore.update((cur) => ({
        ...cur,
        phase: LiveVoicePhase.ERROR,
        errorCode: "WS_CONNECT_ERROR",
        errorMessage: msg,
      }));
      throw err;
    }

    const effectiveRunConfig = this.mergeResumptionHandle(options?.runConfig ?? null, handle);
    const transport = this.preferBinaryAudio ? "binary" : "json_base64";
    this.wsClient.liveStart({
      liveId: options?.liveId ?? null,
      runConfig: effectiveRunConfig,
      audioTransport: transport,
    });
  }

  async resume(runConfig?: JsonObject | null): Promise<void> {
    await this.start({
      runConfig: runConfig ?? null,
      resumptionHandle: this.stateStore.value.resumptionHandle,
    });
  }

  attachObserversForTesting(): void {
    this.startObserving();
  }

  private startObserving(): void {
    if (this.observing) return;
    this.observing = true;

    let sawConnected = this.wsClient.connectionState.value === WsConnectionState.CONNECTED;

    this.unsubscribers.push(
      this.wsClient.messages.subscribe((msg) => this.handleServerMessage(msg)),
      this.wsClient.audioFrames.subscribe((frame) => this.handleServerMessage(frame)),
      this.wsClient.errors.subscribe((err) => {
        this.audioEngine.stopCapture();
        this.audioEngine.flushPlayback();
        this.stateStore.update((cur) => ({
          ...cur,
          phase: LiveVoicePhase.ERROR,
          errorCode: "WS_TRANSPORT_ERROR",
          errorMessage: err.message || "WebSocket transport failure",
        }));
      }),
      this.wsClient.connectionState.subscribe((wsState) => {
        if (wsState === WsConnectionState.CONNECTED) {
          sawConnected = true;
          return;
        }
        if (!sawConnected) return;
        const curPhase = this.stateStore.value.phase;
        const isActive =
          curPhase === LiveVoicePhase.CONNECTING ||
          curPhase === LiveVoicePhase.LISTENING ||
          curPhase === LiveVoicePhase.TOOL_RUNNING ||
          curPhase === LiveVoicePhase.SPEAKING;
        if (
          (wsState === WsConnectionState.CLOSED || wsState === WsConnectionState.DISCONNECTED) &&
          isActive &&
          !this.stopping
        ) {
          this.audioEngine.stopCapture();
          this.audioEngine.flushPlayback();
          this.stateStore.update((cur) => ({
            ...cur,
            phase: LiveVoicePhase.ERROR,
            errorCode: "WS_CLOSED_UNEXPECTEDLY",
            errorMessage: "WebSocket closed unexpectedly",
          }));
        }
      }),
      this.isMuted.subscribe((muted) => {
        this.stateStore.update((cur) => ({ ...cur, isMuted: muted }));
      }),
      this.activeAudioRoute.subscribe((route) => {
        this.stateStore.update((cur) => ({ ...cur, activeAudioRoute: route }));
      }),
      this.availableAudioRoutes.subscribe((routes) => {
        this.stateStore.update((cur) => ({ ...cur, availableAudioRoutes: routes }));
      }),
    );
  }

  handleServerMessage(msg: WsServerMessage): void {
    switch (msg.type) {
      case "live_started": {
        this.stopping = false;
        const defaultTransport = this.preferBinaryAudio ? "binary" : "json_base64";
        const effectiveTransport = msg.audioTransport ?? defaultTransport;
        const useBinary = effectiveTransport === "binary";
        this.stateStore.update((cur) => ({
          ...cur,
          phase: LiveVoicePhase.LISTENING,
          liveId: msg.liveId,
          runId: msg.runId,
          liveArchitecture: msg.liveArchitecture ?? null,
          audioTransport: effectiveTransport,
          errorCode: null,
          errorMessage: null,
        }));

        const handleCaptureFailure = (err: unknown) => {
          this.wsClient.liveStop(msg.liveId);
          this.audioEngine.stopCapture();
          this.audioEngine.flushPlayback();
          const errName = err instanceof Error ? err.name : "";
          const errMsg = err instanceof Error ? err.message : "Failed to start audio capture";
          const code =
            errName === "NotAllowedError" || errName === "PermissionDeniedError" || errName === "SecurityError"
              ? "AUDIO_PERMISSION_DENIED"
              : "AUDIO_CAPTURE_ERROR";
          this.stateStore.update((cur) => ({
            ...cur,
            phase: LiveVoicePhase.ERROR,
            errorCode: code,
            errorMessage: errMsg || "Failed to start audio capture",
          }));
        };

        try {
          const result = this.audioEngine.startCapture(msg.liveId, useBinary);
          if (result && typeof (result as Promise<void>).then === "function") {
            void (result as Promise<void>).catch(handleCaptureFailure);
          }
        } catch (err) {
          handleCaptureFailure(err);
        }
        break;
      }

      case "live_audio_frame":
        if (msg.pcmBytes.byteLength > 0) {
          this.stateStore.update((cur) => ({ ...cur, phase: LiveVoicePhase.SPEAKING }));
          this.audioEngine.enqueuePlayback(msg.pcmBytes, msg.sampleRateHz);
        }
        break;

      case "live_agui_event":
        this.handleAguiEvent(msg.event);
        break;

      case "live_error":
        this.audioEngine.stopCapture();
        this.audioEngine.flushPlayback();
        this.stateStore.update((cur) => ({
          ...cur,
          phase: LiveVoicePhase.ERROR,
          errorCode: msg.code,
          errorMessage: msg.message,
        }));
        break;

      case "live_stopped":
        this.audioEngine.stopCapture();
        this.stateStore.update((cur) => ({
          ...cur,
          phase: LiveVoicePhase.STOPPED,
          metrics: msg.metrics ?? cur.metrics,
          activeToolName: null,
        }));
        break;

      default:
        break;
    }
  }

  private handleAguiEvent(event: AguiEvent): void {
    switch (event.type) {
      case "TOOL_CALL_START":
        this.stateStore.update((cur) => ({
          ...cur,
          phase: LiveVoicePhase.TOOL_RUNNING,
          activeToolName: event.toolCallName,
        }));
        break;

      case "TOOL_CALL_END":
        this.stateStore.update((cur) => ({
          ...cur,
          phase: cur.phase === LiveVoicePhase.TOOL_RUNNING ? LiveVoicePhase.LISTENING : cur.phase,
          activeToolName: null,
        }));
        break;

      case "CUSTOM": {
        const payload = isJsonObject(event.value) ? event.value : null;
        switch (event.name) {
          case "adk_live_audio": {
            const b64 = asStr(payload?.data_base64);
            if (b64 && b64.length > 0) {
              const pcm = base64ToUint8Array(b64);
              const rate = parseSampleRateHz(asStr(payload?.mime_type), 24_000);
              this.stateStore.update((cur) => ({ ...cur, phase: LiveVoicePhase.SPEAKING }));
              this.audioEngine.enqueuePlayback(pcm, rate);
            }
            break;
          }

          case "adk_live_interrupted":
            this.audioEngine.flushPlayback();
            this.stateStore.update((cur) => {
              const updatedCaptions = [...cur.captions];
              const lastIdx = updatedCaptions.length - 1;
              if (
                lastIdx >= 0 &&
                updatedCaptions[lastIdx]!.speaker === "assistant" &&
                !updatedCaptions[lastIdx]!.isFinal
              ) {
                updatedCaptions[lastIdx] = { ...updatedCaptions[lastIdx]!, isFinal: true };
              }
              return {
                ...cur,
                phase: LiveVoicePhase.LISTENING,
                activeToolName: null,
                interactionStatus: null,
                captions: updatedCaptions,
              };
            });
            break;

          case "adk_live_interaction_status": {
            const status = asStr(payload?.interaction_status);
            this.stateStore.update((cur) => {
              const shouldListen = status === "IDLE" && cur.phase === LiveVoicePhase.SPEAKING;
              return {
                ...cur,
                interactionStatus: status,
                phase: shouldListen ? LiveVoicePhase.LISTENING : cur.phase,
              };
            });
            break;
          }

          case "adk_live_turn_complete": {
            const reason = asStr(payload?.turn_complete_reason);
            this.stateStore.update((cur) => {
              const stillWorking = cur.interactionStatus === "IN_PROGRESS";
              return {
                ...cur,
                phase: stillWorking ? cur.phase : LiveVoicePhase.LISTENING,
                activeToolName: stillWorking ? cur.activeToolName : null,
                interactionStatus: stillWorking ? cur.interactionStatus : null,
                lastTurnCompleteReason: reason ?? cur.lastTurnCompleteReason,
              };
            });
            break;
          }

          case "adk_live_usage":
            if (payload) {
              this.stateStore.update((cur) => ({ ...cur, lastUsage: { ...payload } }));
            }
            break;

          case "adk_live_video":
            if (payload) {
              this.stateStore.update((cur) => ({ ...cur, lastVideoFrame: { ...payload } }));
            }
            break;

          case "adk_live_session_resumption": {
            const handle = asStr(payload?.new_handle) ?? asStr(payload?.newHandle);
            if (handle && handle.length > 0) {
              this.stateStore.update((cur) => ({ ...cur, resumptionHandle: handle }));
            }
            break;
          }

          case "adk_live_go_away":
            this.stateStore.update((cur) => ({ ...cur, goAwayWarning: true }));
            break;

          case "adk_live_error": {
            const code = asStr(payload?.error_code) ?? "ADK_LIVE_ERROR";
            const msgText = asStr(payload?.error_message) ?? "Live model error";
            const isFatal = FATAL_LIVE_ADK_ERROR_CODES.has(code.toUpperCase());
            if (isFatal) {
              this.audioEngine.stopCapture();
              this.audioEngine.flushPlayback();
            }
            this.stateStore.update((cur) => ({
              ...cur,
              phase: isFatal ? LiveVoicePhase.ERROR : cur.phase,
              errorCode: code,
              errorMessage: msgText,
            }));
            break;
          }

          case "adk_live_input_transcription":
            this.applyCaptionUpdate("user", payload);
            break;

          case "adk_live_output_transcription":
            this.applyCaptionUpdate("assistant", payload);
            break;
        }
        break;
      }

      default:
        break;
    }
  }

  private applyCaptionUpdate(speaker: "user" | "assistant", payload: JsonObject | null): void {
    if (!payload) return;
    const text = asStr(payload.text);
    if (!text || text.length === 0) return;
    const isFinal = asBool(payload.is_final) ?? asBool(payload.finished) ?? false;
    const updateMode = asStr(payload.update_mode) ?? "append";

    this.stateStore.update((cur) => {
      const list = [...cur.captions];
      const last = list.length > 0 ? list[list.length - 1] : undefined;
      if (last && last.speaker === speaker && !last.isFinal) {
        const mergedText = updateMode === "replace" ? text : last.text + text;
        list[list.length - 1] = { ...last, text: mergedText, isFinal };
      } else {
        list.push({ speaker, text, isFinal });
      }
      return { ...cur, captions: list };
    });
  }

  sendText(text: string): void {
    const lid = this.stateStore.value.liveId;
    if (!lid) return;
    this.wsClient.liveInputText(lid, text);
  }

  sendImageFrame(jpegBytes: Uint8Array, mimeType = "image/jpeg"): void {
    const lid = this.stateStore.value.liveId;
    if (!lid) return;
    this.wsClient.liveInputImageFrame(lid, jpegBytes, mimeType);
  }

  updateState(stateDelta: JsonObject): void {
    const lid = this.stateStore.value.liveId;
    if (!lid) return;
    this.wsClient.liveInputStateDelta(lid, stateDelta);
  }

  startSpeaking(): void {
    const lid = this.stateStore.value.liveId;
    if (!lid) return;
    this.wsClient.liveSignal(lid, { activityStart: true });
  }

  stopSpeaking(): void {
    const lid = this.stateStore.value.liveId;
    if (!lid) return;
    this.wsClient.liveSignal(lid, { activityEnd: true });
  }

  setMuted(muted: boolean): void {
    this.audioEngine.setMuted?.(muted);
    this.stateStore.update((cur) => ({ ...cur, isMuted: muted }));
  }

  toggleMute(): boolean {
    const next = !this.isMuted.value;
    this.setMuted(next);
    return next;
  }

  setAudioRoute(route: LiveAudioRoute): void {
    this.audioEngine.setAudioRoute?.(route);
    this.stateStore.update((cur) => ({
      ...cur,
      activeAudioRoute: this.activeAudioRoute.value,
      availableAudioRoutes: this.availableAudioRoutes.value,
    }));
  }

  bargeIn(): void {
    this.audioEngine.bargeIn();
    this.stateStore.update((cur) => ({ ...cur, phase: LiveVoicePhase.LISTENING }));
  }

  stop(): void {
    this.stopping = true;
    const lid = this.stateStore.value.liveId;
    this.audioEngine.stopCapture();
    this.audioEngine.flushPlayback();
    const sent = lid ? this.wsClient.liveStop(lid) : false;
    if (!lid || !sent) {
      this.stateStore.update((cur) => ({
        ...cur,
        phase: LiveVoicePhase.STOPPED,
        activeToolName: null,
      }));
    }
  }

  close(): void {
    this.stop();
    for (const unsub of this.unsubscribers) {
      unsub();
    }
    this.unsubscribers.length = 0;
    this.observing = false;
    this.audioEngine.close();
    this.wsClient.close();
  }

  mergeResumptionHandle(
    runConfig: JsonObject | null,
    resumptionHandle: string | null,
  ): JsonObject | null {
    const handle = resumptionHandle && resumptionHandle.trim().length > 0 ? resumptionHandle : null;
    if (!handle) return runConfig;

    const existingResumption = runConfig && isJsonObject(runConfig.session_resumption)
      ? runConfig.session_resumption
      : null;

    const mergedResumption: JsonObject = existingResumption
      ? "handle" in existingResumption
        ? existingResumption
        : { ...existingResumption, handle }
      : { handle };

    return runConfig
      ? { ...runConfig, session_resumption: mergedResumption }
      : { session_resumption: mergedResumption };
  }
}
