# 计量、配额、计费与开发者控制台子系统

> 源码：`src/saas_agent/api_gateway/rate_limit.py`、`src/saas_agent/api_gateway/routers/{usage,billing,dashboard}.py`、`src/saas_agent/worker/executor.py`、`sdk/{python,typescript,android,swift}/`

## 1. 职责与边界

- **多维度计量分析与可观测性（`routers/usage.py` & `infra/observability.py`）**：
  - 基于 `usage_records`、`files` 与 `run_events` 提供 `/v1/usage/summary`、`/v1/usage/records` 与 `/v1/usage/analytics`（全量下推为 PostgreSQL `GROUP BY` 聚合查询，按 UTC 日期 `day`/`agent`/`model` 聚合 Token、微美元成本、Tool Call 次数与文件存储占用字节）。
  - 纯 ASGI [`ObservabilityMiddleware`](../../src/saas_agent/infra/observability.py) 透传/生成 `X-Request-Id`（零缓冲兼容 SSE 与 WebSocket）、创建 HTTP OTel Span 并上报低基数指标 `saas_agent_http_requests_total` 与 `saas_agent_http_request_duration_seconds`；[`executor.py`](../../src/saas_agent/worker/executor.py) 上报 `saas_agent_run_duration_seconds` 与首字延迟 `saas_agent_run_ttft_seconds`。
  - 生产环境启用 `JsonLogFormatter` 单行 JSON 结构化日志（关联 `request_id` 与活跃 OTel `trace_id`/`span_id`）；设置标准环境变量 `OTEL_EXPORTER_OTLP_ENDPOINT` 时 [`install_otel_app_hooks`](../../src/saas_agent/agent_runtime/plugins.py) 自动装配 OTLP/HTTP Exporter（需安装可选依赖 `saas-agent-server[otel]`）。
- **精细化配额与执行超时（`AppRateLimiter` & `RunExecutionCoordinator`）**：
  - App 级滑动窗口 RPM（Redis ZSET+Lua）、TPM 与最大并发 Run 限流；
  - 可选用户级 RPM（`AppModel.settings.user_rpm_limit`）、月度 Token 上限（`monthly_token_limit`）、App 存储配额（`storage_quota_bytes` / `default_storage_quota_bytes`）；
  - 单 Run 执行超时控制（`asyncio.timeout`，读 `app.settings.run_timeout_seconds` 或 `default_run_execution_timeout_seconds`，超时以 `RUN_TIMEOUT` 结束并触发 `run.failed` Webhook）。
- **套餐、订阅与积分钱包（`routers/billing.py` & `billing/plan_guard.py`）**：
  - `plans`（自动种子 `free`/`indie`/`pro`/`enterprise`，默认防倒贴且不对 `free` 施加人为功能或数量封锁：`free` 月费 `$0`/额外赠送 `$0` + 注册一次性 `$1` 试用金，`indie` `$19`/额外赠送 `$4`（合计 `$23`），`pro` `$49`/额外赠送 `$10`（合计 `$59`），`enterprise` `$299`/额外赠送 `$60`（合计 `$359`）；`monthly_credits_micros` 字段语义为额外赠送额度；含 `max_apps`/`monthly_run_limit`/`retention_days`/`sandbox_minutes_monthly` 四项可配配额列，`0` 表示不限或使用全局默认；仅平台超管可通过 `POST /v1/platform/plans` 与 `PATCH /v1/platform/plans/{slug}` 创建/调整全局套餐）；
  - `developer_subscriptions`（账号级订阅，纳入 `DEVELOPER_WALLET_RLS_TABLES`，切换时自动同步配额至名下全部非删除 App，并兼容 `subscriptions` 应用级回退；`GET /v1/platform/billing/subscription`、`POST /v1/platform/billing/subscription` 与 `GET /v1/platform/billing/usage-quotas` 提供开发者维度订阅与汇总用量）；
  - `check_developer_max_apps`（`apps.py` 创建 App）、`check_monthly_run_limit`（`rate_limit.py`，同时对平台与 BYOK Run 计数）、`DataRetentionService`（`retention.py`，按套餐 `retention_days > 0` 分组清理终态 `run_events`）、`check_sandbox_plan_and_wallet`/`settle_sandbox_usage`（`sandbox/manager.py`）与 `check_routine_quota`（`routines.py`）均由 `plan_guard.py` 统一收口；
  - `subscriptions`（开通或续期套餐除同步 App 配额外，统一通过 `_compute_plan_grant_micros` 向信用钱包总可用余额增加 `套餐价格 + 额外赠送额度`，即 `price_cents_monthly * 10_000 + monthly_credits_micros`；`GET /v1/billing/subscription` 优先返回 `developer_subscriptions`，尚未订阅套餐时返回 `200 OK` 与 `null`）；
  - `credit_wallets`（新建默认 `enforce_balance=True`，`SELECT ... FOR UPDATE` 行锁防超扣）与 `credit_ledger`（`grant`/`topup`/`usage_deduct` 流水），普通 Run、ADK 恢复 Run、WebSocket Live BIDI Run 与 A2A Run 均通过 `_deduct_wallet_usage_credits` 统一扣费（全树 BYOK 免扣）；`UsageMeteringPlugin` 计入 `tool_use_prompt_token_count` 与辅助顾问模型（`ModelConsultTool` 经 `_MeteredAuxiliaryLlm`），在 `after_run_callback`/`on_run_error_callback`/`on_model_error_callback` 清理上下文令牌与计时器，并有界维护 `_counted_live_event_ids` 与 OTel SemConv v2 缓存/推理属性；
  - **严格角色边界**：
    - `PATCH /v1/billing/wallet`（修改 `enforce_balance`）仅允许平台超管（`superadmin` JWT 或 `X-Platform-Admin-Key`）；普通开发者只能只读查看，且在 `POST /v1/billing/subscription` / `POST /v1/billing/checkout-session` 中无法关闭 `enforce_balance`；
    - 平台超管可通过 `POST /v1/platform/apps/{app_id}/wallet/topup`、`PATCH /v1/platform/apps/{app_id}/wallet` 与 `POST /v1/platform/apps/{app_id}/subscription` 直接运营任意应用钱包与套餐；
    - 当 `billing_require_verified_payment=True`（或生产环境配置 `stripe_webhook_secret` / 支付宝 / 微信支付就绪）时，付费套餐订阅与钱包充值需通过 `POST /v1/billing/orders`（支持 `alipay` / `wechat_pay` / `stripe`）或 `POST /v1/billing/checkout-session`（`stripe_allow_cn_wallets=True` 时同时开启 `card`/`alipay`/`wechat_pay`）发起结算，并由 `POST /v1/billing/webhooks/{alipay,wechat,stripe}` 验签幂等入账或 `GET /v1/billing/orders/{order_no}?sync=true` 主动对账；免费套餐对普通开发者保持自助开通，且同一免费套餐 30 天内不重复发放额外赠送额度；
  - 支付宝（RSA2）、微信支付 v3（Native 扫码）、Stripe 与 USD/CNY 汇率统一在 `/admin/platform-gateways` 的「支付网关」分类加密配置并热重载（`stripe_secret_key` / `stripe_webhook_secret` / `billing_checkout_base_url` 保留 `.env` 基线回退）；`GET /v1/billing/payment-providers` 返回各渠道实时就绪状态；
  - `WalletResponse` 附带 `verified_payment_required`、`stripe_checkout_enabled`、`credit_usd_micros_rate` 供控制台按权限渲染；
  - 当 `enforce_balance=True` 且 `balance_micros <= 0` 时，新 Run 在入队前即被拦截并返回 HTTP `402 PaymentRequiredError`。
  - **终端用户媒体积分钱包与防白嫖联动**：`user_credit_wallets` / `user_credit_ledger` 及按模型规格的媒体积分定价详见 [media-generation.md](media-generation.md)。
- **开发者多 App 控制台后端（`routers/dashboard.py`）**：为已认证 `PlatformUser` 汇总其名下全部非删除 App 的总览、单 App 平均延迟/错误率/每日趋势及跨 App 实时 Run 监控（总览与分析接口全部采用 PostgreSQL 原生 `GROUP BY` / `FILTER` / `AVG(EXTRACT(EPOCH ...))` SQL 聚合下推，配合迁移 `0027_p0_perf_recovery_indexes` 的 `idx_runs_app_created` 复合索引）；普通开发者严格按 `AppModel.owner_user_id` 隔离，超级管理员（`role="superadmin"`）可汇总并查看全平台所有非删除 App 与运行流水。
- **官方 SDK（`sdk/python`、`sdk/typescript`、`sdk/android` & `sdk/swift`）**：四端 SDK（Python `saas-agent-sdk`、TypeScript `@saas-agent/sdk` + `@saas-agent/sdk/browser`、Android `saas-agent-android-sdk`、Swift `SaasAgentCore` + `SaasAgentApple` 面向 iOS 15+/macOS 12+）均完整对等封装单飞令牌刷新、AG-UI 1.0 事件与 `AguiEventReducer`、RFC 6902 JSON Patch、解耦 Run 断点重连（含 Python SQLite 与 Swift 原子文件持久化）、A2UI 1.0/v0.9 引擎、用户令牌/用量明细、模型目录、会话产物/ADK Session 查询、沙箱管理、媒体/积分/记忆/知识库/定时任务/工具凭据接口、WebSocket 一次性 Ticket 与 Live BIDI 二进制音频能力；`sdk/python` 额外提供服务端 `exchange-token`、工具（含技能 ZIP 解析与上传）、知识库管理、Webhook 及 `verify_webhook_signature` 辅助封装。服务端接口改动须按 [docs/code-standards.md](../code-standards.md#服务端代码接口修改必须同步四端-sdk) 同步四端 SDK。

## 2. 数据归属与隔离

- `plans` 为平台全局套餐表（向 `saas_app_rls` 授予只读/写权限以支持系统事务查询）。
- `subscriptions`、`credit_wallets`、`credit_ledger` 均含 `app_id` 外键并加入 `APP_ID_RLS_TABLES`，受 PostgreSQL `FORCE ROW LEVEL SECURITY` 约束。
- 开发者控制台端点全部读取 `PlatformPrincipalContext`，通过 `AppModel.owner_user_id == platform_user_id` 防止越权访问他人 App 统计。

## 3. 验证命令

```powershell
pytest tests/phase3/test_p2_billing_quotas_dashboard_sdks.py -v -p no:cacheprovider
pytest sdk/python/tests -v
node --test sdk/typescript/tests/*.test.ts
& .\admin\node_modules\.bin\tsc.cmd --noEmit -p sdk/typescript/tsconfig.json
Push-Location sdk/android; .\gradlew.bat :saas-agent-core:test :saas-agent-android:assembleDebug --no-daemon; Pop-Location
docker run --rm -v "${PWD}/sdk/swift:/workspace" -w /workspace swift:6.0 swift test --build-path /tmp/build
```
