# 多客户端与多应用隔离设计（App Isolation）

> 本文档依据 [`infra/database.py`](../../src/saas_agent/infra/database.py)、[`domain/repositories.py`](../../src/saas_agent/domain/repositories.py)、[`agent_runtime/session_adapter.py`](../../src/saas_agent/agent_runtime/session_adapter.py)、[`api_gateway/auth.py`](../../src/saas_agent/api_gateway/auth.py) 等实际实现撰写。

---

## 1. 隔离边界总览

服务端以 **App**（`apps.id`，对应 ADK 命名空间前缀）作为顶层租户与资源隔离边界：

| 隔离维度 | 数据库归属约束 | 应用层隔离机制 | 数据库引擎 / 运行时隔离 |
| --- | --- | --- | --- |
| **App** | `apps.id` | `PrincipalContext.app_id` 仅由服务端凭证解析，忽略客户端传参 | `apps` 表启用 `FORCE RLS`（`id = app.current_app_id`） |
| **App User** | `users.app_id` + `uq_users_app_external_sub` | `AppRepository` 全部按 `(app_id, user_id)` 过滤 | `users` 启用 `FORCE RLS` |
| **Agent** | `agents.app_id` + `agent_versions` + `agent_app_bindings` | `AgentRepository.resolve_effective_agent` 按 `app_id` 校验自有或同开发者显式绑定 | 三表均启用 `FORCE RLS`；支持同开发者跨 App 绑定与配置覆盖 |
| **Conversation** | `conversations.(app_id, user_id, agent_id)` | `ConversationRepository` 按 `app_id` + `user_id` 校验 | 启用 `FORCE RLS`；`threadId` 冲突检测使用 `saas_conversation_id_exists` |
| **ADK Session** | `adk_session_bindings.(app_id, user_id)` | `adk_app_name = app_{app}_a_{agent}`、`adk_user_id = app_{app}_u_{user}` | `adk_session_bindings` 启用 `FORCE RLS`；ADK 原生表由 `GuardedSessionServiceProxy` 拦截 |
| **Memory & Knowledge** | `memories`、`knowledge_*` 含 `app_id` | `PostgresMemoryService` 与 `KnowledgeService` 强制校验 `(app_id, user_id)`、`agent_id` 归属与 `user_private` 文档 ACL | 全部启用 `FORCE RLS` |
| **Files, Artifacts & Creds** | `files`、`adk_artifacts`、`adk_tool_credentials`、`app_credentials` | `_parse_adk_scope` 校验命名空间；外部对象键含 `app_id` 路径隔离 | 全部启用 `FORCE RLS`；密钥经 `CredentialVault`（`MultiFernet`）加密 |
| **Tools / MCP** | `tool_registrations.(app_id, slug)` | `allow_stdio_mcp_servers=False`、`allow_bash_tool=False`，远程 URL 经 SSRF 校验 | `tool_registrations` 启用 `FORCE RLS` |
| **Sandbox** | `sandboxes.(app_id, user_id, scope)` | `SandboxSecurityPolicy`、`command_safety.py` 与 `SandboxRuntimeBinding` 校验 | `sandboxes` 启用 `FORCE RLS` 与分布式创建互斥锁 |
| **Media & Credits** | `media_models`/`media_pricing_rules`/`media_gateway_bindings`（混合）、`media_generation_tasks`/`user_credit_*` | App 私有网关绑定强制 `require_byok=True`，绝不静默回退平台算力 | 3 张目录/路由表启用混合 RLS；3 张任务/钱包表启用强 `APP_ID` RLS |
| **Routines** | `agent_routines.(app_id, user_id)` | 定时与入站触发注入服务端不可伪造 `__saas_headless__` 隔离标记 | 启用 `FORCE RLS` |

---

## 2. PostgreSQL 行级安全（RLS）机制

1. **覆盖范围**：[`ALL_RLS_TABLES`](../../src/saas_agent/infra/database.py) 包含全部 **40 张受 RLS 保护表**（ORM 共 43 张业务表，另 3 张 `platform_users`/`refresh_tokens`/`plans` 为全局平台控制表，含 `APP_ID_RLS_TABLES` 31 张、`HYBRID_APP_ID_RLS_TABLES` 4 张、`PLATFORM_SYSTEM_RLS_TABLES` 1 张及 3 张 `DEVELOPER_WALLET_RLS_TABLES`：`developer_credit_wallets`/`developer_credit_ledger`/`developer_subscriptions`）：
   - `apps`（1 张）：按 `id = app.current_app_id` 隔离。
   - `APP_ID_RLS_TABLES`（30 张）：按 `app_id = app.current_app_id` 强制隔离（`users`、`app_api_keys`、`agents`、`agent_versions`、`agent_app_bindings`、`tool_registrations`、`conversations`、`adk_session_bindings`、`runs`、`run_events`、`memories`、`app_credentials`、`usage_records`、`audit_logs`、`adk_artifacts`、`adk_tool_credentials`、`files`、`knowledge_bases`、`knowledge_documents`、`knowledge_chunks`、`webhooks`、`webhook_deliveries`、`subscriptions`、`credit_wallets`、`credit_ledger`、`sandboxes`、`user_credit_wallets`、`user_credit_ledger`、`media_generation_tasks`、`agent_routines`）。
   - `HYBRID_APP_ID_RLS_TABLES`（3 张）：`media_models`、`media_pricing_rules`、`media_gateway_bindings`（`SELECT` 放行 `app_id IS NULL` 公共目录，写操作严格限定本 App）。
   - `PLATFORM_SYSTEM_RLS_TABLES`（1 张）：`platform_gateway_settings`（仅 `app.rls_bypass = '1'` 系统事务可读写）。
2. **强制策略与角色降权**：
   - `build_rls_setup_sql()` 创建非特权角色 `saas_app_rls`（`NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS`）。
   - 所有受控表启用 `ENABLE ROW LEVEL SECURITY` 与 `FORCE ROW LEVEL SECURITY`。
   - [`DatabaseManager.session`](../../src/saas_agent/infra/database.py) 在事务开始时执行 `SET LOCAL ROLE saas_app_rls` 并设置 `app.current_app_id` 与 `app.rls_bypass`；未传 `app_id` 且 `system=False` 时默认 fail-closed（返回 0 行 / 拒绝写入）。
3. **测试验证**：[`tests/phase3/test_p0_commercial_hardening.py::test_p0_postgresql_rls_enforced_at_database_engine_level`](../../tests/phase3/test_p0_commercial_hardening.py) 在真实 PostgreSQL 上验证了跨 App `SELECT` 不可见、跨 App `INSERT` 报错以及无上下文 `session()` fail-closed。

---

## 3. 已审计的隔离风险与当前状态

| 风险编号 | 风险描述 | 当前状态与代码依据 |
| --- | --- | --- |
| **ISO-01** | App 内权限水平/垂直越权 | **已修复**（`auth.py` `require_scopes` / `require_app_client`） |
| **ISO-02** | 受限 API Key 可绕过管理权限 | **已修复**（仅持有 `app:manage`/`*` 置 `is_app_client=True`，代理调用收敛 scopes） |
| **ISO-03** | 无 `Platform User` 归属隔离 | **已修复**（`platform_users`、`apps.owner_user_id` 与 `/v1/apps/{app_id}` 归属校验） |
| **ISO-04** | **ADK 原生 4 张表无 RLS**（`sessions`/`events`/`app_states`/`user_states`）：依赖命名空间前缀与 `GuardedSessionServiceProxy` 应用层隔离，后台任务必须避免绕过代理直接访问原生 `adk_db_service` | **中（受控架构边界）** — `session_adapter.py` 已复用主 `db_manager.engine` |
| **ISO-05** | `Memory` 写入 `agent_id` 未校验同 App 归属 | **已修复**（`UpsertMemoryRequest.agent_id` 强制 `strict_agent_check=True`，跨 App 返回 `404`） |
| **ISO-06** | 远程 MCP / OpenAPI / Webhook URL SSRF 防护 | **已修复**（`async_validate_remote_url` 统一拦截元数据与内网地址） |
| **ISO-07** | `Run` 列表查询缺乏 `(app_id, user_id)` 隔离 | **已修复**（`GET /v1/conversations/{id}/runs` 与 `GET /v1/runs` 严格按 `(app_id, user_id)` 过滤） |
