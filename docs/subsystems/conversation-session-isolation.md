# Conversation 与 ADK Session 绑定、应用隔离

> 源码：`src/saas_agent/agent_runtime/session_adapter.py`、`src/saas_agent/api_gateway/routers/conversations.py`

## 职责与边界

- **负责**：
  - 将面向客户端的业务实体 `Conversation` 与底层 Google ADK 执行上下文 `ADK Session` 完全解耦，支持在不改变 `conversation_id` 的前提下轮换或压缩底层会话。
  - 通过命名空间化主键（[`format_adk_app_name`](../../src/saas_agent/agent_runtime/session_adapter.py)、[`format_adk_user_id`](../../src/saas_agent/agent_runtime/session_adapter.py)）与 [`GuardedSessionServiceProxy`](../../src/saas_agent/agent_runtime/session_adapter.py) 强制隔离 ADK 原生表（`sessions`、`events`、`app_states`、`user_states`）。
  - 提供面向 MCP 与 A2A 的受限会话服务包装器（[`AppBoundMcpSessionService`](../../src/saas_agent/agent_runtime/session_adapter.py)、[`AppBoundA2aSessionService`](../../src/saas_agent/agent_runtime/session_adapter.py)）。
  - 暴露会话 CRUD、消息列表、会话轮换、ADK 会话列表、白名单状态读取、回溯（`rewind`）以及会话级 Artifact REST 管理接口。
- **不负责**：
  - 后台 `Run` 状态机、租约心跳与事件流持久化（见 [run-execution-recovery.md](run-execution-recovery.md) 与 [agui-event-engine.md](agui-event-engine.md)）。
  - 跨会话长期记忆存储与检索（见 [knowledge-files-webhooks.md](knowledge-files-webhooks.md)）。

## 数据归属与事实来源

- **PostgreSQL 权威表**：
  - `conversations`（`APP_ID_RLS_TABLES`，受 `FORCE RLS` 保护）：保存 `app_id`、`user_id`、`agent_id`、`active_adk_session_id`、`status` 与 `last_message_at`。
  - `adk_session_bindings`（`APP_ID_RLS_TABLES`，受 `FORCE RLS` 保护）：服务端唯一权威映射表，记录 `adk_session_id`、`adk_app_name`、`adk_user_id` 与所属 `(app_id, user_id, conversation_id)`。
- **ADK 自管表（4 张，无 `app_id` 列）**：`sessions`、`events`、`app_states`、`user_states`，由 `AppScopedSessionAdapter` 复用主数据库引擎 `db_manager.engine` 管理，并通过 `adk_app_name = app_{app_id.hex}_a_{agent_id.hex}`、`adk_user_id = app_{app_id.hex}_u_{user_id.hex}` 与代理拦截强隔离。

## 主要运行路径

1. **创建与获取绑定**：[`AppScopedSessionAdapter`](../../src/saas_agent/agent_runtime/session_adapter.py) 在事务内创建/查找 `adk_session_bindings` 并确保 ADK `Session` 存在；`ensure_session_for_conversation(..., force_rotate=True)` 用于轮换会话，原会话保留供审计追溯。
2. **代理隔离守卫**：每次执行构建单次作用域的 `GuardedSessionServiceProxy(binding)`，拦截 `create_session`、`get_session`、`list_sessions`、`delete_session`、`append_event` 与 `get_user_state`（`_AppScopedSessionProxy` 同步实现 `get_user_state`），拒绝任何跨 App / 跨 User / 跨 Session 操作；`create_session` 遇 `AlreadyExistsError` 自动幂等回查；非幂等的 `append_event`/`append_events` 不再经 `retry_on_disconnect` 重试，避免断线半提交导致重复写入。FastAPI 全局异常处理器及 `RuntimeError.__cause__` 链将 ADK `AlreadyExistsError`/`StaleSessionError` 映射为 `409`、`NotFoundError`/`SessionNotFoundError`/`InvocationNotFoundError` 映射为 `404`、`InputValidationError` 映射为 `400`、`SessionPersistenceError` 映射为 `503`。
   - `RunEventBatchPublisher` 严格在 PostgreSQL Outbox 提交成功后才向 Redis Streams 推送，消除未提交幽灵事件。
3. **REST 端点（[`conversations.py`](../../src/saas_agent/api_gateway/routers/conversations.py)）**：
   - `POST/GET /v1/conversations`、`GET/PATCH/DELETE /v1/conversations/{conversation_id}`：按 `(app_id, user_id)` 隔离；删除/归档时同步清理关联沙箱。
   - `POST /v1/conversations/{conversation_id}/rotate-session`：轮换前触发长期记忆异步摄取，再绑定新 ADK Session。
   - `GET /v1/conversations/{conversation_id}/adk-sessions` 与 `GET /v1/conversations/{conversation_id}/messages`：查询绑定历史与可读消息（自动经 `strip_a2ui_tags` 清理残留内联标签）。
   - `GET /v1/conversations/{conversation_id}/state`：经 `is_internal_state_key` 白名单过滤 `state` 与 `user_state`，并附带 `compaction_count` 与 `compactions` 范围元数据。
   - `POST /v1/conversations/{conversation_id}/rewind`：回溯至指定历史事件；若会话仍存在活跃 Run 则返回 `409 Conflict`。
   - `POST/GET/DELETE /v1/conversations/{conversation_id}/artifacts*`：代理会话级 ADK `BaseArtifactService`（详见 [artifacts-credentials.md](artifacts-credentials.md)）。

## 重要约束与失败行为

- 跨 App 或跨 User 访问 `conversation_id` 一律返回 `404`。
- 存在 `queued` / `running` Run 时执行 `/rewind` 返回 `409 ConflictError`。
- 存在性探测与纯状态读取使用 `GetSessionConfig(num_recent_events=0)` 跳过历史事件拉取。

## 验证命令与测试覆盖

```powershell
.venv\Scripts\python.exe -m pytest -o "pythonpath=src" tests/mvp/test_tenancy_and_entities.py tests/phase3/test_p0c_entity_lifecycles_and_tools.py tests/phase3/test_adk_docs_audit_fixes.py -v
```
