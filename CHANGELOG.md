# Changelog

All notable changes to Bahew Agent are documented in this file.

## [0.1.0] - 2026-12-29

Initial public release of **Bahew Agent** under scoped dual-tier licensing:

- **Part A** (Server, Admin UI, migrations, deployment tooling, docs): **Bahew Agent Source Available License 1.0**
- **Part B** (Official Client SDKs under `sdk/python/`, `sdk/typescript/`, `sdk/android/`, `sdk/swift/`): **Apache License, Version 2.0**

### Added

- **Core Agent BaaS Server (`src/saas_agent/`)** backed only by PostgreSQL 17 (`pgvector`) + Redis 7:
  - 7-entity multi-app architecture (`App`, `User`, `Agent`, `Conversation`, `ADK Session`, `Run`, `Event`) with PostgreSQL `FORCE ROW LEVEL SECURITY` and scoped ADK session bindings.
  - Google ADK (`google-adk`) runtime adapter, AG-UI 1.0 event streaming with capability-gated reasoning passthrough, A2UI 1.0/v0.9 dynamic UI cards, and A2A JSON-RPC 2.0 endpoints.
  - Decoupled background Run execution with monotonic `seq` persistence, Redis Streams replay, Cancel / Pause (HITL) / Resume, and lease-based orphan worker recovery.
  - Independent `PostgresMemoryService` with hybrid vector/lexical retrieval, SHA-256 deduplication, anti-poisoning checks, and cross-session Dream Review profiles.
  - Hybrid RAG knowledge bases with `pgvector` HNSW indexes, visibility ACLs, multimodal OCR hooks, file uploads, and HMAC-signed webhooks.
  - Managed sandbox environment (`BaseEnvironment` / E2B backend) with argv command safety classification, path isolation, TTL reaping, and Prometheus metrics.
  - WebSocket Live BIDI binary audio streaming, multi-gateway image/video generation LRO orchestration, app wallets, end-user credit ledgers, and Stripe webhook verification.
  - Alipay (RSA2) and WeChat Pay v3 (Native QR) payment clients, unified payment order/event settlement with webhook signature verification, and DB-managed payment gateway settings in `/admin/platform-gateways`.
  - Developer subscription plan gating (`plan_guard.py`), monthly App/Run/Sandbox quotas, plan price + bonus wallet credits, and managed E2B sandbox per-minute metering (with BYOK `$0` exemption).
  - Scheduled `AgentRoutine` Cron tasks and ambient event trigger endpoints.
  - Platform gateway dynamic configuration stored encrypted in PostgreSQL and managed via `/admin/platform-gateways`.
- **Refine Admin UI (`admin/`)** served directly at `/admin/`, covering dashboard, apps, agents, tools/MCP/skills, sandboxes, knowledge bases, runs, billing, media, platform users, and platform gateways.
- **Public landing page** (`src/saas_agent/static/landing/`) with bilingual ZH/EN i18n and accurate Source Available / Apache-2.0 SDK licensing copy.
- **Four official Apache-2.0 Client SDKs**: Python (`sdk/python/`), TypeScript (`sdk/typescript/`), Android Kotlin (`sdk/android/`), and Swift (`sdk/swift/`).
- **Production packaging & CI**: multi-stage non-root `Dockerfile`, separated `docker-compose.yml` / `docker-compose.dev.yml` (isolated container DB/Redis URLs), GitHub Actions CI (backend, all four SDKs, admin UI tests & build, Docker image build), Dependabot config, Issue/PR templates, and governance docs (`LICENSE`, `NOTICE`, `THIRD_PARTY_NOTICES.md`, `CONTRIBUTING.md`, `SECURITY.md`, `CODE_OF_CONDUCT.md`).
