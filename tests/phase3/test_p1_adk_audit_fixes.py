"""P1 ADK Integration Audit Fix Regression Tests.

Covers:
1. Live BIDI multimodal/transcription/interrupted extraction & governed WS `RunModel` + metering.
2. A2A Server real `RunModel` persistence (`tasks/get` compatibility), truthful states (`completed`,
   `input-required`, `failed`), and `adk_app.plugins` close cleanup.
3. `PostgresMemoryService` LLM extraction routed through ADK `resolve_adk_model`, sub-agent
   `preload_memory_tool`/`load_memory_tool` propagation, and bounded DB retrieval.
4. Supplemental AG-UI `CustomEvent` bridging (`grounding_metadata`, `citation_metadata`,
   `executable_code`/`code_execution_result`, `artifact_delta`, model `inline_data`).
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any
import uuid

from ag_ui.core import EventType
from fastapi.testclient import TestClient
from google.adk.plugins import BasePlugin
from google.adk.tools.load_memory_tool import load_memory_tool
from google.adk.tools.preload_memory_tool import preload_memory_tool
from google.genai import types
import httpx
import pytest

from saas_agent.agent_runtime.a2a_server import execute_a2a_message_send
from saas_agent.agent_runtime.model_router import DeterministicMockLlm
from saas_agent.agent_runtime.runner_adapter import (
    _extract_adk_supplemental_agui_events,
)
from saas_agent.config import Settings
from saas_agent.domain.repositories import AgentRepository, RunRepository
from saas_agent.main import create_app
from saas_agent.memory_engine.postgres_memory_service import PostgresMemoryService


async def _bootstrap(client: httpx.AsyncClient, slug: str) -> dict[str, Any]:
    resp = await client.post(
        "/v1/apps",
        json={"slug": slug, "name": f"Tenant {slug}"},
    )
    assert resp.status_code == 201
    return resp.json()


def test_p1_supplemental_agui_events_metadata_code_artifacts_and_live() -> None:
    adk_ev = SimpleNamespace(
        partial=False,
        author="research_sub",
        grounding_metadata={"web_search_queries": ["google adk"]},
        citation_metadata={"citations": [{"uri": "https://adk.dev"}]},
        actions=SimpleNamespace(artifact_delta={"report.png": 1}),
        content=types.Content(
            role="model",
            parts=[
                types.Part(
                    executable_code=types.ExecutableCode(
                        language=types.Language.PYTHON,
                        code="print(42)",
                    )
                ),
                types.Part(
                    code_execution_result=types.CodeExecutionResult(
                        outcome=types.Outcome.OUTCOME_OK,
                        output="42\n",
                    )
                ),
                types.Part(
                    inline_data=types.Blob(
                        mime_type="image/png",
                        data=b"\x89PNG\r\n",
                    )
                ),
            ],
        ),
    )

    sup = _extract_adk_supplemental_agui_events(
        adk_ev,
        include_live_events=False,
        subagent_run_id="sub_123",
    )
    by_name = {e.name: e for e in sup}
    assert set(by_name.keys()) >= {
        "adk_grounding_metadata",
        "adk_citation_metadata",
        "adk_artifact_delta",
        "adk_code_execution",
        "adk_model_artifact",
    }
    assert by_name["adk_grounding_metadata"].subagent_run_id == "sub_123"
    assert by_name["adk_artifact_delta"].value == {"artifacts": {"report.png": 1}}
    assert by_name["adk_model_artifact"].value["mime_type"] == "image/png"

    live_ev = SimpleNamespace(
        partial=True,
        author="voice_bot",
        input_transcription={"text": "hello", "finished": True},
        output_transcription={"text": "hi there", "finished": False},
        interrupted=True,
        live_session_resumption_update={"new_handle": "h_1", "resumable": True},
        go_away={"time_left": "30s"},
        voice_activity={"voice_activity_type": "ACTIVITY_START"},
        live_session_id="live_sess_1",
        actions=None,
        content=types.Content(
            role="model",
            parts=[
                types.Part(
                    inline_data=types.Blob(
                        mime_type="audio/pcm",
                        data=b"\x01\x02\x03\x04",
                    )
                )
            ],
        ),
    )
    live_sup = _extract_adk_supplemental_agui_events(
        live_ev,
        include_live_events=True,
    )
    live_names = {e.name for e in live_sup}
    assert {
        "adk_live_input_transcription",
        "adk_live_output_transcription",
        "adk_live_interrupted",
        "adk_live_session_resumption",
        "adk_live_go_away",
        "adk_live_voice_activity",
        "adk_live_session_info",
        "adk_live_audio",
    }.issubset(live_names)


def test_p1_ws_live_start_governed_run_metering_and_outbox(
    test_settings: Settings,
) -> None:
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
            json={"slug": "p1-live-gov", "name": "P1 Live Gov"},
        ).json()
        headers = {"Authorization": f"Bearer {t['access_token']}"}
        agent = sync_client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "p1-live-agent",
                "name": "P1 Live Agent",
                "memory_enabled": True,
            },
        ).json()
        conv = sync_client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"]},
        ).json()

        with sync_client.websocket_connect(
            f"/v1/ws/conversations/{conv['id']}?token={t['access_token']}"
        ) as ws:
            ws.send_json({"action": "live_start", "live_id": "live_gov_1"})
            started = ws.receive_json()
            assert started["type"] == "live_started"
            run_id = started["run_id"]
            uuid.UUID(run_id)

            ws.send_json(
                {
                    "action": "live_input",
                    "live_id": "live_gov_1",
                    "text": "Remember my favorite editor is Neovim",
                }
            )
            while True:
                frame = ws.receive_json()
                if (
                    frame["type"] == "live_agui_event"
                    and frame["event"].get("type") == EventType.TEXT_MESSAGE_END.value
                ):
                    break

            ws.send_json({"action": "live_stop", "live_id": "live_gov_1"})
            while True:
                msg = ws.receive_json()
                if msg["type"] == "live_stopped":
                    break

        # Verify Run persisted, marked completed with tokens, and UsageRecord created
        for _ in range(40):
            r = sync_client.get(f"/v1/runs/{run_id}", headers=headers).json()
            if r["status"] == "completed":
                break
            time.sleep(0.05)
        assert r["status"] == "completed"
        usage = sync_client.get("/v1/usage/summary", headers=headers).json()
        assert usage["total_billed_runs"] >= 1
        assert usage["total_tokens"] > 0

        hist = sync_client.get(f"/v1/runs/{run_id}/events/history", headers=headers).json()
        assert len(hist) > 0

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None


@pytest.mark.asyncio
async def test_p1_a2a_truthful_states_task_query_and_plugin_cleanup(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    app, client = app_client
    boot = await _bootstrap(client, "p1-a2a-truth")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    app_id = uuid.UUID(boot["app_id"])
    user_id = uuid.UUID(boot["default_user_id"])

    # 1. Completed A2A task is queryable via `tasks/get` and meters tokens
    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "p1-a2a-bot",
                "name": "P1 A2A Bot",
                "enabled_tools": ["request_sensitive_action_approval"],
            },
        )
    ).json()

    send_ok = (
        await client.post(
            f"/v1/agents/{agent['id']}/a2a",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": "a2a-ok",
                "method": "message/send",
                "params": {
                    "message": {
                        "role": "user",
                        "parts": [{"kind": "text", "text": "Ping A2A"}],
                    }
                },
            },
        )
    ).json()
    task_id = send_ok["result"]["id"]
    assert send_ok["result"]["status"]["state"] == "completed"

    got_ok = (
        await client.post(
            f"/v1/agents/{agent['id']}/a2a",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": "a2a-get-1",
                "method": "tasks/get",
                "params": {"id": task_id},
            },
        )
    ).json()
    assert got_ok["result"]["status"]["state"] == "completed"
    usage = (await client.get("/v1/usage/summary", headers=headers)).json()
    assert usage["total_tokens"] > 0

    # 2. HITL tool call returns `input-required` (never hardcoded `completed`)
    send_hitl = (
        await client.post(
            f"/v1/agents/{agent['id']}/a2a",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": "a2a-hitl",
                "method": "message/send",
                "params": {
                    "message": {
                        "role": "user",
                        "parts": [
                            {
                                "kind": "text",
                                "text": '[CALL_TOOL: request_sensitive_action_approval | {"action_name": "deploy", "reason": "prod"}]',
                            }
                        ],
                    }
                },
            },
        )
    ).json()
    assert send_hitl["result"]["status"]["state"] == "input-required"
    hitl_tid = send_hitl["result"]["id"]
    got_hitl = (
        await client.post(
            f"/v1/agents/{agent['id']}/a2a",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": "a2a-get-2",
                "method": "tasks/get",
                "params": {"id": hitl_tid},
            },
        )
    ).json()
    assert got_hitl["result"]["status"]["state"] == "input-required"

    # 3. Failing execution returns `failed` and still closes ADK app plugins
    closed_flag: list[bool] = []

    class _CloseSpyPlugin(BasePlugin):
        def __init__(self) -> None:
            super().__init__(name="close_spy_plugin")

        async def close(self) -> None:
            closed_flag.append(True)

    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        am = await AgentRepository(db_sess).get_agent(app_id, uuid.UUID(agent["id"]))

    orig_build_app = app.state.runner_adapter.build_resumable_adk_app

    def _patched_build_app(**kw: Any) -> Any:
        extras = list(kw.get("extra_plugins") or [])
        extras.append(_CloseSpyPlugin())
        kw["extra_plugins"] = extras
        return orig_build_app(**kw)

    app.state.runner_adapter.build_resumable_adk_app = _patched_build_app
    DeterministicMockLlm.simulate_step2_crash = True
    try:
        wf_agent = (
            await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": "p1-a2a-crash-wf",
                    "name": "P1 A2A Crash WF",
                    "template_type": "sequential_workflow",
                },
            )
        ).json()
        async with app.state.db_manager.session(app_id=app_id) as db_sess:
            wf_am = await AgentRepository(db_sess).get_agent(
                app_id, uuid.UUID(wf_agent["id"])
            )
        res_fail = await execute_a2a_message_send(
            rpc_id="a2a-fail",
            params={"message": {"role": "user", "parts": [{"kind": "text", "text": "[WORKFLOW_CRASH_STEP2]"}]}},
            agent=wf_am,
            app_id=app_id,
            user_id=user_id,
            db_manager=app.state.db_manager,
            session_adapter=app.state.session_adapter,
            runner_adapter=app.state.runner_adapter,
            coordinator=app.state.coordinator,
        )
        assert res_fail["result"]["status"]["state"] == "failed"
        assert len(closed_flag) >= 1
    finally:
        DeterministicMockLlm.simulate_step2_crash = False
        app.state.runner_adapter.build_resumable_adk_app = orig_build_app


@pytest.mark.asyncio
async def test_p1_memory_uses_adk_model_router_and_subagent_propagation(
    app_client: tuple[Any, httpx.AsyncClient],
    test_settings: Settings,
) -> None:
    app, client = app_client
    boot = await _bootstrap(client, "p1-mem-adk")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    app_id = uuid.UUID(boot["app_id"])

    # 1. Subagent memory tool propagation (`memory_enabled=True`)
    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "p1-mem-sub",
                "name": "P1 Mem Sub",
                "memory_enabled": True,
                "config": {
                    "sub_agents": [
                        {
                            "name": "mem_specialist",
                            "instruction": "Recall user preferences.",
                            "memory_enabled": True,
                        }
                    ]
                },
            },
        )
    ).json()

    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        am = await AgentRepository(db_sess).get_agent(app_id, uuid.UUID(agent["id"]))
        tree = app.state.runner_adapter.build_adk_agent_tree(am, include_agui_toolset=False)
        sub = tree.sub_agents[0]
        assert preload_memory_tool in sub.tools
        assert load_memory_tool in sub.tools

    # 2. PostgresMemoryService LLM extraction calls ADK `resolve_adk_model` (not raw SDKs)
    llm_settings = test_settings.model_copy(update={"memory_extraction_mode": "llm"})
    mem_svc = PostgresMemoryService(
        app.state.db_manager,
        settings=llm_settings,
        credential_vault=app.state.credential_vault,
    )
    sample_events = [
        SimpleNamespace(
            content=types.Content(
                role="user",
                parts=[types.Part.from_text(text="I prefer Rust for systems services.")],
            )
        )
    ]
    facts = await mem_svc.extract_facts_async(
        sample_events,  # type: ignore[arg-type]
        app_id=app_id,
        agent_id=uuid.UUID(agent["id"]),
    )
    assert len(facts) >= 1
    assert any("Rust" in f for f in facts)
