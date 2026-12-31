# AG-UI 事件转换、序号、持久化与重放

> 源码：`src/saas_agent/event_engine/sanitizer.py`、`src/saas_agent/event_engine/invariants.py`、`src/saas_agent/event_engine/event_store.py`、`src/saas_agent/api_gateway/routers/{agui,runs,ws}.py`

## 职责与边界

- **负责**：
  - 通过 [`AGUIEventSanitizer`](../../src/saas_agent/event_engine/sanitizer.py) 强制校验并清洗 `ag_ui.core.BaseEvent`：确保输出严格符合官方 AG-UI 1.0 事件语义，控制内部推理透传等级，并过滤非公开状态键。
  - 通过 [`EventEngine`](../../src/saas_agent/event_engine/event_store.py) 实现 **PostgreSQL Transactional Outbox + Redis Streams 实时分发**，为每个 Run 分配单调递增序号 `seq`（1..N），支持 `Last-Event-ID` 与 `?after_seq=` 断线重放以及 Redis 故障时的 PostgreSQL 自动回退。
  - 通过 [`project_client_identifiers`](../../src/saas_agent/api_gateway/routers/agui.py) 将服务端内部 UUID 投影回客户端原始 `threadId` / `runId` / `parentRunId`。
- **不负责**：
  - ADK `Runner` 流式执行编排与子代理树构建（见 [agent-runtime.md](agent-runtime.md)）。
  - Live BIDI 高频瞬态音频帧持久化（瞬态音频与未定稿字幕仅直推 WebSocket，见 [live-bidi.md](live-bidi.md)）。

## 数据归属与事实来源

- **PostgreSQL 权威表**：`run_events`（`APP_ID_RLS_TABLES`，受 `FORCE RLS` 保护），唯一约束 `UQ(run_id, seq)`，索引 `idx_run_events_run_seq` 与 `idx_run_events_outbox_pending`。
- **Redis Stream**：`agui:stream:run:{run_id}`（`maxlen=10000`、`EXPIRE = redis_stream_ttl_seconds`），仅作实时分发加速层，PostgreSQL 为唯一持久化事实来源。

## 主要运行路径

1. **入站与出站状态白名单过滤（[`sanitizer.py`](../../src/saas_agent/event_engine/sanitizer.py)）**：
   - [`filter_inbound_client_state`](../../src/saas_agent/event_engine/sanitizer.py) 拒绝客户端覆写 `system:`、`app:`、`_adk_`、`ui:register:`、`ui:emitted:` 等内部前缀键。
   - [`filter_public_state`](../../src/saas_agent/event_engine/sanitizer.py) / [`filter_public_state_delta`](../../src/saas_agent/event_engine/sanitizer.py) 对下发给客户端的 `STATE_SNAPSHOT` / `STATE_DELTA` 仅放行显式白名单内的 `user:*` 键（经 [`validate_user_scoped_state_whitelist`](../../src/saas_agent/event_engine/sanitizer.py) 校验）。
2. **多模型流式工具参数、服务端原生工具实时进展与 ADK 2.17 元数据透传（[`event_helpers.py`](../../src/saas_agent/agent_runtime/runner/event_helpers.py)、[`openai_responses_adapter.py`](../../src/saas_agent/agent_runtime/openai_responses_adapter.py)）**：
   - [`SaasEventTranslator`](../../src/saas_agent/agent_runtime/runner/event_helpers.py) 同时支持 OpenAI `saas_streaming_fc` 原始 JSON delta、多调用/嵌套对象与数组 JSONPath `partial_args`（Gemini / LiteLLM / Anthropic，含空容器 `[]`/`{}` 与省略 `will_continue` 的尾片闭合）及 Interactions API 原始字符串 `partial_args`；并在主 Run、凭证恢复、崩溃恢复与 Live 流统一透传 `streaming_function_call_arguments`。
   - **服务端原生工具实时推流与 `PROGRESS` 桥接**：OpenAI Responses 适配器的全部 `partial=True` `provider_native_stream_event`（`web_search`、`file_search`、`code_interpreter`、`remote_mcp`、`remote_mcp_list_tools`、`mcp_approval_request`、`image_generation` 含 `partial_image_b64`、`annotation`）以及未附着 `parts` 的 `saas_streaming_fc` 尾帧（`phase="end"`）均携带空载体 `content=types.Content(role="model", parts=[])`，确保穿过 ADK `BaseLlmFlow._postprocess_async` 而非被静默丢弃；`ProviderNativeStreamTracker` 同时为 Gemini partial 分片（`grounding_metadata`、`url_context_metadata`、`executable_code`、`code_execution_result`）生成去重后的增量 `CUSTOM("provider_native_tool_progress")`。除 `annotation` 与高频 `code_delta` / `arguments_delta`（仅首个分片）外，所有原生工具生命周期进展同步经 `AguiProtocolBridgePlugin.sync_provider_native_progress` 桥接为 `ACTIVITY_SNAPSHOT(activityType="PROGRESS", content.phase="provider_native_tool")`，并对齐等待期心跳避免被覆盖回 `llm_generating`。
   - [`_extract_adk_supplemental_agui_events`](../../src/saas_agent/agent_runtime/runner/event_helpers.py) 在非 partial 终态事件上透传 `adk_tool_display_names`（`adk:tool_display_names` / `BaseTool.title`）、经 ADK `public_metadata()` 脱敏并剥离桥接键后的 `adk_custom_metadata`、`adk_control_action`（`transfer_to_agent` / `transfer_reason` / `escalate` / `route`）与按需发射的 `adk_response_metadata`（`cache_creation_token_count`、`cache_metadata`、`interaction_id`、`environment_id`、`avg_logprobs`、`logprobs_result`、非 `STOP` `finish_reason`）。
3. **分级推理透传**：未开启 `capabilities.reasoning.supported=True` 时，将 `REASONING_*` / `part.thought` 收敛为 `STEP_STARTED(stepName="thinking")` / `STEP_FINISHED`；显式开启时按 AG-UI 1.0 透传官方 `REASONING_*`（及可选 `encrypted=True`）。
4. **高吞吐批量 Outbox 发布（[`RunEventBatchPublisher`](../../src/saas_agent/event_engine/event_store.py)）**：
   - 流式增量分片实时 `XADD` 到 Redis Streams，并按阶段边界/批量窗口合并写入 PostgreSQL `run_events`。
   - **终态强一致红线**：终态及状态转换事件（`RUN_FINISHED`、`RUN_ERROR` 或携带 `after_append` 回调的事件）必须先提交 PostgreSQL 再推送 Redis Stream，确保客户端见到终态时轮询 `/v1/runs/{id}` 立即可见终态状态。
   - 后台协程 `_relay_loop` 经 Redis 互斥锁 `"outbox_relay"` 补发 `outbox_published=False` 的事件；`rebuild_redis_stream_from_postgres` 支持 Redis 数据丢失后的全量重建。
4. **多协议统一出口**：
   - `POST /v1/agents/{id}/agui`、`POST /v1/conversations/{id}/agui`（[`agui.py`](../../src/saas_agent/api_gateway/routers/agui.py)）与 `POST /v1/conversations/{id}/runs` / `GET /v1/runs/{id}/events`（[`runs.py`](../../src/saas_agent/api_gateway/routers/runs.py)）共用 `EventEngine.subscribe_events` 与零缓冲 `EventSourceResponse`。
   - `GET /v1/ws/conversations/{id}`（[`ws.py`](../../src/saas_agent/api_gateway/routers/ws.py)）对持久化事件同样复用 `EventEngine`。

## 重要约束与失败行为

- Redis `XREAD` 不可用或发生序号断层（gap）时，自动无缝回退至 PostgreSQL `list_events_after_seq` 追平，保证事件不丢不重且严格按 `seq` 递增。
- `GET /v1/runs/{id}/events` 在打开 SSE 响应前预校验 `app_id` 与 `user_id` 归属权，越权请求同步返回 `404`/`403`。
- **运行期不变量探针（[`invariants.py`](../../src/saas_agent/event_engine/invariants.py)）**：`RunStreamInvariantMonitor` 在主 Run 与 `invocation_id` 恢复路径旁路观测经过 `AGUIEventSanitizer` 后的事件，在正常完成时校验 5 项静默退化不变量（`native_tool_missing_progress`、`unbalanced_tool_calls`、`unbalanced_text_messages`、`zero_tokens_with_llm_calls`、`slow_first_event_without_progress`），异常仅打 `WARNING` 日志并递增 Prometheus 计数器 `saas_agent_stream_invariant_violations_total{model_provider, invariant}`，不中断业务执行。
- **跨四端黄金事件流契约**：`tests/fixtures/agui_golden_streams/openai_responses_native_tools.jsonl` 作为后端真实流式输出与 Python / TypeScript / Android / Swift 四端 SDK `AguiEventReducer` 共用的黄金回放磁带，防止拼缝漂移。

## 验证命令与测试覆盖

```powershell
.venv\Scripts\python.exe -m pytest -o "pythonpath=src" tests/phase3/test_streaming_seam_invariants.py tests/phase3/test_openai_responses_native_tools.py tests/mvp/test_decoupled_run_and_reconnect.py tests/phase3/test_agui_adk_consistency.py -v
```
