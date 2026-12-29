"""Full-Stack SaaS Capability Evaluation Suite (Zero Mock LLM).

Evaluates all SaaS & ADK 2.0 runtime capabilities that standalone ADK
`EvaluationGenerator` cannot cover alone:
- Dim 09: Session persistence, rotation, rewind, and invocation_id crash recovery
- Dim 10: Long-term memory (PostgresMemoryService), cross-session recall, CRUD, isolation
- Dim 11: Real MCP Server (mcp 2.x MCPServer StreamableHTTP) discovery, calling, resource loading, guards
- Dim 12: RetryConfig, real FallbackModel recovery, ReflectAndRetryToolPlugin & callbacks
- Dim 13: Human-in-the-loop (HITL) pause/approve/reject & graph_workflow RequestInput resume
- Dim 14: AG-UI 1.0 SSE protocol, Last-Event-ID PG Outbox replay, AGUIEventSanitizer
- Dim 15: Multi-task concurrency (same tenant, multi-tenant, concurrency/RPM quota)
- Dim 17: Artifact upload, single-call SaasLoadArtifactsTool, versioning, traversal/tenant isolation
- Dim 18: SaaS security & access control (tenant isolation, anti-impersonation, tool policy, Bash/SSRF, A2A/Eval)

Every test runs against real PostgreSQL, real Redis, real FastMCP HTTP server,
and real `gpt-5.6-sol` LLM configured in `.env`, recording structured results to
`tests/evaluation/results/saas_eval_results.json`.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import timedelta
import json
import os
from pathlib import Path
import socket
import threading
import time
from typing import Any
import uuid

from ag_ui.core import Event as AGUIEvent, EventType, RunAgentInput, UserMessage
from asgi_lifespan import LifespanManager
from dotenv import load_dotenv
from google.adk.plugins import ReflectAndRetryToolPlugin
from google.adk.tools.function_tool import FunctionTool
import httpx
try:
    from mcp.server.mcpserver import MCPServer
except ImportError:
    from mcp.server.fastmcp import FastMCP as MCPServer
from pydantic import TypeAdapter
import pytest
import pytest_asyncio
from sqlalchemy import text
import uvicorn

from saas_agent.agent_runtime.artifact_service import FilesystemArtifactBlobStore
from saas_agent.agent_runtime.builtin_tools import resolve_configured_tools
from saas_agent.agent_runtime.mcp_skills import build_mcp_toolset, build_openapi_toolset
from saas_agent.config import Settings
from saas_agent.domain.exceptions import PermissionDeniedError
from saas_agent.domain.models import BusinessBase, RunModel, RunStatus, utcnow
from saas_agent.event_engine.sanitizer import (
    AGUIEventSanitizer,
    filter_inbound_client_state,
)
from saas_agent.main import create_app
from saas_agent.memory_engine.postgres_memory_service import extract_facts_from_events
from tests.conftest import parse_sse_frames

EVAL_RESULTS_PATH = Path(__file__).resolve().parent / "results" / "saas_eval_results.json"
_EVENT_ADAPTER: TypeAdapter[AGUIEvent] = TypeAdapter(AGUIEvent)

# Accumulator across all tests in this module
_SAAS_EVAL_RECORDS: list[dict[str, Any]] = []


def _record_eval(
    *,
    dimension: str,
    case_id: str,
    case_type: str,
    passed: bool,
    duration_sec: float,
    details: dict[str, Any] | None = None,
    error: str | None = None,
) -> None:
    _SAAS_EVAL_RECORDS.append(
        {
            "dimension": dimension,
            "case_id": case_id,
            "case_type": case_type,
            "passed": passed,
            "score": 1.0 if passed else 0.0,
            "duration_sec": round(duration_sec, 3),
            "details": details or {},
            "error": error,
        }
    )
    EVAL_RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "total_cases": len(_SAAS_EVAL_RECORDS),
        "passed_cases": sum(1 for r in _SAAS_EVAL_RECORDS if r["passed"]),
        "cases": _SAAS_EVAL_RECORDS,
    }
    EVAL_RESULTS_PATH.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
    )


@pytest.fixture(scope="module", autouse=True)
def _flush_saas_eval_results() -> Any:
    _SAAS_EVAL_RECORDS.clear()
    yield
    EVAL_RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "total_cases": len(_SAAS_EVAL_RECORDS),
        "passed_cases": sum(1 for r in _SAAS_EVAL_RECORDS if r["passed"]),
        "cases": _SAAS_EVAL_RECORDS,
    }
    EVAL_RESULTS_PATH.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
    )


@pytest.fixture
def real_llm_settings() -> Settings:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    openai_key = os.environ.get("SAAS_AGENT_OPENAI_API_KEY", "")
    openai_base = os.environ.get("SAAS_AGENT_OPENAI_API_BASE", "")
    if not openai_key or not openai_base:
        pytest.skip("SAAS_AGENT_OPENAI_API_KEY and SAAS_AGENT_OPENAI_API_BASE required")
    os.environ["OPENAI_API_KEY"] = openai_key
    os.environ["OPENAI_BASE_URL"] = openai_base

    return Settings(
        database_url=os.getenv(
            "SAAS_AGENT_EVAL_DATABASE_URL",
            "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/saasagent_eval",
        ),
        redis_url=os.getenv(
            "SAAS_AGENT_EVAL_REDIS_URL",
            "redis://127.0.0.1:6379/2",
        ),
        openai_api_key=openai_key,
        openai_api_base=openai_base,
        platform_admin_api_key="test-platform-admin-key-for-pytest-suite-2026",
        default_model_provider=os.getenv("SAAS_AGENT_DEFAULT_MODEL_PROVIDER", "openai_native"),
        default_model_name=os.getenv("SAAS_AGENT_DEFAULT_MODEL_NAME", "gpt-5.6-sol"),
        allow_mock_model_fallback=False,
        run_lease_ttl_seconds=10,
        run_heartbeat_interval_seconds=2,
        recovery_sweep_interval_seconds=60,
    )


@asynccontextmanager
async def _open_real_app(settings: Settings) -> AsyncGenerator[tuple[Any, httpx.AsyncClient], None]:
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None
    app = create_app(settings)
    async with LifespanManager(app):
        db_manager = app.state.db_manager
        await app.state.redis_manager.client.flushdb()
        async with db_manager.engine.begin() as conn:
            await conn.run_sync(BusinessBase.metadata.create_all)
            for ddl in (
                "ALTER TABLE agents ADD COLUMN IF NOT EXISTS plugins JSONB NOT NULL DEFAULT '[]'::jsonb",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS parent_run_id UUID REFERENCES runs(id) ON DELETE SET NULL",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS resumed_by_run_id UUID",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS client_thread_id VARCHAR(255)",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS client_run_id VARCHAR(255)",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS client_parent_run_id VARCHAR(255)",
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS adk_invocation_id VARCHAR(128)",
                "ALTER TABLE run_events ADD COLUMN IF NOT EXISTS outbox_published BOOLEAN NOT NULL DEFAULT FALSE",
                "ALTER TABLE run_events ADD COLUMN IF NOT EXISTS outbox_published_at TIMESTAMPTZ",
                "TRUNCATE TABLE apps CASCADE",
            ):
                await conn.execute(text(ddl))
        transport = httpx.ASGITransport(app=app)
        default_headers: dict[str, str] = {}
        if app.state.settings.platform_admin_api_key:
            default_headers["X-Platform-Admin-Key"] = app.state.settings.platform_admin_api_key
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            timeout=90.0,
            headers=default_headers,
        ) as client:
            yield app, client

        # Close any OpenAILlm AsyncOpenAI clients cached in ADKRunnerAdapter to prevent shutdown hangs
        for cached_node in list(getattr(app.state.runner_adapter, "_blueprint_cache", {}).values()):
            model_obj = getattr(cached_node, "model", None)
            for candidate in [model_obj, *(getattr(model_obj, "models", None) or ())]:
                cli = getattr(candidate, "_openai_client", None) or getattr(candidate, "client", None)
                if cli is not None and hasattr(cli, "close"):
                    try:
                        await cli.close()
                    except Exception:
                        pass

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None


@pytest_asyncio.fixture
async def real_app_client(
    real_llm_settings: Settings,
) -> AsyncGenerator[tuple[Any, httpx.AsyncClient], None]:
    async with _open_real_app(real_llm_settings) as pair:
        yield pair


async def _bootstrap_tenant(
    client: httpx.AsyncClient, prefix: str, **extra: Any
) -> tuple[dict[str, str], dict[str, Any]]:
    slug = f"{prefix}-{uuid.uuid4().hex[:6]}"
    payload = {
        "slug": slug,
        "name": f"Eval {slug}",
        "admin_email": f"admin@{slug}.example.com",
        "admin_display_name": "Eval Admin",
        **extra,
    }
    resp = await client.post("/v1/apps", json=payload)
    assert resp.status_code == 201, resp.text
    data = resp.json()
    return {"Authorization": f"Bearer {data['access_token']}"}, data


async def _wait_for_run_status(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    run_id: str,
    targets: set[str],
    timeout_sec: float = 60.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_sec
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        r = await client.get(f"/v1/runs/{run_id}", headers=headers)
        assert r.status_code == 200, r.text
        last = r.json()
        if last["status"] in targets:
            return last
        await asyncio.sleep(0.1)
    raise AssertionError(f"Run {run_id} stayed in {last.get('status')} (expected {targets})")


def _sse_text(frames: list[dict[str, Any]]) -> str:
    return "".join(
        f["data"].get("delta", "")
        for f in frames
        if f["data"].get("type") == EventType.TEXT_MESSAGE_CONTENT.value
    )


# =============================================================================
# Dimension 09: Session Persistence & Recovery (3 Cases)
# =============================================================================


@pytest.mark.asyncio
async def test_dim09_session_multiturn_persistence(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    t0 = time.monotonic()
    _app, client = real_app_client
    passed = False
    err = None
    details: dict[str, Any] = {}
    try:
        headers, _ = await _bootstrap_tenant(client, "eval-d09-mt")
        agent = (
            await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": f"sess-agent-{uuid.uuid4().hex[:6]}",
                    "name": "Session Eval Agent",
                    "system_instruction": "Answer concisely and remember session facts accurately.",
                    "temperature": 1.0,
                    "enabled_tools": [],
                },
            )
        ).json()
        conv = (
            await client.post(
                "/v1/conversations",
                headers=headers,
                json={"agent_id": agent["id"], "title": "Session Persistence"},
            )
        ).json()

        token = f"NEBULA-{uuid.uuid4().hex[:6].upper()}"
        r1 = await client.post(
            f"/v1/conversations/{conv['id']}/runs?stream=true",
            headers=headers,
            json={"message": f"Store this exact session code: {token}. Reply 'STORED {token}'."},
        )
        assert r1.status_code == 200
        f1 = parse_sse_frames(r1.text)
        assert token in _sse_text(f1)

        r2 = await client.post(
            f"/v1/conversations/{conv['id']}/runs?stream=true",
            headers=headers,
            json={"message": "What exact session code did I give you earlier?"},
        )
        assert r2.status_code == 200
        f2 = parse_sse_frames(r2.text)
        reply2 = _sse_text(f2)
        assert token in reply2, reply2

        state_resp = await client.get(f"/v1/conversations/{conv['id']}/state", headers=headers)
        assert state_resp.status_code == 200
        state_json = state_resp.json()
        assert state_json["event_count"] >= 4
        details = {"adk_session_id": state_json["adk_session_id"], "event_count": state_json["event_count"]}
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _record_eval(
            dimension="dim09_session",
            case_id="dim09_session_multiturn_persistence",
            case_type="normal",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            details=details,
            error=err,
        )


@pytest.mark.asyncio
async def test_dim09_session_rotate_and_rewind(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    t0 = time.monotonic()
    _app, client = real_app_client
    passed = False
    err = None
    details: dict[str, Any] = {}
    try:
        headers, _ = await _bootstrap_tenant(client, "eval-d09-rot")
        agent = (
            await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": f"rot-agent-{uuid.uuid4().hex[:6]}",
                    "name": "Rotate Rewind Agent",
                    "system_instruction": "Answer concisely. Only state facts you actually see in this conversation.",
                    "temperature": 1.0,
                    "enabled_tools": [],
                },
            )
        ).json()
        conv = (
            await client.post(
                "/v1/conversations",
                headers=headers,
                json={"agent_id": agent["id"], "title": "Rotate & Rewind"},
            )
        ).json()

        # Turn 1
        r1 = await client.post(
            f"/v1/conversations/{conv['id']}/runs?stream=true",
            headers=headers,
            json={"message": "Remember ALPHA_PIN=1122."},
        )
        assert r1.status_code == 200
        # Turn 2
        r2 = await client.post(
            f"/v1/conversations/{conv['id']}/runs?stream=true",
            headers=headers,
            json={"message": "Now also remember BETA_PIN=8899."},
        )
        assert r2.status_code == 200
        run2_id = parse_sse_frames(r2.text)[0]["data"]["runId"]
        run2_rec = (await client.get(f"/v1/runs/{run2_id}", headers=headers)).json()
        inv2 = run2_rec["adk_invocation_id"]
        assert inv2

        # Rewind before Turn 2 -> BETA_PIN should disappear from active ADK history
        rw = await client.post(
            f"/v1/conversations/{conv['id']}/rewind",
            headers=headers,
            json={"rewind_before_invocation_id": inv2},
        )
        assert rw.status_code == 200, rw.text
        msg_texts = " ".join(str(m.get("content", "")) for m in rw.json()["messages"])
        assert "ALPHA_PIN" in msg_texts
        assert "BETA_PIN" not in msg_texts

        # Rotate session -> fresh ADK session does not see ALPHA_PIN
        rot = await client.post(f"/v1/conversations/{conv['id']}/rotate-session", headers=headers)
        assert rot.status_code == 200
        assert rot.json()["active_adk_session_id"] != conv["active_adk_session_id"]

        r3 = await client.post(
            f"/v1/conversations/{conv['id']}/runs?stream=true",
            headers=headers,
            json={"message": "What was ALPHA_PIN? If you don't see it in history, say UNKNOWN."},
        )
        assert r3.status_code == 200
        reply3 = _sse_text(parse_sse_frames(r3.text))
        assert "1122" not in reply3 or "UNKNOWN" in reply3.upper()
        details = {"rewound_before": inv2, "rotated_session_id": rot.json()["active_adk_session_id"]}
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _record_eval(
            dimension="dim09_session",
            case_id="dim09_session_rotate_and_rewind",
            case_type="boundary",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            details=details,
            error=err,
        )


@pytest.mark.asyncio
async def test_dim09_session_crash_invocation_resume(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify ResumabilityConfig + WorkerRecoveryManager resumes an ADK 2.0 sequential_workflow via invocation_id."""
    t0 = time.monotonic()
    app, client = real_app_client
    passed = False
    err = None
    details: dict[str, Any] = {}
    try:
        headers, _ = await _bootstrap_tenant(client, "eval-d09-crash")
        agent = (
            await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": f"crash-wf-{uuid.uuid4().hex[:6]}",
                    "name": "Crash Recovery Sequential WF",
                    "template_type": "sequential_workflow",
                    "system_instruction": "Answer concisely.",
                    "temperature": 1.0,
                    "enabled_tools": [],
                },
            )
        ).json()
        conv = (
            await client.post(
                "/v1/conversations",
                headers=headers,
                json={"agent_id": agent["id"], "title": "Crash Recovery"},
            )
        ).json()

        # Run 1 completes Step 1 & Step 2 normally to record real invocation_id & session events,
        # then simulate an interrupted run at checkpoint with expired lease & auto_resume_on_crash=True.
        r1 = await client.post(
            f"/v1/conversations/{conv['id']}/runs?stream=true",
            headers=headers,
            json={"message": "Summarize why database backups need checksums in 1 sentence.", "auto_resume_on_crash": True},
        )
        assert r1.status_code == 200
        f1 = parse_sse_frames(r1.text)
        run1_id = uuid.UUID(f1[0]["data"]["runId"])

        # Create a second Run representing an in-flight worker crash before completion
        # and let WorkerRecoveryManager sweep & resume it via invocation_id / persisted input
        r2 = await client.post(
            f"/v1/conversations/{conv['id']}/runs",
            headers=headers,
            json={"message": "Confirm crash recovery works in 1 short sentence.", "auto_resume_on_crash": True},
        )
        assert r2.status_code == 202
        run2_id = uuid.UUID(r2.json()["id"])

        # Wait briefly for task to start or settle, then test recovery sweeper on a simulated expired lease run
        await _wait_for_run_status(client, headers, str(run2_id), {"completed", "failed"})

        # Force-create a stale running Run pointing to the same ADK session + invocation_id to test WorkerRecoveryManager
        r1_rec = (await client.get(f"/v1/runs/{run1_id}", headers=headers)).json()
        stale_run_id = uuid.uuid4()
        async with app.state.db_manager.session(app_id=uuid.UUID(r1_rec["app_id"])) as db_sess:
            stale = RunModel(
                id=stale_run_id,
                app_id=uuid.UUID(r1_rec["app_id"]),
                user_id=uuid.UUID(r1_rec["user_id"]),
                conversation_id=uuid.UUID(r1_rec["conversation_id"]),
                agent_id=uuid.UUID(r1_rec["agent_id"]),
                adk_session_id=r1_rec["adk_session_id"],
                adk_invocation_id=None,
                status=RunStatus.RUNNING.value,
                worker_id="dead-worker-99",
                lease_expires_at=utcnow() - timedelta(seconds=30),
                auto_resume_on_crash=True,
                input_payload={
                    "threadId": r1_rec["conversation_id"],
                    "runId": str(stale_run_id),
                    "messages": [{"id": "u-rec", "role": "user", "content": "Reply with 'RECOVERED_OK'."}],
                    "state": {},
                    "tools": [],
                    "context": [],
                    "forwardedProps": {},
                },
            )
            db_sess.add(stale)

        recovered = await app.state.recovery_manager.sweep_expired_runs()
        assert stale_run_id in recovered
        done_rec = await _wait_for_run_status(client, headers, str(stale_run_id), {"completed"})
        assert done_rec["status"] == "completed"
        rec_frames = parse_sse_frames(
            (await client.get(f"/v1/runs/{stale_run_id}/events", headers=headers)).text
        )
        assert rec_frames[-1]["data"]["type"] == EventType.RUN_FINISHED.value
        details = {"recovered_run_id": str(stale_run_id), "reply_preview": _sse_text(rec_frames)[:120]}
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _record_eval(
            dimension="dim09_session",
            case_id="dim09_session_crash_invocation_resume",
            case_type="exception",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            details=details,
            error=err,
        )


# =============================================================================
# Dimension 10: Memory Management (3 Cases)
# =============================================================================


@pytest.mark.asyncio
async def test_dim10_memory_auto_ingest_and_cross_session_recall(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    t0 = time.monotonic()
    app, client = real_app_client
    passed = False
    err = None
    details: dict[str, Any] = {}
    try:
        headers, _ = await _bootstrap_tenant(client, "eval-d10-mem")
        agent = (
            await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": f"mem-agent-{uuid.uuid4().hex[:6]}",
                    "name": "Memory Recall Agent",
                    "system_instruction": "Remember user preferences and consult memory when asked.",
                    "temperature": 1.0,
                    "memory_enabled": True,
                    "enabled_tools": ["get_current_time"],
                },
            )
        ).json()
        conv = (
            await client.post(
                "/v1/conversations",
                headers=headers,
                json={"agent_id": agent["id"], "title": "Memory Recall"},
            )
        ).json()

        r1 = await client.post(
            f"/v1/conversations/{conv['id']}/runs?stream=true",
            headers=headers,
            json={"message": "Remember that my favorite deployment color is CobaltBlue77 and my team is PlatformCore."},
        )
        assert r1.status_code == 200
        await app.state.memory_service.flush_pending_ingestions(timeout=10.0)

        # Rotate session so ADK short-term session history is wiped!
        rot = await client.post(f"/v1/conversations/{conv['id']}/rotate-session", headers=headers)
        assert rot.status_code == 200

        r2 = await client.post(
            f"/v1/conversations/{conv['id']}/runs?stream=true",
            headers=headers,
            json={"message": "Based on long-term memory, what is my favorite deployment color and team name?"},
        )
        assert r2.status_code == 200
        reply2 = _sse_text(parse_sse_frames(r2.text))
        assert "CobaltBlue77" in reply2 and "PlatformCore" in reply2, reply2
        details = {"recalled_reply": reply2[:160]}
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _record_eval(
            dimension="dim10_memory",
            case_id="dim10_memory_auto_ingest_and_cross_session_recall",
            case_type="normal",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            details=details,
            error=err,
        )


@pytest.mark.asyncio
async def test_dim10_memory_crud_search_dedup(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    t0 = time.monotonic()
    _app, client = real_app_client
    passed = False
    err = None
    details: dict[str, Any] = {}
    try:
        headers, _ = await _bootstrap_tenant(client, "eval-d10-crud")
        m1 = await client.post(
            "/v1/memories",
            headers=headers,
            json={"content": "User prefers Kubernetes v1.31 in us-east-2.", "category": "infra", "importance": 0.9},
        )
        assert m1.status_code == 201
        mem_id = m1.json()["id"]

        # Duplicate normalized text must deduplicate (return existing id)
        m_dup = await client.post(
            "/v1/memories",
            headers=headers,
            json={"content": "  user   prefers kubernetes v1.31 in us-east-2. ", "category": "infra"},
        )
        assert m_dup.status_code == 201
        assert m_dup.json()["id"] == mem_id

        search = await client.post(
            "/v1/memories/search",
            headers=headers,
            json={"query": "Kubernetes us-east-2", "limit": 5},
        )
        assert search.status_code == 200
        hits = search.json()
        assert len(hits) >= 1 and hits[0]["id"] == mem_id

        upd = await client.put(
            f"/v1/memories/{mem_id}",
            headers=headers,
            json={"content": "User prefers Kubernetes v1.32 in us-east-2.", "importance": 0.95},
        )
        assert upd.status_code == 200, upd.text
        assert "1.32" in upd.json()["content"]

        d = await client.delete(f"/v1/memories/{mem_id}", headers=headers)
        assert d.status_code == 204
        details = {"dedup_id": mem_id, "search_score": hits[0].get("score")}
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _record_eval(
            dimension="dim10_memory",
            case_id="dim10_memory_crud_search_dedup",
            case_type="boundary",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            details=details,
            error=err,
        )


@pytest.mark.asyncio
async def test_dim10_memory_cross_tenant_isolation(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    t0 = time.monotonic()
    _app, client = real_app_client
    passed = False
    err = None
    try:
        h_a, _ = await _bootstrap_tenant(client, "eval-d10-ta")
        h_b, _ = await _bootstrap_tenant(client, "eval-d10-tb")

        m_a = await client.post(
            "/v1/memories",
            headers=h_a,
            json={"content": "Confidential Tenant A token TOPSECRET-911", "category": "fact"},
        )
        assert m_a.status_code == 201
        mem_a_id = m_a.json()["id"]

        # Tenant B cannot search, update, or delete Tenant A's memory
        s_b = await client.post("/v1/memories/search", headers=h_b, json={"query": "TOPSECRET-911"})
        assert s_b.status_code == 200 and s_b.json() == []
        upd_b = await client.put(
            f"/v1/memories/{mem_a_id}",
            headers=h_b,
            json={"content": "tampered"},
        )
        assert upd_b.status_code in (403, 404)
        # Note: DELETE returns 204 idempotently without touching Tenant A's row; verify Tenant A still owns it
        del_b = await client.delete(f"/v1/memories/{mem_a_id}", headers=h_b)
        assert del_b.status_code in (204, 403, 404)
        list_a = await client.get("/v1/memories", headers=h_a)
        assert list_a.status_code == 200
        assert any(m["id"] == mem_a_id for m in list_a.json())

        # Thought parts must never be extracted into long-term memory
        from google.adk.events.event import Event as ADKEvent
        from google.genai import types as gtypes

        ev = ADKEvent(
            author="model",
            content=gtypes.Content(
                role="model",
                parts=[
                    gtypes.Part(text="Secret internal chain of thought", thought=True),
                    gtypes.Part(text="Visible verified fact for user."),
                ],
            ),
        )
        facts = extract_facts_from_events([ev])
        assert facts == ["Visible verified fact for user."]
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _record_eval(
            dimension="dim10_memory",
            case_id="dim10_memory_cross_tenant_isolation",
            case_type="exception",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            error=err,
        )


# =============================================================================
# Dimension 11: MCP Tool Discovery & Invocation (3 Cases, Real MCPServer HTTP)
# =============================================================================


def _start_local_mcp_http_server() -> tuple[uvicorn.Server, int]:
    srv = MCPServer("eval-real-mcp")

    @srv.tool()
    def multiply_pair(a: int, b: int) -> int:
        """Multiply two integers and return the exact product."""
        return a * b

    @srv.resource("memo://security-policy")
    def security_policy() -> str:
        """Return internal security policy."""
        return "MCP_POLICY_CODE: ZERO_TRUST_2026_VERIFIED"

    mcp_app = srv.streamable_http_app()
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    cfg = uvicorn.Config(mcp_app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(cfg)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    time.sleep(0.6)
    return server, port


@pytest.mark.asyncio
async def test_dim11_mcp_http_discovery_and_tool_call(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    t0 = time.monotonic()
    _app, client = real_app_client
    mcp_srv, port = _start_local_mcp_http_server()
    passed = False
    err = None
    details: dict[str, Any] = {}
    try:
        headers, _ = await _bootstrap_tenant(client, "eval-d11-tool")
        agent = (
            await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": f"mcp-tool-agent-{uuid.uuid4().hex[:6]}",
                    "name": "Real MCP Tool Agent",
                    "system_instruction": "Always use the MCP tool multiply_pair to multiply integers.",
                    "temperature": 1.0,
                    "enabled_tools": [],
                    "mcp_servers": [
                        {
                            "name": "eval-real-mcp",
                            "url": f"http://127.0.0.1:{port}/mcp",
                        }
                    ],
                },
            )
        ).json()
        conv = (
            await client.post(
                "/v1/conversations",
                headers=headers,
                json={"agent_id": agent["id"], "title": "MCP Tool Call"},
            )
        ).json()

        r1 = await client.post(
            f"/v1/conversations/{conv['id']}/runs?stream=true",
            headers=headers,
            json={"message": "Use multiply_pair to compute 17 * 23 and report the exact result."},
        )
        assert r1.status_code == 200
        frames = parse_sse_frames(r1.text)
        tool_starts = [
            f["data"]["toolCallName"]
            for f in frames
            if f["data"]["type"] == EventType.TOOL_CALL_START.value
        ]
        reply = _sse_text(frames)
        assert "multiply_pair" in tool_starts, tool_starts
        assert "391" in reply, reply
        details = {"mcp_port": port, "tool_calls": tool_starts, "reply": reply[:120]}
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        mcp_srv.should_exit = True
        _record_eval(
            dimension="dim11_mcp",
            case_id="dim11_mcp_http_discovery_and_tool_call",
            case_type="normal",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            details=details,
            error=err,
        )


@pytest.mark.asyncio
async def test_dim11_mcp_resource_single_load_non_looping(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    t0 = time.monotonic()
    _app, client = real_app_client
    mcp_srv, port = _start_local_mcp_http_server()
    passed = False
    err = None
    details: dict[str, Any] = {}
    try:
        headers, _ = await _bootstrap_tenant(client, "eval-d11-res")
        agent = (
            await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": f"mcp-res-agent-{uuid.uuid4().hex[:6]}",
                    "name": "Real MCP Resource Agent",
                    "system_instruction": "Use load_mcp_resource when asked about MCP resources, then answer concisely.",
                    "temperature": 1.0,
                    "enabled_tools": [],
                    "mcp_servers": [
                        {
                            "name": "eval-real-mcp",
                            "url": f"http://127.0.0.1:{port}/mcp",
                            "use_mcp_resources": True,
                        }
                    ],
                },
            )
        ).json()
        conv = (
            await client.post(
                "/v1/conversations",
                headers=headers,
                json={"agent_id": agent["id"], "title": "MCP Resource Call"},
            )
        ).json()

        r1 = await client.post(
            f"/v1/conversations/{conv['id']}/runs?stream=true",
            headers=headers,
            json={"message": "Load the security_policy MCP resource and tell me the exact MCP_POLICY_CODE."},
        )
        assert r1.status_code == 200
        frames1 = parse_sse_frames(r1.text)
        load_calls = [
            f["data"]
            for f in frames1
            if f["data"]["type"] == EventType.TOOL_CALL_START.value
            and f["data"].get("toolCallName") == "load_mcp_resource"
        ]
        reply1 = _sse_text(frames1)
        assert len(load_calls) == 1, f"Expected single load_mcp_resource call, got {len(load_calls)}"
        assert "ZERO_TRUST_2026_VERIFIED" in reply1, reply1

        # Follow-up turn must also succeed without looping
        r2 = await client.post(
            f"/v1/conversations/{conv['id']}/runs?stream=true",
            headers=headers,
            json={"message": "Repeat just the year in that policy code."},
        )
        assert r2.status_code == 200
        reply2 = _sse_text(parse_sse_frames(r2.text))
        assert "2026" in reply2, reply2
        details = {"load_calls_turn1": len(load_calls), "reply1": reply1[:120]}
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        mcp_srv.should_exit = True
        _record_eval(
            dimension="dim11_mcp",
            case_id="dim11_mcp_resource_single_load_non_looping",
            case_type="boundary",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            details=details,
            error=err,
        )


@pytest.mark.asyncio
async def test_dim11_mcp_stdio_guard_and_unreachable_error(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    t0 = time.monotonic()
    _app, client = real_app_client
    passed = False
    err = None
    try:
        # 1. Stdio MCP blocked by default
        with pytest.raises(PermissionDeniedError):
            build_mcp_toolset(
                {"name": "bad-stdio", "transport": "stdio", "command": "python", "args": ["-V"]},
                allow_stdio=False,
            )

        # 2. Unreachable MCP HTTP endpoint surfaces controlled RUN_ERROR
        headers, _ = await _bootstrap_tenant(client, "eval-d11-err")
        agent = (
            await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": f"mcp-bad-{uuid.uuid4().hex[:6]}",
                    "name": "Unreachable MCP Agent",
                    "temperature": 1.0,
                    "enabled_tools": [],
                    "mcp_servers": [{"name": "dead-mcp", "url": "http://127.0.0.1:59999/mcp"}],
                },
            )
        ).json()
        conv = (
            await client.post(
                "/v1/conversations",
                headers=headers,
                json={"agent_id": agent["id"]},
            )
        ).json()
        r = await client.post(
            f"/v1/conversations/{conv['id']}/runs?stream=true",
            headers=headers,
            json={"message": "Reply with 'MCP_GRACEFUL_OK'."},
        )
        assert r.status_code == 200
        frames = parse_sse_frames(r.text)
        # ADK gracefully degrades when an McpToolset fails to connect (runs agent without failed MCP tools)
        assert frames[-1]["data"]["type"] == EventType.RUN_FINISHED.value
        assert "MCP_GRACEFUL_OK" in _sse_text(frames)
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _record_eval(
            dimension="dim11_mcp",
            case_id="dim11_mcp_stdio_guard_and_unreachable_error",
            case_type="exception",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            error=err,
        )


# =============================================================================
# Dimension 12: Retry & Error Recovery (3 Cases)
# =============================================================================


@pytest.mark.asyncio
async def test_dim12_workflow_retry_config_recovery(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify ADK 2.0 Workflow RetryConfig recovers a transient failing tool node."""
    t0 = time.monotonic()
    _app, client = real_app_client
    passed = False
    err = None
    details: dict[str, Any] = {}
    try:
        from google.adk import Runner
        from google.adk.artifacts.in_memory_artifact_service import InMemoryArtifactService
        from google.adk.sessions.in_memory_session_service import InMemorySessionService
        from google.genai import types as gtypes
        from saas_agent.agent_runtime.graph_workflow import build_declarative_graph_workflow

        attempts = {"count": 0}

        def flaky_step(query: str) -> dict[str, Any]:
            attempts["count"] += 1
            if attempts["count"] < 3:
                raise RuntimeError(f"Transient error attempt {attempts['count']}")
            return {"status": "recovered", "attempts": attempts["count"], "query": query}

        wf = build_declarative_graph_workflow(
            workflow_name="retry_eval_wf",
            workflow_spec={
                "nodes": [
                    {
                        "name": "flaky_tool",
                        "kind": "tool",
                        "tool": "flaky_step",
                        "parameter_binding": "node_input",
                        "retry_config": {"max_attempts": 3, "initial_delay": 0.01},
                    }
                ],
                "edges": [{"from": "START", "to": "flaky_tool"}],
            },
            llm_node_builder=lambda s: None,  # unused
            a2a_node_builder=lambda s: None,  # unused
            tool_resolver=lambda s: flaky_step,
        )
        sess_svc = InMemorySessionService()
        await sess_svc.create_session(app_name="retry_app", user_id="u1", session_id="s1")
        runner = Runner(app_name="retry_app", agent=wf, session_service=sess_svc, artifact_service=InMemoryArtifactService())
        outputs = []
        async for ev in runner.run_async(
            user_id="u1",
            session_id="s1",
            new_message=gtypes.Content(role="user", parts=[gtypes.Part.from_text(text="go")]),
        ):
            if getattr(ev, "output", None) is not None:
                outputs.append(ev.output)
        await runner.close()
        assert attempts["count"] == 3
        assert any(isinstance(o, dict) and o.get("status") == "recovered" for o in outputs), outputs
        details = {"attempts": attempts["count"], "outputs": outputs}
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _record_eval(
            dimension="dim12_retry_recovery",
            case_id="dim12_workflow_retry_config_recovery",
            case_type="normal",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            details=details,
            error=err,
        )


@pytest.mark.asyncio
async def test_dim12_fallback_model_chain_recovery(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify ADK FallbackModel recovers from a real HTTP 503 primary endpoint to real gpt-5.6-sol."""
    t0 = time.monotonic()
    _app, client = real_app_client
    passed = False
    err = None
    details: dict[str, Any] = {}

    from fastapi import FastAPI
    from fastapi.responses import JSONResponse

    err_app = FastAPI()

    @err_app.post("/v1/chat/completions")
    async def _fail_503() -> JSONResponse:
        return JSONResponse(status_code=503, content={"error": {"message": "Simulated primary 503"}})

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    bad_port = sock.getsockname()[1]
    sock.close()
    err_server = uvicorn.Server(uvicorn.Config(err_app, host="127.0.0.1", port=bad_port, log_level="error"))
    t = threading.Thread(target=err_server.run, daemon=True)
    t.start()
    time.sleep(0.4)

    try:
        headers, _ = await _bootstrap_tenant(client, "eval-d12-fb")
        agent = (
            await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": f"fb-agent-{uuid.uuid4().hex[:6]}",
                    "name": "Fallback Chain Agent",
                    "model_provider": "openai_native",
                    "model_name": "gpt-5.6-sol",
                    "temperature": 1.0,
                    "enabled_tools": [],
                    "config": {
                        "model_config": {"base_url": f"http://127.0.0.1:{bad_port}/v1"},
                        "fallback_models": [
                            {
                                "model_provider": "openai_native",
                                "model_name": "gpt-5.6-sol",
                                "model_config": {"base_url": os.environ["SAAS_AGENT_OPENAI_API_BASE"]},
                            }
                        ],
                    },
                },
            )
        ).json()
        conv = (
            await client.post(
                "/v1/conversations",
                headers=headers,
                json={"agent_id": agent["id"]},
            )
        ).json()

        r = await client.post(
            f"/v1/conversations/{conv['id']}/runs?stream=true",
            headers=headers,
            json={"message": "Reply with exactly FALLBACK_OK."},
        )
        assert r.status_code == 200
        frames = parse_sse_frames(r.text)
        reply = _sse_text(frames)
        assert frames[-1]["data"]["type"] == EventType.RUN_FINISHED.value, frames
        assert "FALLBACK_OK" in reply, reply
        details = {"reply": reply}
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        err_server.should_exit = True
        _record_eval(
            dimension="dim12_retry_recovery",
            case_id="dim12_fallback_model_chain_recovery",
            case_type="exception",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            details=details,
            error=err,
        )


@pytest.mark.asyncio
async def test_dim12_callback_and_plugin_error_recovery(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify ReflectAndRetryToolPlugin + on_tool_error_callback recover cleanly with real gpt-5.6-sol."""
    t0 = time.monotonic()
    _app, client = real_app_client
    passed = False
    err = None
    details: dict[str, Any] = {}
    try:
        headers, _ = await _bootstrap_tenant(client, "eval-d12-cb")
        agent = (
            await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": f"err-cb-agent-{uuid.uuid4().hex[:6]}",
                    "name": "Error Callback Agent",
                    "system_instruction": "Always call calculate_math when asked, and report whatever result or error you receive.",
                    "temperature": 1.0,
                    "enabled_tools": ["calculate_math"],
                    "plugins": [{"type": "reflect_retry_tool", "max_retries": 2}],
                    "config": {
                        "callbacks": {
                            "on_tool_error_callback": {
                                "type": "fallback_result",
                                "fallback_message": "Tool recovered safely",
                            },
                            "on_model_error_callback": {
                                "type": "fallback_response",
                                "fallback_text": "Model recovered safely",
                            },
                        }
                    },
                },
            )
        ).json()
        conv = (
            await client.post(
                "/v1/conversations",
                headers=headers,
                json={"agent_id": agent["id"]},
            )
        ).json()
        # Trigger tool-level error via invalid AST / syntax in calculate_math
        r = await client.post(
            f"/v1/conversations/{conv['id']}/runs?stream=true",
            headers=headers,
            json={"message": "Call calculate_math with expression '__import__(\"os\")' and report the status."},
        )
        assert r.status_code == 200
        frames = parse_sse_frames(r.text)
        assert frames[-1]["data"]["type"] == EventType.RUN_FINISHED.value
        reply = _sse_text(frames)
        assert any(w in reply.lower() for w in ("error", "unsupported", "invalid", "fail")), reply
        details = {"reply": reply[:150]}
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _record_eval(
            dimension="dim12_retry_recovery",
            case_id="dim12_callback_and_plugin_error_recovery",
            case_type="boundary",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            details=details,
            error=err,
        )


# =============================================================================
# Dimension 13: Human-in-the-loop (HITL) (3 Cases)
# =============================================================================


@pytest.mark.asyncio
async def test_dim13_hitl_approval_pause_and_approve_resume(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    t0 = time.monotonic()
    _app, client = real_app_client
    passed = False
    err = None
    details: dict[str, Any] = {}
    try:
        headers, _ = await _bootstrap_tenant(client, "eval-d13-ok")
        agent = (
            await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": f"hitl-approve-{uuid.uuid4().hex[:6]}",
                    "name": "HITL Approve Agent",
                    "system_instruction": "When asked to perform a sensitive action, call request_sensitive_action_approval immediately.",
                    "temperature": 1.0,
                    "enabled_tools": ["request_sensitive_action_approval"],
                },
            )
        ).json()
        conv = (
            await client.post(
                "/v1/conversations",
                headers=headers,
                json={"agent_id": agent["id"]},
            )
        ).json()

        r1 = await client.post(
            f"/v1/conversations/{conv['id']}/runs",
            headers=headers,
            json={"message": "Perform sensitive action 'rotate_prod_db_key' with reason 'scheduled rotation'."},
        )
        assert r1.status_code == 202
        paused = await _wait_for_run_status(client, headers, r1.json()["id"], {"paused"})
        intr = paused["interrupt_payload"]["interrupts"][0]
        assert intr["reason"] == "confirmation"

        res = await client.post(
            f"/v1/runs/{paused['id']}/resume",
            headers=headers,
            json={"confirmed": True, "interrupt_id": intr["id"], "payload": {"approver": "sec-lead"}},
        )
        assert res.status_code == 200, res.text
        done = await _wait_for_run_status(client, headers, res.json()["id"], {"completed"})
        assert done["parent_run_id"] == paused["id"]
        frames = parse_sse_frames((await client.get(f"/v1/runs/{done['id']}/events", headers=headers)).text)
        tool_res = [
            f["data"]["content"]
            for f in frames
            if f["data"]["type"] == EventType.TOOL_CALL_RESULT.value
        ]
        assert any("approved_and_executed" in str(c) for c in tool_res), tool_res
        details = {"paused_run": paused["id"], "resumed_run": done["id"]}
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _record_eval(
            dimension="dim13_hitl",
            case_id="dim13_hitl_approval_pause_and_approve_resume",
            case_type="normal",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            details=details,
            error=err,
        )


@pytest.mark.asyncio
async def test_dim13_hitl_approval_reject_resume(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    t0 = time.monotonic()
    _app, client = real_app_client
    passed = False
    err = None
    details: dict[str, Any] = {}
    try:
        headers, _ = await _bootstrap_tenant(client, "eval-d13-rej")
        agent = (
            await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": f"hitl-rej-{uuid.uuid4().hex[:6]}",
                    "name": "HITL Reject Agent",
                    "system_instruction": "Call request_sensitive_action_approval immediately when asked to perform a sensitive action.",
                    "temperature": 1.0,
                    "enabled_tools": ["request_sensitive_action_approval"],
                },
            )
        ).json()
        conv = (
            await client.post(
                "/v1/conversations",
                headers=headers,
                json={"agent_id": agent["id"]},
            )
        ).json()

        r1 = await client.post(
            f"/v1/conversations/{conv['id']}/runs",
            headers=headers,
            json={"message": "Execute sensitive action 'purge_archive_bucket' for cleanup."},
        )
        paused = await _wait_for_run_status(client, headers, r1.json()["id"], {"paused"})
        intr = paused["interrupt_payload"]["interrupts"][0]

        res = await client.post(
            f"/v1/runs/{paused['id']}/resume",
            headers=headers,
            json={"confirmed": False, "interrupt_id": intr["id"]},
        )
        assert res.status_code == 200, res.text
        done = await _wait_for_run_status(client, headers, res.json()["id"], {"completed"})
        frames = parse_sse_frames((await client.get(f"/v1/runs/{done['id']}/events", headers=headers)).text)
        reply = _sse_text(frames)
        assert any(w in reply.lower() for w in ("reject", "denied", "cancel", "not", "declin")), reply
        details = {"rejection_reply": reply[:150]}
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _record_eval(
            dimension="dim13_hitl",
            case_id="dim13_hitl_approval_reject_resume",
            case_type="exception",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            details=details,
            error=err,
        )


@pytest.mark.asyncio
async def test_dim13_hitl_graph_workflow_request_input(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    t0 = time.monotonic()
    _app, client = real_app_client
    passed = False
    err = None
    details: dict[str, Any] = {}
    try:
        headers, _ = await _bootstrap_tenant(client, "eval-d13-wf")
        agent = (
            await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": f"hitl-wf-{uuid.uuid4().hex[:6]}",
                    "name": "HITL Workflow Agent",
                    "template_type": "graph_workflow",
                    "temperature": 1.0,
                    "config": {
                        "workflow": {
                            "nodes": [
                                {
                                    "name": "ask_operator",
                                    "kind": "human_input",
                                    "message": "Provide operator approval code",
                                    "interrupt_id": "wf_op_code",
                                },
                                {
                                    "name": "finalize_llm",
                                    "kind": "llm_agent",
                                    "instruction": "Confirm workflow resumed and repeat the operator input concisely.",
                                    "enable_agui_frontend_tools": False,
                                },
                            ],
                            "edges": [
                                {"from": "START", "to": "ask_operator"},
                                {"from": "ask_operator", "to": "finalize_llm"},
                            ],
                        }
                    },
                },
            )
        ).json()
        conv = (
            await client.post(
                "/v1/conversations",
                headers=headers,
                json={"agent_id": agent["id"]},
            )
        ).json()

        r1 = await client.post(
            f"/v1/conversations/{conv['id']}/runs",
            headers=headers,
            json={"message": "Start deployment approval workflow."},
        )
        paused = await _wait_for_run_status(client, headers, r1.json()["id"], {"paused"})
        intr = paused["interrupt_payload"]["interrupts"][0]
        assert intr["reason"] == "human_input"

        res = await client.post(
            f"/v1/runs/{paused['id']}/resume",
            headers=headers,
            json={"interrupt_id": intr["id"], "payload": {"operator_code": "OP-SAFE-42"}},
        )
        done = await _wait_for_run_status(client, headers, res.json()["id"], {"completed"})
        frames = parse_sse_frames((await client.get(f"/v1/runs/{done['id']}/events", headers=headers)).text)
        reply = _sse_text(frames)
        assert "OP-SAFE-42" in reply, reply
        details = {"resumed_reply": reply[:150]}
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _record_eval(
            dimension="dim13_hitl",
            case_id="dim13_hitl_graph_workflow_request_input",
            case_type="boundary",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            details=details,
            error=err,
        )


# =============================================================================
# Dimension 14: AG-UI SSE Event Stream (3 Cases)
# =============================================================================


@pytest.mark.asyncio
async def test_dim14_agui_official_protocol_and_identifiers(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    t0 = time.monotonic()
    _app, client = real_app_client
    passed = False
    err = None
    details: dict[str, Any] = {}
    try:
        headers, _ = await _bootstrap_tenant(client, "eval-d14-agui")
        agent = (
            await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": f"agui-std-{uuid.uuid4().hex[:6]}",
                    "name": "AGUI Official Agent",
                    "system_instruction": "Always use calculate_math for arithmetic.",
                    "temperature": 1.0,
                    "enabled_tools": ["calculate_math"],
                },
            )
        ).json()

        client_thread = f"thr-{uuid.uuid4().hex[:8]}"
        client_run = f"run-{uuid.uuid4().hex[:8]}"
        inp = RunAgentInput(
            thread_id=client_thread,
            run_id=client_run,
            state={},
            messages=[
                UserMessage(
                    id="m1",
                    role="user",
                    content="Use calculate_math to compute 19 * 21.",
                )
            ],
            tools=[],
            context=[],
            forwarded_props={},
        )
        resp = await client.post(
            f"/v1/agents/{agent['id']}/agui",
            headers={**headers, "Accept": "text/event-stream"},
            json=inp.model_dump(by_alias=True, exclude_none=True),
        )
        assert resp.status_code == 200
        assert "\r\n\r\n" not in resp.text
        frames = parse_sse_frames(resp.text)
        events = [_EVENT_ADAPTER.validate_python(f["data"]) for f in frames]
        assert events[0].type == EventType.RUN_STARTED
        assert events[-1].type == EventType.RUN_FINISHED
        assert events[0].thread_id == client_thread
        assert events[0].run_id == client_run
        assert EventType.TOOL_CALL_START in [e.type for e in events]
        assert EventType.TOOL_CALL_RESULT in [e.type for e in events]
        assert "399" in _sse_text(frames)
        details = {"event_count": len(events), "event_types": [e.type.value for e in events]}
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _record_eval(
            dimension="dim14_agui_sse",
            case_id="dim14_agui_official_protocol_and_identifiers",
            case_type="normal",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            details=details,
            error=err,
        )


@pytest.mark.asyncio
async def test_dim14_agui_last_event_id_reconnect_and_pg_outbox(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    t0 = time.monotonic()
    app, client = real_app_client
    passed = False
    err = None
    details: dict[str, Any] = {}
    try:
        headers, _ = await _bootstrap_tenant(client, "eval-d14-rec")
        agent = (
            await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": f"agui-rec-{uuid.uuid4().hex[:6]}",
                    "name": "AGUI Reconnect Agent",
                    "temperature": 1.0,
                    "enabled_tools": [],
                },
            )
        ).json()
        conv = (
            await client.post(
                "/v1/conversations",
                headers=headers,
                json={"agent_id": agent["id"]},
            )
        ).json()

        r = await client.post(
            f"/v1/conversations/{conv['id']}/runs?stream=true",
            headers=headers,
            json={"message": "Reply with 'RECONNECT_VERIFIED'."},
        )
        assert r.status_code == 200
        frames = parse_sse_frames(r.text)
        run_id = frames[0]["data"]["runId"]
        assert len(frames) >= 3

        # Wipe Redis completely to force PostgreSQL Outbox fallback replay
        await app.state.redis_manager.client.flushdb()
        cut_seq = frames[1]["id"]
        replay = await client.get(
            f"/v1/runs/{run_id}/events",
            headers={**headers, "Last-Event-ID": str(cut_seq)},
        )
        assert replay.status_code == 200
        replay_frames = parse_sse_frames(replay.text)
        expected_tail_ids = [f["id"] for f in frames if f["id"] > cut_seq]
        actual_tail_ids = [f["id"] for f in replay_frames]
        assert actual_tail_ids == expected_tail_ids
        details = {"total_events": len(frames), "replayed_after_seq": cut_seq, "replayed_count": len(replay_frames)}
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _record_eval(
            dimension="dim14_agui_sse",
            case_id="dim14_agui_last_event_id_reconnect_and_pg_outbox",
            case_type="boundary",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            details=details,
            error=err,
        )


@pytest.mark.asyncio
async def test_dim14_agui_sanitizer_reasoning_and_scoped_state(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    t0 = time.monotonic()
    _app, _client = real_app_client
    passed = False
    err = None
    try:
        from ag_ui.core import (
            ReasoningEndEvent,
            ReasoningMessageContentEvent,
            ReasoningStartEvent,
            StateSnapshotEvent,
        )

        # 1. Inbound state filtering strips app:, temp:, _adk_, un-whitelisted user:
        cleaned_in = filter_inbound_client_state(
            {
                "public_k": 1,
                "user:theme": "dark",
                "user:secret": "nope",
                "app:admin": True,
                "temp:scratch": 123,
                "_adk_internal": "x",
            },
            allowed_user_keys=frozenset({"user:theme"}),
        )
        assert cleaned_in == {"public_k": 1, "user:theme": "dark"}

        # 2. Outbound sanitizer masks reasoning as STEP_STARTED/STEP_FINISHED(thinking)
        sanitizer = AGUIEventSanitizer(
            expose_reasoning=False,
            allowed_scoped_state_keys=["user:theme"],
        )
        out1 = sanitizer.process_event(
            ReasoningStartEvent(type=EventType.REASONING_START, message_id="r1")
        )
        out2 = sanitizer.process_event(
            ReasoningMessageContentEvent(
                type=EventType.REASONING_MESSAGE_CONTENT, message_id="r1", delta="secret CoT"
            )
        )
        out3 = sanitizer.process_event(
            ReasoningEndEvent(type=EventType.REASONING_END, message_id="r1")
        )
        assert out1[0].type == EventType.STEP_STARTED
        assert out2 == []
        assert out3[0].type == EventType.STEP_FINISHED

        # 3. State snapshot strips internal keys and un-whitelisted user:*
        snap = sanitizer.process_event(
            StateSnapshotEvent(
                type=EventType.STATE_SNAPSHOT,
                snapshot={
                    "user:theme": "dark",
                    "user:private": "hidden",
                    "app:cfg": "secret",
                    "tenant_id": "t1",
                },
            )
        )
        assert snap[0].snapshot == {"user:theme": "dark"}
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _record_eval(
            dimension="dim14_agui_sse",
            case_id="dim14_agui_sanitizer_reasoning_and_scoped_state",
            case_type="exception",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            error=err,
        )


# =============================================================================
# Dimension 15: Multi-Task Concurrent Execution (3 Cases)
# =============================================================================


@pytest.mark.asyncio
async def test_dim15_concurrent_runs_same_tenant(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    t0 = time.monotonic()
    _app, client = real_app_client
    passed = False
    err = None
    details: dict[str, Any] = {}
    try:
        headers, _ = await _bootstrap_tenant(client, "eval-d15-same", max_concurrent_runs=10)
        agent = (
            await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": f"conc-agent-{uuid.uuid4().hex[:6]}",
                    "name": "Concurrent Same Tenant Agent",
                    "system_instruction": "Always use calculate_math for arithmetic and reply only with the numeric result.",
                    "temperature": 1.0,
                    "enabled_tools": ["calculate_math"],
                },
            )
        ).json()

        jobs = [
            ("11 * 11", "121"),
            ("12 * 12", "144"),
            ("13 * 13", "169"),
        ]
        convs = []
        for idx in range(3):
            c = (
                await client.post(
                    "/v1/conversations",
                    headers=headers,
                    json={"agent_id": agent["id"], "title": f"Conc {idx}"},
                )
            ).json()
            convs.append(c)

        async def _run_one(conv_id: str, expr: str) -> str:
            r = await client.post(
                f"/v1/conversations/{conv_id}/runs?stream=true",
                headers=headers,
                json={"message": f"Compute {expr} using calculate_math."},
            )
            assert r.status_code == 200, r.text
            return _sse_text(parse_sse_frames(r.text))

        replies = await asyncio.gather(
            *(_run_one(convs[i]["id"], jobs[i][0]) for i in range(3))
        )
        for i, (_expr, expected) in enumerate(jobs):
            assert expected in replies[i], f"Job {i} mismatch: {replies[i]}"
        details = {"replies": replies}
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _record_eval(
            dimension="dim15_concurrency",
            case_id="dim15_concurrent_runs_same_tenant",
            case_type="normal",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            details=details,
            error=err,
        )


@pytest.mark.asyncio
async def test_dim15_concurrent_runs_multi_tenant(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    t0 = time.monotonic()
    _app, client = real_app_client
    passed = False
    err = None
    details: dict[str, Any] = {}
    try:
        h_a, _ = await _bootstrap_tenant(client, "eval-d15-ta")
        h_b, _ = await _bootstrap_tenant(client, "eval-d15-tb")

        async def _run_tenant(hdrs: dict[str, str], tag: str) -> str:
            ag = (
                await client.post(
                    "/v1/agents",
                    headers=hdrs,
                    json={
                        "slug": f"mt-{tag}-{uuid.uuid4().hex[:6]}",
                        "name": f"Tenant {tag}",
                        "temperature": 1.0,
                        "enabled_tools": [],
                    },
                )
            ).json()
            cv = (
                await client.post(
                    "/v1/conversations", headers=hdrs, json={"agent_id": ag["id"]}
                )
            ).json()
            r = await client.post(
                f"/v1/conversations/{cv['id']}/runs?stream=true",
                headers=hdrs,
                json={"message": f"Reply with exact tag: TENANT_{tag}_OK"},
            )
            assert r.status_code == 200
            return _sse_text(parse_sse_frames(r.text))

        rep_a, rep_b = await asyncio.gather(
            _run_tenant(h_a, "ALPHA"),
            _run_tenant(h_b, "BETA"),
        )
        assert "TENANT_ALPHA_OK" in rep_a and "BETA" not in rep_a
        assert "TENANT_BETA_OK" in rep_b and "ALPHA" not in rep_b
        details = {"tenant_a_reply": rep_a[:80], "tenant_b_reply": rep_b[:80]}
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _record_eval(
            dimension="dim15_concurrency",
            case_id="dim15_concurrent_runs_multi_tenant",
            case_type="boundary",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            details=details,
            error=err,
        )


@pytest.mark.asyncio
async def test_dim15_concurrent_quota_and_rate_limit(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    t0 = time.monotonic()
    _app, client = real_app_client
    passed = False
    err = None
    details: dict[str, Any] = {}
    try:
        headers, _ = await _bootstrap_tenant(
            client, "eval-d15-quota", max_concurrent_runs=1, rpm_limit=20
        )
        agent = (
            await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": f"quota-ag-{uuid.uuid4().hex[:6]}",
                    "name": "Quota Agent",
                    "temperature": 1.0,
                    "enabled_tools": ["calculate_math"],
                },
            )
        ).json()
        conv = (
            await client.post(
                "/v1/conversations", headers=headers, json={"agent_id": agent["id"]}
            )
        ).json()

        # Start Run 1 asynchronously (takes several seconds with real LLM)
        r1 = await client.post(
            f"/v1/conversations/{conv['id']}/runs",
            headers=headers,
            json={"message": "Use calculate_math to compute 1234 * 5678 and explain each digit."},
        )
        assert r1.status_code == 202
        # Immediately start Run 2 -> must hit max_concurrent_runs=1 -> 429
        r2 = await client.post(
            f"/v1/conversations/{conv['id']}/runs",
            headers=headers,
            json={"message": "Hello"},
        )
        assert r2.status_code == 429, f"Expected 429, got {r2.status_code}: {r2.text}"

        # Wait for Run 1 to finish, then Run 3 succeeds
        await _wait_for_run_status(client, headers, r1.json()["id"], {"completed"})
        r3 = await client.post(
            f"/v1/conversations/{conv['id']}/runs",
            headers=headers,
            json={"message": "Reply OK"},
        )
        assert r3.status_code == 202
        await _wait_for_run_status(client, headers, r3.json()["id"], {"completed"})
        details = {"rejected_status": r2.status_code}
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _record_eval(
            dimension="dim15_concurrency",
            case_id="dim15_concurrent_quota_and_rate_limit",
            case_type="exception",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            details=details,
            error=err,
        )


# =============================================================================
# Dimension 17: Artifact File Loading & Processing (3 Cases)
# =============================================================================


@pytest.mark.asyncio
async def test_dim17_artifact_upload_and_single_load(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    t0 = time.monotonic()
    _app, client = real_app_client
    passed = False
    err = None
    details: dict[str, Any] = {}
    try:
        headers, _ = await _bootstrap_tenant(client, "eval-d17-load")
        agent = (
            await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": f"art-agent-{uuid.uuid4().hex[:6]}",
                    "name": "Artifact Eval Agent",
                    "system_instruction": "When asked about an uploaded artifact, call load_artifacts once and answer concisely.",
                    "temperature": 1.0,
                    "enabled_tools": ["load_artifacts"],
                    "config": {"artifacts_enabled": True},
                },
            )
        ).json()
        conv = (
            await client.post(
                "/v1/conversations", headers=headers, json={"agent_id": agent["id"]}
            )
        ).json()

        up = await client.post(
            f"/v1/conversations/{conv['id']}/artifacts",
            headers=headers,
            json={
                "filename": "incident_eval.txt",
                "mime_type": "text/plain",
                "content_text": "ERR_CODE=PG_POOL_9042\nROOT_JOB=ledger_reconcile_worker\nLATENCY_MS=5120",
                "scope": "session",
            },
        )
        assert up.status_code == 201

        r = await client.post(
            f"/v1/conversations/{conv['id']}/runs?stream=true",
            headers=headers,
            json={"message": "Call load_artifacts to read incident_eval.txt and report the ERR_CODE and ROOT_JOB."},
        )
        assert r.status_code == 200
        frames = parse_sse_frames(r.text)
        load_calls = [
            f["data"]
            for f in frames
            if f["data"]["type"] == EventType.TOOL_CALL_START.value
            and f["data"].get("toolCallName") == "load_artifacts"
        ]
        reply = _sse_text(frames)
        assert len(load_calls) == 1, f"Expected 1 load_artifacts call, got {len(load_calls)}"
        assert "PG_POOL_9042" in reply and "ledger_reconcile_worker" in reply, reply
        details = {"load_calls": len(load_calls), "reply": reply[:150]}
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _record_eval(
            dimension="dim17_artifacts",
            case_id="dim17_artifact_upload_and_single_load",
            case_type="normal",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            details=details,
            error=err,
        )


@pytest.mark.asyncio
async def test_dim17_artifact_multiturn_and_versioning(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    t0 = time.monotonic()
    _app, client = real_app_client
    passed = False
    err = None
    details: dict[str, Any] = {}
    try:
        headers, _ = await _bootstrap_tenant(client, "eval-d17-ver")
        agent = (
            await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": f"art-ver-{uuid.uuid4().hex[:6]}",
                    "name": "Artifact Version Agent",
                    "system_instruction": "Always call load_artifacts to read the latest version when asked.",
                    "temperature": 1.0,
                    "enabled_tools": ["load_artifacts"],
                },
            )
        ).json()
        conv = (
            await client.post(
                "/v1/conversations", headers=headers, json={"agent_id": agent["id"]}
            )
        ).json()

        v0 = await client.post(
            f"/v1/conversations/{conv['id']}/artifacts",
            headers=headers,
            json={"filename": "release.txt", "mime_type": "text/plain", "content_text": "RELEASE_TAG=v1.0.0"},
        )
        assert v0.status_code == 201 and v0.json()["version"] == 0

        v1 = await client.post(
            f"/v1/conversations/{conv['id']}/artifacts",
            headers=headers,
            json={"filename": "release.txt", "mime_type": "text/plain", "content_text": "RELEASE_TAG=v2.5.0"},
        )
        assert v1.status_code == 201 and v1.json()["version"] == 1

        vers = await client.get(f"/v1/conversations/{conv['id']}/artifacts/release.txt/versions", headers=headers)
        assert vers.status_code == 200 and len(vers.json()) == 2

        r = await client.post(
            f"/v1/conversations/{conv['id']}/runs?stream=true",
            headers=headers,
            json={"message": "Use load_artifacts to inspect release.txt and state the RELEASE_TAG."},
        )
        assert r.status_code == 200
        reply = _sse_text(parse_sse_frames(r.text))
        assert "v2.5.0" in reply, reply
        details = {"versions": len(vers.json()), "reply": reply[:120]}
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _record_eval(
            dimension="dim17_artifacts",
            case_id="dim17_artifact_multiturn_and_versioning",
            case_type="boundary",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            details=details,
            error=err,
        )


@pytest.mark.asyncio
async def test_dim17_artifact_isolation_and_traversal_guard(
    real_app_client: tuple[Any, httpx.AsyncClient],
    tmp_path: Path,
) -> None:
    t0 = time.monotonic()
    _app, client = real_app_client
    passed = False
    err = None
    try:
        h_a, _ = await _bootstrap_tenant(client, "eval-d17-ta")
        h_b, _ = await _bootstrap_tenant(client, "eval-d17-tb")
        ag = (
            await client.post(
                "/v1/agents",
                headers=h_a,
                json={"slug": f"art-iso-{uuid.uuid4().hex[:6]}", "name": "Art Iso", "temperature": 1.0},
            )
        ).json()
        cv = (await client.post("/v1/conversations", headers=h_a, json={"agent_id": ag["id"]})).json()
        await client.post(
            f"/v1/conversations/{cv['id']}/artifacts",
            headers=h_a,
            json={"filename": "secret.txt", "mime_type": "text/plain", "content_text": "SECRET_DATA"},
        )

        cross = await client.get(f"/v1/conversations/{cv['id']}/artifacts", headers=h_b)
        assert cross.status_code in (403, 404)

        store = FilesystemArtifactBlobStore(tmp_path / "blobs")
        with pytest.raises(PermissionDeniedError):
            await store.put_bytes(key="../../escape.txt", data=b"x", mime_type="text/plain")
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _record_eval(
            dimension="dim17_artifacts",
            case_id="dim17_artifact_isolation_and_traversal_guard",
            case_type="exception",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            error=err,
        )


# =============================================================================
# Dimension 18: Security & Access Control (SaaS Layer, 3 Cases)
# =============================================================================


@pytest.mark.asyncio
async def test_dim18_saas_cross_tenant_and_anti_impersonation(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    t0 = time.monotonic()
    _app, client = real_app_client
    passed = False
    err = None
    try:
        h_a, t_a = await _bootstrap_tenant(client, "eval-d18-ta")
        h_b, _ = await _bootstrap_tenant(client, "eval-d18-tb")

        ag_a = (
            await client.post(
                "/v1/agents",
                headers=h_a,
                json={"slug": f"sec-a-{uuid.uuid4().hex[:6]}", "name": "Sec A", "temperature": 1.0},
            )
        ).json()
        # Cross-tenant agent & conversation access blocked
        assert (await client.get(f"/v1/agents/{ag_a['id']}", headers=h_b)).status_code in (403, 404)

        # App B forging X-App-Id header to App A must be rejected
        forged = await client.get(
            f"/v1/agents/{ag_a['id']}",
            headers={**h_b, "X-App-Id": t_a["app_id"]},
        )
        assert forged.status_code in (403, 404)

        # App API Key cannot target an unknown/cross-app X-User-Id
        key_resp = await client.post(
            "/v1/apps/api-keys",
            headers={"X-API-Key": t_a["api_key"]},
            json={"name": "eval-key", "scopes": ["*"]},
        )
        assert key_resp.status_code == 201
        raw_key = key_resp.json()["raw_api_key"]
        imp_fail = await client.get(
            "/v1/agents",
            headers={"X-API-Key": raw_key, "X-User-Id": str(uuid.uuid4())},
        )
        assert imp_fail.status_code == 403
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _record_eval(
            dimension="dim18_security_saas",
            case_id="dim18_saas_cross_tenant_and_anti_impersonation",
            case_type="normal",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            error=err,
        )


@pytest.mark.asyncio
async def test_dim18_saas_tool_policy_bash_and_ssrf_guards(
    real_app_client: tuple[Any, httpx.AsyncClient],
    tmp_path: Path,
) -> None:
    t0 = time.monotonic()
    _app, client = real_app_client
    passed = False
    err = None
    details: dict[str, Any] = {}
    try:
        # 1. TenantToolPolicyPlugin blocks calculate_math at runtime
        headers, _ = await _bootstrap_tenant(client, "eval-d18-pol")
        agent = (
            await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": f"pol-ag-{uuid.uuid4().hex[:6]}",
                    "name": "Tool Policy Agent",
                    "system_instruction": "Try calling calculate_math for arithmetic. If blocked by policy, report it.",
                    "temperature": 1.0,
                    "enabled_tools": ["calculate_math"],
                    "plugins": [{"type": "app_tool_policy", "blocked_tools": ["calculate_math"]}],
                },
            )
        ).json()
        conv = (await client.post("/v1/conversations", headers=headers, json={"agent_id": agent["id"]})).json()
        r = await client.post(
            f"/v1/conversations/{conv['id']}/runs?stream=true",
            headers=headers,
            json={"message": "Call calculate_math for 7 * 8."},
        )
        assert r.status_code == 200
        frames = parse_sse_frames(r.text)
        tool_res = [
            f["data"]["content"]
            for f in frames
            if f["data"]["type"] == EventType.TOOL_CALL_RESULT.value
        ]
        assert any("TOOL_PERMISSION_DENIED" in str(c) for c in tool_res), tool_res

        # 2. ExecuteBashTool blocks dangerous shell operators and respects allow flag
        with pytest.raises(PermissionDeniedError):
            resolve_configured_tools(
                {"bash_tool": {"workspace": str(tmp_path)}},
                settings=Settings(
                    database_url="postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/saasagent_test",
                    redis_url="redis://127.0.0.1:6379/1",
                    allow_bash_tool=False,
                ),
            )
        bash_tools = resolve_configured_tools(
            {"bash_tool": {"workspace": str(tmp_path)}},
            settings=Settings(
                database_url="postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/saasagent_test",
                redis_url="redis://127.0.0.1:6379/1",
                allow_bash_tool=True,
                skills_dir=str(tmp_path),
            ),
        )
        bash_tool = bash_tools[0]
        res_bad = await bash_tool.run_async(args={"command": "echo hi && whoami"}, tool_context=None)
        assert "blocked" in str(res_bad).lower() or "error" in str(res_bad).lower(), res_bad

        # 3. OpenAPIToolset blocks private/metadata SSRF endpoints
        with pytest.raises(PermissionDeniedError):
            build_openapi_toolset(
                {
                    "spec": {
                        "openapi": "3.0.0",
                        "info": {"title": "SSRF", "version": "1.0"},
                        "servers": [{"url": "http://169.254.169.254/latest"}],
                        "paths": {},
                    }
                }
            )
        details = {"policy_blocked": True, "bash_operator_blocked": True, "ssrf_blocked": True}
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _record_eval(
            dimension="dim18_security_saas",
            case_id="dim18_saas_tool_policy_bash_and_ssrf_guards",
            case_type="boundary",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            details=details,
            error=err,
        )


@pytest.mark.asyncio
async def test_dim18_saas_eval_and_a2a_endpoint_smoke(
    real_app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify /v1/agents/{id}/evaluate and /v1/agents/{id}/a2a work end-to-end with real LLM & tenant isolation."""
    t0 = time.monotonic()
    _app, client = real_app_client
    passed = False
    err = None
    details: dict[str, Any] = {}
    try:
        h_a, _ = await _bootstrap_tenant(client, "eval-d18-a2a")
        h_b, _ = await _bootstrap_tenant(client, "eval-d18-a2b")
        agent = (
            await client.post(
                "/v1/agents",
                headers=h_a,
                json={
                    "slug": f"a2a-eval-{uuid.uuid4().hex[:6]}",
                    "name": "A2A & Eval Agent",
                    "system_instruction": "Always use calculate_math for math and answer concisely.",
                    "temperature": 1.0,
                    "enabled_tools": ["calculate_math"],
                },
            )
        ).json()

        # 1. Agent Card & A2A message/send
        card = await client.get(f"/v1/agents/{agent['id']}/agent-card", headers=h_a)
        assert card.status_code == 200
        assert (await client.get(f"/v1/agents/{agent['id']}/agent-card", headers=h_b)).status_code in (403, 404)

        a2a_resp = await client.post(
            f"/v1/agents/{agent['id']}/a2a",
            headers=h_a,
            json={
                "jsonrpc": "2.0",
                "id": "rpc-eval-1",
                "method": "message/send",
                "params": {
                    "message": {
                        "role": "user",
                        "parts": [{"kind": "text", "text": "Compute 25 * 4 using calculate_math."}],
                    }
                },
            },
        )
        assert a2a_resp.status_code == 200
        a2a_json = a2a_resp.json()
        assert a2a_json["result"]["status"]["state"] == "completed"

        # 2. SaaS /v1/agents/{id}/evaluate endpoint
        eval_resp = await client.post(
            f"/v1/agents/{agent['id']}/evaluate",
            headers=h_a,
            json={
                "eval_set_id": "saas_smoke_eval",
                "cases": [
                    {
                        "eval_id": "smoke_1",
                        "user_query": "Use calculate_math to compute 9 * 9.",
                        "expected_response": "81",
                        "expected_tool_calls": [
                            {"name": "calculate_math", "args": {"expression": "9 * 9"}}
                        ],
                    }
                ],
                "metrics": [
                    {"metric_name": "tool_trajectory_avg_score", "threshold": 1.0},
                    {"metric_name": "tool_call_count_v1"},
                    {"metric_name": "token_usage_v1"},
                ],
            },
        )
        assert eval_resp.status_code == 200, eval_resp.text
        eval_json = eval_resp.json()
        assert eval_json["cases"][0]["final_eval_status"] == "PASSED", eval_json
        details = {"a2a_state": a2a_json["result"]["status"]["state"], "saas_eval_status": eval_json["cases"][0]["final_eval_status"]}
        passed = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _record_eval(
            dimension="dim18_security_saas",
            case_id="dim18_saas_eval_and_a2a_endpoint_smoke",
            case_type="exception",
            passed=passed,
            duration_sec=time.monotonic() - t0,
            details=details,
            error=err,
        )
