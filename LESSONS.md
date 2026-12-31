<!-- reviewed-through: 2026-12-31 -->
# 从已完成工作中得到的教训

本项目的代码主要由 AI 编写、测试和修订。每当一项已经完成的工作需要返工
（修复早先交付的东西、补上漏掉的测试失败、被用户纠正、验证太薄导致问题），
就把从中学到的东西记在这里。改代码之前先读这份文件。

每条教训的写法：**一句规则**，然后是原因，然后是证据（回归测试名、文件、
符号、用户的纠正原话）。“出现”记录发现它的不同日期。一条教训在
**3 个或更多不同日期**出现，就晋升到
[docs/code-standards.md](docs/code-standards.md)，并在本文件
[已晋升](#已晋升到代码标准) 中留一行。

## 维护规则

- **何时追加。** 一个任务里出现返工时，在任务结束前追加或更新；每完成一个
  阶段（如 phase / 一轮审计修复）时，回看该阶段所有修复，补齐遗漏。完成后把
  顶部 `reviewed-through` 改成回看到的日期。
- **先找已有条目。** 同类问题再次出现，给已有条目追加证据和日期，不新开一条。
  同一天多次出现只算一天。
- **证据必须可核对。** 写回归测试名、文件路径和符号、日期；没有证据的猜测不写。
  没有 git 历史时，回归测试名就是主要证据。
- **规则要能执行。** 写“做什么”或“不做什么”，能让下一次改动在动手前对照。
  “要小心”“注意质量”不是规则。
- **晋升。** 出现满 3 天：把规则和证据写入 `docs/code-standards.md` 对应小节，
  从本文件正文删除该条，在“已晋升”中保留一行（规则 + 三个日期）。
- **淘汰。** 规则被证明错误，或它针对的代码已删除，就删掉并在原处留一句理由。

## ADK 与 AG-UI 集成

**扩展 ADK / ag_ui_adk 只走官方扩展点，不 monkey-patch 内部对象。**
- 原因：替换内部方法会在并发分支下互相覆盖，升级上游时静默失效。
- 证据：P0 审计修复 #3，`_StatelessRequestADKAgent` 改为 `_TrackedRunnerProxy` +
  `_stream_events`，不再替换 `event_queue.put`
  （`tests/phase3/test_p0_adk_audit_fixes.py::test_p0_no_event_queue_monkey_patch_on_parallel_workflow`）。
  `openai_responses_adapter.py` 以子类扩展 `OpenAIResponsesLlm`，不改 `adk-python` 源码，是正确做法。
- 出现：1 天（2026-11-29）。

**运行时导入的每个包都在 `pyproject.toml` 中声明。**
- 原因：本地靠 `PYTHONPATH` 指向源码目录能跑，不代表安装或镜像构建能跑。
- 证据：P0 审计修复 #1，补声明 `google-adk`、`ag-ui-adk`、`ag-ui-protocol`、`a2a-sdk`
  （`test_p0_pyproject_declares_core_adk_and_agui_dependencies`）。
- 出现：1 天（2026-11-29）。

**直接 Runner 路径与 ADKAgent 路径的插件关闭、系统插件优先级与断点恢复筛选必须保持单一所有权。**
- 原因：外层重复调用 `plugin.close()`、同名用户插件覆盖运行时计量/桥接插件、或恢复扫描误选 `state_update_*`
  都会导致状态损坏或静默丢计费。
- 证据：`resolve_plugins` 让 `[ToolCallIntegrityPlugin] + [extra_plugins] + [configured/default plugins]` 保持优先与覆盖语义、`close_runner` 按 `_skip_closing_plugins` 避免双重关闭、
  `extract_latest_invocation_id` 经 `get_active_events` 过滤已回溯事件并跳过 `state_update_*`、`a2ui_caps_*` 与无内容系统事件（仅在无有效事件时回退 `INVOCATION_ID_STATE_KEY`）
  （`tests/phase3/test_stage1_audit_fixes.py::test_stage1_resolve_plugins_keeps_runtime_metering_and_bridge`、
  `test_stage1_direct_runner_closes_plugins_once_and_eval_closes_app_resources`、
  `test_stage1_extract_latest_invocation_id_skips_state_update_and_history`；
  2026-12-06 扩展：`tests/phase3/test_adk_docs_audit_fixes.py::test_p1_2_2_extract_latest_invocation_id_ignores_rewound_and_synthetic_events`、
  `test_p1_4_5_resolve_plugins_ordering_and_quota_cause_unwrapping`）。
- 出现：2 天（2026-11-30、2026-12-06）。

**ADK 非 partial 错误事件与未持久化的合成 HITL 恢复决策不得伪装成正常完成或孤立 `FunctionResponse`；中断门禁键需在凭证恢复与暂停取消时同步清理。**
- 原因：`_stream_runner_with_translator` 曾无条件输出 `RUN_FINISHED(outcome=None)`，导致 `error_code`/`error_message` 仅出现在日志而非 AG-UI 终态；对未持久化在 ADK Session 中的 `confirm_changes`/`mcp_approval` 直接构造 `FunctionResponse` 会破坏模型工具配对；凭证恢复与取消已暂停 Run 未清理 `_ag_ui_open_interrupts` 会阻断下一轮正常对话。
- 证据：`src/saas_agent/agent_runtime/runner_adapter.py`（`_stream_runner_with_translator`、`terminal_adk_error` -> `RunErrorEvent`；`_prepare_direct_run_invocation` 文本降级；`_run_credential_resume_direct` 清理 `_ag_ui_open_interrupts`）、`src/saas_agent/worker/executor.py`（`request_cancel` 清理暂停中断）与回归测试
  `tests/phase3/test_adk_docs_audit_fixes.py::test_p0_1_adk_error_code_event_surfaces_run_error_instead_of_run_finished`、`test_p0_2_synthetic_confirm_changes_and_mcp_approval_resume_without_function_call_in_session`、`test_p0_3_credential_resume_and_cancel_paused_run_clear_open_interrupts`。
- 出现：1 天（2026-12-06）。

**跨 Provider `fallback_models` 与 `TelemetryConfig` 不得串用主模型 BYOK 密钥或用布尔默认值屏蔽官方开关；`RemoteA2aAgent` 严禁读取本地卡片路径。**
- 原因：不同 Provider 的 `fallback_models` 若继承主模型 OpenAI/Gemini `api_key` 与 `api_base` 会导致凭据跨网关外泄或鉴权失败；将 `TelemetryConfig.adk_experimental_telemetry_opt_in` 默认硬编码为 `False` 会屏蔽 `experimental_features_opt_in` 与 `ADK_EXPERIMENTAL_TELEMETRY*`；`RemoteA2aAgent(agent_card=...)` 传入非 `http(s)://` 字符串可被利用读取宿主机本地 JSON。
- 证据：`src/saas_agent/agent_runtime/model_router.py`（`resolve_adk_model`）、`src/saas_agent/agent_runtime/agent_spec.py`（`collect_agent_provider_targets`）、`src/saas_agent/agent_runtime/runner_adapter.py`（`_build_adk_run_config` 三态、`RemoteA2aAgent` URL 校验）与回归测试
  `tests/phase3/test_adk_docs_audit_fixes.py::test_p0_5_remote_a2a_agent_rejects_local_file_path_agent_card`、`test_p1_4_3_cross_provider_fallback_models_isolate_byok_credentials`、`test_p1_4_6_telemetry_config_tristate_leaves_experimental_opt_in_unset_by_default`。
- 出现：1 天（2026-12-06）。

**工具参数不复用大模型生成参数名来充当分支累计 Token 预算上限。**
- 原因：`spawn_subagent` 曾把分支累计总预算参数命名为 `max_tokens`，导致 GPT 模型按通用 `max_tokens` 语义传入 `30`/`100` 等单次输出长度，进而把包含 system prompt 与工具 schema 的分支累计预算压缩到 30/100，在子 Agent 调用工具后的第 2 轮请求即触发 `QuotaExceededError`。应改为 `max_output_tokens` 并映射到 ADK `GenerateContentConfig.max_output_tokens`（由 GPT 适配器转为 `max_completion_tokens` / `max_tokens` / `max_output_tokens`），与策略层的 `max_subagent_tokens` 累计预算严格分离。
- 证据：`src/saas_agent/agent_runtime/delegation.py`（`spawn_subagent`、`DelegationCoordinator.spawn_subagent`）与 `tests/phase3/test_dynamic_delegation.py::test_spawn_subagent_max_output_tokens_maps_to_gpt_without_capping_branch_budget`（Run `2194cb81-075c-4c76-b21b-ff222c00fc1e` 复现现场）。
- 出现：1 天（2026-11-30）。

**AG-UI 核心引擎与客户端必须在首字吐出前发出/响应进度与思考事件，且 `openai_native` 适配器需透传思考分片，异步恢复任务需在数据库事务提交后调度。**
- 原因：仅在客户端处理 `RUN_STARTED` 无法改善真实连接（SSE/WS/第三方 AG-UI 客户端）在模型首字吐出前与工具等待期的无事件空白；核心引擎在模型调用前未发送 `ACTIVITY_SNAPSHOT(PROGRESS)`、ADK 原生 `OpenAILlm` 忽略 `delta.reasoning_content`/`delta.reasoning`、`EventEngine.subscribe_events` 每次连续 `xread` 后都冗余查库，以及 `RunExecutionCoordinator.resume_paused_run`（`adk_invocation_id` 恢复路径）在 `async with self._db.session(...)` 提交前就 `spawn_invocation_resume_task` 导致新 Run 行偶发不可见。
- 证据：`plugins.py`（`AguiProtocolBridgePlugin` 发射 `ACTIVITY_SNAPSHOT` 进度与 `SubagentEventTracker` 活跃子代理归因；不再回读持久化 `state["_ag_ui_context"]` 避免跨轮泄漏）、`model_router.py`（`SaasOpenAILlm`、`SaasAzureOpenAIResponsesLlm`）、`event_store.py`（连续流跳过冗余查库；`RunEventBatchPublisher` 终态与状态转换事件先提交 PG 再推 Redis 消除终端竞态）、`executor.py`（会话提交后再启动恢复协程，并向 `run_agui_stream` 统一传递合作式 `abort_signal`）、`session_adapter.py`（修复 `DatabaseSessionService.prepare_tables()` 公开方法名、共享 `db_engine` 与 `GetSessionConfig(num_recent_events=0)`）与 `runner_adapter.py`（单轨直连 ADK `Runner` + `EventTranslator`、`resume_adk_invocation_stream` 替换 `AGUIToolset` 为 `ClientProxyToolset` 防 `NotImplementedError`）
  （`tests/phase3/test_console_user_flow.py::test_core_engine_emits_activity_snapshot_progress_before_first_token`、
  `tests/phase3/test_console_user_flow.py::test_openai_native_streaming_surfaces_reasoning_deltas_as_thought_parts`、
  `tests/phase3/test_console_user_flow.py::test_console_renders_agui_lifecycle_reasoning_and_first_token_placeholders`、
  `tests/phase3/test_agui_adk_consistency.py::test_invocation_resume_stream_consistency_cancel_and_final_reply_persistence`、
  `tests/phase3/test_adk_audit_remediation.py::test_prepare_tables_invokes_public_adk_method_against_postgres`、
  `tests/phase3/test_adk_audit_remediation.py::test_agui_context_does_not_leak_across_turns_via_session_state`、
  `tests/phase3/test_adk_audit_remediation.py::test_phase1_resume_invocation_replaces_agui_toolset_and_uses_get_session_config`、
  `tests/phase3/test_adk_audit_remediation.py::test_phase3_shared_db_engine_and_batched_streaming_outbox`）。
- 出现：2 天（2026-11-30、2026-12-01）。

**动态派生子 Agent 默认走最小权限与低推理开销，且 AG-UI 进度快照按子代理隔离 `messageId`、过滤纯空白气泡并发送长等待心跳。**
- 原因：未传 `tools` 时默认继承父 Agent 全量工具与记忆/Artifact 会在每轮请求注入数千 token 的无关 schema（单次简单四则运算耗 46k+ input tokens），推理模型未设默认 `effort` 与兼容采样参数清理会放大延迟并产生告警；所有分支共用同一 `PROGRESS` `messageId` 及空白文本气泡会制造“卡死”错觉。
- 证据：`delegation.py`（`_validate_spawn_tools` 默认 `[]`、`inherit_memory`/`inherit_artifacts` 默认 `False`、`_resolve_unique_subagent_name`）、`model_router.py`（`_resolve_default_responses_reasoning`）、`runner_adapter.py`（`_build_generate_content_config` 剔除推理模型不兼容采样参数、`_WhitespaceMessageGuard`、`_stream_runner_with_translator` 心跳）、`plugins.py`（`_progress_msg_id_for`、`drain_waiting_heartbeats`、`UsageMeteringPlugin` 单轮耗时日志）与 `postgres_memory_service.py`（无候选记忆跳过 embedding）；回归测试 `tests/phase3/test_dynamic_delegation.py::test_spawn_subagent_least_privilege_non_ascii_names_and_reasoning_defaults` 与 `tests/phase3/test_console_user_flow.py::test_progress_heartbeat_subagent_message_id_and_whitespace_suppression`（Run `5a7cb4ee-07b4-4133-8a7d-8041ed1fb954` 排障现场）。
- 出现：1 天（2026-12-01）。

**OpenAI SSE 流内 `200 OK` 后的瞬态错误需在首包输出前独立重试并补注 `status_code`。**
- 原因：OpenAI Python SDK 的 `max_retries` 只在收到响应头前生效；上游网关返回 `HTTP 200 OK` 后再在 SSE 帧内下发 `{"error": {"message": "Upstream service temporarily unavailable"}}` 或 `"Upstream HTTP/2 stream failed"` 时，`AsyncStream.__stream__` 会抛出 `status_code=None` 的 `openai.APIError`，既不会触发 SDK 重试，也会让 ADK `FallbackModel` 因缺少 `status_code` 而跳过容灾切换。必须在未产出任何 `LlmResponse`（`yielded_any=False`）前按瞬态白名单退避重试（绝不在已产出部分响应后或对 4xx/取消错误重试），并在耗尽后补注 `503`/`502`/`504`/`429`/`500` 以支持 `FallbackModel`。
- 证据：`src/saas_agent/agent_runtime/model_router.py`（`is_transient_openai_stream_error`、`annotate_transient_openai_status_code`、`iter_openai_stream_with_retry`、`SaasOpenAILlm._generate_content_streaming`）、`src/saas_agent/agent_runtime/openai_responses_adapter.py`（`_SaasOpenAIResponsesMixin.generate_content_async`）与回归测试 `tests/phase3/test_console_user_flow.py::test_openai_native_and_responses_retry_transient_sse_errors_before_first_chunk`（Run `b4197cdb-d722-47ed-9cc3-a5daf3337141`、`e8fe39db-44bb-4d07-b689-a9228120d210` 排障现场）。
- 出现：1 天（2026-12-01）。

**配置了 `sub_agents`（或存在 ADK 转移目标）的 `LlmAgent` 不得在 `enabled_tools` 中重复启用静态 `transfer_to_agent`，且构建期须按工具名去重。**
- 原因：Google ADK 的 `_AgentTransferLlmRequestProcessor` 会在 `_get_transfer_targets(agent)` 非空时自动生成并注入带 `enum` 约束的 `TransferToAgentTool(name="transfer_to_agent")`；若同时在 `enabled_tools` 中配置静态 `transfer_to_agent`，`LlmRequest.append_tools` 会向模型同时下发两个同名 `transfer_to_agent` 声明，导致 LiteLLM/OpenAI/DeepSeek 直接拒绝请求（`Tool names must be unique`）。
- 证据：`src/saas_agent/api_gateway/routers/console.py`（`subagents_delegation.enabled_tools` 改为 `[]`）、`src/saas_agent/agent_runtime/runner_adapter.py`（`_sanitize_agent_tree_tools`、`_tool_declaration_name`）与回归测试 `tests/phase3/test_console_user_flow.py::test_subagent_delegation_deduplicates_transfer_to_agent_and_console_preset`（Run `7321bebd-3305-48dd-8b8b-3e41854d0d64` `/console` 任务 08 排障现场）。
- 出现：1 天（2026-12-01）。

**Agent 注册工具引用键名统一为 `config.registered_tool_slugs`，严禁写入 `registered_tool_ids`；写入校验须拦截错键。**
- 原因：`RunExecutionCoordinator._hydrate_registered_tools` 只读取 `config.registered_tool_slugs` 按 slug 水合 `tool_registrations`；若预置脚本或调用方误写为 `registered_tool_ids` 且写入端未拦截，Agent 会被静默保存为无工具状态（表现为运行期完全无法调用已注册的 OpenAPI 工具）。写入校验放在 `validate_agent_config_payload` 而非 `_TYPO_CONFIG_KEYS`，以免破坏尚未重刷的存量库内 Agent。
- 证据：`scripts/provision_demo.py`、`src/saas_agent/agent_runtime/agent_spec.py`（`validate_agent_config_payload`）与回归测试 `tests/phase3/test_openapi_header_state_mapping.py::test_agent_write_rejects_registered_tool_ids_typo_without_breaking_legacy_spec`、`test_provision_scripts_and_openapi_tool_hydration_use_registered_tool_slugs`（OpenAPI 工具按 slug 水合排查现场）。
- 出现：1 天（2026-12-10）。

**可选增强型子工具（如 `generate_a2ui`）必须捕获非取消的 LLM/流式异常并按瞬态重试或文本降级，且仅在产出完整参数后成对发射内部 `TOOL_CALL_START`/`END`。**
- 原因：`iter_openai_stream_with_retry` 只在首包前重试；当 `generate_a2ui` 子调用在流式吐出部分 `render_a2ui` 分片后于流中途遇到上游瞬态 `openai.APIError` 时，底层无法自动重试。`SaasA2UISubAgentTool.run_async` 若只捕获 `TimeoutError` 而不捕获 `Exception`（透传 `asyncio.CancelledError`），会导致已完成全部正文输出的主 Run 被可选卡片工具拖垮为 `AGENT_EXECUTION_ERROR`，且提前发射的 `TOOL_CALL_START(render_a2ui)` 永不闭合。
- 证据：`src/saas_agent/agent_runtime/a2ui_service.py`（`_is_transient_a2ui_llm_error`、`SaasA2UISubAgentTool.run_async`、`a2ui_llm_error` 降级与每轮独立 `attempt_tool_call_id` 原子事件配对）与回归测试 `tests/phase3/test_a2ui_hardening.py::test_a2ui_transient_midstream_api_error_retries_and_succeeds`、`test_a2ui_exhausted_transient_api_error_degrades_to_text_without_crashing`、`test_a2ui_non_transient_400_error_degrades_immediately_without_retries`、`test_a2ui_timeout_leaves_no_orphan_render_tool_call`、`test_a2ui_cancelled_error_propagates_without_swallowing`、`test_a2ui_express_mode_llm_error_degrades_to_text`（Run `d99c65dc-ed4b-443e-95d9-2699da6cb541` 排查现场）。
- 出现：1 天（2026-12-12）。

**适配器调用 ADK 私有辅助函数时须在模块导入期检测新参数签名，且用 `-o "pythonpath=src"` 对 `.venv` 已发版依赖回归验证。**
- 原因：`pyproject.toml` 的 `pytest` `pythonpath` 曾优先挂载了本地未发版 `adk-python` 源码目录（已在 commit `a646e88ae` 为 `_function_declaration_to_response_tool` 新增 `fenced` 参数），掩盖了与生产/PyPI `google-adk==2.17.1` 的签名差异，导致线上 `openai_responses` 只要挂载函数工具即抛出 `TypeError: _function_declaration_to_response_tool() got an unexpected keyword argument 'fenced'`。
- 证据：`src/saas_agent/agent_runtime/openai_responses_adapter.py`（`_supports_keyword_arg`、`_RESPONSE_TOOL_SUPPORTS_FENCED`、`_extract_adk_tools_from_config`）与回归测试 `tests/phase3/test_openai_responses_native_tools.py::test_extract_adk_tools_fenced_arg_compatibility`（线上 `openai_responses` BYOK 报错排查现场）。
- 出现：1 天（2026-12-20）。

**OpenAI Responses 中转网关可能拒绝 `stream=False`（如 `400 No available accounts`），需在适配器内对非流式调用提供流式聚合回退并在 `/evaluate`、`/optimize` 转换上游 SDK 异常。**
- 原因：ADK `EvaluationGenerator._generate_inferences_from_root_agent` 默认使用 `StreamingMode.NONE`（`stream=False`），部分 Responses 中转账号池会以 `openai.BadRequestError: Error code: 400 - No available accounts` 拒绝带工具/指令的非流式请求，而同一请求 `stream=True` 正常返回；同时 `eval_optimizer.py` 未将上游 `openai.APIError` / `httpx.HTTPError` / `google.genai.errors.APIError` 转为结构化 `UpstreamServiceError`，导致 `/evaluate` 直接返回无结构的 `500 Internal Server Error`。注意上游鉴权错误必须映射为 `502`（而非 `401`），避免管理后台 `apiClient.ts` 误判为 SaaS JWT 过期。
- 证据：`src/saas_agent/agent_runtime/openai_responses_adapter.py`（`_should_fallback_non_stream_to_stream`、`_SaasOpenAIResponsesMixin.generate_content_async`）、`src/saas_agent/agent_runtime/eval_optimizer.py`（`_translate_upstream_llm_error`）、`src/saas_agent/domain/exceptions.py`（`UpstreamServiceError`）、`src/saas_agent/main.py`（`_handle_upstream_service_error`）与回归测试 `tests/phase3/test_openai_responses_native_tools.py::test_non_stream_falls_back_to_streaming_on_no_available_accounts_and_stream_required`、`tests/phase3/test_eval_optimize_byok.py::test_evaluate_and_optimize_translate_upstream_llm_errors_to_structured_5xx`（线上 `POST /v1/agents/be7b3505-43fe-426b-b9e2-68104e9f855c/evaluate` 500 排查现场）。
- 出现：1 天（2026-12-21）。

**跨层流式与实时事件能力必须通过真实 ADK `Runner` / `BaseLlmFlow` + `AGUIEventSanitizer` 垂直切片测试验证中间事件时序与无副作用，禁止仅靠两端 `SimpleNamespace` 孤立单测或仅断言终态事件交付。**
- 原因：`SaasOpenAIResponsesLlm` 曾为 `provider_native_stream_event` 与未附着 `parts` 的 `saas_streaming_fc` 尾帧构造 `content=None` 的 `partial=True` `LlmResponse`，被 ADK `BaseLlmFlow._postprocess_async` 静默丢弃（直到 `response.completed` 才一次性到达终态 `provider_native_tool_result`）；而原有测试直接调用 `llm.generate_content_async` 并手造 `SimpleNamespace` 调 `_extract_adk_supplemental_agui_events`，唯一的 `run_agui_stream` 用例也只断言了终态结果，导致拼缝故障长期潜伏。
- 证据：`src/saas_agent/agent_runtime/openai_responses_adapter.py`（`_SaasStreamAccumulator.process_event`、`_extract_native_item_summary_fields`）、`src/saas_agent/agent_runtime/runner/event_helpers.py`（`ProviderNativeStreamTracker`、`build_provider_native_progress_activity_content`）、`src/saas_agent/agent_runtime/plugins.py`（`AguiProtocolBridgePlugin.sync_provider_native_progress`）、`src/saas_agent/agent_runtime/runner/stream_executor.py`、`src/saas_agent/event_engine/invariants.py`（`RunStreamInvariantMonitor`）与回归测试 `tests/phase3/test_openai_responses_native_tools.py::test_runner_e2e_streams_native_tool_progress_and_activity_snapshot_before_text`、`test_runner_e2e_emits_openai_function_call_end_before_final_response`、`test_gemini_partial_native_tool_tracker_deduplicates_and_bridges`、`tests/phase3/test_streaming_seam_invariants.py`（2026-12-31 `web_search` 20s 后一次性到达排查现场）。
- 出现：1 天（2026-12-31）。

## 应用隔离、安全与数据

**下发给客户端的状态按白名单过滤，内部前缀默认不外泄。**
- 原因：ADK session state 中 `app:*`、`_adk_*` 等键属于服务端内部或跨用户范围。
- 证据：P3 审计修复 #2，`AGUIEventSanitizer` 对 `STATE_SNAPSHOT` / `STATE_DELTA`
  只放行 `user:` 前缀（`test_p3_scoped_state_allowlist_and_sanitizer_user_prefix`）；
  2026-12-06 扩展：`GET /v1/conversations/{id}/state` 对 `user_state` 同步经 `is_internal_state_key` 白名单过滤非公开 `user:` 键，且 `AppBoundA2aSessionService` 使用基于 `uuid5` 的规范化 `app_<hex>_u_<32hex>` 与 `PostgresArtifactService`（支持 rewind 墓碑、`artifact://` 引用校验与 `pg_advisory_xact_lock`）隔离解析器对齐
  （`tests/phase3/test_adk_docs_audit_fixes.py::test_p0_4_conversation_state_endpoint_filters_non_whitelisted_user_state`、`test_p1_2_5_postgres_artifact_service_tombstone_ref_and_concurrent_save`、`test_p1_2_6_a2a_session_service_normalizes_user_id_for_parse_adk_scope`）。
- 出现：2 天（2026-11-29、2026-12-06）。

**ORM 模型与迁移 / DDL 一起改，并用测试核对二者一致。**
- 证据：P3 审计修复 #1，`AdkToolCredentialModel` 存在重复字段，与 Postgres DDL 不一致
  （`test_p3_adk_tool_credential_model_cleanup_and_schema_consistency`）。
- 出现：1 天（2026-11-29）。

**新增业务表的 Alembic 迁移必须调用 `build_rls_setup_sql()`，不得手写局部 RLS 策略而漏掉 `saas_app_rls` 授权；且 `build_rls_setup_sql()` 须兼容非 `CREATEROLE` 数据库所有者。**
- 原因：`0019_agent_routines` 手写了 `ENABLE/FORCE ROW LEVEL SECURITY` 与 `CREATE POLICY`，未调用 `build_rls_setup_sql()` 或授权 `saas_app_rls`；测试环境由 `init_database_schemas()` 自动调用 `build_rls_setup_sql()` 掩盖了漏授权，导致仅执行 `alembic upgrade head` 的生产环境在 `GET /v1/routines?limit=200` 与 `RoutineScheduler.tick()` 上报错 `permission denied for table agent_routines`。此外 `build_rls_setup_sql()` 无条件执行 `ALTER ROLE saas_app_rls ...`，在非 `CREATEROLE` 的库所有者账号下会失败。
- 证据：`src/saas_agent/infra/database.py`（`build_rls_setup_sql` 条件化 `ALTER ROLE` 与 `ALTER DEFAULT PRIVILEGES`）、`alembic/versions/0019_agent_routines.py`、`alembic/versions/0020_rls_grants_and_defaults.py`、`tests/phase3/test_p2_recipes_upgrades.py::test_p2_agent_routines_rls_grants_and_migration_0020`（线上 `GET /v1/routines?limit=200` 500 排查现场）。
- 出现：1 天（2026-12-20）。

**每个 Alembic 迁移的 `revision` 字符串长度不得超过 32 个字符。**
- 原因：Alembic 默认将 `alembic_version.version_num` 建为 `VARCHAR(32)`；超出长度会在 `alembic upgrade head` 执行 `UPDATE alembic_version` 时抛出 `value too long for type character varying(32)` 并回滚整个迁移。
- 证据：`alembic/versions/0027_p0_perf_and_recovery_indexes.py`（原 `0027_p0_perf_and_recovery_indexes` 34 字符导致线上部署失败，缩短为 `0027_p0_perf_recovery_indexes` 29 字符）与守卫测试 `tests/phase3/test_p2_containers_ci_and_docs_consistency.py::test_alembic_revision_ids_fit_default_varchar32`。
- 出现：1 天（2026-12-25）。

**不支持的配置值立即报错，不悄悄退回默认实现。**
- 证据：P2 审计修复 #3，`create_artifact_service` 对 `s3` 与未知 backend 改为 fail-loud
  （`test_p2_pluggable_artifact_blob_store_filesystem_and_factory`）；
  P3 审计修复 #3，`ModelArmorPlugin` 缺配置或依赖时同样报错；
  P0 商业化加固，`Settings.validate_secrets` 在 `environment=production` 时拒绝仓库公开默认密钥与短于 32 字符的密钥
  （`test_p0_production_rejects_default_or_weak_secrets`）。
- 出现：1 天（2026-11-29）。

**声称生效的安全策略与配额必须在执行路径上真正拦截，并用负向测试验证。**
- 原因：仅在事务里 `set_config('app.current_app_id', ...)` 而不建 `CREATE POLICY` / `FORCE ROW LEVEL SECURITY` / 非超级用户事务角色，或仅在模型上存 `tpm_limit` 而不接入 `AppRateLimiter`，会导致安全与配额只停留在字段层。
- 证据：P0 商业化加固，补齐 14 张业务表的 PostgreSQL RLS 策略与 `saas_app_rls` 角色降权（`test_p0_postgresql_rls_enforced_at_database_engine_level`）、`AppRateLimiter.check_tpm` 强制拦截（`test_p0_tpm_rate_limit_enforcement`）以及 `POST /v1/apps`（原 `/v1/tenants`，2026-11-30 已重命名为 `App`）的 `require_platform_admin` 鉴权（`test_p0_app_bootstrap_requires_platform_admin_key`）；基线收口修复 `POST /v1/platform/plans` 改用 `require_platform_admin` 拦截普通 `PlatformUser` 越权创建全局套餐（`tests/phase3/test_baseline_bugfixes.py::test_platform_user_cannot_create_global_plan_requires_platform_admin`）。
- 出现：2 天（2026-11-29、2026-12-01）。

## 计量与状态

**计量和状态如实记录，没有发生的不编造。**
- 原因：用量和任务状态直接影响计费与客户端判断。
- 证据：P0 审计修复 #4，零 LLM 调用的 Run 记录真实的 0 token，而不是估算值
  （`test_p0_zero_usage_workflow_does_not_fabricate_billing_tokens`）；
  P1 审计修复 #2，A2A 返回真实的 `completed` / `input-required` / `failed` 并持久化 `RunModel`
  （`test_p1_a2a_truthful_states_task_query_and_plugin_cleanup`）。
- 出现：1 天（2026-11-29）。

## 并发与资源生命周期

**跨 Run 共享的对象不在单次 Run 中被修改或关闭。**
- 原因：缓存的 Agent 蓝图、池化的 MCP 连接被一次 Run 改动或关闭，会影响并发中的其他 Run。
- 证据：P0 审计修复 #2，Workflow LLM 节点每次 Run 使用浅拷贝再替换 `AGUIToolset()`
  （`test_p0_workflow_llm_agui_toolset_and_agent_tool_isolation`）；
  P2 审计修复 #1，`_PooledMcpToolset` 不再被单次 `Runner.close()` 关闭
  （`test_p2_scoped_agent_blueprint_cache_and_pooled_mcp_lifecycle`）；
  Stage 1/3 审计修复：`_BlueprintCacheEntry` 增加 `acquire_blueprint_lease` 引用计数防止驱逐提前关停在飞连接，
  `_shallow_copy_agent_tree` 深度克隆 `AgentTool` 包装子树
  （`tests/phase3/test_stage1_audit_fixes.py::test_stage1_mcp_pool_lease_defers_force_close_until_inflight_run_exits`、
  `tests/phase3/test_stage3_stream_and_isolation.py::test_stage3_shallow_copy_and_replace_agui_toolset_descends_into_agent_tool`）。
- 出现：2 天（2026-11-29、2026-11-30）。

## 文档

**新增模块或路由时，同一改动里更新 README 目录结构。**
- 证据：2026-11-29 建立文档分工时发现 README 目录树缺少
  `agent_runtime/openai_responses_adapter.py`、`agent_runtime/provider_tools.py`、
  `api_gateway/routers/agui.py`、`api_gateway/routers/console.py`，已补上。
- 出现：1 天（2026-11-29）。

## 前端管理后台

**Refine v5 `useCustom()` 的 `result.data` 在加载中/禁用时返回真值 `EMPTY_OBJECT`（`{}`），禁止直接解引用嵌套字段，统一经 `getCustomData` / `getCustomList` 读取 `query.data?.data`。**
- 原因：`@refinedev/core` v5 `useCustom` 源码以 `queryResponse.data?.data || EMPTY_OBJECT` 构造 `result.data`，导致首屏加载期间 `overview` 为 `{}`（真值），`overview?.usage.total_tokens` 立即抛出 `Uncaught TypeError: Cannot read properties of undefined (reading 'total_tokens')` 并触发整页白屏；列表场景直接写 `result?.data || []` 也会向 Ant Design `<Table>` 传入 `{}`。
- 证据：`admin/src/lib/refineHelpers.ts`（`getCustomData`、`getCustomList`）、`admin/src/components/ErrorBoundary.tsx`、`admin/src/pages/dashboard/DashboardPage.tsx`（及 `AppShow.tsx`、`AgentShow.tsx`、`AgentForm.tsx`、`CredentialList.tsx`、`BillingPage.tsx`、`MediaAdminPage.tsx`）、回归测试 `admin/tests/provider.test.ts`（`/admin/` 登录后白屏现场）。
- 出现：1 天（2026-12-04）。

**`localStorage` 持久化的 `activeApp` 必须在 `authProvider.check()`、`AppHeader.loadApps()`、删除应用及 `/v1/apps/{id}/token` 404 / 403 `"App is deleted"` 时对账与自愈，且切换平台账号时清空旧账号 `activeApp`。**
- 原因：缓存的 `activeApp.id` 在应用被删除、不可访问或切换账号后仍然残留，`authProvider.check()` 仅校验 `/v1/platform/auth/me`、`AppHeader.loadApps()` 仅在 `!activeApp?.id` 时选择应用、`apiClient.ts` 对 `/token` 404 静默返回 `null` 且未对并发 `401` 重试去重，导致进入 `/admin/billing` 等应用级页面时并发触发多个 `POST /v1/apps/<stale-id>/token` 404 `NOT_FOUND` 报错。
- 证据：`admin/src/lib/authStore.ts`（`setPlatformSession` 按 `platformUser.id` 隔离 `activeApp`）、`admin/src/lib/apiClient.ts`（`reconcileActiveApp`、`refreshAppTokenForCurrentContext`、`apiRequest` 401/403 自愈）、`admin/src/providers/authProvider.ts`（`check`）、`admin/src/providers/dataProvider.ts`（`deleteOne`）、`admin/src/components/AppHeader.tsx`（`loadApps`、`handleSwitchApp`）与回归测试 `admin/tests/provider.test.ts`（`authStore.setPlatformSession preserves activeApp for same user and clears it on user switch`、`apiRequest deduplicates concurrent 404 /token recovery for missing appToken and expired appToken`、`apiRequest clears activeApp when /token returns 404 and GET /v1/apps is empty`、`apiRequest recovers on 403 App is deleted and does not switch on 403 App is suspended`、`authProvider.check reconciles stale activeApp before authenticated pages mount`、`saasAgentDataProvider.deleteOne clears and reconciles activeApp when deleting active app`；`https://agent.bahew.com/admin/billing` 报错现场）。
- 出现：1 天（2026-12-26）。

**可选单例状态查询接口（如当前 App 订阅）在尚未初始化时应返回 `200 OK` + `null`，而不是 `404 Not Found`。**
- 原因：新建 App 尚未订阅套餐时无 `subscriptions` 行，后端直接抛出 `404` 会在 `/admin/billing` 页面触发红色网络报错与 Refine 默认错误弹窗，即使页面已正确渲染“当前应用尚未订阅套餐”空态。
- 证据：`src/saas_agent/api_gateway/routers/billing.py`（`get_app_subscription` 改为 `Optional[SubscriptionResponse]` 并在无订阅时返回 `None`）、`admin/src/lib/refineHelpers.ts`（`getCustomData` 将 JSON `null` 归一化为 `undefined`）、`admin/src/pages/billing/BillingPage.tsx`（`subQuery` 增加 `errorNotification` 404 防御）与回归测试 `tests/phase3/test_p2_billing_quotas_dashboard_sdks.py::test_p2_billing_plans_wallet_deduction_and_402_enforcement`、`admin/tests/provider.test.ts`（`getCustomData normalizes null responses to undefined`）。
- 出现：1 天（2026-12-28）。

**所有在线支付门控 UI（充值区、套餐卡片、套餐表格、收银台）必须复用统一支付就绪判断，禁止单处残留 `stripe_checkout_enabled` 判断。**
- 原因：接入支付宝/微信支付后，`BillingPage.tsx` 仅在充值区改用聚合字段 `anyOnlinePaymentEnabled`，而「可用计费套餐」卡片视图与表格视图仍硬编码 `!wallet?.stripe_checkout_enabled`，导致未配置 Stripe 时即便支付宝与微信支付已就绪，付费套餐仍被禁用并显示 `"请联系超管开通"`；且卡片视图三元表达式漏掉了 `!isPlatformAdmin &&`，收银台弹窗也缺少对 `wallet` 就绪字段的回退。
- 证据：`admin/src/lib/billingHelpers.ts`（`resolvePaymentReadiness`、`resolvePlanActionState`）、`admin/src/pages/billing/BillingPage.tsx`（卡片视图、表格视图、`openCheckoutModal`、收银台 Modal）、`admin/src/providers/dataProvider.ts`（`inferPlaneForUrl` 将 `/v1/billing/payment-providers` 归入 `none`）与回归测试 `admin/tests/provider.test.ts`（`resolvePaymentReadiness and resolvePlanActionState support Alipay/WeChat without Stripe`、`inferPlaneForUrl routes platform, app, and platform_admin paths accurately`；`https://agent.bahew.com/admin/billing` 现场反馈）。
- 出现：1 天（2026-12-28）。

**开通或续期付费套餐的所有订阅入口必须复用统一计算函数入账 `套餐价格 + 额外赠送额度`，且管理后台文案与计算公式保持一致。**
- 原因：`_apply_subscription_and_grant` 与 `subscribe_developer_plan` 曾仅把 `monthly_credits_micros`（如 Indie `$4`）加到信用钱包，漏加了套餐本金 `price_cents_monthly * 10_000`（如 `$19`），且 `/admin/billing` 将该字段文案写成“月赠额度”，未能表达用户最终获得的可用余额是 `套餐价格 + 额外赠送额度`。
- 证据：`src/saas_agent/api_gateway/routers/billing.py`（`_compute_plan_grant_micros`、`_format_plan_grant_description`、`_apply_subscription_and_grant`、`subscribe_developer_plan`）、`admin/src/lib/billingHelpers.ts`（`computePlanCreditBreakdown`）、`admin/src/pages/billing/BillingPage.tsx` 与回归测试 `tests/phase3/test_developer_pricing_byok_e2b_and_metering.py::test_plan_subscription_and_renewal_credit_price_plus_bonus`、`tests/phase3/test_p2_billing_quotas_dashboard_sdks.py::test_p2_billing_plans_wallet_deduction_and_402_enforcement`、`admin/tests/provider.test.ts`（`computePlanCreditBreakdown returns plan price + extra bonus = total wallet credit`；2026-12-29 用户纠错）。
- 出现：1 天（2026-12-29）。

## SDK 与接口契约

**服务端代码接口改动（路径、字段、默认值、类型、返回结构）必须在同一改动中同步更新四端 SDK（Python、TypeScript、Android、Swift）及其测试与 `INTEGRATION.md`。**
- 原因：此前 `agents.md` §13 只点名 Android 与 TypeScript，且缺少自动化契约守卫，导致四端 SDK 陆续出现漂移：缺失终端用户接口（`/v1/users/me/token`、`/v1/users/me/usage/records`、`/v1/models`、`/v1/conversations/{id}/{adk-sessions,artifacts*}`、`/v1/knowledge-bases` 只读查询与 `/v1/sandboxes`）、Python 服务端辅助接口缺字段/技能 ZIP 上传、Swift 默认值与 `expiresAt` 类型错配（`"720p"` vs `"768P"`、`eventType="custom"` vs `"event"`、`Double?` vs `Int64?`）、Python `create_conversation(title=None)` 发送 `null` 触发 422 以及 `user_credentials` 未 URL 编码。
- 证据：2026-12-26 全量审计与同步修复（`sdk/{python,typescript,android,swift}/`、`docs/code-standards.md`“服务端代码接口修改必须同步四端 SDK”）与守卫测试 `tests/phase3/test_p2_containers_ci_and_docs_consistency.py::test_all_four_sdks_cover_core_end_user_routes_and_sync_rule_documented`。
- 出现：1 天（2026-12-26）。

## 已晋升到代码标准

这些教训已在 3 个以上不同日期出现，规则和证据见
[docs/code-standards.md](docs/code-standards.md)，评审仍逐条检查。

- 同一能力的每条调用路径都走同一个统一入口（2026-11-29、2026-11-30、2026-12-19）：见 [docs/code-standards.md](docs/code-standards.md#同一能力的每条调用路径都走同一个统一入口)。
