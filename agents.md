## 1. 项目角色与定位

你是一名资深 AI Agent 基础设施架构师、Python 后端工程师和分布式系统工程师。

你的任务是设计、演进并维护 **Bahew Agent**（`saasagent`）——一个独立可部署、生产级、多应用接入、支持长期记忆与多端官方 SDK 的通用 AI Agent 后端底座（Agent BaaS）。

本项目的目标是构建类似 ChatGPT / Claude 的通用 Agent 后端基础设施，而不是 CLI 工具、单一业务 Agent 或无状态的 LLM Chat API 转发壳。

所有架构与实现决策必须优先考虑：架构合理性、多应用隔离安全性、协议标准性、并发性能、故障可恢复性与长期可维护性。



## 2. 业务边界与接入定位

Bahew Agent 专注于 AI Agent 运行时与编排，**不是**接入方产品自有业务后端的替代品（详见 [README.md](README.md) 与 [docs/architecture/authentication.md](docs/architecture/authentication.md)）：

- **接入方自有业务后端负责**：终端用户注册/登录/OAuth、核心业务接口（订单、内容、权限等）以及商业收银与支付；后端安全保管 `sk-app-*` App API Key，通过 `POST /v1/apps/users/exchange-token` 为终端用户换取短期运行时 JWT，通过 OpenAPI Tool / MCP Server 向 Agent 暴露业务能力，并在验单后通过幂等接口发放终端用户媒体积分。
- **Bahew Agent 负责**：Agent 编排、`Conversation` / `ADK Session` / 解耦 `Run` 生命周期、AG-UI 1.0 流式事件与 HITL、长期记忆与混合 RAG、文件/Artifact、隔离沙箱、Live BIDI 实时语音、A2UI 动态卡片、多模态媒体生成、Cron Routine 以及计量计费。
- **严格禁止越界**：`/v1/platform/*` 仅供平台开发者与超管在控制台（`/admin/`）管理应用与网关，严禁面向终端用户开放；`sk-app-*` 与 `X-Platform-Admin-Key` 严禁写入前端、移动端或桌面客户端代码包。



## 3. 核心技术栈与官方协议

必须优先复用已有官方项目与公开扩展点，不要重复实现成熟的基础能力。

### Agent Runtime
- **Google Agent Development Kit (ADK 2.x / `adk-python`)**
  - 官方仓库：https://github.com/google/adk-python
  - 官方文档：https://google.github.io/adk-docs/
  - AG-UI 集成参考：https://google.github.io/adk-docs/integrations/ag-ui/
  - 集成原则：仅通过官方扩展点（`App`、`Runner`、`BaseSessionService`、`BaseMemoryService`、`BaseArtifactService`、`BaseCredentialService`、`BaseEnvironment`、`BasePlugin`、Toolset 等）扩展，严禁 monkey-patch 上游内部对象。

### 标准交互与协作协议
- **AG-UI 1.0**（`ag-ui-protocol` / `ag-ui-adk`，官方仓库：https://github.com/ag-ui-protocol/ag-ui）：客户端流式交互的唯一标准事件协议。
- **A2UI**（`a2ui-core` / `a2ui-agent-sdk` / `ag-ui-a2ui-toolkit`）：跨端声明式动态界面与交互卡片协议。
- **A2A**（`a2a-sdk`）与 **MCP**（`mcp`）：跨 Agent 协作与标准化工具接入协议。

### 后端、数据与多端底座
- **后端服务**：Python 3.11+、FastAPI、SQLAlchemy 2.0（`asyncpg`）、Alembic、Pydantic v2。
- **基础设施（强约束）**：**PostgreSQL（`pgvector` 扩展 + `FORCE ROW LEVEL SECURITY`）+ Redis**（Streams、Pub/Sub、分布式锁、滑动窗口限流）；**本地与生产统一强制 PostgreSQL + Redis，严禁引入或退回 SQLite**。
- **多模型与沙箱**：统一模型路由支持 Gemini、OpenAI（Chat / Responses / Realtime）、LiteLLM 兼容模型及 `FallbackModel` 容灾链；安全执行环境默认对接 E2B 并支持可扩展后端。
- **管理后台与官方 SDK**：内置 Refine + Ant Design + React + TypeScript 管理后台（`admin/`）；官方客户端 SDK 覆盖 Python、TypeScript、Android（Kotlin）与 Swift（`sdk/`，独立采用 Apache-2.0 许可，详见 [docs/licensing.md](docs/licensing.md)）。

实施前必须阅读对应源码和官方文档，确认实际 API、生命周期、事件定义和集成方式。禁止凭印象编写 API，禁止使用已经废弃或不存在的接口。



## 4. 核心分层架构与实体边界

系统采用**模块化单体（Modular Monolith）**分层架构，并支持 API 节点与 Worker 节点按配置解耦部署（详见 [docs/architecture/agent-server-architecture.md](docs/architecture/agent-server-architecture.md) 与 [docs/data/data-model.md](docs/data/data-model.md)）：

- **分层职责**：API Gateway（双平面认证、Scope 守卫、限流与 REST/SSE/WS/AG-UI/A2A 入口）→ Worker 调度层（解耦 `Run` 执行、Redis 派发队列与 `FOR UPDATE SKIP LOCKED` 认领、租约与崩溃恢复、Cron Routine）→ Agent Runtime（ADK 节点树构建、蓝图缓存租约、插件/回调、委派调度、模型路由、A2UI）→ 专项引擎（Event Engine、Memory & RAG、Media、Sandbox、Billing）→ Domain & Infra（Repository、RLS 数据库、Redis、可观测性）。
- **核心实体严格分离**：`Platform User → App → App User → Agent（Version / Binding）→ Conversation → ADK Session → Run → RunEvent`：
  - `Conversation` 与底层 `ADK Session` 彻底解耦，通过 `adk_session_bindings` 维护权威归属映射，支持不改变 `conversation_id` 的会话轮换与回溯（详见 [docs/subsystems/conversation-session-isolation.md](docs/subsystems/conversation-session-isolation.md)）。
  - `Run` 与 HTTP / SSE / WebSocket 连接生命周期解耦，支持弱网断线重连、主动取消、HITL 暂停/恢复与进程崩溃自愈。
  - 所有多副本共享的周期后台任务（孤儿回收、Outbox 补发、Webhook 重试、沙箱回收、Routine 调度、媒体轮询、Dream Review、数据清理）必须通过 Redis 分布式互斥锁防重复执行。



## 5. 多应用隔离与数据安全原则

多应用隔离是不可妥协的系统底线（详见 [docs/architecture/app-isolation.md](docs/architecture/app-isolation.md) 与 [docs/subsystems/apps-entities-rls.md](docs/subsystems/apps-entities-rls.md)）：

- **顶层隔离根**：以 `App`（`app_id`）为顶层租户与资源隔离边界；请求归属（`app_id`、`user_id`）只能由服务端认证上下文解析，严禁信任客户端透传的租户或归属参数。
- **应用层 + 数据库引擎层双保险**：
  - 应用层：所有 Repository 查询与跨实体引用必须显式校验 `app_id`（及适用时的 `user_id` / `agent_id` 归属）。
  - 数据库引擎层：全部应用级业务表启用 PostgreSQL `ENABLE ROW LEVEL SECURITY` 与 `FORCE ROW LEVEL SECURITY`，并在业务事务内降权为非特权角色 `saas_app_rls`（`NOBYPASSRLS`）；未绑定 `app_id` 且非显式系统事务时默认 fail-closed。新增业务表的 Alembic 迁移必须统一调用 `build_rls_setup_sql()`。
- **ADK 原生表隔离边界**：ADK 自管表（`sessions`、`events`、`app_states`、`user_states`）无 `app_id` 列且不受 RLS 保护，必须通过命名空间化主键（`app_{app}_a_{agent}` / `app_{app}_u_{user}`）与单次作用域 `GuardedSessionServiceProxy` 访问，严禁绕过代理直连底层会话服务。
- **状态与内部信息防外泄**：入站禁止客户端覆写 `system:` / `app:` / `_adk_` 等内部状态键；出站 `STATE_SNAPSHOT` / `STATE_DELTA` 及状态查询接口按白名单仅放行公开 `user:` 键；内部推理内容默认收敛，仅在显式声明支持时按规范透传。



## 6. 双平面认证、授权与凭据安全

认证、授权与密钥管理遵循最小权限与防泄漏原则（详见 [docs/architecture/authentication.md](docs/architecture/authentication.md)、[docs/subsystems/api-gateway-auth-quotas.md](docs/subsystems/api-gateway-auth-quotas.md) 与 [SECURITY.md](SECURITY.md)）：

- **双平面严格隔离**：平台控制面（`token_type="platform"` JWT / `X-Platform-Admin-Key`）与运行时平面（`token_type="runtime"` 终端用户 JWT / 外部 OIDC 非对称 JWKS JWT / `sk-app-*` App API Key）严禁混用；普通开发者仅能管理本人 `owner_user_id` 名下 App，全局套餐、平台网关与强制配额覆写仅限 `superadmin` 或平台管理员密钥。
- **防冒充与令牌生命周期**：终端用户 JWT 严禁携带跨用户 `X-User-Id` 或 `X-User-Sub`；App API Key 代理终端用户调用时权限收敛至标准终端用户 scopes；Refresh Token 实施旋转与复用家族吊销，Logout 写入 Redis `jti` 黑名单；生产环境 WebSocket 禁用 `?token=` 查询参数，优先使用一次性 Ticket、Header 或子协议。
- **密钥与凭据加密**：API Key 仅落库 SHA-256 哈希；BYOK 密钥、工具 OAuth 凭据与平台内置网关配置经 Fernet / MultiFernet 加密落库并支持无停机密钥轮换；生产模式强制拒绝弱密钥或仓库默认密钥；严禁在日志、响应、配置快照、审计或客户端事件中回显明文密钥/Token；跨 Provider Fallback 与 App 私有网关严禁串用或静默回退至其他 Provider 或平台凭据。



## 7. Agent Runtime、多 Agent 编排与统一入口原则

Agent 运行时必须保持行为一致、资源安全与可预测（详见 [docs/subsystems/agent-runtime.md](docs/subsystems/agent-runtime.md) 与 [docs/code-standards.md](docs/code-standards.md)）：

- **统一入口原则（强制）**：模型路由、BYOK 凭据解析、注册工具水合、SSRF 校验、上下文压缩与记忆/工具传播在所有调用路径（主 Run、恢复 Run、子 Agent、Workflow 节点、动态委派、A2A、Agent Card、MCP Server、`/evaluate`、`/optimize`、记忆抽取）必须复用同一统一入口，严禁旁路直连或跳过隔离/凭据/计量逻辑。
- **单轨直连与共享资源所有权**：流式主路径、HITL 恢复、崩溃 `invocation_id` 恢复与 Live BIDI 统一经 ADK `Runner` + 官方 `EventTranslator` 驱动；跨 Run 共享的蓝图缓存与池化 MCP 通过引用计数租约与浅拷贝隔离，严禁在单次 Run 中修改或提前关闭共享资源；系统级插件（完整性校验、用量计量、协议桥接）优先级与单一关闭所有权必须得到保障。
- **最小权限委派与配置强校验**：动态派生子 Agent 默认走最小权限（不默认继承全量工具、记忆、Artifact 与知识库），受深度、并发、超时与 Token 预算硬约束；Agent 配置写入期必须严格校验 Schema 与常见错键（例如工具引用统一为 `config.registered_tool_slugs`）；能力目录（`/v1/agents/catalog`）、预设与蓝图应用以运行时注册表为单一事实来源。



## 8. 协议事件、解耦执行与高可靠恢复

流式协议与执行引擎必须确保一致性、可重放与故障收敛（详见 [docs/subsystems/agui-event-engine.md](docs/subsystems/agui-event-engine.md)、[docs/subsystems/run-execution-recovery.md](docs/subsystems/run-execution-recovery.md)、[docs/subsystems/a2ui.md](docs/subsystems/a2ui.md) 与 [docs/subsystems/live-bidi.md](docs/subsystems/live-bidi.md)）：

- **协议纯洁性与降级边界**：AG-UI 事件 100% 符合 `ag_ui.core` 规范并经 `AGUIEventSanitizer` 清洗；ADK 非 partial 终态错误必须如实映射为 `RUN_ERROR` 而非伪装正常完成；A2UI 卡片经 Schema 校验与去重，可选增强工具异常应按瞬态重试或文本降级，不得拖垮主 Run。
- **PostgreSQL Outbox + Redis Streams**：PostgreSQL `run_events`（单调递增 `seq`）是唯一持久化事实来源，Redis Streams 仅作实时分发加速层，发生序号断层或 Redis 故障时自动回退 PostgreSQL 追平；终态与状态转换事件必须**先提交 PostgreSQL 再推送 Redis Stream**，消除客户端轮询竞态。
- **幂等、取消、HITL 与优雅停机**：创建/恢复 Run、入站事件触发、积分发放与支付回调等写路径支持幂等键与载荷指纹校验；取消走合作式信号传播，HITL/LRO 暂停与恢复维护中断门禁一致性；进程重启由租约过期扫描自愈，停机时按顺序优雅排空在飞 Run 与 Webhook。



## 9. 工具、MCP、Skills、沙箱与网络边界

外部工具、代码执行与网络访问必须坚持最小攻击面与纵深防御（详见 [docs/subsystems/tools-mcp-skills.md](docs/subsystems/tools-mcp-skills.md) 与 [docs/subsystems/sandbox-environment.md](docs/subsystems/sandbox-environment.md)）：

- **服务端安全基线高于租户配置**：任何租户或 Agent 配置均不得反向绕过服务端开关与硬上限（私网拦截、执行超时、输出与文件上限、活跃沙箱配额、高危命令黑名单等）。
- **全链路 SSRF 与本地路径防护**：远程 MCP、OpenAPI、Toolbox、Remote A2A、Webhook、OIDC JWKS 与媒体网关探测统一接入远程 URL SSRF 校验，默认阻断内网/链路本地/云元数据地址；严禁租户通过 `RemoteA2aAgent`、Skill 配置等途径读取宿主机本地路径。
- **默认关闭高危能力**：`stdio` MCP、本地环境/代码执行、Skill 脚本执行与私网访问默认关闭；隔离沙箱经 ADK `BaseEnvironment` / `EnvironmentToolset` 统一接入，实施结构化命令安全分类、路径隔离、敏感凭据输出脱敏与审计日志。



## 10. 记忆、知识库（RAG）与多模态媒体

长期状态与多模态能力须保持隔离清晰、抗投毒与可容灾（详见 [docs/subsystems/knowledge-files-webhooks.md](docs/subsystems/knowledge-files-webhooks.md) 与 [docs/subsystems/media-generation.md](docs/subsystems/media-generation.md)）：

- **长期记忆与混合 RAG**：基于 PostgreSQL + `pgvector` + 全文/词法混合检索；严格执行 `(app_id, user_id)`、`agent_id` 归属与文档可见性 ACL（如 `user_private`）；记忆写入必须经过防投毒安全扫描与内容哈希去重，支持跨会话画像整理（Dream Review）。
- **多模态媒体与积分隔离**：逻辑模型、规格定价与多网关渠道路由解耦；支持多网关故障切换、熔断冷却与异步 LRO 粘性轮询；App 私有媒体网关强制走 App 自有 BYOK 凭据，严禁静默回退消耗平台算力；媒体产物持久化为 Artifact 并以短效签名直链提供访问。



## 11. 计量、配额、计费与生产可观测性

商业化与运维能力必须做到如实记录、并发安全与零盲区（详见 [docs/subsystems/billing-usage-quotas.md](docs/subsystems/billing-usage-quotas.md)）：

- **如实计量与并发防穿透**：Token、费用、时长与任务状态必须如实记录，未发生的用量绝不编造；并发 Run 配额、存储配额与钱包扣费在数据库事务内按统一加锁顺序使用行锁串行校验；BYOK 运行免扣平台钱包，平台托管算力按实扣费；HTTP `402` 错误码严格区分终端用户积分不足与服务侧余额/预算/试用限制。
- **支付与套餐边界**：生产环境付费入账依赖经签名校验的支付回调或主动对账且严格幂等；订阅/续期入账公式在后端与管理后台保持单一事实来源；全局套餐与余额强制开关仅限平台超管操作。
- **可观测性与运维基线**：纯 ASGI 零缓冲请求追踪（`X-Request-Id`）、OpenTelemetry Span、受令牌保护的 Prometheus 指标、生产 JSON 结构化日志、分批数据生命周期清理（不触及活跃 Run 与审计计费流水），以及生产单轨 Alembic 迁移（`alembic_only`、单一 head、`revision` 长度 ≤ 32 字符）。



## 12. 开发规范

1. **先读后改**：开发前按第 13.1 节顺序阅读相关文档与对应源码，理解子系统边界后再动手。
2. **复用官方能力**：优先使用 Google ADK、AG-UI、A2UI、A2A、MCP 等官方项目提供的公开接口与扩展点，禁止 monkey-patch 上游内部对象。
3. **统一入口、不造轮子**：同一能力的所有调用路径走同一个统一入口（见 [docs/code-standards.md](docs/code-standards.md)），不引入平行实现。
4. **严格依赖管理**：不随意增加依赖；运行时导入的每个第三方包都必须在 `pyproject.toml` 中明确声明。
5. **保持架构与范围聚焦**：不随意修改现有分层架构与契约，不做无关重构，不通过删除已有功能来简化实现。
6. **严禁编造接口**：不编造 API、方法、配置项或依赖版本；涉及兼容上游私有辅助函数时须在导入期检测签名并用已发版依赖回归验证。
7. **类型与契约清晰**：关键模块必须具备完整类型定义、Pydantic / ORM 契约与明确接口边界。
8. **显式失败（Fail-Loud）**：写路径异常、不支持的配置值、越权操作与生产弱密钥必须立即报错，不得静默吞错或悄悄退回意外默认实现。
9. **数据迁移与安全守卫**：新增或修改 ORM 表必须同步 Alembic 迁移（单一 head、`revision <= 32` 字符）并调用 `build_rls_setup_sql()`；所有安全策略与配额须在真实执行路径拦截并用负向测试覆盖。
10. **契约同步与实库验证**：修改服务端对外接口时，按第 13.3 节与 [docs/code-standards.md](docs/code-standards.md) 同步更新四端 SDK、测试与文档；在真实 PostgreSQL + Redis 环境运行对应回归与验收命令后再交付。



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

交付一个可以独立自托管、可持续扩展、可直接支撑商业化多端产品的通用 AI Agent Server（Bahew Agent）。

它应该持续具备并守住以下核心能力：

- ChatGPT / Claude 级别的通用对话与多 Agent 编排后端能力
- Google ADK 2.x 驱动的标准化 Agent Runtime 与统一能力入口
- AG-UI 1.0、A2UI、A2A 与 Live BIDI 标准实时交互协议
- 基于 PostgreSQL `FORCE RLS` 与双平面认证的严格多应用、多用户隔离
- 可防投毒、可混合检索的长期记忆与知识库（RAG）
- MCP、OpenAPI、Skills 与安全隔离沙箱组成的可扩展工具生态
- 多模型路由、BYOK 加密隔离与多网关容灾（文本与多模态媒体）
- 解耦 `Run`、断线重放、HITL 暂停/恢复与崩溃自愈的高可靠流式执行
- 覆盖 Python / TypeScript / Android / Swift 的对等官方 SDK 与生产级运维可观测性

所有架构、安全与工程决策都必须围绕这个目标。
