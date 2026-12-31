# TypeScript / Web SDK 接入与对接指南

本文档面向需要在 **Web 前端（React / Vue / Svelte / Angular / Next.js / Nuxt / 原生 HTML）**、**Electron** 或 **Node.js 20+** 中接入 `saasagent` 后端的团队，覆盖**引入方式、双端认证换票、初始化、框架薄封装（React / Vue）、对话与多模态发送、弱网/刷新恢复、HITL 审批、媒体积分、WebSocket Live 实时语音及上线检查清单**。

---

## 1. 环境与引入配置

### 1.1 运行要求

- **零运行时依赖**，仅依赖标准 Web API（`fetch`、`ReadableStream`、`FormData`、`Blob`、`WebSocket`、`crypto.subtle`、`AudioContext`）。
- **浏览器**：所有现代 Chromium / Safari / Firefox 浏览器。
- **服务端 / 工具链**：Node.js 20+（测试直接用 Node 24 原生 TS 执行）、Deno、Bun、TypeScript 5.7+。
- **入口说明**：
  - `@saas-agent/sdk`：核心层 + 浏览器适配层全量导出。
  - `@saas-agent/sdk/browser`：仅浏览器适配层（SSR 友好，在 Node/SSR 导入时不会访问 `window`/`localStorage`）。

### 1.2 安装与构建

```powershell
# 本地联调或源码引用
cd sdk/typescript
npm run typecheck   # 严格类型检查
npm run test        # Node 原生测试
npm run build       # 输出 ESM + .d.ts 到 dist/
```

宿主前端项目若在 monorepo 或本地路径中，可直接通过 `file:../path/to/saasagent/sdk/typescript` 或 workspace 引用。

---

## 2. 安全接入与登录换票流程（必读）

> **安全红线**：浏览器客户端（打包后的 JS/TS）**严禁**内置或下发 `sk-app-*` App API Key 或 `X-Platform-Admin-Key`。前端只允许持有短期终端用户 JWT（`access_token`）与 Refresh Token（`rt_user_*`）。

```text
+---------------+        1. 网站自有登录         +---------------------+
| Web / SPA App | -----------------------------> | 宿主业务后端         |
| (TS Core SDK) |                                | (保管 sk-app-* Key) |
|               |  3. 下发 access_token          |                     |
|               |     + refresh_token            |  2. POST /v1/apps/  |
|               | <----------------------------- |  users/exchange-    |
+---------------+                                |  token              |
      │                                          +---------------------+
      │ 4. Bearer <JWT> 直连 saasagent                   │
      ▼                                                  ▼
+----------------------------------------------------------------------+
|                          saasagent Server                            |
+----------------------------------------------------------------------+
```

### 2.1 宿主业务后端换票（任意后端语言均可）

网站后端可使用 Java / Go / Python / PHP / Node.js 等任意语言，携带 `X-API-Key: sk-app-...` 调用：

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

服务端返回 `id`、`app_id`、`access_token`、`refresh_token`、`expires_in`，透传给浏览器端写入 SDK 即可。

### 2.2 若使用外部 OIDC IdP

在初始化 SDK 时通过 `authOptions: { appId: "...", appSlug: "..." }` 附带 `X-App-Id` 或 `X-App-Slug` 请求头，并把 OIDC Access Token 传入 `sdk.setTokenSession({ access_token: oidcJwt })`。

---

## 3. SDK 初始化与生命周期管理

```ts
import { SaasAgentBrowser } from "@saas-agent/sdk";

export const webSdk = SaasAgentBrowser.create({
  baseUrl: "https://agent.example.com",
  authOptions: {
    refreshLeewaySeconds: 60, // 距过期不足 60s 自动预刷新
  },
  resiliencePolicy: {
    maxStreamReconnectAttempts: 12,
    initialBackoffMs: 500,
    maxBackoffMs: 15_000,
    createRunRetriesOnNetworkError: 3,
  },
});

export const sdk = webSdk.client;
```

### 写入与退出 Token 会话

`BrowserStorageTokenStore` 默认使用 `sessionStorage`（降低跨标签页/长期 XSS 风险）；如需跨标签页保留登录态，可显式传 `tokenStorage: localStorage`。

```ts
// 登录换票成功后写入
await sdk.setTokenSession({
  access_token: accessToken,
  refresh_token: refreshToken,
  expires_in: expiresInSeconds,
  user_id: userId,
  app_id: appId,
});

// 退出登录：远端吊销 Refresh Token 并清空本地存储
await sdk.auth.logout({ revokeAll: false });
```

> **并发刷新安全说明**：`saasagent` 的 `POST /v1/auth/refresh` 会执行 Refresh Token 复用检测。SDK 内部 `AuthCoordinator` 已使用 **Single-flight Promise 锁**，多个并发请求同时遇到 `401` 时只会发出一次刷新请求，无需业务侧加锁。

---

## 4. 对话准备：发现 Agent、能力协商与会话管理

```ts
// 1. 获取当前 App 绑定的可用 Agent 列表
const agents = await sdk.apps.listBoundAgents();
const targetAgentId = agents[0]!.agent_id;

// 2. 获取 Agent AG-UI 能力声明（决定是否展示思考折叠面板、附件上传、A2UI 容器等）
const capabilities = await sdk.apps.getAgentCapabilities(targetAgentId);

// 3. 创建或复用 Conversation
const conversation = await sdk.conversations.create({
  agentId: targetAgentId,
  title: "新对话",
});
```

常用会话、模型目录、沙箱与记忆接口：
- `sdk.users.issueMyToken(expiresInMinutes?)` / `listMyUsageRecords(limit?)`
- `sdk.apps.listModels()`：获取模型 Provider 目录、默认值与 BYOK 限制
- `sdk.apps.getAgentCatalog()` / `sdk.apps.listAgentPresets()`：获取 Agent 能力目录（模板、内置工具、插件、回调、编排模式与配置 Schema）与内置蓝图预设
- `sdk.apps.exportBlueprint()` / `sdk.apps.applyBlueprint(request)`（仅限 App 后端凭据）：导出或以声明式事务（支持 `dry_run: true`）一键幂等创建/更新知识库、工具、多 Agent 编排与定时任务
- `sdk.conversations.list()` / `get(id)` / `update(id, ...)` / `delete(id)`
- `sdk.conversations.getMessages(conversationId)`：获取用户态历史消息
- `sdk.conversations.getState(conversationId)`：获取 `user:` 状态与上下文压缩摘要
- `sdk.conversations.rotateSession(conversationId)`：轮换底层 ADK Session（返回最新 `Conversation`）
- `sdk.conversations.rewind(conversationId, rewindBeforeInvocationId)`：回退会话状态与产物
- `sdk.conversations.listAdkSessions(conversationId)`：查询会话绑定的 ADK Session 列表
- `sdk.conversations.saveArtifact` / `listArtifacts` / `listArtifactVersions` / `getArtifact` / `deleteArtifact`（自动按路径段编码 `user:` 与子目录）
- `sdk.knowledge.list` / `get` / `listDocuments` / `getDocument` / `listDocumentChunks` / `search` / `searchMulti`
- `sdk.sandboxes.list` / `get` / `renew` / `delete` / `listAuditLogs`
- `sdk.memories.upsert(...)` / `list(...)` / `search(...)` / `merge(...)` / `update(id, ...)` / `delete(id)` / `getProfile()` / `updateProfile(...)` / `runDreamReview(...)`

---

## 5. 核心对话链路与前端框架集成

`sdk.runs.sendMessageAndStream(...)` 内置完整生产韧性流水线：
1. 生成 `Idempotency-Key` 并在 `BrowserStorageRunCheckpointStore`（`localStorage`）持久化 `RunCheckpoint`；
2. 调用 `POST /v1/conversations/{id}/runs?stream=false` 创建后台解耦 Run（弱网超时按同一 `Idempotency-Key` 重试）；
3. 按 `GET /v1/runs/{runId}/events?after_seq={lastSeq}` 订阅流式事件，推进水位线并在断网/恢复时自动去重续传。

### 5.1 原生 TypeScript 示例

```ts
const controller = new AbortController();
const fileIds = await Promise.all(
  selectedFiles.map((f) => webSdk.attachments.uploadFile(f).then((r) => r.id)),
);

const frames = sdk.runs.sendMessageAndStream(conversationId, {
  message: "分析这张截图",
  fileIds,
  autoResumeOnCrash: true,
  signal: controller.signal,
});

for await (const uiState of sdk.runs.observeUiState(frames, { coalesceWindowMs: 33 })) {
  render(uiState);
}

// 取消当前 Run
// controller.abort();
// await sdk.runs.cancel(currentRunId);
```

### 5.2 React 薄封装示例（无需额外安装官方 React 包）

```ts
import { useRef, useState, useSyncExternalStore } from "react";
import { createInitialRunUiState, type RunUiState } from "@saas-agent/sdk";
import { webSdk, sdk } from "./agentSdk";

export function useAgentChat(conversationId: string) {
  const [uiState, setUiState] = useState<RunUiState>(() => createInitialRunUiState());
  const abortRef = useRef<AbortController | null>(null);

  async function sendMessage(text: string, files: File[] = []) {
    abortRef.current?.abort();
    const ac = new AbortController();
    abortRef.current = ac;

    const fileIds = await Promise.all(
      files.map((f) => webSdk.attachments.uploadFile(f, { signal: ac.signal }).then((r) => r.id)),
    );

    const frames = sdk.runs.sendMessageAndStream(conversationId, {
      message: text,
      fileIds,
      autoResumeOnCrash: true,
      signal: ac.signal,
    });

    for await (const next of sdk.runs.observeUiState(frames)) {
      setUiState(next);
    }
  }

  return { uiState, sendMessage, abort: () => abortRef.current?.abort() };
}

// 订阅实时语音状态（ReadonlyStateStore 天然兼容 useSyncExternalStore）
// const voiceState = useSyncExternalStore(
//   (cb) => voiceSession.state.subscribe(cb),
//   () => voiceSession.state.value,
// );
```

### 5.3 Vue 3 Composable 薄封装示例

```ts
import { shallowRef, onScopeDispose } from "vue";
import { createInitialRunUiState, type RunUiState } from "@saas-agent/sdk";
import { sdk } from "./agentSdk";

export function useAgentChat(conversationId: string) {
  const uiState = shallowRef<RunUiState>(createInitialRunUiState());
  let abortController: AbortController | null = null;

  async function sendMessage(message: string) {
    abortController?.abort();
    abortController = new AbortController();
    const frames = sdk.runs.sendMessageAndStream(conversationId, {
      message,
      signal: abortController.signal,
    });
    for await (const next of sdk.runs.observeUiState(frames)) {
      uiState.value = next;
    }
  }

  onScopeDispose(() => abortController?.abort());
  return { uiState, sendMessage };
}
```

### 5.4 `RunUiState` 核心字段

- `phase`: `IDLE` / `QUEUED_LOCAL` / `STARTING` / `THINKING` / `STREAMING` / `INTERRUPTED` / `COMPLETED` / `CANCELLED` / `FAILED`
- `messages`: 流式文本气泡（`messageId`、`role`、`text`、`isComplete`、`subagentRunId`）
- `reasoningMessages`: 推理模型思考流内容（未开启时可通过 `activeSteps.has("thinking")` 展示占位动画）
- `progressActivities`: 首字前、工具等待期与服务端原生工具实时进展 `PROGRESS` 心跳快照（原生工具阶段 `content.phase === "provider_native_tool"`，含 `toolType` / `toolPhase` / `callId` / `query` / `sourcesCount`）
- `providerNativeTools`: `ProviderNativeToolState[]`，自动归约 `provider_native_tool_progress` 与 `provider_native_tool_result`（忽略 `annotation` 进度事件；累加 `code_delta` / `arguments_delta`，按 `callId` 合并 `queries`、`sources` 与终态 `result`）
- `toolCalls`: 工具名称、流式参数 JSON、执行结果
- `subagents`: 多 Agent 并行分支状态
- `a2uiSurfaces` / `parsedA2uiSurfaces`: 经 `A2uiSurfaceEngine` 自动归约的 A2UI v1.0 / v0.9 界面模型
- `sharedState`: 经 RFC 6902 `STATE_DELTA` 更新的 `user:` 状态
- `interrupts` / `isAwaitingHumanApproval` / `isAwaitingBackgroundTool`

---

## 6. 页面刷新与标签页关闭恢复

```ts
async function recoverInFlightRuns(conversationId: string) {
  const pendingRuns = await sdk.runs.reconcilePending(conversationId);
  for (const run of pendingRuns) {
    const cp = webSdk.checkpointStore.getByRunId(run.id);
    const afterSeq = cp?.lastSeq ?? 0;
    const tailFrames = sdk.runs.followRunChain(run.id, afterSeq);
    for await (const state of sdk.runs.observeUiState(tailFrames)) {
      render(state);
    }
  }
}
```

---

## 7. 人机协同（HITL）审批中断与后台 LRO 任务区分

```ts
if (uiState.isAwaitingHumanApproval) {
  const interrupt = uiState.interrupts[0];
  if (interrupt && uiState.runId) {
    const frames = sdk.runs.resumeAndStream(uiState.runId, {
      confirmed: true,
      payload: { approved: true },
      interruptId: interrupt.id,
      toolCallId: interrupt.toolCallId,
    });
    for await (const state of sdk.runs.observeUiState(frames)) {
      render(state);
    }
  }
}
// 若 uiState.isAwaitingBackgroundTool === true，说明是视频生成等后台长任务，
// 服务端完成后会自动恢复子 Run，调用 sdk.runs.followRunChain 即可无缝跟进。
```

---

## 8. 媒体生成（图/视频）与终端用户积分

```ts
// 积分钱包与流水
const wallet = await sdk.users.getMyCredits();
const ledger = await sdk.users.getMyCreditLedger(20);

// 图片生成（直接绑定到 <img src={fullImageUrl} />）
const img = await sdk.media.generateImages({
  prompt: "赛博朋克风格的城市夜景",
  size: "1024x1024",
  conversation_id: conversationId,
});
const fullImageUrl = sdk.resolveMediaUrl(img.media_url);

// 异步视频生成（支持 HTTP 206 Range 边下边播，绑定 <video src={videoPlayUrl} />）
const vid = await sdk.media.generateVideo({
  prompt: "镜头缓缓推进",
  first_frame_artifact: img.filename,
  first_frame_version: img.version,
  duration: 5,
  resolution: "768P",
  conversation_id: conversationId,
});
const task = await sdk.media.getTask(vid.task_id, true);
const videoPlayUrl = task.media_url ? sdk.resolveMediaUrl(task.media_url) : null;
```

---

## 9. 双向 WebSocket 与 Live 实时语音（浏览器）

```ts
const voiceSession = webSdk.openLiveVoiceSession(conversationId, {
  preferBinaryAudio: true,
});

const unsubState = voiceSession.state.subscribe((state) => {
  // state.phase: IDLE / CONNECTING / LISTENING / TOOL_RUNNING / SPEAKING / STOPPED / ERROR
  // state.captions: 自动按 append/replace 与 is_final 合并后的字幕列表
  // 同时透传 lastTurnCompleteReason (adk_live_turn_complete)、lastUsage (adk_live_usage) 与 lastVideoFrame (adk_live_video)
}, true);
// 标准流式场景下，AguiEventReducer 会将 adk_tool_display_names 折叠进 toolDisplayNames 与 ToolCallState.displayName

const unsubIn = voiceSession.inputAudioLevel.subscribe((lvl) => updateMicWave(lvl));
const unsubOut = voiceSession.outputAudioLevel.subscribe((lvl) => updateSpeakerWave(lvl));

// 需在用户手势事件内调用，以满足浏览器 AudioContext 自动播放策略
await voiceSession.start();

// 控制操作
voiceSession.toggleMute();
voiceSession.bargeIn();
voiceSession.sendText("帮我总结一下");
await voiceSession.resume(); // 自动携带最新 resumptionHandle

// 挂断释放麦克风与 WebSocket
voiceSession.close();
unsubState();
unsubIn();
unsubOut();
```

---

## 10. Ambient 定时任务、工具凭据、知识库检索与 Webhook 验签

```ts
// 1. 定时任务 & 入站事件触发
const routine = await sdk.routines.create({
  agent_id: agentId,
  name: "Daily Digest",
  prompt: "Summarize today's highlights",
  cron_expression: "0 21 * * *",
  timezone: "Asia/Shanghai",
});
await sdk.routines.triggerNow(routine.id);
await sdk.apps.triggerAgent(agentId, { event_type: "expense.submitted", event_id: "exp-1" }, "exp-1");

// 2. 终端用户工具凭据（仅返回元数据，绝不回显明文 Token）
await sdk.userCredentials.upsert("gdrive-auth", {
  auth_type: "oauth2",
  access_token: accessToken,
  refresh_token: refreshToken,
});
const creds = await sdk.userCredentials.list();

// 3. 知识库增强检索与切片分页
const hits = await sdk.knowledge.search(kbId, "退款政策", { topK: 5, fusionMode: "rrf" });
const multi = await sdk.knowledge.searchMulti({ kb_ids: ["*"], query: "SLA", synthesize_answer: true });
const chunks = await sdk.knowledge.listDocumentChunks(kbId, docId, { limit: 50, offset: 0 });

// 4. 宿主业务后端 Webhook HMAC-SHA256 验签（Web Crypto，兼容 Node 20+ / Edge / Deno）
import { verifyWebhookSignature } from "@saas-agent/sdk";
const valid = await verifyWebhookSignature({
  secret: process.env.WEBHOOK_SECRET!,
  signatureHeader: req.headers.get("x-signature") ?? "",
  timestampHeader: req.headers.get("x-timestamp") ?? "",
  rawBody: await req.text(),
  toleranceSeconds: 300,
});
```

---

## 11. 错误分诊与上线前检查清单

| `error.kind` | HTTP | 服务端含义 | 端侧推荐动作 |
| --- | --- | --- | --- |
| `UNAUTHENTICATED` | 401 | JWT 失效且 Refresh 失败 | 清空会话并引导重新登录 / 向业务后端换票 |
| `PAYMENT_REQUIRED` | 402 | `USER_CREDITS_INSUFFICIENT`（终端用户积分不足）或应用/开发者计费拦截（`APP_WALLET_EXHAUSTED` / `DEVELOPER_WALLET_EXHAUSTED` / `APP_BUDGET_EXCEEDED` / `TRIAL_MODEL_RESTRICTED` / `TRIAL_MEDIA_RESTRICTED`，亦覆盖平台托管 E2B 沙箱余额校验） | 先区分 `err.isUserCreditsInsufficient`（引导 C 端用户获取积分）与 `err.isAppBillingError`（服务侧配置 BYOK（含 E2B）/ 充值 / 调整预算，**不要**误导终端用户看广告或充值） |
| `PERMISSION_DENIED` | 403 | App 已停用、用户被禁用、模型受限，或 `PLAN_FEATURE_DISABLED`（当前套餐显式禁用了该能力） | 先判断 `err.isPlanFeatureDisabled`（提示升级套餐），其余权限受限不重试 |
| `QUOTA_EXCEEDED` | 429 | 触发 RPM / TPM / 最大并发 Run 限流，或套餐级月 Run / 沙箱分钟 / 应用数配额上限 | 提示稍后重试并退避，或提示升级套餐 |

> 控制面开发者钱包与支付订单方法：`getPlatformAuthConfig()`、`registerPlatformUser({ ..., turnstile_token })`、`createApp({ ..., monthly_budget_micros, initial_balance_micros, enforce_balance })`、`updateWallet()`、`listWalletLedger()`、`getDeveloperWallet()`、`listDeveloperWalletLedger()`、`topupDeveloperWallet()`、`updateDeveloperWallet()`、`listBillingPlans()`、`updateGlobalPlan()`、`getSubscription()`、`subscribePlan()`、`getDeveloperSubscription()`、`subscribeDeveloperPlan()`、`getDeveloperUsageQuotas()`、`getPaymentProviders()`、`createPaymentOrder()`、`listPaymentOrders()`、`getPaymentOrder(orderNo, sync)`。
| `CONFLICT` | 409 | 同一 `Idempotency-Key` 传了不同请求体或状态冲突 | 重新生成 `Idempotency-Key` 或刷新状态 |
| `DOMAIN_ERROR` | 400 | 参数或文件大小超出 `SAAS_AGENT_MAX_UPLOAD_BYTES` | 提示具体 `error.message` |

### 上线前检查清单

- [ ] 确认前端构建产物中**不含**任何 `sk-app-*` 或 `X-Platform-Admin-Key`。
- [ ] 确认服务端已配置正确的 CORS 允许来源（含 `Authorization`、`Idempotency-Key`、`Last-Event-ID`、`Content-Type`）。
- [ ] 启用浏览器麦克风 Live 语音时，站点必须部署在 **HTTPS**（或本地 `localhost`），并在用户点击手势回调中调用 `voiceSession.start()`。
- [ ] 在聊天页初始化时接入 `sdk.runs.reconcilePending(conversationId)` 恢复未完成的 Run。
- [ ] 组件卸载或退出登录时调用 `voiceSession.close()` / `webSdk.close()` 释放监听与音频设备。
