# API 网关、认证、限流与配额

## 职责与边界

- **负责**：
  - 平台控制面与运行时双平面认证隔离：
    - 平台开发者与超级管理员认证（`PlatformUser`，`role="developer" | "superadmin"`）：注册、登录、邮箱验证、密码重置、Refresh Token 轮换（复用检测撤销家族）与 `POST /v1/platform/auth/logout`（Redis `jti` 黑名单），签发 `token_type="platform"` JWT（仅用于 `/v1/platform/*` 与多 App 管理，不可访问运行时接口）。支持通过 `SAAS_AGENT_PLATFORM_SUPERADMIN_EMAIL` / `SAAS_AGENT_PLATFORM_SUPERADMIN_PASSWORD` 在启动期幂等引导超级管理员账号。
    - 运行时三模身份认证（`token_type="runtime"` 终端用户 JWT、非对称 OIDC JWKS JWT 与 `sk-app-*` App API Key）及 WebSocket 握手认证统一入口；支持 `/v1/auth/refresh` 轮换、`/v1/auth/logout` 撤销及 `/v1/auth/ws-ticket` 短时一次性 WebSocket Ticket（支持 `?ticket=` 与 `Sec-WebSocket-Protocol` 子协议）。
    - 平台邮件发送通道（`infra/email.py`）：支持 `noop` / `smtp` / `webhook` 在注册与密码重置时异步投递验证令牌。
  - 接入应用创建鉴权（[`authorize_app_creation`](../../src/saas_agent/api_gateway/auth.py) 允许已认证 `PlatformUser` 或 `X-Platform-Admin-Key` 创建 App，并由 `get_current_platform_user` 守护多 App 列表/详情/修改/删除/管理 Token 接口）。
  - 应用级管理鉴权（`require_app_client` 强制校验 `app:manage` 或 `*` scope，且禁止 `delegated=True`）、路由级 Scope 守卫（`require_scopes`）与实时应用/用户状态校验（停用 App、禁用用户立即失效）。
  - 简洁的 App 代理语义与 JWT 反冒充保护：
    - App API Key（`sk-app-*`）默认以应用服务身份运行（仅当持有 `app:manage` 或 `*` 时 `is_app_client=True`），支持携带 `X-User-Id`（同 App 内已存在用户）或 `X-User-Sub`（按 `external_sub` 查找或自动建档）直接代表终端用户执行请求（`delegated=True`，`is_app_client=False`，且权限收敛至标准终端用户 scopes）。
    - JWT 请求严禁通过 `X-User-Id`（跨用户）或 `X-User-Sub` 冒充其他用户，违者直接拒绝 `403 Forbidden`。
  - 终端用户第三方工具凭据薄管理 API（`/v1/user-credentials`，`GET` / `PUT /{credential_key}` / `DELETE /{credential_key}`）：要求明确终端用户身份（拒绝无 `user_id` 的纯 App Service Key），与 App LLM BYOK 接口（`/v1/credentials`）严格分离，仅返回元数据摘要且绝不回显明文 Token。
  - 应用级真实 60 秒滑动窗口请求速率限制（Redis Sorted Set + Lua RPM）、Token 速率限制（TPM）、最大并发 Run 配额（`max_concurrent_runs`）、公开认证接口（`/v1/platform/auth/{register,login,verify-email,password-reset/*}`）按 IP / 账号的滑动窗口防刷限流，以及应用/用户级最大并发 Live BIDI 会话配额（[`verify_live_session_quotas`](../../src/saas_agent/api_gateway/rate_limit.py)，详见 [live-bidi.md](live-bidi.md)）。
  - 双层动态 CORS 中间件（[`cors.py`](../../src/saas_agent/api_gateway/cors.py)，纯 ASGI 零缓冲，兼容 AG-UI SSE 流）：
    - 全局基线：`SAAS_AGENT_CORS_ALLOW_ORIGINS`（`.env`），同时支持超管在 `/admin/platform-cors`（`GET/PUT/DELETE /v1/platform/admin/cors`）通过 PostgreSQL `platform_gateway_settings`（键 `platform_cors_allow_origins`）覆盖并立即热生效（数据库覆盖 > `.env` 基线，含全局 `allow_localhost` 开关与一键恢复 `.env`）；同时作用于平台控制面与运行时接口（支持显式 Origin 列表或 `*`，仅显式 Origin 允许 `Access-Control-Allow-Credentials: true`）。
    - 应用级动态白名单：通过管理后台 `/admin/apps/show/:id` 或 `PATCH /v1/apps/{app_id}` 配置 `settings.cors_allow_origins`（显式 `http(s)` Origin，禁止通配符 `*`、路径/查询/凭据，最多 50 个）与 `settings.cors_allow_localhost`（布尔开关，放行 `localhost` / `127.0.0.1` / `[::1]` 任意端口）。保存后经 Redis Pub/Sub（`agui:cache:cors:reload`）在多副本间立即热生效，应用停用或删除时立即撤销。
    - 严格隔离：应用级白名单仅作用于该 App 的运行时接口（已认证请求按 `request.state.cors_app_id` 精确匹配，杜绝跨 App 借用），绝不作用于平台控制面路径（`/v1/platform/*`、`/v1/apps`、`/admin/*`、`/metrics`）或 `cors_platform_plane` 请求；自动放行 `Authorization`、`Idempotency-Key`、`Last-Event-ID`、`Content-Type`、`X-API-Key` 等请求头并暴露 `X-Run-Id`、`X-Conversation-Id`、`X-Request-Id`。
  - 生产环境启动期密钥安全校验（拒绝公开默认密钥与弱密钥）。
- **不负责**：
  - 底层 ADK Agent 执行编排（由 `agent_runtime/` 与 `worker/` 负责）。
  - 计量账单明细查询（由 `api_gateway/routers/usage.py` 负责）。

## 数据归属与事实来源

- **PostgreSQL 权威表**：
  - `apps`（`status`、`rpm_limit`、`tpm_limit`、`max_concurrent_runs`）
  - `users`（`external_sub`、`status`）
  - `app_api_keys`（`key_hash`、`scopes`、`default_user_id`、`is_active`、`expires_at`）
  - `usage_records`（`total_tokens`、`created_at`，带复合索引 `idx_usage_records_app_created`）
  - `runs`（`status IN ('queued', 'running')` 并发计数）
- **Redis 键**：
  - `agui:ratelimit:rpm:{app_id}`（ZSET 60s 滑动窗口，TTL 70s）
  - `agui:ratelimit:tpm:{app_id}:{minute_bucket}`（TTL 70s）

## 主要运行路径

1. **生产环境密钥校验与无停机轮换**：
   - [`Settings.validate_secrets`](../../src/saas_agent/config.py) 支持在 `SAAS_AGENT_JWT_SECRET_KEY` 与 `SAAS_AGENT_MASTER_ENCRYPTION_KEY` 中使用逗号分隔的密钥环（主密钥在前，旧密钥在后）：[`CredentialVault`](../../src/saas_agent/domain/crypto.py) 基于 `MultiFernet` 自动解密旧密文并提供 `rotate_ciphertext()`（离线重加密脚本 [`scripts/rotate_encryption_key.py`](../../scripts/rotate_encryption_key.py) 支持 `--dry-run`）；JWT 仅使用主密钥签发，验签遇 `InvalidSignatureError` 时回退旧密钥（过期等非签名错误立即拒绝）。
   - 在 `SAAS_AGENT_ENVIRONMENT` 为 `production` / `prod` 时对密钥环中的**每一把密钥**执行弱值校验（命中 `KNOWN_INSECURE_SECRETS` 或长度 `< 32` 立即拒绝启动）。
   - **WebSocket 生产安全**：[`ws.py`](../../src/saas_agent/api_gateway/routers/ws.py) 在 `production` 环境下忽略并告警 `?token=` 查询参数（强制使用 `/v1/auth/ws-ticket`、Header 或 `Sec-WebSocket-Protocol` 子协议）。
2. **平台管理员 / 超级管理员鉴权**：[`require_platform_admin`](../../src/saas_agent/api_gateway/auth.py) 与 [`authorize_platform_superadmin`](../../src/saas_agent/api_gateway/auth.py) 保护 `POST /v1/platform/plans`、`/v1/platform/media/*` 与 `/v1/platform/admin/users*`。支持两种凭证：已配置且匹配的 `X-Platform-Admin-Key`（`hmac.compare_digest`），或处于 `active` 状态且数据库 `role == 'superadmin'` 的 `PlatformUser` Bearer JWT；普通开发者 JWT 或缺省密钥按原有边界返回 `401` / `403`。
3. **应用请求认证**：HTTP 依赖 [`get_current_principal`](../../src/saas_agent/api_gateway/auth.py) 与 WebSocket [`_authenticate_websocket`](../../src/saas_agent/api_gateway/routers/ws.py) 统一调用 [`resolve_principal`](../../src/saas_agent/api_gateway/auth.py)：
   - 验证 JWT 签名或 App API Key 的 SHA-256 Hash（含 `is_active` 与 `expires_at`）。
   - 若为 App API Key 且携带 `X-User-Sub`，通过 `AppRepository.get_or_create_user_by_external_sub` 解析或自动创建终端用户；若携带 `X-User-Id`，校验目标用户属于同一 `app_id`。同时传 `X-User-Id` 与 `X-User-Sub` 返回 `400 Bad Request`。
   - 调用 `_load_active_identity` 核对数据库内 `apps.status == 'active'` 且 `users.status == 'active'`，签发 `PrincipalContext`。
   - JWT 签发与续签（[`issue_user_access_token`](../../src/saas_agent/api_gateway/auth.py)）：`/v1/apps/users/{user_id}/token` 与 `/v1/apps/users/exchange-token` 需 `require_app_client` 且目标用户必须为 `active`；`/v1/users/me/token` 在 `delegated=True` 时仅签发标准终端用户 scopes（绝不签发 `app:manage`）。
4. **RPM / TPM / 并发 Run 与存储配额串行校验**：[`AppRateLimiter.verify_run_quotas`](../../src/saas_agent/api_gateway/rate_limit.py) 在创建新 Run 前按统一加锁顺序（`apps FOR UPDATE` → `credit_wallets FOR UPDATE`）依次执行，消除并发穿透竞态（`open_live_run` 同事务执行配额校验与建单）：
   - `check_and_consume_rpm`：通过通用 `check_and_consume_window`（Redis ZSET + Lua 滑动窗口）原子计数，超限抛 `QuotaExceededError`（HTTP `429`）；公开认证端点（[`platform_auth.py`](../../src/saas_agent/api_gateway/routers/platform_auth.py)）复用同一机制按 IP / 邮箱限流防爆破。
   - `check_tpm`：取当前分钟 Redis TPM 计数与 PostgreSQL `usage_records` 最近 60 秒 `SUM(total_tokens)` 的较大值，达到或超过 `app.tpm_limit` 时抛 `QuotaExceededError`（HTTP `429`）。
   - 统计 `runs` 表中 `queued` / `running` 数量，达到或超过 `app.max_concurrent_runs` 时抛 `QuotaExceededError`（HTTP `429`）。
   - Run 完成落库 `UsageRecordModel` 时同步调用 `record_tokens_consumed` 累加 Redis TPM 窗口。
   - `verify_storage_quota` 在最终写入 `files` 记录的事务内锁定 `AppModel` 行复核配额，防止并发上传超限。

## 状态迁移与失败行为

- 未配置 `SAAS_AGENT_PLATFORM_ADMIN_API_KEY` 调用 `POST /v1/apps` -> `403 Forbidden`。
- 缺少或错误的 `X-Platform-Admin-Key` 调用 `POST /v1/apps` -> `401 Unauthorized`。
- 吊销（`is_active=False`）或已过期（`expires_at < now`）的 API Key -> `401 Unauthorized`。
- 已被禁用（`status='disabled'`）的用户或停用（`status='suspended'`）的 App -> `403 Forbidden`。
- 终端用户 JWT 或代理调用（`delegated=True`）访问 `/v1/apps/users*` 或 `/v1/apps/api-keys*` -> `403 Forbidden`。
- 超过 `rpm_limit`、`tpm_limit` 或 `max_concurrent_runs` -> `429 Too Many Requests`（`error.code = "QUOTA_EXCEEDED"`）。

## 验证命令与测试覆盖

```powershell
python -m pytest tests/mvp/test_tenancy_and_entities.py tests/phase2/test_byok_metering_quotas_and_ws.py tests/phase3/test_p0_commercial_hardening.py tests/phase3/test_p0a_hardening_fixes.py tests/phase3/test_p0b_dual_auth_and_apps.py tests/phase3/test_dynamic_cors.py -v
```
