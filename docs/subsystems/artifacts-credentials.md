# Artifact、BYOK 凭据与主密钥轮换

> 源码：`src/saas_agent/agent_runtime/artifact_service.py`、`src/saas_agent/agent_runtime/credential_service.py`、`src/saas_agent/domain/crypto.py`、`scripts/rotate_encryption_key.py`

## 职责与边界

- **负责**：
  - 通过 [`PostgresArtifactService`](../../src/saas_agent/agent_runtime/artifact_service.py) 实现 Google ADK 原生 `BaseArtifactService`，支持 `postgres`（默认）、`filesystem`、`s3` 与 `gcs` 后端，严格按 `(app_id, user_id, session_scope)` 隔离会话及用户级 Artifact。
  - 通过 [`PostgresCredentialService`](../../src/saas_agent/agent_runtime/credential_service.py) 实现 Google ADK 原生 `BaseCredentialService`，安全保存终端用户第三方工具 OAuth / Bearer 凭据。
  - 通过 [`CredentialVault`](../../src/saas_agent/domain/crypto.py) 基于 `cryptography.fernet.MultiFernet` 对应用 BYOK 密钥、工具凭据、Webhook Secret 与平台内置网关密钥实施静态加密与无停机主密钥轮换。
- **不负责**：
  - 跨会话独立用户文件上传（`/v1/files`，由 `api_gateway/routers/files.py` 复用 `create_blob_store` 管理，见 [knowledge-files-webhooks.md](knowledge-files-webhooks.md)）。
  - OAuth 2.0 三阶段协商流程本身（由 `agent_runtime/oauth_negotiation.py` 负责，见 [tools-mcp-skills.md](tools-mcp-skills.md)）。

## 数据归属与事实来源

- **PostgreSQL 权威表（均纳入 `APP_ID_RLS_TABLES`，启用 `FORCE RLS`）**：
  - `adk_artifacts`：唯一键 `UQ(app_id, app_name, adk_user_id, session_scope, filename, version)`；外部对象存储模式下仅保存 `_blob_store` 元数据与 `blob_key` 引用。
  - `adk_tool_credentials`：唯一键 `UQ(app_id, user_id, credential_key)`，密文列 `encrypted_credential`。
  - `app_credentials`：唯一键 `UQ(app_id, provider)`，密文列 `encrypted_api_key` 与 `allowed_models` 白名单。除了 LLM 与媒体网关外，还支持普通开发者按 App 配置 **`e2b`**（别名 `e2b_sandbox`）代码沙箱 BYOK API Key；`POST /v1/credentials/probe` 使用 `X-API-Key` 请求 `https://api.e2b.dev/sandboxes`（可自定义 `api_base`）验证连通性，且 `executor._apply_primary_byok_fallback_if_needed` 显式排除 `e2b`/媒体等非 LLM Provider，防止误劫持对话模型路由。
- **外部对象存储可选依赖（`pyproject.toml`）**：`pip install "saas-agent-server[s3]"`（`boto3`）与 `pip install "saas-agent-server[gcs]"`（`google-cloud-storage`）。

## 主要运行路径

1. **Artifact 读写与并发版本安全**：
   - `save_artifact` 与 `list_artifact_keys` 校验 `app_name`/`user_id`/`session_id`（拒绝保留名 `"__user__"`）及 `filename`（拒绝空值、`\x00`、绝对路径、`..`、`/versions/`），并拒绝 `inline_data.data is None` 或空白 `file_uri`；在 PostgreSQL 事务内使用 `pg_advisory_xact_lock(hashtext(...))` 串行分配递增 `version` 并配合 `IntegrityError` 重试；任何异常（含非 `IntegrityError` 数据库失败）退出前均清理孤儿外部 blob，外部存储路径完整保留 `inline_data.display_name`。
   - `session_id=None` 时自动归入 `user:<filename>` 用户命名空间（`session_scope="__user__"`）。
   - `load_artifact` 自动识别 ADK rewind 墓碑（返回 `None`）并递归校验/解析同作用域内的 `artifact://` 引用。
2. **外部 Blob Store 工厂**：`create_blob_store` / `create_artifact_service` 对缺失配置（如未设 `artifact_filesystem_root` / `artifact_s3_bucket` / `artifact_gcs_bucket`）或未知 backend 立即 fail-loud 抛出 `DomainError`，绝不静默回退。
3. **主密钥环与无停机轮换**：
   - `SAAS_AGENT_MASTER_ENCRYPTION_KEY` 支持逗号分隔多密钥（主密钥在前、旧密钥在后）；`CredentialVault` 使用 `MultiFernet` 对新写入以主密钥加密、读取自动按序尝试旧密钥。
   - 运行 [`scripts/rotate_encryption_key.py`](../../scripts/rotate_encryption_key.py)（支持 `--dry-run`）可离线重加密 `app_credentials.encrypted_api_key`、`adk_tool_credentials.encrypted_credential`、`webhooks.encrypted_secret` 与 `platform_gateway_settings.encrypted_value`；完成后即可移除旧密钥。

## 重要约束与失败行为

- `FilesystemArtifactBlobStore` 通过 `resolve().is_relative_to(root)` 严防路径穿越。
- 生产环境对 `SAAS_AGENT_MASTER_ENCRYPTION_KEY` 密钥环中的每一把密钥都校验长度 `>= 32` 且不在 `KNOWN_INSECURE_SECRETS` 中。
- 跨 App 或非命名空间化 `user_id` 调用 `PostgresArtifactService` 立即抛出 `PermissionDeniedError`。

## 验证命令与测试覆盖

```powershell
.venv\Scripts\python.exe -m pytest -o "pythonpath=src" tests/phase3/test_adk_docs_audit_fixes.py tests/phase3/test_p1_production_hardening_audit.py tests/phase2/test_byok_metering_quotas_and_ws.py -v
```
