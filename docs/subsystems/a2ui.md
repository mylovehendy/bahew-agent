# A2UI 生成式跨端界面协议与动态 Catalog（Web / Android / iOS）

## 职责与边界

- **负责**：
  - 基于官方 `a2ui-agent-sdk`、`a2ui-core`、`ag-ui-adk`（`>=0.15.1`）与 `ag-ui-a2ui-toolkit` 统一提供 **A2UI 1.0（默认）与 v0.9（向后兼容）** 协议的 Schema 管理、提示词生成、验证、恢复重试与协议封装（[`a2ui_service.py`](../../src/saas_agent/agent_runtime/a2ui_service.py)）。
  - 提供内置 `BasicCatalog`（18 个基础组件 + 14 个基础函数）与面向 Web / Android / iOS 统一消费的 **`SaaS Universal Catalog`**（`https://saasagent.dev/a2ui/v1_0/universal_catalog.json` 默认 / `v0_9`，扩展提供 `Form`、`KpiCard`、`Chart`、`Table`、`ProgressBar`、`Badge`、`CodeBlock`，合计 25 个跨端声明式组件）。
  - 支持三种生成模式（`A2uiConfigSpec.mode` in [`agent_spec.py`](../../src/saas_agent/agent_runtime/agent_spec.py)）：
    1. `tool`（默认）：通过 `generate_a2ui`（`A2UISubAgentTool` + `_MeteredA2uiLlm`，1.0 使用官方 `v1_guidelines` 与 `run_v1_generation_with_recovery`）驱动有界验证恢复循环（支持 `direct_json` 与 `express`），并将子 Agent Token 消耗如实计入 `TokenUsageTotals`。
    2. `prompt`（严格对齐 ADK `a2ui.md`）：通过动态指令提供器向 Agent 注入 Schema 与经过校验的 Few-Shot 示例，从 LLM 输出解析 `<a2ui-json>` / `<a2ui-express>` / `<a2ui>` / 裸 A2UI JSON 并校验；[`A2uiStreamTagFilter`](../../src/saas_agent/agent_runtime/a2ui_service.py) 在流式 `TEXT_MESSAGE_CONTENT` 阶段实时剥离内联标签，[`conversations.py`](../../src/saas_agent/api_gateway/routers/conversations.py) 在读取历史消息时调用 `strip_a2ui_tags` 清理残留标签，防止客户端气泡泄露原始标签文本。
    3. `hybrid`：同时支持 `generate_a2ui` 工具调用与内联 A2UI 块解析；此外任意后端工具返回 `{"a2ui_operations": [...]}`（固定 Schema 模式）也会被统一校验并下发。
  - 在多协议传输层统一交付：
    - **AG-UI（HTTP SSE / `/v1/runs` / `/v1/ws`）**：在 [`ADKRunnerAdapter`](../../src/saas_agent/agent_runtime/runner_adapter.py) 中统一发射标准 `ACTIVITY_SNAPSHOT(activityType="a2ui-surface", content={"a2ui_operations": [...]})`，由 `EventEngine` 持久化序号并支持断线重放；Android SDK 提供 [`A2uiSurfaceEngine`](../../sdk/android/saas-agent-core/src/main/kotlin/com/saasagent/sdk/runtime/A2uiSurfaceEngine.kt) 与 `RunUiState.parsedA2uiSurfaces` 归约 1.0/v0.9 表面状态与 `@path` 数据绑定。
    - **A2A（`GET /v1/agents/{id}/agent-card` / `POST /v1/agents/{id}/a2a`）**：在 [`a2a_server.py`](../../src/saas_agent/agent_runtime/a2a_server.py) 聚合根/子 Agent/远程 `a2a_agents` 的 `supportedCatalogIds` 并声明 `https://a2ui.org/a2a-extension/a2ui/v1.0`（或 `v0.9`）扩展与 `application/json+a2ui` 输出模式；在 `message/send` 与 `message/stream` 中将 A2UI 负载包装为 A2A `DataPart(metadata={"mimeType": "application/json+a2ui"})`。
    - **Catalog 发现接口**：`GET /v1/a2ui/catalogs`、`GET /v1/a2ui/catalogs/{catalog_kind}?version=1.0|v0.9`（默认 `1.0`）与 `GET /v1/agents/{id}/agui/capabilities`（`custom.a2ui`）（[`agui.py`](../../src/saas_agent/api_gateway/routers/agui.py)）。
- **不负责**：
  - 客户端原生渲染器实现（Web `@copilotkit/a2ui-renderer`、Android `a2ui4k`、iOS SwiftUI）。
- **暂存组件与伴随文本契约（[`a2ui_staging.py`](../../src/saas_agent/agent_runtime/a2ui_staging.py)）**：
  - 提供可选插件 [`StagedA2uiPlugin`](../../src/saas_agent/agent_runtime/a2ui_staging.py)（注册为 `"staged_a2ui"`）：工具通过三作用域状态（`ui:register:*`、`ui:emitted:*`、`temp:ui:dirty:*`、`temp:ui:suppress:*`、`temp:ui:revived:*`）暂存/复活/抑制组件；`before_model_callback` 与 `after_agent_callback` 复用同一 `blocking_reason` / `is_widget_live` 谓词，按优先级 `DATA_PRIMARY (SYNTHESIS) > SUPPORTING (ANSWER) > REPRISE (ACKNOWLEDGE)` 仅在有存活组件时于 `system_instruction` 尾部注入单个 `<presentation_contract>`；`after_model_callback` 在空回复且存在存活组件时兜底补入 `default_companion`；`after_agent_callback` 按声明顺序执行单点去重 Flush 并写入 `ui:emitted:*` 会话增量（确保 ADK `base_agent` 发射事件）。`ui:register:` 与 `ui:emitted:` 纳入 `is_internal_state_key` 过滤，绝不向客户端 `STATE_DELTA` / `STATE_SNAPSHOT` 外泄。

## 数据归属与事实来源

- **PostgreSQL 权威表**：`agents.config["a2ui"]`（Agent 级 A2UI 开关、模式、协议版本、Catalog、自定义 Catalog、允许组件白名单与重试上限），受 `app_id` 隔离。
- **ADK Session State**：客户端协商状态写入 `system:a2ui_enabled`、`system:a2ui_client_capabilities`、`system:a2ui_catalog_ids`，服务端在 `run_agui_stream` 注入不可伪造的身份键 `system:app_id`、`system:user_id` 与 `system:external_sub`；[`AGUIEventSanitizer`](../../src/saas_agent/event_engine/sanitizer.py) 与 `filter_inbound_client_state` 将 `system:` 前缀列入内部屏蔽前缀，绝不向客户端外泄或允许客户端覆写。
- **应用级配置隔离与路径安全**：自定义文件 Catalog 默认禁用（`SAAS_AGENT_A2UI_ALLOW_CUSTOM_CATALOG_PATHS=false`）；启用时强制校验不得越出 `SAAS_AGENT_A2UI_CATALOG_ROOT`。

## 主要运行路径

1. **配置校验**：`CreateAgentRequest` / `UpdateAgentRequest` 调用 `validate_agent_config_payload` -> `A2uiConfigSpec` Eager 校验协议版本、推断格式与 Catalog 合法性，非法配置返回 `422`。
2. **动态 Catalog 协商**：
   - AG-UI 经 `RunAgentInput.forwarded_props.a2ui.capabilities` 或 `forwarded_props.injectA2UITool` / `inferenceFormat` 传入；
   - A2A 经 `message.metadata.a2ui_client_capabilities` 传入；
   - `SaasA2uiSchemaManager.resolve_active_catalogs` 调用 `a2ui.utils.resolve_catalogs` 按客户端能力筛选生效 Catalog（可选 `accepts_inline_catalogs`）。
3. **生成、校验与发射**：
   - `tool` 模式：`ADKRunnerAdapter` 按每次 Run 浅拷贝树并调用 `A2UISubAgentTool.for_run(proxy_queue, inference_format=...)` 绑定独立事件队列（不修改蓝图缓存）；`_MeteredA2uiLlm` 将子 Agent 生成与重试消耗累计进 `TokenUsageTotals`；工具返回 `a2ui_operations` 后校验并发射 `ActivitySnapshotEvent(activity_type="a2ui-surface")`。
   - `prompt` 模式：`ADKRunnerAdapter._build_instruction` 绑定动态指令函数，读取 `ctx.state["system:a2ui_client_capabilities"]` 生成包含 Schema 与示例的 Prompt；`parse_a2ui_response_parts` 校验输出后发射 `a2ui-surface` 或 A2A `DataPart`。
   - `a2ui_operations` 固定 Schema 工具模式：任何工具返回的 `a2ui_operations` 均经 `validate_a2ui_operations` 校验后自动发射 `a2ui-surface` 或 A2A `DataPart`（媒体预览/进度卡片与轻量 REST 按钮交互详见 [media-generation.md](media-generation.md)）。

## 失败与兼容行为

- **协议版本或路径非法**：立即抛出 `DomainError` / `PermissionDeniedError`，不静默降级。
- **客户端能力协商不匹配**：记录 Warning 并回退到 Agent 默认已配置的 Catalog，保证 Run 正常完成。
- **`tool` 模式生成失败**：经 `ag_ui_a2ui_toolkit`（0.9）或 `ag_ui_adk.a2ui_protocol`（1.0）执行有界重试（默认 `max_attempts=3`）；耗尽后返回结构化 `a2ui_recovery_exhausted`（或超时 `a2ui_total_timeout`）降级包络而不破坏 Run 终态。
- **`tool` 模式子调用上游 LLM/流式异常**：`SaasA2UISubAgentTool.run_async`（含 `direct_json` 与 `express`）捕获非 `asyncio.CancelledError` 的 LLM/网络异常：瞬态上游错误（如流中途 `openai.APIError: The service is temporarily unavailable`、`429`/`5xx`/传输断流）在 `max_attempts` 与剩余预算内退避重试且不注入伪校验反馈；耗尽或非瞬态错误返回 `degraded_to_text=true`、`code="a2ui_llm_error"`，不再拖垮主对话 Run。`render_a2ui` 的 `TOOL_CALL_START` / `TOOL_CALL_ARGS` / `TOOL_CALL_END` 仅在校验/修复**通过后**使用稳定 `tool_call_id` 发射最终合法参数；`A2uiStreamBridge.maybe_emit_from_event` 直接丢弃未通过校验的 `a2ui_operations`；当 Agent 显式设置 `a2ui.enabled=false` 时忽略客户端 `forwarded_props.injectA2UITool`，启用时继承配置预算上限。

## 验证命令与测试覆盖

```powershell
.venv\Scripts\python.exe -m pytest tests/phase3/test_a2ui_integration.py tests/phase3/test_a2ui_hardening.py -v
```
