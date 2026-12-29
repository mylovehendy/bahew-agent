# API 完整清单（API Catalog）

> 本清单直接核对自 [`src/saas_agent/main.py`](../../src/saas_agent/main.py) 挂载的所有路由与各 Router 源码（共 **133 个 HTTP 端点 + 1 个 WebSocket 端点**）。
> 鉴权列标注为：**[实际源码鉴权]**（若存在缺口会加注说明）。

---

## 1. 基础设施、公开首页与管理后台

| Method | Path | Handler | 实际鉴权 | 响应模型 / 说明 |
| --- | --- | --- | --- | --- |
| `GET` | `/healthz` | `main.healthz` | 无 | `{"status": "ok"}` 存活探针 |
| `GET` | `/readyz` | `main.readyz` | 无 | 检查 PostgreSQL 与 Redis 连通性（200 / 503） |
| `GET` | `/metrics` | `usage.prometheus_metrics` | 无（生产可配 Bearer） | Prometheus 文本指标 |
| `GET` | `/` | `landing.landing_page` | 无 | 公开欢迎首页 HTML（`include_in_schema=False`） |
| `GET` | `/index.html` | `landing.landing_page` | 无 | 公开欢迎首页 HTML（`include_in_schema=False`） |
| `GET` | `/admin/` | `admin_ui.serve_admin_spa` | 无（SPA 内需平台登录） | Refine 管理后台 SPA 静态资源托管（`include_in_schema=False`） |

---

## 1.5 平台开发者认证（`routers/platform_auth.py`）

| Method | Path | Handler | 实际鉴权 | 请求 / 响应模型 |
| --- | --- | --- | --- | --- |
| `POST` | `/v1/platform/auth/register` | `platform_auth.register_platform_user` | 无 | `PlatformRegisterRequest` → `PlatformAuthTokenResponse` (201) |
| `POST` | `/v1/platform/auth/login` | `platform_auth.login_platform_user` | 无 | `PlatformLoginRequest` → `PlatformAuthTokenResponse` |
| `POST` | `/v1/platform/auth/refresh` | `platform_auth.refresh_platform_token` | 无（校验 Refresh Token） | `PlatformRefreshRequest` → `PlatformAuthTokenResponse` |
| `POST` | `/v1/platform/auth/logout` | `platform_auth.logout_platform_user` | `get_current_platform_user` | `PlatformLogoutRequest?` → 204 |
| `GET` | `/v1/platform/auth/me` | `platform_auth.get_my_platform_profile` | `get_current_platform_user` | `PlatformUserResponse` |
| `POST` | `/v1/platform/auth/verify-email` | `platform_auth.verify_platform_email` | 无（校验 Email Token） | `VerifyEmailRequest` → `PlatformUserResponse` |
| `POST` | `/v1/platform/auth/password-reset/request` | `platform_auth.request_platform_password_reset` | 无 | `PasswordResetRequestBody` → `PasswordResetRequestResponse` (202) |
| `POST` | `/v1/platform/auth/password-reset/confirm` | `platform_auth.confirm_platform_password_reset` | 无（校验 Reset Token） | `PasswordResetConfirmRequest` → 204 |

---

## 2. 应用、终端用户与 API Key 管理（`routers/apps.py` & `routers/users.py`）

| Method | Path | Handler | 实际鉴权 | 请求 / 响应模型 |
| --- | --- | --- | --- | --- |
| `POST` | `/v1/apps` | `apps.create_app` | `authorize_app_creation` (`PlatformUser` JWT 或 `X-Platform-Admin-Key`) | `CreateAppRequest` → `AppBootstrapResponse` (201) |
| `GET` | `/v1/apps` | `apps.list_my_platform_apps` | `get_current_platform_user` | `list[AppSummaryResponse]` |
| `GET` | `/v1/apps/{app_id}` | `apps.get_owned_app_detail` | `get_current_platform_user` | `AppSummaryResponse` |
| `PATCH` | `/v1/apps/{app_id}` | `apps.update_owned_app` | `get_current_platform_user` | `UpdateAppRequest` → `AppSummaryResponse` |
| `DELETE` | `/v1/apps/{app_id}` | `apps.delete_owned_app` | `get_current_platform_user` | 软删除 `status='deleted'` → 204 |
| `POST` | `/v1/apps/{app_id}/token` | `apps.issue_owned_app_management_token` | `get_current_platform_user` | 签发 `app:manage` 管理 JWT → `UserTokenResponse` |
| `GET` | `/v1/apps/me` | `apps.get_my_app` | `get_current_principal` | 当前 App 信息与配额（dict） |
| `POST` | `/v1/auth/refresh` | `users.refresh_runtime_token` | 无（校验 `rt_user_*`） | `RuntimeRefreshRequest` → `UserTokenResponse` |
| `POST` | `/v1/auth/logout` | `users.logout_runtime_user` | `get_current_principal` | `RuntimeLogoutRequest?` → 204 |
| `POST` | `/v1/apps/users` | `apps.create_app_user` | `require_app_client` | `CreateUserRequest` → `UserResponse` (201，含初始 JWT) |
| `GET` | `/v1/apps/users` | `apps.list_app_users` | `require_app_client` | 支持 `status`、`external_sub`、`q`、`limit`、`offset` → `list[UserResponse]` |
| `POST` | `/v1/apps/users/exchange-token` | `apps.exchange_app_user_token` | `require_app_client` | `ExchangeUserTokenRequest` → `ExchangeUserTokenResponse` |
| `GET` | `/v1/apps/users/{user_id}` | `apps.get_app_user` | `require_app_client` | `UserResponse` |
| `PATCH` | `/v1/apps/users/{user_id}` | `apps.update_app_user` | `require_app_client` | `UpdateUserRequest` → `UserResponse` |
| `DELETE` | `/v1/apps/users/{user_id}` | `apps.deactivate_app_user` | `require_app_client` | 软禁用 `status='disabled'` → 204 |
| `POST` | `/v1/apps/users/{user_id}/token` | `apps.issue_app_user_token` | `require_app_client` | `IssueTokenRequest?` → `UserTokenResponse` |
| `POST` | `/v1/apps/api-keys` | `apps.create_app_api_key` | `require_app_client` | `CreateApiKeyRequest` → `ApiKeyResponse` (201，返回一次明文 Key) |
| `GET` | `/v1/apps/api-keys` | `apps.list_app_api_keys` | `require_app_client` | `list[ApiKeySummary]` |
| `DELETE` | `/v1/apps/api-keys/{key_id}` | `apps.revoke_app_api_key` | `require_app_client` | 软吊销 `is_active=False` → 204 |
| `POST` | `/v1/apps/api-keys/{key_id}/rotate` | `apps.rotate_app_api_key` | `require_app_client` | `RotateApiKeyRequest?` → `ApiKeyResponse` (201) |
| `GET` | `/v1/users/me` | `users.get_my_profile` | `get_current_principal` | `UserProfileResponse` |
| `PATCH` | `/v1/users/me` | `users.update_my_profile` | `get_current_principal` | `UpdateMyProfileRequest` → `UserProfileResponse` |
| `POST` | `/v1/users/me/token` | `users.refresh_my_token` | `get_current_principal` | `IssueTokenRequest?` → `UserTokenResponse` |
| `GET` | `/v1/users/me/usage` | `users.get_my_usage_summary` | `get_current_principal` | `UserUsageSummaryResponse` |
| `GET` | `/v1/users/me/usage/records` | `users.list_my_usage_records` | `get_current_principal` | `list[UserUsageRecordItem]` |

---

## 3. Agent 注册、能力、A2A、MCP 与评估优化（`routers/agents.py`）

| Method | Path | Handler | 实际鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| `POST` | `/v1/agents` | `agents.create_agent` | `require_scopes("agents:write")` | `CreateAgentRequest` → `AgentResponse` (201) |
| `GET` | `/v1/agents` | `agents.list_agents` | `require_scopes("agents:read")` | `list[AgentResponse]`（仅 `is_active=True`） |
| `GET` | `/v1/agents/{agent_id}` | `agents.get_agent` | `require_scopes("agents:read")` | `AgentResponse` |
| `PATCH` | `/v1/agents/{agent_id}` | `agents.update_agent` | `require_scopes("agents:write")` | `UpdateAgentRequest` → `AgentResponse`（原地 `version += 1`） |
| `DELETE` | `/v1/agents/{agent_id}` | `agents.delete_agent` | `require_scopes("agents:write")` | 软删除/归档 Agent（204） |
| `POST` | `/v1/agents/{agent_id}/publish` | `agents.publish_agent` | `require_scopes("agents:write")` | 生成不可变 `AgentVersionModel` 快照并设为 `published` |
| `GET` | `/v1/agents/{agent_id}/versions` | `agents.list_agent_versions` | `require_scopes("agents:read")` | 列出不可变版本历史 |
| `POST` | `/v1/apps/{app_id}/agents/{agent_id}/bind` | `apps.bind_agent_to_app` | `get_current_platform_user` | 绑定开发者名下可复用 Agent 至指定 App（含工具/配置覆盖） |
| `GET` | `/v1/apps/{app_id}/agents` | `apps.list_app_bound_agents` | `get_current_platform_user` | 列出指定 App 绑定的 Agent |
| `DELETE` | `/v1/apps/{app_id}/agents/{agent_id}/bind` | `apps.unbind_agent_from_app` | `get_current_platform_user` | 解绑 Agent（204） |
| `GET` | `/v1/apps/me/agents` | `apps.list_current_app_available_agents` | `get_current_principal` | 列出当前 App 自身及已绑定的全部可用 Agent |
| `POST` | `/v1/tools` | `tools.create_tool` | `require_scopes("agents:write")` | 注册可复用 Tool / MCP / Skill / OpenAPI（含 SSRF 校验，201） |
| `GET` | `/v1/tools` | `tools.list_tools` | `require_scopes("agents:read")` | 列出 App 注册工具 |
| `GET` | `/v1/tools/{tool_id}` | `tools.get_tool` | `require_scopes("agents:read")` | 工具详情 |
| `PATCH` | `/v1/tools/{tool_id}` | `tools.update_tool` | `require_scopes("agents:write")` | 更新工具配置或启停状态 |
| `DELETE` | `/v1/tools/{tool_id}` | `tools.delete_tool` | `require_scopes("agents:write")` | 删除注册工具（204） |
| `GET` | `/v1/agents/{agent_id}/capabilities` | `agents.get_agent_capabilities` | `require_scopes("agents:read")` | 自定义运行时能力摘要（dict） |
| `GET` | `/v1/agents/{agent_id}/agent-card` | `agents.get_agent_a2a_card` | `require_scopes("agents:read")` | A2A Agent Card JSON |
| `GET` | `/v1/agents/{agent_id}/.well-known/agent-card.json` | `agents.get_agent_a2a_card` | `require_scopes("agents:read")` | 同上（标准 well-known 路径） |
| `GET` | `/v1/agents/{agent_id}/mcp-server` | `agents.inspect_agent_mcp_server` | `require_scopes("agents:read")` | ADK `to_mcp_server` 导出工具列表元信息 |
| `POST` | `/v1/agents/{agent_id}/a2a` | `agents.a2a_jsonrpc_endpoint` | `require_scopes("agents:read")` | A2A JSON-RPC 2.0（`message/send`, `message/stream`, `tasks/get`, `tasks/cancel`） |
| `POST` | `/v1/agents/{agent_id}/evaluate` | `agents.evaluate_agent_with_adk_local_eval_service` | `require_scopes("agents:write")` | ADK `LocalEvalService` 评估 |
| `POST` | `/v1/agents/{agent_id}/optimize` | `agents.optimize_agent_endpoint` | `require_scopes("agents:write")` | ADK `GridSearchAgentOptimizer` / `SimplePromptOptimizer` |

---

## 4. AG-UI 官方协议端点（`routers/agui.py`）

| Method | Path | Handler | 实际鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| `POST` | `/v1/agents/{agent_id}/agui` | `agui.run_agent_agui` | `get_current_principal` | 接收官方 `RunAgentInput`，自动映射/创建会话并返回 AG-UI SSE 流 |
| `GET` | `/v1/agents/{agent_id}/agui/capabilities` | `agui.get_agent_agui_capabilities` | `get_current_principal` | 返回 `ag_ui.core.capabilities.AgentCapabilities` JSON |
| `POST` | `/v1/conversations/{conversation_id}/agui` | `agui.run_conversation_agui` | `get_current_principal` | 指定既有会话，接收 `RunAgentInput` 并返回 AG-UI SSE 流 |

---

## 5. Conversation、ADK Session 与 Artifacts（`routers/conversations.py`）

| Method | Path | Handler | 实际鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| `POST` | `/v1/conversations` | `conversations.create_conversation` | `get_current_principal` | `CreateConversationRequest` → `ConversationResponse` (201) |
| `GET` | `/v1/conversations` | `conversations.list_conversations` | `get_current_principal` | 列出当前用户的非删除会话（默认上限 50） |
| `GET` | `/v1/conversations/{conversation_id}` | `conversations.get_conversation` | `get_current_principal` | `ConversationResponse` |
| `PATCH` | `/v1/conversations/{conversation_id}` | `conversations.update_conversation` | `get_current_principal` | 更新会话标题或归档状态（`active`/`archived`） |
| `DELETE` | `/v1/conversations/{conversation_id}` | `conversations.delete_conversation` | `get_current_principal` | 软删除会话（204） |
| `GET` | `/v1/conversations/{conversation_id}/messages` | `conversations.list_conversation_messages` | `get_current_principal` | 仅返回标准化对话消息列表 |
| `POST` | `/v1/conversations/{conversation_id}/rotate-session` | `conversations.rotate_adk_session` | `get_current_principal` | 轮换底层 ADK Session，保留 `conversation_id` |
| `GET` | `/v1/conversations/{conversation_id}/adk-sessions` | `conversations.list_conversation_adk_sessions` | `get_current_principal` | `list[AdkSessionBindingResponse]` |
| `GET` | `/v1/conversations/{conversation_id}/state` | `conversations.get_conversation_adk_state` | `get_current_principal` | 返回公开 `state`、`user_state` 与 `adk_events_to_messages` 消息历史 |
| `POST` | `/v1/conversations/{conversation_id}/rewind` | `conversations.rewind_conversation_session` | `get_current_principal` | 调用 ADK `Runner.rewind_async` 回滚到指定 invocation 之前 |
| `POST` | `/v1/conversations/{conversation_id}/artifacts` | `conversations.save_conversation_artifact` | `get_current_principal` | 保存会话/用户级 Artifact（201） |
| `GET` | `/v1/conversations/{conversation_id}/artifacts` | `conversations.list_conversation_artifacts` | `get_current_principal` | `list[str]`（Artifact 键列表） |
| `GET` | `/v1/conversations/{conversation_id}/artifacts/{filename:path}/versions` | `conversations.list_conversation_artifact_versions` | `get_current_principal` | `list[ArtifactVersionInfoResponse]` |
| `GET` | `/v1/conversations/{conversation_id}/artifacts/{filename:path}` | `conversations.get_conversation_artifact` | `get_current_principal` | `ArtifactDetailResponse`（含可选 `?version=`） |
| `DELETE` | `/v1/conversations/{conversation_id}/artifacts/{filename:path}` | `conversations.delete_conversation_artifact` | `get_current_principal` | 删除 Artifact 所有版本（204） |

---

## 6. Run 生命周期与事件流（`routers/runs.py` & `routers/ws.py`）

| Method | Path | Handler | 实际鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| `POST` | `/v1/conversations/{conversation_id}/runs` | `runs.create_and_start_run` | `get_current_principal` | 支持 `Idempotency-Key`；`?stream=true` 返回 SSE，否则返回 202 `RunResponse` |
| `GET` | `/v1/conversations/{conversation_id}/runs` | `runs.list_conversation_runs` | `get_current_principal` | 列出会话下全部 Run |
| `GET` | `/v1/runs` | `runs.list_my_runs` | `get_current_principal` | 列出当前用户的 Run（支持 `?status=paused` 等过滤） |
| `GET` | `/v1/runs/{run_id}` | `runs.get_run_status` | `get_current_principal` | `RunResponse` |
| `GET` | `/v1/runs/{run_id}/events` | `runs.stream_or_reconnect_run_events` | `get_current_principal` | AG-UI SSE 订阅/重放（支持 `Last-Event-ID` 与 `?after_seq=`） |
| `GET` | `/v1/runs/{run_id}/events/history` | `runs.get_run_event_history` | `get_current_principal` | 从 PG `run_events` 拉取 `seq > after_seq` JSON 列表 |
| `GET` | `/v1/runs/{run_id}/steps` | `runs.get_run_execution_steps` | `get_current_principal` | 聚合 Run 执行步骤、Tool Call 耗时与用量摘要 |
| `POST` | `/v1/runs/{run_id}/cancel` | `runs.cancel_run` | `get_current_principal` | 原子取消并发布 `RUN_FINISHED(cancelled)` |
| `POST` | `/v1/runs/{run_id}/resume` | `runs.resume_paused_run` | `get_current_principal` | 支持 `Idempotency-Key`；恢复 `paused`（HITL）或可恢复 `failed` Run |
| `WS` | `/v1/ws/conversations/{conversation_id}` | `ws.websocket_conversation_endpoint` | `_authenticate_websocket` | 支持 `start_run` / `subscribe_run` / `cancel_run` / `resume_run` / `live_start` / `live_input` / `live_stop` |

---

## 7. 长期记忆、BYOK 凭据与用量（`routers/memories.py`, `credentials.py`, `usage.py`）

| Method | Path | Handler | 实际鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| `POST` | `/v1/memories` | `memories.create_or_dedup_memory` | `get_current_principal` | `UpsertMemoryRequest` → `MemoryItemResponse` (201，按内容哈希去重) |
| `GET` | `/v1/memories` | `memories.list_memories` | `get_current_principal` | 按 `(app_id, user_id)` 列出记忆，支持 `?category=` & `?limit=` |
| `POST` | `/v1/memories/search` | `memories.search_memories` | `get_current_principal` | 向量余弦 + 词法 + 时间衰减混合检索 |
| `POST` | `/v1/memories/merge` | `memories.merge_memories` | `get_current_principal` | 合并多条用户记忆为单一去重记忆 |
| `PUT` | `/v1/memories/{memory_id}` | `memories.update_memory` | `get_current_principal` | 更新记忆内容与向量 |
| `DELETE` | `/v1/memories/{memory_id}` | `memories.delete_memory` | `get_current_principal` | 204 |
| `POST` | `/v1/knowledge-bases` | `knowledge.create_knowledge_base` | `require_scopes("agents:write")` | 创建 App 知识库（201） |
| `GET` | `/v1/knowledge-bases` | `knowledge.list_knowledge_bases` | `get_current_principal` | 列出知识库 |
| `GET` | `/v1/knowledge-bases/{kb_id}` | `knowledge.get_knowledge_base` | `get_current_principal` | 知识库详情 |
| `DELETE` | `/v1/knowledge-bases/{kb_id}` | `knowledge.delete_knowledge_base` | `require_scopes("agents:write")` | 删除知识库（204） |
| `POST` | `/v1/knowledge-bases/{kb_id}/documents` | `knowledge.ingest_knowledge_document` | `require_scopes("agents:write")` | 文本/已上传文件切块向量化入库（201） |
| `GET` | `/v1/knowledge-bases/{kb_id}/documents` | `knowledge.list_knowledge_documents` | `get_current_principal` | 列出知识库文档 |
| `DELETE` | `/v1/knowledge-bases/{kb_id}/documents/{document_id}` | `knowledge.delete_knowledge_document` | `require_scopes("agents:write")` | 删除文档（204） |
| `POST` | `/v1/knowledge-bases/{kb_id}/search` | `knowledge.search_knowledge_base` | `get_current_principal` | 混合 RAG 向量检索 |
| `POST` | `/v1/files` | `files.upload_file` | `get_current_principal` | `multipart/form-data` 上传文件（201） |
| `GET` | `/v1/files` | `files.list_files` | `get_current_principal` | 列出用户/应用文件 |
| `GET` | `/v1/files/{file_id}` | `files.get_file_metadata` | `get_current_principal` | 文件元信息 |
| `GET` | `/v1/files/{file_id}/content` | `files.download_file_content` | `get_current_principal` | 原始二进制内容下载 |
| `DELETE` | `/v1/files/{file_id}` | `files.delete_file` | `get_current_principal` | 删除文件及底层存储（204） |
| `GET` | `/v1/models` | `models.list_available_models` | `get_current_principal` | 支持的 Model Provider 目录与 BYOK 限制 |
| `POST` | `/v1/webhooks` | `webhooks.create_webhook` | `require_app_client` | 创建 Webhook 订阅端点并一次返回签名密钥（201） |
| `GET` | `/v1/webhooks` | `webhooks.list_webhooks` | `require_app_client` | 列出 Webhook 端点 |
| `GET` | `/v1/webhooks/{webhook_id}` | `webhooks.get_webhook` | `require_app_client` | Webhook 详情 |
| `PATCH` | `/v1/webhooks/{webhook_id}` | `webhooks.update_webhook` | `require_app_client` | 更新订阅事件、URL 或启停状态 |
| `DELETE` | `/v1/webhooks/{webhook_id}` | `webhooks.delete_webhook` | `require_app_client` | 删除 Webhook（204） |
| `GET` | `/v1/webhooks/{webhook_id}/deliveries` | `webhooks.list_webhook_deliveries` | `require_app_client` | 查询投递历史与失败状态 |
| `POST` | `/v1/webhooks/{webhook_id}/test` | `webhooks.test_webhook_delivery` | `require_app_client` | 同步发送带签名的测试 Webhook |
| `POST` | `/v1/credentials` | `credentials.upsert_app_credential` | `require_app_client` | 加密写入 App BYOK 密钥（201） |
| `GET` | `/v1/credentials` | `credentials.list_app_credentials` | `require_app_client` | 返回脱敏 `masked_api_key` 列表 |
| `DELETE` | `/v1/credentials/{provider}` | `credentials.delete_app_credential` | `require_app_client` | 删除指定 Provider 凭据（204） |
| `GET` | `/v1/usage/summary` | `usage.get_app_usage_summary` | `require_app_client` | App 级 Token 与费用汇总 |
| `GET` | `/v1/usage/records` | `usage.list_app_usage_records` | `require_app_client` | App 级最近 100 条用量流水 |
| `GET` | `/v1/usage/analytics` | `usage.get_app_usage_analytics` | `require_app_client` | 按 `day`/`agent`/`model` 聚合用量、Tool Call 与存储统计 |
| `GET` | `/v1/audit-logs` | `usage.list_app_audit_logs` | `require_app_client` | App 级安全与配置审计流水（支持 `action`/`resource_type`/分页） |

---

## 8. 计费订阅与开发者多 App 控制台（`routers/billing.py` & `routers/dashboard.py`）

| Method | Path | Handler | 实际鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| `GET` | `/v1/billing/plans` | `billing.list_billing_plans` | 无 | 列出有效套餐（自动种子 `free`/`pro`/`enterprise`） |
| `POST` | `/v1/platform/plans` | `billing.create_custom_plan` | `authorize_app_creation` | 创建自定义 SaaS 套餐（201） |
| `GET` | `/v1/billing/subscription` | `billing.get_app_subscription` | `require_app_client` | 当前 App 订阅信息（未订阅时返回 null） |
| `POST` | `/v1/billing/subscription` | `billing.subscribe_or_change_plan` | `require_app_client` | 切换套餐并同步配额，同时入账 `套餐价格 + 额外赠送额度` |
| `GET` | `/v1/billing/wallet` | `billing.get_app_wallet` | `require_app_client` | 积分钱包余额 |
| `PATCH` | `/v1/billing/wallet` | `billing.update_app_wallet` | `require_app_client` | 配置 `enforce_balance` 开关 |
| `POST` | `/v1/billing/wallet/topup` | `billing.topup_app_wallet` | `require_app_client` | 原子充值并记录流水 |
| `GET` | `/v1/billing/ledger` | `billing.list_wallet_ledger` | `require_app_client` | 钱包充值与 Run 扣费流水 |
| `GET` | `/v1/platform/dashboard/overview` | `dashboard.get_developer_dashboard_overview` | `get_current_platform_user` | 开发者名下全 App 用量、错误率与存储总览 |
| `GET` | `/v1/platform/dashboard/apps/{app_id}/analytics` | `dashboard.get_owned_app_analytics` | `get_current_platform_user` | 单 App 延迟、错误率与每日用量趋势 |
| `GET` | `/v1/platform/dashboard/runs` | `dashboard.list_developer_runs` | `get_current_platform_user` | 跨 App 最近/运行中 Run 监控 |
