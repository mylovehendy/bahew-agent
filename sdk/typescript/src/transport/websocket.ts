import { SaasAgentNetworkError, SaasAgentProtocolError } from "../error.ts";
import {
  AguiEventParser,
  type AguiEvent,
  type JsonObject,
  type RunAgentInput,
} from "../protocol/agui.ts";
import type { WsTicketResponse } from "../protocol/models.ts";
import { EventChannel, StateStore, type ReadonlyStateStore } from "../runtime/observable.ts";
import { uint8ArrayToBase64 } from "../utils/encoding.ts";
import type { SaasAgentHttpClient } from "./httpClient.ts";

export const WsConnectionState = {
  DISCONNECTED: "DISCONNECTED",
  CONNECTING: "CONNECTING",
  CONNECTED: "CONNECTED",
  CLOSED: "CLOSED",
} as const;

export type WsConnectionState = (typeof WsConnectionState)[keyof typeof WsConnectionState];

export interface WsRunCreatedMessage {
  type: "run_created";
  runId: string;
  conversationId: string;
  status: string;
}

export interface WsAguiEventMessage {
  type: "agui_event";
  runId: string;
  seq: number;
  event: AguiEvent;
}

export interface WsRunStatusMessage {
  type: "run_status";
  runId: string;
  status: string;
}

export interface WsLiveStartedMessage {
  type: "live_started";
  liveId: string;
  runId: string;
  conversationId: string;
  liveArchitecture?: string | null;
  audioTransport?: string | null;
}

export interface WsLiveAguiEventMessage {
  type: "live_agui_event";
  liveId: string;
  runId: string;
  seq: number;
  event: AguiEvent;
  ephemeral: boolean;
}

export interface WsLiveAudioFrameMessage {
  type: "live_audio_frame";
  liveId: string;
  sampleRateHz: number;
  pcmBytes: Uint8Array;
}

export interface WsLiveStoppedMessage {
  type: "live_stopped";
  liveId: string;
  metrics?: JsonObject | null;
}

export interface WsLiveErrorMessage {
  type: "live_error";
  liveId: string;
  runId?: string | null;
  code: string;
  message: string;
}

export interface WsUnknownMessage {
  type: "unknown";
  rawType: string;
  raw: JsonObject;
}

export type WsServerMessage =
  | WsRunCreatedMessage
  | WsAguiEventMessage
  | WsRunStatusMessage
  | WsLiveStartedMessage
  | WsLiveAguiEventMessage
  | WsLiveAudioFrameMessage
  | WsLiveStoppedMessage
  | WsLiveErrorMessage
  | WsUnknownMessage;

export interface DecodedLiveAudioFrame {
  kind: number;
  sampleRateHz: number;
  liveId: string;
  pcmBytes: Uint8Array;
}

const textEncoder = new TextEncoder();
const textDecoder = new TextDecoder("utf-8");

/**
 * 8-byte header + UTF-8 liveId + raw PCM binary WebSocket frame codec matching `ws.py`.
 *
 * Layout (big-endian): `[version:1B=1][kind:1B][sample_rate_hz:4B][live_id_len:2B][live_id][pcm]`
 */
export const LiveAudioBinaryFrame = {
  VERSION: 1,
  KIND_CLIENT_AUDIO: 1,
  KIND_AGENT_AUDIO: 2,
  HEADER_BYTES: 8,

  encode(input: {
    kind: number;
    sampleRateHz: number;
    liveId: string;
    pcmBytes: Uint8Array;
  }): Uint8Array {
    const liveIdBytes = textEncoder.encode(input.liveId);
    if (liveIdBytes.length > 65535) {
      throw new Error("liveId exceeds uint16 length limit");
    }
    if (!Number.isFinite(input.sampleRateHz) || input.sampleRateHz <= 0) {
      throw new Error("sampleRateHz must be positive");
    }
    const out = new Uint8Array(
      LiveAudioBinaryFrame.HEADER_BYTES + liveIdBytes.length + input.pcmBytes.length,
    );
    const view = new DataView(out.buffer, out.byteOffset, out.byteLength);
    view.setUint8(0, LiveAudioBinaryFrame.VERSION);
    view.setUint8(1, input.kind);
    view.setUint32(2, Math.trunc(input.sampleRateHz), false);
    view.setUint16(6, liveIdBytes.length, false);
    out.set(liveIdBytes, LiveAudioBinaryFrame.HEADER_BYTES);
    out.set(input.pcmBytes, LiveAudioBinaryFrame.HEADER_BYTES + liveIdBytes.length);
    return out;
  },

  decode(bytes: Uint8Array): DecodedLiveAudioFrame {
    if (bytes.byteLength < LiveAudioBinaryFrame.HEADER_BYTES) {
      throw new Error("Binary live audio frame shorter than 8-byte header");
    }
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    const version = view.getUint8(0);
    if (version !== LiveAudioBinaryFrame.VERSION) {
      throw new Error(`Unsupported binary live audio frame version: ${version}`);
    }
    const kind = view.getUint8(1);
    if (
      kind !== LiveAudioBinaryFrame.KIND_CLIENT_AUDIO &&
      kind !== LiveAudioBinaryFrame.KIND_AGENT_AUDIO
    ) {
      throw new Error(`Unsupported binary live audio frame kind: ${kind}`);
    }
    const sampleRateHz = view.getUint32(2, false);
    if (sampleRateHz <= 0) {
      throw new Error(`Invalid sampleRateHz: ${sampleRateHz}`);
    }
    const liveIdLen = view.getUint16(6, false);
    if (bytes.byteLength < LiveAudioBinaryFrame.HEADER_BYTES + liveIdLen) {
      throw new Error("Binary live audio frame truncated inside liveId");
    }
    const liveIdBytes = bytes.subarray(
      LiveAudioBinaryFrame.HEADER_BYTES,
      LiveAudioBinaryFrame.HEADER_BYTES + liveIdLen,
    );
    const pcmBytes = bytes.slice(LiveAudioBinaryFrame.HEADER_BYTES + liveIdLen);
    return {
      kind,
      sampleRateHz,
      liveId: textDecoder.decode(liveIdBytes),
      pcmBytes,
    };
  },
} as const;

export type WebSocketConstructor = new (url: string, protocols?: string | string[]) => WebSocket;

function asObj(val: unknown): JsonObject | null {
  return val !== null && typeof val === "object" && !Array.isArray(val) ? (val as JsonObject) : null;
}

function asStr(val: unknown): string | null {
  return typeof val === "string" ? val : null;
}

function asNum(val: unknown): number | null {
  return typeof val === "number" && Number.isFinite(val) ? val : null;
}

function toWsUrl(httpUrl: string): string {
  if (httpUrl.startsWith("https://")) return `wss://${httpUrl.slice("https://".length)}`;
  if (httpUrl.startsWith("http://")) return `ws://${httpUrl.slice("http://".length)}`;
  return httpUrl;
}

/**
 * Bidirectional WebSocket client for `/v1/ws/conversations/{conversationId}`.
 *
 * Authenticates via a single-use ticket (`POST /v1/auth/ws-ticket`) passed in
 * `Sec-WebSocket-Protocol: ticket.<ticket>` so long-lived JWTs never appear in URLs.
 */
export class ConversationWebSocketClient {
  static readonly MAX_REALTIME_OUTBOUND_QUEUE_BYTES = 256 * 1024;

  readonly conversationId: string;
  private readonly httpClient: SaasAgentHttpClient;
  private readonly webSocketImpl?: WebSocketConstructor;
  private readonly stateStore = new StateStore<WsConnectionState>(WsConnectionState.DISCONNECTED);
  readonly messages = new EventChannel<WsServerMessage>();
  readonly audioFrames = new EventChannel<WsLiveAudioFrameMessage>();
  readonly errors = new EventChannel<Error>();
  private webSocket: WebSocket | null = null;

  constructor(
    httpClient: SaasAgentHttpClient,
    conversationId: string,
    options?: { webSocketImpl?: WebSocketConstructor },
  ) {
    this.httpClient = httpClient;
    this.conversationId = conversationId;
    this.webSocketImpl = options?.webSocketImpl;
  }

  get connectionState(): ReadonlyStateStore<WsConnectionState> {
    return this.stateStore.asReadonly();
  }

  async connect(): Promise<void> {
    if (this.stateStore.value === WsConnectionState.CONNECTED) return;
    this.stateStore.set(WsConnectionState.CONNECTING);

    const WsCtor = this.webSocketImpl ?? globalThis.WebSocket;
    if (!WsCtor) {
      this.stateStore.set(WsConnectionState.DISCONNECTED);
      throw new SaasAgentNetworkError("WebSocket implementation is unavailable in this runtime");
    }

    try {
      const ticketResp = await this.httpClient.postJson<WsTicketResponse>(
        "/v1/auth/ws-ticket",
        {},
      );
      const wsUrl = toWsUrl(`${this.httpClient.baseUrl}/v1/ws/conversations/${this.conversationId}`);
      const ws = new WsCtor(wsUrl, [`ticket.${ticketResp.ticket}`]);
      ws.binaryType = "arraybuffer";
      this.webSocket = ws;

      await new Promise<void>((resolve, reject) => {
        let settled = false;

        ws.onopen = () => {
          this.stateStore.set(WsConnectionState.CONNECTED);
          if (!settled) {
            settled = true;
            resolve();
          }
        };

        ws.onmessage = (evt: MessageEvent) => {
          const data = evt.data as unknown;
          if (typeof data === "string") {
            try {
              this.messages.emit(this.parseServerMessage(data));
            } catch (err) {
              const msg = err instanceof Error ? err.message : String(err);
              this.errors.emit(
                new SaasAgentProtocolError(`Invalid WS message: ${msg}`, { cause: err }),
              );
            }
            return;
          }
          if (data instanceof ArrayBuffer) {
            this.handleBinaryPayload(new Uint8Array(data));
            return;
          }
          if (ArrayBuffer.isView(data)) {
            this.handleBinaryPayload(
              new Uint8Array(data.buffer, data.byteOffset, data.byteLength),
            );
            return;
          }
          if (typeof Blob !== "undefined" && data instanceof Blob) {
            void data.arrayBuffer().then(
              (buf) => this.handleBinaryPayload(new Uint8Array(buf)),
              (err) => {
                const msg = err instanceof Error ? err.message : String(err);
                this.errors.emit(
                  new SaasAgentProtocolError(`Failed to read WS Blob frame: ${msg}`, { cause: err }),
                );
              },
            );
          }
        };

        ws.onerror = () => {
          const err = new SaasAgentNetworkError("WebSocket transport error");
          if (!settled) {
            settled = true;
            this.stateStore.set(WsConnectionState.DISCONNECTED);
            reject(err);
          } else {
            this.errors.emit(err);
          }
        };

        ws.onclose = () => {
          if (this.webSocket === ws) {
            this.webSocket = null;
          }
          this.stateStore.set(WsConnectionState.CLOSED);
          if (!settled) {
            settled = true;
            reject(new SaasAgentNetworkError("WebSocket closed before opening"));
          }
        };
      });
    } catch (err) {
      this.stateStore.set(WsConnectionState.DISCONNECTED);
      throw err;
    }
  }

  private handleBinaryPayload(bytes: Uint8Array): void {
    try {
      const msg = this.parseBinaryMessage(bytes);
      if (msg.type === "live_audio_frame") {
        this.audioFrames.emit(msg);
      } else {
        this.messages.emit(msg);
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      this.errors.emit(
        new SaasAgentProtocolError(`Invalid WS binary frame: ${msg}`, { cause: err }),
      );
    }
  }

  startRun(options: {
    message?: string | null;
    aguiInput?: RunAgentInput | null;
    autoResumeOnCrash?: boolean;
    afterSeq?: number;
  }): boolean {
    const payload: JsonObject = {
      action: "start_run",
      auto_resume_on_crash: options.autoResumeOnCrash ?? false,
      after_seq: options.afterSeq ?? 0,
    };
    if (options.message !== undefined && options.message !== null) {
      payload.message = options.message;
    }
    if (options.aguiInput !== undefined && options.aguiInput !== null) {
      payload.agui_input = options.aguiInput as unknown as JsonObject;
    }
    return this.sendJson(payload);
  }

  subscribeRun(runId: string, afterSeq = 0): boolean {
    return this.sendJson({
      action: "subscribe_run",
      run_id: runId,
      after_seq: afterSeq,
    });
  }

  cancelRun(runId: string): boolean {
    return this.sendJson({
      action: "cancel_run",
      run_id: runId,
    });
  }

  resumeRun(runId: string, confirmed = true, payload: JsonObject = {}): boolean {
    return this.sendJson({
      action: "resume_run",
      run_id: runId,
      confirmed,
      payload,
    });
  }

  liveStart(options?: {
    liveId?: string | null;
    runConfig?: JsonObject | null;
    audioTransport?: string | null;
  }): boolean {
    const msg: JsonObject = { action: "live_start" };
    if (options?.liveId) msg.live_id = options.liveId;
    if (options?.runConfig) msg.run_config = options.runConfig;
    if (options?.audioTransport) msg.audio_transport = options.audioTransport;
    return this.sendJson(msg);
  }

  liveInputBinaryPcm(liveId: string, pcmBytes: Uint8Array, sampleRateHz = 16_000): boolean {
    const ws = this.webSocket;
    if (!ws || ws.readyState !== 1) return false;
    if (ws.bufferedAmount > ConversationWebSocketClient.MAX_REALTIME_OUTBOUND_QUEUE_BYTES) {
      return false;
    }
    const frame = LiveAudioBinaryFrame.encode({
      kind: LiveAudioBinaryFrame.KIND_CLIENT_AUDIO,
      sampleRateHz,
      liveId,
      pcmBytes,
    });
    ws.send(frame);
    return true;
  }

  liveInputRealtimeBytes(liveId: string, bytes: Uint8Array, mimeType = "audio/pcm"): boolean {
    const ws = this.webSocket;
    if (!ws || ws.readyState !== 1) return false;
    if (ws.bufferedAmount > ConversationWebSocketClient.MAX_REALTIME_OUTBOUND_QUEUE_BYTES) {
      return false;
    }
    const msg: JsonObject = {
      action: "live_input",
      live_id: liveId,
      mime_type: mimeType,
      blob_base64: uint8ArrayToBase64(bytes),
    };
    ws.send(JSON.stringify(msg));
    return true;
  }

  liveInputText(liveId: string, text: string, partial = false): boolean {
    return this.sendJson({
      action: "live_input",
      live_id: liveId,
      text,
      partial,
    });
  }

  liveInputImageFrame(liveId: string, jpegBytes: Uint8Array, mimeType = "image/jpeg"): boolean {
    return this.liveInputRealtimeBytes(liveId, jpegBytes, mimeType);
  }

  liveInputStateDelta(liveId: string, stateDelta: JsonObject): boolean {
    return this.sendJson({
      action: "live_input",
      live_id: liveId,
      state_delta: stateDelta,
    });
  }

  liveSignal(
    liveId: string,
    signals: { activityStart?: boolean; activityEnd?: boolean; audioStreamEnd?: boolean },
  ): boolean {
    const msg: JsonObject = {
      action: "live_input",
      live_id: liveId,
    };
    if (signals.activityStart) msg.activity_start = true;
    if (signals.activityEnd) msg.activity_end = true;
    if (signals.audioStreamEnd) msg.audio_stream_end = true;
    return this.sendJson(msg);
  }

  liveStop(liveId: string): boolean {
    return this.sendJson({
      action: "live_stop",
      live_id: liveId,
    });
  }

  sendJson(obj: JsonObject): boolean {
    const ws = this.webSocket;
    if (!ws || ws.readyState !== 1) return false;
    ws.send(JSON.stringify(obj));
    return true;
  }

  sendBytes(bytes: Uint8Array): boolean {
    const ws = this.webSocket;
    if (!ws || ws.readyState !== 1) return false;
    ws.send(bytes);
    return true;
  }

  close(): void {
    const ws = this.webSocket;
    this.webSocket = null;
    if (ws) {
      try {
        ws.close(1000, "Client closed");
      } catch {
        // Ignore close errors
      }
    }
    this.stateStore.set(WsConnectionState.CLOSED);
  }

  parseServerMessage(raw: string): WsServerMessage {
    const obj = asObj(JSON.parse(raw)) ?? {};
    const type = asStr(obj.type) ?? "";
    switch (type) {
      case "run_created":
        return {
          type: "run_created",
          runId: asStr(obj.run_id) ?? "",
          conversationId: asStr(obj.conversation_id) ?? "",
          status: asStr(obj.status) ?? "",
        };
      case "agui_event":
        return {
          type: "agui_event",
          runId: asStr(obj.run_id) ?? "",
          seq: asNum(obj.seq) ?? 0,
          event: AguiEventParser.parse(asObj(obj.event) ?? {}),
        };
      case "run_status":
        return {
          type: "run_status",
          runId: asStr(obj.run_id) ?? "",
          status: asStr(obj.status) ?? "",
        };
      case "live_started":
        return {
          type: "live_started",
          liveId: asStr(obj.live_id) ?? "",
          runId: asStr(obj.run_id) ?? "",
          conversationId: asStr(obj.conversation_id) ?? "",
          liveArchitecture: asStr(obj.live_architecture),
          audioTransport: asStr(obj.audio_transport),
        };
      case "live_agui_event":
        return {
          type: "live_agui_event",
          liveId: asStr(obj.live_id) ?? "",
          runId: asStr(obj.run_id) ?? "",
          seq: asNum(obj.seq) ?? 0,
          event: AguiEventParser.parse(asObj(obj.event) ?? {}),
          ephemeral: obj.ephemeral === true,
        };
      case "live_stopped":
        return {
          type: "live_stopped",
          liveId: asStr(obj.live_id) ?? "",
          metrics: asObj(obj.metrics),
        };
      case "live_error":
        return {
          type: "live_error",
          liveId: asStr(obj.live_id) ?? "",
          runId: asStr(obj.run_id),
          code: asStr(obj.code) ?? "",
          message: asStr(obj.message) ?? "",
        };
      default:
        return {
          type: "unknown",
          rawType: type,
          raw: obj,
        };
    }
  }

  parseBinaryMessage(bytes: Uint8Array): WsServerMessage {
    const decoded = LiveAudioBinaryFrame.decode(bytes);
    return {
      type: "live_audio_frame",
      liveId: decoded.liveId,
      sampleRateHz: decoded.sampleRateHz,
      pcmBytes: decoded.pcmBytes,
    };
  }
}
