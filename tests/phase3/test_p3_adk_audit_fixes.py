"""P3 ADK Integration Audit Fix Regression Tests.

Covers:
1. `AdkToolCredentialModel` duplicate field cleanup & schema consistency with Postgres DDL.
2. `allow_scoped_state_keys` whitelist strictly scoped to `user:*` keys + `AGUIEventSanitizer`
   enforcing `user:` allowlist on `STATE_SNAPSHOT` / `STATE_DELTA` and blocking `app:*` / `_adk_*`.
3. Native `retrieval/*` tools (`VertexAiRagRetrieval`, `LlamaIndexRetrieval`, `FilesRetrieval` path boundary),
   hardened sandboxed `bash_tool`, `ModelArmorPlugin` factory + config/dependency fail-loud,
   and `to_mcp_server` export (`GET /v1/agents/{id}/mcp-server` + `AppBoundMcpSessionService`).
4. Official ADK `cli/plugins` `RecordingsPlugin` & `ReplayPlugin` conformance record/replay cycle.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import uuid

from ag_ui.core import (
    EventType,
    StateDeltaEvent,
    StateSnapshotEvent,
)
from google.adk import Runner
from google.adk.agents import LlmAgent
from google.adk.agents.run_config import RunConfig as ADKRunConfig, StreamingMode
from google.adk.apps import App
from google.adk.sessions import InMemorySessionService
from google.adk.tools.function_tool import FunctionTool
from google.adk.tools.retrieval import LlamaIndexRetrieval, VertexAiRagRetrieval
from google.genai import types
import pytest
from sqlalchemy import inspect

from saas_agent.agent_runtime.builtin_tools import (
    _DEFAULT_BASH_BLOCKED_OPERATORS,
    register_llamaindex_retriever,
    resolve_configured_tools,
)
from saas_agent.agent_runtime.model_router import DeterministicMockLlm
from saas_agent.agent_runtime.plugins import build_plugin_from_spec
from saas_agent.agent_runtime.session_adapter import (
    AppBoundMcpSessionService,
    format_adk_app_name,
    format_adk_user_id,
)
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError, PermissionDeniedError
from saas_agent.domain.models import AdkToolCredentialModel, BusinessBase
from saas_agent.event_engine.sanitizer import (
    AGUIEventSanitizer,
    validate_user_scoped_state_whitelist,
)
from tests.conftest import parse_sse_frames


@pytest.mark.asyncio
async def test_p3_adk_tool_credential_model_cleanup_and_schema_consistency(
    app_client,
) -> None:
    """Verify `AdkToolCredentialModel` has single `created_at` column matching live Postgres schema."""
    app, _client = app_client
    db_manager = app.state.db_manager

    cols = [c.name for c in AdkToolCredentialModel.__table__.columns]
    assert cols.count("created_at") == 1
    expected = {
        "id",
        "app_id",
        "user_id",
        "credential_key",
        "encrypted_credential",
        "created_at",
        "updated_at",
    }
    assert set(cols) == expected
    assert "adk_tool_credentials" in BusinessBase.metadata.tables

    async with db_manager.engine.connect() as conn:
        db_cols = await conn.run_sync(
            lambda sync_conn: {
                c["name"] for c in inspect(sync_conn).get_columns("adk_tool_credentials")
            }
        )
    assert db_cols == expected


@pytest.mark.asyncio
async def test_p3_scoped_state_allowlist_and_sanitizer_user_prefix(
    app_client,
) -> None:
    """Verify `allow_scoped_state_keys` only allows whitelisted `user:*` keys and sanitizer strips everything else."""
    _app, client = app_client

    with pytest.raises(PermissionDeniedError, match="user:<key>"):
        validate_user_scoped_state_whitelist(["app:forbidden"])
    with pytest.raises(PermissionDeniedError, match="user:<key>"):
        validate_user_scoped_state_whitelist(["temp:scratch"])
    with pytest.raises(PermissionDeniedError, match="user:<key>"):
        validate_user_scoped_state_whitelist(["plain_key"])

    assert validate_user_scoped_state_whitelist(["user:pref"]) == frozenset({"user:pref"})

    # Sanitizer without allowlist strips all scoped prefixes (`user:*`, `app:*`, `temp:*`, `_adk_*`)
    strict_san = AGUIEventSanitizer()
    snap_out = strict_san.process_event(
        StateSnapshotEvent(
            type=EventType.STATE_SNAPSHOT,
            snapshot={
                "theme": "dark",
                "app:secret": "nope",
                "user:pref": "compact",
                "_adk_recordings_config": {"dir": "/tmp"},
                "_adk_replay_config": {"dir": "/tmp"},
                "temp:x": 1,
            },
        )
    )
    assert snap_out[0].snapshot == {"theme": "dark"}  # type: ignore[union-attr]

    # Sanitizer with whitelist permits ONLY `user:pref`, still drops `user:forbidden` & `app:secret`
    wl_san = AGUIEventSanitizer(allowed_scoped_state_keys=["user:pref"])
    wl_snap = wl_san.process_event(
        StateSnapshotEvent(
            type=EventType.STATE_SNAPSHOT,
            snapshot={
                "theme": "dark",
                "app:secret": "nope",
                "user:pref": "compact",
                "user:forbidden": "blocked",
            },
        )
    )
    assert wl_snap[0].snapshot == {"theme": "dark", "user:pref": "compact"}  # type: ignore[union-attr]

    assert (
        wl_san.process_event(
            StateDeltaEvent(
                type=EventType.STATE_DELTA,
                delta=[{"op": "add", "path": "/user:forbidden", "value": 1}],
            )
        )
        == []
    )

    # E2E: whitelisted `user:pref` persists into user state; `app:forbidden` & `user:forbidden` are rejected
    boot = (await client.post("/v1/apps", json={"slug": "p3-scope", "name": "P3 Scope"})).json()
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    ag_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": "p3-scoped-state-agent",
            "name": "Scoped State Agent",
            "model_provider": "mock",
            "model_name": "mock-fast",
            "config": {"allow_scoped_state_keys": ["user:pref"]},
        },
    )
    assert ag_resp.status_code == 201
    agent_id = ag_resp.json()["id"]

    conv_id = (
        await client.post("/v1/conversations", headers=headers, json={"agent_id": agent_id})
    ).json()["id"]

    run_resp = await client.post(
        f"/v1/conversations/{conv_id}/runs?stream=true",
        headers=headers,
        json={
            "agui_input": {
                "threadId": conv_id,
                "runId": "p3_scope_run",
                "state": {
                    "theme": "light",
                    "app:forbidden": "x",
                    "user:pref": "compact",
                    "user:forbidden": "y",
                },
                "messages": [{"id": "m1", "role": "user", "content": "Hello"}],
                "tools": [],
                "context": [],
                "forwardedProps": {},
            }
        },
    )
    assert run_resp.status_code == 200
    frames = parse_sse_frames(run_resp.text)
    assert frames[-1]["data"]["type"] == "RUN_FINISHED"

    run_id = run_resp.headers["X-Run-Id"]
    for _ in range(20):
        st = (await client.get(f"/v1/runs/{run_id}", headers=headers)).json()["status"]
        if st == "completed":
            break
        await asyncio.sleep(0.05)

    state_body = (await client.get(f"/v1/conversations/{conv_id}/state", headers=headers)).json()
    assert state_body["state"].get("theme") == "light"
    assert "app:forbidden" not in state_body["state"]
    assert state_body["user_state"].get("pref") == "compact" or state_body["user_state"].get("user:pref") == "compact"
    assert "forbidden" not in state_body["user_state"]
    assert "user:forbidden" not in state_body["user_state"]


@pytest.mark.asyncio
async def test_p3_retrieval_sandboxed_bash_model_armor_and_mcp_server_export(
    app_client,
    tmp_path: Path,
) -> None:
    """Verify `retrieval/*`, sandboxed `bash_tool`, `ModelArmorPlugin`, and `to_mcp_server` endpoint."""
    app, client = app_client

    # 1. Retrieval tools (`VertexAiRagRetrieval`, `LlamaIndexRetrieval`, bounded `FilesRetrieval`)
    fake_retriever = SimpleNamespace(
        retrieve=lambda q: [SimpleNamespace(text=f"Doc match for {q}")]
    )
    register_llamaindex_retriever("p3_kb", fake_retriever)

    safe_cfg = Settings(
        skills_dir=str(tmp_path),
        allow_bash_tool=True,
        allow_local_environment=False,
    )
    tools = resolve_configured_tools(
        {
            "retrieval_tools": [
                {
                    "type": "vertex_ai_rag",
                    "name": "vertex_docs",
                    "description": "Query Vertex RAG corpus",
                    "rag_corpora": ["projects/p/locations/us-central1/ragCorpora/123"],
                    "similarity_top_k": 4,
                },
                {
                    "type": "llama_index",
                    "name": "kb_docs",
                    "description": "Query LlamaIndex retriever",
                    "retriever_name": "p3_kb",
                },
            ],
            "bash_tool": {
                "workspace": str(tmp_path),
                "allowed_command_prefixes": ["ls"],
                "max_memory_bytes": 64 * 1024 * 1024,
                "max_child_processes": 4,
            },
        },
        settings=safe_cfg,
    )
    assert {t.name for t in tools} == {"execute_bash", "vertex_docs", "kb_docs"}
    by_name = {t.name: t for t in tools}
    assert isinstance(by_name["vertex_docs"], VertexAiRagRetrieval)
    assert isinstance(by_name["kb_docs"], LlamaIndexRetrieval)
    assert by_name["execute_bash"]._policy.blocked_operators == _DEFAULT_BASH_BLOCKED_OPERATORS
    assert by_name["execute_bash"]._policy.max_memory_bytes == 64 * 1024 * 1024
    assert by_name["execute_bash"]._policy.max_child_processes == 4

    # Sandbox enforcement: `bash_tool` & `FilesRetrieval` reject paths escaping/missing `skills_dir`
    with pytest.raises(PermissionDeniedError, match="escapes configured skills_dir"):
        resolve_configured_tools(
            {"bash_tool": {"workspace": str(tmp_path.parent / "outside")}},
            settings=safe_cfg,
        )
    with pytest.raises(PermissionDeniedError, match="SAAS_AGENT_SKILLS_DIR"):
        resolve_configured_tools(
            {
                "retrieval_tools": [
                    {
                        "type": "files",
                        "name": "local_files",
                        "description": "Search local files",
                        "input_dir": str(tmp_path),
                    }
                ]
            },
            settings=Settings(skills_dir=None),
        )

    # 2. ModelArmorPlugin validates config and fails loudly when `google-cloud-modelarmor` is absent
    with pytest.raises(DomainError, match="Invalid ModelArmorConfig"):
        build_plugin_from_spec({"type": "model_armor"})
    with pytest.raises(DomainError, match="google-cloud-modelarmor"):
        build_plugin_from_spec(
            {
                "type": "model_armor",
                "prompt_template_name": "projects/p/locations/us-central1/templates/t1",
            }
        )

    # 3. `to_mcp_server` export endpoint & `AppBoundMcpSessionService` tenant scope enforcement
    boot = (await client.post("/v1/apps", json={"slug": "p3-mcp", "name": "P3 MCP"})).json()
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    ag_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": "p3-mcp-exported",
            "name": "P3 MCP Exported",
            "model_provider": "mock",
            "model_name": "mock-fast",
            "system_instruction": "Answer via MCP.",
        },
    )
    assert ag_resp.status_code == 201
    agent_id = ag_resp.json()["id"]

    caps = (await client.get(f"/v1/agents/{agent_id}/capabilities", headers=headers)).json()
    assert caps["mcp_server_export"] is True

    mcp_resp = await client.get(f"/v1/agents/{agent_id}/mcp-server", headers=headers)
    assert mcp_resp.status_code == 200, mcp_resp.text
    mcp_body = mcp_resp.json()
    assert mcp_body["server_name"] == "p3_mcp_exported"
    assert mcp_body["tools"][0]["name"] == "p3_mcp_exported"
    assert "request" in mcp_body["tools"][0]["inputSchema"]["properties"]

    # Verify AppBoundMcpSessionService enforces tenant scope and translates "mcp_user"
    tid = uuid.UUID(boot["app_id"])
    uid = uuid.UUID(boot["default_user_id"])
    aid = uuid.UUID(agent_id)
    app_name = format_adk_app_name(tid, aid)
    adk_uid = format_adk_user_id(tid, uid)
    proxy = AppBoundMcpSessionService(
        app.state.session_adapter.adk_db_service,
        expected_app_name=app_name,
        expected_user_id=adk_uid,
    )
    assert proxy._normalize_scope(app_name, "mcp_user") == adk_uid
    with pytest.raises(PermissionDeniedError, match="Cross-app"):
        proxy._normalize_scope("t_other_a_agent", "mcp_user")


@pytest.mark.asyncio
async def test_p3_adk_conformance_recordings_and_replay_plugins(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify official ADK `RecordingsPlugin` & `ReplayPlugin` record and deterministically replay a run."""
    from google.adk.cli.conformance._conformance_test_google_llm import (
        ReplayVerificationError as LlmReplayVerificationError,
    )
    from google.adk.cli.plugins.replay_plugin import ReplayVerificationError

    llm_calls = 0
    orig_gen = DeterministicMockLlm.generate_content_async

    async def _counting_gen(self_llm: DeterministicMockLlm, *args: Any, **kwargs: Any):
        nonlocal llm_calls
        llm_calls += 1
        async for chunk in orig_gen(self_llm, *args, **kwargs):
            yield chunk

    monkeypatch.setattr(DeterministicMockLlm, "generate_content_async", _counting_gen)

    def p3_counter_tool(x: int) -> dict[str, Any]:
        return {"doubled": x * 2}

    case_dir = tmp_path / "conformance_case"
    case_dir.mkdir(parents=True, exist_ok=True)

    agent = LlmAgent(
        name="p3_conformance_agent",
        model=DeterministicMockLlm(model="mock-conformance"),
        instruction="Use tools.",
        tools=[FunctionTool(func=p3_counter_tool)],
    )
    session_svc = InMemorySessionService()

    # Phase A: Record interaction trace via official ADK RecordingsPlugin
    rec_app = App(
        name="p3_conformance_app",
        root_agent=agent,
        plugins=[build_plugin_from_spec("recordings")],
    )
    rec_runner = Runner(app=rec_app, session_service=session_svc)
    await session_svc.create_session(
        app_name=rec_app.name,
        user_id="user_1",
        session_id="rec_sess",
        state={
            "_adk_recordings_config": {
                "dir": str(case_dir),
                "user_message_index": 0,
                "streaming_mode": "none",
            }
        },
    )
    rec_texts: list[str] = []
    async for ev in rec_runner.run_async(
        user_id="user_1",
        session_id="rec_sess",
        new_message=types.Content(
            role="user",
            parts=[types.Part.from_text(text='[CALL_TOOL: p3_counter_tool | {"x": 7}]')],
        ),
        run_config=ADKRunConfig(streaming_mode=StreamingMode.NONE),
    ):
        if ev.content and ev.content.parts:
            for p in ev.content.parts:
                if p.text:
                    rec_texts.append(p.text)
    await rec_runner.close()

    assert llm_calls == 2  # initial tool-call turn + post-tool answer turn
    assert (case_dir / "generated-recordings.yaml").is_file()

    # Phase B: Deterministic replay via official ADK ReplayPlugin (`_ConformanceTestGemini` replaces real LLM)
    llm_calls_before_replay = llm_calls
    rep_app = App(
        name="p3_conformance_app",
        root_agent=agent,
        plugins=[build_plugin_from_spec("replay")],
    )
    rep_runner = Runner(app=rep_app, session_service=session_svc)
    await session_svc.create_session(
        app_name=rep_app.name,
        user_id="user_1",
        session_id="rep_sess",
        state={
            "_adk_replay_config": {
                "dir": str(case_dir),
                "user_message_index": 0,
                "streaming_mode": "none",
            }
        },
    )
    rep_texts: list[str] = []
    async for ev in rep_runner.run_async(
        user_id="user_1",
        session_id="rep_sess",
        new_message=types.Content(
            role="user",
            parts=[types.Part.from_text(text='[CALL_TOOL: p3_counter_tool | {"x": 7}]')],
        ),
        run_config=ADKRunConfig(streaming_mode=StreamingMode.NONE),
    ):
        if ev.content and ev.content.parts:
            for p in ev.content.parts:
                if p.text:
                    rep_texts.append(p.text)

    assert rep_texts == rec_texts
    assert llm_calls == llm_calls_before_replay  # Real LLM NOT invoked during replay

    # Phase C: Replay verification catches drifted request/invocation strictly
    await session_svc.create_session(
        app_name=rep_app.name,
        user_id="user_1",
        session_id="rep_drift_sess",
        state={
            "_adk_replay_config": {
                "dir": str(case_dir),
                "user_message_index": 0,
                "streaming_mode": "none",
            }
        },
    )
    with pytest.raises((ReplayVerificationError, LlmReplayVerificationError)):
        async for _ in rep_runner.run_async(
            user_id="user_1",
            session_id="rep_drift_sess",
            new_message=types.Content(
                role="user",
                parts=[types.Part.from_text(text="drifted prompt")],
            ),
            run_config=ADKRunConfig(streaming_mode=StreamingMode.NONE),
        ):
            pass
    await rep_runner.close()
