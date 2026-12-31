# Android Kotlin SDK 接入与对接指南

本文档面向需要在原生 Android（Kotlin / Jetpack Compose / ViewModel）应用中接入 `saasagent` 后端的客户端与服务端开发团队，覆盖**引入方式、双端认证换票、初始化、对话与多模态发送、弱网/杀进程恢复、HITL 审批恢复、WebSocket 实时语音及错误处理**全流程。

---

## 1. 环境与引入配置

### 1.1 运行要求

- **Android**：`minSdk = 26`（Android 8.0+），`compileSdk = 36`
- **JVM / Kotlin**：Java 17，Kotlin 2.0+，Coroutines 1.8+
- **模块说明**：
  - `:saas-agent-core`：纯 Kotlin/JVM 核心库（认证单飞刷新、AG-UI 1.0 协议模型、HTTP/SSE/WS 传输、`ResilientRunController`、`AguiEventReducer`）
  - `:saas-agent-android`：Android 平台适配库（`AndroidKeystoreTokenStore`、`AndroidSQLiteRunCheckpointStore`、`AndroidNetworkMonitor`、`AndroidAttachmentProcessor`、`AndroidLiveAudioEngine`、`SaasAgentAndroid`）

### 1.2 Gradle 引入

#### 方式 A：源码 Composite Build（推荐本地联调与源码定制）

在宿主 Android 项目的 `settings.gradle.kts` 中加入：

```kotlin
includeBuild("../path/to/saasagent/sdk/android") {
    dependencySubstitution {
        substitute(module("com.saasagent.sdk:saas-agent-core"))
            .using(project(":saas-agent-core"))
        substitute(module("com.saasagent.sdk:saas-agent-android"))
            .using(project(":saas-agent-android"))
    }
}
```

在 App 模块的 `build.gradle.kts` 中引入：

```kotlin
dependencies {
    implementation("com.saasagent.sdk:saas-agent-android:0.1.0")
}
```

#### 方式 B：本地打包 AAR / JAR

在 `sdk/android` 目录执行：

```powershell
.\gradlew.bat :saas-agent-core:jar :saas-agent-android:assembleRelease --no-daemon
```

产物位于：
- `saas-agent-core/build/libs/saas-agent-core-0.1.0.jar`
- `saas-agent-android/build/outputs/aar/saas-agent-android-release.aar`

将产出的 `saas-agent-android-release.aar`（以及依赖的 `:saas-agent-core` JAR）引入宿主工程即可。

### 1.3 权限声明

`:saas-agent-android` 的 `AndroidManifest.xml` 已默认声明 `INTERNET`、`ACCESS_NETWORK_STATE` 与 `MODIFY_AUDIO_SETTINGS`。若启用实时语音模式（`AndroidLiveAudioEngine`），宿主 App 需额外声明并在运行时申请录音权限；若要在 Android 12+（API 31+）展示和切换蓝牙耳机名称/连接态，建议一并声明 `BLUETOOTH_CONNECT`：

```xml
<uses-permission android:name="android.permission.RECORD_AUDIO" />
<!-- 可选：Android 12+ 蓝牙耳机通信路由 -->
<uses-permission android:name="android.permission.BLUETOOTH_CONNECT" />
```

---

## 2. 安全接入与登录换票流程（必读）

> **安全红线**：Android 客户端**严禁**内置或下发 `sk-app-*` App API Key。端侧只允许持有短期终端用户 JWT（`access_token`）与 Refresh Token（`rt_user_*`）。

```text
+-------------+        1. App 自有登录         +--------------------+
| Android App | -----------------------------> | 宿主业务后端        |
|             |                                | (保管 sk-app-* Key)|
|             |  3. 下发 access_token          |                    |
|             |     + refresh_token            |  2. POST /v1/apps/ |
|             | <----------------------------- |  users/exchange-   |
+-------------+                                |  token             |
      │                                        +--------------------+
      │ 4. Bearer <JWT> 直连 saasagent                   │
      ▼                                                  ▼
+-------------------------------------------------------------------+
|                        saasagent Server                           |
+-------------------------------------------------------------------+
```

### 2.1 宿主业务后端换票

用户完成你方自有登录（手机号/OAuth/SSO）后，由**你的业务服务端**携带 `X-API-Key: sk-app-...` 调用 `saasagent`：

```http
POST /v1/apps/users/exchange-token
X-API-Key: sk-app-xxxxxxxxxxxxxxxx
Content-Type: application/json

{
  "external_sub": "your-user-id-10001",
  "create_if_missing": true,
  "display_name": "张三",
  "email": "zhangsan@example.com",
  "expires_in_minutes": 60
}
```

服务端返回 `ExchangeUserTokenResponse`（关键字段：`id`、`app_id`、`access_token`、`refresh_token`、`expires_in`），由业务后端透传给 Android 客户端。

### 2.2 若使用外部 OIDC IdP

如果接入方直接采用第三方 OIDC JWT（如 Auth0 / Firebase / 自建 JWKS），客户端直接把 OIDC Access Token 写入 `TokenSession(accessToken = oidcJwt)`，并在初始化 SDK 时通过 `RuntimeAuthOptions(appId = "...", appSlug = "...")` 附带 `X-App-Id` 或 `X-App-Slug` 请求头。

---

## 3. SDK 初始化与生命周期管理

建议在 `Application` 单例或 Hilt/Koin `@Singleton` 模块中创建 `SaasAgentAndroidClient`：

```kotlin
import android.app.Application
import com.saasagent.sdk.auth.RuntimeAuthOptions
import com.saasagent.sdk.auth.TokenSession
import com.saasagent.sdk.runtime.ResiliencePolicy
import com.saasagent.sdk.android.SaasAgentAndroid
import com.saasagent.sdk.android.SaasAgentAndroidClient

class MyApplication : Application() {
    lateinit var agentSdk: SaasAgentAndroidClient
        private set

    override fun onCreate() {
        super.onCreate()
        agentSdk = SaasAgentAndroid.create(
            context = this,
            baseUrl = "https://agent.example.com",
            authOptions = RuntimeAuthOptions(
                refreshLeewaySeconds = 60L, // 距过期不足 60s 自动预刷新
            ),
            resiliencePolicy = ResiliencePolicy(
                maxStreamReconnectAttempts = 12,
                initialBackoffMs = 500L,
                maxBackoffMs = 15_000L,
                createRunRetriesOnNetworkError = 3,
            ),
        )
    }

    override fun onTerminate() {
        super.onTerminate()
        agentSdk.close() // 释放 ConnectivityManager 回调与 SQLite 连接
    }
}
```

### 写入与退出 Token 会话

SDK 会自动使用 `AndroidKeystoreTokenStore`（AndroidKeyStore AES-256-GCM 硬件加密）落盘并在内存缓存：

```kotlin
// 登录换票成功后写入（注意 exchange-token 返回的 user id 字段名为 id）
suspend fun onLoginSuccess(
    accessToken: String,
    refreshToken: String,
    expiresInSeconds: Long,
    userId: String,
    appId: String,
) {
    agentSdk.client.setTokenSession(
        TokenSession(
            accessToken = accessToken,
            refreshToken = refreshToken,
            expiresInSeconds = expiresInSeconds,
            userId = userId,
            appId = appId,
        )
    )
}

// 退出登录：吊销服务端 JWT jti 与 Refresh Token 并清空本地 Keystore
suspend fun logout() {
    agentSdk.client.auth.logout(revokeAll = false)
}
```

> **并发刷新安全说明**：`saasagent` 的 `POST /v1/auth/refresh` 会执行 Refresh Token 复用检测，并发提交同一个 `refresh_token` 会导致整个令牌家族被吊销。SDK 内部 `AuthCoordinator` 已用 `Mutex` 实现**单飞刷新（Single-flight）**，多个接口同时遇到 `401` 时只会发出一次刷新请求，无需业务侧再加锁。

---

## 4. 对话准备：发现 Agent、能力协商与会话管理

在进入聊天页面时，建议按以下顺序获取可用的 Agent 与能力配置：

```kotlin
val sdk = agentSdk.client

// 1. 拉取当前 App 绑定的可用 Agent 列表 (GET /v1/apps/me/agents)
val agents = sdk.apps.listBoundAgents()
val targetAgentId = agents.first().agentId

// 2. 获取 Agent AG-UI 能力声明 (GET /v1/agents/{agentId}/agui/capabilities)
// 可据此决定 UI 是否展示思考折叠面板、多模态附件按钮、A2UI 容器等
val capabilities = sdk.apps.getAgentCapabilities(targetAgentId)

// 3. 创建或复用 Conversation
val conversation = sdk.conversations.create(
    agentId = targetAgentId,
    title = "新对话",
)
val conversationId = conversation.id
```

常用会话、模型目录、沙箱与记忆维护接口：
- `sdk.users.issueMyToken(expiresInMinutes)` / `sdk.users.listMyUsageRecords(limit)`
- `sdk.apps.listModels()`：获取模型 Provider 目录、默认值与 BYOK 限制
- `sdk.apps.getAgentCatalog()` / `sdk.apps.listAgentPresets()`：获取 Agent 能力目录与内置蓝图预设
- `sdk.apps.exportBlueprint()` / `sdk.apps.applyBlueprint(request)`（仅限 App 后端凭据）：导出或以声明式事务（支持 `dry_run`）一键幂等配置知识库、工具、Agent 与定时任务
- `sdk.conversations.list()`：获取当前用户的历史会话列表
- `sdk.conversations.getMessages(conversationId)`：进入已有会话时拉取用户态历史消息（不暴露 ADK 内部字段）
- `sdk.conversations.getState(conversationId)`：获取会话状态（`user:` 作用域状态 + 上下文压缩摘要元数据）
- `sdk.conversations.rotateSession(conversationId)`：在保持 `conversationId` 不变的情况下轮换底层 ADK Session（返回最新 `Conversation` 并触发长期记忆整理）
- `sdk.conversations.rewind(conversationId, rewindBeforeInvocationId)`：回退会话状态与产物到指定检查点之前
- `sdk.conversations.listAdkSessions(conversationId)`：查询会话绑定的 ADK Session 列表
- `sdk.conversations.saveArtifact` / `listArtifacts` / `listArtifactVersions` / `getArtifact` / `deleteArtifact`：会话级 / 用户级产物管理（按路径段编码 `user:` 与子目录）
- `sdk.knowledge.list` / `get` / `listDocuments` / `getDocument` / `listDocumentChunks` / `search` / `searchMulti`：知识库与文档检索
- `sdk.sandboxes.list` / `get` / `renew` / `delete` / `listAuditLogs`：安全沙箱生命周期与审计日志
- `sdk.memories.list(category, limit)` / `sdk.memories.search(...)` / `sdk.memories.update(memoryId, UpdateMemoryRequest(...))` / `sdk.memories.delete(memoryId)` / `sdk.memories.getProfile()` / `sdk.memories.updateProfile(UpsertUserMemoryProfileRequest(...))` / `sdk.memories.runDreamReview(...)`：管理当前用户长期记忆、跨会话画像与 Dream Review 整理（`GET` / `POST /search` / `PUT` / `DELETE /v1/memories`、`GET`/`PUT /v1/memories/profile`、`POST /v1/memories/dream-review`）

---

## 5. 核心对话链路：多模态附件 + 解耦流式 Run + UI 归约

移动端**不要**手动拼接无状态的 `POST /agui` 请求。`sdk.runs.sendMessageAndStream(...)` 默认封装了以下生产韧性流水线：
1. 生成 `Idempotency-Key` 并在本地 SQLite（`AndroidSQLiteRunCheckpointStore`）落库 `RunCheckpoint`；
2. 调用 `POST /v1/conversations/{id}/runs?stream=false` 创建后台解耦 Run（弱网超时自动按同一 `Idempotency-Key` 重试，不重复扣费）；
3. 拿到 `runId` 后订阅 `GET /v1/runs/{runId}/events?after_seq={lastSeq}`，实时推进本地 `lastSeq` 水位线并在断网/切后台恢复时按 `after_seq` 自动续传去重。

### 5.1 完整 ViewModel 示例

```kotlin
class ChatViewModel(
    private val agentSdk: SaasAgentAndroidClient,
    private val conversationId: String,
) : ViewModel() {

    private val sdk = agentSdk.client

    private val _uiState = MutableStateFlow(RunUiState())
    val uiState: StateFlow<RunUiState> = _uiState.asStateFlow()

    private var activeRunJob: Job? = null

    fun sendMessage(text: String, attachmentUris: List<Uri> = emptyList()) {
        activeRunJob?.cancel()
        activeRunJob = viewModelScope.launch {
            try {
                // 1. 若有图片/文件附件，先通过 AndroidAttachmentProcessor 端侧压缩与 10 MiB 校验后上传至 /v1/files
                val fileIds = attachmentUris.map { uri ->
                    agentSdk.attachments.uploadUri(
                        uri = uri,
                        options = AttachmentOptions(
                            purpose = "attachment",
                            maxImageDimensionPx = 2048,
                            jpegQuality = 85,
                        ),
                    ).id
                }

                // 2. 启动解耦 Run 并获取可自动断线重连的 AG-UI 事件流
                val frames = sdk.runs.sendMessageAndStream(
                    conversationId = conversationId,
                    message = text,
                    fileIds = fileIds,
                    autoResumeOnCrash = true,
                )

                // 3. 后台归约为不可变 RunUiState（默认 33ms 合并高频 delta，保证 Compose 60/120fps）
                sdk.runs.observeUiState(frames, coalesceWindowMs = 33L)
                    .collect { state ->
                        _uiState.value = state
                    }
            } catch (e: SaasAgentApiException) {
                handleApiError(e)
            }
        }
    }

    fun cancelCurrentRun() {
        val runId = _uiState.value.runId ?: return
        viewModelScope.launch {
            runCatching { sdk.runs.cancel(runId) }
        }
    }
}
```

### 5.2 UI 层如何消费 `RunUiState`

`RunUiState` 已将所有 AG-UI 1.0 事件整理为可直接绑定 Compose / RecyclerView 的结构：

- `phase: RunPhase`：`QUEUED_LOCAL` / `STARTING` / `THINKING` / `STREAMING` / `INTERRUPTED` / `COMPLETED` / `CANCELLED` / `FAILED`
- `messages: List<StreamingTextMessage>`：流式文本气泡列表（含 `isComplete` 与 `subagentRunId`）
- `reasoningMessages: List<StreamingReasoningMessage>`：当 Agent 开启 `capabilities.reasoning.supported=true` 时的思考流内容；未开启时可通过 `activeSteps.contains("thinking")` 展示“正在思考”占位动画
- `progressActivities: List<ActivitySurfaceState>`：服务端在首字吐出前、工具等待期与原生工具执行期发射的 `ACTIVITY_SNAPSHOT(PROGRESS)` 进度与耗时心跳（`content["phase"]` 如 `"provider_native_tool"`、`content["toolType"]`、`content["toolPhase"]`、`content["query"]`、`content["elapsedSeconds"]`）
- `providerNativeTools: List<ProviderNativeToolState>`：自动归约 `provider_native_tool_progress` 与 `provider_native_tool_result`（忽略 `annotation` 进度事件；累加 `code_delta` / `arguments_delta`，按 `callId` 合并 `queries`、`sources` 与终态 `result`）
- `toolCalls: List<ToolCallState>`：工具调用名称、流式参数 JSON、执行结果
- `subagents: Map<String, SubagentBranchState>`：多 Agent 委派并行分支状态
- `a2uiSurfaces: List<ActivitySurfaceState>`：`activityType == "a2ui-surface"` 的原始动态界面活动载荷
- `parsedA2uiSurfaces: List<A2uiSurfaceModel>`：由 `A2uiSurfaceEngine` 自动归约的 A2UI 1.0 / v0.9 表面状态（支持 `createSurface` 单消息/增量、`updateComponents`、`updateDataModel`、`deleteSurface` 与 `@path` 数据绑定）；发消息时可通过 `forwardedProps = A2uiProtocolConstants.defaultV10ForwardedProps()` 声明客户端 A2UI 1.0 Catalog 能力，并可用 `A2uiSurfaceEngine.extractAndStripFromText()` 对旧版历史文本中的 `<a2ui-json>` 做兜底剥离与解析
- `sharedState: JsonElement`：经 RFC 6902 `STATE_DELTA` 实时更新的 `user:` 状态
- `interrupts: List<AguiInterrupt>`：暂停中断载荷；通过 `isAwaitingHumanApproval` 与 `isAwaitingBackgroundTool` 区分人工审批（HITL）与后台长任务（LRO，如视频生成）

---

## 6. 切后台挂起与进程被杀恢复

当用户切后台返回（`Lifecycle.Event.ON_START`）或 App 被系统强杀重启后，在进入会话页或初始化 `ViewModel` 时执行一次断点对账：

```kotlin
fun recoverInFlightRuns() {
    viewModelScope.launch {
        // 1. 核对本地 SQLite 未终结断点 (GET /v1/runs/{runId})
        //    若原 paused Run 已被服务端 LRO 自动恢复（resumedByRunId != null），SDK 会自动推进到子 Run
        val pendingRuns = sdk.runs.reconcilePending(conversationId)

        for (run in pendingRuns) {
            val cp = agentSdk.checkpointStore.getByRunId(run.id)
            val afterSeq = cp?.lastSeq ?: 0L

            // 2. 仅拉取断点之后漏掉的事件 (after_seq)，并在 LRO 自动恢复时无缝跟进 resumedByRunId
            val tailFrames = sdk.runs.followRunChain(runId = run.id, afterSeq = afterSeq)
            sdk.runs.observeUiState(tailFrames).collect { state ->
                _uiState.value = state
            }
        }
    }
}
```

---

## 7. 人机协同（HITL）审批中断与后台 LRO 任务区分

`saasagent` 中有两种情况会让 Run 进入 `paused` 并发射 `RUN_FINISHED(outcome="interrupt")`：
1. **人工审批（HITL）**：`uiState.isAwaitingHumanApproval == true`，需客户端弹窗让用户确认后调用 `resumeAndStream(...)`；
2. **后台长耗时工具（LRO，如 `generate_video`）**：`uiState.isAwaitingBackgroundTool == true`（`interrupt.reason == "long_running_tool"`），服务端会在上游视频任务完成后自动恢复子 Run（`resumedByRunId`），客户端无需弹窗，可展示 A2UI 进度卡片并监听 `/v1/media/tasks/{taskId}` 或调用 `followRunChain`。

```kotlin
// 当 uiState.value.isAwaitingHumanApproval == true 时展示审批按钮
val interrupt = uiState.value.interrupts.firstOrNull()

fun submitApproval(pausedRunId: String, interrupt: AguiInterrupt, approved: Boolean) {
    viewModelScope.launch {
        val frames = sdk.runs.resumeAndStream(
            pausedRunId = pausedRunId,
            confirmed = approved,
            payload = buildJsonObject { put("approved", approved) },
            interruptId = interrupt.id,
            toolCallId = interrupt.toolCallId,
        )
        sdk.runs.observeUiState(frames).collect { state ->
            _uiState.value = state
        }
    }
}
```

---

## 8. 媒体生成（图/视频）、A2UI 卡片按钮与终端用户积分

### 8.1 查询终端用户积分余额与流水

```kotlin
val wallet = sdk.users.getMyCredits()          // GET /v1/users/me/credits
val balance = wallet.balanceCredits

val ledger = sdk.users.getMyCreditLedger(20)   // GET /v1/users/me/credits/ledger
```

### 8.2 媒体模型目录与轻量 REST 调用（对接 A2UI 卡片按钮）

当对话中或媒体工具下发 A2UI `Image` / `ProgressBar` / `Video` 卡片时，卡片按钮（如“再来一张”、“以此图生成视频”、“取消任务”）可直接走轻量 REST 接口，不消耗对话 LLM Token：

```kotlin
// 1. 拉取模型目录与实时定价规则
val imageModels = sdk.media.listModels(modality = "image")

// 2. 同步生成图片 (POST /v1/media/images/generate)
val imgRes = sdk.media.generateImages(
    GenerateImageRequest(
        prompt = "赛博朋克风格的城市夜景",
        size = "1024x1024",
        conversationId = conversationId,
    )
)
// 将相对签名路径 /v1/media/artifacts/{token} 转为完整 URL，直接喂给 Coil / Glide
val fullImageUrl = sdk.resolveMediaUrl(imgRes.mediaUrl)

// 3. 异步提交视频生成任务 (POST /v1/media/videos/generate -> 202 Accepted)
val vidTask = sdk.media.generateVideo(
    GenerateVideoRequest(
        prompt = "镜头缓缓推进",
        firstFrameArtifact = imgRes.filename,
        firstFrameVersion = imgRes.version,
        duration = 5,
        resolution = "768P",
        conversationId = conversationId,
    )
)

// 4. 轮询视频任务进度或取消（支持 HTTP 206 Range 边下边播）
val taskStatus = sdk.media.getTask(vidTask.taskId, sync = true)
if (taskStatus.status == "completed" && taskStatus.mediaUrl != null) {
    val videoPlayUrl = sdk.resolveMediaUrl(taskStatus.mediaUrl) // 喂给 ExoPlayer / Media3
}
// 取消任务并原路退回预扣积分：
// sdk.media.cancelTask(vidTask.taskId)
```

---

## 9. 双向 WebSocket 与实时语音 Live Mode（可选）

对于需要低延迟双工音频/视频抽帧交互的场景，**推荐使用开箱即用的 `LiveVoiceSessionController`**（内部自动完成 WS 建连、二进制裸 PCM 帧与控制信令分流、低延迟异步 `AudioTrack` 播放队列、打断代次防串音清空并定稿当前助手字幕、统一 `replace`/`append` 字幕合并、`interactionStatus`/`session_resumption`/`go_away`/`adk_live_error` 生命周期处理、`AudioManager.MODE_IN_COMMUNICATION` 硬件 AEC/NS/AGC、软静音、外放/听筒/蓝牙/有线耳机路由控制、音频焦点打断与降音，以及独立高频 RMS 音量流）：

```kotlin
// 1. 一行创建实时语音会话控制器（默认启用二进制裸 PCM 帧与 AUTO 蓝牙->有线->外放->听筒路由）
val voiceSession = agentSdk.openLiveVoiceSession(
    conversationId = conversationId,
    audioConfig = LiveAudioConfig(defaultAudioRoute = LiveAudioRoute.AUTO),
    preferBinaryAudio = true,
)

// 2. 在 Compose / ViewModel 订阅会话状态（phase、captions、activeToolName、isMuted、activeAudioRoute、availableAudioRoutes、interactionStatus、lastTurnCompleteReason、lastUsage、lastVideoFrame、resumptionHandle、goAwayWarning、metrics、errorMessage）
// 标准流式场景下，AguiEventReducer 会自动将 adk_tool_display_names 映射到 RunUiState.toolDisplayNames 与 ToolCallState.displayName
val uiJob = viewModelScope.launch {
    voiceSession.state.collect { state ->
        // state.phase: IDLE / CONNECTING / LISTENING / TOOL_RUNNING / SPEAKING / STOPPED / ERROR
        // state.captions: 自动按 update_mode (append/replace) 与 is_final 合并后的用户与助手字幕
    }
}

// 3. 单独订阅高频 RMS 音量流（0f..1f）驱动声波球/波形动效，不触发字幕列表高频重组
val meterJob = viewModelScope.launch {
    launch { voiceSession.inputAudioLevel.collect { level -> /* 用户麦克风音量 */ } }
    launch { voiceSession.outputAudioLevel.collect { level -> /* 助手播报音量 */ } }
}

// 4. 确保已获取 Manifest.permission.RECORD_AUDIO 后发起实时语音会话
voiceSession.start()

// 5. 软静音（不释放 AudioRecord/AEC）、切换外放/听筒/蓝牙、断线续接、抢话打断、文字插话、抽帧、挂断
fun onToggleMute() = voiceSession.toggleMute()
fun onSelectRoute(route: LiveAudioRoute) = voiceSession.setAudioRoute(route) // AUTO / SPEAKER / EARPIECE / BLUETOOTH / WIRED_HEADSET
suspend fun onResumeAfterGoAway() = voiceSession.resume() // 自动携带最新 resumptionHandle
fun onUserBargeIn() = voiceSession.bargeIn()
fun onSendText(text: String) = voiceSession.sendText(text)
fun onCameraFrame(jpegBytes: ByteArray) = voiceSession.sendImageFrame(jpegBytes)
fun onStateUpdate(delta: JsonObject) = voiceSession.updateState(delta)
fun onPushToTalkStart() = voiceSession.startSpeaking()
fun onPushToTalkEnd() = voiceSession.stopSpeaking()
fun onHangUp() {
    voiceSession.close()
    meterJob.cancel()
    uiJob.cancel()
}
```

如需自行控制底层帧，仍可直接使用 `ConversationWebSocketClient` + `AndroidLiveAudioEngine`（底层复用 `/v1/auth/ws-ticket` 与 `/v1/ws/conversations/{id}`；二进制下行音频已分流到独立 `ws.audioFrames`，避免高频 PCM 挤占 `ws.messages` 控制信令缓冲）：

```kotlin
val ws = sdk.openWebSocket(conversationId)
val liveAudio = AndroidLiveAudioEngine(ws, context = appContext)

ws.connect()
val audioJob = viewModelScope.launch {
    ws.audioFrames.collect { frame ->
        liveAudio.enqueuePlayback(frame.pcmBytes, frame.sampleRateHz)
    }
}
val collectJob = viewModelScope.launch {
    ws.messages.collect { msg ->
        when (msg) {
            is WsServerMessage.LiveStarted -> {
                val useBinary = msg.audioTransport == "binary"
                liveAudio.startCapture(msg.liveId, useBinaryTransport = useBinary)
            }
            is WsServerMessage.LiveAguiEventMessage -> {
                // 处理 JSON 降级音频、adk_live_interrupted（调用 liveAudio.flushPlayback()）及统一字幕
            }
            is WsServerMessage.LiveError -> liveAudio.stopCapture()
            is WsServerMessage.LiveStopped -> liveAudio.stopCapture()
            else -> Unit
        }
    }
}
ws.liveStart(audioTransport = "binary")
```

---

## 10. Ambient 定时任务与入站事件触发

支持通过薄 API 管理无人值守 Cron 定时任务（`/v1/routines`）以及幂等触发入站业务事件（`POST /v1/agents/{agent_id}/trigger`）：

```kotlin
// 1. 创建 / 查询 / 手动触发定时任务
val routine = sdk.routines.create(
    CreateRoutineRequest(
        agentId = agentId,
        name = "Daily Digest",
        prompt = "Summarize today's highlights",
        cronExpression = "0 21 * * *",
        timezone = "Asia/Shanghai",
    )
)
val activeList = sdk.routines.list(status = "active")
val manualRun = sdk.routines.triggerNow(routine.id)

// 2. 入站事件触发（服务端在创建会话前按 event_id / Idempotency-Key 去重，默认 headless=true）
val triggered = sdk.apps.triggerAgent(
    agentId = agentId,
    request = TriggerAgentRequest(
        eventType = "expense.submitted",
        eventId = "exp-20261219-001",
        source = "finance-app",
        payload = buildJsonObject { put("amount", 250) },
    ),
    idempotencyKey = "exp-20261219-001",
)
// triggered.deduplicated == true 表示命中幂等重放，未重复创建会话或 Run
```

### 10.2 终端用户工具凭据管理（`/v1/user-credentials`）

当宿主 App 在客户端侧完成 OAuth 授权或需要管理已绑定的第三方工具凭据时，可通过 `sdk.userCredentials` 加密写入、查询元数据摘要与撤销授权（所有响应均仅含元数据，绝不回显明文 Token）：

```kotlin
// 1. 宿主 App 注入 OAuth2 / Bearer / API Key 凭据（Fernet 加密落库 adk_tool_credentials）
val saved = sdk.userCredentials.upsert(
    credentialKey = "gdrive-auth",
    request = UpsertUserCredentialRequest(
        authType = "oauth2",
        accessToken = accessToken,
        refreshToken = refreshToken,
        expiresAt = expiresAtEpochSec,
    ),
)

// 2. 查看当前用户已授权连接（仅返回 credential_key / auth_type / has_refresh_token / expires_at）
val items = sdk.userCredentials.list()

// 3. 用户主动解绑撤销授权
sdk.userCredentials.delete("gdrive-auth")
```

### 10.3 知识库增强检索与切片查看

```kotlin
// 1. 单知识库检索（支持 fusionMode / rrfK / expandNeighbors / scoreThreshold / rerank 与 $gt/$gte/$lt/$lte/$ne/$nin 过滤）
val hits = sdk.knowledge.search(
    kbId = kbId,
    query = "退款政策",
    topK = 5,
    fusionMode = "rrf",
    scoreThreshold = 0.01,
)

// 2. 跨知识库联合检索（可选 synthesizeAnswer 生成带引用编号回答）
val multi = sdk.knowledge.searchMulti(
    KnowledgeMultiSearchRequest(
        kbIds = listOf("*"),
        query = "退款政策与 SLA",
        fusionMode = "rrf",
        synthesizeAnswer = true,
    )
)

// 3. 分页浏览文档切片
val chunks = sdk.knowledge.listDocumentChunks(kbId = kbId, documentId = docId, limit = 50, offset = 0)
```

---

## 11. 业务错误分诊与上线前检查清单

### 11.1 `SaasAgentApiException` 处理建议

| `error.kind` | HTTP | 服务端含义 | 端侧推荐动作 |
| --- | --- | --- | --- |
| `UNAUTHENTICATED` | 401 | JWT 失效且 Refresh 失败（如 Refresh Token 已过期或被吊销） | 清空会话并引导用户重新登录 / 向业务后端重新换票 |
| `PAYMENT_REQUIRED` | 402 | `USER_CREDITS_INSUFFICIENT`（终端用户积分不足）或服务侧钱包/试用/预算拦截（`APP_WALLET_EXHAUSTED` / `DEVELOPER_WALLET_EXHAUSTED` / `APP_BUDGET_EXCEEDED` / `TRIAL_MODEL_RESTRICTED` / `TRIAL_MEDIA_RESTRICTED`，亦覆盖平台托管 E2B 沙箱余额校验） | 先判断 `e.isUserCreditsInsufficient`（引导 C 端用户获取积分/看广告）与 `e.isAppBillingError`（服务侧欠费/限额，提示服务暂不可用，**不要**误导用户充值或看广告） |
| `PERMISSION_DENIED` | 403 | App 已停用、用户被禁用、Agent 使用了被 BYOK `allowed_models` 禁用的模型，或 `PLAN_FEATURE_DISABLED`（当前套餐显式禁用了该能力） | 先判断 `e.isPlanFeatureDisabled`（提示服务能力未在当前套餐启用），其余权限受限不重试 |
| `QUOTA_EXCEEDED` | 429 | 触发 RPM / TPM / 最大并发 Run 限流，或套餐月 Run / 沙箱分钟上限 | 提示“请求过于频繁，请稍后再试”并做退避 |
| `CONFLICT` | 409 | 同一 `Idempotency-Key` 传了不同请求体，或 Run 状态不允许操作 | 重新生成 `Idempotency-Key` 或刷新当前 Run 状态 |
| `DOMAIN_ERROR` | 400 | 请求参数或文件大小超出 `SAAS_AGENT_MAX_UPLOAD_BYTES` | 提示具体 `e.message` |

### 11.2 上线前检查清单

- [ ] 确认 APK / AAB 中**不含**任何 `sk-app-*` 或 `X-Platform-Admin-Key`。
- [ ] 确认所有长耗时聊天走 `sdk.runs.sendMessageAndStream`，并在页面 `ON_START` 接入 `reconcilePending`。
- [ ] 在发送图片前使用 `AndroidAttachmentProcessor` 完成端侧缩放与 10 MiB 上限拦截。
- [ ] 在 `Application` 或会话生命周期结束时释放 `agentSdk.close()` 与 `AndroidLiveAudioEngine.close()`。
- [ ] 接入方若启用混淆（R8/ProGuard），验证 `:saas-agent-android` 内置的 `consumer-rules.pro` 已生效。
