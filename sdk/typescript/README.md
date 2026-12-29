# `@saas-agent/sdk` (TypeScript / Web / Node)

Zero-dependency TypeScript SDK for Universal AI Agent Server (`saasagent`), built with Web Standard APIs for **browsers (React, Vue, Svelte, Angular, Next.js, Nuxt, vanilla HTML)**, **Electron**, **Deno**, and **Node 20+**.

Feature-equivalent to [`sdk/android/`](../android/README.md), split into framework-agnostic core modules (`@saas-agent/sdk`) and browser platform adapters (`@saas-agent/sdk/browser`).

完整接入与业务对接流程（换票认证、初始化、React / Vue 集成示例、多模态发送、弱网/刷新恢复、HITL 审批与 Live 实时语音）见 [INTEGRATION.md](INTEGRATION.md)。

## Capabilities

- **Single-flight Auth (`AuthCoordinator`)**: Serializes `POST /v1/auth/refresh` behind an in-flight Promise lock so concurrent `401` calls never trigger server-side refresh-token reuse revocation. Browser clients must only hold short-lived end-user JWT + refresh tokens (never `sk-app-*`).
- **AG-UI 1.0 & Platform Models (`AguiEvent`, `AguiEventParser`, `RunAgentInput`, REST DTOs)**: Complete discriminated union covering all 30 AG-UI 1.0 events (`RUN_*`, `STEP_*`, `TEXT_MESSAGE_*`, `REASONING_*`, `TOOL_CALL_*`, `STATE_SNAPSHOT`/`STATE_DELTA`, `ACTIVITY_SNAPSHOT`/`ACTIVITY_DELTA`, `SUBAGENT_*`, `CUSTOM`, `RAW`) + forward-compatible `UNKNOWN` fallback.
- **Resilient Decoupled Run Controller (`ResilientRunController`)**:
  - Persists local `RunCheckpoint` (`idempotencyKey`, `runId`, `lastSeq`) before network calls.
  - Creates decoupled Runs (`POST /v1/conversations/{id}/runs?stream=false` with `Idempotency-Key` and `file_ids`).
  - Streams `GET /v1/runs/{id}/events?after_seq={lastSeq}` with `seq` deduplication, exponential backoff + jitter, `AbortSignal` cancellation, and online/offline-aware reconnection.
  - Supports HITL `resumeAndStream`, LRO `followRunChain`, and post-reload `reconcilePending`.
- **A2UI v1.0 / v0.9 Engine (`A2uiSurfaceEngine`, `A2uiProtocolConstants`)**: Reduces `a2ui-surface` activities and operations, resolves `@path` bindings/templates/actions, and defensively strips inline `<a2ui-json>` streaming tails.
- **Event Reducer & JSON Patch (`AguiEventReducer`, `JsonPatchApplier`)**: Folds streaming events into immutable `RunUiState` with optional 33ms frame coalescing.
- **Full REST Namespace Parity**: `auth`, `users`, `apps`, `conversations`, `runs`, `files`, `media`, `memories`, `knowledge`, `routines`, `userCredentials`, plus `resolveMediaUrl()` and Web Crypto `verifyWebhookSignature()`.
- **Bidirectional WebSocket & Live BIDI (`ConversationWebSocketClient`, `LiveVoiceSessionController`, `LiveAudioBinaryFrame`)**: One-time `ws-ticket` authentication (`Sec-WebSocket-Protocol: ticket.<ticket>`), 8-byte binary PCM codec, barge-in flush, unified `append`/`replace` captions, `session_resumption`, `go_away`, and RMS level metering (`PcmAudioMeter`).
- **Browser Adapters (`@saas-agent/sdk/browser` & `SaasAgentBrowser.create`)**:
  - `BrowserStorageTokenStore` (`sessionStorage` default, SSR-safe fallback).
  - `BrowserStorageRunCheckpointStore` (`localStorage`, SSR-safe fallback).
  - `BrowserNetworkMonitor` (`navigator.onLine` + `window` online/offline events).
  - `BrowserAttachmentProcessor` (on-device image resize/JPEG re-encode + 10 MiB `maxUploadBytes` pre-flight check).
  - `BrowserLiveAudioEngine` (Web Audio `AudioWorkletNode` with `ScriptProcessorNode` fallback, AEC/NS/AGC, soft mute, gapless scheduled playback, barge-in generation guard).

## Quick Start

```ts
import { SaasAgentBrowser } from "@saas-agent/sdk";

const webSdk = SaasAgentBrowser.create({
  baseUrl: "https://agent.example.com",
});
const sdk = webSdk.client;

// 1. Store end-user TokenSession obtained from your backend's /v1/apps/users/exchange-token
await sdk.setTokenSession({
  access_token: userJwt,
  refresh_token: userRefreshToken,
  expires_in: 3600,
});

// 2. Upload multimodal attachment (optional) & stream a resilient decoupled Run
const file = await webSdk.attachments.uploadFile(selectedFile);
const frames = sdk.runs.sendMessageAndStream(conversationId, {
  message: "Analyze this screenshot",
  fileIds: [file.id],
});

for await (const uiState of sdk.runs.observeUiState(frames)) {
  console.log(uiState.phase, uiState.messages, uiState.parsedA2uiSurfaces, uiState.interrupts);
}
```

## Build & Test

```powershell
# Run all tests directly via Node 24 native TypeScript runner
node --test sdk/typescript/tests/*.test.ts

# Strict type-check (uses TypeScript 5.9+)
& .\admin\node_modules\.bin\tsc.cmd --noEmit -p sdk/typescript/tsconfig.json
```
