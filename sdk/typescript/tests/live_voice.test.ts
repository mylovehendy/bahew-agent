import assert from "node:assert/strict";
import test from "node:test";
import {
  ConversationWebSocketClient,
  InMemoryTokenStore,
  LiveAudioBinaryFrame,
  LiveAudioRoute,
  LiveVoicePhase,
  LiveVoiceSessionController,
  PcmAudioMeter,
  SaasAgentClient,
  StateStore,
  uint8ArrayToBase64,
  type LiveAudioEngine,
  type WebSocketConstructor,
} from "../src/index.ts";

class FakeLiveAudioEngine implements LiveAudioEngine {
  readonly isMuted = new StateStore<boolean>(false);
  readonly activeAudioRoute = new StateStore<LiveAudioRoute>(LiveAudioRoute.SPEAKER);
  readonly availableAudioRoutes = new StateStore<ReadonlySet<LiveAudioRoute>>(
    new Set<LiveAudioRoute>([LiveAudioRoute.SPEAKER, LiveAudioRoute.BLUETOOTH]),
  );
  readonly inputAudioLevel = new StateStore<number>(0);
  readonly outputAudioLevel = new StateStore<number>(0);

  captureStarted: Array<{ liveId: string; useBinary: boolean }> = [];
  enqueuedAudio: Array<{ bytes: Uint8Array; rate: number }> = [];
  flushCount = 0;
  stopCaptureCount = 0;
  bargeInCount = 0;
  closed = false;
  failStartWith: Error | null = null;

  startCapture(liveId: string, useBinaryTransport = true): void {
    if (this.failStartWith) {
      throw this.failStartWith;
    }
    this.captureStarted.push({ liveId, useBinary: useBinaryTransport });
  }

  enqueuePlayback(pcm16Bytes: Uint8Array, sampleRateHz = 24_000): void {
    this.enqueuedAudio.push({ bytes: pcm16Bytes, rate: sampleRateHz });
  }

  flushPlayback(): void {
    this.flushCount++;
  }

  stopCapture(): void {
    this.stopCaptureCount++;
  }

  bargeIn(): void {
    this.bargeInCount++;
    this.flushCount++;
  }

  setMuted(muted: boolean): void {
    this.isMuted.set(muted);
  }

  setAudioRoute(route: LiveAudioRoute): void {
    this.activeAudioRoute.set(route);
  }

  close(): void {
    this.closed = true;
  }
}

class FakeWebSocket {
  static lastInstance: FakeWebSocket | null = null;
  readyState = 1;
  binaryType = "arraybuffer";
  bufferedAmount = 0;
  sent: Array<string | Uint8Array> = [];
  onopen: (() => void) | null = null;
  onmessage: ((evt: { data: unknown }) => void) | null = null;
  onerror: (() => void) | null = null;
  onclose: (() => void) | null = null;

  constructor(_url: string, _protocols?: string | string[]) {
    FakeWebSocket.lastInstance = this;
    queueMicrotask(() => this.onopen?.());
  }

  send(data: string | Uint8Array): void {
    this.sent.push(data);
  }

  close(): void {
    this.readyState = 3;
    this.onclose?.();
  }
}

function makeWsClient(fetchImpl?: typeof fetch): ConversationWebSocketClient {
  const client = new SaasAgentClient({
    baseUrl: "https://agent.example.com",
    tokenStore: new InMemoryTokenStore({ access_token: "tok" }),
    fetchImpl:
      fetchImpl ??
      (async () =>
        new Response(JSON.stringify({ ticket: "ws-ticket-1", expires_in: 60 }), {
          status: 200,
          headers: { "content-type": "application/json" },
        })),
  });
  return new ConversationWebSocketClient(client.httpClient, "conv-1", {
    webSocketImpl: FakeWebSocket as unknown as WebSocketConstructor,
  });
}

test("LiveAudioBinaryFrame round-trips accurately and rejects invalid frames", () => {
  const pcm = new Uint8Array([0x01, 0x02, 0x7f, 0x80, 0x00, 0xff]);
  const encoded = LiveAudioBinaryFrame.encode({
    kind: LiveAudioBinaryFrame.KIND_AGENT_AUDIO,
    sampleRateHz: 24_000,
    liveId: "live-abc-123",
    pcmBytes: pcm,
  });
  const decoded = LiveAudioBinaryFrame.decode(encoded);
  assert.equal(decoded.kind, LiveAudioBinaryFrame.KIND_AGENT_AUDIO);
  assert.equal(decoded.sampleRateHz, 24_000);
  assert.equal(decoded.liveId, "live-abc-123");
  assert.deepEqual(decoded.pcmBytes, pcm);

  assert.throws(() => LiveAudioBinaryFrame.decode(new Uint8Array([1, 2, 3])));
  const badVer = encoded.slice();
  badVer[0] = 9;
  assert.throws(() => LiveAudioBinaryFrame.decode(badVer));
});

test("LiveVoiceSessionController handles binary/JSON audio, barge-in, captions, tools, and metrics", () => {
  const ws = makeWsClient();
  const audio = new FakeLiveAudioEngine();
  const controller = new LiveVoiceSessionController({ wsClient: ws, audioEngine: audio });

  controller.handleServerMessage({
    type: "live_started",
    liveId: "live-1",
    runId: "run-1",
    conversationId: "conv-1",
    liveArchitecture: "speech_to_speech",
    audioTransport: "binary",
  });
  assert.equal(controller.state.value.phase, LiveVoicePhase.LISTENING);
  assert.equal(audio.captureStarted[0]?.liveId, "live-1");
  assert.equal(audio.captureStarted[0]?.useBinary, true);

  controller.handleServerMessage({
    type: "live_audio_frame",
    liveId: "live-1",
    sampleRateHz: 24_000,
    pcmBytes: new Uint8Array([1, 2, 3, 4]),
  });
  assert.equal(controller.state.value.phase, LiveVoicePhase.SPEAKING);
  assert.equal(audio.enqueuedAudio.length, 1);

  controller.handleServerMessage({
    type: "live_agui_event",
    liveId: "live-1",
    runId: "run-1",
    seq: 0,
    ephemeral: true,
    event: {
      type: "CUSTOM",
      name: "adk_live_audio",
      value: {
        mime_type: "audio/pcm;rate=16000",
        data_base64: uint8ArrayToBase64(new Uint8Array([5, 6])),
      },
    },
  });
  assert.equal(audio.enqueuedAudio[1]?.rate, 16_000);

  // Captions: append then replace final
  controller.handleServerMessage({
    type: "live_agui_event",
    liveId: "live-1",
    runId: "run-1",
    seq: 1,
    ephemeral: true,
    event: {
      type: "CUSTOM",
      name: "adk_live_output_transcription",
      value: { text: "Hel", is_final: false, update_mode: "append" },
    },
  });
  controller.handleServerMessage({
    type: "live_agui_event",
    liveId: "live-1",
    runId: "run-1",
    seq: 2,
    ephemeral: true,
    event: {
      type: "CUSTOM",
      name: "adk_live_output_transcription",
      value: { text: "lo!", is_final: false, update_mode: "append" },
    },
  });
  assert.equal(controller.state.value.captions[0]?.text, "Hello!");

  // Interrupted flushes playback and finalizes assistant caption
  controller.handleServerMessage({
    type: "live_agui_event",
    liveId: "live-1",
    runId: "run-1",
    seq: 3,
    ephemeral: false,
    event: { type: "CUSTOM", name: "adk_live_interrupted", value: {} },
  });
  assert.equal(audio.flushCount, 1);
  assert.equal(controller.state.value.captions[0]?.isFinal, true);
  assert.equal(controller.state.value.phase, LiveVoicePhase.LISTENING);

  // Replace caption mode
  controller.handleServerMessage({
    type: "live_agui_event",
    liveId: "live-1",
    runId: "run-1",
    seq: 4,
    ephemeral: true,
    event: {
      type: "CUSTOM",
      name: "adk_live_input_transcription",
      value: { text: "draft", is_final: false, update_mode: "replace" },
    },
  });
  controller.handleServerMessage({
    type: "live_agui_event",
    liveId: "live-1",
    runId: "run-1",
    seq: 5,
    ephemeral: false,
    event: {
      type: "CUSTOM",
      name: "adk_live_input_transcription",
      value: { text: "Final text", is_final: true, update_mode: "replace" },
    },
  });
  assert.equal(controller.state.value.captions[1]?.text, "Final text");
  assert.equal(controller.state.value.captions[1]?.isFinal, true);

  // Tool call lifecycle
  controller.handleServerMessage({
    type: "live_agui_event",
    liveId: "live-1",
    runId: "run-1",
    seq: 6,
    ephemeral: false,
    event: { type: "TOOL_CALL_START", toolCallId: "t1", toolCallName: "search_web" },
  });
  assert.equal(controller.state.value.phase, LiveVoicePhase.TOOL_RUNNING);
  assert.equal(controller.state.value.activeToolName, "search_web");

  controller.handleServerMessage({
    type: "live_agui_event",
    liveId: "live-1",
    runId: "run-1",
    seq: 7,
    ephemeral: false,
    event: { type: "TOOL_CALL_END", toolCallId: "t1" },
  });
  assert.equal(controller.state.value.phase, LiveVoicePhase.LISTENING);
  assert.equal(controller.state.value.activeToolName, null);

  controller.handleServerMessage({
    type: "live_stopped",
    liveId: "live-1",
    metrics: { duration_seconds: 12.5 },
  });
  assert.equal(controller.state.value.phase, LiveVoicePhase.STOPPED);
  assert.equal(controller.state.value.metrics?.duration_seconds, 12.5);
});

test("PcmAudioMeter computes RMS, perceptual UI level smoothing, and decay", () => {
  const silence = new Uint8Array(64);
  assert.equal(PcmAudioMeter.computeRmsNormalized(silence), 0);
  assert.equal(PcmAudioMeter.computeUiLevel(silence), 0);

  const loud = new Uint8Array(64);
  const view = new DataView(loud.buffer);
  for (let i = 0; i < 32; i++) {
    view.setInt16(i * 2, i % 2 === 0 ? 16384 : -16384, true);
  }
  const rms = PcmAudioMeter.computeRmsNormalized(loud);
  assert.ok(rms > 0.45 && rms < 0.55);
  const level = PcmAudioMeter.computeUiLevel(loud, loud.length, 0);
  assert.ok(level > 0.5 && level <= 1.0);
  assert.ok(PcmAudioMeter.decayUiLevel(level) < level);
  assert.equal(PcmAudioMeter.decayUiLevel(0.01), 0);
});

test("LiveVoiceSessionController supports mute, routes, levels, errors, go_away, resumption, and unexpected close", async () => {
  const ws = makeWsClient();
  const audio = new FakeLiveAudioEngine();
  const controller = new LiveVoiceSessionController({ wsClient: ws, audioEngine: audio });

  await controller.start({ runConfig: { voice: "alloy" }, resumptionHandle: "handle-0" });
  const startPayload = JSON.parse(FakeWebSocket.lastInstance?.sent[0] as string) as {
    action: string;
    run_config: { voice: string; session_resumption: { handle: string } };
  };
  assert.equal(startPayload.action, "live_start");
  assert.equal(startPayload.run_config.voice, "alloy");
  assert.equal(startPayload.run_config.session_resumption.handle, "handle-0");

  controller.handleServerMessage({
    type: "live_started",
    liveId: "live-2",
    runId: "run-2",
    conversationId: "conv-1",
    audioTransport: "binary",
  });

  assert.equal(controller.toggleMute(), true);
  assert.equal(controller.state.value.isMuted, true);

  controller.setAudioRoute(LiveAudioRoute.BLUETOOTH);
  assert.equal(controller.state.value.activeAudioRoute, LiveAudioRoute.BLUETOOTH);

  controller.handleServerMessage({
    type: "live_agui_event",
    liveId: "live-2",
    runId: "run-2",
    seq: 1,
    ephemeral: false,
    event: {
      type: "CUSTOM",
      name: "adk_live_session_resumption",
      value: { new_handle: "handle-1" },
    },
  });
  controller.handleServerMessage({
    type: "live_agui_event",
    liveId: "live-2",
    runId: "run-2",
    seq: 2,
    ephemeral: false,
    event: { type: "CUSTOM", name: "adk_live_go_away", value: {} },
  });
  assert.equal(controller.state.value.resumptionHandle, "handle-1");
  assert.equal(controller.state.value.goAwayWarning, true);

  // Non-fatal error keeps session alive
  controller.handleServerMessage({
    type: "live_agui_event",
    liveId: "live-2",
    runId: "run-2",
    seq: 3,
    ephemeral: false,
    event: {
      type: "CUSTOM",
      name: "adk_live_error",
      value: { error_code: "UNAVAILABLE", error_message: "Temporary glitch" },
    },
  });
  assert.equal(controller.state.value.phase, LiveVoicePhase.LISTENING);

  // Unexpected WS close moves session to ERROR
  FakeWebSocket.lastInstance?.close();
  assert.equal(controller.state.value.phase, LiveVoicePhase.ERROR);
  assert.equal(controller.state.value.errorCode, "WS_CLOSED_UNEXPECTEDLY");

  // Fatal adk_live_error stops capture & flushes playback
  controller.handleServerMessage({
    type: "live_started",
    liveId: "live-3",
    runId: "run-3",
    conversationId: "conv-1",
    audioTransport: "binary",
  });
  controller.handleServerMessage({
    type: "live_agui_event",
    liveId: "live-3",
    runId: "run-3",
    seq: 1,
    ephemeral: false,
    event: {
      type: "CUSTOM",
      name: "adk_live_error",
      value: { error_code: "SAFETY", error_message: "Blocked" },
    },
  });
  assert.equal(controller.state.value.phase, LiveVoicePhase.ERROR);
  assert.equal(controller.state.value.errorCode, "SAFETY");

  // Capture permission denial rolls back cleanly
  const denyErr = new Error("Permission denied");
  denyErr.name = "NotAllowedError";
  audio.failStartWith = denyErr;
  controller.handleServerMessage({
    type: "live_started",
    liveId: "live-4",
    runId: "run-4",
    conversationId: "conv-1",
    audioTransport: "binary",
  });
  assert.equal(controller.state.value.phase, LiveVoicePhase.ERROR);
  assert.equal(controller.state.value.errorCode, "AUDIO_PERMISSION_DENIED");
});

test("LiveVoiceSessionController tracks turn_complete_reason, usage, and avatar video frames", () => {
  const ws = makeWsClient();
  const audio = new FakeLiveAudioEngine();
  const controller = new LiveVoiceSessionController({ wsClient: ws, audioEngine: audio });

  controller.handleServerMessage({
    type: "live_agui_event",
    liveId: "live-5",
    runId: "run-5",
    seq: 1,
    ephemeral: false,
    event: {
      type: "CUSTOM",
      name: "adk_live_turn_complete",
      value: { turn_complete: true, turn_complete_reason: "RESPONSE_REJECTED" },
    },
  });
  controller.handleServerMessage({
    type: "live_agui_event",
    liveId: "live-5",
    runId: "run-5",
    seq: 2,
    ephemeral: true,
    event: {
      type: "CUSTOM",
      name: "adk_live_usage",
      value: { prompt_tokens: 100, output_tokens: 50, total_tokens: 150 },
    },
  });
  controller.handleServerMessage({
    type: "live_agui_event",
    liveId: "live-5",
    runId: "run-5",
    seq: 3,
    ephemeral: true,
    event: {
      type: "CUSTOM",
      name: "adk_live_video",
      value: { mime_type: "video/mp4", data_base64: "AAAA" },
    },
  });
  assert.equal(controller.state.value.lastTurnCompleteReason, "RESPONSE_REJECTED");
  assert.equal(controller.state.value.lastUsage?.total_tokens, 150);
  assert.equal(controller.state.value.lastVideoFrame?.mime_type, "video/mp4");
});
