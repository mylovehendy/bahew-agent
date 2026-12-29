"""Tests for Full Native Google ADK & AG-UI Runtime Services:
- `PostgresArtifactService` (`BaseArtifactService`)
- `PostgresCredentialService` (`BaseCredentialService` + Fernet encryption)
- `SkillToolset` + `UnsafeLocalCodeExecutor` (`run_skill_script`)
- ADK 2.0 `Workflow` (`sequential_workflow` & `parallel_workflow`)
- `App` `EventsCompactionConfig` & `ContextCacheConfig`
- `McpToolset` native `auth_scheme` / `auth_credential`
- WebSocket `start_run` with full `RunAgentInput` & `predict_state`
- Strict `allow_mock_model_fallback=False` fail-loud check
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import uuid

from ag_ui.core import EventType
from asgi_lifespan import LifespanManager
from google.adk.apps.app import EventsCompactionConfig
from google.adk.agents.context_cache_config import ContextCacheConfig
from google.adk.auth.auth_credential import AuthCredential, AuthCredentialTypes, OAuth2Auth
from google.adk.auth.auth_schemes import AuthSchemeType
from google.adk.auth.auth_tool import AuthConfig
from google.adk.workflow import Workflow
from google.genai import types
import httpx
import pytest
from sqlalchemy import text
from starlette.testclient import TestClient

from saas_agent.agent_runtime.mcp_skills import build_mcp_toolset
from saas_agent.agent_runtime.model_router import resolve_adk_model
from saas_agent.agent_runtime.session_adapter import (
    format_adk_app_name,
    format_adk_user_id,
)
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError, PermissionDeniedError
from saas_agent.domain.models import AgentModel, BusinessBase
from saas_agent.main import create_app
from tests.conftest import parse_sse_frames


@pytest.mark.asyncio
async def test_postgres_artifact_service_lifecycle_and_isolation(app_client) -> None:
    """Verify PostgresArtifactService persists versioned text/binary Parts and enforces tenant isolation."""
    app, client = app_client
    artifact_service = app.state.artifact_service

    ta = (await client.post("/v1/apps", json={"slug": "art-a", "name": "Art A"})).json()
    tb = (await client.post("/v1/apps", json={"slug": "art-b", "name": "Art B"})).json()

    tid_a = uuid.UUID(ta["app_id"])
    uid_a = uuid.UUID(ta["default_user_id"])
    aid_a = uuid.uuid4()
    app_a = format_adk_app_name(tid_a, aid_a)
    user_a = format_adk_user_id(tid_a, uid_a)

    tid_b = uuid.UUID(tb["app_id"])
    uid_b = uuid.UUID(tb["default_user_id"])
    app_b = format_adk_app_name(tid_b, uuid.uuid4())
    user_b = format_adk_user_id(tid_b, uid_b)

    v0 = await artifact_service.save_artifact(
        app_name=app_a,
        user_id=user_a,
        session_id="sess_1",
        filename="report.txt",
        artifact=types.Part.from_text(text="v0 report"),
        custom_metadata={"source": "unit-test"},
    )
    v1 = await artifact_service.save_artifact(
        app_name=app_a,
        user_id=user_a,
        session_id="sess_1",
        filename="report.txt",
        artifact=types.Part.from_bytes(data=b"\x89PNGbinary", mime_type="image/png"),
    )
    assert v0 == 0
    assert v1 == 1

    latest = await artifact_service.load_artifact(
        app_name=app_a, user_id=user_a, session_id="sess_1", filename="report.txt"
    )
    assert latest is not None and latest.inline_data is not None
    assert latest.inline_data.data == b"\x89PNGbinary"

    first = await artifact_service.load_artifact(
        app_name=app_a, user_id=user_a, session_id="sess_1", filename="report.txt", version=0
    )
    assert first is not None and first.text == "v0 report"

    keys_a = await artifact_service.list_artifact_keys(
        app_name=app_a, user_id=user_a, session_id="sess_1"
    )
    assert keys_a == ["report.txt"]
    assert await artifact_service.list_versions(
        app_name=app_a, user_id=user_a, session_id="sess_1", filename="report.txt"
    ) == [0, 1]

    # Tenant B cannot read Tenant A's artifacts
    assert (
        await artifact_service.load_artifact(
            app_name=app_b, user_id=user_b, session_id="sess_1", filename="report.txt"
        )
        is None
    )
    with pytest.raises(PermissionDeniedError):
        await artifact_service.load_artifact(
            app_name=app_a, user_id=user_b, session_id="sess_1", filename="report.txt"
        )

    await artifact_service.delete_artifact(
        app_name=app_a, user_id=user_a, session_id="sess_1", filename="report.txt"
    )
    assert (
        await artifact_service.list_artifact_keys(
            app_name=app_a, user_id=user_a, session_id="sess_1"
        )
        == []
    )


@pytest.mark.asyncio
async def test_postgres_credential_service_encrypted_roundtrip(app_client) -> None:
    """Verify PostgresCredentialService encrypts tool credentials and enforces tenant/user isolation."""
    app, client = app_client
    cred_service = app.state.credential_service

    ta = (await client.post("/v1/apps", json={"slug": "cred-a", "name": "Cred A"})).json()
    tb = (await client.post("/v1/apps", json={"slug": "cred-b", "name": "Cred B"})).json()

    ctx_a = SimpleNamespace(
        _invocation_context=SimpleNamespace(
            app_name=format_adk_app_name(uuid.UUID(ta["app_id"]), uuid.uuid4()),
            user_id=format_adk_user_id(uuid.UUID(ta["app_id"]), uuid.UUID(ta["default_user_id"])),
        ),
        state={},
    )
    ctx_b = SimpleNamespace(
        _invocation_context=SimpleNamespace(
            app_name=format_adk_app_name(uuid.UUID(tb["app_id"]), uuid.uuid4()),
            user_id=format_adk_user_id(uuid.UUID(tb["app_id"]), uuid.UUID(tb["default_user_id"])),
        ),
        state={},
    )

    auth_cfg = AuthConfig(
        auth_scheme={"type": "http", "scheme": "bearer"},
        raw_auth_credential=AuthCredential(
            auth_type=AuthCredentialTypes.OAUTH2,
            oauth2=OAuth2Auth(client_id="cid", client_secret="super-secret-client"),
        ),
        exchanged_auth_credential=AuthCredential(
            auth_type=AuthCredentialTypes.OAUTH2,
            oauth2=OAuth2Auth(
                client_id="cid",
                client_secret="super-secret-client",
                access_token="tok-abc-123",
            ),
        ),
        credential_key="mcp_github_oauth",
    )

    await cred_service.save_credential(auth_cfg, ctx_a)
    loaded_a = await cred_service.load_credential(auth_cfg, ctx_a)
    assert loaded_a is not None and loaded_a.oauth2 is not None
    assert loaded_a.oauth2.access_token == "tok-abc-123"
    assert loaded_a.oauth2.client_secret == "super-secret-client"

    # Tenant B must not see Tenant A's saved credential
    assert await cred_service.load_credential(auth_cfg, ctx_b) is None

    # Passing exchanged_auth_credential=None removes the credential
    delete_cfg = auth_cfg.model_copy(update={"exchanged_auth_credential": None})
    await cred_service.save_credential(delete_cfg, ctx_a)
    assert await cred_service.load_credential(auth_cfg, ctx_a) is None


def test_mcp_toolset_native_auth_and_strict_model_fallback() -> None:
    """Verify McpToolset parses auth_scheme/auth_credential and model_router fails loud when configured."""
    ts = build_mcp_toolset(
        {
            "name": "authed-mcp",
            "url": "https://mcp.example.com/mcp",
            "auth_scheme": {"type": "http", "scheme": "bearer"},
            "auth_credential": {
                "auth_type": "http",
                "http": {"scheme": "bearer", "credentials": {"token": "secret-token"}},
            },
            "credential_key": "authed_mcp_key",
        }
    )
    assert ts._auth_scheme is not None
    assert ts._auth_scheme.type_ == AuthSchemeType.http
    assert ts._auth_credential is not None
    assert ts._auth_config is not None
    assert ts._auth_config.credential_key == "authed_mcp_key"

    strict_cfg = Settings(
        database_url="postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/saasagent_test",
        redis_url="redis://127.0.0.1:6379/1",
        allow_mock_model_fallback=False,
        google_api_key=None,
    )
    with pytest.raises(DomainError):
        resolve_adk_model(
            model_provider="gemini",
            model_name="gemini-2.5-flash",
            settings=strict_cfg,
        )


@pytest.mark.asyncio
async def test_workflow_app_configs_and_skill_script_execution(
    test_settings: Settings,
    tmp_path: Path,
) -> None:
    """Verify ADK 2.0 Workflow, App compaction/cache configs, and SkillToolset script execution."""
    # 1. Create a SKILL.md with an executable Python script in scripts/
    skill_dir = tmp_path / "skills" / "math-script-skill"
    scripts_dir = skill_dir / "scripts"
    scripts_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: math-script-skill\n"
        "description: Execute Python calculation script.\n"
        "---\n\n"
        "Use `run_skill_script` to run `scripts/compute.py`.",
        encoding="utf-8",
    )
    (scripts_dir / "compute.py").write_text(
        "print('SKILL_SCRIPT_OUTPUT=' + str(6 * 7))\n",
        encoding="utf-8",
    )

    custom_settings = test_settings.model_copy(
        update={
            "skills_dir": str(tmp_path / "skills"),
            "allow_skill_script_execution": True,
            "skill_code_executor": "unsafe_local",
        }
    )

    from sse_starlette.sse import AppStatus

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None

    app = create_app(custom_settings)
    async with LifespanManager(app):
        db_manager = app.state.db_manager
        await app.state.redis_manager.client.flushdb()
        async with db_manager.engine.begin() as conn:
            await conn.run_sync(BusinessBase.metadata.create_all)
            await conn.execute(text("TRUNCATE TABLE apps CASCADE"))

        runner_adapter = app.state.runner_adapter

        # Verify ADK 2.0 Workflow + EventsCompactionConfig + ContextCacheConfig
        dummy_agent_model = AgentModel(
            app_id=uuid.uuid4(),
            slug="parallel-wf",
            name="Parallel WF",
            template_type="parallel_workflow",
            model_provider="mock",
            model_name="mock-adk-model",
            config={
                "events_compaction": {"compaction_interval": 4, "overlap_size": 1},
                "context_cache": {"cache_intervals": 5, "ttl_seconds": 600, "min_tokens": 100},
            },
        )
        adk_app = runner_adapter.build_resumable_adk_app(
            app_name="t_test_a_wf",
            agent_model=dummy_agent_model,
        )
        assert isinstance(adk_app.root_agent, Workflow)
        assert isinstance(adk_app.events_compaction_config, EventsCompactionConfig)
        assert isinstance(adk_app.context_cache_config, ContextCacheConfig)

        # End-to-end Skill script execution via AG-UI SSE
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Platform-Admin-Key": custom_settings.platform_admin_api_key or ""},
        ) as client:
            t = (
                await client.post("/v1/apps", json={"slug": "script-t", "name": "Script T"})
            ).json()
            headers = {"Authorization": f"Bearer {t['access_token']}"}
            agent = (
                await client.post(
                    "/v1/agents",
                    headers=headers,
                    json={
                        "slug": "script-runner",
                        "name": "Script Runner",
                        "skills": [{"source": "directory", "path": "math-script-skill"}],
                        "config": {
                            "predict_state": [
                                {
                                    "state_key": "calc_state",
                                    "tool": "get_current_time",
                                    "tool_argument": "timezone_name",
                                }
                            ]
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

            run_resp = await client.post(
                f"/v1/conversations/{conv['id']}/runs?stream=true",
                headers=headers,
                json={
                    "message": (
                        '[CALL_TOOL: run_skill_script | '
                        '{"skill_name": "math-script-skill", "file_path": "scripts/compute.py"}]'
                    )
                },
            )
            assert run_resp.status_code == 200
            frames = parse_sse_frames(run_resp.text)
            tool_results = [
                f["data"]
                for f in frames
                if f["data"]["type"] == EventType.TOOL_CALL_RESULT.value
            ]
            assert any("SKILL_SCRIPT_OUTPUT=42" in str(r.get("content", "")) for r in tool_results)

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None


def test_websocket_accepts_full_agui_run_input(test_settings: Settings) -> None:
    """Verify WebSocket `start_run` accepts full `agui_input` (`RunAgentInput`)."""
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None

    app = create_app(test_settings)
    with TestClient(
        app,
        headers={"X-Platform-Admin-Key": test_settings.platform_admin_api_key or ""},
    ) as sync_client:
        t = sync_client.post(
            "/v1/apps",
            json={"slug": "ws-agui-t", "name": "WS AG-UI"},
        ).json()
        headers = {"Authorization": f"Bearer {t['access_token']}"}
        agent = sync_client.post(
            "/v1/agents",
            headers=headers,
            json={"slug": "ws-agui-bot", "name": "WS AG-UI Bot"},
        ).json()
        conv = sync_client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"]},
        ).json()

        with sync_client.websocket_connect(
            f"/v1/ws/conversations/{conv['id']}?token={t['access_token']}"
        ) as ws:
            ws.send_json(
                {
                    "action": "start_run",
                    "agui_input": {
                        "threadId": conv["id"],
                        "runId": "client-req-1",
                        "state": {"draft": True},
                        "messages": [
                            {"id": "m1", "role": "user", "content": "Hello via full RunAgentInput"}
                        ],
                        "tools": [],
                        "context": [],
                        "forwardedProps": {"client": "desktop"},
                    },
                }
            )
            created = ws.receive_json()
            assert created["type"] == "run_created"

            events = []
            while True:
                frame = ws.receive_json()
                assert frame["type"] == "agui_event"
                events.append(frame["event"])
                if frame["event"]["type"] in (
                    EventType.RUN_FINISHED.value,
                    EventType.RUN_ERROR.value,
                ):
                    break
            assert events[-1]["type"] == EventType.RUN_FINISHED.value
