# Agent Server 分阶段演进路线图（Roadmap）

> 原则：严格按 **P0 → P1 → P2** 分阶段实施；不破坏现有通过的 ADK / AG-UI / RLS 测试；每个阶段均有明确的数据库、接口、文件改动范围与自动化验收标准。

---

## Phase P0：多客户端商用基础与安全加固

### P0-A：现有高危缺陷修复与重整（已完成）

| 目标 | 改动文件 | 状态与验收标准 |
| --- | --- | --- |
| **修复端点 Scope 与权限边界** | `api_gateway/auth.py`、`routers/{agents,credentials,usage}.py` | **已完成**：新增 `require_scopes(...)`；`require_app_client` 强制校验 `app:manage`/`*` 且禁止 `delegated`；终端 JWT 与只读 API Key 调写/管理接口返回 `403`。 |
| **修复限流固定窗口缺陷** | `api_gateway/rate_limit.py` | **已完成**：改为 Redis Sorted Set + Lua 60s 真实滑动窗口 RPM 计数，通过跨分钟边界回归测试。 |
| **修正 AG-UI 能力声明、CORS 与 A2A 封装** | `routers/agui.py`、`main.py`、`config.py`、`worker/executor.py`、`agent_runtime/a2a_server.py` | **已完成**：修正 `decoupledRuns` 路径为 `/v1/conversations/{conversationId}/runs`；支持 `SAAS_AGENT_CORS_ALLOW_ORIGINS`；`RunExecutionCoordinator.verify_run_quotas` 替代对私有 `_rate_limiter` 的访问。 |
| **接入并补齐 `audit_logs` 与 API Key 写入节流** | `domain/models.py`、`alembic/versions/0007_*`、`domain/repositories.py`、`routers/{apps,agents,credentials,usage}.py` | **已完成**：新增 `audit_logs.created_at` 与 `GET /v1/audit-logs`，记录 App/User/Key/BYOK/Agent 变更审计；`verify_api_key` `last_used_at` 按 5 分钟节流更新。 |

### P0-B：双重认证体系（Platform Auth + Runtime Auth 闭环）（已完成）

| 目标 | 改动文件 | 状态与验收结果 |
| --- | --- | --- |
| **Platform User 认证与多 App 管理** | `routers/platform_auth.py`、`routers/apps.py`、`api_gateway/auth.py`、`domain/{models,repositories}.py`、`alembic/versions/0008_*` | **已完成**：新增 `platform_users`、`refresh_tokens` 表及 `apps.owner_user_id`；实现 `/v1/platform/auth/{register,login,refresh,logout,me,verify-email,password-reset/request,password-reset/confirm}` 与 `GET/PATCH/DELETE /v1/apps/{app_id}`、`GET /v1/apps`、`POST /v1/apps/{app_id}/token`；Platform JWT 与 Runtime JWT 严格双平面隔离。 |
| **Runtime Refresh Token 与 Logout** | `routers/users.py`、`routers/apps.py`、`api_gateway/auth.py` | **已完成**：`exchange-token` / `/{user_id}/token` / `/me/token` 返回 `rt_user_*` Refresh Token；实现 `POST /v1/auth/refresh`（含复用家族吊销）与 `POST /v1/auth/logout`（Redis `jti` 黑名单即时失效）。 |

### P0-C：P0 核心实体生命周期补齐（Agent / Conversation / Run / Tools）（已完成）

| 目标 | 改动文件 | 状态与验收结果 |
| --- | --- | --- |
| **Agent 发布、版本与 App 绑定** | `routers/agents.py`、`routers/apps.py`、`domain/{models,repositories}.py`、`worker/executor.py`、`alembic/versions/0009_*` | **已完成**：新增 `agent_versions`、`agent_app_bindings` 与 `agents.publish_status`/`published_version`；实现 `DELETE /v1/agents/{id}`、`POST /v1/agents/{id}/publish`、`GET /v1/agents/{id}/versions` 与 `/v1/apps/{app_id}/agents/{agent_id}/bind`、`GET /v1/apps/{app_id}/agents`、`GET /v1/apps/me/agents`。 |
| **Conversation 与 Run 查询闭环** | `routers/conversations.py`、`routers/runs.py`、`domain/repositories.py`、`worker/executor.py` | **已完成**：实现 `PATCH/DELETE /v1/conversations/{id}`、`GET /v1/conversations/{id}/messages`、`GET /v1/conversations/{id}/runs`、`GET /v1/runs`，并在 Run 完成后同步更新 `last_message_at`。 |
| **Tools / MCP 独立注册表与 SSRF 防护** | `routers/tools.py`、`agent_runtime/mcp_skills.py`、`config.py`、`main.py` | **已完成**：新增 `tool_registrations` 表（受 RLS 保护）与 `/v1/tools*` CRUD、Agent `registered_tool_slugs` 运行时注入及 `validate_remote_url` SSRF 防护。 |

---

## Phase P1：完整 Agent 能力（已完成）

| 目标 | 改动文件 | 状态与验收结果 |
| --- | --- | --- |
| **Memory 隔离校验与合并升级** | `memory_engine/postgres_memory_service.py`、`api_gateway/routers/memories.py` | **已完成**：校验 `agent_id` 所属 App（或有效绑定）；新增时间衰减混合排序与 `POST /v1/memories/merge` 合并去重接口。 |
| **Knowledge / RAG 子系统** | `memory_engine/knowledge_service.py`、`api_gateway/routers/knowledge.py`、`worker/executor.py` | **已完成**：新增 `knowledge_bases`/`knowledge_documents`/`knowledge_chunks` 表（RLS），支持文本与已上传文件切块向量化入库、`/v1/knowledge-bases*` 与 Agent `search_knowledge_base` 原生工具注入。 |
| **File / Artifact 独立文件服务** | `api_gateway/routers/files.py`、`agent_runtime/artifact_service.py`、`config.py` | **已完成**：新增 `files` 表（RLS）与 `/v1/files*`（`multipart/form-data` 上传、`max_upload_bytes` 限制、二进制下载、删除），复用 `ArtifactBlobStore`。 |
| **Model Provider 策略与目录** | `worker/executor.py`、`api_gateway/routers/models.py` | **已完成**：在 `resolve_app_byok_credentials` 强制校验 `allowed_models`；新增 `GET /v1/models` 返回平台与 BYOK 可用模型目录。 |
| **Webhook 投递系统** | `event_engine/webhooks.py`、`api_gateway/routers/webhooks.py`、`worker/executor.py` | **已完成**：新增 `webhooks`/`webhook_deliveries` 表（RLS）、HMAC-SHA256 签名、SSRF 防护、退避重试与 `/v1/webhooks*`，接入 Run 终态通知。 |
| **Observability 追踪与指标保护** | `api_gateway/routers/runs.py`、`api_gateway/routers/usage.py`、`config.py` | **已完成**：新增 `GET /v1/runs/{id}/steps` 追踪聚合；`/metrics` 支持 `SAAS_AGENT_METRICS_AUTH_TOKEN` Bearer 鉴权。 |

---

## Phase P2：SaaS 商业化（已完成）

| 目标 | 改动文件 | 状态与验收结果 |
| --- | --- | --- |
| **Usage 聚合分析** | `api_gateway/routers/usage.py` | **已完成**：新增 `GET /v1/usage/analytics`（支持 `day`/`agent`/`model` 聚合、Tool Call 与 File 存储统计）。 |
| **Quota 精细化与 Run 超时** | `api_gateway/rate_limit.py`、`routers/files.py`、`worker/executor.py`、`config.py` | **已完成**：新增用户级 RPM、月度 Token 上限、文件存储配额校验（429）与单 Run `asyncio.timeout` 超时失败（`RUN_TIMEOUT`）。 |
| **Billing 计费中心** | `domain/models.py`、`alembic/versions/0011_*`、`api_gateway/routers/billing.py`、`worker/executor.py` | **已完成**：新增 `plans`、`subscriptions`、`credit_wallets`、`credit_ledger` 与 `/v1/billing/*`、`/v1/platform/plans`；Run 前检查余额（402）与完成后原子扣费写流水。 |
| **Developer Dashboard API** | `api_gateway/routers/dashboard.py` | **已完成**：新增 `/v1/platform/dashboard/{overview,apps/{id}/analytics,runs}`，提供开发者多 App 总览、错误率/延迟与 Run 监控。 |
| **官方 SDK** | `sdk/python/`、`sdk/typescript/` | **已完成**：交付 typed Python SDK（`SaasAgentAsyncClient`）与 TypeScript SDK（`SaasAgentClient`）及配套自动化测试。 |
