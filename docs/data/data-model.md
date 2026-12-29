# 数据模型与存储结构（Data Model）

> 本文档依据 [`src/saas_agent/domain/models.py`](../../src/saas_agent/domain/models.py)、[`src/saas_agent/infra/database.py`](../../src/saas_agent/infra/database.py)、[`alembic/versions/`](../../alembic/versions) 及 [`src/saas_agent/infra/redis_client.py`](../../src/saas_agent/infra/redis_client.py) 编写。

---

## 1. PostgreSQL 业务表清单（共 43 张：3 张平台控制表 + 40 张受 FORCE RLS 保护表）

### 平台控制面表（3 张，全局，按 `owner_user_id` / `subject_type` 隔离或只读目录）

| # | 表名 | ORM 类 | 关键约束 / 索引 | 说明 |
| --- | --- | --- | --- | --- |
| P1 | `platform_users` | `PlatformUserModel` | `email` UNIQUE、`scrypt` 密码哈希、`role` (`developer`/`superadmin`) | 开发者与超管账号表 |
| P2 | `refresh_tokens` | `RefreshTokenModel` | `token_hash` UNIQUE、`family_id`、`subject_type` (`platform`/`runtime`) | 统一 Refresh Token 旋转与复用家族吊销表（由 `DataRetentionService` 定期清理） |
| P3 | `plans` | `PlanModel` | `slug` UNIQUE、`rpm_limit`、`tpm_limit`、`storage_quota_bytes`、`monthly_credits_micros` | 平台 SaaS 套餐目录（自动种子 `free`/`pro`/`enterprise`） |

### 受 PostgreSQL FORCE RLS 保护表（40 张：`ALL_RLS_TABLES`）

- **`apps`（1 张）**：按 `id = app.current_app_id` 隔离。
- **`APP_ID_RLS_TABLES`（31 张）**：按 `app_id = app.current_app_id` 严格隔离（含 `payment_orders`）。
- **`DEVELOPER_WALLET_RLS_TABLES`（3 张）**：`developer_credit_wallets`、`developer_credit_ledger`、`developer_subscriptions`。
- **`HYBRID_APP_ID_RLS_TABLES`（4 张）**：`SELECT` 允许 `app_id IS NULL`（平台公共目录或未匹配支付回调）或本 App 行；写入/修改/删除严格限 `app_id = app.current_app_id`（含 `payment_events`）。
- **`PLATFORM_SYSTEM_RLS_TABLES`（1 张）**：仅允许 `app.rls_bypass = '1'` 系统事务读写。

| # | 表名 | ORM 类 | RLS 策略 | 关键约束 / 索引 | 说明 |
| --- | --- | --- | --- | --- | --- |
| 1 | `apps` | `AppModel` | `id` 隔离 | `slug` UNIQUE、`owner_user_id` FK | 应用隔离根与配额载体 |
| 2 | `users` | `UserModel` | `APP_ID` | `UQ(app_id, external_sub)`、`status` | 终端用户与服务账号 |
| 3 | `app_api_keys` | `AppApiKeyModel` | `APP_ID` | `key_hash` UNIQUE、`scopes` (JSONB) | SHA-256 哈希 API Key，`last_used_at` 5 分钟节流 |
| 4 | `agents` | `AgentModel` | `APP_ID` | `UQ(app_id, slug)`、`publish_status`、`version` | Agent 定义与运行配置 |
| 5 | `agent_versions` | `AgentVersionModel` | `APP_ID` | `UQ(agent_id, version)` | 不可变发布快照 |
| 6 | `agent_app_bindings` | `AgentAppBindingModel` | `APP_ID` | `UQ(app_id, agent_id)` | 跨 App 绑定与工具/配置覆盖 |
| 7 | `tool_registrations` | `ToolRegistrationModel` | `APP_ID` | `UQ(app_id, slug)`、`kind` | 独立工具/MCP/OpenAPI/Skill 注册表 |
| 8 | `conversations` | `ConversationModel` | `APP_ID` | `IDX(app_id, user_id, created_at)` | 面向用户的业务会话 |
| 9 | `adk_session_bindings` | `AdkSessionBindingModel` | `APP_ID` | `adk_session_id` UNIQUE、`IDX(app_id, conversation_id, status)` | ADK Session 归属权威映射表 |
| 10 | `runs` | `RunModel` | `APP_ID` | `uq_runs_app_user_idempotency_key`、`idx_runs_status_lease`、`idx_runs_app_created`、`idx_runs_queued_created` | 独立后台执行任务、租约与检查点 |
| 11 | `run_events` | `RunEventModel` | `APP_ID` | `UQ(run_id, seq)`、`idx_run_events_outbox_pending` | PG Transactional Outbox 官方 AG-UI 事件 |
| 12 | `memories` | `MemoryRecordModel` | `APP_ID` | `UQ(app_id, user_id, content_hash)`、FTS/trgm/`pgvector` | 长期记忆与结构化用户画像 (`user_profile`) |
| 13 | `app_credentials` | `AppCredentialModel` | `APP_ID` | `UQ(app_id, provider)`、`encrypted_api_key` | BYOK 加密密钥与 `allowed_models` |
| 14 | `usage_records` | `UsageRecordModel` | `APP_ID` | `idx_usage_records_app_created` | Token 与微美元成本计量流水 |
| 15 | `audit_logs` | `AuditLogModel` | `APP_ID` | `idx_audit_logs_app_created` | 安全、配置与沙箱操作审计日志 |
| 16 | `adk_artifacts` | `AdkArtifactModel` | `APP_ID` | `ix_adk_artifacts_lookup` | ADK `BaseArtifactService` 存储/引用 |
| 17 | `adk_tool_credentials` | `AdkToolCredentialModel` | `APP_ID` | `UQ(app_id, user_id, credential_key)`、`encrypted_credential` | ADK `BaseCredentialService` 加密凭据 |
| 18 | `files` | `FileObjectModel` | `APP_ID` | `idx_files_app_user_created`、`sha256` | 跨会话独立文件存储 |
| 19 | `knowledge_bases` | `KnowledgeBaseModel` | `APP_ID` | `idx_knowledge_bases_app_active` | RAG 知识库与 Embedding 元数据 |
| 20 | `knowledge_documents` | `KnowledgeDocumentModel` | `APP_ID` | `idx_knowledge_docs_app_kb`、`idx_knowledge_docs_owner` | 文档状态与 `visibility` (`app`/`user_private`) ACL |
| 21 | `knowledge_chunks` | `KnowledgeChunkModel` | `APP_ID` | `idx_knowledge_chunks_metadata_gin`、`idx_knowledge_chunks_doc_idx`、HNSW | 文档切片、FTS/trgm/`pgvector` 与 metadata |
| 22 | `webhooks` | `WebhookEndpointModel` | `APP_ID` | `idx_webhooks_app_active`、`encrypted_secret` | HMAC 签名 Webhook 订阅端点 |
| 23 | `webhook_deliveries` | `WebhookDeliveryModel` | `APP_ID` | `idx_webhook_deliveries_app_wh`、`idx_webhook_deliveries_pending_retry` | 投递重试状态、`next_retry_at` 与日志 |
| 24 | `subscriptions` | `SubscriptionModel` | `APP_ID` | `app_id` UNIQUE、`plan_id` FK | App 当前套餐订阅 |
| 25 | `credit_wallets` | `CreditWalletModel` | `APP_ID` | `app_id` UNIQUE、`enforce_balance` | App 积分钱包 |
| 26 | `credit_ledger` | `CreditLedgerModel` | `APP_ID` | `idx_credit_ledger_app_created` | App 积分不可变账单流水 |
| 27 | `sandboxes` | `SandboxModel` | `APP_ID` | `uq_sandboxes_active_session`、`uq_sandboxes_active_user`、`idx_sandboxes_app_status_expires` | 多租户沙箱生命周期与配额 |
| 28 | `user_credit_wallets` | `UserCreditWalletModel` | `APP_ID` | `(app_id, user_id)` UNIQUE | 终端用户 C 端积分钱包 |
| 29 | `user_credit_ledger` | `UserCreditLedgerModel` | `APP_ID` | `uq_user_credit_ledger_idem`、`idx_user_credit_ledger_app_user_created` | 终端用户积分幂等流水 |
| 30 | `media_generation_tasks` | `MediaGenerationTaskModel` | `APP_ID` | `idx_media_tasks_app_user_created`、`idx_media_tasks_status_created` | 图片/视频 LRO 生成任务与粘性路由快照 |
| 31 | `agent_routines` | `AgentRoutineModel` | `APP_ID` | `idx_agent_routines_due`、`idx_agent_routines_app_user` | 无人值守 Cron 定时任务 |
| 32 | `media_models` | `MediaModelCatalogModel` | `HYBRID` | `uq_media_models_global`、`uq_media_models_app` | 逻辑媒体模型目录（平台公共 / App 私有） |
| 33 | `media_pricing_rules` | `MediaPricingRuleModel` | `HYBRID` | `uq_media_pricing_global`、`uq_media_pricing_app` | 媒体按次/按分辨率×秒数定价规则 |
| 34 | `media_gateway_bindings` | `MediaGatewayBindingModel` | `HYBRID` | `uq_media_gateway_bindings_global_v2`、`uq_media_gateway_bindings_app_v2` | 多网关容灾绑定与 `adapter_config` |
| 35 | `platform_gateway_settings` | `PlatformGatewaySettingModel` | `SYSTEM_ONLY` | `setting_key` PK、`category`、`encrypted_value` | 平台内置网关动态加密配置 |

### ADK Runtime 自管表（4 张，由 `DatabaseSessionService` 自动建表）

- `sessions`、`events`、`app_states`、`user_states`：不含 `app_id` 列，也不受 PostgreSQL RLS 约束，通过命名空间化主键（`app_{app}_a_{agent}`、`app_{app}_u_{user}`）和 `GuardedSessionServiceProxy` 隔离。

---

## 2. 数据库迁移现状

- `alembic/versions/` 包含完整线性迁移链：`0001_initial_schema` → ... → `0026_media_gateway_failover` → `0027_p0_perf_recovery_indexes`（单一 head）。
- **生产单轨迁移**：[`docker-compose.yml`](../../docker-compose.yml) 通过独立一次性 `migrate` 服务执行 `alembic upgrade head`，主服务默认设置 `SAAS_AGENT_SCHEMA_INIT_MODE=alembic_only` 跳过启动期 DDL 竞争。仅本地开发模式（`schema_init_mode=auto`）保留 `init_database_schemas` 便于快速拉起。

---

## 3. Redis 键空间清单

| Key / Channel 模式 | 用途 | 源码位置 |
| --- | --- | --- |
| `agui:stream:run:{run_id}` | Run 官方 AG-UI 事件实时流（Stream，`maxlen=10000`） | `infra/redis_client.py` / `event_engine/event_store.py` |
| `agui:control:run:{run_id}` | 跨协程/Worker 取消 Pub/Sub 控制信道 | `infra/redis_client.py` / `worker/executor.py` |
| `agui:lease:run:{run_id}` | 分布式 Worker 租约锁 | `infra/redis_client.py` / `worker/executor.py` |
| `agui:cancel:run:{run_id}` | 快速取消标志位 | `worker/executor.py` |
| `agui:seq:run:{run_id}` | Run 序号辅助键定义 | `infra/redis_client.py` |
| `agui:run:dispatch_queue` | API 节点 → Worker 节点 FIFO Run 派发队列 | `infra/redis_client.py` / `worker/executor.py` |
| `agui:memory:ingest_queue` | 跨节点异步记忆提取 FIFO 队列 | `infra/redis_client.py` / `memory_engine/postgres_memory_service.py` |
| `agui:memory:session_cursor:{app_name}:{user_id}:{session_id}` | 增量 `add_events_to_memory` 游标 | `memory_engine/postgres_memory_service.py` |
| `agui:lock:task:{lock_name}` | 后台周期任务多实例互斥锁（`recovery_sweep`、`webhook_recovery`、`routine_tick`、`outbox_relay`、`media_task_poller`、`dream_review_sweep`、`data_retention_sweep`） | `infra/redis_client.py` / `worker/recovery.py` |
| `agui:cache:blueprint:invalidate` | 跨 Worker 蓝图缓存失效 Pub/Sub 广播 | `infra/redis_client.py` / `agent_runtime/runner/blueprint_cache.py` |
| `agui:cache:platform_gateways:reload` | 平台内置网关配置热重载 Pub/Sub 广播 | `infra/redis_client.py` / `infra/platform_gateway_config.py` |
| `agui:auth:revoked:{jti}` | 已退出 JWT `jti` 黑名单 | `api_gateway/auth.py` |
| `agui:ws:ticket:{digest}` | 短时一次性 WebSocket 鉴权 Ticket（原子 Lua GET+DEL） | `api_gateway/auth.py` |
| `agui:ratelimit:rpm:{app_id}` | App 60s 滑动窗口 RPM 计数（ZSET） | `api_gateway/rate_limit.py` |
| `agui:ratelimit:rpm:user:{app_id}:{user_id}` | 单用户 60s 滑动窗口 RPM 计数（ZSET） | `api_gateway/rate_limit.py` |
| `agui:ratelimit:tpm:{app_id}:{current_minute}` | App 每分钟 Token 计数 | `api_gateway/rate_limit.py` |
| `agui:ratelimit:auth:{action}:ip:{client_ip}` / `:id:{norm_id}` | 公开认证端点 IP / 账号滑动窗口限流 | `api_gateway/routers/platform_auth.py` |
| `agui:media_gw:cooldown:{channel_id}` | 媒体上游网关故障熔断冷却标记 | `media_engine/service.py` / `infra/platform_gateway_config.py` |
| `saas:sandbox:lock:{lock_key}` | 多 Worker 并发创建同一作用域沙箱互斥锁 | `sandbox/manager.py` |
