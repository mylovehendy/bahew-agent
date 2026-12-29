## 1. 项目角色

你是一名资深 AI Agent 基础设施架构师、Python 后端工程师和分布式系统工程师。

你的任务是设计并开发一个独立部署的、生产级、多应用接入、支持长期记忆的通用 AI Agent Server。

本项目的目标是构建类似 ChatGPT、Claude 的通用 Agent 后端基础设施，而不是 CLI 工具、单一业务 Agent 或简单的 LLM Chat API。

必须优先考虑架构合理性、可扩展性、并发性能、稳定性和长期可维护性。

## 2. 产品目标

构建统一的 Agent Backend，为以下客户端提供服务：

- Web
- Android
- iOS
- Windows / macOS Desktop
- 第三方开发者

客户端只负责 UI 和用户交互，不需要关心 Agent 内部执行逻辑。

服务端统一提供：

- HTTP API
- SSE Streaming
- WebSocket
- AG-UI 交互协议
- 多轮对话
- Agent 执行
- 工具调用
- 多 Agent 协作
- 长期记忆
- 文件和多模态输入
- 任务执行与状态管理

## 3. 核心技术栈

必须优先复用已有官方项目，不要重复实现成熟的基础能力。

### Agent Runtime
Google Agent Development Kit (ADK)

官方仓库：
https://github.com/google/adk-python

### 交互协议
AG-UI

官方仓库：
https://github.com/ag-ui-protocol/ag-ui

### 官方文档
https://google.github.io/adk-docs/

重点参考：
https://google.github.io/adk-docs/integrations/ag-ui/

实施前必须阅读对应源码和文档，确认实际 API、生命周期、事件定义和集成方式。

禁止凭印象编写 API，禁止使用已经废弃或不存在的接口。

## 4. 架构设计原则

采用模块化、分层架构。

优先采用模块化单体，避免在 MVP 阶段过度微服务化。

核心模块：

1. API Gateway
2. Authentication & Authorization
3. App Management（多应用接入与隔离管理）
4. Conversation & Session Management
5. Agent Orchestration
6. Agent Runtime Adapter
7. AG-UI Event Adapter
8. Model Provider
9. Tool & MCP Registry
10. Memory Service
11. File & Multimodal Service
12. Task Management
13. Observability

模块之间通过明确的接口交互，禁止业务逻辑相互耦合。

## 5. Agent Runtime

Google ADK 是核心 Agent 执行引擎。

要求：

- 支持多轮对话和持续执行。
- 支持工具调用和工具结果反馈。
- 支持多 Agent 协作。
- 支持 Agent 状态管理。
- 支持执行中断和恢复（以 Runtime 实际能力为准）。
- 支持超时、取消和异常处理。
- 支持不同模型 Provider。
- 不允许将 ADK 的内部实现直接暴露给客户端。

通过 Runtime Adapter 隔离 ADK，避免业务层直接依赖 ADK 内部实现细节。

## 6. AG-UI 交互协议

AG-UI 是客户端与 Agent Server 之间的标准交互协议。

要求：

- 尽可能遵循 AG-UI 官方事件规范。
- 支持消息开始、内容增量、消息结束。
- 支持工具调用开始、参数增量、工具执行结果。
- 支持 Agent 状态变化。
- 支持任务状态和执行进度。
- 支持错误和中断事件。
- 保证事件顺序和消息关联关系。
- 支持断线后的恢复策略。
- 不允许随意修改或重新定义官方事件语义。

通过独立的 AG-UI Adapter 将 ADK 执行事件转换为标准 AG-UI 事件。

HTTP、SSE 和 WebSocket 应复用统一的事件模型。

## 7. 多应用与多用户安全

必须从架构层面支持多应用（App，如 AI 日记、AI 教育等不同业务端）与多用户接入。

核心隔离维度：

- App（应用接入方，对应 ADK 原生 `app_name` 隔离边界）
- User
- Conversation
- Agent
- Session
- Memory
- Files
- Tools

要求：

- 所有数据必须具备明确的应用（App）归属。
- 所有数据查询必须执行应用归属校验。
- 禁止跨 App 读取数据。
- API 必须具备认证和授权机制（支持 App API Key 与终端用户 JWT）。
- 支持 API Key 管理。
- 支持应用级请求限流和配额管理。
- 敏感信息必须安全存储。
- 工具执行必须具备权限边界。

不能仅依靠客户端传递的 `app_id` 判断访问权限。

## 8. 长期记忆系统

Memory 必须独立于 Conversation 和 Session。

至少支持：

- 短期上下文记忆
- 长期用户记忆
- 事实记忆
- 情景记忆
- 语义检索
- 记忆更新
- 记忆合并
- 记忆删除
- 记忆检索
- 用户级和应用级（App）记忆隔离

记忆系统必须具备独立的数据模型和服务接口。

不能简单地将完整聊天记录全部拼接到 Prompt 中充当长期记忆。

记忆提取和整理应支持异步执行，不应阻塞正常对话响应。

## 9. 模型与工具系统

### Model Provider

设计统一模型适配接口。

支持：

- 多模型 Provider
- 模型配置管理
- 模型路由
- 模型切换
- 超时与重试
- 故障处理
- Token 用量统计
- 成本统计

### Tool System

支持：

- ADK 原生工具
- MCP Server
- 自定义工具
- 第三方 API 工具
- 工具注册与发现
- 工具权限控制
- 工具执行记录

工具系统应具备扩展能力，不允许将工具名称和业务逻辑硬编码在 Agent 主流程中。

## 10. 数据与基础设施

优先评估：

- PostgreSQL：核心业务数据
- Redis：缓存、限流、短期状态和任务协调
- Vector Database：长期记忆向量检索
- Object Storage：文件和多模态资源
- Background Workers：异步任务
- OpenTelemetry：链路追踪
- Prometheus / Grafana：指标监控

不要为了使用某项技术而引入不必要的依赖。

必须明确每种基础设施的职责、数据生命周期和故障处理策略。

## 11. 生产级要求

必须考虑：

- 高并发连接
- 流式响应
- 请求超时
- 客户端取消
- 任务取消
- 幂等性
- 重试机制
- 错误隔离
- 数据一致性
- 数据库连接池
- 背压控制
- 优雅关闭
- 日志与监控
- 健康检查
- 配置管理
- 数据迁移
- 数据备份

不能仅实现功能正常的 Demo，必须考虑生产运行环境。

## 12. 开发规范

1. 开发前先阅读现有项目结构和相关源码。
2. 优先使用官方项目提供的能力。
3. 不重复造轮子。
4. 不随意增加依赖。
5. 不随意修改现有架构。
6. 不删除已有功能来简化实现。
7. 不编造 API、方法、配置项或依赖版本。
8. 关键模块必须具备类型定义和清晰接口。



## 13. 文档体系与更新分工

### 13.1 开发前按顺序阅读

1. 本文件：项目目标、技术栈和架构原则。
2. [LESSONS.md](LESSONS.md)：近期工作做错过什么，以及能拦住它的规则。
4. [docs/subsystems/README.md](docs/subsystems/README.md)：要改的子系统的设计参考，再顺着其中的源码链接核对实现。

### 13.2 每份文档管什么

| 文档 | 管什么 | 不放什么 |
| --- | --- | --- |
| `agents.md`（本文件） | 项目定位、技术栈、架构与安全原则、文档分工 | 具体实现细节、单次事故记录 |
| `README.md` | 面向使用者：能力概览、目录结构、启动 / 测试 / 部署命令 | 设计推理、开发规则 |
| `docs/subsystems/*.md` | 各子系统**当前**的职责边界、数据归属、运行路径、状态迁移、对外契约、失败行为、验证命令 | 未落地的方案、历史过程 |
| `docs/code-standards.md` | 可检查的合并门槛：改动范围、测试、验收命令、评审清单 | 只出现过一两次、还没被证实的经验 |
| `LESSONS.md` | 返工和漏检沉淀出的教训：规则 + 原因 + 证据 + 出现天数 | 子系统设计说明、通用常识 |
| `.env.example` | 每个环境变量及其安全默认值 | 真实密钥 |
| `alembic/versions/` | 数据库结构的每一次变化 | 手工改库 |
| `sdk/python/`、`sdk/python/INTEGRATION.md` | 官方 Python 异步 SDK 与客户端对接文档（含服务端管理接口） | 服务端内部实现细节 |
| `sdk/android/`、`sdk/android/INTEGRATION.md` | Android 原生 Kotlin SDK 与客户端对接文档 | 服务端内部实现细节 |
| `sdk/typescript/`、`sdk/typescript/INTEGRATION.md` | 通用 Web / Node TypeScript SDK 与客户端对接文档 | 服务端内部实现细节 |
| `sdk/swift/`、`sdk/swift/INTEGRATION.md` | Swift 原生 SDK（iOS 15+ / macOS 12+ / Linux）与客户端对接文档 | 服务端内部实现细节 |
| `skills/` | **运行时**提供给 Agent 的 ADK Skills（`SAAS_AGENT_SKILLS_DIR`） | 指导开发的文档 |

同一个事实只写在一份文档里，其他地方链接过去。

### 13.3 什么时候更新什么文档

更新随同一个改动完成，不留到“以后补”。

| 触发条件 | 必须更新 |
| --- | --- |
| 改变项目定位、核心技术栈、架构或安全原则 | 本文件第 1–12、14 节。**只有用户明确授权才可修改**，AI 不得自行改写 |
| 改变某个子系统的职责、对外接口（HTTP / SSE / WebSocket / AG-UI 事件语义）、数据模型、应用隔离边界、状态机、失败或兼容行为 | 该子系统在 `docs/subsystems/` 下的参考页；尚无参考页时在本次改动中新建，并登记到索引 |
| 新增服务端能力或对外接口（HTTP / SSE / WebSocket / AG-UI / A2UI / Live 契约、路径、查询参数、请求/响应字段、默认值或错误码）发生改动 | **同一改动中必须同步更新全部四端 SDK**（`sdk/python/`、`sdk/typescript/`、`sdk/android/`、`sdk/swift/` 的模型/DTO 与默认值、客户端方法与参数、协议适配、单元/集成测试及各自 `INTEGRATION.md` 对接文档），运行 `docs/code-standards.md` 中四端 SDK 全部验收命令验证通过，并执行 `python scripts/publish_sdks.py` 将更新后的四端 SDK 打包上传至 SSH 服务器自托管下载目录（`https://agent.bahew.com/downloads/sdk/`，无需依赖 npm / PyPI / Maven Central 等公共仓库）并完成线上校验。因线上托管目录与 `D:\workspace\bahew-agent-docs` 统一使用无版本号稳定入口（`latest` 产物、Python PEP 503 `simple/` 索引、Hosted Maven 仓库与 `latest.json` / `SHA256SUMS.txt`），常规更新和上传 SDK 文件时无需反复修改 `D:\workspace\bahew-agent-docs` 文档（仅当安装方式或对外 API 使用示例发生变化时才更新文档站） |
| 新增、删除、重命名模块文件或路由 | `README.md` 目录结构；涉及契约时同时更新子系统参考页 |
| 新增或修改 ORM 模型 / 表结构 | `alembic/versions/` 新迁移 + 子系统参考页的数据部分 |
| 新增或修改配置项 | `config.py` + `.env` + `.env.example` + 生产环境 `.env` + 子系统参考页（如该配置改变行为）。**涉及到修改环境变量文件时，`.env`、`.env.example`（保留安全默认值与占位符，不写入真实密钥）与生产环境 `.env` 必须同步修改**（保留生产密钥、数据库/Redis、CORS 与路径配置，并在每个配置项后单独成行补充中文作用注释）；修改后必须重启线上服务（如 `systemctl restart saasagent.service`，或 Docker 部署 `docker compose up -d --build`）使其生效并核验健康检查 |
| 新增依赖或调整版本约束 | `pyproject.toml` + `uv.lock`，并在完成报告中写明理由 |
| 改变启动、测试或部署方式 | `README.md` 第三节 + `docs/code-standards.md` 验收命令 |
| 发现返工：修复了之前已完成的工作、漏掉的测试失败、被用户纠正的做法、验证太薄导致的问题 | `LESSONS.md`：新增教训或给已有教训追加证据和日期 |
| 一条教训在 **3 个不同日期** 出现 | 把规则和证据晋升到 `docs/code-standards.md`，在 `LESSONS.md`“已晋升”中留一行指向 |
| 一条代码标准被证明过时或错误 | 删除或改写该条，并在 `LESSONS.md` 中记录依据 |
| 纯内部重构，契约不变 | 不改文档；在完成报告中写明“契约不变” |



## 14. 最终目标

交付一个可以独立部署、可持续扩展的通用 AI Agent Server。

它应该具备：

- ChatGPT / Claude 类似的对话后端能力
- Google ADK 驱动的 Agent Runtime
- AG-UI 标准交互协议
- 多用户和多用户隔离
- 长期记忆
- MCP 和可扩展工具生态
- 多模型支持
- 流式交互
- 生产级运行能力

所有架构和实现决策都必须围绕这个目标。
