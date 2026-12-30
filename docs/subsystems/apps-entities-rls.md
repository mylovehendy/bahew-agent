# 应用、用户、API Key 与七大核心实体（含 PostgreSQL RLS）

## 职责与边界

- **负责**：
  - 平台开发者用户（`platform_users`）与刷新令牌（`refresh_tokens`）及七大核心实体（`App`、`User`、`Agent`、`Conversation`、`AdkSessionBinding`、`Run`、`RunEvent`）和扩展表（`AgentVersion`、`AgentAppBinding`、`ToolRegistration`、`AppApiKey`、`MemoryRecord`、`AppCredential`、`UsageRecord`、`AuditLog`、`AdkArtifact`、`AdkToolCredential`）的 ORM 定义与仓储访问。
  - 接入应用注册与多 App 管理（`POST /v1/apps`、`GET /v1/apps`、`GET/PATCH/DELETE /v1/apps/{app_id}`、`POST /v1/apps/{app_id}/token`、`GET /v1/apps/me`、`POST/GET/DELETE /v1/apps/{app_id}/agents*`）；其中 `role="superadmin"` 的超级管理员可跨全部开发者与引导 App 查看、修改、停用、签发管理令牌及管理全平台 `platform_users`（`GET/POST/PATCH /v1/platform/admin/users`）。
  - 终端用户自助接口（`GET /v1/users/me`、`PATCH /v1/users/me`、`POST /v1/users/me/token`、`GET /v1/users/me/usage`、`GET /v1/users/me/usage/records`）。
  - 应用级用户生命周期管理（`POST /v1/apps/users`、`GET /v1/apps/users`、`GET /v1/apps/users/{user_id}`、`PATCH /v1/apps/users/{user_id}`、`DELETE /v1/apps/users/{user_id}`、`POST /v1/apps/users/{user_id}/token`、`POST /v1/apps/users/exchange-token`）。
  - 应用 API Key 生命周期管理（`POST /v1/apps/api-keys`、`GET /v1/apps/api-keys`、`DELETE /v1/apps/api-keys/{key_id}`、`POST /v1/apps/api-keys/{key_id}/rotate`）。
  - 声明式应用蓝图导出与事务幂等应用（[`blueprints.py`](../../src/saas_agent/api_gateway/routers/blueprints.py)：`GET /v1/apps/me/blueprint`、`POST /v1/apps/me/blueprint/apply`），仅允许受信任 App 后端凭据（`require_app_client` + `agents:read` / `agents:write`）调用，严禁终端用户 JWT 与代理请求头；在单 PostgreSQL 事务（RLS 隔离）内统一校验并按幂等键 upsert 知识库（含内联文档与 `ref:` 别名解析）、工具（复用 `_validate_tool_config` SSRF/OpenAPI/Skill/Builtin 校验）、多 Agent 编排（复用 `resolve_agent_preset` / `validate_agent_config_payload` / `resolve_app_default_model`，支持软删除 slug 复活与自动发布）与定时任务 Routine（支持 `dry_run: true` 零写入预检）。
  - 数据库引擎级 PostgreSQL Row-Level Security（RLS）策略强制隔离。
- **不负责**：
  - 请求级身份解析与配额计数（见 [API 网关、认证、限流与配额](api-gateway-auth-quotas.md)）。

## 数据归属与事实来源

- **权威存储**：PostgreSQL（ORM 定义于 [`domain/models.py`](../../src/saas_agent/domain/models.py)，共 **43 张业务表**：3 张全局平台控制表 `platform_users`/`refresh_tokens`/`plans` + **40 张 `ALL_RLS_TABLES`**：`apps` + 31 张 `APP_ID_RLS_TABLES` + 4 张 `HYBRID_APP_ID_RLS_TABLES` + 1 张 `PLATFORM_SYSTEM_RLS_TABLES` + 3 张 `DEVELOPER_WALLET_RLS_TABLES`；迁移位于 `alembic/versions/0001`..`0030`）。
- **双重应用隔离（应用层 + 数据库 RLS）**：
  1. 应用层：[`domain/repositories.py`](../../src/saas_agent/domain/repositories.py) 所有查询显式携带 `app_id` 过滤条件。
  2. 数据库引擎层：[`infra/database.py`](../../src/saas_agent/infra/database.py) 中的 `build_rls_setup_sql()` 在全部应用表（`ALL_RLS_TABLES`，含 `sandboxes`）上启用 `ENABLE ROW LEVEL SECURITY` 与 `FORCE ROW LEVEL SECURITY`，并建立 `app_isolation_policy`。
  3. 事务角色降权：[`DatabaseManager.session`](../../src/saas_agent/infra/database.py) 在事务内执行 `SET LOCAL ROLE saas_app_rls`（`NOSUPERUSER NOBYPASSRLS`）并设置 `app.current_app_id` 与 `app.rls_bypass`；即使底层连接池使用 `postgres` 超级用户连接，事务内查询与写入同样受 RLS 策略强制约束。

## 主要运行路径

1. **应用注册（App Bootstrap）**：平台管理员携带 `X-Platform-Admin-Key` 或平台开发者 JWT 调用 [`create_app`](../../src/saas_agent/api_gateway/routers/apps.py)，在 `db_manager.session(system=True)` 下创建 `AppModel`、默认服务 `UserModel`、默认 `AppApiKeyModel`（`sk-app-*`）并返回管理 JWT（含 `app:manage` scope）。普通开发者自助建 App 的初始配额会被封顶在默认安全上限（`rpm<=120`、`tpm<=200000`、`max_concurrent_runs<=10`）；开启严格支付校验时同步初始化 `credit_wallets(balance_micros=0, enforce_balance=True)`。
   - **应用配额保护（`PATCH /v1/apps/{app_id}`）**：普通开发者仅允许修改名称、状态及非保留业务配置（如校验合法的 `credit_deduction_scope` / `default_user_signup_credits` / `cors_allow_origins` / `cors_allow_localhost`，后两者保存并提交后自动触发 [`DynamicCorsManager.reload_and_broadcast`](../../src/saas_agent/api_gateway/cors.py) 热生效）；尝试修改 `rpm_limit`/`tpm_limit`/`max_concurrent_runs` 或 `settings` 中的平台配额保留键（`storage_quota_bytes`、`monthly_token_limit`、`topup_requires_app_balance`）将返回 `403 PermissionDeniedError`，仅平台超管或订阅套餐同步流程可修改。
2. **用户管理**（需应用级凭证 [`require_app_client`](../../src/saas_agent/api_gateway/auth.py)）：
   - 取消 B2B 组织内 `admin`/`member` 角色层级与“最后一个管理员”锁定；接入 App 可直接为自身业务用户做增删改查。
   - 创建/列出（支持 `status`、`external_sub`、`q` 搜索与 `limit`/`offset` 分页）/查询单个用户（`GET /v1/apps/users/{user_id}`）。
   - 更新用户 `display_name`、`email`（显式传 `null` 可清空）与 `status`（`active` / `disabled`）。
   - 软禁用用户（`DELETE /v1/apps/users/{user_id}`）：幂等置为 `status='disabled'` 并返回 `204`，保留会话与用量审计记录而不级联物理删除。
   - 签发与换取用户 JWT：[`issue_app_user_token`](../../src/saas_agent/api_gateway/routers/apps.py) 为已存在且活跃的用户签发终端用户 JWT；[`exchange_app_user_token`](../../src/saas_agent/api_gateway/routers/apps.py) 按 `external_sub` 查找（`create_if_missing` 默认为 `True`，未存在时自动建档）并签发终端用户 JWT；禁用状态用户均返回 `409 Conflict`。
3. **用户自助接口**（[`users.py`](../../src/saas_agent/api_gateway/routers/users.py)，任意已认证用户）：
   - `GET /v1/users/me` 返回当前用户的数据库资料及 `is_app_client` / `delegated` / `auth_type` / `scopes`。
   - `PATCH /v1/users/me` 仅允许修改本人 `display_name` 与 `email`，绝不接受 `status` 变更。
   - `POST /v1/users/me/token` 续签本人 JWT：若当前请求为代理调用（`delegated=True`）或普通终端用户，仅签发标准终端用户 scopes（绝不签发 `app:manage`）。
   - `GET /v1/users/me/usage` 与 `GET /v1/users/me/usage/records` 按 `app_id + user_id` 返回当前用户个人 Token 与费用统计。
4. **API Key 管理**（需应用级凭证 `require_app_client`）：
   - 创建时校验 `default_user_id` 必须归属当前 App，`expires_at` 必须带时区且为未来时间；仅在创建和轮换响应（`ApiKeyResponse`）中返回一次明文 `raw_api_key`（`sk-app-...`），数据库仅存 SHA-256 `key_hash` 与前 16 位 `key_prefix`。
   - 列表查询（`GET /v1/apps/api-keys`）返回 [`ApiKeySummary`](../../src/saas_agent/api_gateway/routers/apps.py)，绝不暴露明文密钥或哈希。
   - 吊销（`DELETE /v1/apps/api-keys/{key_id}`）将 `is_active` 置为 `False`（幂等，保留审计记录）。
   - 轮换（`POST /v1/apps/api-keys/{key_id}/rotate`）在同一事务内将旧 Key 置为 `is_active=False`，并继承原 `name`、`scopes`、`default_user_id` 生成新密钥。

## 状态迁移

- `UserModel.status`：`active` <-> `disabled`（禁用后该用户所有 JWT 及以其身份发起的代理调用立即被 `resolve_principal` 拒绝）。
- `AppApiKeyModel.is_active`：`True` -> `False`（单向不可逆；已吊销的 Key 不可再次 `rotate`，否则返回 `409 Conflict`）。

## 验证命令与测试覆盖

```powershell
python -m pytest tests/mvp/test_tenancy_and_entities.py tests/phase3/test_p0_commercial_hardening.py tests/phase3/test_user_endpoints.py tests/phase3/test_p0b_dual_auth_and_apps.py tests/phase3/test_p0c_entity_lifecycles_and_tools.py -v
```
