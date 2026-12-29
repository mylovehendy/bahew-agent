import type { RuntimeAuthOptions } from "../auth.ts";
import { SaasAgentClient } from "../client.ts";
import { LiveVoiceSessionController } from "../runtime/liveVoiceController.ts";
import type { ResiliencePolicy } from "../runtime/runController.ts";
import type { WebSocketConstructor } from "../transport/websocket.ts";
import { BrowserAttachmentProcessor, DEFAULT_MAX_UPLOAD_BYTES, type AttachmentOptions, type PreparedAttachmentPayload } from "./attachments.ts";
import { BrowserLiveAudioEngine, type BrowserLiveAudioConfig } from "./liveAudioEngine.ts";
import { BrowserNetworkMonitor } from "./networkMonitor.ts";
import {
  BrowserStorageRunCheckpointStore,
  BrowserStorageTokenStore,
  type StorageLike,
} from "./storage.ts";

export {
  BrowserAttachmentProcessor,
  BrowserLiveAudioEngine,
  BrowserNetworkMonitor,
  BrowserStorageRunCheckpointStore,
  BrowserStorageTokenStore,
  DEFAULT_MAX_UPLOAD_BYTES,
};
export type { AttachmentOptions, BrowserLiveAudioConfig, PreparedAttachmentPayload, StorageLike };

export class SaasAgentBrowserClient {
  readonly client: SaasAgentClient;
  readonly attachments: BrowserAttachmentProcessor;
  readonly tokenStore: BrowserStorageTokenStore;
  readonly checkpointStore: BrowserStorageRunCheckpointStore;
  readonly networkMonitor: BrowserNetworkMonitor;

  constructor(options: {
    client: SaasAgentClient;
    attachments: BrowserAttachmentProcessor;
    tokenStore: BrowserStorageTokenStore;
    checkpointStore: BrowserStorageRunCheckpointStore;
    networkMonitor: BrowserNetworkMonitor;
  }) {
    this.client = options.client;
    this.attachments = options.attachments;
    this.tokenStore = options.tokenStore;
    this.checkpointStore = options.checkpointStore;
    this.networkMonitor = options.networkMonitor;
  }

  /**
   * Create a ready-to-use `LiveVoiceSessionController` backed by `BrowserLiveAudioEngine`
   * and binary raw PCM WebSocket transport.
   */
  openLiveVoiceSession(
    conversationId: string,
    options?: { audioConfig?: BrowserLiveAudioConfig; preferBinaryAudio?: boolean },
  ): LiveVoiceSessionController {
    const ws = this.client.openWebSocket(conversationId);
    const audio = new BrowserLiveAudioEngine(ws, options?.audioConfig);
    return new LiveVoiceSessionController({
      wsClient: ws,
      audioEngine: audio,
      preferBinaryAudio: options?.preferBinaryAudio ?? true,
    });
  }

  close(): void {
    this.networkMonitor.close();
  }
}

export interface SaasAgentBrowserCreateOptions {
  baseUrl: string;
  authOptions?: RuntimeAuthOptions;
  resiliencePolicy?: Partial<ResiliencePolicy>;
  tokenStorage?: StorageLike | null;
  checkpointStorage?: StorageLike | null;
  tokenStorageKey?: string;
  checkpointStorageKey?: string;
  fetchImpl?: typeof fetch;
  webSocketImpl?: WebSocketConstructor;
}

/**
 * Convenience factory wiring Web Storage tokens/checkpoints, `navigator.onLine`
 * network monitoring, and attachment pre-processing.
 */
export const SaasAgentBrowser = {
  create(options: SaasAgentBrowserCreateOptions): SaasAgentBrowserClient {
    const tokenStore = new BrowserStorageTokenStore({
      storageKey: options.tokenStorageKey,
      storage: options.tokenStorage,
    });
    const checkpointStore = new BrowserStorageRunCheckpointStore({
      storageKey: options.checkpointStorageKey,
      storage: options.checkpointStorage,
    });
    const networkMonitor = new BrowserNetworkMonitor();
    const client = new SaasAgentClient({
      baseUrl: options.baseUrl,
      tokenStore,
      checkpointStore,
      networkMonitor,
      authOptions: options.authOptions,
      resiliencePolicy: options.resiliencePolicy,
      fetchImpl: options.fetchImpl,
      webSocketImpl: options.webSocketImpl,
    });
    const attachments = new BrowserAttachmentProcessor(client);
    return new SaasAgentBrowserClient({
      client,
      attachments,
      tokenStore,
      checkpointStore,
      networkMonitor,
    });
  },
} as const;
