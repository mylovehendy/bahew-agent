# Swift SDK Integration Guide (`SaasAgentSDK` — iOS 15+ / macOS 12+)

## Installation (Swift Package Manager)

Add `sdk/swift` as a local package or Git URL dependency in Xcode or `Package.swift`:

```swift
dependencies: [
    .package(path: "../sdk/swift"),
],
targets: [
    .target(
        name: "MyApp",
        dependencies: [
            .product(name: "SaasAgentCore", package: "SaasAgentSDK"),
            .product(name: "SaasAgentApple", package: "SaasAgentSDK"),
        ]
    ),
]
```

## Security Rule

Never embed `sk-app-*` API keys in an iOS or macOS app binary. Exchange a short-lived end-user JWT + refresh token from your backend via `POST /v1/apps/users/exchange-token`, then save it into `KeychainTokenStore`:

```swift
import SaasAgentCore
import SaasAgentApple

let sdk = SaasAgentApple.create(baseUrl: "https://agent.example.com")
await sdk.client.setTokenSession(TokenSession(
    accessToken: accessTokenFromYourBackend,
    refreshToken: refreshTokenFromYourBackend,
    expiresIn: 3600
))
```

## Decoupled Chat & A2UI Streaming

```swift
let conv = try await sdk.client.conversations.create(agentId: agentId, title: "Assistant")
let frames = sdk.client.runs.sendMessageAndStream(
    conversationId: conv.id,
    message: "Summarize my week",
    forwardedProps: A2uiProtocolConstants.defaultV10ForwardedProps(),
    autoResumeOnCrash: true
)
for try await uiState in sdk.client.runs.observeUiState(frames) {
    print("Phase:", uiState.phase, "Text:", uiState.messages.last?.text ?? "")
    for surface in uiState.parsedA2uiSurfaces {
        print("Surface:", surface.surfaceId, "Root:", surface.rootId)
    }
}
```

## Real-Time Voice (Live BIDI)

Add `NSMicrophoneUsageDescription` to your app's `Info.plist`, then:

```swift
let live = sdk.openLiveVoiceSession(conversationId: conv.id)
let unsub = live.subscribe { state in
    print("Voice phase:", state.phase, "Captions:", state.captions.count)
}
try await live.start()
```
`AppleLiveAudioEngine` enables hardware AEC (`AVAudioSession.Mode.voiceChat`) on iOS, streams 16kHz PCM16 over binary WebSocket frames, flushes playback immediately on barge-in, and handles `adk_live_session_resumption`.
`LiveVoiceSessionController` also exposes `lastTurnCompleteReason` (`adk_live_turn_complete`), `lastUsage` (`adk_live_usage`), and ephemeral `lastVideoFrame` (`adk_live_video`), while `AguiEventReducer` populates `toolDisplayNames` and `ToolCallState.displayName` from `adk_tool_display_names` and reduces `provider_native_tool_progress` / `provider_native_tool_result` into `providerNativeTools` (`[ProviderNativeToolState]`, ignoring `annotation` progress events). Native-tool lifecycle updates are also bridged to `ACTIVITY_SNAPSHOT(PROGRESS)` (`content["phase"] == "provider_native_tool"`) and surfaced in `progressActivities`.

## Namespaced Resource APIs

- `client.auth`: `refresh`, `logout`, `createWsTicket`
- `client.users`: `getMyProfile`, `updateMyProfile`, `issueMyToken`, `getMyUsageSummary`, `listMyUsageRecords`, `getMyCredits`, `getMyCreditLedger`
- `client.apps`: `getMyApp`, `listBoundAgents`, `listModels`, `getAgentCapabilities`, `getAgentCatalog`, `listAgentPresets`, `exportBlueprint`, `applyBlueprint`, `listA2uiCatalogs`, `getA2uiCatalog`, `triggerAgent`
- `client.conversations`: `create`, `list`, `get`, `update`, `delete`, `getMessages`, `getState`, `rotateSession`, `rewind`, `listAdkSessions`, `saveArtifact`, `listArtifacts`, `listArtifactVersions`, `getArtifact`, `deleteArtifact`
- `client.runs`: `create`, `list`, `get`, `getEventsHistory`, `getSteps`, `cancel`, `resume`, `streamEventsRaw`, `sendMessageAndStream`, `streamWithReconnect`, `followRunChain`, `resumeAndStream`, `observeUiState`, `reconcilePending`
- `client.files`: `upload`, `list`, `getMetadata`, `downloadBytes`, `delete`
- `client.media`: `listModels`, `generateImages`, `generateVideo`, `getTask`, `cancelTask`
- `client.memories`: `upsert`, `list`, `search`, `merge`, `update`, `delete`, `getProfile`, `updateProfile`, `runDreamReview`
- `client.knowledge`: `list`, `get`, `listDocuments`, `getDocument`, `listDocumentChunks`, `search`, `searchMulti`
- `client.routines`: `create`, `list`, `get`, `update`, `delete`, `triggerNow`
- `client.sandboxes`: `list`, `get`, `renew`, `delete`, `listAuditLogs`
- `client.userCredentials`: `list`, `upsert`, `delete`

## 402 / 403 Billing & Plan Error Triage

When handling `SaasAgentError.api`, differentiate end-user credit exhaustion, app/developer billing limits, and plan feature gating:

- `error.isUserCreditsInsufficient` (`USER_CREDITS_INSUFFICIENT`, `402` / `.paymentRequired`): the end-user's own media credit balance is low — show the user top-up / reward UI.
- `error.isAppBillingError` (`APP_WALLET_EXHAUSTED`, `DEVELOPER_WALLET_EXHAUSTED`, `APP_BUDGET_EXCEEDED`, `TRIAL_MODEL_RESTRICTED`, `TRIAL_MEDIA_RESTRICTED`, `402` / `.paymentRequired`): service-side wallet (including platform-managed E2B sandbox balance checks), trial policy, or monthly budget restriction — show a service unavailable message instead of prompting the end-user to buy credits.
- `error.isPlanFeatureDisabled` (`PLAN_FEATURE_DISABLED`, `403` / `.permissionDenied`): the requested feature is explicitly disabled by the resolved billing plan — do not retry; show a feature unavailable / plan upgrade message.
- `429` / `.quotaExceeded`: covers RPM / TPM / concurrent Run limits as well as monthly Run or sandbox-minute quotas.
