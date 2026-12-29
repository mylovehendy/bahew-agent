import { LiveAudioRoute, type LiveAudioEngine } from "../runtime/liveVoiceController.ts";
import { StateStore, type ReadonlyStateStore } from "../runtime/observable.ts";
import { PcmAudioMeter } from "../runtime/pcmAudioMeter.ts";
import type { ConversationWebSocketClient } from "../transport/websocket.ts";

export interface BrowserLiveAudioConfig {
  captureSampleRateHz?: number;
  playbackSampleRateHz?: number;
  echoCancellation?: boolean;
  noiseSuppression?: boolean;
  autoGainControl?: boolean;
}

const DEFAULT_BROWSER_AUDIO_CONFIG: Required<BrowserLiveAudioConfig> = {
  captureSampleRateHz: 16_000,
  playbackSampleRateHz: 24_000,
  echoCancellation: true,
  noiseSuppression: true,
  autoGainControl: true,
};

const WORKLET_PROCESSOR_SOURCE = `
class SaasAgentPcmCaptureProcessor extends AudioWorkletProcessor {
  process(inputs) {
    const input = inputs[0];
    if (input && input[0] && input[0].length > 0) {
      const channel = input[0];
      const pcm = new Int16Array(channel.length);
      for (let i = 0; i < channel.length; i++) {
        const s = Math.max(-1, Math.min(1, channel[i]));
        pcm[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
      }
      this.port.postMessage(pcm.buffer, [pcm.buffer]);
    }
    return true;
  }
}
registerProcessor("saas-agent-pcm-capture", SaasAgentPcmCaptureProcessor);
`;

function float32ToPcm16Bytes(samples: Float32Array): Uint8Array {
  const out = new Uint8Array(samples.length * 2);
  const view = new DataView(out.buffer);
  for (let i = 0; i < samples.length; i++) {
    const s = Math.max(-1, Math.min(1, samples[i]!));
    const int16 = s < 0 ? Math.round(s * 0x8000) : Math.round(s * 0x7fff);
    view.setInt16(i * 2, int16, true);
  }
  return out;
}

function pcm16BytesToFloat32(bytes: Uint8Array): Float32Array {
  const sampleCount = Math.floor(bytes.byteLength / 2);
  const out = new Float32Array(sampleCount);
  const view = new DataView(bytes.buffer, bytes.byteOffset, sampleCount * 2);
  for (let i = 0; i < sampleCount; i++) {
    out[i] = view.getInt16(i * 2, true) / 32768.0;
  }
  return out;
}

function resampleFloat32(input: Float32Array, fromRate: number, toRate: number): Float32Array {
  if (fromRate === toRate || input.length === 0) return input;
  const ratio = fromRate / toRate;
  const outLength = Math.max(1, Math.floor(input.length / ratio));
  const out = new Float32Array(outLength);
  for (let i = 0; i < outLength; i++) {
    const srcPos = i * ratio;
    const idx = Math.floor(srcPos);
    const nextIdx = Math.min(input.length - 1, idx + 1);
    const frac = srcPos - idx;
    out[i] = input[idx]! * (1 - frac) + input[nextIdx]! * frac;
  }
  return out;
}

function resamplePcm16Bytes(bytes: Uint8Array, fromRate: number, toRate: number): Uint8Array {
  if (fromRate === toRate) return bytes;
  const f32 = pcm16BytesToFloat32(bytes);
  return float32ToPcm16Bytes(resampleFloat32(f32, fromRate, toRate));
}

/**
 * Web Audio API full-duplex engine implementing `LiveAudioEngine` for browsers.
 *
 * Captures 16 kHz PCM16 microphone audio via `AudioWorkletNode` (with `ScriptProcessorNode`
 * fallback), plays scheduled gapless PCM16 agent audio chunks with barge-in generation guards,
 * exposes soft mute, and publishes smoothed RMS input/output levels via `PcmAudioMeter`.
 */
export class BrowserLiveAudioEngine implements LiveAudioEngine {
  private readonly wsClient: ConversationWebSocketClient;
  private readonly config: Required<BrowserLiveAudioConfig>;
  private readonly mutedStore = new StateStore<boolean>(false);
  private readonly activeRouteStore = new StateStore<LiveAudioRoute>(LiveAudioRoute.SPEAKER);
  private readonly availableRoutesStore = new StateStore<ReadonlySet<LiveAudioRoute>>(
    new Set<LiveAudioRoute>([LiveAudioRoute.SPEAKER]),
  );
  private readonly inputLevelStore = new StateStore<number>(0);
  private readonly outputLevelStore = new StateStore<number>(0);

  private captureCtx: AudioContext | null = null;
  private playbackCtx: AudioContext | null = null;
  private mediaStream: MediaStream | null = null;
  private sourceNode: MediaStreamAudioSourceNode | null = null;
  private captureNode: AudioNode | null = null;
  private activeSources = new Set<AudioBufferSourceNode>();
  private nextPlaybackTime = 0;
  private playbackGeneration = 0;
  private workletUrl: string | null = null;
  private capturing = false;
  private closed = false;

  constructor(wsClient: ConversationWebSocketClient, config?: BrowserLiveAudioConfig) {
    this.wsClient = wsClient;
    this.config = { ...DEFAULT_BROWSER_AUDIO_CONFIG, ...config };
  }

  get isMuted(): ReadonlyStateStore<boolean> {
    return this.mutedStore.asReadonly();
  }

  get activeAudioRoute(): ReadonlyStateStore<LiveAudioRoute> {
    return this.activeRouteStore.asReadonly();
  }

  get availableAudioRoutes(): ReadonlyStateStore<ReadonlySet<LiveAudioRoute>> {
    return this.availableRoutesStore.asReadonly();
  }

  get inputAudioLevel(): ReadonlyStateStore<number> {
    return this.inputLevelStore.asReadonly();
  }

  get outputAudioLevel(): ReadonlyStateStore<number> {
    return this.outputLevelStore.asReadonly();
  }

  private sendCapturedPcm(liveId: string, pcmBytes: Uint8Array, useBinaryTransport: boolean): void {
    if (!this.capturing || this.closed) return;
    if (this.mutedStore.value) {
      this.inputLevelStore.set(PcmAudioMeter.decayUiLevel(this.inputLevelStore.value));
      return;
    }
    const level = PcmAudioMeter.computeUiLevel(pcmBytes, pcmBytes.byteLength, this.inputLevelStore.value);
    this.inputLevelStore.set(level);
    if (useBinaryTransport) {
      this.wsClient.liveInputBinaryPcm(liveId, pcmBytes, this.config.captureSampleRateHz);
    } else {
      this.wsClient.liveInputRealtimeBytes(liveId, pcmBytes, "audio/pcm");
    }
  }

  async startCapture(liveId: string, useBinaryTransport = true): Promise<void> {
    if (this.closed) return;
    this.stopCapture();

    if (typeof navigator === "undefined" || !navigator.mediaDevices?.getUserMedia) {
      throw new Error("Microphone capture (navigator.mediaDevices.getUserMedia) is unavailable");
    }
    const AudioCtx = globalThis.AudioContext ?? (globalThis as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
    if (!AudioCtx) {
      throw new Error("Web Audio API (AudioContext) is unavailable in this environment");
    }

    const stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        echoCancellation: this.config.echoCancellation,
        noiseSuppression: this.config.noiseSuppression,
        autoGainControl: this.config.autoGainControl,
        channelCount: 1,
      },
    });

    if (this.closed) {
      for (const track of stream.getTracks()) track.stop();
      return;
    }

    this.mediaStream = stream;
    const ctx = new AudioCtx({ sampleRate: this.config.captureSampleRateHz });
    this.captureCtx = ctx;
    if (ctx.state === "suspended") {
      await ctx.resume();
    }

    const source = ctx.createMediaStreamSource(stream);
    this.sourceNode = source;
    this.capturing = true;

    const actualRate = ctx.sampleRate;
    const targetRate = this.config.captureSampleRateHz;

    if (typeof AudioWorkletNode !== "undefined" && ctx.audioWorklet) {
      const blob = new Blob([WORKLET_PROCESSOR_SOURCE], { type: "application/javascript" });
      this.workletUrl = URL.createObjectURL(blob);
      await ctx.audioWorklet.addModule(this.workletUrl);
      const workletNode = new AudioWorkletNode(ctx, "saas-agent-pcm-capture");
      workletNode.port.onmessage = (evt: MessageEvent<ArrayBuffer>) => {
        const rawBytes = new Uint8Array(evt.data);
        const pcmBytes =
          actualRate === targetRate
            ? rawBytes
            : resamplePcm16Bytes(rawBytes, actualRate, targetRate);
        this.sendCapturedPcm(liveId, pcmBytes, useBinaryTransport);
      };
      source.connect(workletNode);
      this.captureNode = workletNode;
    } else {
      const processor = ctx.createScriptProcessor(4096, 1, 1);
      processor.onaudioprocess = (evt) => {
        const channel = evt.inputBuffer.getChannelData(0);
        const resampled = resampleFloat32(channel, actualRate, targetRate);
        const pcmBytes = float32ToPcm16Bytes(resampled);
        this.sendCapturedPcm(liveId, pcmBytes, useBinaryTransport);
      };
      source.connect(processor);
      processor.connect(ctx.destination);
      this.captureNode = processor;
    }
  }

  enqueuePlayback(pcm16Bytes: Uint8Array, sampleRateHz: number = this.config.playbackSampleRateHz): void {
    if (this.closed || pcm16Bytes.byteLength < 2) return;
    const AudioCtx = globalThis.AudioContext ?? (globalThis as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
    if (!AudioCtx) return;

    if (!this.playbackCtx) {
      this.playbackCtx = new AudioCtx({ sampleRate: sampleRateHz });
      this.nextPlaybackTime = this.playbackCtx.currentTime;
    }
    const ctx = this.playbackCtx;
    if (ctx.state === "suspended") {
      void ctx.resume();
    }

    const level = PcmAudioMeter.computeUiLevel(pcm16Bytes, pcm16Bytes.byteLength, this.outputLevelStore.value);
    this.outputLevelStore.set(level);

    const floatSamples = pcm16BytesToFloat32(pcm16Bytes);
    const buffer = ctx.createBuffer(1, floatSamples.length, sampleRateHz);
    buffer.copyToChannel(floatSamples as Float32Array<ArrayBuffer>, 0);

    const source = ctx.createBufferSource();
    source.buffer = buffer;
    source.connect(ctx.destination);

    const gen = this.playbackGeneration;
    this.activeSources.add(source);
    source.onended = () => {
      this.activeSources.delete(source);
      if (this.playbackGeneration === gen && this.activeSources.size === 0) {
        this.outputLevelStore.set(PcmAudioMeter.decayUiLevel(this.outputLevelStore.value));
      }
    };

    const startAt = Math.max(ctx.currentTime, this.nextPlaybackTime);
    source.start(startAt);
    this.nextPlaybackTime = startAt + buffer.duration;
  }

  flushPlayback(): void {
    this.playbackGeneration++;
    for (const source of this.activeSources) {
      try {
        source.stop();
      } catch {
        // Ignore already stopped source
      }
    }
    this.activeSources.clear();
    if (this.playbackCtx) {
      this.nextPlaybackTime = this.playbackCtx.currentTime;
    } else {
      this.nextPlaybackTime = 0;
    }
    this.outputLevelStore.set(0);
  }

  stopCapture(): void {
    this.capturing = false;
    if (this.captureNode) {
      try {
        this.captureNode.disconnect();
      } catch {
        // Ignore disconnect error
      }
      this.captureNode = null;
    }
    if (this.sourceNode) {
      try {
        this.sourceNode.disconnect();
      } catch {
        // Ignore disconnect error
      }
      this.sourceNode = null;
    }
    if (this.mediaStream) {
      for (const track of this.mediaStream.getTracks()) {
        track.stop();
      }
      this.mediaStream = null;
    }
    if (this.captureCtx) {
      void this.captureCtx.close().catch(() => {});
      this.captureCtx = null;
    }
    if (this.workletUrl) {
      URL.revokeObjectURL(this.workletUrl);
      this.workletUrl = null;
    }
    this.inputLevelStore.set(0);
  }

  bargeIn(): void {
    this.flushPlayback();
  }

  setMuted(muted: boolean): void {
    this.mutedStore.set(muted);
    if (muted) {
      this.inputLevelStore.set(0);
    }
  }

  setAudioRoute(route: LiveAudioRoute): void {
    this.activeRouteStore.set(route);
  }

  close(): void {
    this.closed = true;
    this.stopCapture();
    this.flushPlayback();
    if (this.playbackCtx) {
      void this.playbackCtx.close().catch(() => {});
      this.playbackCtx = null;
    }
  }
}
