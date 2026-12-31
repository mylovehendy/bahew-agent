# 模型路由与 Provider（含 OpenAI Responses、Provider 原生工具）

## 职责与边界

- **负责**：
  - 通过 [`resolve_adk_model`](../../src/saas_agent/agent_runtime/model_router.py) 将 `gemini`、`gemma`、`gemma3_ollama`、`openai_native`、`openai_responses`、`azure_openai_responses`、`openai_realtime`、`qwen_realtime`（经 [`OpenAIRealtimeLlm`](../../src/saas_agent/agent_runtime/realtime_llm_adapter.py)）、`anthropic_native`、`adk_registry`、`openai` / `anthropic` / `deepseek` / LiteLLM 原生 Provider / `openai_compatible` / `custom` 与自定义 OpenAI 兼容 Provider 别名（如通过 `openai_api_base` 或 BYOK `api_base`/`api_key` 配置的自定义别名）及 `mock`（[`DeterministicMockLlm`](../../src/saas_agent/agent_runtime/model_router.py)）统一解析为 ADK `BaseLlm` 或 `FallbackModel` 链，并在配置 `live.mode == "cascade"` 时自动组合为 ADK `CascadeLive`（支持 `gemini` / `elevenlabs` / `openai_compatible` 及 `register_live_stt_provider` / `register_live_tts_provider` 可插拔注册表 + 可选 [`RegexRedactingLiveEgress`](../../src/saas_agent/agent_runtime/model_router.py) 脱敏包装，详见 [live-bidi.md](live-bidi.md)）。
  - 通过 [`SaasOpenAILlm`](../../src/saas_agent/agent_runtime/model_router.py) 与 [`SaasOpenAIResponsesLlm`](../../src/saas_agent/agent_runtime/openai_responses_adapter.py) / [`SaasAzureOpenAIResponsesLlm`](../../src/saas_agent/agent_runtime/openai_responses_adapter.py) 扩展 ADK 原生 OpenAI 适配器，透传推理分片（`reasoning_content` / `reasoning` / `reasoning_details`）、服务端原生工具（`web_search`、`code_interpreter`、`file_search`、`remote_mcp`、`image_generation`）及引用元数据。
  - 通过 [`prepare_llm_request_inline_attachments`](../../src/saas_agent/agent_runtime/model_router.py)（并在 [`AguiProtocolBridgePlugin.before_model_callback`](../../src/saas_agent/agent_runtime/plugins.py)、`SaasOpenAILlm.generate_content_async` 与 `_SaasOpenAIResponsesMixin._get_response_input` 调用）在不改动持久化 ADK 会话事件的前提下，将文本/代码/结构化文档/DOCX（以及 Chat Completions 路径下的 PDF）内联附件转换为模型可读的文本分片。
  - 通过 [`iter_openai_stream_with_retry`](../../src/saas_agent/agent_runtime/model_router.py) 对 OpenAI Chat Completions 与 Responses SSE 流在首包输出前的瞬态上游错误实施自动重试与退避，并在重试耗尽时标注推理状态码以兼容 ADK `FallbackModel`。
- **不负责**：
  - BYOK 凭据加密存储与租户级解密（由 `credential_service.py`、`domain/crypto.py` 负责）。
  - 工具权限校验与沙箱执行（见 [tools-mcp-skills.md](tools-mcp-skills.md)）。

## 数据归属与事实来源

- **配置来源**：
  - [`platform_gateway_settings`](../../src/saas_agent/domain/models.py)（管理后台 `/admin/platform-gateways` 与 `/v1/platform/admin/gateways` 动态维护，由 [`PlatformGatewayConfigService`](../../src/saas_agent/infra/platform_gateway_config.py) 加密读写、热重载到 `app.state.settings`，并通过 Redis `PLATFORM_GATEWAY_RELOAD_CHANNEL` 在多 Worker 间广播刷新及触发 `invalidate_all_blueprints()`；优先级为**数据库行 > 系统默认值**，DB 专属内置网关配置项在 [`Settings.settings_customise_sources`](../../src/saas_agent/config.py) 中已屏蔽环境变量与 `.env` 读取，当前共 60 项受管配置：57 项 DB 专属 + 3 项支付环境变量兼容回退）。
  - **语言模型多网关容灾池、模型映射与 Redis 短时熔断**：
    - 平台级支持为四大模型家族配置 Fernet 加密的备用网关池：`openai_api_fallbacks`、`google_api_fallbacks`、`anthropic_api_fallbacks`、`deepseek_api_fallbacks`（每项含 `id`、`name`、`gateway_provider` 协议覆写、可选 `api_base`、`api_key`、`priority`、`enabled`、`model_map` 逻辑模型→上游模型映射与 `*` 兜底），以及故障冷却秒数 `llm_gateway_cooldown_seconds`（默认 `60s`，设 `0` 关闭冷却）。
    - [`llm_gateway_health.py`](../../src/saas_agent/agent_runtime/llm_gateway_health.py) 提供 [`LlmGatewayHealthTracker`](../../src/saas_agent/agent_runtime/llm_gateway_health.py)（Redis `agui:llm_gw:cooldown:{channel_id}`，支持无 Redis 单元测试回退）、[`classify_llm_gateway_error`](../../src/saas_agent/agent_runtime/llm_gateway_health.py)（`401/403/408/429/5xx/529`、连接超时、可用性错误触发切换+冷却；`404/model_not_found` 仅切换不冷却；内容安全/`context_length_exceeded`/取消错误直接 Fail-Fast）、[`ProviderCredentialsMap`](../../src/saas_agent/agent_runtime/llm_gateway_health.py)。
    - [`ResilientGatewayLlm`](../../src/saas_agent/agent_runtime/model_router.py) 以官方 ADK `BaseLlm` 子类封装多网关容灾池：请求前快照回滚 `LlmRequest` 避免污染备用网关，流式产出首包后严禁拼接切换；全部网关冷却时仍按冷却过期顺序兜底尝试并在成功后清除冷却；对 Live BIDI（`session_resumption.handle`）与 OpenAI Responses / Interactions API（`previous_interaction_id` / `interaction_id` / `previous_response_id`）维护粘性会话归属（`_live_owner` / `_response_owners`），避免跨网关断线续连失败。
    - 管理后台 `/v1/platform/admin/gateways/probe` 支持通过 `fallback_id` 探测已保存 LLM 备用网关；新增 `GET /v1/platform/admin/gateways/llm-health` 与 `POST /v1/platform/admin/gateways/llm-health/reset`。
  - **App 私有 BYOK 多网关容灾（迁移 `0031_llm_gateway_failover`）**：`app_credentials` 新增 `name`、`priority`、`model_map` 并将唯一索引放松为 `uq_app_credentials_provider_v2 (app_id, provider, COALESCE(api_base, ''), COALESCE(name, ''))`，允许同一 Provider 配置多条备用凭据。[`RunExecutionCoordinator.resolve_app_byok_credential_pool`](../../src/saas_agent/worker/executor.py) 按 `(provider 匹配顺序, priority ASC, created_at ASC)` 构建 [`ProviderCredentialsMap`](../../src/saas_agent/agent_runtime/llm_gateway_health.py) 并在 `tree_builder.py` 蓝图缓存哈希中纳入完整容灾池。`GET /v1/credentials` 返回实时 `health`，新增 `POST /v1/credentials/{credential_id}/reset-health`，`DELETE /v1/credentials/{provider_or_id}` 兼容按 UUID 单条删除或按 Provider 批量删除。
  - [`Settings`](../../src/saas_agent/config.py)（平台默认密钥、Base URL 含 `openai_api_base` / `google_api_base` / `anthropic_api_base` / `deepseek_api_base`、`platform_gateway_config_version`、`llm_gateway_cooldown_seconds`、`default_reasoning_effort` / `default_reasoning_summary`、`llm_stream_max_retries`、`llm_stream_retry_initial_delay_seconds`、`llm_stream_retry_max_delay_seconds`）。
- **Agent 与凭据**：`agents`（`model_provider`、`model_name`、`config.model_config`、`config.fallback_models`、`config.provider_tools`）与 `app_credentials`（BYOK 解密密钥与 `allowed_models` 白名单）。

## 主要运行路径

1. **单模型与 Fallback 链解析**：
   - `resolve_adk_model` 调用 `_resolve_single_adk_model` 构建主模型；当配置 `fallback_models` 时按每个备用模型的目标 Provider 从 `provider_credentials` 独立解析凭据（跨 Provider 备用模型绝不继承主模型的 `api_key` / `api_base`，仅在规范化 Provider 一致时继承），并封装为 ADK 原生 `FallbackModel`。支持经 `AgentNodeSpec.fallback_retriable_status_codes` 显式定制 `FallbackModel.retriable_status_codes`（传 `[]` 可禁用故障切换）；未显式配置时沿用 ADK 默认 `DEFAULT_STATUS_CODES`（已含 HTTP `529`）。`_TRANSIENT_HTTP_STATUS_CODES` 同步纳入 HTTP `529`。
   - 对 `openai_responses` / `azure_openai_responses` / `openai_native` 推理模型（`is_reasoning_model`）在未显式配置时自动应用 `default_reasoning_effort`（默认 `"low"`）与 `default_reasoning_summary`（默认 `"concise"`）；当 `RunConfig.service_tier="deferred"` 时，`_build_adk_run_config` 自动将 `StreamingMode.SSE` 降级为 `StreamingMode.NONE`。
   - 生产模式（`environment=production`）下禁止 `SAAS_AGENT_ALLOW_MOCK_MODEL_FALLBACK=true` 回退到 `DeterministicMockLlm`。
   - **BYOK 网关隔离与兼容模型名**：使用 `normalize_provider_name` / `normalize_api_base` 规范化 Provider 与网关 URL（去除尾部 `/`）；当租户显式传入 BYOK `api_key` 且未配置 `api_base` 时，不再回落到平台全局 `SAAS_AGENT_OPENAI_API_BASE`、`SAAS_AGENT_GOOGLE_API_BASE`、`SAAS_AGENT_ANTHROPIC_API_BASE` 或 `SAAS_AGENT_DEEPSEEK_API_BASE`，防止租户密钥发往平台代理；对 `openai_compatible` / `custom` / 自定义网关别名下含 `/` 的模型名（如 `Qwen/Qwen2.5-72B-Instruct`）自动透传 `custom_llm_provider="openai"` 给 LiteLLM。
2. **Provider 原生工具装配**：
   - [`provider_tools.py`](../../src/saas_agent/agent_runtime/provider_tools.py) 校验 `provider_tools` 仅用于 `openai_responses` / `openai-responses` / `azure_openai_responses` / `azure-openai-responses`，由 `_SaasOpenAIResponsesMixin` 与 ADK 函数工具去重合并后提交 Responses API；转换 ADK 函数工具时同步计算 `fenced_tool_names(llm_request)`，并由模块导入期一次性计算的 `_RESPONSE_TOOL_SUPPORTS_FENCED` 检查 `_function_declaration_to_response_tool` 签名，仅在支持时透传 `fenced=...`（兼容 PyPI `google-adk==2.17.1` 与新版 ADK `FeatureName.TOOL_OUTPUT_SCHEMA_IN_DESCRIPTION`）。
3. **BYOK 凭据管理、目录与网关探测**：
   - [`credentials.py`](../../src/saas_agent/api_gateway/routers/credentials.py) 在 `POST /v1/credentials` 校验 `api_base`（`async_validate_remote_url` 防 SSRF），支持更新已有凭据的 `api_base`/`allowed_models`/`is_active` 时保留原加密 `api_key`，并提供 `POST /v1/credentials/probe` 探测上游 `/models` 连通性与模型列表（对超时、传输异常、重定向及 HTTP 错误返回结构化 `error_type` 与非空脱敏 `error` 诊断信息，避免 `httpx` 空消息异常产出空字符串）。
   - [`models.py`](../../src/saas_agent/api_gateway/routers/models.py) 在 `GET /v1/models` 汇总内置 Provider 与应用已配置的自定义 BYOK 网关别名；[`RunExecutionCoordinator.prepare_agent_runtime_context`](../../src/saas_agent/worker/executor.py) 统一收口 `config.registered_tool_slugs` 水合、[`resolve_tree_byok_credentials`](../../src/saas_agent/worker/executor.py)（`anthropic_native` 回退 `anthropic`、`custom` 依次回退 `openai_compatible` / `openai`）以及主 BYOK 凭据回退（`_apply_primary_byok_fallback_if_needed`），覆盖 Run 执行与恢复、A2A、`GET /v1/agents/{id}/agent-card`、`GET /v1/agents/{id}/mcp-server`、`POST /v1/agents/{id}/evaluate` 与 `POST /v1/agents/{id}/optimize`。

## 重要约束与失败行为

- **SSE 流首包前瞬态错误重试**：
  - `openai` SDK 内置 `max_retries` 仅覆盖响应头返回前的 HTTP 错误；部分 OpenAI 兼容网关会先返回 `HTTP 200 OK` 开启 SSE，随后在流内下发 `{"error": {"message": "Upstream service temporarily unavailable"}}` 或 `"Upstream HTTP/2 stream failed"`，使 `AsyncStream.__stream__` 抛出 `status_code=None` 的 `openai.APIError`。
  - [`iter_openai_stream_with_retry`](../../src/saas_agent/agent_runtime/model_router.py) 在**尚未向下游产出任何 `LlmResponse`**（`yielded_any=False`）且异常属于瞬态上游/传输错误（[`is_transient_openai_stream_error`](../../src/saas_agent/agent_runtime/model_router.py)）时，按指数退避加抖动重试最多 `llm_stream_max_retries` 次（默认 `2` 次，可通过环境变量或 `model_config.stream_max_retries` 覆盖），并在每次失败后安全关闭旧流（`aclose()`）。
  - **禁止重复输出与错误放大**：一旦已产出首个 `LlmResponse`（`yielded_any=True`）、遇到客户端/鉴权/参数错误（如 `invalid_request_error`、`model_not_found`、`400/401/403/404/422`）或请求已被取消（`asyncio.CancelledError`），绝不重试，直接向上传播。
  - **兼容 `FallbackModel`**：当首包前瞬态 SSE `openai.APIError` 重试耗尽且原异常缺少 `status_code` 时，[`annotate_transient_openai_status_code`](../../src/saas_agent/agent_runtime/model_router.py) 会根据错误语义补注 `429`/`502`/`503`/`504`/`500`，使外层 ADK `FallbackModel` 能按 `retriable_status_codes` 自动切换到备用模型。
- **Responses 非流式到流式聚合回退**：
  - 部分 OpenAI Responses 中转网关或账号池（如 ADK `EvaluationGenerator` 默认以 `StreamingMode.NONE` 发起 `stream=False` 请求时）会直接拒绝非流式请求（如返回 `400 No available accounts` 或要求 `stream must be true`），而同一请求体使用 `stream=True` 可正常完成。
  - [`_SaasOpenAIResponsesMixin.generate_content_async`](../../src/saas_agent/agent_runtime/openai_responses_adapter.py) 仅在 `stream=False` 且命中 [`_should_fallback_non_stream_to_stream`](../../src/saas_agent/agent_runtime/openai_responses_adapter.py) 白名单错误时自动改用 `stream=True`（经 [`iter_openai_stream_with_retry`](../../src/saas_agent/agent_runtime/model_router.py) 重试），在内部消费 `_SaasStreamAccumulator` 且**不向下游吐出 `partial=True` 分片**，仅输出聚合后的最终 `LlmResponse`。`service_tier="deferred"`、`background=True` 以及无关 4xx（如鉴权失败、模型不存在、参数校验错误）绝不触发该回退。
  - `/evaluate` 与 `/optimize` 通过 [`_translate_upstream_llm_error`](../../src/saas_agent/agent_runtime/eval_optimizer.py) 将上游 LLM SDK / HTTP 异常统一转换为 [`UpstreamServiceError`](../../src/saas_agent/domain/exceptions.py)（`502`/`503`/`504`，上游鉴权错误固定映射为 `502` 以避免触发管理后台 `401` 登录态刷新逻辑），避免返回无结构的 `500 Internal Server Error`。

## 验证命令与测试覆盖

```powershell
python -m pytest tests/phase3/test_console_user_flow.py tests/phase3/test_openai_responses_native_tools.py tests/phase3/test_adk_audit_remediation.py -v
```
