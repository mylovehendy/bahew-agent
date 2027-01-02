# 工具、MCP 与 Skills

## 职责与边界

- **负责**：
  - 通过 [`mcp_skills.py`](../../src/saas_agent/agent_runtime/mcp_skills.py) 将配置规格解析为 ADK 原生 `SkillToolset`（支持内联规格、目录加载及 `markdown`/`skill_markdown` 通过 `load_skill_from_markdown` 构建；含 `SkillRegistry` / `GCPSkillRegistry`、`skills_folder` 与生命周期策略）、`McpToolset` / `_PooledMcpToolset`（支持可选 `include_output_schema` 透传）、`RemoteMcpServer`（`ManagedAgent` 服务端 MCP）、`OpenAPIToolset`、`EnvironmentToolset`、`ToolboxToolset` 及 CodeExecutor。
  - 通过 [`builtin_tools.py`](../../src/saas_agent/agent_runtime/builtin_tools.py) 与 [`plugins.py`](../../src/saas_agent/agent_runtime/plugins.py) 管理内置安全函数工具、`preload_memory`/`load_memory`、`enterprise_web_search`、`generate_image` / `generate_video`（LRO 媒体生成工具，见 [media-generation.md](media-generation.md)）、`ModelConsultTool`（含配套 `ForceEscalationPlugin`、`ModelConsultObservabilityPlugin`）、检索工具（`VertexAiRagRetrieval`、`VertexAiSearchTool`、`DiscoveryEngineSearchTool`、按 `app_id` 子目录隔离的 `FilesRetrieval`、`LlamaIndexRetrieval`）与 Provider 相关行为。
  - 在构建阶段强制实施多应用网络安全与沙箱执行边界。
- **不负责**：
  - Agent 树的组装与蓝图缓存生命周期（见 [agent-runtime.md](agent-runtime.md)）。

## 安全边界与事实来源

- **服务端全局策略（`Settings`）高于租户配置**：
  - `resolve_effective_allow_private` 保证仅当服务端允许私网访问（`server_allow_private=True`，即 `allow_private_mcp_urls=True` 或非生产环境）时，才可能允许私网 URL；当 `server_allow_private=False` 时，租户 `spec["allow_private_network_access"] = True` **无法绕过**拦截。
  - `validate_remote_url` 校验 `http`/`https` 协议、拒绝 netloc 反斜杠 `\`、去除 hostname 尾点 `.`、阻断元数据主机（含 `metadata.goog`/`*.metadata.goog`/`169.254.169.254`/`100.100.100.200`）、`localhost`/`.local`/`.internal`/`.localhost`、字面 IP、IPv4 映射 IPv6（`::ffff:...`）及非全球单播地址（`not ip.is_global`，覆盖 CGNAT `100.64.0.0/10`），并在 DNS 可解析时阻断解析到内网/链路本地 IP 的域名；`extract_auth_scheme_urls` 同步校验 `auth_scheme` 内 OAuth2/OIDC 端点 URL；租户 `SKILL.md` Frontmatter 与内联 metadata 禁止 `adk_inject_state`（防止展开 `{temp:*}`/`{app:*}`/`{artifact.*}`），且 `build_adk_skill_from_spec` 兼容 ADK 2.17 `load_skills_from_dir` 返回 `list[Skill]`、`progress_callback="log"` 使用异步函数。
  - `build_mcp_connection_params`、`build_openapi_toolset`、`build_toolbox_toolset`、`_build_instruction`（`McpInstructionProvider`）与 `_build_remote_a2a_agent`（`agent_card` 仅允许 `http://`/`https://` URL，禁止本地路径）全部接入上述 SSRF 策略边界；`StreamableHTTPConnectionParams` 支持透传 `terminate_on_close`，`build_mcp_toolset` 的 `require_confirmation` 支持布尔、可调用谓词、命名谓词注册（`register_mcp_confirmation_predicate`）与按工具名列表（浅拷贝 `McpTool` 避免污染缓存）；`build_openapi_toolset` 与 `build_mcp_toolset`（`_build_mcp_header_provider`）均支持 `headers`、`forward_app_headers` 与 `header_state_mapping`（按 `system:app_id`/`app_id`、`system:user_id`/`user_id`、`system:external_sub`/`external_sub` 顺序安全读取服务端注入身份状态）；远程 MCP 支持 `inject_credential_bearer=true` 配合 `credential_key` 在服务端经 [`oauth_negotiation.py`](../../src/saas_agent/agent_runtime/oauth_negotiation.py) 动态拉取/刷新用户加密 Token 并注入请求头（模型与前端不接触明文）；通用工具可复用 `negotiate_oauth_credential` 三阶段协商与带全链路 SSRF 校验的 `SaasOAuth2DiscoveryManager`（校验 `issuer_url`/`resource_url` 及返回元数据中的端点/授权服务器 URL；严禁向 `session.state` 写入 `refresh_token`）；`adk_request_credential` 在向客户端发出 AG-UI `TOOL_CALL_ARGS` 与 `Interrupt.metadata.authConfig` 时经 copy-on-write 剥离 `clientSecret`/`codeVerifier`/`accessToken`/`refreshToken` 等敏感键（不改写 ADK Session 内持久化事件）；OAuth2 刷新遇确定性 `400`/`401` 撤销时自动清理 `adk_tool_credentials` 失效记录（`5xx`/超时保留）；同时提供终端用户级薄管理 API `/v1/user-credentials`（`GET` 仅返回元数据、`PUT /{credential_key}` 加密预置注入、`DELETE /{credential_key}` 撤销解绑）；声明式 `graph_workflow` 中启用 `require_confirmation`/`parameter_binding` 的 `kind="tool"` 节点会自动解包 `FunctionTool.func` 并校验 `max_parallel_workers` 必须配合 `parallel_worker=True`。
- **沙箱与 Stdio 守卫**：
  - `StdioConnectionParams` 仅在 `Settings.allow_stdio_mcp_servers=True` 时开放。
  - `LocalEnvironment` 与 `UnsafeLocalCodeExecutor` 分别受 `allow_local_environment` 与 `allow_skill_script_execution` 守卫；容器执行器受 `allow_container_code_executor` 守卫。
  - 运行时 `EnvironmentToolset` 与 `SkillToolset(environment=...)` 通过 `SaasManagedEnvironment` 接入 [`SandboxManager`](sandbox-environment.md) 实施租户/用户/会话隔离、命令安全策略、超时配额与审计。
- **动态多 Agent 委派工具守卫（`delegation.py`）**：
  - `BUILTIN_TOOL_REGISTRY` 注册 `spawn_subagent`、`call_registered_agent` 与 `list_registered_agents`。
  - `spawn_subagent` 仅允许从父节点安全工具集（或 `delegation.allowed_spawn_tools`）中按交集选取工具，默认剔除前端工具、HITL 暂停工具与静态 `transfer_to_agent`；未传 `tools` 时采用最小权限默认 `[]`（且 `inherit_memory` / `inherit_artifacts` / `inherit_knowledge_bases` 默认 `False`），达到 `max_depth` 时自动剥离子节点的委派工具。
  - `call_registered_agent` 与 `list_registered_agents` 仅依据服务端 `Principal` 的 `app_id` 查询已启用且 `publish_status="published"` 的自有/绑定 Agent，严禁跨 App 越权调用。

## `/v1/tools` 写入校验与辅助接口

- **写入期严格校验（[`tools.py`](../../src/saas_agent/api_gateway/routers/tools.py) `_validate_tool_config`）**：
  - `mcp_server`：强制校验 `url` 非空与传输协议白名单；未开启 `SAAS_AGENT_ALLOW_STDIO_MCP_SERVERS` 时拦截 `stdio`（403）；对 `url` 执行异步 SSRF 校验（403）。
  - `openapi`：通过 `validate_and_parse_openapi_spec` 解析 JSON/YAML 规格，对所有 `servers[].url` 执行异步 SSRF 校验（403），并经 `OpenAPIToolset.get_tools()` 校验至少生成 1 个有效接口工具（否则 400）。
  - `skill`：通过 `validate_tenant_skill_spec` **显式拒绝**租户提交 `source="directory"`、`source="skills_dir"` 或任何 `path`/`dir`/`skill_dir` 宿主机路径字段（403）；当 `source="builtin_skill"` 时严格校验 `builtin_name` 在 `SAAS_AGENT_SKILLS_DIR` 白名单内（非法字符/路径穿越返回 403，未知技能返回 400）；其余内联/Markdown 规格使用 ADK 公开 API 校验 Frontmatter（400）。
  - `builtin`：校验 `tool_name`（或 `slug`）必须属于 `BUILTIN_TOOL_REGISTRY` 或受支持的 Provider 原生名（`web_search`、`code_interpreter`、`model_consult`）。
- **辅助解析与探测端点**：
  - `GET /v1/tools/skills/builtin`（`agents:read`）：通过 ADK 公开 API `list_skills_in_dir` 返回平台白名单内置 Skill 元数据与 L3 资源清单（绝不暴露宿主机路径）。
  - `GET /v1/tools/skills/builtin/{builtin_name}`（`agents:read`）：导出指定平台内置 Skill 的 `SKILL.md` 与文本 L3 资源供开发者复制并自定义（路径穿越/非法字符返回 403，未知技能返回 400）。
  - `POST /v1/tools/skills/parse`（`agents:write`）：接收 `SKILL.md` 或 `.zip` 技能包（`multipart/form-data`），基于 `parse_skill_archive_bytes` 限制条目数（≤200）与解压总大小（≤10 MiB）、防 Zip Slip 与符号链接、跳过非 UTF-8 二进制资源并返回警告、检测 `scripts/` 并提示需为 Agent 开启隔离沙箱（`skill_environment`），返回 L1/L2/L3 预览与可直接保存的 `config`。
  - `POST /v1/tools/skills/upload`：一步完成上传、解析校验与入库（`kind="skill"`），受当前 App RLS 隔离并记录 `tool.create` 审计日志。
  - `POST /v1/tools/mcp/discover`：在通过 SSRF 校验后使用非池化 `McpToolset` 探测远程 MCP Server 并返回 `{ok, transport, latency_ms, tools, error}`（连接失败返回 HTTP 200 且 `ok=false`，SSRF 返回 403）。
  - `POST /v1/tools/openapi/preview`：支持 `spec_dict`、`spec_str`（JSON/YAML）或 `spec_url`（逐跳校验重定向防 SSRF，响应体 ≤2 MiB），返回解析后的标题、版本、servers、可用工具列表与规范化 `spec_dict`。
- **多 Skill 动态检索（`AppPostgresSkillRegistry`）**：
  - 实现 Google ADK 官方 `SkillRegistry` 接口（`search_skills`、`get_skill`、`search_tool_description`），基于 PostgreSQL `tool_registrations` 并严格按 `app_id` RLS 隔离。
  - Agent 配置 `config.skill_registry: {"type": "app_postgres", "max_results": 8, "include_builtin_skills": false}`（或简写 `true`）后，`ADKRunnerAdapter`（经由 `resolve_skills_and_mcp_tools` 统一入口）自动挂载带 `search_skills` / `load_skill` 工具的 ADK `SkillToolset`（内置 30s TTL 缓存与 `invalidate()`，且 `tree_has_ephemeral_resources` 将 `skill_registry` 排除出蓝图缓存；配置 `lifecycle_config` 时自动启用 `FeatureName.SKILL_LIFECYCLE`）；`SaasLoadMcpResourceTool` 保留 `tool_name_prefix` 前缀并通过 `_append_dynamic_instructions` 注入资源列表；支持中英文混合关键词检索与按需加载。

## 验证命令与测试覆盖

```powershell
python -m pytest -o "pythonpath=src" tests/phase3/test_tools_studio_and_skills_upload.py tests/phase3/test_p0c_entity_lifecycles_and_tools.py tests/phase3/test_stage1_audit_fixes.py tests/phase2/test_adk_native_skills_plugins_mcp.py tests/phase3/test_adk_full_coverage.py tests/phase3/test_dynamic_delegation.py -v
```
