# 安全策略 / Security Policy

## 支持范围

安全修复优先应用于 `main` 分支与最新发布版本。历史版本不保证单独回补。

## 报告漏洞

请**不要**通过公开 Issue 披露尚未修复的安全漏洞。请优先使用以下私有渠道之一：

1. GitHub 仓库私有漏洞报告：[Private vulnerability reporting](https://github.com/mylovehendy/bahew-agent/security/advisories/new)
2. 安全联系邮箱：`hami@bahew.com`

报告中请尽量包含：

- 受影响版本或 commit；
- 最小复现步骤或 PoC；
- 影响范围（如跨 App 隔离绕过、RLS、SSRF、沙箱逃逸、鉴权或计费绕过）；
- 可行的缓解建议（如有）。

请勿访问、下载或修改不属于你的数据，也不要对公开实例进行持续压测。维护者会尽快确认收到报告，并在验证影响后同步修复进度。请在修复发布前保留合理的披露窗口。

## 部署者安全责任

部署 Bahew Agent 至生产环境前，请务必确认：

- **启用生产强校验**：设置 `SAAS_AGENT_ENVIRONMENT=production`，并使用至少 32 字符的强随机密钥配置 `SAAS_AGENT_JWT_SECRET_KEY` 与 `SAAS_AGENT_MASTER_ENCRYPTION_KEY`（可用 `openssl rand -hex 32` 生成，切勿使用 `.env.example` 中的占位值）。
- **传输与跨域安全**：生产环境必须启用 HTTPS，并将 `SAAS_AGENT_CORS_ALLOW_ORIGINS` 配置为明确的前端 Origin 列表。
- **支付与计费防护**：涉及充值或付费套餐时，生产环境必须设置 `SAAS_AGENT_BILLING_REQUIRE_VERIFIED_PAYMENT=true` 并配置有效的支付 Webhook 签名密钥。
- **最小攻击面默认值**：保持以下高危开关默认关闭，除非有经过审计的隔离网络环境：
  - `SAAS_AGENT_ALLOW_PRIVATE_MCP_URLS=false`
  - `SAAS_AGENT_ALLOW_PRIVATE_WEBHOOK_URLS=false`
  - `SAAS_AGENT_ALLOW_LOCAL_ENVIRONMENT=false`
  - `SAAS_AGENT_ALLOW_SKILL_SCRIPT_EXECUTION=false`
- **监控端点保护**：配置 `SAAS_AGENT_METRICS_AUTH_TOKEN` 以保护 `GET /metrics` 指标端点。
- **数据库与凭证隔离**：PostgreSQL 与 Redis 不得直接暴露公网；妥善保管 `.env`、备份文件与平台超管账号凭证，切勿提交到 Git。
