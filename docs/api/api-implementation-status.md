# 模块与接口实现状态审计（Implementation Status）

> 状态枚举定义：`COMPLETE`（完整实现） · `PARTIAL`（部分实现） · `MISSING`（尚未实现） · `REFACTOR`（需要重构） · `NOT_REQUIRED`（当前不需要）。
> 审计依据为源码实际路由、Schema、数据库持久层、权限校验、错误处理与真实基础设施测试覆盖情况。

---

## 1. 全量模块审计矩阵（P0 / P1 / P2 共 23 项）

### P0：多客户端接入基础（1–11）

| # | 模块 | 判定 | 实际代码依据与缺口分析 |
| --- | --- | --- | --- |
| 1 | **Authentication** | **COMPLETE** | P0-B 已实现完整双重认证：Platform User 注册/登录/刷新/退出/邮箱验证/密码重置（含 `infra/email.py` `noop`/`smtp`/`webhook` 投递），Runtime App API Key / End-User JWT + `/v1/auth/refresh` 轮换、`/v1/auth/logout` 吊销、`/v1/auth/ws-ticket` 一次性 WS Ticket 与外部 OIDC JWKS 非对称验签（支持 App 级与全局配置）。 |
| 2 | **App Management** | **COMPLETE** | `POST /v1/apps`（支持 Platform User 或 `X-Platform-Admin-Key`）、`GET /v1/apps`、`GET/PATCH/DELETE /v1/apps/{app_id}`、`POST /v1/apps/{app_id}/token`、`GET /v1/apps/me` 完整实现，严格按 `owner_user_id` 隔离。 |
| 3 | **App Credentials** | **COMPLETE** | `POST /v1/apps/api-keys`、`GET /v1/apps/api-keys`、`DELETE /v1/apps/api-keys/{key_id}`、`POST /v1/apps/api-keys/{key_id}/rotate` 完整，SHA-256 存储、过期校验、幂等吊销、防跨 App `default_user_id` 绑定，且 `require_app_client` 强制校验 `app:manage` scope。 |
| 4 | **App User** | **COMPLETE** | `POST/GET /v1/apps/users`、`GET/PATCH/DELETE /v1/apps/users/{id}`、`exchange-token`、`/{id}/token` 及 `/v1/users/me*` 完整；支持 `external_sub` 唯一隔离、搜索分页、软禁用即刻阻断既有 JWT，测试覆盖完整。 |
| 5 | **Agent Registry** | **COMPLETE** | `POST/GET/PATCH/DELETE /v1/agents*`、`POST /v1/agents/{id}/publish`、`GET /v1/agents/{id}/versions` 及 `/capabilities`、`/agent-card`、`/a2a`、`/evaluate`、`/optimize` 完整实现，支持草稿/发布/归档状态与不可变版本快照。 |
| 6 | **Agent-App Binding** | **COMPLETE** | `agent_app_bindings` 表 + `POST/GET/DELETE /v1/apps/{app_id}/agents*`、`GET /v1/apps/me/agents` 与 `AgentRepository.resolve_effective_agent` 完整实现，支持同开发者跨 App 绑定与工具/配置覆盖。 |
| 7 | **Conversation** | **COMPLETE** | `POST/GET/PATCH/DELETE /v1/conversations*`、`GET /messages`、`/rotate-session`、`/adk-sessions`、`/state`、`/rewind`、`/artifacts` 完整实现，Run 完成同步更新 `last_message_at`。 |
| 8 | **Run Execution** | **COMPLETE** | `POST /v1/conversations/{id}/runs`、`GET /v1/conversations/{id}/runs`、`GET /v1/runs`、`GET /v1/runs/{id}`、`/cancel`、`/resume`、幂等 `Idempotency-Key`、PG/Redis 租约心跳、崩溃恢复完整。 |
| 9 | **AG-UI** | **COMPLETE** | `POST /v1/agents/{id}/agui`、`POST /v1/conversations/{id}/agui`、`GET /v1/runs/{id}/events` 完整实现官方 AG-UI 事件、`Last-Event-ID`、`after_seq`、PG Outbox 持久化与断线恢复、ID 投影、分级推理过滤，`/agui/capabilities` 已修正 `decoupledRuns` 路径为 `/v1/conversations/{conversationId}/runs`。 |
| 10 | **Tools / Skills / MCP** | **COMPLETE** | 既有 ADK 工具/MCP/Skills/OpenAPI 生态 + `tool_registrations` 独立注册表（`/v1/tools*` CRUD、`registered_tool_slugs` 运行时注入）及 `validate_remote_url` SSRF 防护。 |
| 11 | **Security** | **COMPLETE** *(P0 安全基线已闭环)* | 18 张应用表 PostgreSQL `FORCE ROW LEVEL SECURITY` + `saas_app_rls` 降权、生产密钥校验、双平面 JWT/API Key 隔离、Redis `jti` 黑名单、`require_app_client` / `require_scopes`、`audit_logs`、SSRF 防护与可配置 CORS。 |

### P1：完整 Agent 能力（12–18）

| # | 模块 | 判定 | 实际代码依据与缺口分析 |
| --- | --- | --- | --- |
| 12 | **Memory / Context** | **COMPLETE** | `create_memory_service` 工厂支持 `postgres` / `in_memory` / `vertex_rag` / `vertex_memory_bank`；`PostgresMemoryService` 实现 ADK `BaseMemoryService`（含 Rewind 事件过滤、Redis 游标增量 `add_events_to_memory`、分批 LLM 抽取、`add_memory` 合并、`memory_search_top_k`/`memory_agent_scope`、GIN+pgvector/2000行语义混合检索）与 `POST /v1/memories/merge` 合并去重接口，评估/优化与会话轮换/非完成终态均已接通。 |
| 13 | **Knowledge / RAG** | **COMPLETE** | 新增 `knowledge_bases`、`knowledge_documents`、`knowledge_chunks` 表（RLS 隔离+pgvector `0014` 扩展列）、`KnowledgeService`、`/v1/knowledge-bases*`（CRUD、更新/去重/重索引、崩溃恢复），并在全执行路径（根/子/Workflow/Live/Resume/Delegation/Eval）注入 ADK `BaseRetrievalTool`（`search_knowledge_base` + `grounding_metadata` 桥接），同时支持 `VertexAiSearchTool`、`DiscoveryEngineSearchTool`、按 App 隔离的 `FilesRetrieval` 与 Gemini 单工具互斥保护。 |
| 14 | **File / Artifact** | **COMPLETE** | ADK 会话级 `PostgresArtifactService` + P1 新增跨会话独立 `files` 表与 `/v1/files`（`multipart/form-data` 上传、大小配额限制 `max_upload_bytes`、元数据、二进制下载、删除），复用 `ArtifactBlobStore` 存储抽象。 |
| 15 | **Model Provider** | **COMPLETE** | `model_router.py` 支持 Gemini / OpenAI Responses / Anthropic / DeepSeek / `openai_compatible` / `FallbackModel`；P1 在 `resolve_app_byok_credentials` 强制执行 `allowed_models` 策略，并新增 `GET /v1/models` 目录端点。 |
| 16 | **Human Approval** | **COMPLETE** | ADK 原生 HITL 工具 + AG-UI `RunFinishedInterruptOutcome` + `Run.paused` + `GET /v1/runs?status=paused` + `POST /v1/runs/{id}/resume`（及 AG-UI `resume`）与 `run.paused` Webhook 通知已闭环。 |
| 17 | **Webhook** | **COMPLETE** | 新增 `webhooks`、`webhook_deliveries` 表（RLS 隔离）、`WebhookDispatcher`（HMAC-SHA256 签名、SSRF 防护、指数退避重试）与 `/v1/webhooks*` CRUD / `/test` / `/deliveries`，已接入 Run 终态触发。 |
| 18 | **Observability** | **COMPLETE** | `SaasAppSpanProcessor`（OTel）、`audit_logs` + `GET /v1/audit-logs`、`GET /v1/runs/{id}/steps`（Run 执行步骤与 Tool Call 追踪聚合）及 `/metrics`（支持 `SAAS_AGENT_METRICS_AUTH_TOKEN` Bearer 鉴权）。 |

### P2：SaaS 商业化（19–23）

| # | 模块 | 判定 | 实际代码依据与缺口分析 |
| --- | --- | --- | --- |
| 19 | **Usage** | **COMPLETE** | `UsageRecordModel` + `/v1/usage/summary` + `/v1/usage/records` + P2 新增 `GET /v1/usage/analytics`（支持 `day`/`agent`/`model` 维度聚合、Tool Call 次数及 File 存储字节统计）。 |
| 20 | **Quota** | **COMPLETE** | `AppRateLimiter` 完整支持 Redis ZSET+Lua 60s 滑动窗口 RPM、per-user RPM（`settings.user_rpm_limit`）、TPM、月度 Token 上限、文件存储配额（`verify_storage_quota`）、并发 Run 数及单 Run 执行超时控制（`asyncio.timeout`）。 |
| 21 | **Billing** | **COMPLETE** | 新增 `plans`、`subscriptions`、`credit_wallets`、`credit_ledger` 表与 `/v1/billing/*`、`/v1/platform/plans`（限 `require_platform_admin`）；支持 Stripe Checkout Session（`/v1/billing/checkout-session`）与 HMAC-SHA256 幂等回调（`/v1/billing/webhooks/stripe`）、套餐切换同步配额、普通/恢复/Live 全路径原子扣费与 `enforce_balance` 余额不足 `402` 拦截。 |
| 22 | **Developer Dashboard** | **COMPLETE** *(API 后端)* | 新增 `/v1/platform/dashboard/{overview,apps/{id}/analytics,runs}`，按 `PlatformUser` 严格隔离汇总名下多 App 用量、错误率、平均延迟与运行监控。 |
| 23 | **SDK** | **COMPLETE** *(Python + TypeScript + Android + Swift iOS/macOS)* | 仓库内提供全能力对等的 `sdk/python`（`saas-agent-sdk`）、`sdk/typescript`（`@saas-agent/sdk` + `@saas-agent/sdk/browser`）、`sdk/android`（`:saas-agent-core` + `:saas-agent-android`）以及 `sdk/swift`（`SaasAgentCore` + `SaasAgentApple`，面向 iOS 15+ / macOS 12+ 零第三方依赖 SwiftPM），均支持单飞 Token 刷新、AG-UI 1.0 `AguiEventReducer`、A2UI 1.0/v0.9、解耦 Run `Idempotency-Key` + `after_seq` 重连与持久化断点、附件预处理、WebSocket 一次性 Ticket、Live BIDI 二进制音频引擎与 HMAC-SHA256 Webhook 验签。 |

---

## 2. 缺口闭环说明

- **P0 / P1 / P2 核心模块均已完成闭环**：
  - 双重认证（Platform JWT vs Runtime JWT/API Key）严格隔离；
  - 全部 27 张核心业务表受 PostgreSQL `FORCE ROW LEVEL SECURITY` 保护；
  - 既有审计缺口（`agui/capabilities` `decoupledRuns` 路径、`AppRateLimiter` 滑动窗口、管理接口 Scope 隔离、`Agent` 版本与跨 App 绑定、`ToolRegistrationModel`、独立 `/v1/files` 与 `/v1/knowledge-bases` RAG、Webhook 签名重试、`/v1/billing/*` 与开发者控制台 API）已逐阶段落地并由端到端测试验证。
