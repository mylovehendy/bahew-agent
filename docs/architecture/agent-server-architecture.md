# Universal AI Agent Server 架构设计

> 本文档以当前仓库实际代码为准。
> 相关专题：[应用隔离模型](app-isolation.md) · [双重认证体系](authentication.md) · [API 全量清单](../api/api-catalog.md) · [模块实现状态](../api/api-implementation-status.md) · [数据模型](../data/data-model.md) · [子系统参考索引](../subsystems/README.md) · [演进路线图](../roadmap/agent-server-roadmap.md)

---

## 1. 系统定位与分层架构

本项目基于 **FastAPI + PostgreSQL (`pgvector`) + Redis + Google ADK 2.x (`adk-python`) + AG-UI 1.0 (`ag-ui` / `ag_ui_adk`) + A2UI** 构建多客户端通用 AI Agent 后端基础设施，服务 Web、Android、iOS、桌面端与第三方开发者后端。

当前代码形态为**模块化单体（Modular Monolith）**，入口位于 [`src/saas_agent/main.py`](../../src/saas_agent/main.py)：

```text
Clients (Web / Android / Python / App Backends / A2A / @ag-ui/client)
   │
   ├── HTTP REST & SSE ──► ObservabilityMiddleware (pure ASGI: X-Request-Id, OTel Span, Prometheus)
   │                        └── api_gateway/routers/{platform_auth,platform_gateways,apps,users,agents,tools,sandboxes,agui,conversations,routines,runs,memories,knowledge,files,media,models,webhooks,credentials,usage,billing,dashboard,landing,admin_ui}.py
   └── WebSocket (Live) ─► api_gateway/routers/ws.py (one-time ticket / header / subprotocol)
          │
          ▼
   api_gateway/auth.py (PlatformPrincipalContext / PrincipalContext) + api_gateway/rate_limit.py (AppRateLimiter)
          │
          ▼
   worker/executor.py (RunExecutionCoordinator) ◄──► worker/recovery.py (WorkerRecoveryManager) & worker/routines.py
          │       ├── API-only mode: Redis `agui:run:dispatch_queue` ──► Worker `claim_queued_run` (SKIP LOCKED)
          │       ├── agent_runtime/runner_adapter.py (+ runner/ subpackage)
          │       │      ├── session_adapter.py (GuardedSessionServiceProxy)
          │       │      ├── model_router.py / openai_responses_adapter.py / realtime_llm_adapter.py / provider_tools.py
          │       │      ├── mcp_skills.py / builtin_tools.py / callbacks.py / plugins.py / guardrails.py / safety_judge.py
          │       │      ├── a2ui_service.py / a2ui_staging.py / delegation.py / presets.py / oauth_negotiation.py
          │       │      ├── graph_workflow.py / a2a_server.py / eval_optimizer.py
          │       │      └── artifact_service.py / credential_service.py
          │       ├── event_engine/event_store.py (PG Outbox + Redis Streams) & sanitizer.py (AGUIEventSanitizer)
          │       ├── memory_engine/{postgres_memory_service,knowledge_service,content_safety,dream_review}.py
          │       ├── media_engine/{pricing_service,credit_service,providers,a2ui_cards,service}.py
          │       └── sandbox/{backends,environment,manager,policy,command_safety,metrics}.py
          ▼
   domain/repositories.py + domain/models.py (38 tables) ──► infra/{database,redis_client,email,platform_gateway_config,observability,retention}.py
```

---

## 2. 核心实体模型边界

全量核心实体与生命周期已闭环（`Platform User → App → App User → Agent → Conversation → ADK Session → Run → Event`）：

| 层级 | 实体 / 模块 | 职责与边界 |
| --- | --- | --- |
| Platform User | `PlatformUserModel` (`platform_users`) | SaaS 开发者与超管认证、邮箱验证、密码重置与多 App 管理 |
| App | `AppModel` (`apps`) | 接入应用隔离根边界、RPM/TPM/并发/存储配额载体 |
| App User | `UserModel` (`users`) | 归属单 App 的终端用户、`external_sub` 换票、Refresh/Logout |
| Agent | `AgentModel` / `AgentVersionModel` / `AgentAppBindingModel` | Agent 定义、不可变版本快照、发布态、跨 App 绑定覆盖 |
| Tools / MCP / Sandbox | `ToolRegistrationModel` / `SandboxModel` | 独立工具/MCP/OpenAPI/Skill 注册表、SSRF 防护、多租户隔离沙箱 |
| Conversation | `ConversationModel` (`conversations`) | 面向业务的会话壳层，支持归档、消息查询、回溯与轮换 |
| ADK Session | `AdkSessionBindingModel` (`adk_session_bindings`) | 服务端权威映射表，绑定业务会话与 ADK `sessions` |
| Run & Routine | `RunModel` (`runs`) / `AgentRoutineModel` (`agent_routines`) | 解耦后台任务、租约、幂等、HITL 恢复与无人值守 Cron 调度 |
| RunEvent | `RunEventModel` (`run_events`) | 带单调递增 `seq` 的官方 AG-UI 事件 Outbox |
| Media & Billing | `media_*` / `user_credit_*` / `plans` / `subscriptions` / `credit_*` | 逻辑媒体模型多网关容灾、双层积分防白嫖钱包与 Stripe 计费 |

---

## 3. Google ADK 与 AG-UI 集成架构

### 3.1 Google ADK 集成设计

1. **命名空间与服务代理隔离**：
   - `AppScopedSessionAdapter`（[`session_adapter.py`](../../src/saas_agent/agent_runtime/session_adapter.py)）将业务实体映射为 `adk_app_name = app_{app_id.hex}_a_{agent_id.hex}`、`adk_user_id = app_{app_id.hex}_u_{user_id.hex}`。
   - 每次执行构造单次作用域的 `GuardedSessionServiceProxy`，拦截并拒绝任何跨 App / 跨 User / 跨 Session 调用。
2. **ADK App、模板树与单轨直连执行**：
   - `ADKRunnerAdapter`（门面 [`runner_adapter.py`](../../src/saas_agent/agent_runtime/runner_adapter.py) + 内部子包 `runner/`）使用官方 `google.adk.apps.App` + `ResumabilityConfig(is_resumable=True)` + `EventsCompactionConfig` + `ContextCacheConfig` + `plugins`。
   - 支持 7 种 ADK 2.0 模板：`llm_assistant`、`sequential_workflow`、`parallel_workflow`、`loop_workflow`、`graph_workflow`（[`graph_workflow.py`](../../src/saas_agent/agent_runtime/graph_workflow.py)）、`managed_agent`、`langgraph_agent`。
   - 主流、中断恢复流、崩溃 `invocation_id` 恢复流与 Live BIDI 流统一经单轨直连 `_stream_runner_with_translator` 调用 ADK `Runner.run_async` / `Runner.run_live` + 官方 `EventTranslator` + `ClientProxyToolset`（详见 [agent-runtime.md](../subsystems/agent-runtime.md)）。
3. **官方扩展点实现**：`PostgresArtifactService`（`BaseArtifactService`）、`PostgresCredentialService`（`BaseCredentialService`）、`PostgresMemoryService`（`BaseMemoryService`）、`SaasManagedEnvironment`（`BaseEnvironment`）。

### 3.2 AG-UI 协议与事件管线

1. **双入口复用同一执行内核**：官方 AG-UI 入口（`/v1/agents/{id}/agui`、`/v1/conversations/{id}/agui`）和解耦 Run 入口（`/v1/conversations/{id}/runs`）均经 `RunExecutionCoordinator.start_run` 落库并异步执行（`enable_background_workers=false` 时入队 Redis `agui:run:dispatch_queue` 供独立 Worker 认领）。
2. **事件净化与持久化**：`AGUIEventSanitizer` 校验官方 `ag_ui.core.BaseEvent`、分级透传推理事件并按白名单过滤状态；`EventEngine` 以 PostgreSQL `run_events` 为权威 Outbox + Redis Streams 实时分发（详见 [agui-event-engine.md](../subsystems/agui-event-engine.md)）。

---

## 4. 生产工程基线

- **完整商业与安全闭环**：双重认证（含 IP/邮箱防刷限流）、40 张表 PostgreSQL `FORCE RLS`、主密钥/JWT 逗号分隔多密钥无停机轮换（`MultiFernet` + `scripts/rotate_encryption_key.py`）、生产环境禁用 WS `?token=`、并发配额 `apps FOR UPDATE` 串行校验、文件流式读取防 OOM。
- **高可用与运维**：API/Worker 队列解耦、停机优雅排空、`pending` Webhook 自动补投、Dream Review 周期调度与 REST API、数据生命周期分批清理（`DataRetentionService`）与标准库备份工具（`scripts/backup_postgres.py`）。
- **可观测性与交付**：纯 ASGI `ObservabilityMiddleware`（`X-Request-Id`、HTTP OTel Span、HTTP/Run/TTFT Histogram）、生产 JSON 结构化日志、可选 OTLP/HTTP Exporter（`[otel]` extra）、非 root 精简 `Dockerfile`、独立 `migrate` Job + `alembic_only` 生产 Compose 编排与 GitHub Actions CI（[`.github/workflows/ci.yml`](../../.github/workflows/ci.yml)）。
