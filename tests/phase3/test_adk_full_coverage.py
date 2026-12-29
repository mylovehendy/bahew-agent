"""Comprehensive Phase 3 Tests for Full Official Google ADK v2.15 & AG-UI Coverage.

Covers:
1. Human Input (`request_input` / `adk_request_input`), `get_user_choice`, and Interactive Credential Auth (`adk_request_credential`)
2. ADK 2.0 Declarative `graph_workflow` (`Workflow`, `Edge`, `DEFAULT_ROUTE`, `JoinNode`, `RetryConfig`, `RequestInput` pause/resume)
3. `LlmAgent` native fields (`output_schema`, `BuiltInPlanner`, `PlanReActPlanner`, `ExampleTool`, `ManagedAgent`), `exit_loop`, and declarative `callbacks` (`guardrail_blocklist`, `pii_redact`, `tool_arg_guard`)
4. `OpenAPIToolset`, gated `ExecuteBashTool`, and `EnvironmentToolset` (`LocalEnvironment`, `E2BEnvironment`)
5. Full `RunConfig` (Live audio/speech/VAD/proactivity/service_tier) + WebSocket Live BIDI flow
6. A2A Server (`/.well-known/agent-card.json`, `POST /v1/agents/{id}/a2a`: `message/send`, `message/stream`, `tasks/get`)
7. Full `LocalEvalService` multi-metrics + `GridSearchAgentOptimizer` (`POST /v1/agents/{id}/optimize`)
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
import uuid

from ag_ui.core import EventType
from asgi_lifespan import LifespanManager
from google.adk.agents import ManagedAgent
from google.adk.planners import BuiltInPlanner, PlanReActPlanner
from google.adk.tools.openapi_tool.openapi_spec_parser.openapi_toolset import OpenAPIToolset
from google.adk.workflow import Workflow
from google.genai import types
import httpx
import pytest
from sqlalchemy import text
from starlette.testclient import TestClient

from saas_agent.agent_runtime.mcp_skills import build_environment_toolset, build_openapi_toolset
from saas_agent.config import Settings
from saas_agent.domain.exceptions import PermissionDeniedError
from saas_agent.domain.models import AgentModel, BusinessBase
from saas_agent.main import create_app
from tests.conftest import parse_sse_frames


async def _bootstrap_tenant(
    client: httpx.AsyncClient, slug_suffix: str
) -> dict[str, Any]:
    resp = await client.post(
        "/v1/apps",
        json={
            "name": f"Phase3 Tenant {slug_suffix}",
            "slug": f"phase3-{slug_suffix}",
            "admin_email": f"admin@{slug_suffix}.example.com",
            "admin_display_name": "Phase3 Admin",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _wait_for_run_status(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    run_id: str,
    target_statuses: set[str],
) -> dict[str, Any]:
    last = {}
    for _ in range(50):
        resp = await client.get(f"/v1/runs/{run_id}", headers=headers)
        assert resp.status_code == 200
        last = resp.json()
        if last["status"] in target_statuses:
            return last
        await asyncio.sleep(0.05)
    raise AssertionError(f"Run {run_id} stayed in {last.get('status')} instead of {target_statuses}")


@pytest.mark.asyncio
async def test_request_input_user_choice_and_credential_auth_flow(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify `adk_request_input`, `get_user_choice`, and `adk_request_credential` pause & resume over AG-UI."""
    _app, client = app_client
    boot = await _bootstrap_tenant(client, "hitl-auth")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "hitl-auth-agent",
                "name": "HITL & Auth Agent",
                "enabled_tools": [
                    "request_input",
                    "get_user_choice",
                    "authenticated_service_echo",
                ],
            },
        )
    ).json()

    # 1. request_input -> human_input interrupt -> resume
    conv1 = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"], "title": "RequestInput Conv"},
        )
    ).json()
    r1 = (
        await client.post(
            f"/v1/conversations/{conv1['id']}/runs",
            headers=headers,
            json={"message": "Need detail [CALL_REQUEST_INPUT: Provide target region]"},
        )
    ).json()
    paused1 = await _wait_for_run_status(client, headers, r1["id"], {"paused"})
    int1 = paused1["interrupt_payload"]["interrupts"][0]
    assert int1["reason"] == "human_input"
    assert int1["message"] == "Provide target region"

    res1 = (
        await client.post(
            f"/v1/runs/{r1['id']}/resume",
            headers=headers,
            json={"interrupt_id": int1["id"], "payload": {"answer": "us-central1"}},
        )
    ).json()
    done1 = await _wait_for_run_status(client, headers, res1["id"], {"completed"})
    assert done1["parent_run_id"] == r1["id"]
    sse1 = parse_sse_frames((await client.get(f"/v1/runs/{res1['id']}/events", headers=headers)).text)
    txt1 = "".join(f["data"].get("delta", "") for f in sse1 if f["data"].get("type") == "TEXT_MESSAGE_CONTENT")
    assert "us-central1" in txt1

    # 2. get_user_choice -> user_choice interrupt -> resume
    conv2 = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"], "title": "UserChoice Conv"},
        )
    ).json()
    r2 = (
        await client.post(
            f"/v1/conversations/{conv2['id']}/runs",
            headers=headers,
            json={"message": "Choose plan [CALL_USER_CHOICE: Starter|Enterprise]"},
        )
    ).json()
    paused2 = await _wait_for_run_status(client, headers, r2["id"], {"paused"})
    int2 = paused2["interrupt_payload"]["interrupts"][0]
    assert int2["reason"] == "user_choice"
    assert int2["metadata"]["options"] == ["Starter", "Enterprise"]

    res2 = (
        await client.post(
            f"/v1/runs/{r2['id']}/resume",
            headers=headers,
            json={"interrupt_id": int2["id"], "payload": {"choice": "Enterprise"}},
        )
    ).json()
    await _wait_for_run_status(client, headers, res2["id"], {"completed"})
    sse2 = parse_sse_frames((await client.get(f"/v1/runs/{res2['id']}/events", headers=headers)).text)
    txt2 = "".join(f["data"].get("delta", "") for f in sse2 if f["data"].get("type") == "TEXT_MESSAGE_CONTENT")
    assert "Enterprise" in txt2

    # 3. AuthenticatedFunctionTool -> adk_request_credential -> resume with AuthCredential
    conv3 = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"], "title": "CredentialAuth Conv"},
        )
    ).json()
    r3 = (
        await client.post(
            f"/v1/conversations/{conv3['id']}/runs",
            headers=headers,
            json={"message": "Fetch [CALL_AUTH_TOOL: billing_ledger]"},
        )
    ).json()
    paused3 = await _wait_for_run_status(client, headers, r3["id"], {"paused"})
    int3 = paused3["interrupt_payload"]["interrupts"][0]
    assert int3["reason"] == "credential"

    res3 = (
        await client.post(
            f"/v1/runs/{r3['id']}/resume",
            headers=headers,
            json={
                "interrupt_id": int3["id"],
                "payload": {
                    "auth_type": "http",
                    "http": {
                        "scheme": "bearer",
                        "credentials": {"token": "tok-secret-9876"},
                    },
                },
            },
        )
    ).json()
    await _wait_for_run_status(client, headers, res3["id"], {"completed"})
    sse3 = parse_sse_frames((await client.get(f"/v1/runs/{res3['id']}/events", headers=headers)).text)
    assert any(
        f["data"].get("type") == "TOOL_CALL_RESULT"
        and "bearer:tok-***" in str(f["data"].get("content", ""))
        for f in sse3
    )


@pytest.mark.asyncio
async def test_declarative_graph_workflow_routing_join_and_human_input(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify ADK 2.0 `graph_workflow` with conditional router, fan-out, JoinNode, RetryConfig, and RequestInput."""
    app, client = app_client
    boot = await _bootstrap_tenant(client, "graph-wf")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "declarative-graph-wf",
                "name": "Declarative Graph Workflow",
                "template_type": "graph_workflow",
                "config": {
                    "workflow": {
                        "max_concurrency": 4,
                        "retry_config": {"max_attempts": 2, "initial_delay": 0.01},
                        "nodes": [
                            {
                                "name": "classify_route",
                                "kind": "router",
                                "rules": [
                                    {"contains": "VIP", "route": "vip_path"},
                                ],
                                "default_route": "__DEFAULT__",
                            },
                            {
                                "name": "vip_branch_a",
                                "kind": "transform",
                                "template": "VIP-A({{input}})",
                            },
                            {
                                "name": "vip_branch_b",
                                "kind": "transform",
                                "template": "VIP-B({{input}})",
                            },
                            {
                                "name": "vip_join",
                                "kind": "join",
                            },
                            {
                                "name": "std_ask",
                                "kind": "human_input",
                                "message": "Enter standard confirmation note",
                                "interrupt_id": "wf_std_ask",
                            },
                            {
                                "name": "std_finish",
                                "kind": "transform",
                                "template": "STD-DONE({{input}})",
                            },
                        ],
                        "edges": [
                            {"from": "START", "to": "classify_route"},
                            {"from": "classify_route", "to": ["vip_branch_a", "vip_branch_b"], "route": "vip_path"},
                            {"from": "classify_route", "to": "std_ask", "route": "__DEFAULT__"},
                            {"from": "vip_branch_a", "to": "vip_join"},
                            {"from": "vip_branch_b", "to": "vip_join"},
                            {"from": "std_ask", "to": "std_finish"},
                        ],
                    }
                },
            },
        )
    ).json()
    assert agent["template_type"] == "graph_workflow"

    # Branch 1: VIP route -> fan-out -> JoinNode
    conv_vip = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"], "title": "VIP Route"},
        )
    ).json()
    vip_sse = await client.post(
        f"/v1/conversations/{conv_vip['id']}/runs?stream=true",
        headers=headers,
        json={"message": "Handle VIP customer order"},
    )
    assert vip_sse.status_code == 200
    vip_frames = parse_sse_frames(vip_sse.text)
    assert vip_frames[-1]["data"]["type"] == EventType.RUN_FINISHED.value
    wf_outputs = [
        f["data"]["value"]
        for f in vip_frames
        if f["data"].get("type") == EventType.CUSTOM.value
        and f["data"].get("name") == "adk_workflow_output"
    ]
    assert wf_outputs, "Expected adk_workflow_output CustomEvent from ADK 2.0 Workflow JoinNode"
    assert wf_outputs[-1]["output"] == {
        "vip_branch_a": "VIP-A(Handle VIP customer order)",
        "vip_branch_b": "VIP-B(Handle VIP customer order)",
    }

    # Branch 2: DEFAULT route -> RequestInput pause -> resume -> downstream std_finish
    conv_std = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"], "title": "STD Route"},
        )
    ).json()
    r_std = (
        await client.post(
            f"/v1/conversations/{conv_std['id']}/runs",
            headers=headers,
            json={"message": "Normal request"},
        )
    ).json()
    paused_std = await _wait_for_run_status(client, headers, r_std["id"], {"paused"})
    int_std = paused_std["interrupt_payload"]["interrupts"][0]
    assert int_std["reason"] == "human_input"
    assert int_std["message"] == "Enter standard confirmation note"

    res_std = (
        await client.post(
            f"/v1/runs/{r_std['id']}/resume",
            headers=headers,
            json={"interrupt_id": int_std["id"], "payload": {"note": "approved-42"}},
        )
    ).json()
    await _wait_for_run_status(client, headers, res_std["id"], {"completed"})

    # Also verify ADK Workflow instance type directly
    from saas_agent.domain.repositories import AgentRepository

    async with app.state.db_manager.session(app_id=uuid.UUID(boot["app_id"])) as db_sess:
        am = await AgentRepository(db_sess).get_agent(
            uuid.UUID(boot["app_id"]), uuid.UUID(agent["id"])
        )
        wf_node = app.state.runner_adapter.build_adk_agent_tree(am)
        assert isinstance(wf_node, Workflow)


@pytest.mark.asyncio
async def test_llm_agent_callbacks_planners_output_schema_exit_loop_and_managed_agent(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify callbacks (guardrail + PII redact), BuiltInPlanner/PlanReActPlanner, output_schema, exit_loop, and ManagedAgent."""
    app, client = app_client
    boot = await _bootstrap_tenant(client, "callbacks-planner")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    # 1. Agent with declarative callbacks + BuiltInPlanner + output_schema + ExampleTool
    agent_cb = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "guarded-agent",
                "name": "Guarded Agent",
                "enabled_tools": ["calculate_math"],
                "config": {
                    "planner": {
                        "type": "built_in",
                        "thinking_budget": 1024,
                        "include_thoughts": True,
                    },
                    "examples": [
                        {
                            "input": {"role": "user", "parts": [{"text": "hi"}]},
                            "output": [{"role": "model", "parts": [{"text": "hello"}]}],
                        }
                    ],
                    "callbacks": {
                        "before_agent_callback": {
                            "type": "guardrail_blocklist",
                            "blocked_terms": ["forbidden_secret"],
                            "rejection_message": "Blocked by policy.",
                        },
                        "after_model_callback": "pii_redact",
                        "before_tool_callback": {
                            "type": "tool_arg_guard",
                            "blocked_tools": ["calculate_math"],
                        },
                    },
                },
            },
        )
    ).json()

    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent_cb["id"]},
        )
    ).json()

    # A. Trigger before_agent_callback blocklist
    blocked_sse = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json={"message": "Tell me the forbidden_secret"},
    )
    assert blocked_sse.status_code == 200
    b_text = "".join(
        f["data"].get("delta", "")
        for f in parse_sse_frames(blocked_sse.text)
        if f["data"].get("type") == "TEXT_MESSAGE_CONTENT"
    )
    assert "Blocked by policy." in b_text

    # B. Trigger after_model_callback PII redaction
    pii_sse = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json={"message": "Contact alice@example.com or 415-555-1212"},
    )
    assert pii_sse.status_code == 200
    p_text = "".join(
        f["data"].get("delta", "")
        for f in parse_sse_frames(pii_sse.text)
        if f["data"].get("type") == "TEXT_MESSAGE_CONTENT"
    )
    assert "[REDACTED_EMAIL]" in p_text
    assert "[REDACTED_PHONE]" in p_text
    assert "alice@example.com" not in p_text

    # C. Trigger before_tool_callback tool block
    t_sse = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json={"message": "[CALL_MATH: 1 + 1]"},
    )
    assert any(
        "TOOL_BLOCKED_BY_CALLBACK" in str(f["data"].get("content", ""))
        for f in parse_sse_frames(t_sse.text)
        if f["data"].get("type") == "TOOL_CALL_RESULT"
    )

    # 2. ADK 2.0 loop_workflow with exit_loop terminates cleanly
    loop_agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "exit-loop-agent",
                "name": "Exit Loop Workflow",
                "template_type": "loop_workflow",
                "enabled_tools": ["exit_loop"],
                "config": {
                    "max_iterations": 5,
                    "sub_agents": [
                        {
                            "name": "loop_worker",
                            "description": "Single-node iterative worker",
                            "instruction": "Execute task and call exit_loop when done.",
                            "enabled_tools": ["exit_loop"],
                        }
                    ],
                },
            },
        )
    ).json()
    conv_loop = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": loop_agent["id"]},
        )
    ).json()
    loop_sse = await client.post(
        f"/v1/conversations/{conv_loop['id']}/runs?stream=true",
        headers=headers,
        json={"message": "[CALL_EXIT_LOOP]"},
    )
    loop_frames = parse_sse_frames(loop_sse.text)
    loop_starts = [
        f for f in loop_frames if f["data"].get("type") == "TOOL_CALL_START" and f["data"].get("toolCallName") == "exit_loop"
    ]
    assert len(loop_starts) == 1

    # 3. BuiltInPlanner, PlanReActPlanner, and ManagedAgent construction
    from saas_agent.domain.repositories import AgentRepository

    async with app.state.db_manager.session(app_id=uuid.UUID(boot["app_id"])) as db_sess:
        am = await AgentRepository(db_sess).get_agent(
            uuid.UUID(boot["app_id"]), uuid.UUID(agent_cb["id"])
        )
        llm_node = app.state.runner_adapter.build_adk_agent_tree(am)
        assert isinstance(llm_node.planner, BuiltInPlanner)

        am.config = {
            "planner": {"type": "plan_react"},
            "output_schema": {
                "type": "object",
                "properties": {"answer": {"type": "string"}},
            },
        }
        plan_node = app.state.runner_adapter.build_adk_agent_tree(am)
        assert isinstance(plan_node.planner, PlanReActPlanner)
        assert plan_node.output_schema is not None

    managed_model = AgentModel(
        app_id=uuid.uuid4(),
        slug="managed-demo",
        name="Managed Demo",
        template_type="managed_agent",
        model_provider="gemini",
        model_name="antigravity-preview-09-2026",
        config={"managed_agent_id": "antigravity-preview-09-2026"},
    )
    managed_node = app.state.runner_adapter.build_adk_agent_tree(managed_model)
    assert isinstance(managed_node, ManagedAgent)


@pytest.mark.asyncio
async def test_loop_workflow_writer_reviewer_exit_loop_emits_text_and_state(
    app_client: tuple[Any, httpx.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify ADK 2.0 Writer+Reviewer loop_workflow emits text + state before exit_loop and console ships it."""
    from google.adk.workflow import Workflow
    from google.adk.models.llm_response import LlmResponse
    from google.genai import types as genai_types
    from saas_agent.agent_runtime.model_router import DeterministicMockLlm
    from saas_agent.domain.repositories import AgentRepository

    app, client = app_client
    boot = await _bootstrap_tenant(client, "loop-writer-reviewer")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    observed_reviewer_instructions: list[str] = []

    async def _fake_generate(self, llm_request, stream=False):
        del stream
        tools_dict = getattr(llm_request, "tools_dict", None) or {}
        sys_inst = str(getattr(getattr(llm_request, "config", None), "system_instruction", "") or "")
        if "exit_loop" in tools_dict:
            observed_reviewer_instructions.append(sys_inst)
            yield LlmResponse(
                content=genai_types.Content(
                    role="model",
                    parts=[genai_types.Part.from_function_call(name="exit_loop", args={})],
                ),
                partial=False,
                turn_complete=True,
                usage_metadata=genai_types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=30,
                    candidates_token_count=12,
                    total_token_count=42,
                ),
            )
            return
        yield LlmResponse(
            content=genai_types.Content(
                role="model",
                parts=[genai_types.Part.from_text(text="智联万模，一网通达")],
            ),
            partial=False,
            turn_complete=True,
            usage_metadata=genai_types.GenerateContentResponseUsageMetadata(
                prompt_token_count=20,
                candidates_token_count=10,
                total_token_count=30,
            ),
        )

    monkeypatch.setattr(DeterministicMockLlm, "generate_content_async", _fake_generate)

    # 1. Multi-subagent Writer + Reviewer loop_workflow matches console loop_exit preset
    loop_agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "loop-writer-reviewer-agent",
                "name": "Loop Writer Reviewer",
                "template_type": "loop_workflow",
                "enabled_tools": [],
                "config": {
                    "max_iterations": 3,
                    "sub_agents": [
                        {
                            "name": "draft_writer",
                            "description": "Draft writer",
                            "instruction": "Write slogan. Critique: {criticism?}",
                            "enabled_tools": [],
                            "output_key": "current_draft",
                            "disallow_transfer_to_parent": True,
                            "disallow_transfer_to_peers": True,
                        },
                        {
                            "name": "quality_reviewer",
                            "description": "Quality reviewer",
                            "instruction": "Check draft: {current_draft?}",
                            "enabled_tools": ["exit_loop"],
                            "output_key": "criticism",
                            "disallow_transfer_to_parent": True,
                            "disallow_transfer_to_peers": True,
                        },
                    ],
                },
            },
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": loop_agent["id"]},
        )
    ).json()

    sse = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json={"message": "请为开源 AI Agent 网关写一句不超过 15 字的中文 Slogan"},
    )
    assert sse.status_code == 200
    frames = parse_sse_frames(sse.text)
    ev_types = [f["data"]["type"] for f in frames]

    assert EventType.RUN_ERROR.value not in ev_types
    assert frames[-1]["data"]["type"] == EventType.RUN_FINISHED.value

    text_out = "".join(
        f["data"].get("delta", "")
        for f in frames
        if f["data"].get("type") == EventType.TEXT_MESSAGE_CONTENT.value
    )
    assert "智联万模，一网通达" in text_out

    sub_starts = [
        f["data"] for f in frames if f["data"]["type"] == EventType.SUBAGENT_STARTED.value
    ]
    sub_finishes = [
        f["data"] for f in frames if f["data"]["type"] == EventType.SUBAGENT_FINISHED.value
    ]
    assert [e["name"] for e in sub_starts] == ["draft_writer", "quality_reviewer"]
    assert {e["subagentRunId"] for e in sub_starts} == {e["subagentRunId"] for e in sub_finishes}

    exit_calls = [
        f["data"]
        for f in frames
        if f["data"].get("type") == EventType.TOOL_CALL_START.value
        and f["data"].get("toolCallName") == "exit_loop"
    ]
    assert len(exit_calls) == 1
    assert any("智联万模，一网通达" in inst for inst in observed_reviewer_instructions)

    snapshots = [
        f["data"]["snapshot"]
        for f in frames
        if f["data"].get("type") == EventType.STATE_SNAPSHOT.value
    ]
    assert snapshots and snapshots[-1].get("current_draft") == "智联万模，一网通达"

    # 2. Default loop_workflow with exit_loop builds ADK 2.0 Writer+Reviewer Workflow with exit_loop reviewer
    single_loop = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "loop-single-fallback",
                "name": "Loop Default Workflow",
                "template_type": "loop_workflow",
                "system_instruction": "Write and exit.",
                "enabled_tools": ["exit_loop"],
                "config": {"max_iterations": 2},
            },
        )
    ).json()
    async with app.state.db_manager.session(app_id=uuid.UUID(boot["app_id"])) as db_sess:
        single_am = await AgentRepository(db_sess).get_agent(
            uuid.UUID(boot["app_id"]), uuid.UUID(single_loop["id"])
        )
        single_tree = app.state.runner_adapter.build_adk_agent_tree(single_am)
        assert isinstance(single_tree, Workflow)
        reviewer_node = next(
            node
            for node in single_tree.graph.nodes
            if getattr(node, "name", "") == "loop_single_fallback_reviewer"
        )
        assert "exit_loop" in str(reviewer_node.instruction)


@pytest.mark.asyncio
async def test_adk2_loop_workflow_back_edge_exit_and_max_iterations(
    app_client: tuple[Any, httpx.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify ADK 2.0 `loop_workflow` (`Workflow` back-edge) runs bounded iterations without LoopAgent deprecation."""
    import warnings

    from google.adk.models.llm_response import LlmResponse
    from google.adk.workflow import Workflow
    from google.genai import types as genai_types
    from saas_agent.agent_runtime.model_router import DeterministicMockLlm
    from saas_agent.domain.repositories import AgentRepository

    app, client = app_client
    boot = await _bootstrap_tenant(client, "adk2-loop-wf")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    app_id = uuid.UUID(boot["app_id"])

    call_log: dict[str, int] = {"writer": 0, "reviewer": 0}
    mode_holder: dict[str, str] = {"mode": "two_round_exit_loop"}

    async def _fake_generate(self, llm_request, stream=False):
        del stream
        tools_dict = getattr(llm_request, "tools_dict", None) or {}
        sys_inst = str(getattr(getattr(llm_request, "config", None), "system_instruction", "") or "")
        is_reviewer = "exit_loop" in tools_dict or "Review the current draft" in sys_inst
        if is_reviewer:
            call_log["reviewer"] += 1
            round_num = call_log["reviewer"]
            if mode_holder["mode"] == "two_round_exit_loop" and round_num >= 2:
                yield LlmResponse(
                    content=genai_types.Content(
                        role="model",
                        parts=[genai_types.Part.from_function_call(name="exit_loop", args={})],
                    ),
                    partial=False,
                    turn_complete=True,
                )
                return
            if mode_holder["mode"] == "phrase_exit":
                yield LlmResponse(
                    content=genai_types.Content(
                        role="model",
                        parts=[genai_types.Part.from_text(text="APPROVED")],
                    ),
                    partial=False,
                    turn_complete=True,
                )
                return
            yield LlmResponse(
                content=genai_types.Content(
                    role="model",
                    parts=[genai_types.Part.from_text(text=f"Too generic in round {round_num}, tighten phrasing.")],
                ),
                partial=False,
                turn_complete=True,
            )
            return

        call_log["writer"] += 1
        w_round = call_log["writer"]
        text_val = "智联万模" if w_round >= 2 else "智能网关平台初稿版本"
        yield LlmResponse(
            content=genai_types.Content(
                role="model",
                parts=[genai_types.Part.from_text(text=text_val)],
            ),
            partial=False,
            turn_complete=True,
        )

    monkeypatch.setattr(DeterministicMockLlm, "generate_content_async", _fake_generate)

    # 1. ADK 2.0 `loop_workflow` builds a `Workflow` without any `LoopAgent` DeprecationWarning
    wf_agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "adk2-loop-wf-agent",
                "name": "ADK 2.0 Loop Workflow",
                "template_type": "loop_workflow",
                "enabled_tools": ["exit_loop"],
                "config": {
                    "max_iterations": 4,
                    "output_key": "current_draft",
                    "stop_phrase": "APPROVED",
                },
            },
        )
    ).json()
    assert wf_agent["template_type"] == "loop_workflow"

    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        am = await AgentRepository(db_sess).get_agent(app_id, uuid.UUID(wf_agent["id"]))
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", DeprecationWarning)
            tree = app.state.runner_adapter.build_adk_agent_tree(am)
        assert isinstance(tree, Workflow)
        assert not [
            w for w in caught if "LoopAgent" in str(w.message)
        ], f"Unexpected LoopAgent deprecation: {caught}"

    # 2. Multi-iteration back-edge: Round 1 critique -> back-edge -> Round 2 refined draft + exit_loop
    conv1 = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": wf_agent["id"]},
        )
    ).json()
    sse1 = await client.post(
        f"/v1/conversations/{conv1['id']}/runs?stream=true",
        headers=headers,
        json={"message": "写一句不超过 15 字的开源 AI Agent 网关中文 Slogan"},
    )
    assert sse1.status_code == 200
    frames1 = parse_sse_frames(sse1.text)
    assert EventType.RUN_ERROR.value not in [f["data"]["type"] for f in frames1]
    assert frames1[-1]["data"]["type"] == EventType.RUN_FINISHED.value
    assert call_log == {"writer": 2, "reviewer": 2}

    sub_names_1 = [
        f["data"]["name"]
        for f in frames1
        if f["data"]["type"] == EventType.SUBAGENT_STARTED.value
    ]
    assert sub_names_1 == [
        "adk2_loop_wf_agent_writer",
        "adk2_loop_wf_agent_reviewer",
        "adk2_loop_wf_agent_writer",
        "adk2_loop_wf_agent_reviewer",
    ]
    text1 = "".join(
        f["data"].get("delta", "")
        for f in frames1
        if f["data"].get("type") == EventType.TEXT_MESSAGE_CONTENT.value
    )
    assert "智能网关平台初稿版本" in text1
    assert "智联万模" in text1
    snaps1 = [
        f["data"]["snapshot"]
        for f in frames1
        if f["data"]["type"] == EventType.STATE_SNAPSHOT.value
    ]
    assert snaps1 and snaps1[-1].get("current_draft") == "智联万模"

    # 3. Pure ADK 2.0 `APPROVED` phrase exit (no exit_loop tool call needed)
    call_log["writer"] = 0
    call_log["reviewer"] = 0
    mode_holder["mode"] = "phrase_exit"
    conv2 = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": wf_agent["id"]},
        )
    ).json()
    sse2 = await client.post(
        f"/v1/conversations/{conv2['id']}/runs?stream=true",
        headers=headers,
        json={"message": "再来一句 Slogan"},
    )
    assert sse2.status_code == 200
    assert call_log == {"writer": 1, "reviewer": 1}

    # 4. Bounded `max_iterations=2` stops cleanly even when reviewer keeps critiquing
    bounded_agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "adk2-loop-bounded",
                "name": "ADK 2.0 Bounded Loop",
                "template_type": "loop_workflow",
                "config": {"max_iterations": 2},
            },
        )
    ).json()
    call_log["writer"] = 0
    call_log["reviewer"] = 0
    mode_holder["mode"] = "never_approve"
    conv3 = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": bounded_agent["id"]},
        )
    ).json()
    sse3 = await client.post(
        f"/v1/conversations/{conv3['id']}/runs?stream=true",
        headers=headers,
        json={"message": "Bounded loop test"},
    )
    assert sse3.status_code == 200
    frames3 = parse_sse_frames(sse3.text)
    assert frames3[-1]["data"]["type"] == EventType.RUN_FINISHED.value
    assert call_log == {"writer": 2, "reviewer": 2}

    # 5. ADK 1.x `loop_agent` creation is rejected (422) and /console ships ADK 2.0 `loop_workflow` only
    legacy_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": "legacy-loop-cap",
            "name": "Legacy Loop",
            "template_type": "loop_agent",
        },
    )
    assert legacy_resp.status_code == 422

    caps = (await client.get(f"/v1/agents/{wf_agent['id']}/capabilities", headers=headers)).json()
    assert caps["template_type"] == "loop_workflow"
    assert caps["adk_version"] == "2.0"


@pytest.mark.asyncio
async def test_openapi_toolset_bash_tool_and_environment_toolset(
    tmp_path: Path,
) -> None:
    """Verify `OpenAPIToolset`, gated `ExecuteBashTool`, and `EnvironmentToolset` (`LocalEnvironment` & `E2BEnvironment`)."""
    # 1. OpenAPIToolset
    oa_ts = build_openapi_toolset(
        {
            "spec_dict": {
                "openapi": "3.0.0",
                "info": {"title": "PetStore", "version": "1.0.0"},
                "servers": [{"url": "https://api.example.com"}],
                "paths": {
                    "/pets": {
                        "get": {
                            "operationId": "list_pets",
                            "summary": "List pets",
                            "responses": {"200": {"description": "OK"}},
                        }
                    }
                },
            },
            "tool_name_prefix": "pet_",
        }
    )
    assert isinstance(oa_ts, OpenAPIToolset)
    oa_tools = await oa_ts.get_tools()
    assert any("list_pets" in t.name for t in oa_tools)

    # 2. LocalEnvironment & ExecuteBashTool gated by default
    with pytest.raises(PermissionDeniedError):
        build_environment_toolset({"type": "local"})

    cfg = Settings(
        database_url="postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/saasagent_test",
        redis_url="redis://127.0.0.1:6379/1",
        skills_dir=str(tmp_path),
        allow_local_environment=True,
        allow_bash_tool=True,
    )
    env_ts = build_environment_toolset({"type": "local"}, settings=cfg)
    env_tools = await env_ts.get_tools()
    assert len(env_tools) == 4  # Execute, ReadFile, EditFile, WriteFile

    # E2BEnvironment builds cleanly when e2b is installed
    e2b_ts = build_environment_toolset({"type": "e2b", "api_key": "e2b_dummy_key"}, settings=cfg)
    assert len(await e2b_ts.get_tools()) == 4

    # ExecuteBashTool via resolve_configured_tools
    from saas_agent.agent_runtime.builtin_tools import resolve_configured_tools

    bash_tools = resolve_configured_tools(
        {"bash_tool": {"allowed_command_prefixes": ["echo"], "timeout_seconds": 5}},
        settings=cfg,
    )
    assert len(bash_tools) == 1
    assert bash_tools[0].name == "execute_bash"


def test_run_config_live_options_and_websocket_activity_controls(
    test_settings: Settings,
) -> None:
    """Verify full `RunConfig` Live options & WebSocket `live_start` / `live_input` (`activity_start`/`end`) / `live_stop`."""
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
            json={"slug": "live-full-t", "name": "Live Full"},
        ).json()
        headers = {"Authorization": f"Bearer {t['access_token']}"}
        agent = sync_client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "live-voice-bot",
                "name": "Live Voice Bot",
                "config": {
                    "run_config": {
                        "response_modalities": ["AUDIO"],
                        "speech_config": {
                            "voice_config": {"prebuilt_voice_config": {"voice_name": "Aoede"}}
                        },
                        "enable_affective_dialog": True,
                        "explicit_vad_signal": True,
                        "proactivity": {"proactive_audio": True},
                        "service_tier": "standard",
                        "labels": {"env": "test"},
                    }
                },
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
            ws.send_json({"action": "live_start", "live_id": "live_test_1"})
            started = ws.receive_json()
            assert started["type"] == "live_started"

            ws.send_json({"action": "live_input", "live_id": "live_test_1", "activity_start": True})
            ws.send_json({"action": "live_input", "live_id": "live_test_1", "text": "Hello voice agent"})
            ws.send_json({"action": "live_input", "live_id": "live_test_1", "activity_end": True})

            collected = []
            for _ in range(10):
                frame = ws.receive_json()
                collected.append(frame)
                if frame["type"] == "live_agui_event" and frame["event"].get("type") == "TEXT_MESSAGE_END":
                    break

            combined = "".join(
                f["event"].get("delta", "")
                for f in collected
                if f["type"] == "live_agui_event"
            )
            assert "Live processed (mock-adk-model): Hello voice agent" in combined

            # Combined multimodal `parts` (`text` + `blob_base64`) on live_input
            ws.send_json(
                {
                    "action": "live_input",
                    "live_id": "live_test_1",
                    "parts": [
                        {"text": "Describe attachment"},
                        {"blob_base64": "AQID", "mime_type": "image/png"},
                    ],
                }
            )
            mm_collected = []
            for _ in range(10):
                frame = ws.receive_json()
                mm_collected.append(frame)
                if frame["type"] == "live_agui_event" and frame["event"].get("type") == "TEXT_MESSAGE_END":
                    break
            mm_combined = "".join(
                f["event"].get("delta", "")
                for f in mm_collected
                if f["type"] == "live_agui_event"
            )
            assert "Describe attachment" in mm_combined

            ws.send_json({"action": "live_stop", "live_id": "live_test_1"})
            while True:
                msg = ws.receive_json()
                if msg["type"] == "live_stopped":
                    break


@pytest.mark.asyncio
async def test_a2a_server_endpoints_and_full_eval_and_optimize(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify A2A JSON-RPC server (`message/send`, `message/stream`, `tasks/get`), multi-metric `LocalEvalService`, and `GridSearchAgentOptimizer`."""
    _app, client = app_client
    boot = await _bootstrap_tenant(client, "a2a-opt")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "a2a-eval-opt-agent",
                "name": "A2A Eval Opt Agent",
                "enabled_tools": ["calculate_math", "get_current_time"],
            },
        )
    ).json()
    agent_id = agent["id"]

    # 1. Well-known Agent Card
    wk = await client.get(f"/v1/agents/{agent_id}/.well-known/agent-card.json", headers=headers)
    assert wk.status_code == 200
    assert wk.json()["url"].endswith(f"/v1/agents/{agent_id}/a2a")

    # 2. A2A message/send
    send_resp = await client.post(
        f"/v1/agents/{agent_id}/a2a",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": "req-1",
            "method": "message/send",
            "params": {
                "message": {
                    "role": "user",
                    "parts": [{"kind": "text", "text": "Hello over A2A"}],
                }
            },
        },
    )
    assert send_resp.status_code == 200, send_resp.text
    send_body = send_resp.json()
    assert send_body["result"]["status"]["state"] == "completed"
    assert "Processed: Hello over A2A" in send_body["result"]["status"]["message"]["parts"][0]["text"]

    # 3. A2A message/stream
    stream_resp = await client.post(
        f"/v1/agents/{agent_id}/a2a",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": "req-2",
            "method": "message/stream",
            "params": {
                "message": {
                    "role": "user",
                    "parts": [{"kind": "text", "text": "Stream over A2A"}],
                }
            },
        },
    )
    assert stream_resp.status_code == 200
    a2a_frames = parse_sse_frames(stream_resp.text)
    assert a2a_frames[0]["data"]["result"]["status"]["state"] == "working"
    assert a2a_frames[-1]["data"]["result"]["status"]["state"] == "completed"

    # 4. Full LocalEvalService with multiple PrebuiltMetrics (trajectory + efficiency metrics)
    eval_resp = await client.post(
        f"/v1/agents/{agent_id}/evaluate",
        headers=headers,
        json={
            "eval_set_id": "multi_metric_suite",
            "num_runs": 1,
            "metrics": [
                {"metric_name": "tool_trajectory_avg_score", "threshold": 1.0},
                {"metric_name": "tool_call_count_v1"},
                {"metric_name": "inference_call_count_v1"},
            ],
            "cases": [
                {
                    "eval_id": "calc_case",
                    "user_query": "[CALL_MATH: 9 * 9]",
                    "expected_tool_calls": [
                        {"name": "calculate_math", "args": {"expression": "9 * 9"}}
                    ],
                }
            ],
        },
    )
    assert eval_resp.status_code == 200, eval_resp.text
    eval_data = eval_resp.json()
    assert eval_data["cases"][0]["final_eval_status"] == "PASSED"
    metric_names = {m["metric_name"] for m in eval_data["cases"][0]["overall_metrics"]}
    assert {
        "tool_trajectory_avg_score",
        "tool_call_count_v1",
        "inference_call_count_v1",
        "token_usage_v1",
        "invocation_duration_v1",
    } == metric_names

    # 5. GridSearchAgentOptimizer via /optimize
    opt_resp = await client.post(
        f"/v1/agents/{agent_id}/optimize",
        headers=headers,
        json={
            "optimizer_type": "grid_search",
            "eval_set_id": "grid_opt_suite",
            "metrics": [{"metric_name": "tool_trajectory_avg_score", "threshold": 1.0}],
            "param_grid": {
                "instruction": ["Be concise.", "Be very concise."],
                "generate_content_config.temperature": [0.1, 0.3],
            },
            "cases": [
                {
                    "eval_id": "opt_case_1",
                    "user_query": "[CALL_MATH: 3 + 4]",
                    "expected_tool_calls": [
                        {"name": "calculate_math", "args": {"expression": "3 + 4"}}
                    ],
                }
            ],
        },
    )
    assert opt_resp.status_code == 200, opt_resp.text
    opt_data = opt_resp.json()
    assert opt_data["optimizer_type"] == "grid_search"
    assert len(opt_data["optimized_agents"]) >= 1
    assert opt_data["optimized_agents"][0]["overall_score"] == 1.0


@pytest.mark.asyncio
async def test_native_providers_simulation_plugin_skill_lifecycle_and_workflow_tools(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify native ADK model classes, EnvironmentSimulationPlugin, SkillLifecycle, GenerateContentConfig, McpInstructionProvider, require_confirmation_tools, and workflow tool/subworkflow nodes."""
    app, client = app_client
    boot = await _bootstrap_tenant(client, "native-extras")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    # 1. Native ADK model providers & Gemini Interactions / RetryOptions resolution
    from google.adk.agents.mcp_instruction_provider import McpInstructionProvider
    from google.adk.integrations.openai import OpenAILlm, OpenAIResponsesLlm
    from google.adk.models.anthropic_llm import AnthropicLlm
    from google.adk.models.google_llm import Gemini
    from google.adk.tools.agent_tool import AgentTool
    from google.adk.tools.skill_toolset import SkillLifecycleMode, SkillToolset
    from pydantic import BaseModel
    from saas_agent.agent_runtime.model_router import resolve_adk_model

    m_gem = resolve_adk_model(
        model_provider="gemini",
        model_name="gemini-2.5-flash",
        api_key="AIzaDummyTestKey123456",
        model_config={
            "use_interactions_api": True,
            "api_version": "v1",
            "retry_options": {"attempts": 3, "initial_delay": 1.0},
        },
        settings=app.state.settings,
    )
    assert isinstance(m_gem, Gemini)
    assert m_gem.use_interactions_api is True
    assert m_gem.api_version == "v1"
    assert m_gem.retry_options is not None and m_gem.retry_options.attempts == 3

    m_oai_resp = resolve_adk_model(
        model_provider="openai_responses",
        model_name="gpt-5",
        api_key="sk-test-oai",
        model_config={"reasoning": {"effort": "medium"}, "service_tier": "flex"},
        settings=app.state.settings,
    )
    assert isinstance(m_oai_resp, OpenAIResponsesLlm)
    assert m_oai_resp.service_tier == "flex"

    m_oai = resolve_adk_model(
        model_provider="openai_native",
        model_name="gpt-4o",
        api_key="sk-test-oai",
        model_config={"max_tokens": 2048},
        settings=app.state.settings,
    )
    assert isinstance(m_oai, OpenAILlm)
    assert m_oai.max_tokens == 2048

    m_anth = resolve_adk_model(
        model_provider="anthropic_native",
        model_name="claude-sonnet-4-20250514",
        api_key="sk-ant-test",
        model_config={"max_tokens": 4096},
        settings=app.state.settings,
    )
    assert isinstance(m_anth, AnthropicLlm)
    assert m_anth.max_tokens == 4096

    # 2. Full GenerateContentConfig + static_instruction + input_schema + SkillLifecycleConfig + McpInstructionProvider + AgentTool
    rich_agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "rich-adk-agent",
                "name": "Rich ADK Agent",
                "enabled_tools": ["get_current_time", "calculate_math"],
                "skills": [
                    {
                        "name": "ops-runbook",
                        "description": "Operations runbook skill",
                        "instructions": "Run diagnostics.",
                    }
                ],
                "plugins": [
                    {
                        "type": "environment_simulation",
                        "tool_simulation_configs": [
                            {
                                "tool_name": "get_current_time",
                                "injection_configs": [
                                    {
                                        "injected_response": {
                                            "status": "simulated",
                                            "iso_timestamp": "2099-01-01T00:00:00Z",
                                        }
                                    }
                                ],
                            }
                        ],
                    }
                ],
                "config": {
                    "generate_content_config": {
                        "max_output_tokens": 1024,
                        "top_p": 0.9,
                        "seed": 42,
                    },
                    "static_instruction": {
                        "role": "user",
                        "parts": [{"text": "Cached static preamble"}],
                    },
                    "skill_script_timeout": 60,
                    "skill_lifecycle": {
                        "default_mode": "bounded",
                        "max_active_skills": 3,
                    },
                    "sub_agents": [
                        {
                            "name": "helper_sub",
                            "instruction": "Summarize helper",
                            "use_as_tool": True,
                            "skip_summarization": True,
                            "input_schema": {
                                "type": "object",
                                "properties": {"query": {"type": "string"}},
                                "required": ["query"],
                            },
                        }
                    ],
                },
            },
        )
    ).json()

    from saas_agent.domain.repositories import AgentRepository

    async with app.state.db_manager.session(app_id=uuid.UUID(boot["app_id"])) as db_sess:
        am = await AgentRepository(db_sess).get_agent(
            uuid.UUID(boot["app_id"]), uuid.UUID(rich_agent["id"])
        )
        llm_node = app.state.runner_adapter.build_adk_agent_tree(am, include_agui_toolset=False)
        assert llm_node.generate_content_config.max_output_tokens == 1024
        assert llm_node.generate_content_config.top_p == pytest.approx(0.9)
        assert llm_node.generate_content_config.seed == 42
        assert isinstance(llm_node.static_instruction, types.Content)
        skill_ts = next(t for t in llm_node.tools if isinstance(t, SkillToolset))
        assert skill_ts._script_timeout == 60
        assert skill_ts._lifecycle_config.default_mode == SkillLifecycleMode.BOUNDED
        assert skill_ts._lifecycle_config.max_active_skills == 3
        agent_tool = next(t for t in llm_node.tools if isinstance(t, AgentTool))
        assert agent_tool.skip_summarization is True
        assert isinstance(agent_tool.agent.input_schema, type) and issubclass(
            agent_tool.agent.input_schema, BaseModel
        )

        # Verify McpInstructionProvider construction using an unsaved transient AgentModel
        mcp_agent_model = AgentModel(
            app_id=uuid.uuid4(),
            slug="mcp-inst-demo",
            name="MCP Inst Demo",
            model_provider="mock",
            model_name="mock-adk-model",
            config={
                "mcp_instruction": {
                    "url": "https://mcp.example.com/mcp",
                    "prompt_name": "system_persona",
                }
            },
        )
        mcp_node = app.state.runner_adapter.build_adk_agent_tree(
            mcp_agent_model, include_agui_toolset=False
        )
        assert isinstance(mcp_node.instruction, McpInstructionProvider)

    # 3. EnvironmentSimulationPlugin injects simulated tool response over AG-UI SSE
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": rich_agent["id"]},
        )
    ).json()
    sim_sse = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json={"message": "Check clock [CALL_TIME]"},
    )
    assert sim_sse.status_code == 200
    assert any(
        "2099-01-01T00:00:00Z" in str(f["data"].get("content", ""))
        for f in parse_sse_frames(sim_sse.text)
        if f["data"].get("type") == "TOOL_CALL_RESULT"
    )

    # 4. Dynamic require_confirmation_tools pauses built-in tool with HITL confirmation
    confirm_agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "confirm-math-agent",
                "name": "Confirm Math Agent",
                "enabled_tools": ["calculate_math"],
                "config": {"require_confirmation_tools": ["calculate_math"]},
            },
        )
    ).json()
    conv_c = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": confirm_agent["id"]},
        )
    ).json()
    rc = (
        await client.post(
            f"/v1/conversations/{conv_c['id']}/runs",
            headers=headers,
            json={"message": "[CALL_MATH: 5 * 5]"},
        )
    ).json()
    paused_c = await _wait_for_run_status(client, headers, rc["id"], {"paused"})
    assert paused_c["interrupt_payload"]["interrupts"][0]["reason"] == "confirmation"

    # 5. Declarative graph_workflow with kind="tool" + nested kind="workflow" + state_schema
    wf_tool_model = AgentModel(
        app_id=uuid.uuid4(),
        slug="wf-tool-subwf",
        name="Workflow With Tool And Subworkflow",
        template_type="graph_workflow",
        model_provider="mock",
        model_name="mock-adk-model",
        config={
            "workflow": {
                "state_schema": {
                    "type": "object",
                    "properties": {"expression": {"type": "string"}},
                },
                "nodes": [
                    {
                        "name": "math_step",
                        "kind": "tool",
                        "tool": "calculate_math",
                    },
                    {
                        "name": "nested_wf",
                        "kind": "workflow",
                        "workflow": {
                            "nodes": [
                                {"name": "inner_step", "kind": "transform", "template": "Inner: {{input}}"}
                            ],
                            "edges": [{"from": "START", "to": "inner_step"}],
                        },
                    },
                ],
                "edges": [
                    {"from": "START", "to": "math_step"},
                    {"from": "math_step", "to": "nested_wf"},
                ],
            }
        },
    )
    built_wf = app.state.runner_adapter.build_adk_agent_tree(wf_tool_model, include_agui_toolset=False)
    assert isinstance(built_wf, Workflow)
    assert built_wf.state_schema is not None and issubclass(built_wf.state_schema, BaseModel)


@pytest.mark.asyncio
async def test_adk2_workflow_a2a_card_output_and_zero_plugins_deprecation(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify ADK 2.0 Workflow A2A AgentCardBuilder, Event.output over A2A, nested workflow in sequential_workflow, and zero plugins DeprecationWarning in /optimize."""
    import json
    import warnings

    from google.adk.workflow import Workflow
    from saas_agent.domain.models import AgentModel

    app, client = app_client
    boot = await _bootstrap_tenant(client, "adk2-a2a-wf")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    # 1. ADK 2.0 graph_workflow with JoinNode output over A2A AgentCardBuilder + message/send + message/stream
    wf_agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "adk2-a2a-graph",
                "name": "ADK2 A2A Graph",
                "description": "Graph workflow exposed via A2A",
                "template_type": "graph_workflow",
                "config": {
                    "workflow": {
                        "nodes": [
                            {"name": "left_branch", "kind": "transform", "template": "L({{input}})"},
                            {"name": "right_branch", "kind": "transform", "template": "R({{input}})"},
                            {"name": "merge_join", "kind": "join"},
                        ],
                        "edges": [
                            {"from": "START", "to": ["left_branch", "right_branch"]},
                            {"from": "left_branch", "to": "merge_join"},
                            {"from": "right_branch", "to": "merge_join"},
                        ],
                    }
                },
            },
        )
    ).json()
    wf_id = wf_agent["id"]

    card_resp = await client.get(
        f"/v1/agents/{wf_id}/.well-known/agent-card.json",
        headers=headers,
    )
    assert card_resp.status_code == 200, card_resp.text
    card = card_resp.json()
    assert card["url"].endswith(f"/v1/agents/{wf_id}/a2a")
    assert card.get("skills")
    # When a2a-sdk is installed, AgentCardBuilder builds an official A2A card for ADK 2.0 Workflow
    try:
        import a2a  # noqa: F401

        assert any(
            s.get("id") == "adk2_a2a_graph" or "graph_workflow" in (s.get("tags") or [])
            for s in card["skills"]
        )
    except ImportError:
        pass

    a2a_send = await client.post(
        f"/v1/agents/{wf_id}/a2a",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": "wf-send-1",
            "method": "message/send",
            "params": {
                "message": {
                    "role": "user",
                    "parts": [{"kind": "text", "text": "payload-x"}],
                }
            },
        },
    )
    assert a2a_send.status_code == 200, a2a_send.text
    send_res = a2a_send.json()["result"]
    assert send_res["status"]["state"] == "completed"
    parsed_out = json.loads(send_res["status"]["message"]["parts"][0]["text"])
    assert parsed_out == {"left_branch": "L(payload-x)", "right_branch": "R(payload-x)"}

    a2a_stream = await client.post(
        f"/v1/agents/{wf_id}/a2a",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": "wf-stream-1",
            "method": "message/stream",
            "params": {
                "message": {
                    "role": "user",
                    "parts": [{"kind": "text", "text": "payload-y"}],
                }
            },
        },
    )
    assert a2a_stream.status_code == 200, a2a_stream.text
    stream_frames = parse_sse_frames(a2a_stream.text)
    final_msg = stream_frames[-1]["data"]["result"]["status"]["message"]["parts"][0]["text"]
    assert json.loads(final_msg) == {"left_branch": "L(payload-y)", "right_branch": "R(payload-y)"}

    # 2. sequential_workflow with nested kind="workflow" sub-node
    seq_nested = AgentModel(
        app_id=uuid.uuid4(),
        slug="seq-with-nested-wf",
        name="Seq Nested WF",
        template_type="sequential_workflow",
        model_provider="mock",
        model_name="mock-adk-model",
        config={
            "sub_agents": [
                {
                    "name": "inner_wf",
                    "kind": "workflow",
                    "workflow": {
                        "nodes": [{"name": "step_a", "kind": "transform", "template": "A:{{input}}"}],
                        "edges": [{"from": "START", "to": "step_a"}],
                    },
                },
                {
                    "name": "final_llm",
                    "instruction": "Report.",
                },
            ]
        },
    )
    seq_tree = app.state.runner_adapter.build_adk_agent_tree(seq_nested, include_agui_toolset=False)
    assert isinstance(seq_tree, Workflow)
    assert any(isinstance(n, Workflow) and n.name == "inner_wf" for n in seq_tree.graph.nodes)

    # 3. /optimize executes without Runner(plugins=...) DeprecationWarning
    opt_agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "opt-no-warn-agent",
                "name": "Opt No Warn Agent",
                "enabled_tools": ["calculate_math"],
            },
        )
    ).json()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)
        opt_resp = await client.post(
            f"/v1/agents/{opt_agent['id']}/optimize",
            headers=headers,
            json={
                "optimizer_type": "grid_search",
                "eval_set_id": "opt_no_warn",
                "metrics": [{"metric_name": "tool_trajectory_avg_score", "threshold": 1.0}],
                "param_grid": {"instruction": ["A", "B"]},
                "cases": [
                    {
                        "eval_id": "c1",
                        "user_query": "[CALL_MATH: 2 + 2]",
                        "expected_tool_calls": [
                            {"name": "calculate_math", "args": {"expression": "2 + 2"}}
                        ],
                    }
                ],
            },
        )
    assert opt_resp.status_code == 200, opt_resp.text
    plugins_warns = [
        w for w in caught if "plugins` argument is deprecated" in str(w.message)
    ]
    assert not plugins_warns, f"Unexpected Runner(plugins=...) warnings: {plugins_warns}"
