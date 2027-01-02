# 沙箱与安全执行环境（ADK EnvironmentToolset + E2B + SandboxManager）

## 职责与边界

- **负责**：
  - 通过 [`SaasManagedEnvironment`](../../src/saas_agent/sandbox/environment.py) 实现 Google ADK 原生 `BaseEnvironment`（`EnvironmentScope.SESSION` / `EnvironmentScope.USER`），桥接 ADK 原生 [`EnvironmentToolset`](../../src/saas_agent/agent_runtime/mcp_skills.py)（`Execute`、`ReadFile`、`EditFile`、`WriteFile`）与 `SkillToolset(environment=...)`。
  - 通过 [`SandboxManager`](../../src/saas_agent/sandbox/manager.py) 管理多应用隔离的沙箱全生命周期：创建、获取、多轮对话复用、TTL 续期、过期自动回收（`reap_expired_sandboxes`）、显式关闭以及失效/崩溃自动恢复。
  - 通过 [`SandboxBackendAdapter`](../../src/saas_agent/sandbox/backends.py) 封装 `SaasE2BEnvironment`（继承 ADK `E2BEnvironment`，支持 `AsyncSandbox.connect` 重连与资源限制）、受控 `SaasLocalEnvironment`（`LocalEnvironment`），并保留 `register_sandbox_backend` 扩展能力（如 `daytona`、`opensandbox`、`agent_engine`；`build_agent_engine_environment_kwargs` 同步在 `sandbox/backends.py` 与 `mcp_skills.py` 中校验并透传可选 `idle_pause_seconds` 等参数）。
  - 通过 [`SandboxSecurityPolicy`](../../src/saas_agent/sandbox/policy.py) 强制实施命令安全策略、路径隔离、执行超时封顶、输出/文件大小限制、租户/用户活跃沙箱配额与敏感信息脱敏审计。
  - 经 [`AguiProtocolBridgePlugin`](../../src/saas_agent/agent_runtime/plugins.py) 与 `SandboxRuntimeBinding` 将沙箱生命周期及命令执行详情（`command`、`stdout`、`stderr`、`exit_code`、`timed_out`、`status`）接入 AG-UI 1.0 事件流。
  - 通过 [`/v1/sandboxes`](../../src/saas_agent/api_gateway/routers/sandboxes.py) 提供沙箱查询、TTL 续期、手动销毁与审计日志接口。
- **不负责**：
  - 重复实现文件读写或终端执行工具（全部复用 ADK 原生 `EnvironmentToolset`）。
  - 会话绑定与 ADK Session 管理（见 `agent_runtime/session_adapter.py`）。

## 数据归属与事实来源

- **PostgreSQL 权威表**：
  - `sandboxes`（[`SandboxModel`](../../src/saas_agent/domain/models.py)，迁移 [`0012_sandbox_lifecycle_and_rls.py`](../../alembic/versions/0012_sandbox_lifecycle_and_rls.py)）：记录 `app_id`、`user_id`、`conversation_id`、`agent_id`、`adk_session_id`、`scope`、`env_key`、`backend_type`、`external_sandbox_id`、`working_dir`、`status`、`ttl_seconds`、`expires_at`、`resource_limits`、`policy_snapshot`、`recovery_count`、`last_error`、`closed_at`。
  - 已纳入 [`APP_ID_RLS_TABLES`](../../src/saas_agent/infra/database.py)，启用 `FORCE ROW LEVEL SECURITY`，活跃状态（`creating` / `active` / `recovering`）通过部分唯一索引防止同一 scope 并发重复创建。
  - `audit_logs`（`resource_type="sandbox"`）：记录 `sandbox.create`、`sandbox.renew`、`sandbox.close`、`sandbox.expire`、`sandbox.recover`、`sandbox.execute`、`sandbox.file_read`、`sandbox.file_write`、`sandbox.policy_denied`。
- **Redis 协调**：
  - 分布式互斥锁 `saas:sandbox:lock:{app_id}:{user_id}:{scope}:{scope_id}:{env_key}` 防止多 Worker 并发初始化同一会话沙箱。
- **隔离原则**：
  - 所有操作在进入 `SandboxManager.get_or_create_sandbox` 前必须校验 `AdkSessionBindingModel` 的 `(app_id, user_id, adk_session_id)` 归属；`SaasManagedEnvironment` 在每次工具调用时再次校验 `ctx.session` 与绑定上下文一致，禁止跨 App / 跨 User / 跨 Session 访问。

## 主要运行路径

1. **Run 上下文绑定**：[`RunExecutionCoordinator`](../../src/saas_agent/worker/executor.py) 与 [`ws.py`](../../src/saas_agent/api_gateway/routers/ws.py) 在启动 ADK 流前通过 `bind_sandbox_runtime(SandboxRuntimeBinding(...))` 注入已验证的 `app_id`、`user_id`、`adk_session_id`、`conversation_id`、`run_id` 与 `SandboxManager`。
2. **工具装配**：[`_create_environment`](../../src/saas_agent/agent_runtime/mcp_skills.py) 检测到活动 `SandboxRuntimeBinding` 时构造 `SaasManagedEnvironment` 交由 ADK 原生 `EnvironmentToolset`。
3. **多轮复用与 `Runner.close()` 边界**：
   - ADK `EnvironmentToolset` 在每次工具调用前触发 `ensure_initialized(env, tool_context)`，按 `EnvironmentScope.SESSION` / `USER` 串行化初始化。
   - 每次 Run 结束时 `Runner.close()` 会调用 `EnvironmentToolset.close()` -> `SaasManagedEnvironment.close()`；该方法仅释放单次 Run 的本地临时标记，**不销毁远程/持久化沙箱**，从而保证同一会话多轮对话持续复用同一沙箱工作区（文件与 `pip install` 依赖）。
   - `SaasManagedEnvironment.release(ctx)` 实现 ADK `BaseEnvironment.release` 标准契约，经 `SandboxManager.close_sandbox` / `release_scope_sandbox` 显式幂等销毁当前会话/用户作用域下的活跃沙箱并发出 `adk_sandbox_lifecycle(action="released")` 事件。
   - 删除或归档会话（[`conversations.py`](../../src/saas_agent/api_gateway/routers/conversations.py)）以及后台 `reap_expired_sandboxes()` 或 `DELETE /v1/sandboxes/{id}` 会真正销毁远程沙箱并置位终态。
4. **AG-UI 事件输出**：
   - 标准工具事件：ADK `EventTranslator` 原生输出 `TOOL_CALL_START`、`TOOL_CALL_ARGS`、`TOOL_CALL_END`、`TOOL_CALL_RESULT`。
   - 生命周期与执行详情事件（官方 AG-UI `CustomEvent`，经 `SubagentEventTracker` 自动归属 `subagent_run_id`）：
     - `adk_sandbox_lifecycle`：`{sandbox_id, external_sandbox_id, backend, scope, action, recovered, recovery_count, working_dir, expires_at}`。
     - `adk_sandbox_execution`：`{sandbox_id, backend, tool_name, command, stdout, stderr, exit_code, timed_out, status, truncated, duration_ms, stdout_overflow_path?, stderr_overflow_path?, policy_denied?, error?}`。超长输出先经 `redact_secret_values` 脱敏，再按 Head+Tail 预览（总长度严格 `<= max_output_chars`）并尽力将完整脱敏文本写入沙箱工作目录 `.saas_tool_output/<stream>-<id>.txt`、附带路径提示供 `ReadFile`/`Execute` 按需检索；`ToolOutputPruningPlugin` 裁剪旧响应时会自动保留该路径。

## 状态迁移

- `SandboxStatus`：
  - `creating` -> `active`（后端启动完成）
  - `active` -> `active`（工具使用或 `/renew` 续期 TTL；或失效恢复时 `recovery_count += 1` 并更新 `external_sandbox_id`）
  - `active` -> `expired`（超过 `expires_at`，由后台 reaper 或下次请求淘汰并触发自动重建）
  - `active` -> `closed`（显式 `DELETE /v1/sandboxes/{id}` 或会话删除/归档）
  - `creating` / `active` -> `failed`（不可恢复初始化异常）

## 重要约束与失败行为

- **服务端安全基线高于租户配置**：[`resolve_sandbox_policy`](../../src/saas_agent/sandbox/policy.py) 强制执行服务端上限（`sandbox_max_ttl_seconds`、`sandbox_max_command_timeout_seconds`、`sandbox_max_output_chars`、`sandbox_max_file_bytes`、`sandbox_max_active_per_app`、`sandbox_max_active_per_user`）与默认高危命令黑名单（元数据 SSRF、根路径删除、fork 炸弹等）；`allow_network=false` / `allow_pip_install=false` 时租户 spec 无法反向开启，App 级开启 `block_ask_verdicts=true` 时 Agent spec 无法降级为 `false`。[`command_safety.py`](../../src/saas_agent/sandbox/command_safety.py) 提供纯标准库 Argv 结构化命令分类器（剥壳 `bash -c`/`-lc`、`env`、`sudo`/`doas` 与 `timeout`/`nice`/`xargs` 等透明启动器，输出 `deny`/`ask`/`None`；`deny` 始终拦截，`ask` 在 `block_ask_verdicts=true` 时拦截；交互式场景可按需挂载 `"sandbox_permission"` 插件将 `ask` 命令路由至 ADK HITL 审批并记录会话级前缀放行，命令替换始终强制二次确认）、引号感知 `allowed_command_prefixes` 分段（`split_segments`）及租户 `blocked_command_patterns` 的 ReDoS 校验（`safe_regex`，非法/危险正则立即抛出 `DomainError`）。[`SaasManagedEnvironment.execute`](../../src/saas_agent/sandbox/environment.py) 支持 `secret_env_credentials`（`ENV_NAME -> credential_key`，严格校验合法环境变量名）在服务端从 `BaseCredentialService` 注入加密密钥并通过 `redact_secret_values` 动态脱敏 `stdout`、`stderr` 与审计日志。
- **Agent 配置校验与控制台挂载**：
  - 沙箱工具（`Execute`、`ReadFile`、`EditFile`、`WriteFile`）由 ADK `EnvironmentToolset` 根据 `AgentModel.config.environments`（如 `[{"type": "e2b", "scope": "session"}]`）自动注入。[`validate_agent_config_payload`](../../src/saas_agent/agent_runtime/agent_spec.py) 显式拒绝将 `Execute` / `WriteFile` / `ReadFile` / `EditFile` / `e2b` / `environment` 误填到 `enabled_tools` 的请求（返回 422 提示改配 `config.environments`）。
  - [`AgentResponse`](../../src/saas_agent/api_gateway/routers/agents.py) 返回 `config` 字段以便客户端与管理后台回显已挂载的 `environments`。
- **BYOK E2B 密钥解析、套餐门禁与时长计费（迁移 `0029_dev_plans_and_metering`）**：
  - `SandboxManager._resolve_e2b_api_key` 按优先级解析 E2B Key：`env_spec.api_key` → App 加密 BYOK 凭据（`app_credentials.provider IN ('e2b', 'e2b_sandbox')`）→ 平台 `settings.e2b_api_key`。明文 Key 绝不写入 `policy_snapshot`、`resource_limits` 或 `audit_logs`。
  - 创建或重建沙箱前调用 `check_sandbox_plan_and_wallet`：校验 `features.sandbox`（仅显式 `False` 时返回 `403 PLAN_FEATURE_DISABLED`）、`sandbox_minutes_monthly`（`> 0` 时按月累计分钟数拦截）；走平台内置 E2B 且 `sandbox_e2b_cost_micros_per_minute > 0` 时预检钱包余额（复用 `DEVELOPER_WALLET_EXHAUSTED` / `APP_WALLET_EXHAUSTED` / `APP_BUDGET_EXCEEDED`），走 BYOK 时免扣余额。
  - 关闭（`close_sandbox`）、复用过期替换与后台回收（`reap_expired_sandboxes`）均幂等调用 `settle_sandbox_usage` 记录 `metered_seconds`、`cost_usd_micros`、`billed_at` 并按需原子扣减平台钱包。
- **失败行为**：
  - **策略拦截（命令/路径/文件超限）**抛出继承自 `(PermissionDeniedError, ValueError)` 的 `SandboxPolicyViolationError`（HTTP 层仍为 `403`，同时兼容 ADK `EditFileTool`/`ReadFileTool`/`WriteFileTool` 捕获 `ValueError` 返回结构化错误），并写入 `audit_logs`（`sandbox.policy_denied`）及 `adk_sandbox_execution(status="policy_denied")`。`GenericBaseEnvironmentAdapter` 正确读取 Daytona `/workspaces` 与 `_sandbox.id`；`OpenSandbox` 重连仅传 `sandbox_id`；`close_sandbox` / `reap_expired_sandboxes` 统一经 `_destroy_remote_sandbox_by_row` 清理远端 E2B / OpenSandbox / Daytona 实例。无人值守定时任务（`SandboxRuntimeBinding.headless=True`）执行时强制升级 `block_ask_verdicts=True` 并按 `allowed_secret_keys` 白名单限制可注入的 `secret_env_credentials`，防止无人值守场景交互挂起或密钥越权。
  - 沙箱数量超配额抛出 `QuotaExceededError`（HTTP 429）。
  - 远程 E2B 沙箱过期或进程重启导致句柄丢失时，先尝试 `AsyncSandbox.connect(external_sandbox_id)` 重连存活沙箱；若已失效则自动重建新沙箱并递增 `recovery_count`，向客户端发出 `adk_sandbox_lifecycle(action="recovered", recovered=True)`。
  - 执行超时返回 `ExecutionResult(exit_code=-1, timed_out=True)` 并发出 `status="timed_out"` 事件。

## 对外接口契约

| 方法与路径 | 权限 | 说明 |
| --- | --- | --- |
| `GET /v1/sandboxes` | 应用 / 用户鉴权 | 按 `app_id`（普通用户仅本人 `user_id`）分页列出沙箱，支持 `user_id`、`conversation_id`、`status` 过滤 |
| `GET /v1/sandboxes/{sandbox_id}` | 应用 / 用户鉴权 | 查询单个沙箱详情（跨租户返回 404，同应用跨用户返回 403） |
| `POST /v1/sandboxes/{sandbox_id}/renew` | 应用 / 用户鉴权 | 续期沙箱 TTL（受服务端 `sandbox_max_ttl_seconds` 封顶） |
| `DELETE /v1/sandboxes/{sandbox_id}` | 应用 / 用户鉴权 | 立即销毁底层沙箱并将状态置为 `closed` |
| `GET /v1/sandboxes/{sandbox_id}/audit-logs` | 应用 / 用户鉴权 | 查询指定沙箱的生命周期、文件操作与脱敏命令审计记录 |

## 验证命令与测试覆盖

```powershell
$env:SAAS_AGENT_TEST_DATABASE_URL="postgresql+asyncpg://postgres:postgres@127.0.0.1:5435/saasagent_test"
$env:SAAS_AGENT_TEST_REDIS_URL="redis://127.0.0.1:6382/1"
uv run python -m pytest tests/phase3/test_sandbox_integration.py -v
# 若已配置 E2B_API_KEY / SAAS_AGENT_E2B_API_KEY，上述命令将自动运行 test_e2b_live_cloud_sandbox_e2e 云端实测
```
