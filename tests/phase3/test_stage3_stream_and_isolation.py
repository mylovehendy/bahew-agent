"""Stage 3 Regression Tests: Event Pipeline Parity, AgentTool Isolation & WS Projection."""

from __future__ import annotations

import asyncio
from typing import Any
import uuid

from ag_ui.core import EventType, StateDeltaEvent, StateSnapshotEvent
from ag_ui_adk import AGUIToolset
from ag_ui_adk.client_proxy_toolset import ClientProxyToolset
from google.adk.agents import LlmAgent
from google.adk.tools.agent_tool import AgentTool
from google.adk.workflow import START, Workflow
import pytest

from saas_agent.agent_runtime.plugins import AguiProtocolBridgePlugin
from saas_agent.agent_runtime.runner_adapter import (
    ADKRunnerAdapter,
    _replace_agui_toolsets_in_tree,
    _shallow_copy_agent_tree,
)
from saas_agent.agent_runtime.session_adapter import AppScopedSessionAdapter
from saas_agent.config import Settings
from saas_agent.domain.models import AdkSessionBindingModel, AgentModel


def test_stage3_shallow_copy_and_replace_agui_toolset_descends_into_agent_tool() -> None:
    """`_shallow_copy_agent_tree` clones `AgentTool.agent` and replaces `AGUIToolset` inside nested `AgentTool`s."""
    nested_tool_agent = LlmAgent(
        name="tool_worker",
        model="gemini-2.5-flash",
        tools=[AGUIToolset()],
    )
    wrapper_node = LlmAgent(
        name="wf_orchestrator",
        model="gemini-2.5-flash",
        tools=[AgentTool(agent=nested_tool_agent)],
    )
    wf = Workflow(name="parent_wf", edges=[(START, wrapper_node)])

    copied = _shallow_copy_agent_tree(wf)
    assert isinstance(copied, Workflow)
    copied_orch = next(
        n for n in copied.graph.nodes if getattr(n, "name", "") == "wf_orchestrator"
    )
    copied_agent_tool = copied_orch.tools[0]
    assert isinstance(copied_agent_tool, AgentTool)
    assert copied_agent_tool is not wrapper_node.tools[0]
    assert copied_agent_tool.agent is not nested_tool_agent
    assert copied_agent_tool.agent.tools is not nested_tool_agent.tools

    q: asyncio.Queue[Any] = asyncio.Queue()
    replaced_root, proxies = _replace_agui_toolsets_in_tree(
        root_agent=copied,
        frontend_tools=[],
        event_queue=q,
        long_running_tool_ids=set(),
    )
    replaced_orch = next(
        n for n in replaced_root.graph.nodes if getattr(n, "name", "") == "wf_orchestrator"
    )
    assert len(proxies) == 1
    assert isinstance(replaced_orch.tools[0].agent.tools[0], ClientProxyToolset)
    # Cached original tree stays untouched
    assert isinstance(nested_tool_agent.tools[0], AGUIToolset)


def test_stage3_public_state_delta_and_snapshot_helpers() -> None:
    """State delta & snapshot builders filter processed message keys and escape JSON pointers."""
    delta_evt = ADKRunnerAdapter._build_state_delta_event(
        {
            "_ag_ui_processed_message:m1": True,
            "user:pref/theme~1": "dark",
        }
    )
    assert isinstance(delta_evt, StateDeltaEvent)
    assert delta_evt.type == EventType.STATE_DELTA
    assert delta_evt.model_dump(by_alias=True)["delta"] == [
        {"op": "add", "path": "/user:pref~1theme~01", "value": "dark"}
    ]

    assert ADKRunnerAdapter._build_state_delta_event({"_ag_ui_processed_message:x": 1}) is None

    snap_evt = ADKRunnerAdapter._build_state_snapshot_event(
        {
            "_ag_ui_processed_message:m2": True,
            "user:lang": "zh-CN",
        }
    )
    assert isinstance(snap_evt, StateSnapshotEvent)
    assert snap_evt.snapshot == {"user:lang": "zh-CN"}


@pytest.mark.asyncio
async def test_stage3_resume_and_live_pipelines_attach_agui_bridge_and_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`resume_adk_invocation_stream` keeps AGUIToolset & extra_tools; `run_live_stream` attaches BridgePlugin & extra_tools."""
    settings = Settings()
    session_adapter = AppScopedSessionAdapter(settings)
    adapter = ADKRunnerAdapter(session_adapter=session_adapter, settings=settings)

    def _extra_fn(x: str) -> str:
        return x

    agent_model = AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug="s3-pipe-agent",
        name="S3 Pipe Agent",
        template_type="llm_assistant",
        model_provider="mock",
        model_name="mock-fast",
        system_instruction="Be helpful.",
        enabled_tools=[],
        skills=[],
        mcp_servers=[],
        plugins=[],
        config={"enable_agui_frontend_tools": True},
        version=1,
    )
    binding = AdkSessionBindingModel(
        app_id=agent_model.app_id,
        user_id=uuid.uuid4(),
        conversation_id=uuid.uuid4(),
        agent_id=agent_model.id,
        adk_app_name="app_s3",
        adk_user_id="user_s3",
        adk_session_id="adksess_s3",
    )

    captured_calls: list[dict[str, Any]] = []

    async def _fake_stream(self_adapter: ADKRunnerAdapter, **kwargs: Any):
        captured_calls.append(kwargs)
        if False:
            yield None

    monkeypatch.setattr(ADKRunnerAdapter, "_stream_runner_with_translator", _fake_stream)

    async for _ in adapter.resume_adk_invocation_stream(
        agent_model=agent_model,
        session_binding=binding,
        business_thread_id=str(binding.conversation_id),
        run_id=str(uuid.uuid4()),
        adk_invocation_id="inv-abc",
        extra_tools=[_extra_fn],
    ):
        pass

    assert len(captured_calls) == 1
    resume_app = captured_calls[0]["adk_app"]
    assert any(isinstance(t, AGUIToolset) for t in resume_app.root_agent.tools)
    assert any(
        t is _extra_fn or getattr(t, "func", None) is _extra_fn
        for t in resume_app.root_agent.tools
    )
    assert any(isinstance(p, AguiProtocolBridgePlugin) for p in resume_app.plugins)

    from google.adk.agents.live_request_queue import LiveRequestQueue

    live_q = LiveRequestQueue()
    async for _ in adapter.run_live_stream(
        agent_model=agent_model,
        session_binding=binding,
        live_request_queue=live_q,
        business_thread_id=str(binding.conversation_id),
        run_id=str(uuid.uuid4()),
        extra_tools=[_extra_fn],
    ):
        pass

    assert len(captured_calls) == 2
    live_app = captured_calls[1]["adk_app"]
    assert captured_calls[1]["tracker"] is not None
    assert any(isinstance(p, AguiProtocolBridgePlugin) for p in live_app.plugins)
    assert any(
        t is _extra_fn or getattr(t, "func", None) is _extra_fn
        for t in live_app.root_agent.tools
    )
    await adapter.close()


def test_stage3_ws_start_run_projects_client_identifiers(
    test_settings: Settings,
) -> None:
    """WebSocket `start_run` with custom client `thread_id`/`run_id` projects those IDs on streamed events."""
    from fastapi.testclient import TestClient
    from sse_starlette.sse import AppStatus
    from saas_agent.main import create_app

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None

    app = create_app(test_settings)
    with TestClient(
        app,
        headers={"X-Platform-Admin-Key": test_settings.platform_admin_api_key or ""},
    ) as sync_client:
        t = sync_client.post(
            "/v1/apps",
            json={"slug": f"ws-proj-{uuid.uuid4().hex[:6]}", "name": "WS Proj"},
        ).json()
        headers = {"Authorization": f"Bearer {t['access_token']}"}
        agent = sync_client.post(
            "/v1/agents",
            headers=headers,
            json={"slug": f"ws-proj-ag-{uuid.uuid4().hex[:6]}", "name": "WS Agent"},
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
                        "threadId": "client-thread-xyz",
                        "runId": "client-run-123",
                        "state": {},
                        "messages": [
                            {"id": "m1", "role": "user", "content": "Hello WS"}
                        ],
                        "tools": [],
                        "context": [],
                        "forwardedProps": {},
                    },
                }
            )
            created = ws.receive_json()
            assert created["type"] == "run_created"

            seen_events: list[dict[str, Any]] = []
            while True:
                msg = ws.receive_json()
                if msg.get("type") == "agui_event":
                    ev = msg["event"]
                    seen_events.append(ev)
                    if ev.get("type") in ("RUN_FINISHED", "RUN_ERROR"):
                        break

        assert seen_events
        assert seen_events[0]["type"] == "RUN_STARTED"
        assert seen_events[0]["threadId"] == "client-thread-xyz"
        assert seen_events[0]["runId"] == "client-run-123"
        assert seen_events[-1]["type"] == "RUN_FINISHED"
        assert seen_events[-1]["threadId"] == "client-thread-xyz"
        assert seen_events[-1]["runId"] == "client-run-123"

