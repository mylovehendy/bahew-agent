<p align="center">
  <strong>Bahew Agent</strong> — 面向多端 AI 应用的生产级 Agent 后端底座
</p>

<p align="center">
  基于 <strong>Google ADK (<code>adk-python</code>)</strong>、<strong>AG-UI 1.0</strong> 与 <strong>A2UI</strong> 构建，仅需 <strong>PostgreSQL (<code>pgvector</code>) + Redis</strong>。<br>
  支持 <strong>BYOK 自带 OpenAI / DeepSeek / Gemini Key</strong> 0 门槛完整测通，开箱提供多应用隔离、弱网断点续传、长期记忆、安全沙箱、实时语音、积分计费与四端官方 SDK。
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-Source%20Available-525252?style=flat-square&amp;labelColor=303030" alt="Server license: Source Available; see LICENSE for terms"></a>
  <a href="sdk/python/LICENSE"><img src="https://img.shields.io/badge/Client%20SDKs-Apache--2.0-2E7D32?style=flat-square&amp;labelColor=303030" alt="Client SDKs license: Apache-2.0"></a>
  <a href="https://agent.bahew.com/"><img src="https://img.shields.io/badge/Live%20Demo-agent.bahew.com-0E7490?style=flat-square&amp;labelColor=303030" alt="Live Demo"></a>
  <a href="https://docs.bahew.com/zh"><img src="https://img.shields.io/badge/Docs-docs.bahew.com-1F6FEB?style=flat-square&amp;labelColor=303030" alt="Documentation"></a>
  <a href="https://docs.bahew.com/llms.txt"><img src="https://img.shields.io/badge/AI-llms.txt-7C3AED?style=flat-square&amp;labelColor=303030" alt="llms.txt for AI coding agents"></a>
  <img src="https://img.shields.io/badge/BYOK-OpenAI%20%7C%20DeepSeek%20%7C%20Gemini-D97706?style=flat-square&amp;labelColor=303030" alt="BYOK: OpenAI, DeepSeek, Gemini">
  <img src="https://img.shields.io/badge/Stack-PostgreSQL%20%2B%20Redis-525252?style=flat-square&amp;labelColor=303030" alt="PostgreSQL and Redis">
  <img src="https://img.shields.io/badge/Protocol-AG--UI%201.0%20%7C%20A2UI%20%7C%20A2A-525252?style=flat-square&amp;labelColor=303030" alt="AG-UI, A2UI, and A2A">
</p>

<p align="center">
  <a href="README.en.md">English</a> ·
  <a href="https://agent.bahew.com/">在线演示</a> ·
  <a href="#一定位与业务边界">业务边界</a> ·
  <a href="#二用-ai-编程工具一键接入llmstxt">AI 一键接入</a> ·
  <a href="#三核心能力">核心能力</a> ·
  <a href="#四架构与界面预览">界面与架构</a> ·
  <a href="#五四端官方客户端-sdkapache-20">四端 SDK</a> ·
  <a href="#六5-分钟-docker-快速开始">快速开始</a> ·
  <a href="#八目录结构与文档导航">目录结构</a> ·
  <a href="https://docs.bahew.com/zh">在线文档</a> ·
  <a href="CHANGELOG.md">更新日志</a> ·
  <a href="docs/licensing.md">许可说明</a>
</p>

> **许可速览**：服务端与管理后台采用 **Source Available**（源码可用，个人学习与本组织内部自托管免费，对外服务/白标/收费代部署需书面授权）；四端官方客户端 SDK 独立采用 **Apache-2.0** 开源协议，可自由集成至商业与闭源客户端。详见 [docs/licensing.md](docs/licensing.md)。

---

## 一、定位与业务边界

**Bahew Agent** 是专注于 AI Agent 运行时与编排的后端基础设施，**不是**你产品自有业务后端的替代品。Web / Android / iOS / 桌面端产品应保留自己的业务后端来处理账号体系与核心业务接口，并将 Agent 对话、流式事件、记忆、工具与媒体生成等能力交给 Bahew Agent。

| 业务域 | 归属方 | 协作方式 |
| --- | --- | --- |
| 终端用户注册、登录、短信/邮箱验证码、OAuth、微信/Apple 登录与资料管理 | **自有业务后端** | 登录后由业务后端通过 `POST /v1/apps/users/exchange-token` 用稳定的 `external_sub` 换取短期 Bahew 运行时 JWT（或启用外部 OIDC 验签）。 |
| 核心业务接口（订单、日记、课程、动态流、权限、CMS 等） | **自有业务后端** | Agent 需要读写业务数据时，将接口注册为 OpenAPI Tool 或 MCP Server。 |
| 商业收银与支付（微信支付、支付宝、Apple/Google 内购、Stripe） | **自有业务后端** | 验单成功后，由业务后端调用 `POST /v1/apps/users/{user_id}/credits/grant`（带 `Idempotency-Key`）发放终端用户媒体积分。 |
| Agent 编排、`Conversation`、`ADK Session`、解耦 `Run`、AG-UI 1.0 SSE/WS 流式与 HITL 暂停/恢复 | **Bahew Agent** | 客户端携带短期终端用户 JWT（`Bearer <user_jwt>`）直连或经自有后端代理调用。 |
| 长期记忆、知识库 / RAG、会话文件与 Artifact、沙箱、Cron 定时任务 Routine | **Bahew Agent** | 按 `(app_id, user_id)` 隔离，并由 PostgreSQL `FORCE ROW LEVEL SECURITY` 强校验。 |
| Live BIDI 实时语音、A2UI 动态卡片、多模态图片/视频生成 | **Bahew Agent** | 通过 `/v1/ws/conversations/{id}/live`、AG-UI 事件与 `/v1/media/*` 对外提供。 |

> **重要提示**：`/v1/platform/auth/register` 与 `/v1/platform/auth/login` 仅用于平台开发者登录控制台（`/admin/`）管理 App，**切勿**给产品的终端用户使用；`sk-app-*` App API Key 严禁写入前端、移动端或桌面客户端代码包。完整双端拓扑与接入模式详见 [架构与业务边界](https://docs.bahew.com/zh/concepts/architecture-boundary)。

---

## 二、用 AI 编程工具一键接入（`llms.txt`）

将下方提示词直接复制发送给 Claude Code、Cursor、Codex、Windsurf、Antigravity 等 AI 编程工具，工具会自动读取 [`https://docs.bahew.com/llms.txt`](https://docs.bahew.com/llms.txt) 并完成从账号/App 预检、Agent 编排到端到端接入（切勿将真实密钥或密码提交到 Git 或写入客户端代码）：

```text
请先阅读 https://docs.bahew.com/llms.txt，并按需抓取相关文档（重点阅读 Architecture & business boundary、Agents & orchestration、Authentication、SDK overview & integration flow、Runs & streaming 以及与当前项目技术栈对应的 SDK 指南），帮我在当前项目中完成 Bahew Agent（https://agent.bahew.com）从账号/App 初始化、Agent 设计编排到前后端串接的一键接入。

第零阶段 — 环境与凭据预检（在调用任何需鉴权接口之前先执行）：
0. 先检查当前仓库的后端 .env（以及系统环境变量）中是否已配置 BAHEW_APP_API_KEY（可选 BAHEW_BASE_URL，默认 https://agent.bahew.com），且确认 .env 已被 .gitignore 忽略。未检测到有效凭据前，不要直接调用 /v1/models、/v1/agents/catalog 等需鉴权接口触发 401。
   - 若已存在 BAHEW_APP_API_KEY：先调用 GET https://agent.bahew.com/v1/apps/me 验证可用性，通过后直接进入第一阶段。
   - 若缺失：先调用公开接口 GET https://agent.bahew.com/v1/platform/auth/config 检查 turnstile_enabled，再暂停让我选择：
     * 方式 A（推荐 · 控制台）：引导我前往 https://agent.bahew.com/admin/ 注册/登录开发者账号、创建 App，将一次性返回的 sk-app-* 写入自有后端 .env 的 BAHEW_APP_API_KEY 后回复继续。
     * 方式 B（AI 自动通过 API 初始化）：我提供开发者邮箱与密码（或若未注册且 turnstile_enabled == false，另提供显示名），自动调用 POST /v1/platform/auth/{login|register} → POST /v1/apps（若复用已有 App 则用 POST /v1/apps/api-keys 签发 Key），写入后端 .env 的 BAHEW_APP_API_KEY，提醒我清理临时密码后自动继续（若 turnstile_enabled == true 且未注册，先提示我在浏览器完成人机验证）。

第一阶段 — Agent 架构设计、提示词/工具/功能配置、多 Agent 编排与一键同步：
1. 读取当前仓库的业务领域、核心用户流程与已有后端接口/文档，先使用自有后端 .env 中的 BAHEW_APP_API_KEY 调用实时发现接口（严禁将真实 sk-app-* 粘贴进对话框或客户端代码）：
   - GET https://agent.bahew.com/v1/models
   - GET https://agent.bahew.com/v1/agents/catalog
   - GET https://agent.bahew.com/v1/agents/presets
   - GET https://agent.bahew.com/v1/tools/skills/builtin
   - GET https://agent.bahew.com/v1/apps/me/blueprint
2. 基于业务需求和实时目录，明确设计方案：
   - 需要创建几个 Agent（单 Agent 通用助手，还是协调器 + 专职 sub_agents / graph_workflow / 多个可独立调用的 published Agents）。
   - 每个 Agent 的 slug、职责、system_instruction 提示词、模型/temperature 与编排模式（single_agent / sub_agents_tree / workflow_pipeline / registered_agent_delegation / dynamic_subagents）。
   - 需要启用的内置工具（enabled_tools）、需注册的自有业务 OpenAPI/MCP/Skill 工具（通过 config.registered_tool_slugs 挂载，严禁写成 registered_tool_ids）、知识库与种子文档、长期记忆、A2UI/Live 语音、上下文压缩、护栏插件与回调、HITL 确认以及可选 Cron Routine。
3. 在仓库生成可版本控制的声明式蓝图文件（如 bahew.blueprint.json）与幂等同步脚本，调用 POST https://agent.bahew.com/v1/apps/me/blueprint/apply：先传 dry_run: true 校验通过（检查 warnings），再正式执行 apply 并自动发布，将返回的 agent_ids_by_slug 写入配置/文档。

第二阶段 — 业务后端换票、官方 SDK 安装与客户端交互串接：
4. 严格遵守业务边界：保留当前项目自有后端的注册登录、核心业务接口与支付流程；不要让终端用户调用 /v1/platform/auth/*；严禁在前端/客户端代码包中暴露 sk-app-* 或 X-Platform-Admin-Key。
5. 在自有后端新增受登录态保护的换票接口，使用 BAHEW_APP_API_KEY 调用 POST https://agent.bahew.com/v1/apps/users/exchange-token，传入稳定的用户标识 external_sub，并返回 access_token、refresh_token 与 expires_in。
6. 从自托管地址 https://agent.bahew.com/downloads/sdk/ 安装与当前项目匹配的官方 SDK（不要猜测公共 npm/PyPI/Maven 包名）。
7. 搭好完整的 Agent 对话与流式交互流程（若创建了多个面向用户的 Agent，接入路由/切换）：
   - 支持列出、创建与加载 Conversation（底层 ADK Session 轮换时保持 conversation_id 不变）。
   - 发送消息时使用 Idempotency-Key 幂等创建 Run。
   - 通过 AguiEventReducer 消费 AG-UI 1.0 SSE/WebSocket 事件（文本增量、思考步骤、工具调用与状态变化）。
   - 启用单飞自动刷新 Token、after_seq 断线重连以及刷新/重启后的检查点恢复。
   - 支持取消 Run 与 HITL 人工审批暂停/恢复。
   - 正确区分 HTTP 402 错误码：USER_CREDITS_INSUFFICIENT 才提示终端用户充值/获取积分；DEVELOPER_WALLET_EXHAUSTED、APP_WALLET_EXHAUSTED、APP_BUDGET_EXCEEDED、TRIAL_MODEL_RESTRICTED、TRIAL_MEDIA_RESTRICTED 属于服务侧错误，不要误导终端用户付费。
8. 在 .env.example 中添加安全占位符（BAHEW_BASE_URL=https://agent.bahew.com、BAHEW_APP_API_KEY=、BAHEW_AGENT_ID=），不要硬编码任何真实密钥。
9. 补充涵盖换票、流式事件归约、402 错误处理以及蓝图校验的测试，运行项目测试和类型检查，最后汇报 Agent 编排清单、改动文件与仍需我手动完成的环境变量/后台配置。
```

更多按端提示词（Web/TypeScript、Android、iOS/Swift、Python 后端）与增量扩展提示词（OpenAPI Tool / MCP、Live BIDI 语音、A2UI、媒体积分、RAG）见：[用 AI 编程工具一键接入](https://docs.bahew.com/zh/build-with-ai) · 全量单文件版：[`llms-full.txt`](https://docs.bahew.com/llms-full.txt)。

---

## 三、核心能力

### 自带模型 Key（BYOK）：0 门槛完整测通

如果你手里已经有 **OpenAI / DeepSeek / Gemini / Anthropic** 或任意 **OpenAI 兼容中转站 Key**，直接填入即可免充值完整跑通全部 Agent 能力——不用先买平台套餐或绑定支付方式：

- **免扣平台钱包**：运行走 App 自有 BYOK 凭据时（LLM Run、Live 语音及私有媒体网关），**不扣平台钱包余额（$0）**，同时跳过余额拦截、试用模型/媒体限制与单应用月预算上限（仅保留 RPM / TPM / 并发限流）。
- **加密隔离与热探测**：在控制台 `/admin/credentials`（或 `POST /v1/credentials`）与 `/admin/app-media` 按 App 独立配置，使用 **Fernet（AES + HMAC）** 加密落库，支持自定义 `api_base`、`allowed_models`、`FallbackModel` 容灾链与一键 `/probe` 连通性探测。
- **即刻开测**：登录在线体验环境 [`https://agent.bahew.com/admin/`](https://agent.bahew.com/admin/)，填入自己的 Key 即可完成端到端联调；也可随时切换到平台托管钱包。

---

1. **七大核心实体严格分离与数据库级隔离**：
   - 严格拆分 `App` → `User` → `Agent` → `Conversation` → `ADK Session` → `Run` → `Event`；`Conversation` 与底层 `ADK Session` 解耦，支持不改变 `conversation_id` 的会话轮换（`POST /v1/conversations/{id}/rotate-session`）。
   - 通过 `adk_session_bindings` 归属权校验、复合命名空间隔离（`app_{app_id.hex}_a_{agent_id.hex}` / `app_{app_id.hex}_u_{user_id.hex}`）与 `GuardedSessionServiceProxy` 保护 ADK 原生表。
   - 核心业务表启用 PostgreSQL `FORCE ROW LEVEL SECURITY`；本地与生产统一强制 PostgreSQL（`pgvector`）+ Redis，彻底禁用 SQLite。
2. **官方 AG-UI 1.0、A2UI 与 A2A 协议**：
   - 100% 输出 `ag_ui.core` 标准事件结构；`AGUIEventSanitizer` 默认将未开放推理能力的模型思考收敛为 `thinking` 步骤，显式开启 `capabilities.reasoning.supported=True` 时按规范透传 `REASONING_*` 事件。
   - 内置 A2UI 跨端动态界面 Catalog、Schema 校验、去重与伴随文本剥离，并暴露 A2A Agent Card 与 JSON-RPC 2.0 端点。
3. **解耦 Run、人机协同（HITL）与崩溃自愈**：
   - `Run` 独立于 SSE/WebSocket 连接，拥有完整状态机（`queued` → `running` → `paused` / `cancelling` → `completed` / `failed` / `cancelled`）、单调递增 `seq`（PostgreSQL 持久化 + Redis Streams 实时分发）与检查点。
   - 支持毫秒级取消（`/cancel`）、HITL 工具审批恢复（`/resume`），以及 `WorkerRecoveryManager` 自动扫描租约过期孤儿任务并恢复或收敛终态。
4. **长期记忆、混合 RAG、工具生态、沙箱与自动化**：
   - 独立 `PostgresMemoryService` 实现 ADK `BaseMemoryService`，支持向量 + 词法混合检索、SHA-256 去重、防投毒扫描与 Dream Review 跨会话用户画像。
   - 支持内置工具、远程 MCP Server、Skills、OpenAPI 工具（带 SSRF 防护），托管沙箱（默认 E2B，可扩展多后端）以及 Cron `Routine` / Ambient 事件触发。
5. **实时语音、多模态媒体生成与商业化计费**：
   - 支持 WebSocket Live BIDI 二进制 PCM 双向语音流与多网关生图/生视频长任务编排。
   - 内置开发者共享主钱包、试用金风控策略、BYOK 自带密钥免检免扣、单应用月预算上限、终端用户积分钱包与 Stripe Webhook 验签入账。
6. **内置 Refine 管理后台与零 SSH 网关直配**：
   - `/admin/` 托管完整管理后台，覆盖应用、Agent 编排、工具与凭据、知识库、会话与记忆、沙箱、Run 监控回放、计费分析，以及 `/admin/platform-gateways` 平台内置网关动态加密配置与热重载。

---

## 四、架构与界面预览

```mermaid
flowchart LR
  C["Web / Android / iOS / Python Clients<br/>(Apache-2.0 SDKs)"] -->|"Login / Business APIs / Pay"| B["Your Business Backend<br/>(Holds sk-app-*)"]
  C -->|"Bearer &lt;user_jwt&gt;<br/>REST · SSE · WS · Live"| G["Bahew Agent Gateway<br/>FastAPI · AG-UI · A2UI · A2A"]
  B <-->|"exchange-token / credits /<br/>OpenAPI · MCP · Webhooks"| G
  G --> R["Google ADK Runtime<br/>Worker · Memory · RAG · Media"]
  R --> S["Managed Sandbox<br/>(E2B / Pluggable)"]
  R --> PG[("PostgreSQL 17<br/>pgvector + FORCE RLS")]
  G --> RD[("Redis 7<br/>Streams · Locks · Quotas")]
  R --> RD
```

在线体验：[`https://agent.bahew.com/`](https://agent.bahew.com/)

| 平台总览（`/admin/`） | Agent 编排（`/admin/agents`） |
| --- | --- |
| ![Platform Dashboard](src/saas_agent/static/landing/assets/admin-dashboard.webp) | ![Agent Builder](src/saas_agent/static/landing/assets/admin-agents.webp) |

| Run 监控与 AG-UI 回放（`/admin/runs`） | 平台网关直配（`/admin/platform-gateways`） |
| --- | --- |
| ![Runs Monitor](src/saas_agent/static/landing/assets/admin-runs.webp) | ![Platform Gateways](src/saas_agent/static/landing/assets/admin-gateways.webp) |

| 积分钱包与计费（`/admin/billing`） |
| --- |
| ![Billing and Credits](src/saas_agent/static/landing/assets/admin-billing.webp) |

---

## 五、四端官方客户端 SDK（Apache-2.0）

四端 SDK 全部独立适用 **Apache License, Version 2.0**，自托管于 `https://agent.bahew.com/downloads/sdk/`（提供无版本号稳定 `latest` 入口，不依赖公共 npm / PyPI / Maven Central），版本清单与校验值见 [manifest.json](https://agent.bahew.com/downloads/sdk/manifest.json)。

| 平台 | 目录 | 安装 / 下载入口（始终指向最新版） | 接入文档 | 许可 |
| --- | --- | --- | --- | --- |
| Python 3.11+ | [`sdk/python/`](sdk/python/) | PEP 503 索引 `https://agent.bahew.com/downloads/sdk/python/simple/` 或 [tar.gz](https://agent.bahew.com/downloads/sdk/python/saas-agent-python-sdk-latest.tar.gz) | [INTEGRATION.md](sdk/python/INTEGRATION.md) | [Apache-2.0](sdk/python/LICENSE) |
| TypeScript / Web / Node 20+ | [`sdk/typescript/`](sdk/typescript/) | `npm install https://agent.bahew.com/downloads/sdk/typescript/saas-agent-sdk-latest.tgz` | [INTEGRATION.md](sdk/typescript/INTEGRATION.md) | [Apache-2.0](sdk/typescript/LICENSE) |
| Android（Kotlin） | [`sdk/android/`](sdk/android/) | Maven 仓库 `https://agent.bahew.com/downloads/sdk/android/maven`（`latest.release`）或 [离线 ZIP](https://agent.bahew.com/downloads/sdk/android/saas-agent-android-sdk-latest.zip) | [INTEGRATION.md](sdk/android/INTEGRATION.md) | [Apache-2.0](sdk/android/LICENSE) |
| Swift（iOS 15+ / macOS 12+） | [`sdk/swift/`](sdk/swift/) | [Swift Package ZIP](https://agent.bahew.com/downloads/sdk/swift/saas-agent-swift-sdk-latest.zip) | [INTEGRATION.md](sdk/swift/INTEGRATION.md) | [Apache-2.0](sdk/swift/LICENSE) |

四端 SDK 均完整对等支持单飞令牌刷新、AG-UI 1.0 事件归约、解耦 Run 断点续传、A2UI 1.0/v0.9、WebSocket 一次性 Ticket 与 Live BIDI 二进制音频流。详细端到端接入指南见 [SDK 总览](https://docs.bahew.com/zh/guides/sdks)。

---

## 六、5 分钟 Docker 快速开始

```bash
# 1. 复制环境变量模板
cp .env.example .env

# 2. 生成两组 >=32 位随机密钥
openssl rand -hex 32
openssl rand -hex 32

# 3. 编辑 .env，填入以下必填项（生产模式要求密钥 >=32 位、超管密码 >=12 位）：
#    SAAS_AGENT_JWT_SECRET_KEY=<随机密钥1>
#    SAAS_AGENT_MASTER_ENCRYPTION_KEY=<随机密钥2>
#    SAAS_AGENT_PLATFORM_SUPERADMIN_EMAIL=admin@example.com
#    SAAS_AGENT_PLATFORM_SUPERADMIN_PASSWORD=<至少12位的强密码>

# 4. 启动 PostgreSQL (pgvector) + Redis + 数据库迁移 + Bahew Agent Server
docker compose up -d --build

# 5. 核验健康检查并打开管理后台 /admin/
curl http://127.0.0.1:8080/readyz
```

> 说明：`docker-compose.yml` 默认将容器内数据库和 Redis 连接指向内置的 `postgres:5432` 与 `redis:6379`（无需手动修改 `.env.example` 中用于宿主机本地开发的 `127.0.0.1:5435` / `6382` 地址）；如需连接外部托管实例，可通过 `DOCKER_DATABASE_URL`、`DOCKER_REDIS_URL` 覆盖。

启动后访问：
- 官网首页：`http://127.0.0.1:8080/`
- 管理后台：`http://127.0.0.1:8080/admin/`（使用上方配置的超管邮箱与密码登录）
- BYOK 模型密钥：`http://127.0.0.1:8080/admin/credentials`（填入自有 OpenAI / DeepSeek / Gemini Key，免充值 0 门槛完整测通）
- 平台网关直配（LLM / Embedding / 媒体 / 语音 / E2B 沙箱）：`http://127.0.0.1:8080/admin/platform-gateways`

可选初始化示例租户（`acme-demo`）：

```powershell
python scripts/provision_demo.py --dry-run
python scripts/provision_demo.py --base-url http://127.0.0.1:8080 --admin-key <platform-admin-key>
```

---

## 七、开发、测试与部署命令

### 1. 运行自动化测试（连接真实 PostgreSQL 与 Redis）

```powershell
python -m pytest tests/mvp tests/phase2 tests/phase3 -v
```

### 2. 启动后端服务与本地开发栈

```powershell
# 直接启动 FastAPI 服务
$env:PYTHONPATH="src"
uvicorn saas_agent.main:app --host 0.0.0.0 --port 8080

# Docker Compose 生产模式（独立 migrate Job + 非 root 精简镜像）
docker compose up -d --build

# Docker Compose 本地开发模式（端口映射、热重载与测试库 saasagent_test）
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build
```

### 3. 启动 / 构建 Refine 管理后台（`admin/`）

```powershell
cd admin
npm install
# 开发模式（Vite 代理 /v1 到 http://127.0.0.1:8080）
npm run dev
# 生产构建（输出到 admin/dist，FastAPI 自动在 /admin/ 托管）
npm run build
```

### 4. SSH 一键增量部署

```powershell
# 预览本地与远端文件差异及 .env 缺失键提示（不构建、不改动远端）
python scripts/deploy.py --host <your-ssh-host> --remote-dir <remote-path> --dry-run

# 构建管理后台、增量同步代码与产物、校验导入、执行迁移、重启 systemd 服务并核验健康检查
python scripts/deploy.py --host <your-ssh-host> --remote-dir <remote-path>

# 常用可选参数：--skip-admin-build / --skip-migrate / --sync-deps / --skip-deps
# 也可通过环境变量 SAAS_AGENT_DEPLOY_HOST / SAAS_AGENT_DEPLOY_REMOTE_DIR 提供
```

该脚本不会修改远端 `.env`，仅使用 Python 标准库与系统 `ssh`/`scp`。

### 5. 四端 SDK 自托管打包与上传

```powershell
# 测试、打包并上传全部四端 SDK 至 SSH 服务器自托管目录（https://agent.bahew.com/downloads/sdk/）
python scripts/publish_sdks.py

# 仅打包预览（不上传）或按子集发布
python scripts/publish_sdks.py --dry-run
python scripts/publish_sdks.py --sdks typescript,python

# 常用可选参数：--host / --remote-sdk-dir / --base-url / --skip-tests / --swift-version
```

脚本会同时保留历史版本文件，并刷新稳定无版本号入口（`latest` 产物、Python PEP 503 `simple/` 索引、Android Hosted Maven 元数据、`latest.json`、`SHA256SUMS.txt` 与顶层 `manifest.json`），常规更新无需反复修改文档站中的版本号链接。

---

## 八、目录结构与文档导航

```text
src/saas_agent/
├── config.py                     # 全局配置（强制 PostgreSQL + Redis）
├── main.py                       # FastAPI 应用工厂与生命周期管理
├── infra/
│   ├── database.py               # SQLAlchemy 2.0 AsyncEngine & RLS 上下文
│   ├── email.py                  # 平台邮件发送器 (noop / smtp / webhook)
│   ├── observability.py          # 纯 ASGI 可观测性中间件、X-Request-Id 与 JSON 结构化日志
│   ├── platform_gateway_config.py # 平台内置网关动态配置（PostgreSQL 加密存储、热重载与 Redis 广播）
│   ├── redis_client.py           # Redis Streams、Pub/Sub 控制信道与分布式租约锁
│   └── retention.py              # PostgreSQL 过期运维数据分批清理引擎 (DataRetentionService)
├── billing/
│   ├── alipay_client.py          # 纯异步支付宝 OpenAPI (RSA2) 客户端（网页支付/扫码/查单/验签）
│   ├── wechat_pay_client.py      # 纯异步微信支付 v3 (Native 扫码) 客户端（RSA-SHA256 验签与 AES-256-GCM 解密）
│   ├── payment_order_service.py  # 统一支付订单创建、异步回调验签、幂等入账与状态同步
│   ├── plan_guard.py             # 账号级订阅解析、功能门禁、月度 Run/App 配额与 E2B 沙箱计费结算
│   ├── wallet_service.py         # 开发者共享主钱包 / 独立 App 钱包解析、试用金有效期与月预算核算
│   └── registration_guard.py     # 注册防刷与邮箱/域名校验 (Turnstile / 一次性邮箱拦截)
├── domain/
│   ├── models.py                 # 7 大核心实体与业务扩展表 ORM 定义
│   ├── repositories.py           # 强制 app_id 过滤的数据仓储层
│   ├── crypto.py                 # 应用 BYOK 密钥 Fernet (AES+HMAC) 加解密
│   └── exceptions.py             # 领域异常定义
├── agent_runtime/
│   ├── session_adapter.py        # AppScopedSessionAdapter & GuardedSessionServiceProxy
│   ├── artifact_service.py       # PostgresArtifactService (原生 ADK BaseArtifactService)
│   ├── credential_service.py     # PostgresCredentialService (原生 ADK BaseCredentialService + Fernet)
│   ├── agent_spec.py             # AgentNodeSpec 统一配置模型与递归树校验
│   ├── catalog.py                # 单一事实来源的 Agent 能力目录 (模板/工具/插件/回调/编排/Schema)
│   ├── a2ui_service.py           # A2UI (Agent-to-UI) 跨端通用 Catalog、Schema 校验与协议适配
│   ├── a2ui_staging.py           # A2UI Staged Widgets 注册表、单点去重 Flush 与伴随文本契约
│   ├── delegation.py             # 动态多 Agent 委派调度内核 (DelegationCoordinator, spawn_subagent, 后台子代理 Fleet, call_registered_agent)
│   ├── runner_adapter.py         # ADKRunnerAdapter 兼容门面（聚合 runner/ 子包并保留全部历史导出）
│   ├── runner/                   # ADKRunnerAdapter 职责拆分内部子模块
│   │   ├── __init__.py           # 包说明与 resolve_adk_model_compat 兼容调度
│   │   ├── tree_utils.py         # LangGraph 注册表、浅拷贝、工具去重与 AGUIToolset 绑定
│   │   ├── blueprint_cache.py    # 蓝图 LRU 缓存、池化 MCP 租约与 Redis 失效监听
│   │   ├── node_builder.py       # 单节点指令、工具、Skills、KB、RemoteA2aAgent 与 ManagedAgent 工具
│   │   ├── tree_builder.py       # build_adk_agent_tree 与 ADK 2.0 模板树装配
│   │   ├── app_assembly.py       # ADK App、Runner、RunConfig、压缩、上下文缓存、插件与 MCP Server
│   │   ├── event_helpers.py      # 空白气泡过滤、Interrupt 构建、补充事件提取与状态白名单过滤
│   │   ├── a2ui_bridge.py        # A2UI 运行期准备、resume 快照收集与流式标签/去重桥接
│   │   ├── stream_executor.py    # 单轨直连 Runner.run_async 流式执行器与 run_agui_stream
│   │   ├── recovery.py           # HITL/凭证恢复门禁、invocation_id 恢复与 rewind
│   │   └── live_runner.py        # Live BIDI 架构探测、校验与 run_live_stream
│   ├── graph_workflow.py         # ADK 2.0 声明式图工作流构造器 (Workflow / Edge / JoinNode / RequestInput / RetryConfig)
│   ├── callbacks.py              # ADK Agent/Model/Tool 生命周期回调注册表与策略工厂
│   ├── guardrails.py             # RuntimeGuardrailsPlugin (无进展/重复失败/优雅收口) 与 ToolOutputPruningPlugin
│   ├── prompt_reminders.py       # VolatileReminderPlugin (Prefix-Cache 友好尾部 <system-reminder>)
│   ├── safety_judge.py           # LlmAsAJudgePlugin (云无关全局安全审核与防会话投毒)
│   ├── presets.py                # 内置多 Agent 蓝图预设 (Deep Research with citations)
│   ├── oauth_negotiation.py      # OAuth 2.0 三阶段凭据协商与服务端 Token 刷新 (对接 BaseCredentialService)
│   ├── a2a_server.py             # A2A AgentCardBuilder 与 JSON-RPC 2.0 Server (message/send, message/stream, tasks/*)
│   ├── eval_optimizer.py         # ADK LocalEvalService 多指标评估与 GridSearch / Prompt 优化器
│   ├── model_router.py           # Gemini / LiteLLM / ResilientGatewayLlm / FallbackModel / CascadeLive 多模型路由与 DeterministicMockLlm
│   ├── llm_gateway_health.py     # LLM 多网关容灾健康跟踪、Redis 短时熔断冷却与错误分类
│   ├── realtime_llm_adapter.py   # OpenAI Realtime & Qwen Omni Realtime (DashScope) ADK BaseLlm 适配器
│   ├── openai_responses_adapter.py # OpenAI Responses API 适配（Provider 原生工具、引用、流式）
│   ├── provider_tools.py         # Provider 原生工具统一抽象 ProviderNativeTool 与转换注册表
│   ├── builtin_tools.py          # 内置工具集 (request_input, get_user_choice, exit_loop, grounding, HITL, Auth, Bash)
│   ├── plugins.py                # 原生 ADK BasePlugin 注册表与平台插件 (App.plugins)
│   └── mcp_skills.py             # 原生 ADK McpToolset / SkillToolset / OpenAPIToolset / EnvironmentToolset / ToolboxToolset
├── event_engine/
│   ├── sanitizer.py              # AGUIEventSanitizer (官方协议校验与隐藏思考过滤)
│   ├── invariants.py             # RunStreamInvariantMonitor (流式运行期不变量探针与 Prometheus 告警)
│   ├── event_store.py            # EventEngine (单调序号 seq、PG 持久化、Redis Streams 重放与订阅)
│   └── webhooks.py               # HMAC 签名 Webhook 投递、退避重试与投递审计
├── memory_engine/
│   ├── content_safety.py         # 记忆写入防投毒扫描 (不可见 Unicode / 注入 / 外泄载荷拦截)
│   ├── dream_review.py           # 跨会话结构化用户画像 (UserProfileData) 与 Dream Review 合并整理
│   ├── knowledge_service.py      # 知识库分块、向量入库与混合检索服务 (RAG)
│   └── postgres_memory_service.py # 独立长期记忆引擎 (实现 ADK BaseMemoryService)
├── media_engine/
│   ├── pricing_service.py        # 逻辑模型目录、按次/按分辨率×秒数定价与多网关渠道路由
│   ├── credit_service.py         # 终端用户积分钱包、防白嫖双层校验与预扣/结算/退款流水
│   ├── providers.py              # OpenAI Images 与异步视频 (openai_async_videos / apimart_video) 协议适配
│   ├── a2ui_cards.py             # A2UI Image / Progress / Video 预览卡片与轻量 REST 按钮生成
│   └── service.py                # 统一媒体编排服务、Artifact 转存、签名直链与 LRO 恢复触发
├── sandbox/
│   ├── backends.py               # BaseEnvironment 后端适配 (SaasE2BEnvironment, Local, 可扩展 Daytona/OpenSandbox/AgentEngine)
│   ├── environment.py            # SaasManagedEnvironment (ADK BaseEnvironment 桥接、策略、审计与 AG-UI 事件)
│   ├── manager.py                # SandboxManager (多租户隔离、多轮复用、TTL 续期、过期回收与故障恢复)
│   ├── metrics.py                # Prometheus 沙箱指标
│   ├── command_safety.py         # Argv 结构化 Shell 命令分类器 (deny/ask) 与租户正则 ReDoS 校验
│   └── policy.py                 # SandboxSecurityPolicy (命令审计脱敏、路径隔离、超时与资源上限)
├── worker/
│   ├── executor.py               # RunExecutionCoordinator (后台解耦执行、心跳、Cancel/Pause/Resume)
│   ├── routines.py               # AgentRoutine 无人值守 Cron 定时任务仓储与 RoutineScheduler (无头沙箱隔离)
│   └── recovery.py               # WorkerRecoveryManager (进程崩溃租约过期扫描与恢复)
├── static/
│   └── landing/                  # 公开 SaaS 官网首页静态资源 (index.html / styles.css / i18n.js / app.js)
└── api_gateway/
    ├── auth.py                   # Platform User JWT + End-User JWT + App API Key (`sk-app-*`) + Scope 鉴权
    ├── cors.py                   # 双层动态 CORS 管理器与零缓冲 ASGI 中间件（全局 env + 应用级白名单 + localhost 开关）
    ├── rate_limit.py             # Redis 滑动窗口 RPM、TPM 与并发 Run 配额限流
    └── routers/
        ├── platform_auth.py      # /v1/platform/auth/* (开发者注册/登录/刷新/退出/邮箱验证/密码重置)
        ├── platform_cors.py      # /v1/platform/admin/cors (超管全局 CORS 白名单覆盖与回退)
        ├── platform_gateways.py  # /v1/platform/admin/gateways (超管内置网关直配与连通性探测)
        ├── apps.py               # /v1/apps (多App CRUD), /v1/apps/users, /v1/apps/api-keys
        ├── blueprints.py         # /v1/apps/me/blueprint (声明式蓝图导出与事务幂等 apply)
        ├── users.py              # /v1/users/me*, /v1/auth/refresh, /v1/auth/logout
        ├── agents.py             # /v1/agents, /presets, /catalog, /publish, /versions, /capabilities, /agent-card, /a2a, /evaluate, /optimize
        ├── tools.py              # /v1/tools (Tool/MCP 注册表与权限控制)
        ├── sandboxes.py          # /v1/sandboxes (沙箱列表/详情/续期/关闭/命令审计查询)
        ├── conversations.py      # /v1/conversations, /messages, /rotate-session, /adk-sessions, /state, /rewind, /artifacts
        ├── routines.py           # /v1/routines CRUD + /trigger, /v1/agents/{id}/trigger (Ambient 事件触发)
        ├── runs.py               # /v1/runs, /v1/conversations/{id}/runs, /events (SSE), /cancel, /resume
        ├── memories.py           # /v1/memories, /v1/memories/search, /v1/memories/merge
        ├── knowledge.py          # /v1/knowledge-bases, /documents, /search (RAG)
        ├── files.py              # /v1/files (multipart 上传/元信息/下载/删除)
        ├── media.py              # /v1/media/*, /v1/platform/media/* (超管), /v1/apps/media/* (开发者私有网关与定价), /v1/apps/users/*/credits*, /v1/users/me/credits*, APIMart Webhook
        ├── models.py             # /v1/models (模型目录与 BYOK 限制展示)
        ├── webhooks.py           # /v1/webhooks, /deliveries, /test (HMAC 签名异步通知)
        ├── credentials.py        # /v1/credentials (BYOK)
        ├── usage.py              # /v1/usage/{summary,records,analytics}, /v1/audit-logs, /metrics
        ├── billing.py            # /v1/billing/*, /v1/platform/plans (套餐/订阅/积分钱包)
        ├── dashboard.py          # /v1/platform/dashboard/* (开发者多 App 统计与监控)
        ├── ws.py                 # /v1/ws/conversations/{id} (WebSocket 双向流 & Live BIDI)
        ├── agui.py               # /v1/agents/{id}/agui, /v1/conversations/{id}/agui (官方 AG-UI RunAgentInput 端点)
        ├── landing.py            # /, /index.html, /landing-assets/* (公开产品官网首页与静态资源托管)
        └── admin_ui.py           # /admin (Refine 管理后台静态构建产物托管)
```

- 前端管理后台（基于 [Refine](https://github.com/refinedev/refine) + Ant Design + TypeScript）：[`admin/`](admin/)
- 配套客户端 SDK：[`sdk/python/`](sdk/python/) · [`sdk/typescript/`](sdk/typescript/) · [`sdk/android/`](sdk/android/) · [`sdk/swift/`](sdk/swift/)
- 工程与设计文档：[agents.md](agents.md) · [LESSONS.md](LESSONS.md) · [docs/code-standards.md](docs/code-standards.md) · [docs/subsystems/](docs/subsystems/README.md) · [docs/product-overview-and-comparison.md](docs/product-overview-and-comparison.md) · [docs/licensing.md](docs/licensing.md) · [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md)

---

## 九、许可与商业授权

本项目采用**分范围双轨许可**（详见 [LICENSE](LICENSE)、[docs/licensing.md](docs/licensing.md)、[NOTICE](NOTICE) 与 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)）：

- **Part A — 服务端、管理后台、迁移、部署工具与文档**：适用 **Bahew Agent Source Available License 1.0**。
  - **允许**：个人学习/研究、本组织内部自托管与二次开发（含内部商业用途）、在保留声明前提下免费社区分享。
  - **需单独书面商业授权**：商业转售/白标/嵌入付费产品、收费代部署/定制交付/代运维（含单客户私有化交付）、向第三方提供对外服务（External Service，不论收费/免费、单租户/多租户、营利/非营利）。
- **Part B — 四端官方客户端 SDK**（`sdk/python/`、`sdk/typescript/`、`sdk/android/`、`sdk/swift/`）：独立适用 **Apache License, Version 2.0**，可放心集成进商业与闭源客户端应用。

商业授权与安全漏洞报告联系：**[hami@bahew.com](mailto:hami@bahew.com)**。
