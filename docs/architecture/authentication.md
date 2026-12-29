# 认证与授权体系（Authentication & Authorization）

> 本文档对照 [`src/saas_agent/api_gateway/auth.py`](../../src/saas_agent/api_gateway/auth.py)、[`src/saas_agent/api_gateway/routers/apps.py`](../../src/saas_agent/api_gateway/routers/apps.py)、[`src/saas_agent/api_gateway/routers/users.py`](../../src/saas_agent/api_gateway/routers/users.py) 及 [`src/saas_agent/api_gateway/routers/ws.py`](../../src/saas_agent/api_gateway/routers/ws.py) 的实际实现编写。

---

## 1. 当前已实现的认证模式

系统当前实现了**平台管理员静态密钥 + 应用级运行时双模认证（App API Key / End-User JWT）**：

```text
1. 平台操作端 ──► X-Platform-Admin-Key ──► require_platform_admin() ──► 仅保护 POST /v1/apps
2. 接入 App 后端 ──► X-API-Key / Bearer sk-app-* ──► resolve_principal()
      ├── 无 X-User-Id / X-User-Sub ──► PrincipalContext(is_app_client=True, delegated=False)
      ├── 携带 X-User-Id            ──► 校验同 App 存在且 active ──► delegated=True, is_app_client=False
      └── 携带 X-User-Sub           ──► 按 external_sub 查找/自动建档 ──► delegated=True, is_app_client=False
3. 终端用户客户端 ──► Authorization: Bearer <JWT> ──► decode_access_token()
      └── 严禁携带 X-User-Id(跨用户) 或 X-User-Sub（违者 403 Forbidden）
```

### 1.1 JWT 与 API Key 实现细节

- **JWT 签名与载荷**（`create_access_token` / `decode_access_token`）：使用 `HS256`（`cfg.jwt_secret_key`），Claims 包含 `sub`、`user_id`、`app_id`、`scopes`、`iat`、`exp`（默认 1440 分钟）。
- **App API Key**（`AppApiKeyModel`）：格式 `sk-app-<token_urlsafe(32)>`，数据库仅保存 SHA-256 哈希 `key_hash` 与前 16 位 `key_prefix`，支持 `expires_at` 校验、软吊销（`is_active=False`）与原子轮换（`/rotate`）。
- **实时状态吊销检查**：`_load_active_identity` 在每次请求中查询 `apps.status == 'active'` 与 `users.status == 'active'`，停用 App 或禁用用户后既有 JWT 立即返回 `403 Forbidden`。
- **生产密钥门禁**：`Settings.validate_secrets`（[`config.py:151`](../../src/saas_agent/config.py#L151)）在 `environment=production/prod` 时拒绝公开默认密钥与长度 `< 32` 的密钥。

---

## 2. 双重认证体系审计结论与缺口

对照需求要求的 **Platform Authentication** 与 **Runtime Authentication** 严格分离原则：

### 2.1 Platform Authentication（开发者平台认证）— **COMPLETE** *(P0-B 已实现)*

| 能力 | 当前状态 | 实际实现 |
| --- | --- | --- |
| 开发者注册 / 邮箱验证 | **COMPLETE** | `platform_users` 表 + `POST /v1/platform/auth/register`、`POST /v1/platform/auth/verify-email`（`scrypt` 密码哈希 + 验证令牌过期校验） |
| 开发者登录 / 退出 / Refresh Token | **COMPLETE** | `POST /v1/platform/auth/login`、`/refresh`（含复用家族撤销）、`/logout`（Redis `jti` 黑名单）、`GET /me` |
| 密码重置 | **COMPLETE** | `POST /v1/platform/auth/password-reset/request` + `/confirm`（重置后吊销全部活跃 Refresh Token） |
| 一个 Platform User 管理多个 App | **COMPLETE** | `apps.owner_user_id` 归属隔离 + `GET/POST /v1/apps`、`GET/PATCH/DELETE /v1/apps/{app_id}`、`POST /v1/apps/{app_id}/token` |

### 2.2 Runtime Authentication（客户端运行时认证）— **COMPLETE** *(不含可选 OIDC)*

| 能力 | 当前状态 | 实际代码现状与问题 |
| --- | --- | --- |
| App API Key 验证 | **COMPLETE** | `X-API-Key` 或 `Bearer sk-app-*` 校验哈希、过期与激活态，支持创建/列表/撤销/轮换 |
| App User 身份交换 | **COMPLETE** | `POST /v1/apps/users/exchange-token` 与 `/{user_id}/token` 均签发 Access JWT + `rt_user_*` Refresh Token |
| End-User Access Token | **COMPLETE** | `token_type="runtime"` JWT 绑定 `(app_id, user_id)` 与 `jti`，不可在平台接口使用，防 `X-User-Id` / `X-User-Sub` 冒充 |
| Token 刷新机制 | **COMPLETE** | `POST /v1/auth/refresh` 支持 `rt_user_*` 旋转与复用检测家族吊销（并保留未过期前 `/v1/users/me/token` 续签） |
| 用户退出（Logout / Token Revocation） | **COMPLETE** | `POST /v1/auth/logout` 写入 Redis `jti` 黑名单并吊销对应/全部 Runtime Refresh Token |
| OIDC 外部 IdP 验签 | **COMPLETE** | `auth.py` 接入异步 JWKS TTL 缓存与 `PyJWKSet` 非对称验签（禁 `HS*`/`none`），支持 App 级 `settings.oidc`（`X-App-Id`/`X-App-Slug`）与全局 `oidc_jwks_url`（签名内 `app_id`/`app_slug`） |
| 端到端 Scope 授权 | **COMPLETE** *(P0-A 已补齐)* | `require_scopes` 与 `require_app_client` 已在 `agents`/`credentials`/`usage`/`apps` 全链路拦截未授权 JWT 与受限/代理 API Key |
| 移动端密钥风险控制 | **PARTIAL** | 端侧应只持有短期 JWT + `refresh_token`，禁止内置 `sk-app-*`（后续可增加客户端类型/绑定提示） |

---

## 3. 推荐的客户端安全接入模式（防移动端密钥泄露）

1. **Web / Android / iOS 终端设备**：**严禁内置 `sk-app-*` API Key**。端侧仅保存由接入方自己服务端通过 `POST /v1/apps/users/exchange-token` 换取的短期终端用户 JWT（建议 15–60 分钟）+ Refresh Token。
2. **接入方服务端（AI 日记 / AI 教育 / AI 设计 SaaS Backend）**：安全保管 `sk-app-*`，可用于管理 App 配置/Agent/BYOK/User 及代理请求（`X-User-Sub` / `X-User-Id`）。
3. **WebSocket 鉴权改进**：`ws.py` 目前同时支持 Header 和 `?token=` 查询参数；生产环境建议优先使用子协议头或短时一次性 WS Ticket，避免长效 JWT 出现在反向代理访问日志中。
