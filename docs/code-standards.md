# 代码标准与验收门槛

本文件收录从 [LESSONS.md](../LESSONS.md) 晋升出的跨 3 个不同日期重复出现的强制规则，以及仓库级验收命令。

## 强制规则

### 同一能力的每条调用路径都走同一个统一入口

- **规则**：新增或修改任何运行时能力（模型路由、BYOK 凭据解析、注册工具水合、SSRF 校验、记忆/工具传播）时，所有调用路径（主 Run、恢复 Run、子 Agent、Workflow 节点、A2A、Agent Card、MCP Server、`/evaluate`、`/optimize`、记忆抽取）必须复用同一个统一入口，禁止旁路直接构造模型或跳过凭据/工具水合。
- **原因**：旁路路径会绕过 BYOK 密钥解析、Fallback、配额计量或安全边界，且只在特定功能或无平台 `.env` 密钥的生产环境下暴露故障。
- **证据（出现 3 天：2026-11-29、2026-11-30、2026-12-19）**：
  - `2026-11-29`（P1 审计修复 #3）：`PostgresMemoryService` 的 LLM 抽取改为经 `resolve_adk_model`，子 Agent 补传 `preload_memory_tool` / `load_memory_tool`（`tests/phase3/test_p1_adk_audit_fixes.py::test_p1_memory_uses_adk_model_router_and_subagent_propagation`）。
  - `2026-11-30`（Stage 1-2 审计修复）：主 Agent、子 Agent、声明式 Workflow 与默认节点收敛到 `AgentNodeSpec` + `_build_llm_node`，子节点补齐多 Provider BYOK 隔离解析，统一所有外连 Toolset 的 SSRF 策略边界（`tests/phase3/test_stage2_unified_agent_builder.py::test_stage2_subagent_and_workflow_node_resolve_full_capabilities`、`tests/phase3/test_stage1_audit_fixes.py::test_stage1_ssrf_cannot_be_bypassed_by_tenant_flag`）。
  - `2026-12-19`（`/evaluate`、`/optimize`、`/agent-card`、`/mcp-server`、A2A 统一 BYOK 与工具水合）：新增 `RunExecutionCoordinator.prepare_agent_runtime_context`，修复 `POST /v1/agents/{id}/evaluate` 与 `POST /v1/agents/{id}/optimize` 未加载 App BYOK 凭据导致在 `SAAS_AGENT_ALLOW_MOCK_MODEL_FALLBACK=false` 下报 `OpenAI API key is required` 的问题，并统一收口 Run、A2A、Agent Card、MCP Server 与 eval/optimize 路径（`tests/phase3/test_eval_optimize_byok.py`）。

### 服务端代码接口修改必须同步四端 SDK

- **规则**：凡新增或修改服务端对外接口（HTTP 路径/方法/查询参数/请求体/响应体/默认值/错误码、SSE 事件、WebSocket 指令/二进制帧、AG-UI / A2UI / Live 协议），必须在**同一改动**中同步更新全部四端 SDK（`sdk/python/`、`sdk/typescript/`、`sdk/android/`、`sdk/swift/`），禁止只改服务端而把 SDK 留待“以后补”。
- **同步清单**：
  1. **数据模型 / DTO 与默认值**：对齐 wire `snake_case` 字段名、可空性、整数/浮点类型（如 Unix 时间戳统一为整数 `int`/`Long`/`Int64`）与后端 Pydantic 默认值；
  2. **客户端方法与路径/查询参数编码**：新增/调整方法签名与返回类型；含 `:` 或 `/` 的动态路径段（如 `credential_key`、`filename:path`）必须按段做 URL 编码（不把 `/` 编码成 `%2F`）；
  3. **协议适配层**：SSE、WebSocket、AG-UI `AguiEventReducer`、A2UI 引擎与 Live 音频帧编解码；
  4. **测试与文档**：为新增/修改契约补齐四端 SDK 单元/集成测试，并同步更新各自的 `INTEGRATION.md`；
  5. **防漂移验证**：运行下方四端 SDK 验收命令以及 `tests/phase3/test_p2_containers_ci_and_docs_consistency.py`；
  6. **自托管打包与上传（不依赖公共仓库）**：执行 `python scripts/publish_sdks.py` 将更新后的四端 SDK 上传至 SSH 服务器（`https://agent.bahew.com/downloads/sdk/`），自动刷新稳定 `latest` 产物、Python PEP 503 `simple/` 索引、Android Maven 元数据、`latest.json`、`SHA256SUMS.txt` 与 `manifest.json` 并完成线上校验；常规版本或代码更新无需反复修改 `D:\workspace\bahew-agent-docs\`。

## 常用验收命令

```powershell
# BYOK、评估/优化与模型路由核心回归
.venv\Scripts\python.exe -m pytest tests/phase3/test_eval_optimize_byok.py tests/phase2/test_adk_native_audit_enhancements.py tests/phase3/test_adk_217_updates.py tests/phase3/test_adk_2_16_updates.py tests/phase3/test_live_audit_fixes.py tests/phase3/test_kb_memory_adk_gaps_fixes.py tests/phase3/test_p0a_hardening_fixes.py tests/phase3/test_p1_adk_audit_fixes.py tests/phase3/test_console_user_flow.py -v

# Python SDK 回归
.venv\Scripts\python.exe -m pytest sdk/python/tests -v

# TypeScript / Web SDK 回归与严格类型检查
node --test sdk/typescript/tests/*.test.ts
& .\admin\node_modules\.bin\tsc.cmd --noEmit -p sdk/typescript/tsconfig.json

# Swift SDK（iOS 15+ / macOS 12+ / Linux）编译与测试
docker run --rm -v "${PWD}/sdk/swift:/workspace" -w /workspace swift:6.0 swift test --build-path /tmp/build

# Android Kotlin SDK 回归与构建检查
Push-Location sdk/android; .\gradlew.bat :saas-agent-core:test :saas-agent-android:testDebugUnitTest :saas-agent-core:jar :saas-agent-android:assembleDebug :saas-agent-android:assembleRelease --no-daemon; Pop-Location

# 四端 SDK 打包上传至 SSH 服务器自托管下载目录（并在线校验 SHA-256）
.venv\Scripts\python.exe scripts/publish_sdks.py

# 数据库迁移链单一 head 与静态检查
.venv\Scripts\python.exe -m alembic heads
.venv\Scripts\python.exe -m ruff check src tests
```
