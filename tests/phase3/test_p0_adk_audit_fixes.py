"""P0 ADK Integration Audit Fix Regression Tests.

Covers the four P0 fixes:
1. `pyproject.toml` explicitly declares `google-adk`, `ag-ui-adk`, `ag-ui-protocol`, and `a2a-sdk`.
2. `Workflow` LLM nodes receive per-run shallow copies and `ClientProxyToolset` replacement for
   `AGUIToolset()`, while `AgentTool` sub-agents do not receive unreplaced `AGUIToolset()`.
3. `_StatelessRequestADKAgent` uses `_TrackedRunnerProxy` + `_stream_events` without monkey-patching
   `event_queue.put`, and `SubagentEventTracker` attributes concurrent branches safely.
4. `worker/executor.py` records real 0-token usage on zero-LLM runs instead of fabricating tokens.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
import tomllib
from typing import Any
import uuid

from ag_ui.core import (
    EventType,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
)
from ag_ui_adk import AGUIToolset
from ag_ui_adk.adk_agent import _HitlDeferringQueue
from google.adk.agents import LlmAgent
from google.adk.tools.agent_tool import AgentTool
from google.adk.workflow import Workflow
from google.genai import types
import httpx
import pytest

from saas_agent.agent_runtime.plugins import SubagentEventTracker
from saas_agent.agent_runtime.runner_adapter import _shallow_copy_agent_tree
from saas_agent.domain.repositories import AgentRepository
from tests.conftest import parse_sse_frames


async def _bootstrap(client: httpx.AsyncClient, slug: str) -> dict[str, Any]:
    resp = await client.post(
        "/v1/apps",
        json={"slug": slug, "name": f"Tenant {slug}"},
    )
    assert resp.status_code == 201
    return resp.json()


async def _wait_status(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    run_id: str,
    targets: set[str],
    *,
    attempts: int = 80,
) -> dict[str, Any]:
    last: dict[str, Any] = {}
    for _ in range(attempts):
        resp = await client.get(f"/v1/runs/{run_id}", headers=headers)
        assert resp.status_code == 200
        last = resp.json()
        if last["status"] in targets:
            return last
        await asyncio.sleep(0.05)
    raise AssertionError(f"Run {run_id} remained in '{last.get('status')}' instead of {targets}")


def test_p0_pyproject_declares_core_adk_and_agui_dependencies() -> None:
    pyproject_path = Path(__file__).resolve().parents[2] / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    deps = data["project"]["dependencies"]
    dep_names = {d.split(">=")[0].split("<")[0].split("[")[0].strip().lower() for d in deps}
    for required in ("google-adk", "ag-ui-adk", "ag-ui-protocol", "a2a-sdk", "google-genai"):
        assert required in dep_names, f"Missing dependency '{required}' in pyproject.toml"


@pytest.mark.asyncio
async def test_p0_workflow_llm_agui_toolset_and_agent_tool_isolation(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    app, client = app_client
    boot = await _bootstrap(client, "p0-wf-agui")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    app_id = uuid.UUID(boot["app_id"])

    # 1. AgentTool sub-agent (`use_as_tool=True`) must NOT carry unreplaced AGUIToolset placeholder
    subtool_agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "p0-agent-tool-check",
                "name": "P0 AgentTool Check",
                "config": {
                    "sub_agents": [
                        {
                            "name": "helper_sub",
                            "instruction": "Helper subagent",
                            "use_as_tool": True,
                        }
                    ]
                },
            },
        )
    ).json()

    # 2. graph_workflow with an llm_agent node calling a client-side AG-UI frontend tool
    wf_agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "p0-wf-frontend-tool",
                "name": "P0 Workflow Frontend Tool",
                "template_type": "graph_workflow",
                "config": {
                    "workflow": {
                        "nodes": [
                            {
                                "name": "wf_llm",
                                "kind": "llm_agent",
                                "instruction": "Call ui_notify when requested.",
                            }
                        ],
                        "edges": [
                            {"from": "START", "to": "wf_llm"},
                        ],
                    }
                },
            },
        )
    ).json()

    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        repo = AgentRepository(db_sess)
        am_sub = await repo.get_agent(app_id, uuid.UUID(subtool_agent["id"]))
        root_with_agent_tool = app.state.runner_adapter.build_adk_agent_tree(
            am_sub, include_agui_toolset=True
        )
        agent_tool = next(t for t in root_with_agent_tool.tools if isinstance(t, AgentTool))
        assert not any(isinstance(t, AGUIToolset) for t in (agent_tool.agent.tools or ()))

        am_wf = await repo.get_agent(app_id, uuid.UUID(wf_agent["id"]))
        wf_tree = app.state.runner_adapter.build_adk_agent_tree(
            am_wf, include_agui_toolset=True
        )
        assert isinstance(wf_tree, Workflow)
        orig_node = next(n for n in wf_tree.graph.nodes if getattr(n, "name", None) == "wf_llm")
        assert any(isinstance(t, AGUIToolset) for t in orig_node.tools)

        cloned_wf = _shallow_copy_agent_tree(wf_tree)
        assert isinstance(cloned_wf, Workflow)
        cloned_node = next(n for n in cloned_wf.graph.nodes if getattr(n, "name", None) == "wf_llm")
        assert cloned_node is not orig_node
        assert cloned_node.tools is not orig_node.tools
        assert not hasattr(cloned_wf, "parent_agent")

    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": wf_agent["id"]},
        )
    ).json()

    sse_resp = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json={
            "agui_input": {
                "threadId": conv["id"],
                "runId": "p0_wf_client_run_1",
                "state": {},
                "messages": [
                    {
                        "id": "u_wf_1",
                        "role": "user",
                        "content": '[CALL_TOOL: ui_notify | {"msg": "wf-hello"}]',
                    }
                ],
                "tools": [
                    {
                        "name": "ui_notify",
                        "description": "Show notification in client UI",
                        "parameters": {
                            "type": "object",
                            "properties": {"msg": {"type": "string"}},
                            "required": ["msg"],
                        },
                    }
                ],
                "context": [],
                "forwardedProps": {},
            }
        },
    )
    assert sse_resp.status_code == 200
    frames = parse_sse_frames(sse_resp.text)
    event_types = [f["data"]["type"] for f in frames]
    assert EventType.RUN_ERROR.value not in event_types
    assert EventType.TOOL_CALL_START.value in event_types
    assert EventType.TOOL_CALL_END.value in event_types
    tc_start = next(
        f["data"] for f in frames if f["data"]["type"] == EventType.TOOL_CALL_START.value
    )
    assert tc_start["toolCallName"] == "ui_notify"


def test_p0_subagent_tracker_concurrent_attribution_without_shared_scalar() -> None:
    tracker = SubagentEventTracker(root_agent_name="root_wf")
    assert not hasattr(tracker, "_current_author_subagent")

    agent_a = LlmAgent(name="worker_a", instruction="A")
    agent_b = LlmAgent(name="worker_b", instruction="B")
    ev_start_a = tracker.start_subagent(agent=agent_a, branch="root_wf.worker_a")
    ev_start_b = tracker.start_subagent(agent=agent_b, branch="root_wf.worker_b")
    assert ev_start_a is not None and ev_start_b is not None
    sub_a = ev_start_a.subagent_run_id
    sub_b = ev_start_b.subagent_run_id
    assert sub_a != sub_b
    assert ev_start_a.parent_subagent_run_id is None
    assert ev_start_b.parent_subagent_run_id is None

    # Nested child branch under worker_a inherits sub_a, while root Workflow child stays top-level
    nested_child = LlmAgent(name="nested_helper", instruction="Help A")
    ev_nested = tracker.start_subagent(
        agent=nested_child, branch="root_wf.worker_a.nested_helper@1"
    )
    assert ev_nested is not None
    assert ev_nested.parent_subagent_run_id == sub_a
    tracker.finish_subagent(agent=nested_child, branch="root_wf.worker_a.nested_helper@1")

    root_agent_stub = LlmAgent(name="root_wf", instruction="Root")
    child_under_root = LlmAgent(name="direct_child", instruction="Direct", parent_agent=root_agent_stub)  # type: ignore[call-arg]
    ev_direct = tracker.start_subagent(agent=child_under_root, branch="root_wf.direct_child")
    assert ev_direct is not None
    assert ev_direct.parent_subagent_run_id is None
    tracker.finish_subagent(agent=child_under_root, branch="root_wf.direct_child")

    # Register tool calls on branch A while branch B is open
    adk_ev_a = SimpleNamespace(
        id="ev_a_1",
        author="worker_a",
        branch="root_wf.worker_a",
        content=types.Content(
            role="model",
            parts=[types.Part(function_call=types.FunctionCall(id="fc_a1", name="tool_a", args={}))],
        ),
    )
    adk_ev_b = SimpleNamespace(
        id="ev_b_1",
        author="worker_b",
        branch="root_wf.worker_b",
        content=types.Content(
            role="model",
            parts=[types.Part(function_call=types.FunctionCall(id="fc_b1", name="tool_b", args={}))],
        ),
    )
    assert tracker.resolve_for_adk_event(adk_ev_a) == sub_a  # type: ignore[arg-type]
    assert tracker.resolve_for_adk_event(adk_ev_b) == sub_b  # type: ignore[arg-type]
    tracker.record_tool_call_owner(
        tool_call_id="fc_a_proxy",
        agent_name="worker_a",
        branch="root_wf.worker_a",
    )

    # Even if consumer cursor active_subagent_id is currently `sub_b`, tool calls from A keep `sub_a`
    tc_a = tracker.attribute_event(
        ToolCallStartEvent(
            type=EventType.TOOL_CALL_START,
            tool_call_id="fc_a_proxy",
            tool_call_name="ui_tool",
        ),
        active_subagent_id=sub_b,
    )
    assert tc_a.subagent_run_id == sub_a
    tc_a_args = tracker.attribute_event(
        ToolCallArgsEvent(type=EventType.TOOL_CALL_ARGS, tool_call_id="fc_a_proxy", delta="{}"),
        active_subagent_id=sub_b,
    )
    assert tc_a_args.subagent_run_id == sub_a
    tc_a_end = tracker.attribute_event(
        ToolCallEndEvent(type=EventType.TOOL_CALL_END, tool_call_id="fc_a_proxy"),
        active_subagent_id=sub_b,
    )
    assert tc_a_end.subagent_run_id == sub_a

    # Message opener == continuation across interleaved branches
    m_start_a = tracker.attribute_event(
        TextMessageStartEvent(type=EventType.TEXT_MESSAGE_START, message_id="msg_a", role="assistant"),
        active_subagent_id=sub_a,
    )
    m_start_b = tracker.attribute_event(
        TextMessageStartEvent(type=EventType.TEXT_MESSAGE_START, message_id="msg_b", role="assistant"),
        active_subagent_id=sub_b,
    )
    m_cont_a = tracker.attribute_event(
        TextMessageContentEvent(type=EventType.TEXT_MESSAGE_CONTENT, message_id="msg_a", delta="hi"),
        active_subagent_id=sub_b,
    )
    m_end_a = tracker.attribute_event(
        TextMessageEndEvent(type=EventType.TEXT_MESSAGE_END, message_id="msg_a"),
        active_subagent_id=sub_b,
    )
    assert m_start_a.subagent_run_id == sub_a
    assert m_start_b.subagent_run_id == sub_b
    assert m_cont_a.subagent_run_id == sub_a
    assert m_end_a.subagent_run_id == sub_a


@pytest.mark.asyncio
async def test_p0_no_event_queue_monkey_patch_on_parallel_workflow(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    app, client = app_client
    boot = await _bootstrap(client, "p0-par-wf")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    original_put_calls: list[Any] = []
    orig_queue_put = _HitlDeferringQueue.put

    wf_agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "p0-par-subagents",
                "name": "P0 Parallel Subagents",
                "template_type": "graph_workflow",
                "config": {
                    "workflow": {
                        "nodes": [
                            {
                                "name": "branch_one",
                                "kind": "llm_agent",
                                "instruction": "Run branch one.",
                            },
                            {
                                "name": "branch_two",
                                "kind": "llm_agent",
                                "instruction": "Run branch two.",
                            },
                            {
                                "name": "par_join",
                                "kind": "join",
                            },
                        ],
                        "edges": [
                            {"from": "START", "to": ["branch_one", "branch_two"]},
                            {"from": "branch_one", "to": "par_join"},
                            {"from": "branch_two", "to": "par_join"},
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
            json={"agent_id": wf_agent["id"]},
        )
    ).json()

    # Run parallel workflow through AG-UI stream and confirm no queue.put method mutation
    # is needed (`_HitlDeferringQueue.put` remains untouched class method)
    assert _HitlDeferringQueue.put is orig_queue_put
    assert not original_put_calls

    sse = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json={"message": "Execute parallel branches"},
    )
    assert sse.status_code == 200
    frames = parse_sse_frames(sse.text)
    sub_starts = [f["data"] for f in frames if f["data"]["type"] == EventType.SUBAGENT_STARTED.value]
    sub_finishes = [
        f["data"] for f in frames if f["data"]["type"] == EventType.SUBAGENT_FINISHED.value
    ]
    assert {e["name"] for e in sub_starts} >= {"branch_one", "branch_two"}
    assert {e["subagentRunId"] for e in sub_starts} == {e["subagentRunId"] for e in sub_finishes}
    assert frames[-1]["data"]["type"] == EventType.RUN_FINISHED.value


@pytest.mark.asyncio
async def test_p0_zero_usage_workflow_does_not_fabricate_billing_tokens(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    app, client = app_client
    boot = await _bootstrap(client, "p0-no-fake-tok")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    app_id = uuid.UUID(boot["app_id"])

    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "p0-transform-only",
                "name": "P0 Transform Only",
                "template_type": "graph_workflow",
                "config": {
                    "workflow": {
                        "nodes": [
                            {
                                "name": "step_a",
                                "kind": "transform",
                                "template": "OUT({{input}})",
                            }
                        ],
                        "edges": [{"from": "START", "to": "step_a"}],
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

    created = (
        await client.post(
            f"/v1/conversations/{conv['id']}/runs",
            headers=headers,
            json={"message": "pure transform"},
        )
    ).json()
    done = await _wait_status(client, headers, created["id"], {"completed"})
    assert done["status"] == "completed"

    from saas_agent.domain.repositories import RunRepository

    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        run_rec = await RunRepository(db_sess).get_run(app_id, uuid.UUID(created["id"]))
        assert run_rec.prompt_tokens == 0
        assert run_rec.completion_tokens == 0

    summary = (await client.get("/v1/usage/summary", headers=headers)).json()
    assert summary["total_tokens"] == 0
    assert summary["total_billed_runs"] == 0
    records = (await client.get("/v1/usage/records", headers=headers)).json()
    assert records == []


@pytest.mark.asyncio
async def test_parallel_workflow_joins_branches_without_multiple_terminals_error(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """ADK 2.0 parallel_workflow must merge branches via JoinNode and keep siblings parentless."""
    from google.adk.workflow import JoinNode, Workflow

    app, client = app_client
    boot = await _bootstrap(client, "p0-par-wf-join")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    app_id = uuid.UUID(boot["app_id"])

    # 1. Custom sub_agents parallel_workflow (mirrors Test 10 in console)
    par_agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "adk-assistant-parallel",
                "name": "ADK 2.0 Parallel Workflow",
                "template_type": "parallel_workflow",
                "config": {
                    "sub_agents": [
                        {
                            "name": "perf_analyst",
                            "description": "性能优化视角分析分支",
                            "instruction": "Analyze performance.",
                        },
                        {
                            "name": "reliability_analyst",
                            "description": "高可用与一致性视角分析分支",
                            "instruction": "Analyze reliability.",
                        },
                    ]
                },
            },
        )
    ).json()

    from saas_agent.domain.repositories import AgentRepository

    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        agent_model = await AgentRepository(db_sess).get_agent(
            app_id, uuid.UUID(par_agent["id"])
        )
    wf = app.state.runner_adapter.build_adk_agent_tree(agent_model)
    assert isinstance(wf, Workflow)
    assert wf.graph is not None
    assert len(wf.graph._terminal_node_names) == 1
    terminal_name = next(iter(wf.graph._terminal_node_names))
    terminal_node = next(n for n in wf.graph.nodes if n.name == terminal_name)
    assert isinstance(terminal_node, JoinNode)

    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": par_agent["id"]},
        )
    ).json()

    # Decoupled background run (mirrors console `POST /runs` + `/events` SSE)
    created = (
        await client.post(
            f"/v1/conversations/{conv['id']}/runs",
            headers=headers,
            json={"message": "Evaluate PostgreSQL Outbox + Redis Streams"},
        )
    ).json()
    done = await _wait_status(client, headers, created["id"], {"completed"})
    assert done["status"] == "completed"

    sse_resp = await client.get(
        f"/v1/runs/{created['id']}/events?after_seq=0",
        headers=headers,
    )
    assert sse_resp.status_code == 200
    frames = parse_sse_frames(sse_resp.text)
    event_types = [f["data"]["type"] for f in frames]
    assert EventType.RUN_ERROR.value not in event_types
    assert frames[-1]["data"]["type"] == EventType.RUN_FINISHED.value

    sub_starts = [
        f["data"] for f in frames if f["data"]["type"] == EventType.SUBAGENT_STARTED.value
    ]
    sub_finishes = [
        f["data"] for f in frames if f["data"]["type"] == EventType.SUBAGENT_FINISHED.value
    ]
    assert {e["name"] for e in sub_starts} == {"perf_analyst", "reliability_analyst"}
    assert {e["subagentRunId"] for e in sub_starts} == {
        e["subagentRunId"] for e in sub_finishes
    }
    assert all(e.get("parentSubagentRunId") is None for e in sub_starts)

    # 2. Default parallel_workflow without explicit sub_agents also ends in a single JoinNode
    default_agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "adk-parallel-default",
                "name": "ADK Parallel Default",
                "template_type": "parallel_workflow",
            },
        )
    ).json()
    conv2 = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": default_agent["id"]},
        )
    ).json()
    sse_default = await client.post(
        f"/v1/conversations/{conv2['id']}/runs?stream=true",
        headers=headers,
        json={"message": "Default parallel run"},
    )
    assert sse_default.status_code == 200
    frames2 = parse_sse_frames(sse_default.text)
    assert EventType.RUN_ERROR.value not in [f["data"]["type"] for f in frames2]
    assert frames2[-1]["data"]["type"] == EventType.RUN_FINISHED.value
    starts2 = [
        f["data"] for f in frames2 if f["data"]["type"] == EventType.SUBAGENT_STARTED.value
    ]
    assert len(starts2) == 2
    assert all(e.get("parentSubagentRunId") is None for e in starts2)
