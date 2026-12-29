# Third-Party Notices

This file records the direct runtime dependencies and bundled third-party assets
used by Bahew Agent. Transitive dependency notices remain available in the
packages installed via `uv.lock`, `admin/package-lock.json`, and Gradle/SwiftPM.

Each third-party component below remains subject to its own license. Part A of
`LICENSE` (Bahew Agent Source Available License 1.0) does not replace or
restrict any third-party license.

## Python backend runtime dependencies

Declared in `pyproject.toml` and locked in `uv.lock`:

| License | Direct packages |
| --- | --- |
| Apache-2.0 | `a2a-sdk`, `a2ui-agent-sdk` ([a2ui-project/a2ui](https://github.com/a2ui-project/a2ui)), `a2ui-core` ([a2ui-project/a2ui](https://github.com/a2ui-project/a2ui)), `anthropic`, `asyncpg`, `google-adk`, `google-genai`, `openai`, `opentelemetry-api`, `opentelemetry-sdk`, `python-multipart` |
| Apache-2.0 (optional extras) | `boto3` (`[s3]`), `google-cloud-storage` (`[gcs]`), `opentelemetry-exporter-otlp-proto-http` (`[otel]`) |
| Apache-2.0 AND BSD-2-Clause | `prometheus-client` |
| Apache-2.0 OR BSD-3-Clause | `cryptography` |
| MIT | `ag-ui-a2ui-toolkit`, `ag-ui-adk`, `ag-ui-protocol`, `alembic`, `anyio`, `e2b`, `fastapi`, `litellm`, `mcp`, `pydantic`, `pydantic-settings`, `PyJWT`, `pyyaml`, `redis`, `sqlalchemy` |
| BSD-3-Clause | `httpx`, `pypdf`, `python-dotenv`, `sse-starlette`, `uvicorn`, `websockets` |

Note: `a2ui-agent-sdk` and `a2ui-core` do not populate license metadata inside
their wheel `METADATA`; their upstream repository
`https://github.com/a2ui-project/a2ui` is licensed under Apache-2.0.

## Admin UI runtime dependencies

Declared in `admin/package.json` and locked in `admin/package-lock.json`:

| License | Direct packages |
| --- | --- |
| MIT | `@ant-design/icons`, `@refinedev/antd`, `@refinedev/core`, `@refinedev/react-router`, `@tanstack/react-query`, `antd`, `dayjs`, `react`, `react-dom`, `react-router` |

## Client SDK runtime dependencies

The four official client SDKs (`sdk/python/`, `sdk/typescript/`, `sdk/android/`,
`sdk/swift/`) are licensed under Apache-2.0. Their direct runtime dependencies
are:

| SDK | License | Direct runtime dependencies |
| --- | --- | --- |
| `sdk/python/` | BSD-3-Clause | `httpx`, `websockets` |
| `sdk/typescript/` | — | None (zero runtime dependencies) |
| `sdk/android/` | Apache-2.0 | `kotlinx-coroutines-core`, `kotlinx-coroutines-android`, `kotlinx-serialization-json`, `okhttp`, `androidx.core:core-ktx`, `androidx.annotation:annotation` |
| `sdk/swift/` | — | None (zero external runtime dependencies) |

## Bundled runtime files

| Repository path | Origin and license |
| --- | --- |
| `skills/imagegen/` | Apache-2.0; original license text preserved in `skills/imagegen/LICENSE.txt` |

## Transitive dependency audit notes

Audited on 2026-12-28 across **167** Python environment distributions
(`uv.lock`) and **304** Admin UI packages (`admin/package-lock.json`):

- **No GPL, AGPL, or LGPL dependencies** were found in either the Python
  backend or the Admin UI dependency trees.
- **Weak file-level copyleft (Python transitive)**:
  - `certifi` (`MPL-2.0`)
  - `tqdm` (`MPL-2.0 AND MIT`)
- **Missing wheel license metadata verified upstream**:
  - `protobuf-py-ext` (`0.6.0`, upstream [`bufbuild/protobuf-py`](https://github.com/bufbuild/protobuf-py)): `Apache-2.0`.
- **Build-time dev-only package (Admin UI)**:
  - `caniuse-lite` (`CC-BY-4.0`, dev/build dependency only; not shipped as a
    runtime package).

## Trademarks

Provider, model, and platform names referenced in documentation or adapters
(including Google ADK, Gemini, OpenAI, Anthropic, DeepSeek, E2B, ElevenLabs,
DashScope, Stripe, PostgreSQL, Redis, Refine, and Ant Design) identify
compatible protocols or services only and remain the property of their
respective owners. No affiliation or endorsement is implied.
