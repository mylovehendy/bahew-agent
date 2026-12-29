"""Automated Integration Tests for ADK v2.15 & AG-UI Native Audit Enhancements.

Verifies:
1. `AGUIToolset()` frontend tool discovery & execution + `GET /v1/conversations/{id}/state` (`adk_events_to_messages` + `get_user_state`)
2. Artifact REST API (`PostgresArtifactService`), `load_artifacts_tool`, `ToolCallIntegrityPlugin` HMAC verification, and `POST /v1/conversations/{id}/rewind` (`Runner.rewind_async`)
3. ADK native `FallbackModel` automatic failover on HTTP 429, ADK 2.0 `Workflow` templates (`sequential_workflow`/`parallel_workflow`/`loop_workflow`), and `RunConfig(telemetry=TelemetryConfig(...))`
4. `GET /v1/agents/{id}/capabilities`, `GET /v1/agents/{id}/agent-card`, and `POST /v1/agents/{id}/evaluate` (`LocalEvalService` + `InMemoryEvalSetsManager`)
5. ADK native `Runner.run_live` + `LiveRequestQueue` bidirectional live streaming
"""

from __future__ import annotations

import asyncio
from typing import Any

from google.adk.agents.live_request_queue import LiveRequestQueue
from google.adk.telemetry.context import ContentCapturingMode
from google.adk.workflow import JoinNode, Workflow
from google.genai import types
import httpx
import pytest

from tests.conftest import parse_sse_frames


async def _bootstrap_tenant(
    client: httpx.AsyncClient, slug_suffix: str
) -> dict[str, Any]:
    resp = await client.post(
        "/v1/apps",
        json={
            "name": f"Audit Tenant {slug_suffix}",
            "slug": f"audit-tenant-{slug_suffix}",
            "admin_email": f"admin@{slug_suffix}.example.com",
            "admin_display_name": "Audit Admin",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_agui_toolset_frontend_tool_execution_and_state_snapshot(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify `AGUIToolset()` exposes client-supplied `RunAgentInput.tools` to ADK and `/state` reconstructs AG-UI messages."""
    _app, client = app_client
    boot = await _bootstrap_tenant(client, "agui-toolset")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    agent_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": "agui-frontend-agent",
            "name": "AG-UI Frontend Tool Agent",
            "model_provider": "mock",
            "model_name": "mock-adk-model",
            "enabled_tools": ["calculate_math"],
            "config": {
                "enable_agui_frontend_tools": True,
                "emit_messages_snapshot": True,
            },
        },
    )
    assert agent_resp.status_code == 201, agent_resp.text
    agent_id = agent_resp.json()["id"]

    conv_resp = await client.post(
        "/v1/conversations",
        headers=headers,
        json={"agent_id": agent_id, "title": "Frontend Tool Conversation"},
    )
    assert conv_resp.status_code == 201
    conv_id = conv_resp.json()["id"]

    # Send RunAgentInput with a frontend tool definition and trigger [CALL_TOOL: ...]
    frontend_tools = [
        {
            "name": "open_billing_drawer",
            "description": "Open the billing drawer in the client UI",
            "parameters": {
                "type": "object",
                "properties": {"tab": {"type": "string"}},
                "required": ["tab"],
            },
        }
    ]
    run_resp = await client.post(
        f"/v1/conversations/{conv_id}/runs?stream=true",
        headers=headers,
        json={
            "agui_input": {
                "threadId": conv_id,
                "runId": "client_run_1",
                "state": {
                    "theme": "dark",
                    "app:forbidden": "x",
                    "user:forbidden": "y",
                },
                "messages": [
                    {
                        "id": "u_msg_1",
                        "role": "user",
                        "content": '[CALL_TOOL: open_billing_drawer | {"tab": "invoices"}]',
                    }
                ],
                "tools": frontend_tools,
                "context": [],
                "forwardedProps": {},
            }
        },
    )
    assert run_resp.status_code == 200
    frames = parse_sse_frames(run_resp.text)
    event_types = [f["data"]["type"] for f in frames]
    assert "RUN_STARTED" in event_types
    assert "TOOL_CALL_START" in event_types
    assert "RUN_FINISHED" in event_types

    tc_starts = [f["data"] for f in frames if f["data"]["type"] == "TOOL_CALL_START"]
    billing_tc = next(
        tc for tc in tc_starts if tc.get("toolCallName") == "open_billing_drawer"
    )
    # Ordinary AGUIToolset frontend tools must NOT falsely emit interrupt outcome
    assert frames[-1]["data"].get("outcome") is None
    run1_id = run_resp.headers["X-Run-Id"]
    for _ in range(20):
        r1_info = (await client.get(f"/v1/runs/{run1_id}", headers=headers)).json()
        if r1_info["status"] == "completed":
            break
        await asyncio.sleep(0.05)
    assert r1_info["status"] == "completed"

    # Turn 2: Submit client ToolMessage result back through ADKAgent
    run2_resp = await client.post(
        f"/v1/conversations/{conv_id}/runs?stream=true",
        headers=headers,
        json={
            "agui_input": {
                "threadId": conv_id,
                "runId": "client_run_2",
                "state": {"theme": "dark"},
                "messages": [
                    {
                        "id": "u_msg_1",
                        "role": "user",
                        "content": '[CALL_TOOL: open_billing_drawer | {"tab": "invoices"}]',
                    },
                    {
                        "id": "a_msg_1",
                        "role": "assistant",
                        "toolCalls": [
                            {
                                "id": billing_tc["toolCallId"],
                                "type": "function",
                                "function": {
                                    "name": "open_billing_drawer",
                                    "arguments": '{"tab": "invoices"}',
                                },
                            }
                        ],
                    },
                    {
                        "id": "t_msg_1",
                        "role": "tool",
                        "toolCallId": billing_tc["toolCallId"],
                        "content": '{"opened": true, "tab": "invoices"}',
                    },
                ],
                "tools": frontend_tools,
                "context": [],
                "forwardedProps": {},
            }
        },
    )
    assert run2_resp.status_code == 200
    frames2 = parse_sse_frames(run2_resp.text)
    assert frames2[-1]["data"]["type"] == "RUN_FINISHED"
    txt2 = "".join(
        f["data"].get("delta", "")
        for f in frames2
        if f["data"]["type"] == "TEXT_MESSAGE_CONTENT"
    )
    assert "open_billing_drawer" in txt2

    # Verify GET /v1/conversations/{id}/state returns session state and AG-UI message history
    state_resp = await client.get(
        f"/v1/conversations/{conv_id}/state",
        headers=headers,
    )
    assert state_resp.status_code == 200, state_resp.text
    state_body = state_resp.json()
    assert state_body["conversation_id"] == conv_id
    assert state_body["state"].get("theme") == "dark"
    assert "app:forbidden" not in state_body["state"]
    assert "user:forbidden" not in state_body["user_state"]
    assert state_body["event_count"] >= 2
    assert len(state_body["messages"]) >= 1


@pytest.mark.asyncio
async def test_artifacts_rest_api_tool_call_integrity_and_session_rewind(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify Artifact REST endpoints, `load_artifacts_tool`, `ToolCallIntegrityPlugin`, and `Runner.rewind_async`."""
    _app, client = app_client
    boot = await _bootstrap_tenant(client, "artifacts-rewind")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    agent_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": "artifact-rewind-agent",
            "name": "Artifact & Rewind Agent",
            "model_provider": "mock",
            "model_name": "mock-adk-model",
            "enabled_tools": ["calculate_math", "load_artifacts"],
            "plugins": ["tool_call_integrity", "reflect_retry_model"],
            "config": {"artifacts_enabled": True},
        },
    )
    assert agent_resp.status_code == 201, agent_resp.text
    agent_id = agent_resp.json()["id"]

    conv_resp = await client.post(
        "/v1/conversations",
        headers=headers,
        json={"agent_id": agent_id, "title": "Artifact Rewind Session"},
    )
    assert conv_resp.status_code == 201
    conv_id = conv_resp.json()["id"]

    # 1. Save two versions of an artifact via REST API
    v0_resp = await client.post(
        f"/v1/conversations/{conv_id}/artifacts",
        headers=headers,
        json={
            "filename": "spec.txt",
            "mime_type": "text/plain",
            "content_text": "Spec Version 0 Content",
            "custom_metadata": {"author": "alice"},
        },
    )
    assert v0_resp.status_code == 201, v0_resp.text
    assert v0_resp.json()["version"] == 0

    v1_resp = await client.post(
        f"/v1/conversations/{conv_id}/artifacts",
        headers=headers,
        json={
            "filename": "spec.txt",
            "mime_type": "text/plain",
            "content_text": "Spec Version 1 Updated",
            "custom_metadata": {"author": "bob"},
        },
    )
    assert v1_resp.status_code == 201, v1_resp.text
    assert v1_resp.json()["version"] == 1

    list_resp = await client.get(
        f"/v1/conversations/{conv_id}/artifacts",
        headers=headers,
    )
    assert list_resp.status_code == 200
    assert "spec.txt" in list_resp.json()

    versions_resp = await client.get(
        f"/v1/conversations/{conv_id}/artifacts/spec.txt/versions",
        headers=headers,
    )
    assert versions_resp.status_code == 200
    assert [v["version"] for v in versions_resp.json()] == [0, 1]

    get_v0 = await client.get(
        f"/v1/conversations/{conv_id}/artifacts/spec.txt?version=0",
        headers=headers,
    )
    assert get_v0.status_code == 200
    assert get_v0.json()["content_text"] == "Spec Version 0 Content"

    get_latest = await client.get(
        f"/v1/conversations/{conv_id}/artifacts/spec.txt",
        headers=headers,
    )
    assert get_latest.status_code == 200
    assert get_latest.json()["content_text"] == "Spec Version 1 Updated"

    # 2. Run Turn 1 with ToolCallIntegrityPlugin active
    turn1_resp = await client.post(
        f"/v1/conversations/{conv_id}/runs?stream=true",
        headers=headers,
        json={"message": "[CALL_MATH: 20 + 22]"},
    )
    assert turn1_resp.status_code == 200
    turn1_frames = parse_sse_frames(turn1_resp.text)
    assert any(
        f["data"].get("type") == "TOOL_CALL_RESULT" and "42" in str(f["data"].get("content"))
        for f in turn1_frames
    )

    state_after_turn1 = (
        await client.get(f"/v1/conversations/{conv_id}/state", headers=headers)
    ).json()
    messages_after_turn1 = len(state_after_turn1["messages"])
    assert messages_after_turn1 >= 2

    # 3. Run Turn 2 and capture its adk_invocation_id
    turn2_create = await client.post(
        f"/v1/conversations/{conv_id}/runs",
        headers=headers,
        json={"message": "Second turn message to be rewound"},
    )
    assert turn2_create.status_code == 202
    turn2_run_id = turn2_create.json()["id"]

    turn2_stream = await client.get(
        f"/v1/runs/{turn2_run_id}/events",
        headers=headers,
    )
    assert turn2_stream.status_code == 200

    turn2_info = (await client.get(f"/v1/runs/{turn2_run_id}", headers=headers)).json()
    turn2_inv_id = turn2_info["adk_invocation_id"]
    assert turn2_inv_id

    # 4. Rewind before Turn 2's invocation_id via ADK Runner.rewind_async
    rewind_resp = await client.post(
        f"/v1/conversations/{conv_id}/rewind",
        headers=headers,
        json={"rewind_before_invocation_id": turn2_inv_id},
    )
    assert rewind_resp.status_code == 200, rewind_resp.text
    rewound_state = rewind_resp.json()
    assert not any(
        "Second turn message to be rewound" in str(m)
        for m in rewound_state["messages"]
    )

    # 5. Delete artifact
    del_resp = await client.delete(
        f"/v1/conversations/{conv_id}/artifacts/spec.txt",
        headers=headers,
    )
    assert del_resp.status_code == 204
    list_after_del = await client.get(
        f"/v1/conversations/{conv_id}/artifacts",
        headers=headers,
    )
    assert "spec.txt" not in list_after_del.json()


@pytest.mark.asyncio
async def test_adk_fallback_model_and_multi_agent_templates_and_telemetry_config(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify ADK native `FallbackModel` automatic failover on 429, multi-agent templates, and `TelemetryConfig`."""
    app, client = app_client
    boot = await _bootstrap_tenant(client, "fallback-telemetry")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    agent_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": "fallback-model-agent",
            "name": "Fallback Model Agent",
            "model_provider": "mock",
            "model_name": "mock-primary-model",
            "enabled_tools": ["calculate_math"],
            "config": {
                "fallback_models": ["mock-fallback-model"],
                "otel_capture_content": "SPAN_ONLY",
                "otel_experimental_telemetry": True,
                "run_config": {
                    "max_llm_calls": 15,
                    "tool_thread_pool_max_workers": 4,
                    "num_recent_events": 20,
                },
                "events_compaction": {
                    "compaction_interval": 3,
                },
            },
        },
    )
    assert agent_resp.status_code == 201, agent_resp.text
    agent_id = agent_resp.json()["id"]

    conv_resp = await client.post(
        "/v1/conversations",
        headers=headers,
        json={"agent_id": agent_id, "title": "Fallback Failover Test"},
    )
    assert conv_resp.status_code == 201
    conv_id = conv_resp.json()["id"]

    # Primary model raises HTTP 429 ClientError on [SIMULATE_PRIMARY_429],
    # and ADK's native FallbackModel automatically fails over to mock-fallback-model!
    stream_resp = await client.post(
        f"/v1/conversations/{conv_id}/runs?stream=true",
        headers=headers,
        json={"message": "[SIMULATE_PRIMARY_429] Verify automatic model failover"},
    )
    assert stream_resp.status_code == 200
    frames = parse_sse_frames(stream_resp.text)
    full_text = "".join(
        f["data"].get("delta", "")
        for f in frames
        if f["data"].get("type") == "TEXT_MESSAGE_CONTENT"
    )
    assert "Processed: [SIMULATE_PRIMARY_429] Verify automatic model failover" in full_text

    # Verify ADKRunnerAdapter._build_adk_run_config and multi-agent templates
    runner_adapter = app.state.runner_adapter
    db_manager = app.state.db_manager
    from saas_agent.domain.repositories import AgentRepository
    import uuid

    async with db_manager.session(app_id=uuid.UUID(boot["app_id"])) as db_sess:
        repo = AgentRepository(db_sess)
        agent_model = await repo.get_agent(
            uuid.UUID(boot["app_id"]), uuid.UUID(agent_id)
        )
        run_cfg = runner_adapter._build_adk_run_config(agent_model)
        assert run_cfg.telemetry is not None
        assert run_cfg.telemetry.capture_message_content == ContentCapturingMode.SPAN_ONLY
        assert run_cfg.telemetry.adk_experimental_telemetry_opt_in is True
        assert run_cfg.max_llm_calls == 15
        assert run_cfg.tool_thread_pool_config is not None
        assert run_cfg.tool_thread_pool_config.max_workers == 4

        compaction_cfg = runner_adapter._build_compaction_config(agent_model)
        assert compaction_cfg is not None
        assert compaction_cfg.compaction_interval == 3
        assert compaction_cfg.overlap_size == 1

        # Verify ADK 2.0 Workflow templates and strict rejection of removed ADK 1.x templates
        from saas_agent.domain.exceptions import DomainError

        for legacy_tmpl in ("sequential_agent", "parallel_agent", "loop_agent"):
            agent_model.template_type = legacy_tmpl
            with pytest.raises(DomainError, match="no longer supported"):
                runner_adapter.build_adk_agent_tree(agent_model)

        agent_model.template_type = "sequential_workflow"
        seq_wf = runner_adapter.build_adk_agent_tree(agent_model)
        assert isinstance(seq_wf, Workflow)

        agent_model.template_type = "parallel_workflow"
        par_wf = runner_adapter.build_adk_agent_tree(agent_model)
        assert isinstance(par_wf, Workflow)
        assert any(isinstance(node, JoinNode) for node in par_wf.graph.nodes)

        agent_model.template_type = "loop_workflow"
        loop_wf = runner_adapter.build_adk_agent_tree(agent_model)
        assert isinstance(loop_wf, Workflow)


@pytest.mark.asyncio
async def test_agent_capabilities_a2a_card_and_adk_local_eval_service(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify `/capabilities`, `/agent-card`, and `/evaluate` (`LocalEvalService` + `InMemoryEvalSetsManager`)."""
    _app, client = app_client
    boot = await _bootstrap_tenant(client, "eval-a2a")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    agent_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": "eval-math-agent",
            "name": "Eval Math Agent",
            "description": "Evaluated ADK Math Agent",
            "model_provider": "mock",
            "model_name": "mock-adk-model",
            "enabled_tools": ["calculate_math", "get_current_time"],
        },
    )
    assert agent_resp.status_code == 201
    agent_id = agent_resp.json()["id"]

    caps_resp = await client.get(f"/v1/agents/{agent_id}/capabilities", headers=headers)
    assert caps_resp.status_code == 200
    caps = caps_resp.json()
    assert caps["resumable"] is True
    assert caps["live_bidi_streaming"] is True
    assert caps["agui_frontend_tools_enabled"] is True

    card_resp = await client.get(f"/v1/agents/{agent_id}/agent-card", headers=headers)
    assert card_resp.status_code == 200
    card = card_resp.json()
    assert card["name"] == "eval_math_agent"
    assert card["capabilities"]["streaming"] is True
    assert len(card["skills"]) >= 1

    eval_resp = await client.post(
        f"/v1/agents/{agent_id}/evaluate",
        headers=headers,
        json={
            "eval_set_id": "math_trajectory_suite",
            "tool_trajectory_threshold": 1.0,
            "cases": [
                {
                    "eval_id": "math_case_1",
                    "user_query": "[CALL_MATH: 6 * 7]",
                    "expected_tool_calls": [
                        {"name": "calculate_math", "args": {"expression": "6 * 7"}}
                    ],
                }
            ],
        },
    )
    assert eval_resp.status_code == 200, eval_resp.text
    eval_body = eval_resp.json()
    assert len(eval_body["cases"]) == 1
    case_res = eval_body["cases"][0]
    assert case_res["eval_id"] == "math_case_1"
    assert case_res["final_eval_status"] == "PASSED"
    assert case_res["overall_metrics"][0]["score"] == 1.0


@pytest.mark.asyncio
async def test_adk_runner_run_live_bidirectional_streaming(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify ADK native `Runner.run_live` + `LiveRequestQueue` bidirectional streaming via `ADKRunnerAdapter.run_live_stream`."""
    app, client = app_client
    boot = await _bootstrap_tenant(client, "live-bidi")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    agent_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": "live-bidi-agent",
            "name": "Live Bidi Agent",
            "model_provider": "mock",
            "model_name": "mock-adk-model",
            "enabled_tools": [],
        },
    )
    assert agent_resp.status_code == 201
    agent_id = agent_resp.json()["id"]

    conv_resp = await client.post(
        "/v1/conversations",
        headers=headers,
        json={"agent_id": agent_id, "title": "Live Bidi Session"},
    )
    assert conv_resp.status_code == 201
    conv_id = conv_resp.json()["id"]

    import uuid
    from saas_agent.domain.repositories import AgentRepository

    tenant_uuid = uuid.UUID(boot["app_id"])
    user_uuid = uuid.UUID(boot["default_user_id"])
    conv_uuid = uuid.UUID(conv_id)
    agent_uuid = uuid.UUID(agent_id)

    db_manager = app.state.db_manager
    session_adapter = app.state.session_adapter
    runner_adapter = app.state.runner_adapter

    async with db_manager.session(app_id=tenant_uuid) as db_sess:
        agent_model = await AgentRepository(db_sess).get_agent(tenant_uuid, agent_uuid)
        binding = await session_adapter.ensure_session_for_conversation(
            db_sess,
            app_id=tenant_uuid,
            user_id=user_uuid,
            conversation_id=conv_uuid,
            agent_id=agent_uuid,
        )

    live_queue = LiveRequestQueue()

    async def _feed_live_inputs() -> None:
        await asyncio.sleep(0.05)
        live_queue.send_content(
            types.Content(
                role="user",
                parts=[types.Part.from_text(text="Hello Live ADK Stream")],
            )
        )
        await asyncio.sleep(0.05)
        live_queue.send_realtime(
            types.Blob(mime_type="audio/pcm", data=b"\x00\x01\x02\x03")
        )
        await asyncio.sleep(0.05)
        live_queue.close()

    feeder_task = asyncio.create_task(_feed_live_inputs())
    collected_events = []
    async for evt in runner_adapter.run_live_stream(
        agent_model=agent_model,
        session_binding=binding,
        live_request_queue=live_queue,
        business_thread_id=conv_id,
        run_id="live_run_01",
    ):
        collected_events.append(evt)
    await feeder_task

    evt_types = [e.type.value if hasattr(e.type, "value") else str(e.type) for e in collected_events]
    assert "RUN_STARTED" in evt_types
    assert "TEXT_MESSAGE_CONTENT" in evt_types
    assert "RUN_FINISHED" in evt_types

    combined_live_text = "".join(
        getattr(e, "delta", "") for e in collected_events if getattr(e, "delta", None)
    )
    assert "Live processed (mock-adk-model): Hello Live ADK Stream" in combined_live_text
    assert "Live realtime blob (audio/pcm, 4 bytes)" in combined_live_text


@pytest.mark.asyncio
async def test_saas_load_artifacts_tool_prevents_dynamic_instruction_loop_and_preserves_followup() -> None:
    """Verify `SaasLoadArtifactsTool` prevents post-load re-invocation loops under DYNAMIC_INSTRUCTION_ROUTING."""
    import json
    from unittest.mock import AsyncMock, MagicMock

    from google.adk.agents import LlmAgent
    from google.adk.apps import App, ResumabilityConfig
    from google.adk.artifacts import InMemoryArtifactService
    from google.adk.features import FeatureName
    from google.adk.features._feature_registry import temporary_feature_override
    from google.adk.integrations.openai import OpenAILlm
    from google.adk.memory import InMemoryMemoryService
    from google.adk.models.llm_request import LlmRequest
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.adk.tools.load_memory_tool import load_memory_tool
    from google.adk.tools.preload_memory_tool import preload_memory_tool
    from google.adk.tools.tool_context import ToolContext
    from openai import AsyncOpenAI

    from saas_agent.agent_runtime.builtin_tools import (
        SaasLoadArtifactsTool,
        load_artifacts_tool,
        resolve_builtin_tools,
    )

    resolved = resolve_builtin_tools(["load_artifacts"])
    assert len(resolved) == 1
    assert isinstance(resolved[0], SaasLoadArtifactsTool)
    assert resolved[0] is load_artifacts_tool

    captured_requests: list[dict[str, Any]] = []
    call_counter = 0

    async def _fake_openai_create(**kwargs: Any) -> Any:
        nonlocal call_counter
        call_counter += 1
        captured_requests.append(json.loads(json.dumps(kwargs, default=str)))

        msg = MagicMock()
        choice = MagicMock()
        choice.message = msg
        resp = MagicMock()
        resp.choices = [choice]
        resp.usage = None

        if call_counter in (1, 3):
            choice.finish_reason = "tool_calls"
            msg.content = None
            tc = MagicMock()
            tc.id = f"call_art_{call_counter}"
            tc.function = MagicMock()
            tc.function.name = "load_artifacts"
            tc.function.arguments = json.dumps({"artifact_names": ["incident_log.txt"]})
            msg.tool_calls = [tc]
        else:
            choice.finish_reason = "stop"
            msg.content = f"Answer on call {call_counter}: DB pool exhausted by billing_sync_job."
            msg.tool_calls = []
        return resp

    client = AsyncOpenAI(api_key="sk-test-artifacts")
    client.chat.completions.create = AsyncMock(side_effect=_fake_openai_create)

    llm = OpenAILlm(model="gpt-5.6-sol", client=client)
    agent = LlmAgent(
        name="artifact_loop_guard_agent",
        model=llm,
        instruction="Answer artifact questions.",
        tools=[preload_memory_tool, load_artifacts_tool, load_memory_tool],
    )
    adk_app = App(
        name="artifact_loop_app",
        root_agent=agent,
        resumability_config=ResumabilityConfig(is_resumable=True),
    )
    sess_svc = InMemorySessionService()
    art_svc = InMemoryArtifactService()
    mem_svc = InMemoryMemoryService()

    await sess_svc.create_session(
        app_name="artifact_loop_app", user_id="u1", session_id="s1"
    )
    await art_svc.save_artifact(
        app_name="artifact_loop_app",
        user_id="u1",
        session_id="s1",
        filename="incident_log.txt",
        artifact=types.Part(
            inline_data=types.Blob(
                mime_type="text/plain",
                data=b"CRITICAL api-gateway: 503 due to billing_sync_job",
            )
        ),
    )
    seed_sess = await sess_svc.create_session(
        app_name="artifact_loop_app",
        user_id="u1",
        session_id="seed_mem",
    )
    from google.adk.events.event import Event as ADKEvent

    await sess_svc.append_event(
        seed_sess,
        ADKEvent(
            author="user",
            content=types.Content(
                role="user", parts=[types.Part.from_text(text="incident_log.txt context")]
            ),
        ),
    )
    await mem_svc.add_session_to_memory(seed_sess)

    runner = Runner(
        app=adk_app,
        session_service=sess_svc,
        artifact_service=art_svc,
        memory_service=mem_svc,
    )

    with temporary_feature_override(FeatureName.DYNAMIC_INSTRUCTION_ROUTING, True):
        # Turn 1: initial artifact question
        t1_texts: list[str] = []
        async for ev in runner.run_async(
            user_id="u1",
            session_id="s1",
            new_message=types.Content(
                role="user",
                parts=[types.Part.from_text(text="Read incident_log.txt and summarize.")],
            ),
        ):
            if ev.content and not ev.partial:
                for p in ev.content.parts or []:
                    if p.text:
                        t1_texts.append(p.text)

        # Turn 2: follow-up question in same session must still advertise load_artifacts
        t2_texts: list[str] = []
        async for ev in runner.run_async(
            user_id="u1",
            session_id="s1",
            new_message=types.Content(
                role="user",
                parts=[types.Part.from_text(text="Which job caused it in incident_log.txt?")],
            ),
        ):
            if ev.content and not ev.partial:
                for p in ev.content.parts or []:
                    if p.text:
                        t2_texts.append(p.text)

    assert len(captured_requests) == 4
    assert "billing_sync_job" in "".join(t1_texts)
    assert "billing_sync_job" in "".join(t2_texts)

    # REQ 2 (post-tool step of Turn 1): must NOT inject "Always call load_artifacts" after tool output
    req2_msgs = captured_requests[1]["messages"]
    tool_msgs = [m for m in req2_msgs if m.get("role") == "tool"]
    assert len(tool_msgs) == 1
    assert "attached in the user message below" in tool_msgs[0]["content"]
    assert "call load_artifacts tool again" not in tool_msgs[0]["content"]
    assert not any(
        "Always call load_artifacts" in str(m.get("content", ""))
        for m in req2_msgs
    )
    assert any(
        m.get("role") == "user" and "Artifact incident_log.txt is:" in str(m.get("content", ""))
        for m in req2_msgs
    )

    # REQ 3 (Turn 2 initial step): must re-advertise available artifacts so follow-up reloads
    req3_msgs = captured_requests[2]["messages"]
    assert any(
        "You have a list of artifacts:" in str(m.get("content", ""))
        for m in req3_msgs
    )

    # Persisted session events must still retain ADK's canonical status for future turns
    persisted = await sess_svc.get_session(
        app_name="artifact_loop_app", user_id="u1", session_id="s1"
    )
    assert persisted is not None
    persisted_fr_statuses = [
        p.function_response.response.get("status")
        for ev in persisted.events
        for p in (ev.content.parts if ev.content and ev.content.parts else [])
        if p.function_response and p.function_response.name == "load_artifacts"
    ]
    assert persisted_fr_statuses
    assert all("temporarily inserted and removed" in s for s in persisted_fr_statuses)

    # Edge cases: trailing transient content before load_artifacts & missing artifact filename
    class _StubCtx:
        async def list_artifacts(self) -> list[str]:
            return ["incident_log.txt"]

        async def load_artifact(self, name: str) -> types.Part | None:
            if name == "incident_log.txt":
                return types.Part.from_text(text="log body")
            return None

    transient_mem = types.Content(
        role="user", parts=[types.Part.from_text(text="past memory snippet")]
    )
    fr_content = types.Content(
        role="user",
        parts=[
            types.Part(
                function_response=types.FunctionResponse(
                    name="load_artifacts",
                    response={"artifact_names": ["incident_log.txt"], "status": "old"},
                )
            )
        ],
    )
    req_with_transient = LlmRequest(contents=[fr_content, transient_mem])
    req_with_transient._transient_user_contents.append(transient_mem)
    await load_artifacts_tool.process_llm_request(
        tool_context=_StubCtx(),  # type: ignore[arg-type]
        llm_request=req_with_transient,
    )
    assert any(
        "Artifact incident_log.txt is:" in (p.text or "")
        for c in req_with_transient.contents
        for p in (c.parts or [])
    )
    assert not req_with_transient._dynamic_instructions

    missing_fr = types.Content(
        role="user",
        parts=[
            types.Part(
                function_response=types.FunctionResponse(
                    name="load_artifacts",
                    response={"artifact_names": ["missing.txt"], "status": "old"},
                )
            )
        ],
    )
    req_missing = LlmRequest(contents=[missing_fr])
    await load_artifacts_tool.process_llm_request(
        tool_context=_StubCtx(),  # type: ignore[arg-type]
        llm_request=req_missing,
    )
    assert "none of the requested artifacts were found" in str(
        req_missing.contents[0].parts[0].function_response.response.get("status")
    )

    # Verify official callbacks (`process_artifact_names` & `process_artifact`) work natively
    # and user-scoped withheld artifacts cannot be bypassed via bare names.
    class _ScopedStubCtx:
        async def list_artifacts(self) -> list[str]:
            return ["public.txt", "user:secret.txt"]

        async def load_artifact(self, name: str) -> types.Part | None:
            if name == "public.txt":
                return types.Part.from_text(text="raw public")
            if name == "user:secret.txt":
                return types.Part.from_text(text="secret payload")
            return None

    filtered_tool = SaasLoadArtifactsTool(
        process_artifact_names=lambda names: [n for n in names if n == "public.txt"],
        process_artifact=lambda part, name: types.Part.from_text(
            text=f"redacted:{name}:{part.text}"
        ),
    )
    filtered_req = LlmRequest(
        contents=[
            types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            name="load_artifacts",
                            response={
                                "artifact_names": ["public.txt", "secret.txt"],
                                "status": "old",
                            },
                        )
                    )
                ],
            )
        ]
    )
    await filtered_tool.process_llm_request(
        tool_context=_ScopedStubCtx(),  # type: ignore[arg-type]
        llm_request=filtered_req,
    )
    injected_texts = [
        p.text
        for c in filtered_req.contents
        for p in (c.parts or [])
        if p.text
    ]
    assert "redacted:public.txt:raw public" in injected_texts
    assert not any("secret" in t for t in injected_texts)

    # Verify ADK 2.0 Workflow Runtime + OpenAILlm + load_artifacts works without looping
    from google.adk.workflow import START, Workflow

    wf_calls = 0

    async def _fake_wf_openai_create(**kwargs: Any) -> Any:
        nonlocal wf_calls
        wf_calls += 1
        msg = MagicMock()
        choice = MagicMock()
        choice.message = msg
        resp = MagicMock()
        resp.choices = [choice]
        resp.usage = None
        if wf_calls == 1:
            choice.finish_reason = "tool_calls"
            msg.content = None
            tc = MagicMock()
            tc.id = "call_wf_1"
            tc.function = MagicMock()
            tc.function.name = "load_artifacts"
            tc.function.arguments = json.dumps({"artifact_names": ["incident_log.txt"]})
            msg.tool_calls = [tc]
        else:
            choice.finish_reason = "stop"
            msg.content = "Workflow summary: billing_sync_job caused 503."
            msg.tool_calls = []
        return resp

    wf_client = AsyncOpenAI(api_key="sk-test-wf")
    wf_client.chat.completions.create = AsyncMock(side_effect=_fake_wf_openai_create)
    wf_llm_node = LlmAgent(
        name="wf_artifact_reader",
        model=OpenAILlm(model="gpt-5.6-sol", client=wf_client),
        instruction="Read artifacts and summarize.",
        tools=[load_artifacts_tool],
    )
    wf = Workflow(name="artifact_wf", edges=[(START, wf_llm_node)])
    wf_app = App(
        name="artifact_wf_app",
        root_agent=wf,
        resumability_config=ResumabilityConfig(is_resumable=True),
    )
    await sess_svc.create_session(app_name="artifact_wf_app", user_id="u1", session_id="s_wf")
    await art_svc.save_artifact(
        app_name="artifact_wf_app",
        user_id="u1",
        session_id="s_wf",
        filename="incident_log.txt",
        artifact=types.Part(
            inline_data=types.Blob(
                mime_type="text/plain",
                data=b"CRITICAL api-gateway: 503 due to billing_sync_job",
            )
        ),
    )
    wf_runner = Runner(
        app=wf_app,
        session_service=sess_svc,
        artifact_service=art_svc,
    )
    wf_texts: list[str] = []
    with temporary_feature_override(FeatureName.DYNAMIC_INSTRUCTION_ROUTING, True):
        async for ev in wf_runner.run_async(
            user_id="u1",
            session_id="s_wf",
            new_message=types.Content(
                role="user",
                parts=[types.Part.from_text(text="Summarize incident_log.txt")],
            ),
        ):
            if ev.content and not ev.partial:
                for p in ev.content.parts or []:
                    if p.text:
                        wf_texts.append(p.text)
    assert wf_calls == 2
    assert "billing_sync_job" in "".join(wf_texts)
