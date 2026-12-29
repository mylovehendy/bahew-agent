# `saas-agent-android-sdk` (Kotlin / Android)

Native Kotlin SDK for Universal AI Agent Server (`saasagent`), built for Android API 26+ (`minSdk = 26`, `compileSdk = 36`) with a pure JVM core (`:saas-agent-core`) and Android platform resilience adapters (`:saas-agent-android`).

完整接入与业务对接流程（换票认证、初始化、多模态发送、弱网/杀进程恢复、HITL 审批与 Live 语音）见 [INTEGRATION.md](INTEGRATION.md)。

## Modules

- `:saas-agent-core` — Pure Kotlin/JVM + Coroutines + OkHttp + `kotlinx.serialization`:
  - **Single-flight Auth (`AuthCoordinator`)**: Serializes `POST /v1/auth/refresh` under `Mutex` so concurrent `401` calls never trigger server-side refresh-token reuse revocation. Mobile apps must only hold short-lived end-user JWT + refresh tokens (never `sk-app-*`).
  - **AG-UI 1.0 & Platform Models (`AguiEvent`, `RunAgentInput`, REST DTOs)**: Full AG-UI 1.0 event union (`RUN_*`, `STEP_*`, `TEXT_MESSAGE_*`, `REASONING_*`, `TOOL_CALL_*`, `STATE_SNAPSHOT`/`STATE_DELTA`, `ACTIVITY_SNAPSHOT`/`ACTIVITY_DELTA`, `SUBAGENT_*`, `CUSTOM`, `RAW`) + forward-compatible `Unknown` fallback.
  - **Resilient Decoupled Run Controller (`ResilientRunController`)**:
    - Persists local `RunCheckpoint` (`idempotencyKey`, `runId`, `lastSeq`) before network calls.
    - Creates decoupled Runs (`POST /v1/conversations/{id}/runs?stream=false` with `Idempotency-Key` and `file_ids`).
    - Streams `GET /v1/runs/{id}/events?after_seq={lastSeq}` with `seq` deduplication, exponential backoff + jitter, and network-aware reconnection.
    - Supports HITL `resumeAndStream` (`POST /v1/runs/{id}/resume`), `followRunChain` for server auto-resumed LRO tasks, and post-kill `reconcilePending`.
  - **Media Generation & User Credits (`sdk.media`, `sdk.users.getMyCredits`)**:
    - Covers `/v1/media/{models,images/generate,videos/generate,tasks/*}`, `/v1/users/me/credits*`, and `resolveMediaUrl()` for HTTP `206 Range` signed media streaming.
  - **Event Reducer & JSON Patch (`AguiEventReducer`, `JsonPatchApplier`)**: Folds streaming events into immutable `RunUiState` (messages, reasoning, tool calls, subagents, `a2ui-surface` & `PROGRESS` activities, `user:` state, interrupts) with configurable UI frame coalescing.
  - **Bidirectional WebSocket & Live BIDI (`ConversationWebSocketClient`)**: Authenticates via one-time `POST /v1/auth/ws-ticket` (`Sec-WebSocket-Protocol: ticket.<ticket>`) and supports `start_run`, `subscribe_run`, `cancel_run`, `resume_run`, and `live_start` / `live_input` / `live_stop`.
- `:saas-agent-android` — Android platform adapters:
  - `AndroidKeystoreTokenStore`: AES-256-GCM hardware-backed token encryption via `AndroidKeyStore`.
  - `AndroidSQLiteRunCheckpointStore`: Process-death-resilient SQLite checkpoint persistence.
  - `AndroidNetworkMonitor`: `ConnectivityManager.NetworkCallback` triggering immediate stream reconnects on Wi-Fi / cellular handoff.
  - `AndroidAttachmentProcessor`: On-device image downscaling/JPEG compression & `maxUploadBytes` pre-flight check before `POST /v1/files`.
  - `AndroidLiveAudioEngine`: Full-duplex `AudioRecord` (`VOICE_COMMUNICATION` + hardware `AEC`/`NS`/`AGC`), soft mute, audio routing (`AUTO`/`SPEAKER`/`EARPIECE`/`BLUETOOTH`/`WIRED_HEADSET`), `AudioFocus` loss/duck handling, decoupled `inputAudioLevel`/`outputAudioLevel` RMS flows (`PcmAudioMeter`), bounded low-latency `AudioTrack` playback with barge-in generation guard.

## Quick Start

```kotlin
val androidSdk = SaasAgentAndroid.create(
    context = applicationContext,
    baseUrl = "https://agent.example.com",
)
val sdk = androidSdk.client

// 1. Store end-user TokenSession obtained from your backend's /v1/apps/users/exchange-token
sdk.setTokenSession(
    TokenSession(
        accessToken = userJwt,
        refreshToken = userRefreshToken,
        expiresInSeconds = 3600,
    )
)

// 2. Upload multimodal attachment (optional) & stream a resilient decoupled Run
val file = androidSdk.attachments.uploadUri(imageUri)
val frames = sdk.runs.sendMessageAndStream(
    conversationId = conversationId,
    message = "Analyze this screenshot",
    fileIds = listOf(file.id),
)

sdk.runs.observeUiState(frames).collect { uiState ->
    // Render uiState.messages, uiState.reasoningMessages, uiState.a2uiSurfaces, uiState.interrupts
}
```

## Build & Test

```powershell
# Using JDK 17 + ANDROID_HOME configured
.\gradlew.bat :saas-agent-core:test :saas-agent-android:testDebugUnitTest :saas-agent-core:jar :saas-agent-android:assembleDebug :saas-agent-android:assembleRelease --no-daemon
```
