# 贡献指南 / Contributing

感谢参与 Bahew Agent。提交改动前，请先确认相关 Issue，或用简短说明描述问题、目标和对外契约变化。

## 开发环境

- **后端**：Python 3.11+、FastAPI、SQLAlchemy 2.0 (asyncpg)、Google ADK、AG-UI 1.0、Alembic。
- **基础设施**：PostgreSQL 17（`pgvector` 扩展）与 Redis 7（本地与生产均强制禁用 SQLite）。
- **管理后台**：Node.js 20+、Refine、Ant Design、React 19、TypeScript、Vite（`admin/`）。
- **四端 SDK**：Python (`sdk/python/`)、TypeScript (`sdk/typescript/`)、Android Kotlin (`sdk/android/`)、Swift (`sdk/swift/`)。
- **本地全栈**：`docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build`。

> 切勿提交 `.env`、数据库 dump、日志、本地缓存、生成产物或任何真实 API Key / 生产密钥。新增配置项时仅在 `.env.example` 中提供无敏感信息的占位符与说明。

## 提交要求

- **保持聚焦**：沿用现有分层目录职责、命名和异常处理风格，不做无关重构。
- **显式失败**：写路径与不支持的配置值必须明确报错（fail-loud），不得静默吞掉异常或退回意外默认实现。
- **强隔离边界**：所有业务表查询与新增迁移必须遵守 PostgreSQL `FORCE ROW LEVEL SECURITY` 与 `app_id` 过滤规则；新增表迁移须调用 `build_rls_setup_sql()`。
- **安全边界**：涉及文件上传、外部 HTTP/MCP/Webhook 调用、沙箱执行或计费扣费时，必须明确大小、频率、SSRF、命令分类与行锁并发边界。
- **四端 SDK 同步**：修改服务端对外契约（HTTP / SSE / WebSocket / AG-UI / A2UI / Live 路径、参数、字段、默认值或错误码）时，须在同一 PR 中同步更新 `sdk/python/`、`sdk/typescript/`、`sdk/android/`、`sdk/swift/` 及其测试与 `INTEGRATION.md`。
- **Alembic 规范**：保持单一 head，且每个迁移的 `revision` 长度不得超过 32 个字符。

## 提交前验证

```bash
# 后端静态检查与核心测试（需连接测试库 PostgreSQL + Redis）
ruff check src tests
alembic heads
pytest -o "pythonpath=src" tests/phase3/test_p2_containers_ci_and_docs_consistency.py tests/phase3/test_admin_ui_mount.py -v

# TypeScript SDK
node --test sdk/typescript/tests/*.test.ts
npx --yes typescript@5 tsc --noEmit -p sdk/typescript/tsconfig.json

# Python SDK
pytest sdk/python/tests -v

# Android SDK (core)
cd sdk/android && ./gradlew :saas-agent-core:test :saas-agent-core:jar --no-daemon

# Swift SDK
cd sdk/swift && swift test

# 管理后台构建
cd admin && npm ci && npm run build
```

Pull Request 请附带：改动摘要、风险与影响范围、测试验证结果（涉及 UI 改动时附截图）。

## 贡献许可

- 向 **Part A**（服务端 `src/saas_agent/`、管理后台 `admin/`、迁移 `alembic/`、部署脚本与文档）提交的新增原创贡献，默认按 [`LICENSE` Part A（Bahew Agent Source Available License 1.0）](LICENSE) 贡献。你应确保有权授予相关权限，保留已有版权与许可证声明，并标明第三方材料来源。
  依 `LICENSE` Part A 第 8 条，有意提交的原创贡献同时向官方 `mylovehendy/bahew-agent` 仓库维护者授予复制、修改、分发及按 Part A 或单独商业条款再许可的非独占、永久、不可撤销、全球、免版税著作权许可。贡献者保留版权；这不是版权转让，也不扩大至第三方材料。若不接受此项授权，请先在 Issue / PR 中明确提出。
- 仅向 **Part B** 四端客户端 SDK（`sdk/python/`、`sdk/typescript/`、`sdk/android/`、`sdk/swift/`）提交的原创贡献，默认适用 **Apache License, Version 2.0**（含其第 5 条）。

常见授权场景与边界说明见 [docs/licensing.md](docs/licensing.md)。
