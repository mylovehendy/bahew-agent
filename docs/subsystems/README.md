# 子系统设计参考

这些页面描述各子系统**当前**的职责、运行路径、状态和契约。从与任务相关的
子系统开始读，再顺着源码链接核对要改的实现。

| 子系统 | 源码 | 参考页 |
| --- | --- | --- |
| API 网关、认证、限流与配额 | `api_gateway/auth.py`、`api_gateway/rate_limit.py`、`api_gateway/routers/` | [api-gateway-auth-quotas.md](api-gateway-auth-quotas.md) |
| 应用、用户、API Key 与七大核心实体 | `domain/models.py`、`domain/repositories.py`、`api_gateway/routers/apps.py`、`infra/database.py` | [apps-entities-rls.md](apps-entities-rls.md) |
| Conversation 与 ADK Session 绑定、应用隔离 | `agent_runtime/session_adapter.py`、`api_gateway/routers/conversations.py` | [conversation-session-isolation.md](conversation-session-isolation.md) |
| Agent Runtime 适配（ADK Runner、Workflow、回调、插件） | `agent_runtime/agent_spec.py`、`runner_adapter.py`、`graph_workflow.py`、`callbacks.py`、`plugins.py` | [agent-runtime.md](agent-runtime.md) |
| Live BIDI 实时语音与多模态流式架构（Speech-to-speech & CascadeLive） | `agent_runtime/agent_spec.py`、`model_router.py`、`runner_adapter.py`、`api_gateway/routers/ws.py`、`worker/executor.py` | [live-bidi.md](live-bidi.md) |
| A2UI 生成式跨端界面协议与动态 Catalog | `agent_runtime/a2ui_service.py`、`a2a_server.py`、`runner_adapter.py`、`api_gateway/routers/agui.py` | [a2ui.md](a2ui.md) |
| 模型路由与 Provider（含 OpenAI Responses、Provider 原生工具） | `agent_runtime/model_router.py`、`openai_responses_adapter.py`、`provider_tools.py` | [model-router-providers.md](model-router-providers.md) |
| 工具、MCP 与 Skills | `agent_runtime/mcp_skills.py`、`builtin_tools.py`、`skills/` | [tools-mcp-skills.md](tools-mcp-skills.md) |
| 沙箱与安全执行环境 | `sandbox/`、`api_gateway/routers/sandboxes.py`、`domain/models.py` | [sandbox-environment.md](sandbox-environment.md) |
| AG-UI 事件转换、序号、持久化与重放 | `event_engine/sanitizer.py`、`event_engine/event_store.py`、`api_gateway/routers/agui.py`、`runs.py`、`ws.py` | [agui-event-engine.md](agui-event-engine.md) |
| Run 执行、取消 / 暂停 / 恢复、Worker 崩溃恢复 | `worker/executor.py`、`worker/recovery.py`、`api_gateway/routers/runs.py` | [run-execution-recovery.md](run-execution-recovery.md) |
| 长期记忆 | `memory_engine/postgres_memory_service.py`、`api_gateway/routers/memories.py` | 见 [knowledge-files-webhooks.md](knowledge-files-webhooks.md) |
| Knowledge/RAG、文件、Webhook 与模型目录 | `memory_engine/knowledge_service.py`、`event_engine/webhooks.py`、`routers/{knowledge,files,webhooks,models}.py` | [knowledge-files-webhooks.md](knowledge-files-webhooks.md) |
| 多网关媒体生成、模型定价与终端用户积分 | `media_engine/`、`api_gateway/routers/media.py`、`worker/recovery.py` | [media-generation.md](media-generation.md) |
| Artifact、BYOK 凭据 | `agent_runtime/artifact_service.py`、`credential_service.py`、`domain/crypto.py` | [artifacts-credentials.md](artifacts-credentials.md) |
| A2A、评估与优化 | `agent_runtime/a2a_server.py`、`eval_optimizer.py` | [a2a-eval-optimizer.md](a2a-eval-optimizer.md) |
| 计量与可观测性 | `api_gateway/routers/usage.py`、`runs.py`、`/metrics` | 见 [knowledge-files-webhooks.md](knowledge-files-webhooks.md) · [billing-usage-quotas.md](billing-usage-quotas.md) |
| 计费、多维配额、控制台与 SDK | `api_gateway/routers/{billing,dashboard,usage}.py`、`rate_limit.py`、`sdk/` | [billing-usage-quotas.md](billing-usage-quotas.md) |

源码路径相对于 `src/saas_agent/`。一个子系统可以跨多个模块，参考页描述这些
部分共同提供的行为，不需要列出每个函数。

**参考页按需建立。** 第一次改动某个子系统的契约时，在同一改动里新建它的参考页
（`docs/subsystems/<名称>.md`），并把上表的“尚未建立”换成链接。不为了补齐而
一次性批量编写。

## 维护参考页

改动改变了某个已记录的职责、接口、状态迁移、运行路径、兼容规则或失败行为时，
在同一改动中更新对应参考页。保持契约不变的内部重构不需要改文字。

每个事实只写在一份参考页里，其他页面和 `agents.md` 链接过去。链接到源码文件和
具名符号，而不是复制容易变化的实现细节。解释签名本身表达不了的字段含义和约束。

新参考页包含：

- 职责与边界（负责什么，明确不负责什么）
- 数据归属与事实来源（哪张表 / 哪个 Redis key 是权威，应用维度如何隔离）
- 主要运行路径（从入口到结果）
- 状态迁移
- 重要约束（AG-UI 事件语义、幂等、超时、取消）
- 失败与兼容行为
- 现有验证命令和覆盖它的测试

只写当前行为。未实现的方案放在任务说明里，不写进参考页。

## 描述一个改动的语义变化

对每个受影响的子系统，说明可观察到的变化：触发条件、改动前后的行为；相关时
说明接口、状态、兼容性和失败行为的变化。链接受影响的参考页、实现和验证证据。
重构保持了已记录行为时，明确写出“契约不变”。

例如，对 Run 取消的改动应说明：哪个状态、哪个控制信道消息触发取消，取消前后由
哪段代码处理正在执行的 ADK Runner，最终写出哪个 AG-UI 终态事件，以及哪个测试
覆盖了这一迁移。

这是作者提供的说明，由评审对照 diff 和周边代码核实，不是自动证明的兼容结论。

## 评审一个改动

1. 确定受影响的子系统和实际运行路径。
2. 对照改动前后的实现核对声称的行为变化，追踪改动行之外的调用方和状态迁移。
3. 检查变化的契约出现在对应参考页中，源码链接仍然有效。
4. 检查引用的测试或运行证据确实覆盖了声称的行为。报告没有运行的检查。
5. 若改动涉及 HTTP / SSE / WebSocket / AG-UI / A2UI / Live 对外契约，核对四端 SDK（`sdk/{python,typescript,android,swift}`）、测试与 `INTEGRATION.md` 是否已同步更新（见 [docs/code-standards.md](../code-standards.md#服务端代码接口修改必须同步四端-sdk)）。

只更新文档不能证明实现正确。行为变化仍需要测试和运行证据。
