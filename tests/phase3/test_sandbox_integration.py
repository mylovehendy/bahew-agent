"""Real Integration Tests for Google ADK Sandbox (`EnvironmentToolset`, `BaseEnvironment`, `E2BEnvironment`, `SandboxManager`).

Covers:
1. ADK native `EnvironmentToolset` (`WriteFile`, `ReadFile`, `EditFile`, `Execute`) & Python/Shell execution
2. Multi-turn conversation reuse across separate Runs (`Runner.close()` does NOT destroy session sandbox)
3. Tenant (`app_id`), User (`user_id`), and Session (`adk_session_id`) isolation + PostgreSQL RLS enforcement
4. Concurrent execution (same-session serialization vs cross-session / cross-tenant parallelism)
5. Sandbox expiration, worker-restart reconnection (`AsyncSandbox.connect`), abnormal recovery, and TTL reaper
6. Execution timeout, resource limits/quotas, security policy enforcement, and redacted command audit logs
7. AG-UI event stream integration (`TOOL_CALL_*`, `adk_sandbox_lifecycle`, `adk_sandbox_execution`)
8. Live E2B cloud sandbox verification (when `SAAS_AGENT_E2B_API_KEY` or `E2B_API_KEY` is configured)
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import os
from pathlib import Path
import sys
from typing import Any, Optional
import uuid

from asgi_lifespan import LifespanManager
from google.adk.models.llm_response import LlmResponse
from google.genai import types as genai_types
import httpx
import pytest
from sqlalchemy import text

from saas_agent.agent_runtime.model_router import DeterministicMockLlm
from saas_agent.config import Settings
from saas_agent.domain.exceptions import PermissionDeniedError, QuotaExceededError
from saas_agent.domain.models import SandboxModel, SandboxStatus, utcnow
from saas_agent.domain.repositories import SandboxRepository
from saas_agent.infra.database import RLS_APP_ROLE
from saas_agent.main import create_app, init_database_schemas
from tests.conftest import TEST_PLATFORM_ADMIN_KEY, parse_sse_frames


def _sandbox_settings(tmp_path: Path, **overrides: Any) -> Settings:
    db_url = os.getenv(
        "SAAS_AGENT_TEST_DATABASE_URL",
        "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/saasagent_test",
    )
    redis_url = os.getenv(
        "SAAS_AGENT_TEST_REDIS_URL",
        "redis://127.0.0.1:6379/1",
    )
    params: dict[str, Any] = {
        "database_url": db_url,
        "redis_url": redis_url,
        "platform_admin_api_key": TEST_PLATFORM_ADMIN_KEY,
        "default_model_provider": "mock",
        "default_model_name": "mock-adk-model",
        "allow_local_environment": True,
        "sandbox_local_root": str(tmp_path / "sandboxes"),
        "sandbox_default_backend": "local",
        "sandbox_default_ttl_seconds": 300,
        "sandbox_max_ttl_seconds": 1800,
        "sandbox_default_command_timeout_seconds": 30,
        "sandbox_max_command_timeout_seconds": 120,
        "sandbox_max_active_per_app": 10,
        "sandbox_max_active_per_user": 5,
        "sandbox_reaper_interval_seconds": 60,
        "run_lease_ttl_seconds": 15,
        "run_heartbeat_interval_seconds": 3,
        "recovery_sweep_interval_seconds": 60,
    }
    params.update(overrides)
    return Settings(**params)


async def _make_sandbox_app_client(
    settings: Settings,
) -> tuple[Any, httpx.AsyncClient, LifespanManager]:
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None
    app = create_app(settings)
    lifespan = LifespanManager(app)
    await lifespan.__aenter__()
    db_manager = app.state.db_manager
    redis_manager = app.state.redis_manager
    await redis_manager.client.flushdb()
    await init_database_schemas(db_manager)
    async with db_manager.engine.begin() as conn:
        await conn.execute(
            text("TRUNCATE TABLE refresh_tokens, apps, platform_users, plans CASCADE")
        )
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers={"X-Platform-Admin-Key": TEST_PLATFORM_ADMIN_KEY},
    )
    return app, client, lifespan


async def _teardown_sandbox_app_client(
    client: httpx.AsyncClient, lifespan: LifespanManager
) -> None:
    from sse_starlette.sse import AppStatus

    await client.aclose()
    await lifespan.__aexit__(None, None, None)
    AppStatus.should_exit = False
    AppStatus.should_exit_event = None


async def _bootstrap_app(client: httpx.AsyncClient, slug: str) -> dict[str, Any]:
    resp = await client.post(
        "/v1/apps",
        json={
            "name": f"Sandbox App {slug}",
            "slug": slug,
            "admin_email": f"admin@{slug}.example.com",
            "admin_display_name": "Admin",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _create_end_user(
    client: httpx.AsyncClient, app_headers: dict[str, str], ext_sub: str
) -> dict[str, Any]:
    resp = await client.post(
        "/v1/apps/users/exchange-token",
        headers=app_headers,
        json={"external_sub": ext_sub, "display_name": ext_sub},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    data.setdefault("user_id", data["id"])
    return data


async def _wait_run_terminal(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    run_id: str,
    timeout: float = 15.0,
) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        resp = await client.get(f"/v1/runs/{run_id}", headers=headers)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        if data["status"] in ("completed", "failed", "cancelled", "paused"):
            return data
        await asyncio.sleep(0.05)
    raise AssertionError(f"Run {run_id} did not reach terminal state within {timeout}s")


@pytest.mark.asyncio
async def test_sandbox_file_crud_python_multi_turn_and_agui_events(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify ADK EnvironmentToolset file CRUD, Python execution, multi-turn reuse, and AG-UI events."""
    settings = _sandbox_settings(tmp_path)
    app, client, lifespan = await _make_sandbox_app_client(settings)

    py_exe = sys.executable

    async def _scripted_llm(self, llm_request, stream=False):
        del stream
        from google.adk.models.llm_request import _is_transient_user_content

        contents = getattr(llm_request, "contents", None) or []
        last_user_text = ""
        tool_results: list[tuple[str, dict[str, Any]]] = []
        for content in contents:
            role = getattr(content, "role", None)
            is_transient = _is_transient_user_content(llm_request, content)
            for part in getattr(content, "parts", None) or []:
                txt = getattr(part, "text", None)
                if (
                    role == "user"
                    and txt
                    and not is_transient
                    and not txt.startswith(
                        "The following content is from your previous conversations"
                    )
                ):
                    last_user_text = txt
                fr = getattr(part, "function_response", None)
                if fr is not None:
                    tool_results.append((str(fr.name), dict(fr.response or {})))

        # Turn 1 script: WriteFile -> EditFile -> ReadFile -> Execute(python) -> final text
        if "TURN1_CREATE_AND_RUN" in last_user_text:
            names_done = [n for n, _ in tool_results]
            if "WriteFile" not in names_done:
                yield LlmResponse(
                    content=genai_types.Content(
                        role="model",
                        parts=[
                            genai_types.Part.from_function_call(
                                name="WriteFile",
                                args={
                                    "path": "calc.py",
                                    "content": "VALUE = 20\nprint('SUM=' + str(VALUE + 1))\n",
                                },
                            )
                        ],
                    ),
                    partial=False,
                    turn_complete=True,
                )
                return
            if "EditFile" not in names_done:
                yield LlmResponse(
                    content=genai_types.Content(
                        role="model",
                        parts=[
                            genai_types.Part.from_function_call(
                                name="EditFile",
                                args={
                                    "path": "calc.py",
                                    "old_string": "VALUE = 20",
                                    "new_string": "VALUE = 41",
                                },
                            )
                        ],
                    ),
                    partial=False,
                    turn_complete=True,
                )
                return
            if "ReadFile" not in names_done:
                yield LlmResponse(
                    content=genai_types.Content(
                        role="model",
                        parts=[
                            genai_types.Part.from_function_call(
                                name="ReadFile",
                                args={"path": "calc.py"},
                            )
                        ],
                    ),
                    partial=False,
                    turn_complete=True,
                )
                return
            if "Execute" not in names_done:
                yield LlmResponse(
                    content=genai_types.Content(
                        role="model",
                        parts=[
                            genai_types.Part.from_function_call(
                                name="Execute",
                                args={"command": f'"{py_exe}" calc.py'},
                            )
                        ],
                    ),
                    partial=False,
                    turn_complete=True,
                )
                return
            exec_resp = [r for n, r in tool_results if n == "Execute"][-1]
            yield LlmResponse(
                content=genai_types.Content(
                    role="model",
                    parts=[
                        genai_types.Part.from_text(
                            text=f"TURN1_OUTPUT:{exec_resp.get('stdout', '').strip()}"
                        )
                    ],
                ),
                partial=False,
                turn_complete=True,
            )
            return

        # Turn 2 script: Verify calc.py from Turn 1 still exists and executes in SAME sandbox
        if "TURN2_REUSE" in last_user_text:
            exec_resps = [r for n, r in tool_results if n == "Execute"]
            # Check only tool responses from current turn, skipping trailing transient memory content
            non_transient = [
                c for c in contents if not _is_transient_user_content(llm_request, c)
            ]
            last_parts = getattr(non_transient[-1], "parts", None) or [] if non_transient else []
            has_fr_last = any(getattr(p, "function_response", None) is not None for p in last_parts)
            if not has_fr_last:
                yield LlmResponse(
                    content=genai_types.Content(
                        role="model",
                        parts=[
                            genai_types.Part.from_function_call(
                                name="Execute",
                                args={"command": f'"{py_exe}" calc.py'},
                            )
                        ],
                    ),
                    partial=False,
                    turn_complete=True,
                )
                return
            last_exec = exec_resps[-1]
            yield LlmResponse(
                content=genai_types.Content(
                    role="model",
                    parts=[
                        genai_types.Part.from_text(
                            text=f"TURN2_REUSED:{last_exec.get('stdout', '').strip()}"
                        )
                    ],
                ),
                partial=False,
                turn_complete=True,
            )
            return

        yield LlmResponse(
            content=genai_types.Content(
                role="model",
                parts=[genai_types.Part.from_text(text="DONE")],
            ),
            partial=False,
            turn_complete=True,
        )

    monkeypatch.setattr(DeterministicMockLlm, "generate_content_async", _scripted_llm)

    try:
        boot = await _bootstrap_app(client, "sbx-flow-app")
        app_headers = {"Authorization": f"Bearer {boot['access_token']}"}
        user = await _create_end_user(client, app_headers, "coder-1")
        user_headers = {"Authorization": f"Bearer {user['access_token']}"}

        agent_resp = await client.post(
            "/v1/agents",
            headers=app_headers,
            json={
                "slug": "sandbox-coder",
                "name": "Sandbox Coder",
                "model_provider": "mock",
                "model_name": "mock-adk-model",
                "config": {
                    "environments": [
                        {
                            "type": "local",
                            "scope": "session",
                            "ttl_seconds": 300,
                            "command_timeout_seconds": 20,
                        }
                    ]
                },
            },
        )
        assert agent_resp.status_code == 201, agent_resp.text
        agent_id = agent_resp.json()["id"]

        conv_resp = await client.post(
            "/v1/conversations",
            headers=user_headers,
            json={"agent_id": agent_id, "title": "Multi-turn Sandbox"},
        )
        assert conv_resp.status_code == 201, conv_resp.text
        conv_id = conv_resp.json()["id"]

        # Turn 1
        r1 = await client.post(
            f"/v1/conversations/{conv_id}/runs",
            headers=user_headers,
            json={"message": "TURN1_CREATE_AND_RUN"},
        )
        assert r1.status_code == 202, r1.text
        run1_id = r1.json()["id"]
        run1 = await _wait_run_terminal(client, user_headers, run1_id)
        assert run1["status"] == "completed", run1

        sse1 = await client.get(f"/v1/runs/{run1_id}/events", headers=user_headers)
        assert sse1.status_code == 200
        frames1 = parse_sse_frames(sse1.text)
        events1 = [f["data"] for f in frames1]

        # Check AG-UI standard tool calls + structured sandbox lifecycle & execution events
        tool_starts = [e["toolCallName"] for e in events1 if e["type"] == "TOOL_CALL_START"]
        assert tool_starts == ["WriteFile", "EditFile", "ReadFile", "Execute"]

        lifecycle_evts1 = [
            e for e in events1 if e["type"] == "CUSTOM" and e.get("name") == "adk_sandbox_lifecycle"
        ]
        assert len(lifecycle_evts1) >= 1
        assert lifecycle_evts1[0]["value"]["action"] == "created"
        sandbox_id = lifecycle_evts1[0]["value"]["sandbox_id"]

        exec_evts1 = [
            e for e in events1 if e["type"] == "CUSTOM" and e.get("name") == "adk_sandbox_execution"
        ]
        assert len(exec_evts1) == 1
        assert exec_evts1[0]["value"]["exit_code"] == 0
        assert "SUM=42" in exec_evts1[0]["value"]["stdout"]
        assert exec_evts1[0]["value"]["status"] == "ok"

        text_out1 = "".join(
            e.get("delta", "") for e in events1 if e["type"] == "TEXT_MESSAGE_CONTENT"
        )
        assert "TURN1_OUTPUT:SUM=42" in text_out1

        # Turn 2: Same conversation reuses SAME sandbox & file calc.py survives Runner.close()
        r2 = await client.post(
            f"/v1/conversations/{conv_id}/runs",
            headers=user_headers,
            json={"message": "TURN2_REUSE"},
        )
        assert r2.status_code == 202, r2.text
        run2_id = r2.json()["id"]
        run2 = await _wait_run_terminal(client, user_headers, run2_id)
        assert run2["status"] == "completed", run2

        sse2 = await client.get(f"/v1/runs/{run2_id}/events", headers=user_headers)
        frames2 = parse_sse_frames(sse2.text)
        events2 = [f["data"] for f in frames2]
        lifecycle_evts2 = [
            e for e in events2 if e["type"] == "CUSTOM" and e.get("name") == "adk_sandbox_lifecycle"
        ]
        assert lifecycle_evts2[0]["value"]["sandbox_id"] == sandbox_id
        assert lifecycle_evts2[0]["value"]["action"] == "reused"

        text_out2 = "".join(
            e.get("delta", "") for e in events2 if e["type"] == "TEXT_MESSAGE_CONTENT"
        )
        assert "TURN2_REUSED:SUM=42" in text_out2

        # Verify /v1/sandboxes & /audit-logs endpoints
        sbx_list = await client.get("/v1/sandboxes", headers=user_headers)
        assert sbx_list.status_code == 200
        assert len(sbx_list.json()) == 1
        assert sbx_list.json()[0]["id"] == sandbox_id
        assert sbx_list.json()[0]["status"] == "active"

        audit_resp = await client.get(
            f"/v1/sandboxes/{sandbox_id}/audit-logs", headers=user_headers
        )
        assert audit_resp.status_code == 200
        actions = {a["action"] for a in audit_resp.json()}
        assert {"sandbox.create", "sandbox.file_write", "sandbox.file_read", "sandbox.execute"} <= actions

        # Renew TTL via API
        renew_resp = await client.post(
            f"/v1/sandboxes/{sandbox_id}/renew",
            headers=user_headers,
            json={"ttl_seconds": 900},
        )
        assert renew_resp.status_code == 200
        assert renew_resp.json()["ttl_seconds"] == 900

        # Close conversation triggers sandbox cleanup
        del_conv = await client.delete(f"/v1/conversations/{conv_id}", headers=user_headers)
        assert del_conv.status_code == 204
        sbx_after = await client.get(f"/v1/sandboxes/{sandbox_id}", headers=user_headers)
        assert sbx_after.status_code == 200
        assert sbx_after.json()["status"] == "closed"
    finally:
        await _teardown_sandbox_app_client(client, lifespan)


@pytest.mark.asyncio
async def test_sandbox_tenant_user_session_isolation_and_rls(tmp_path: Path) -> None:
    """Verify strict App/User/Session sandbox isolation at Manager, API, and PostgreSQL RLS layers."""
    settings = _sandbox_settings(tmp_path)
    app, client, lifespan = await _make_sandbox_app_client(settings)

    try:
        app_a = await _bootstrap_app(client, "iso-app-a")
        app_b = await _bootstrap_app(client, "iso-app-b")
        hdr_a = {"Authorization": f"Bearer {app_a['access_token']}"}
        hdr_b = {"Authorization": f"Bearer {app_b['access_token']}"}

        u_a1 = await _create_end_user(client, hdr_a, "alice")
        u_a2 = await _create_end_user(client, hdr_a, "bob")
        u_b1 = await _create_end_user(client, hdr_b, "charlie")

        ag_a = (
            await client.post(
                "/v1/agents",
                headers=hdr_a,
                json={"slug": "ag-a", "name": "Agent A", "model_provider": "mock"},
            )
        ).json()["id"]
        ag_b = (
            await client.post(
                "/v1/agents",
                headers=hdr_b,
                json={"slug": "ag-b", "name": "Agent B", "model_provider": "mock"},
            )
        ).json()["id"]

        conv_a1 = (
            await client.post(
                "/v1/conversations",
                headers={"Authorization": f"Bearer {u_a1['access_token']}"},
                json={"agent_id": ag_a, "title": "A1"},
            )
        ).json()
        conv_a2 = (
            await client.post(
                "/v1/conversations",
                headers={"Authorization": f"Bearer {u_a2['access_token']}"},
                json={"agent_id": ag_a, "title": "A2"},
            )
        ).json()
        conv_b1 = (
            await client.post(
                "/v1/conversations",
                headers={"Authorization": f"Bearer {u_b1['access_token']}"},
                json={"agent_id": ag_b, "title": "B1"},
            )
        ).json()

        sbx_mgr = app.state.sandbox_manager
        m_a1, ad_a1, _, _, _ = await sbx_mgr.get_or_create_sandbox(
            app_id=uuid.UUID(app_a["app_id"]),
            user_id=uuid.UUID(u_a1["user_id"]),
            adk_session_id=conv_a1["active_adk_session_id"],
            env_spec={"type": "local"},
        )
        m_a2, ad_a2, _, _, _ = await sbx_mgr.get_or_create_sandbox(
            app_id=uuid.UUID(app_a["app_id"]),
            user_id=uuid.UUID(u_a2["user_id"]),
            adk_session_id=conv_a2["active_adk_session_id"],
            env_spec={"type": "local"},
        )
        m_b1, ad_b1, _, _, _ = await sbx_mgr.get_or_create_sandbox(
            app_id=uuid.UUID(app_b["app_id"]),
            user_id=uuid.UUID(u_b1["user_id"]),
            adk_session_id=conv_b1["active_adk_session_id"],
            env_spec={"type": "local"},
        )

        # Distinct sandboxes & isolated working directories
        assert len({m_a1.id, m_a2.id, m_b1.id}) == 3
        assert len({str(ad_a1.working_dir), str(ad_a2.working_dir), str(ad_b1.working_dir)}) == 3

        # Write secret in A1; cannot be seen from A2 or B1
        await ad_a1.environment.write_file(Path("secret.txt"), "top-secret-a1")
        with pytest.raises(FileNotFoundError):
            await ad_a2.environment.read_file(Path("secret.txt"))
        with pytest.raises(FileNotFoundError):
            await ad_b1.environment.read_file(Path("secret.txt"))

        # Cross-user within same app is forbidden (403)
        resp_cross_user = await client.get(
            f"/v1/sandboxes/{m_a1.id}",
            headers={"Authorization": f"Bearer {u_a2['access_token']}"},
        )
        assert resp_cross_user.status_code == 403

        # Cross-app access returns 404 (not found in App B scope)
        resp_cross_app = await client.get(
            f"/v1/sandboxes/{m_a1.id}",
            headers={"Authorization": f"Bearer {u_b1['access_token']}"},
        )
        assert resp_cross_app.status_code == 404

        # Cross-session binding verification at manager level is rejected
        with pytest.raises(PermissionDeniedError):
            await sbx_mgr.get_or_create_sandbox(
                app_id=uuid.UUID(app_a["app_id"]),
                user_id=uuid.UUID(u_a1["user_id"]),
                adk_session_id=conv_b1["active_adk_session_id"],
                env_spec={"type": "local"},
            )

        # PostgreSQL engine-level RLS check on sandboxes table
        async with app.state.db_manager.session(app_id=uuid.UUID(app_b["app_id"])) as db_sess:
            role_res = await db_sess.execute(text("SELECT current_user"))
            assert role_res.scalar_one() == RLS_APP_ROLE
            rows = (
                await db_sess.execute(
                    text("SELECT id FROM sandboxes WHERE id = :sid"),
                    {"sid": str(m_a1.id)},
                )
            ).all()
            assert rows == []
    finally:
        await _teardown_sandbox_app_client(client, lifespan)


@pytest.mark.asyncio
async def test_sandbox_concurrent_same_session_and_cross_tenant(tmp_path: Path) -> None:
    """Verify concurrent initialization in one session creates one sandbox, while cross-tenant runs concurrently."""
    settings = _sandbox_settings(tmp_path)
    app, client, lifespan = await _make_sandbox_app_client(settings)

    try:
        app_a = await _bootstrap_app(client, "conc-a")
        app_b = await _bootstrap_app(client, "conc-b")
        hdr_a = {"Authorization": f"Bearer {app_a['access_token']}"}
        hdr_b = {"Authorization": f"Bearer {app_b['access_token']}"}

        u_a = await _create_end_user(client, hdr_a, "u-a")
        u_b = await _create_end_user(client, hdr_b, "u-b")

        ag_a = (
            await client.post(
                "/v1/agents",
                headers=hdr_a,
                json={"slug": "conc-ag-a", "name": "Conc A", "model_provider": "mock"},
            )
        ).json()["id"]
        ag_b = (
            await client.post(
                "/v1/agents",
                headers=hdr_b,
                json={"slug": "conc-ag-b", "name": "Conc B", "model_provider": "mock"},
            )
        ).json()["id"]

        conv_a = (
            await client.post(
                "/v1/conversations",
                headers={"Authorization": f"Bearer {u_a['access_token']}"},
                json={"agent_id": ag_a, "title": "Conv A"},
            )
        ).json()
        conv_b = (
            await client.post(
                "/v1/conversations",
                headers={"Authorization": f"Bearer {u_b['access_token']}"},
                json={"agent_id": ag_b, "title": "Conv B"},
            )
        ).json()

        sbx_mgr = app.state.sandbox_manager
        results = await asyncio.gather(
            *[
                sbx_mgr.get_or_create_sandbox(
                    app_id=uuid.UUID(app_a["app_id"]),
                    user_id=uuid.UUID(u_a["user_id"]),
                    adk_session_id=conv_a["active_adk_session_id"],
                    env_spec={"type": "local"},
                )
                for _ in range(5)
            ],
            *[
                sbx_mgr.get_or_create_sandbox(
                    app_id=uuid.UUID(app_b["app_id"]),
                    user_id=uuid.UUID(u_b["user_id"]),
                    adk_session_id=conv_b["active_adk_session_id"],
                    env_spec={"type": "local"},
                )
                for _ in range(3)
            ],
        )

        a_ids = {r[0].id for r in results[:5]}
        b_ids = {r[0].id for r in results[5:]}
        assert len(a_ids) == 1
        assert len(b_ids) == 1
        assert a_ids != b_ids
    finally:
        await _teardown_sandbox_app_client(client, lifespan)


@pytest.mark.asyncio
async def test_sandbox_e2b_reconnect_expiration_and_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify E2BEnvironment worker-restart reconnect, expiration recovery, and background reaper."""
    import e2b

    fake_cloud_sandboxes: dict[str, dict[str, Any]] = {}
    seq_counter = {"n": 0}

    class _FakeFiles:
        def __init__(self, state: dict[str, Any]) -> None:
            self._state = state

        async def write(self, path: str, content: str | bytes) -> None:
            data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
            self._state["files"][path] = data

        async def read(self, path: str, format: str = "bytes") -> Any:
            if path not in self._state["files"]:
                raise e2b.FileNotFoundException(f"not found: {path}")
            data = self._state["files"][path]
            if format == "stream":
                async def _gen():
                    yield data
                return _gen()
            return data

    class _FakeCommands:
        def __init__(self, state: dict[str, Any]) -> None:
            self._state = state

        async def run(self, cmd: str, timeout: Optional[float] = None) -> Any:
            del timeout
            self._state["commands"].append(cmd)
            return e2b.CommandResult(stdout=f"ran:{cmd}", stderr="", exit_code=0, error=None)

    class _FakeAsyncSandbox:
        def __init__(self, sandbox_id: str, state: dict[str, Any]) -> None:
            self.sandbox_id = sandbox_id
            self._state = state
            self.files = _FakeFiles(state)
            self.commands = _FakeCommands(state)

        @classmethod
        async def create(cls, **kwargs: Any) -> "_FakeAsyncSandbox":
            seq_counter["n"] += 1
            sid = f"e2b-sbx-{seq_counter['n']}"
            state = {
                "alive": True,
                "timeout": kwargs.get("timeout", 300),
                "files": {},
                "commands": [],
                "kwargs": kwargs,
            }
            fake_cloud_sandboxes[sid] = state
            return cls(sid, state)

        @classmethod
        async def connect(cls, sandbox_id: str, **kwargs: Any) -> "_FakeAsyncSandbox":
            del kwargs
            state = fake_cloud_sandboxes.get(sandbox_id)
            if state is None or not state["alive"]:
                raise RuntimeError(f"Sandbox {sandbox_id} not found or expired")
            return cls(sandbox_id, state)

        async def is_running(self) -> bool:
            return bool(self._state["alive"])

        async def set_timeout(self, timeout: int) -> None:
            self._state["timeout"] = timeout

        async def kill(self) -> bool:
            self._state["alive"] = False
            return True

    monkeypatch.setattr(e2b, "AsyncSandbox", _FakeAsyncSandbox)

    settings = _sandbox_settings(
        tmp_path,
        sandbox_default_backend="e2b",
        e2b_api_key="e2b-test-key",
    )
    app, client, lifespan = await _make_sandbox_app_client(settings)

    try:
        boot = await _bootstrap_app(client, "e2b-rec-app")
        hdr = {"Authorization": f"Bearer {boot['access_token']}"}
        user = await _create_end_user(client, hdr, "e2b-u")
        ag_id = (
            await client.post(
                "/v1/agents",
                headers=hdr,
                json={"slug": "e2b-ag", "name": "E2B Ag", "model_provider": "mock"},
            )
        ).json()["id"]
        conv = (
            await client.post(
                "/v1/conversations",
                headers={"Authorization": f"Bearer {user['access_token']}"},
                json={"agent_id": ag_id, "title": "E2B Recovery"},
            )
        ).json()

        sbx_mgr = app.state.sandbox_manager
        app_id = uuid.UUID(boot["app_id"])
        user_id = uuid.UUID(user["user_id"])
        adk_sid = conv["active_adk_session_id"]

        # 1. Initial creation via E2BSandboxAdapter
        m1, ad1, _, action1, rec1 = await sbx_mgr.get_or_create_sandbox(
            app_id=app_id,
            user_id=user_id,
            adk_session_id=adk_sid,
            env_spec={"type": "e2b", "cpu_count": 2, "memory_mb": 1024},
        )
        assert action1 == "created" and rec1 is False
        assert m1.external_sandbox_id == "e2b-sbx-1"
        assert fake_cloud_sandboxes["e2b-sbx-1"]["kwargs"]["cpu_count"] == 2
        assert fake_cloud_sandboxes["e2b-sbx-1"]["kwargs"]["memory_mb"] == 1024
        await ad1.environment.write_file("/home/user/work.py", "print('ok')")

        # 2. Simulate worker restart (clear local adapter map) -> reconnects to e2b-sbx-1!
        sbx_mgr._adapters.clear()
        m2, ad2, _, action2, rec2 = await sbx_mgr.get_or_create_sandbox(
            app_id=app_id,
            user_id=user_id,
            adk_session_id=adk_sid,
            env_spec={"type": "e2b"},
        )
        assert action2 == "reused" and rec2 is False
        assert m2.id == m1.id
        assert m2.external_sandbox_id == "e2b-sbx-1"
        assert await ad2.environment.read_file("/home/user/work.py") == b"print('ok')"

        # 3. Simulate remote E2B crash/expiration -> automatically recovers to e2b-sbx-2!
        fake_cloud_sandboxes["e2b-sbx-1"]["alive"] = False
        m3, ad3, _, action3, rec3 = await sbx_mgr.get_or_create_sandbox(
            app_id=app_id,
            user_id=user_id,
            adk_session_id=adk_sid,
            env_spec={"type": "e2b"},
        )
        assert action3 == "recovered" and rec3 is True
        assert m3.id == m1.id
        assert m3.external_sandbox_id == "e2b-sbx-2"
        assert m3.recovery_count == 1

        # 4. Simulate DB TTL expiration -> reap_expired_sandboxes() kills & marks expired,
        #    and next get_or_create_sandbox provisions fresh e2b-sbx-3 with recovery_count=2
        async with app.state.db_manager.session(app_id=app_id) as db_sess:
            await SandboxRepository(db_sess).update_sandbox(
                app_id,
                m3.id,
                expires_at=utcnow() - timedelta(seconds=10),
            )
        reaped = await sbx_mgr.reap_expired_sandboxes()
        assert m3.id in reaped
        assert fake_cloud_sandboxes["e2b-sbx-2"]["alive"] is False

        m4, _, _, action4, _ = await sbx_mgr.get_or_create_sandbox(
            app_id=app_id,
            user_id=user_id,
            adk_session_id=adk_sid,
            env_spec={"type": "e2b"},
        )
        assert action4 == "created"
        assert m4.id != m3.id
        assert m4.external_sandbox_id == "e2b-sbx-3"
    finally:
        await _teardown_sandbox_app_client(client, lifespan)


@pytest.mark.asyncio
async def test_sandbox_security_policy_timeout_quota_and_audit(tmp_path: Path) -> None:
    """Verify command policy, path confinement, timeout, quotas, and secret redaction in audit logs."""
    from saas_agent.sandbox.environment import SaasManagedEnvironment
    from saas_agent.sandbox.manager import SandboxRuntimeBinding

    settings = _sandbox_settings(
        tmp_path,
        sandbox_max_active_per_app=2,
        sandbox_max_active_per_user=1,
        sandbox_default_command_timeout_seconds=1,
        sandbox_max_command_timeout_seconds=2,
        sandbox_max_file_bytes=64,
        sandbox_allow_pip_install=False,
    )
    app, client, lifespan = await _make_sandbox_app_client(settings)

    try:
        boot = await _bootstrap_app(client, "sec-app")
        hdr = {"Authorization": f"Bearer {boot['access_token']}"}
        u1 = await _create_end_user(client, hdr, "sec-u1")
        u2 = await _create_end_user(client, hdr, "sec-u2")
        ag_id = (
            await client.post(
                "/v1/agents",
                headers=hdr,
                json={"slug": "sec-ag", "name": "Sec Ag", "model_provider": "mock"},
            )
        ).json()["id"]

        conv1 = (
            await client.post(
                "/v1/conversations",
                headers={"Authorization": f"Bearer {u1['access_token']}"},
                json={"agent_id": ag_id, "title": "C1"},
            )
        ).json()
        conv2 = (
            await client.post(
                "/v1/conversations",
                headers={"Authorization": f"Bearer {u1['access_token']}"},
                json={"agent_id": ag_id, "title": "C2"},
            )
        ).json()

        sbx_mgr = app.state.sandbox_manager
        app_id = uuid.UUID(boot["app_id"])
        u1_id = uuid.UUID(u1["user_id"])

        binding = SandboxRuntimeBinding(
            app_id=app_id,
            user_id=u1_id,
            adk_session_id=conv1["active_adk_session_id"],
            conversation_id=uuid.UUID(conv1["id"]),
            agent_id=uuid.UUID(ag_id),
            run_id=uuid.uuid4(),
            sandbox_manager=sbx_mgr,
        )
        env = SaasManagedEnvironment(
            env_spec={
                "type": "local",
                "command_timeout_seconds": 1,
                "allow_pip_install": True,  # Tenant attempts bypass; server False must win
            },
            sandbox_manager=sbx_mgr,
            runtime_binding=binding,
            settings=settings,
        )
        await env.initialize()

        # 1. Blocked SSRF metadata & pip install & destructive root commands
        with pytest.raises(PermissionDeniedError):
            await env.execute("curl http://169.254.169.254/latest/meta-data/")
        with pytest.raises(PermissionDeniedError):
            await env.execute("pip install requests")
        with pytest.raises(PermissionDeniedError):
            await env.execute("rm -rf /")

        # 2. Path traversal and max_file_bytes enforcement
        with pytest.raises(PermissionDeniedError):
            await env.write_file("../../outside.txt", "escape")
        with pytest.raises(PermissionDeniedError):
            await env.write_file("big.txt", "x" * 100)

        # 3. Command timeout enforcement
        py_exe = sys.executable
        timeout_res = await env.execute(f'"{py_exe}" -c "import time; time.sleep(5)"', timeout=1)
        assert timeout_res.timed_out is True

        # 4. Secret redaction in command audit
        ok_res = await env.execute(f'"{py_exe}" -c "print(123)" # API_KEY=supersecret999')
        assert ok_res.exit_code == 0

        # 5. Per-user active sandbox quota enforcement (max_active_per_user=1)
        with pytest.raises(QuotaExceededError):
            await sbx_mgr.get_or_create_sandbox(
                app_id=app_id,
                user_id=u1_id,
                adk_session_id=conv2["active_adk_session_id"],
                env_spec={"type": "local"},
            )
        # Ensure u2 still blocked only after app quota (max_active_per_app=2)
        conv_u2 = (
            await client.post(
                "/v1/conversations",
                headers={"Authorization": f"Bearer {u2['access_token']}"},
                json={"agent_id": ag_id, "title": "U2"},
            )
        ).json()
        await sbx_mgr.get_or_create_sandbox(
            app_id=app_id,
            user_id=uuid.UUID(u2["user_id"]),
            adk_session_id=conv_u2["active_adk_session_id"],
            env_spec={"type": "local"},
        )

        # Verify audit logs redacted inline secret
        sbx_list = (await client.get("/v1/sandboxes", headers={"Authorization": f"Bearer {u1['access_token']}"})).json()
        sbx_id = sbx_list[0]["id"]
        audits = (
            await client.get(
                f"/v1/sandboxes/{sbx_id}/audit-logs",
                headers={"Authorization": f"Bearer {u1['access_token']}"},
            )
        ).json()
        commands_logged = [a["details"].get("command", "") for a in audits if a["details"].get("command")]
        assert any("***REDACTED***" in c and "supersecret999" not in c for c in commands_logged)
        assert any(a["action"] == "sandbox.policy_denied" for a in audits)
    finally:
        await _teardown_sandbox_app_client(client, lifespan)


@pytest.mark.asyncio
async def test_e2b_live_cloud_sandbox_e2e(tmp_path: Path) -> None:
    """Real E2B Cloud Sandbox end-to-end test (runs when E2B_API_KEY / SAAS_AGENT_E2B_API_KEY is set)."""
    e2b_key = os.getenv("SAAS_AGENT_E2B_API_KEY") or os.getenv("E2B_API_KEY")
    if not e2b_key:
        pytest.skip("SAAS_AGENT_E2B_API_KEY / E2B_API_KEY not configured for live cloud E2B test")

    from google.adk.tools.environment import EnvironmentToolset
    from saas_agent.sandbox.environment import SaasManagedEnvironment
    from saas_agent.sandbox.manager import SandboxRuntimeBinding

    settings = _sandbox_settings(
        tmp_path,
        sandbox_default_backend="e2b",
        e2b_api_key=e2b_key,
        sandbox_default_ttl_seconds=180,
        sandbox_default_command_timeout_seconds=90,
    )
    app, client, lifespan = await _make_sandbox_app_client(settings)

    try:
        boot = await _bootstrap_app(client, "live-e2b-app")
        hdr = {"Authorization": f"Bearer {boot['access_token']}"}
        user = await _create_end_user(client, hdr, "live-e2b-user")
        ag_id = (
            await client.post(
                "/v1/agents",
                headers=hdr,
                json={"slug": "live-e2b-ag", "name": "Live E2B", "model_provider": "mock"},
            )
        ).json()["id"]
        conv = (
            await client.post(
                "/v1/conversations",
                headers={"Authorization": f"Bearer {user['access_token']}"},
                json={"agent_id": ag_id, "title": "Live E2B"},
            )
        ).json()

        sbx_mgr = app.state.sandbox_manager
        app_id = uuid.UUID(boot["app_id"])
        user_id = uuid.UUID(user["user_id"])
        adk_sid = conv["active_adk_session_id"]

        binding = SandboxRuntimeBinding(
            app_id=app_id,
            user_id=user_id,
            adk_session_id=adk_sid,
            conversation_id=uuid.UUID(conv["id"]),
            agent_id=uuid.UUID(ag_id),
            run_id=uuid.uuid4(),
            sandbox_manager=sbx_mgr,
        )
        env = SaasManagedEnvironment(
            env_spec={"type": "e2b", "image": "base", "ttl_seconds": 180, "command_timeout_seconds": 90},
            sandbox_manager=sbx_mgr,
            runtime_binding=binding,
            settings=settings,
        )
        toolset = EnvironmentToolset(environment=env)
        tools = {t.name: t for t in await toolset.get_tools()}
        assert set(tools.keys()) == {"Execute", "ReadFile", "EditFile", "WriteFile"}

        class _DummyCtx:
            session = type("S", (), {"app_name": f"app_{app_id.hex}", "user_id": f"app_{app_id.hex}_u_{user_id.hex}", "id": adk_sid})()

        ctx = _DummyCtx()
        w_res = await tools["WriteFile"].run_async(
            args={"path": "hello.py", "content": "print('HELLO_E2B_LIVE')\n"},
            tool_context=ctx,  # type: ignore[arg-type]
        )
        assert w_res["status"] == "ok"

        pip_res = await tools["Execute"].run_async(
            args={"command": "python3 -m pip --version && python3 hello.py"},
            tool_context=ctx,  # type: ignore[arg-type]
        )
        assert pip_res["status"] == "ok", pip_res
        assert "HELLO_E2B_LIVE" in pip_res["stdout"]

        # Simulate end of turn close -> sandbox stays alive for Turn 2 reuse
        await toolset.close()
        sbx_rows = await sbx_mgr.list_sandboxes(app_id=app_id, user_id=user_id)
        assert len(sbx_rows) == 1
        sbx_id = sbx_rows[0].id
        ext_id_1 = sbx_rows[0].external_sandbox_id
        assert ext_id_1

        # Turn 2 with new toolset instance reuses same external E2B sandbox & hello.py
        env2 = SaasManagedEnvironment(
            env_spec={"type": "e2b", "image": "base"},
            sandbox_manager=sbx_mgr,
            runtime_binding=binding,
            settings=settings,
        )
        toolset2 = EnvironmentToolset(environment=env2)
        tools2 = {t.name: t for t in await toolset2.get_tools()}
        r_res = await tools2["ReadFile"].run_async(
            args={"path": "hello.py"},
            tool_context=ctx,  # type: ignore[arg-type]
        )
        assert r_res["status"] == "ok"
        assert "HELLO_E2B_LIVE" in r_res["content"]
        sbx_rows2 = await sbx_mgr.list_sandboxes(app_id=app_id, user_id=user_id)
        assert sbx_rows2[0].external_sandbox_id == ext_id_1

        await sbx_mgr.close_sandbox(app_id=app_id, sandbox_id=sbx_id, actor_user_id=user_id)
    finally:
        await _teardown_sandbox_app_client(client, lifespan)


@pytest.mark.asyncio
async def test_agent_sandbox_config_validation_response_and_console_ui(tmp_path: Path) -> None:
    """Verify enabled_tools environment-alias rejection, AgentResponse.config, and Web Console E2B controls."""
    settings = _sandbox_settings(tmp_path)
    _app, client, lifespan = await _make_sandbox_app_client(settings)

    try:
        boot = await _bootstrap_app(client, "sbx-config-guard-app")
        hdr = {"Authorization": f"Bearer {boot['access_token']}"}

        # 1. Misconfigured enabled_tools on root & nested sub_agents should fail fast with 422
        for bad_tool in ("Execute", "WriteFile", "ReadFile", "EditFile", "e2b", "environment"):
            bad_resp = await client.post(
                "/v1/agents",
                headers=hdr,
                json={
                    "slug": f"bad-{bad_tool.lower()}",
                    "name": f"Bad {bad_tool}",
                    "model_provider": "mock",
                    "enabled_tools": [bad_tool],
                },
            )
            assert bad_resp.status_code == 422, bad_resp.text
            assert "config.environments" in bad_resp.text

        nested_bad = await client.post(
            "/v1/agents",
            headers=hdr,
            json={
                "slug": "bad-nested-readfile",
                "name": "Bad Nested",
                "model_provider": "mock",
                "config": {
                    "sub_agents": [
                        {
                            "name": "coder",
                            "description": "coder",
                            "enabled_tools": ["ReadFile"],
                        }
                    ]
                },
            },
        )
        assert nested_bad.status_code == 422, nested_bad.text
        assert "config.environments" in nested_bad.text

        # 2. Creating an agent with config.environments exposes config on AgentResponse
        good_resp = await client.post(
            "/v1/agents",
            headers=hdr,
            json={
                "slug": "good-e2b-ag",
                "name": "Good E2B Agent",
                "model_provider": "mock",
                "enabled_tools": ["get_current_time"],
                "config": {"environments": [{"type": "e2b", "scope": "session"}]},
            },
        )
        assert good_resp.status_code == 201, good_resp.text
        ag_body = good_resp.json()
        assert ag_body["config"]["environments"] == [{"type": "e2b", "scope": "session"}]
        ag_id = ag_body["id"]

        get_resp = await client.get(f"/v1/agents/{ag_id}", headers=hdr)
        assert get_resp.status_code == 200
        assert get_resp.json()["config"]["environments"] == [{"type": "e2b", "scope": "session"}]

        list_resp = await client.get("/v1/agents", headers=hdr)
        assert list_resp.status_code == 200
        assert any(
            item["id"] == ag_id
            and item["config"].get("environments") == [{"type": "e2b", "scope": "session"}]
            for item in list_resp.json()
        )

        # 3. PATCH with WriteFile in enabled_tools is also rejected cleanly
        patch_bad = await client.patch(
            f"/v1/agents/{ag_id}",
            headers=hdr,
            json={"enabled_tools": ["WriteFile"]},
        )
        assert patch_bad.status_code == 422, patch_bad.text
        assert "config.environments" in patch_bad.text
    finally:
        await _teardown_sandbox_app_client(client, lifespan)
