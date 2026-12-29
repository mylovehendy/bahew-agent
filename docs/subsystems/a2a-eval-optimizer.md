# A2A 服务暴露、Agent 评估与优化

> 源码：`src/saas_agent/agent_runtime/a2a_server.py`、`src/saas_agent/agent_runtime/eval_optimizer.py`、`src/saas_agent/api_gateway/routers/agents.py`

## 职责与边界

- **负责**：
  - 将任意已注册 `AgentModel` 以标准 **A2A（Agent-to-Agent）协议**对外暴露：生成 `AgentCard`（含 A2UI 扩展能力声明）、JSON-RPC 2.0 `message/send`、`message/stream` 与 `tasks/get` 端点，以及可选 ADK `to_a2a` Starlette 子应用装配（[`build_adk_a2a_starlette_app`](../../src/saas_agent/agent_runtime/a2a_server.py)）。
  - 基于 Google ADK `LocalEvalService` 与 `GridSearchAgentOptimizer` 提供多指标 Agent 评估（`POST /v1/agents/{id}/evaluate`）与 Prompt/参数优化（`POST /v1/agents/{id}/optimize`）。
- **不负责**：
  - 客户端作为消费者调用外部 `RemoteA2aAgent` 的树装配与 URL SSRF 拦截（见 [agent-runtime.md](agent-runtime.md) 与 [tools-mcp-skills.md](tools-mcp-skills.md)）。

## 数据归属与事实来源

- **PostgreSQL 权威表**：`agents`、`agent_versions`、`agent_app_bindings`、`runs`、`run_events` 与 `app_credentials`（均受 `app_id` 与 `FORCE RLS` 隔离）。
- **统一运行时上下文**：A2A、`GET /v1/agents/{id}/agent-card`、`GET /v1/agents/{id}/mcp-server`、`/evaluate` 与 `/optimize` 全部复用 `RunExecutionCoordinator.prepare_agent_runtime_context` 统一水合 `config.registered_tool_slugs` 与多 Provider BYOK 凭据（遵循 [code-standards.md](../code-standards.md)）。

## 主要运行路径

1. **A2A Agent Card 与执行**：
   - [`build_agent_card`](../../src/saas_agent/agent_runtime/a2a_server.py) 聚合根/子 Agent/远程 `a2a_agents` 的 `supportedCatalogIds` 并声明 A2UI 扩展与 `application/json+a2ui` 输出模式。
   - [`execute_a2a_message_send`](../../src/saas_agent/agent_runtime/a2a_server.py) / [`stream_a2a_message`](../../src/saas_agent/agent_runtime/a2a_server.py) 持久化真实 `RunModel` 并返回如实状态（`completed` / `input-required` / `failed` / `canceled`），`execute_a2a_task_query` 按 `(app_id, task_id)` 隔离查询任务结果。
   - `AppBoundA2aSessionService`（使用规范化 `uuid5` `app_<hex>_u_<32hex>`）确保 `to_a2a` 使用持久化隔离 `Runner` 而非 `InMemoryRunner`。
   - [`resolve_a2a_file_uri_policy`](../../src/saas_agent/agent_runtime/a2a_server.py) / [`build_adk_file_uri_policy`](../../src/saas_agent/agent_runtime/a2a_server.py) 默认拦截任意外部 `file.uri` 为占位符，仅在显式配置白名单策略时放行。
2. **评估与优化（[`eval_optimizer.py`](../../src/saas_agent/agent_runtime/eval_optimizer.py)）**：
   - [`evaluate_agent_with_local_eval_service`](../../src/saas_agent/agent_runtime/eval_optimizer.py) 统一注入真实 `memory_service` 与 BYOK 凭据，支持 `initial_events` 校验、效率指标、judge `rationale`/`metadata` 透传与 Live 语音评测（`live_model_config` / `user_simulator_config`）。
   - [`optimize_agent_with_adk`](../../src/saas_agent/agent_runtime/eval_optimizer.py) 按 ADK 真实字段 `latency_sec` / `token_usage` 读取候选指标，保留 `criterion` 对象并支持 `GridSearchAgentOptimizer` 的可选 `scheduler` / `seed`。
   - 评估/优化退出时经 `close_app_resources` 安全清理非池化 toolset 与插件，避免泄漏。

## 重要约束与失败行为

- 上游 LLM SDK / HTTP 异常在 `/evaluate` 与 `/optimize` 中经 `_translate_upstream_llm_error` 统一转换为结构化 `UpstreamServiceError`（`502`/`503`/`504`）；上游鉴权错误固定映射为 `502`（绝不返回 `401`，避免前端误判为 SaaS JWT 过期）。
- A2A 任务在 `asyncio.CancelledError` 下经 `CancelScope(shield=True)` 如实标记 `canceled` 终态。

## 验证命令与测试覆盖

```powershell
.venv\Scripts\python.exe -m pytest -o "pythonpath=src" tests/phase3/test_eval_optimize_byok.py tests/phase3/test_p1_adk_audit_fixes.py tests/phase3/test_adk_docs_audit_fixes.py -v
```
