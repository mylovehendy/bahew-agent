<p align="center">
  <strong>Bahew Agent</strong> — Production-Grade, Self-Hostable Agent BaaS
</p>

<p align="center">
  Built on <strong>Google ADK (<code>adk-python</code>)</strong>, <strong>AG-UI 1.0</strong>, and <strong>A2UI</strong>, backed only by <strong>PostgreSQL (<code>pgvector</code>) + Redis</strong>.<br>
  <strong>BYOK (OpenAI / DeepSeek / Gemini)</strong> for zero-friction testing, plus multi-app isolation, resilient run resumption, long-term memory, sandboxes, Live BIDI voice, credits billing, and four official client SDKs.
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-Source%20Available-525252?style=flat-square&amp;labelColor=303030" alt="Server license: Source Available; see LICENSE for terms"></a>
  <a href="sdk/python/LICENSE"><img src="https://img.shields.io/badge/Client%20SDKs-Apache--2.0-2E7D32?style=flat-square&amp;labelColor=303030" alt="Client SDKs license: Apache-2.0"></a>
  <a href="https://agent.bahew.com/"><img src="https://img.shields.io/badge/Live%20Demo-agent.bahew.com-0E7490?style=flat-square&amp;labelColor=303030" alt="Live Demo"></a>
  <a href="https://docs.bahew.com"><img src="https://img.shields.io/badge/Docs-docs.bahew.com-1F6FEB?style=flat-square&amp;labelColor=303030" alt="Documentation"></a>
  <a href="https://docs.bahew.com/llms.txt"><img src="https://img.shields.io/badge/AI-llms.txt-7C3AED?style=flat-square&amp;labelColor=303030" alt="llms.txt for AI coding agents"></a>
  <img src="https://img.shields.io/badge/BYOK-OpenAI%20%7C%20DeepSeek%20%7C%20Gemini-D97706?style=flat-square&amp;labelColor=303030" alt="BYOK: OpenAI, DeepSeek, Gemini">
  <img src="https://img.shields.io/badge/Stack-PostgreSQL%20%2B%20Redis-525252?style=flat-square&amp;labelColor=303030" alt="PostgreSQL and Redis">
  <img src="https://img.shields.io/badge/Protocol-AG--UI%201.0%20%7C%20A2UI%20%7C%20A2A-525252?style=flat-square&amp;labelColor=303030" alt="AG-UI, A2UI, and A2A">
</p>

<p align="center">
  <a href="README.md">简体中文</a> ·
  <a href="https://agent.bahew.com/">Live Demo</a> ·
  <a href="#architecture--business-boundary">Business Boundary</a> ·
  <a href="#build-with-ai-coding-agents-llmstxt">AI Setup</a> ·
  <a href="#core-capabilities">Capabilities</a> ·
  <a href="#architecture--console-preview">Preview</a> ·
  <a href="#official-client-sdks-apache-20">Client SDKs</a> ·
  <a href="#quickstart-5-minutes">Quickstart</a> ·
  <a href="https://docs.bahew.com">Docs</a> ·
  <a href="CHANGELOG.md">Changelog</a> ·
  <a href="docs/licensing.md">Licensing</a>
</p>

> **Licensing at a glance**: Server & Admin UI are **Source Available** (free for personal use and internal organization self-hosting; written authorization required for external services, white-labeling, or paid deployment). All four official client SDKs are **Apache-2.0**, freely usable in commercial and closed-source apps. See [docs/licensing.md](docs/licensing.md).

---

## Architecture & Business Boundary

**Bahew Agent** is a dedicated AI Agent runtime and orchestration backend — **not** a replacement for your product's own application backend. Web, Android, iOS, and desktop apps keep their own backend for user accounts and core business APIs, while delegating Agent execution, streaming, memory, tools, and media generation to Bahew Agent.

| Domain | Owner | How they collaborate |
| --- | --- | --- |
| End-user registration, login, OTP, OAuth, WeChat/Apple Sign-In, profile management | **Your Business Backend** | After login, exchange your stable `external_sub` for a short-lived runtime JWT via `POST /v1/apps/users/exchange-token` (or enable external OIDC verification). |
| Core product APIs (orders, diaries, courses, feeds, permissions, CMS, etc.) | **Your Business Backend** | Expose endpoints that Agents need to read/write as OpenAPI Tools or MCP Servers. |
| Checkout & payments (Stripe, Apple/Google IAP, WeChat Pay, Alipay) | **Your Business Backend** | After verifying payment, grant end-user media credits via `POST /v1/apps/users/{user_id}/credits/grant` with `Idempotency-Key`. |
| Agent orchestration, `Conversation`, `ADK Session`, decoupled `Run`, AG-UI 1.0 SSE/WS streaming, HITL pause/resume | **Bahew Agent** | Clients connect with a short-lived end-user JWT (`Bearer <user_jwt>`) directly or through your proxy. |
| Long-term memory, Knowledge Bases / RAG, chat files & artifacts, Sandboxes, Cron Routines | **Bahew Agent** | Isolated by `(app_id, user_id)` and enforced by PostgreSQL `FORCE ROW LEVEL SECURITY`. |
| Live BIDI real-time voice, A2UI dynamic cards, multimodal image/video generation | **Bahew Agent** | Exposed over `/v1/ws/conversations/{id}/live`, AG-UI events, and `/v1/media/*`. |

> **Important:** `/v1/platform/auth/register` and `/v1/platform/auth/login` are strictly for platform developers managing Apps in the admin console (`/admin/`) — **never** for your product's end users. Never embed `sk-app-*` App API keys in client bundles. See [Architecture & business boundary](https://docs.bahew.com/concepts/architecture-boundary).

---

## Build with AI Coding Agents (`llms.txt`)

Paste the prompt below into Claude Code, Cursor, Codex, Windsurf, or Antigravity so it reads [`https://docs.bahew.com/llms.txt`](https://docs.bahew.com/llms.txt) and handles everything from account/App pre-flight and Agent orchestration to full SDK integration (never commit real secrets or passwords to Git or client bundles):

```text
Read https://docs.bahew.com/llms.txt first, then follow the relevant guides—especially Architecture & business boundary, Agents & orchestration, Authentication, SDK overview & integration flow, Runs & streaming, and the SDK guide matching this repository's stack—to integrate Bahew Agent (https://agent.bahew.com) end to end.

Phase 0 — Environment & credential pre-flight (run BEFORE any authenticated API calls):
0. First inspect the repo's backend .env and process env vars for BAHEW_APP_API_KEY (and optional BAHEW_BASE_URL, default https://agent.bahew.com), and make sure .env is in .gitignore. Do NOT call authenticated endpoints like /v1/models or /v1/agents/catalog before confirming a key exists (avoid blind 401 probes).
   - If BAHEW_APP_API_KEY is present: verify it with GET https://agent.bahew.com/v1/apps/me and proceed directly to Phase 1.
   - If .env or BAHEW_APP_API_KEY is missing: call public GET https://agent.bahew.com/v1/platform/auth/config to check `turnstile_enabled`, then pause and offer me two clear options:
     * Option A (Recommended — Console): Direct me to https://agent.bahew.com/admin/ to register/sign in as a developer, create an App, put the one-time sk-app-* App API key into the backend .env as BAHEW_APP_API_KEY, and reply to continue.
     * Option B (Auto-bootstrap via API): Ask for my developer email + password (plus display name if registering and turnstile_enabled == false), call POST /v1/platform/auth/{login|register} -> POST /v1/apps (or POST /v1/apps/api-keys for an existing App), save BAHEW_APP_API_KEY into the gitignored backend .env (remind me to clear temporary password vars), and continue automatically (if turnstile_enabled == true and unregistered, ask me to finish human verification in the browser at https://agent.bahew.com/admin/ first).

Phase 1 — Agent design, prompts, tools, capabilities, orchestration & blueprint apply:
1. Inspect this repository's business domain, user flows, and existing backend endpoints/data models.
2. Using BAHEW_APP_API_KEY from the backend .env (never print real sk-app-* keys in chat or client code), call:
   - GET https://agent.bahew.com/v1/models
   - GET https://agent.bahew.com/v1/agents/catalog
   - GET https://agent.bahew.com/v1/agents/presets
   - GET https://agent.bahew.com/v1/tools/skills/builtin
   - GET https://agent.bahew.com/v1/apps/me/blueprint
3. Design the right Agent architecture (how many Agents, slugs, system_instruction prompts, models, orchestration pattern, builtin + registered OpenAPI/MCP/Skill tools via config.registered_tool_slugs, KBs & seed docs, memory, A2UI/Live, compaction, plugins, callbacks, HITL, and routines). Never add transfer_to_agent to enabled_tools when config.sub_agents is non-empty.
4. Write a version-controlled bahew.blueprint.json plus an idempotent sync script calling POST https://agent.bahew.com/v1/apps/me/blueprint/apply: run `dry_run: true` first, then `dry_run: false` with `publish_agents: true`, and persist the returned `agent_ids_by_slug`.

Phase 2 — Token exchange, official SDK setup & client streaming integration:
5. Respect the business boundary: keep existing user registration/login, core business APIs, and payments in this project's own backend. Never call /v1/platform/auth/* for end users, and never expose sk-app-* keys or X-Platform-Admin-Key in client bundles.
6. Add a backend token-exchange endpoint that calls POST https://agent.bahew.com/v1/apps/users/exchange-token using BAHEW_APP_API_KEY and the authenticated user's stable external_sub, returning access_token, refresh_token, and expires_in.
7. Install the official self-hosted SDK from https://agent.bahew.com/downloads/sdk/ matching this project (never guess public npm/PyPI/Maven packages).
8. Build the full Agent chat and streaming flow (adding Agent routing/switching UI if multiple user-facing Agents were created):
   - List, create, and load Conversations (keep conversation_id stable across ADK Session rotations).
   - Send messages with idempotent Run creation (Idempotency-Key).
   - Consume AG-UI 1.0 SSE/WebSocket events through AguiEventReducer (text deltas, thinking steps, tool calls, and status transitions).
   - Enable automatic single-flight refresh-token rotation, after_seq reconnection, and checkpoint recovery on reload/process restart.
   - Support Run cancel and HITL approval pause/resume.
   - Handle HTTP 402 errors clearly: distinguish USER_CREDITS_INSUFFICIENT (prompt the end user to earn/buy credits) from DEVELOPER_WALLET_EXHAUSTED, APP_WALLET_EXHAUSTED, APP_BUDGET_EXCEEDED, TRIAL_MODEL_RESTRICTED, and TRIAL_MEDIA_RESTRICTED (service-side errors—do not prompt end users to pay).
9. Add safe placeholders to .env.example (BAHEW_BASE_URL=https://agent.bahew.com, BAHEW_APP_API_KEY=, BAHEW_AGENT_ID=) without hardcoding secrets.
10. Add unit/integration tests covering token exchange, streaming event reduction, 402 error handling, and blueprint validation, run tests/type checks, and summarize the provisioned Agent topology, changed files, and remaining manual setup steps.
```

Platform-specific prompts (Web/TypeScript, Android, iOS/Swift, Python backend) and incremental add-on prompts live in [Build with AI coding agents](https://docs.bahew.com/build-with-ai) · Full single-file dump: [`llms-full.txt`](https://docs.bahew.com/llms-full.txt).

---

## Core Capabilities

### Bring Your Own Key (BYOK): Zero-Friction Testing

Already have an **OpenAI, DeepSeek, Gemini, Anthropic**, or **OpenAI-compatible relay** API key? Plug it in and test the entire Agent stack with zero top-up or billing setup:

- **$0 platform wallet deduction**: Runs, Live sessions, and private media gateway calls executing with your App's BYOK credentials skip wallet balance enforcement, trial model/media restrictions, and per-App monthly budget caps (only RPM/TPM/concurrency limits still apply).
- **Encrypted, isolated & probe-ready**: Configure keys per App in `/admin/credentials` (or `POST /v1/credentials`) and private media gateways in `/admin/app-media`. Stored encrypted at rest with **Fernet (AES + HMAC)**, with custom `api_base`, `allowed_models`, `FallbackModel` chains, and one-click `/probe` connectivity checks.
- **Try it right away**: Sign in at [`https://agent.bahew.com/admin/`](https://agent.bahew.com/admin/), add your own key in `/admin/credentials`, and run end-to-end tests immediately.

---

1. **Strict 7-Entity Architecture & PostgreSQL `FORCE RLS`**:
   - Separates `App` → `User` → `Agent` → `Conversation` → `ADK Session` → `Run` → `Event`, keeping `conversation_id` stable across `ADK Session` rotation (`POST /v1/conversations/{id}/rotate-session`).
   - Enforces isolation via `adk_session_bindings`, composite namespaces (`app_{app_id.hex}_a_{agent_id.hex}` / `app_{app_id.hex}_u_{user_id.hex}`), `GuardedSessionServiceProxy`, and PostgreSQL `FORCE ROW LEVEL SECURITY`.
   - PostgreSQL (`pgvector/pgvector:pg17`) + Redis are mandatory in both development and production (SQLite is prohibited).
2. **Official AG-UI 1.0, A2UI & A2A Protocols**:
   - Emits canonical `ag_ui.core` events; collapses hidden reasoning into `thinking` steps by default and passes through `REASONING_*` when `capabilities.reasoning.supported=True`.
   - Supports dynamic A2UI cards with schema validation, staging, and deduplication, plus A2A Agent Cards and JSON-RPC 2.0 server endpoints.
3. **Resilient Runs, HITL & Crash Recovery**:
   - Runs are decoupled from SSE/WebSocket connections with monotonic sequence IDs (`seq`: 1..N) persisted in PostgreSQL and fanned out via Redis Streams.
   - Supports instant Cancel (`/cancel`), HITL Pause/Resume from ADK checkpoints (`/resume`), and lease-based orphan worker recovery (`WorkerRecoveryManager`).
4. **Long-Term Memory, Hybrid RAG, Tools, Sandboxes & Automation**:
   - Independent `PostgresMemoryService` implementing ADK `BaseMemoryService` with hybrid vector/lexical retrieval, SHA-256 deduplication, anti-poisoning checks, and cross-session Dream Review profiles.
   - Supports built-in tools, remote MCP servers, Skills, and OpenAPI tools (with SSRF guards), managed sandboxes (default E2B, pluggable), and Cron `Routine` / Ambient triggers.
5. **Live BIDI Voice, Multimodal Media & Commercial Billing**:
   - WebSocket Live BIDI binary PCM voice streaming and multi-gateway image/video generation LRO orchestration.
   - Shared developer credit wallets, trial policies, BYOK exemptions, per-App monthly budgets, end-user credit ledgers, and Stripe webhook verification.
6. **Refine Admin UI & Zero-SSH Gateway Configuration**:
   - Built-in management console served at `/admin/`, including apps, agents, tools, credentials, knowledge bases, sandboxes, runs replay, billing, media policies, and hot-reloadable `/admin/platform-gateways`.

---

## Architecture & Console Preview

```mermaid
flowchart LR
  C["Web / Android / iOS / Python Clients<br/>(Apache-2.0 SDKs)"] -->|"Login / Business APIs / Pay"| B["Your Business Backend<br/>(Holds sk-app-*)"]
  C -->|"Bearer &lt;user_jwt&gt;<br/>REST · SSE · WS · Live"| G["Bahew Agent Gateway<br/>FastAPI · AG-UI · A2UI · A2A"]
  B <-->|"exchange-token / credits /<br/>OpenAPI · MCP · Webhooks"| G
  G --> R["Google ADK Runtime<br/>Worker · Memory · RAG · Media"]
  R --> S["Managed Sandbox<br/>(E2B / Pluggable)"]
  R --> PG[("PostgreSQL 17<br/>pgvector + FORCE RLS")]
  G --> RD[("Redis 7<br/>Streams · Locks · Quotas")]
  R --> RD
```

Live Demo: [`https://agent.bahew.com/`](https://agent.bahew.com/)

| Platform Dashboard (`/admin/`) | Agent Builder (`/admin/agents`) |
| --- | --- |
| ![Platform Dashboard](src/saas_agent/static/landing/assets/admin-dashboard.webp) | ![Agent Builder](src/saas_agent/static/landing/assets/admin-agents.webp) |

| Runs Monitor & AG-UI Replay (`/admin/runs`) | Platform Gateways (`/admin/platform-gateways`) |
| --- | --- |
| ![Runs Monitor](src/saas_agent/static/landing/assets/admin-runs.webp) | ![Platform Gateways](src/saas_agent/static/landing/assets/admin-gateways.webp) |

| Billing & Credits (`/admin/billing`) |
| --- |
| ![Billing and Credits](src/saas_agent/static/landing/assets/admin-billing.webp) |

---

## Official Client SDKs (Apache-2.0)

All four official client SDKs are licensed separately under **Apache License, Version 2.0** and self-hosted at `https://agent.bahew.com/downloads/sdk/` with stable, versionless `latest` entry points (no public npm, PyPI, or Maven Central dependency). Current versions and SHA-256 checksums are published in [manifest.json](https://agent.bahew.com/downloads/sdk/manifest.json).

| Platform | Directory | Install / Download (always latest) | Guide | License |
| --- | --- | --- | --- | --- |
| Python 3.11+ | [`sdk/python/`](sdk/python/) | PEP 503 index `https://agent.bahew.com/downloads/sdk/python/simple/` or [tar.gz](https://agent.bahew.com/downloads/sdk/python/saas-agent-python-sdk-latest.tar.gz) | [INTEGRATION.md](sdk/python/INTEGRATION.md) | [Apache-2.0](sdk/python/LICENSE) |
| TypeScript / Web / Node 20+ | [`sdk/typescript/`](sdk/typescript/) | `npm install https://agent.bahew.com/downloads/sdk/typescript/saas-agent-sdk-latest.tgz` | [INTEGRATION.md](sdk/typescript/INTEGRATION.md) | [Apache-2.0](sdk/typescript/LICENSE) |
| Android (Kotlin) | [`sdk/android/`](sdk/android/) | Maven repo `https://agent.bahew.com/downloads/sdk/android/maven` (`latest.release`) or [offline ZIP](https://agent.bahew.com/downloads/sdk/android/saas-agent-android-sdk-latest.zip) | [INTEGRATION.md](sdk/android/INTEGRATION.md) | [Apache-2.0](sdk/android/LICENSE) |
| Swift (iOS 15+ / macOS 12+) | [`sdk/swift/`](sdk/swift/) | [Swift Package ZIP](https://agent.bahew.com/downloads/sdk/swift/saas-agent-swift-sdk-latest.zip) | [INTEGRATION.md](sdk/swift/INTEGRATION.md) | [Apache-2.0](sdk/swift/LICENSE) |

See [SDK overview & integration flow](https://docs.bahew.com/guides/sdks) for end-to-end client setup.

---

## Quickstart (5 Minutes)

```bash
# 1. Copy the environment template
cp .env.example .env

# 2. Generate two >=32-character secrets
openssl rand -hex 32
openssl rand -hex 32

# 3. Edit .env and set these required values (production requires >=32-char secrets and >=12-char superadmin password):
#    SAAS_AGENT_JWT_SECRET_KEY=<random-secret-1>
#    SAAS_AGENT_MASTER_ENCRYPTION_KEY=<random-secret-2>
#    SAAS_AGENT_PLATFORM_SUPERADMIN_EMAIL=admin@example.com
#    SAAS_AGENT_PLATFORM_SUPERADMIN_PASSWORD=<strong-password-12+-chars>

# 4. Start PostgreSQL (pgvector), Redis, migrations, and Bahew Agent Server
docker compose up -d --build

# 5. Verify readiness
curl http://127.0.0.1:8080/readyz
```

> Note: `docker-compose.yml` automatically connects containers to the bundled `postgres:5432` and `redis:6379` services, so you do not need to change the host-side `127.0.0.1:5435` / `6382` URLs in `.env.example`. Override with `DOCKER_DATABASE_URL` / `DOCKER_REDIS_URL` if using external instances.

Once running:
- Landing page: `http://127.0.0.1:8080/`
- Admin UI: `http://127.0.0.1:8080/admin/` (sign in with the superadmin email/password configured above)
- BYOK model keys: `http://127.0.0.1:8080/admin/credentials` (plug in your own OpenAI / DeepSeek / Gemini key for $0 zero-friction testing)
- Platform gateway settings (LLM / Embedding / Media / Speech / E2B): `http://127.0.0.1:8080/admin/platform-gateways`

Optional demo tenant bootstrapping:

```bash
python scripts/provision_demo.py --dry-run
python scripts/provision_demo.py --base-url http://127.0.0.1:8080 --admin-key <platform-admin-key>
```

---

## Development, Testing & Deployment

```bash
# Backend tests (requires PostgreSQL + Redis)
python -m pytest tests/mvp tests/phase2 tests/phase3 -v

# Start FastAPI directly (with PYTHONPATH=src)
uvicorn saas_agent.main:app --host 0.0.0.0 --port 8080

# Local dev stack with hot reload
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build

# Admin UI development / production build (served at /admin/)
cd admin && npm install && npm run build

# Incremental SSH deployment (does not overwrite remote .env)
python scripts/deploy.py --host <your-ssh-host> --remote-dir <remote-path> --dry-run

# Build, verify, and publish all four SDKs to the self-hosted download directory
python scripts/publish_sdks.py --dry-run
```

---

## Repository Map & Documentation

| Path | Responsibility |
| --- | --- |
| `src/saas_agent/api_gateway/` | FastAPI routers, authentication (Platform JWT / End-User JWT / App API Key / OIDC), rate limiting, landing & admin static mounts |
| `src/saas_agent/agent_runtime/` | Google ADK runtime adapter (`runner/`), A2UI, A2A server, delegation, graph workflows, MCP/Skills/OpenAPI tools, model router |
| `src/saas_agent/event_engine/` | `AGUIEventSanitizer`, PostgreSQL/Redis `EventEngine`, HMAC-signed Webhooks |
| `src/saas_agent/memory_engine/` | `PostgresMemoryService`, Dream Review profiles, content safety, Knowledge Base RAG |
| `src/saas_agent/media_engine/` | Image/video gateway routing, pricing rules, end-user credit wallets, A2UI media cards |
| `src/saas_agent/billing/` | Shared developer / standalone App wallet resolution, trial policies, registration guards |
| `src/saas_agent/sandbox/` | Pluggable `BaseEnvironment` sandboxes (E2B / Local), command safety policies, metrics |
| `src/saas_agent/worker/` | Decoupled Run executor, Cron `RoutineScheduler`, lease-based crash recovery |
| `src/saas_agent/infra/` & `domain/` | Async SQLAlchemy + RLS context, Redis Streams, Fernet crypto, ORM models & repositories |
| `admin/` | Built-in Refine + Ant Design + TypeScript admin console |
| `sdk/{python,typescript,android,swift}/` | Official Apache-2.0 client SDKs and integration guides |
| `alembic/` & `scripts/` | Database migrations, SSH deploy, SDK publisher, demo tenant provisioning |

Documentation: [docs.bahew.com](https://docs.bahew.com) · [Subsystem References](docs/subsystems/README.md) · [Product Overview](docs/product-overview-and-comparison.md) · [Code Standards](docs/code-standards.md) · [Licensing](docs/licensing.md) · [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md)

---

## Licensing & Commercial Authorization

Bahew Agent uses scoped dual-tier licensing (see [LICENSE](LICENSE), [docs/licensing.md](docs/licensing.md), [NOTICE](NOTICE), and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)):

- **Part A — Server, Admin UI, migrations, deployment tooling, and docs**: **Bahew Agent Source Available License 1.0**.
  - **Permitted**: personal use, study, research, self-hosting and private modification for **Your Organization's internal work**, and non-commercial community redistribution with notices preserved.
  - **Requires separate written authorization**: commercial resale/white-labeling/bundling, paid installation/deployment/customization/delivery/operation for third parties, and providing any **External Service** (paid or free, single-tenant or multi-tenant, for-profit or nonprofit).
- **Part B — Official Client SDKs** (`sdk/python/`, `sdk/typescript/`, `sdk/android/`, `sdk/swift/`): **Apache License, Version 2.0**.

For commercial authorization or security vulnerability reporting, contact **[hami@bahew.com](mailto:hami@bahew.com)**.
