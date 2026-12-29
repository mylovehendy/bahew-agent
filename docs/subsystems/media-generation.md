# 多网关媒体生成、模型顶层定价与终端用户积分子系统

> 源码：`src/saas_agent/media_engine/{pricing_service,credit_service,providers,a2ui_cards,service}.py`、`src/saas_agent/api_gateway/routers/media.py`、`src/saas_agent/agent_runtime/builtin_tools.py`、`src/saas_agent/worker/recovery.py`

## 职责与边界

- **负责**：
  - 以**逻辑模型（`media_models.model_key`）为顶层**，解耦对外规格定价（`media_pricing_rules`）与对内多网关路由（`media_gateway_bindings`）。
  - 图片生成（`generate_image`，异步 `FunctionTool`，OpenAI Images 兼容协议如 `https://api.openai.com/v1` 或兼容网关）与视频生成（`generate_video`，ADK `LongRunningFunctionTool`，APIMart `MiniMax-H3-Lite`）。
  - 方案 B 双层积分钱包（`user_credit_wallets` + `user_credit_ledger`）与平台防白嫖联动校验（`credit_wallets`）。
  - 媒体 Artifact 持久化（`PostgresArtifactService`）、短效 HMAC 签名与 HTTP `206 Range` 播放端点，以及 A2UI 预览/进度卡片与轻量 REST 按钮交互。
- **不负责**：
  - 文本 LLM Token 计费与 Stripe 订阅结算（见 [billing-usage-quotas.md](billing-usage-quotas.md)）。

## 数据归属与隔离

- **混合隔离目录与路由表（`HYBRID_APP_ID_RLS_TABLES`，启用 PostgreSQL `FORCE ROW LEVEL SECURITY`）**：
  - `media_models`：逻辑模型 ID（`model_key`）、模态（`image` / `video`）、能力边界（`capabilities`）与启停状态；`app_id IS NULL` 为平台全局公共模型（仅超管在 `/v1/platform/media/*` 维护），非空为特定 App 私有模型（开发者在 `/v1/apps/media/models` 自助管理）。
  - `media_pricing_rules`：`app_id IS NULL` 为平台默认价，非空为特定 App 覆盖价；支持 `per_image`（按次/张）与 `per_second`（按分辨率×秒数）。开发者可在 `/v1/apps/media/pricing` 覆盖本 App C 端积分单价。
  - `media_gateway_bindings`：`app_id IS NULL` 为平台托管网关绑定，非空为特定 App 私有网关绑定；绑定上游网关协议（`openai_images` / `apimart_video`）、`upstream_model_name`、`priority` 优先级与 BYOK `credential_provider` 映射。
  - **混合 RLS 规则**：`SELECT` 允许 `bypass='1' OR app_id IS NULL OR app_id = current_app_id`；`INSERT/UPDATE/DELETE` 严格限制为 `bypass='1' OR app_id = current_app_id`。开发者查询 `/v1/apps/media/gateways` 时，平台全局行的内部 `api_base` 与 `upstream_cost_spec` 会脱敏隐藏。
- **租户强隔离表（加入 `APP_ID_RLS_TABLES`，受 PostgreSQL `FORCE ROW LEVEL SECURITY` 约束）**：
  - `user_credit_wallets`（`(app_id, user_id)` 唯一，行锁防超扣）。
  - `user_credit_ledger`（不可变账单流水，含 `(app_id, user_id, idempotency_key)` 幂等唯一索引）。
  - `media_generation_tasks`（绑定 `app_id`、`user_id`、`run_id`、`adk_invocation_id`、`tool_call_id`、`upstream_task_id` 与定价快照）。

## 主要运行路径

1. **三层定价、App 私有覆盖与多网关解析**：
   - [`MediaPricingService.get_model`](../../src/saas_agent/media_engine/pricing_service.py) 与 `quote_price` 按「App 私有模型 > 平台全局模型」解析，并校验证件能力上限后按精确→通配、App 覆盖→平台默认的 8 级优先级匹配唯一规则；未命中规则立即 Fail-Loud 抛出 `DomainError`。
   - [`MediaPricingService.resolve_gateway_bindings`](../../src/saas_agent/media_engine/pricing_service.py)：若当前 App 为 `model_key` 配置了私有 `media_gateway_bindings`，**仅返回私有绑定**（绝不静默回退到平台算力渠道）；否则返回平台全局绑定。
   - [`MediaGenerationService._resolve_gateway_credentials`](../../src/saas_agent/media_engine/service.py) 优先读取 App BYOK（`app_credentials`，强制校验 `allowed_models` 白名单并按 `model_key` 透传）；对 App 私有绑定传入 `require_byok=True`，未配置有效 BYOK 密钥时立即报错拒绝，**严禁回落消耗平台 `.env` 密钥**。
   - 开发者可通过 `POST /v1/apps/media/gateways/sync-openai-models` 仅使用自身 BYOK 凭据或显式传入的 `api_base`/`api_key`（经 SSRF 校验）拉取 `/models` 并批量注册为本 App 私有模型/定价/绑定。
   - 异步视频使用 BYOK 时不注入平台全局 APIMart Webhook，统一由后台 `sweep_media_tasks` 按 `task.app_id` 查私有绑定并使用该 App 自己的 BYOK 凭据安全轮询完成。
2. **双层积分预扣、结算与防白嫖**：
   - 按 `AppModel.settings["credit_deduction_scope"]`（默认 `"user"`，可选 `"app"`）决定扣费主体。
   - **消除双重扣费**：给终端用户充值积分（`POST /v1/apps/users/{user_id}/credits/topup`）属于开发者内部 C 端业务额度分配，不再从 App 钱包预扣（显式传 `deduct_from_app_wallet=True` 将返回 `400 DomainError`）。
   - **按实际消耗统一结算 App 钱包**：预扣阶段在单事务 `SELECT ... FOR UPDATE` 下冻结用户积分；当未走 BYOK（消耗平台算力）时，无论 `scope` 是 `"user"` 还是 `"app"`、也无论 `enforce_balance` 是 `True` 还是 `False`，只要存在 App 钱包都会同步按 `SAAS_AGENT_CREDIT_USD_MICROS_RATE` 如实扣减 `credit_wallets` 并写 `credit_ledger`（若 `enforce_balance=True` 且余额不足立即返回 `402` 并回滚用户积分）；在 `scope="app"` 或严格支付校验模式（`billing_require_verified_payment=True` / 生产启用 Stripe Webhook）下，未初始化 App 钱包也会拒绝并返回 `402`。
   - 失败、超时或用户主动取消时通过 `refund_reservation` 原路退回用户积分与已预扣 App micros；新用户建档支持 `AppModel.settings["default_user_signup_credits"]` 自动发放开户积分。
3. **图片生成与多轮编辑**：
   - `generate_image`（或 `POST /v1/media/images/generate`）支持多网关按 `priority` 自动故障切换，产物存入 `PostgresArtifactService`，返回轻量摘要与通过 `validate_a2ui_operations` 校验的 A2UI `Image` 卡片（附带「以此图生成视频」「再来一张」「下载原图」轻量 REST 按钮）。
4. **视频生成（ADK LRO 暂停 + Webhook/轮询 + 恢复）**：
   - `generate_video`（`LongRunningFunctionTool`）预扣积分后提交 APIMart `/v1/videos/generations`（会话内首尾帧 Artifact 自动经 `/v1/uploads/images` 或 Data URI 中转），返回 `status="pending"` 与 A2UI `ProgressBar` 卡片；[`ADKRunnerAdapter`](../../src/saas_agent/agent_runtime/runner_adapter.py) 发射初始卡片并使 Run 进入 `paused`（`reason="long_running_tool"`）。
   - APIMart Webhook（`POST /v1/webhooks/media/apimart/callback`，校验 `X-Webhook-Signature` HMAC-SHA256）或 [`WorkerRecoveryManager.sweep_media_tasks`](../../src/saas_agent/worker/recovery.py)（Redis 锁互斥兜底轮询）获取终态后：下载 MP4 存入 `PostgresArtifactService`（避免 24h 过期）→ 提交事务结算/退费 → 调用 `RunExecutionCoordinator.resume_paused_run` 恢复原 `adk_invocation_id`，下发最终 A2UI `Video` 预览卡片。
   - 若 `generate_video` 在提交上游前同步失败（如积分不足或参数非法），`runner_adapter.py` 直接透传 `ToolCallResultEvent` 让 Run 正常收敛为 `completed`，不会卡在 `paused`。
5. **跨端播放与轻量 REST 按钮**：
   - `GET /v1/media/artifacts/{signed_token}` 通过 HMAC 短效令牌校验并支持 `Range` 206 分片响应与 `?download=1`。
   - `/v1/media/tasks/{task_id}` 与 `/cancel` 供前端按钮直接轮询或取消，不消耗对话 LLM Token。

- **三套标准化协议族与零费用自动探测**：
  - `openai_images`：自动识别响应是同步 `data[].url / b64_json` 还是异步 `task_id`（自动轮询 `poll_path`，默认 `/tasks/{task_id}`），覆盖 OpenAI、Hubway 与 APIMart 异步生图（如 `gpt-image-2`）。
  - `openai_async_videos`（保留 `apimart_video` 为等价兼容别名）：`POST /videos/generations` + `GET /tasks/{task_id}`，覆盖 APIMart 等异步任务视频网关；去除特定模型硬编码，改由 `media_models.capabilities`（支持 `resolutions`、`durations` 枚举或 `min_duration`/`max_duration`、`aspect_ratios`）驱动校验。
  - `openai_videos`：OpenAI 官方 `/v1/videos` 规范（`POST /videos` → `GET /videos/{id}` → `GET /videos/{id}/content`，仅同源下载附带 Bearer）。
  - **声明式字段映射（`media_gateway_bindings.adapter_config`）**：支持 `submit_path`/`poll_path`/`content_path`（仅安全相对路径）、`field_map`、`value_map`、`omit_fields`、`static_fields`，零代码适配不同模型字段差异。
  - **零费用协议探测（`POST /v1/apps/media/gateways/probe`）**：结合域名特征、`GET /models` 与空体 `POST` 校验探测（400/422 判定支持 vs 404/405 判定不支持），自动推荐协议族与发现模型。
- **平台内置网关动态配置与多网关容灾池**：内置图片/视频网关地址、API Key（Fernet 加密）、默认模型、超时/轮询参数、APIMart Webhook 配置、**备用网关列表（`image_gateway_fallbacks` / `video_gateway_fallbacks`，含可选 `model_map` 逻辑模型→上游模型映射与 `adapter_config`）**以及**故障熔断冷却时间（`media_gateway_cooldown_seconds`，默认 60s）**全部在超管控制台 `/admin/platform-gateways`（`/v1/platform/admin/gateways`）直接管理并热生效，存储在 PostgreSQL `platform_gateway_settings` 中，不再依赖或读取 `.env`。
  - **多网关自动故障切换与 Redis 熔断冷却**：生图（`generate_images`）与生视频提交（`submit_video_task`）统一经 [`MediaGenerationService._build_media_channels`](../../src/saas_agent/media_engine/service.py) 构建有序候选通道，遇到连接/超时/5xx/429/鉴权/可用性异常时自动切换下一网关并进入 Redis 冷却（`agui:media_gw:cooldown:{channel_id}`）；内容安全拦截及本地权限/取消错误直接 Fail-Fast 不盲目切换；全部通道均冷却时仍按冷却过期顺序兜底尝试。
  - **异步视频粘性轮询（Sticky Polling）**：提交成功时在 `media_generation_tasks.request_specs.gateway_route` 中持久化**不含密钥的**实际接单路由元数据（`source`、`binding_id`/`fallback_id`、`api_base`、`adapter_config`）与 `gateway_attempts`；[`sync_and_finalize_video_task`](../../src/saas_agent/media_engine/service.py) 轮询与下载 MP4 时精准定向至实际接单网关，防止多网关场景串台 404。
  - **健康度查询与熔断重置接口**：超管侧提供 `GET /v1/platform/admin/gateways/media-health`、`POST /v1/platform/admin/gateways/media-health/reset` 及 `POST /v1/platform/admin/gateways/probe`（支持 `fallback_id`）；App 私有侧 `GET /v1/apps/media/gateways` 返回 `health` 状态并提供 `POST /v1/apps/media/gateways/{binding_id}/reset-health`。
  - **解除绑定唯一索引限制（迁移 `0026_media_gateway_failover`）**：`uq_media_gateway_bindings_global_v2` 与 `uq_media_gateway_bindings_app_v2` 将 `COALESCE(api_base, '')` 与 `COALESCE(credential_provider, '')` 纳入唯一键，支持平台与 App 私有侧（`/admin/app-media`）为同一 `(model_key, gateway_provider, upstream_model_name)` 配置多条不同网关/凭据的容灾绑定。
  - 修改 `image_gateway_base_url` / `video_gateway_base_url` 时默认同步更新匹配的平台全局 `media_gateway_bindings`（`app_id IS NULL`），保留自定义绑定不变。`generate_image` 与 `generate_video` ADK 工具声明（`_DynamicDefaultMediaFunctionTool` / `_DynamicDefaultMediaLongRunningTool`）会在每次构建请求时动态注入当前生效的 `default_image_model` / `default_video_model`，并提示模型在用户未显式指定时省略 `model` 参数。
- **App 级开发者自助接口**：`/v1/apps/media/models`（GET/POST/PATCH/DELETE）、`/v1/apps/media/pricing`（GET/POST/PATCH/DELETE）、`/v1/apps/media/gateways`（GET/POST/PATCH/DELETE）、`/v1/apps/media/gateways/{binding_id}/reset-health`（POST）、`/v1/apps/media/gateways/probe`（POST）、`/v1/apps/media/gateways/sync-openai-models`（POST），管理控制台入口为 `/admin/app-media`。

## 验证命令与测试覆盖

```powershell
python -m pytest tests/phase3/test_media_generation_and_credits.py -v -p no:cacheprovider
```
