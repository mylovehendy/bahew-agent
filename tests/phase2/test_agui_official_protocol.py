"""Integration tests for official AG-UI protocol compatible endpoints.

Verifies direct connection without `agui_input` wrapping:
- `POST /v1/agents/{agent_id}/agui` (CopilotKit / `@ag-ui/client` `HttpAgent` style)
- `GET /v1/agents/{agent_id}/agui/capabilities` (`ag_ui.core.capabilities.AgentCapabilities`)
- `POST /v1/conversations/{conversation_id}/agui`
- Strict SSE `\n\n` framing & `ag_ui.core.Event` schema validation for every frame
- Complete message, backend tool call, frontend `AGUIToolset` continuation, state sync, error, and tenant isolation flows
"""

from __future__ import annotations

import asyncio
from typing import Any
import uuid

from ag_ui.core import (
    AssistantMessage,
    Event,
    EventType,
    RunAgentInput,
    Tool,
    ToolCall,
    ToolMessage,
    UserMessage,
    FunctionCall,
)
from ag_ui.core.capabilities import AgentCapabilities
import httpx
from pydantic import TypeAdapter
import pytest

from tests.conftest import parse_sse_frames

_EVENT_ADAPTER: TypeAdapter[Event] = TypeAdapter(Event)


def _assert_official_agui_sse_stream(
    resp: httpx.Response,
    *,
    expected_thread_id: str,
    expected_run_id: str,
) -> list[dict[str, Any]]:
    """Verify HTTP headers, `\n\n` SSE framing compatible with `@ag-ui/client`, and official event schemas."""
    assert resp.status_code == 200, resp.text
    assert resp.headers.get("content-type", "").startswith("text/event-stream")
    assert resp.headers.get("x-run-id")
    assert resp.headers.get("x-conversation-id")
    # `@ag-ui/client` `parseSSEStream` splits strictly on `\n\n`; ensure CRLF separators are not emitted.
    assert "\r\n\r\n" not in resp.text

    frames = parse_sse_frames(resp.text)
    assert len(frames) >= 2

    # Validate every frame against official `ag_ui.core.Event` union and sequence guarantees.
    parsed_events: list[Event] = []
    open_messages: set[str] = set()
    open_tool_calls: set[str] = set()
    open_steps: set[str] = set()
    seen_terminal = False

    for frame in frames:
        assert not seen_terminal, f"Event emitted after terminal event: {frame}"
        evt = _EVENT_ADAPTER.validate_python(frame["data"])
        parsed_events.append(evt)
        etype = evt.type

        if etype in (EventType.RUN_STARTED, EventType.RUN_FINISHED):
            assert evt.thread_id == expected_thread_id
            assert evt.run_id == expected_run_id

        if etype == EventType.STEP_STARTED:
            open_steps.add(evt.step_name)
        elif etype == EventType.STEP_FINISHED:
            open_steps.discard(evt.step_name)
        elif etype == EventType.TEXT_MESSAGE_START:
            open_messages.add(evt.message_id)
        elif etype == EventType.TEXT_MESSAGE_END:
            open_messages.discard(evt.message_id)
        elif etype == EventType.TOOL_CALL_START:
            open_tool_calls.add(evt.tool_call_id)
        elif etype == EventType.TOOL_CALL_END:
            open_tool_calls.discard(evt.tool_call_id)
        elif etype in (EventType.RUN_FINISHED, EventType.RUN_ERROR):
            seen_terminal = True

    assert parsed_events[0].type == EventType.RUN_STARTED
    assert parsed_events[-1].type in (EventType.RUN_FINISHED, EventType.RUN_ERROR)
    if parsed_events[-1].type == EventType.RUN_FINISHED:
        assert not open_steps, f"Unclosed steps: {open_steps}"
        assert not open_messages, f"Unclosed messages: {open_messages}"
        assert not open_tool_calls, f"Unclosed tool calls: {open_tool_calls}"

    return frames


async def _create_tenant_and_agent(
    client: httpx.AsyncClient,
    *,
    slug: str,
    enabled_tools: list[str] | None = None,
    config: dict[str, Any] | None = None,
) -> tuple[dict[str, str], str]:
    tenant = (
        await client.post(
            "/v1/apps",
            json={
                "name": f"Tenant {slug}",
                "slug": slug,
                "admin_email": f"admin@{slug}.example.com",
                "admin_display_name": "Admin",
            },
        )
    ).json()
    headers = {"Authorization": f"Bearer {tenant['access_token']}"}
    agent_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": f"agent-{slug}",
            "name": f"Agent {slug}",
            "description": "AG-UI compatible agent",
            "model_provider": "mock",
            "model_name": "mock-adk-model",
            "enabled_tools": enabled_tools or ["calculate_math", "get_current_time"],
            "config": config or {"enable_agui_frontend_tools": True},
        },
    )
    assert agent_resp.status_code == 201, agent_resp.text
    return headers, agent_resp.json()["id"]


@pytest.mark.asyncio
async def test_agui_agent_endpoint_direct_run_agent_input_messages_and_capabilities(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify raw `RunAgentInput` POST, capabilities discovery, text stream, and threadId reuse."""
    _app, client = app_client
    headers, agent_id = await _create_tenant_and_agent(client, slug="agui-direct-msg")

    # 1. Verify official `AgentCapabilities` endpoint
    cap_resp = await client.get(
        f"/v1/agents/{agent_id}/agui/capabilities",
        headers=headers,
    )
    assert cap_resp.status_code == 200, cap_resp.text
    caps = AgentCapabilities.model_validate(cap_resp.json())
    assert caps.transport is not None and caps.transport.streaming is True
    assert caps.tools is not None and caps.tools.client_provided is True
    assert caps.state is not None and caps.state.snapshots is True

    # 2. Send official `RunAgentInput` directly (non-UUID threadId, as CopilotKit / custom clients can supply)
    thread_id = "copilotkit-thread-alpha"
    run1_input = RunAgentInput(
        thread_id=thread_id,
        run_id="client-run-1",
        state={"workspace": "billing"},
        messages=[UserMessage(id="u-1", role="user", content="Hello AG-UI standard endpoint")],
        tools=[],
        context=[],
        forwarded_props={"source": "http-agent"},
    )
    resp1 = await client.post(
        f"/v1/agents/{agent_id}/agui",
        headers={**headers, "Accept": "text/event-stream"},
        json=run1_input.model_dump(by_alias=True, exclude_none=True),
    )
    frames1 = _assert_official_agui_sse_stream(
        resp1,
        expected_thread_id=thread_id,
        expected_run_id="client-run-1",
    )
    conv_id_turn1 = resp1.headers["X-Conversation-Id"]
    event_types1 = [f["data"]["type"] for f in frames1]
    assert EventType.STEP_STARTED.value in event_types1
    assert EventType.STEP_FINISHED.value in event_types1
    assert EventType.TEXT_MESSAGE_START.value in event_types1
    assert EventType.TEXT_MESSAGE_CONTENT.value in event_types1
    assert EventType.TEXT_MESSAGE_END.value in event_types1
    assert EventType.STATE_SNAPSHOT.value in event_types1

    text1 = "".join(
        f["data"].get("delta", "")
        for f in frames1
        if f["data"]["type"] == EventType.TEXT_MESSAGE_CONTENT.value
    )
    assert "Processed: Hello AG-UI standard endpoint" in text1

    # 3. Second turn with same client `threadId` reuses the exact same Conversation + updates state
    run2_input = RunAgentInput(
        thread_id=thread_id,
        run_id="client-run-2",
        state={"workspace": "settings", "counter": 2},
        messages=[
            UserMessage(id="u-1", role="user", content="Hello AG-UI standard endpoint"),
            UserMessage(id="u-2", role="user", content="Second turn message"),
        ],
        tools=[],
        context=[],
        forwarded_props={},
    )
    resp2 = await client.post(
        f"/v1/agents/{agent_id}/agui",
        headers={**headers, "Accept": "text/event-stream"},
        json=run2_input.model_dump(by_alias=True, exclude_none=True),
    )
    frames2 = _assert_official_agui_sse_stream(
        resp2,
        expected_thread_id=thread_id,
        expected_run_id="client-run-2",
    )
    assert resp2.headers["X-Conversation-Id"] == conv_id_turn1

    state_snaps = [
        f["data"]["snapshot"]
        for f in frames2
        if f["data"]["type"] == EventType.STATE_SNAPSHOT.value
    ]
    assert state_snaps
    assert state_snaps[-1]["workspace"] == "settings"
    assert state_snaps[-1]["counter"] == 2

    # Persisted conversation state matches latest state update
    conv_state = await client.get(f"/v1/conversations/{conv_id_turn1}/state", headers=headers)
    assert conv_state.status_code == 200
    assert conv_state.json()["state"]["workspace"] == "settings"
    assert conv_state.json()["state"]["counter"] == 2


@pytest.mark.asyncio
async def test_agui_endpoint_backend_tool_call_and_frontend_tool_continuation(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify full backend tool execution and frontend AGUIToolset multi-turn continuation."""
    _app, client = app_client
    headers, agent_id = await _create_tenant_and_agent(client, slug="agui-tools")

    # Part A: Backend tool call (`calculate_math`) via client-generated UUIDv4 threadId
    client_thread_uuid = str(uuid.uuid4())
    math_input = RunAgentInput(
        thread_id=client_thread_uuid,
        run_id="run-math-1",
        state={},
        messages=[UserMessage(id="m-1", role="user", content="Please run [CALL_MATH: (15 + 5) * 4]")],
        tools=[],
        context=[],
        forwarded_props={},
    )
    math_resp = await client.post(
        f"/v1/agents/{agent_id}/agui",
        headers={**headers, "Accept": "text/event-stream"},
        json=math_input.model_dump(by_alias=True, exclude_none=True),
    )
    math_frames = _assert_official_agui_sse_stream(
        math_resp,
        expected_thread_id=client_thread_uuid,
        expected_run_id="run-math-1",
    )
    assert math_resp.headers["X-Conversation-Id"] == client_thread_uuid
    math_types = [f["data"]["type"] for f in math_frames]
    assert EventType.TOOL_CALL_START.value in math_types
    assert EventType.TOOL_CALL_ARGS.value in math_types
    assert EventType.TOOL_CALL_END.value in math_types
    assert EventType.TOOL_CALL_RESULT.value in math_types
    assert math_types[-1] == EventType.RUN_FINISHED.value
    tool_res = next(f["data"] for f in math_frames if f["data"]["type"] == EventType.TOOL_CALL_RESULT.value)
    assert "80" in tool_res["content"]

    # Part B: Frontend AGUIToolset tool call + Turn 2 ToolMessage via `/v1/conversations/{id}/agui`
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent_id, "title": "Conv AG-UI Direct"},
        )
    ).json()
    conv_id = conv["id"]

    frontend_tools = [
        Tool(
            name="open_billing_drawer",
            description="Open the billing drawer in the UI",
            parameters={
                "type": "object",
                "properties": {"tab": {"type": "string"}},
                "required": ["tab"],
            },
        )
    ]
    fe_turn1 = RunAgentInput(
        thread_id=conv_id,
        run_id="fe-run-1",
        state={"theme": "dark"},
        messages=[
            UserMessage(
                id="fe-u-1",
                role="user",
                content='[CALL_TOOL: open_billing_drawer | {"tab": "invoices"}]',
            )
        ],
        tools=frontend_tools,
        context=[],
        forwarded_props={},
    )
    fe_resp1 = await client.post(
        f"/v1/conversations/{conv_id}/agui",
        headers={**headers, "Accept": "text/event-stream"},
        json=fe_turn1.model_dump(by_alias=True, exclude_none=True),
    )
    fe_frames1 = _assert_official_agui_sse_stream(
        fe_resp1,
        expected_thread_id=conv_id,
        expected_run_id="fe-run-1",
    )
    tc_start = next(
        f["data"]
        for f in fe_frames1
        if f["data"]["type"] == EventType.TOOL_CALL_START.value
        and f["data"].get("toolCallName") == "open_billing_drawer"
    )
    assert fe_frames1[-1]["data"].get("outcome") is None

    # Turn 2: client returns ToolMessage for `tc_start["toolCallId"]`
    fe_turn2 = RunAgentInput(
        thread_id=conv_id,
        run_id="fe-run-2",
        state={"theme": "dark", "drawerOpen": True},
        messages=[
            UserMessage(
                id="fe-u-1",
                role="user",
                content='[CALL_TOOL: open_billing_drawer | {"tab": "invoices"}]',
            ),
            AssistantMessage(
                id="fe-a-1",
                role="assistant",
                tool_calls=[
                    ToolCall(
                        id=tc_start["toolCallId"],
                        type="function",
                        function=FunctionCall(
                            name="open_billing_drawer",
                            arguments='{"tab": "invoices"}',
                        ),
                    )
                ],
            ),
            ToolMessage(
                id="fe-t-1",
                role="tool",
                tool_call_id=tc_start["toolCallId"],
                content='{"opened": true, "tab": "invoices"}',
            ),
        ],
        tools=frontend_tools,
        context=[],
        forwarded_props={},
    )
    fe_resp2 = await client.post(
        f"/v1/conversations/{conv_id}/agui",
        headers={**headers, "Accept": "text/event-stream"},
        json=fe_turn2.model_dump(by_alias=True, exclude_none=True),
    )
    fe_frames2 = _assert_official_agui_sse_stream(
        fe_resp2,
        expected_thread_id=conv_id,
        expected_run_id="fe-run-2",
    )
    txt2 = "".join(
        f["data"].get("delta", "")
        for f in fe_frames2
        if f["data"]["type"] == EventType.TEXT_MESSAGE_CONTENT.value
    )
    assert "open_billing_drawer" in txt2


@pytest.mark.asyncio
async def test_agui_endpoint_error_event_and_tenant_isolation(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify `RUN_ERROR` terminal framing, thread-agent conflict, and cross-tenant isolation."""
    _app, client = app_client
    headers_a, agent_a = await _create_tenant_and_agent(client, slug="agui-iso-a")
    _headers_a2, agent_a2 = await _create_tenant_and_agent(client, slug="agui-iso-a2")
    headers_b, _agent_b = await _create_tenant_and_agent(client, slug="agui-iso-b")

    # 1. Cross-tenant access to Agent A must return 404
    cross_run = await client.post(
        f"/v1/agents/{agent_a}/agui",
        headers={**headers_b, "Accept": "text/event-stream"},
        json=RunAgentInput(
            thread_id="t-cross",
            run_id="r-cross",
            state={},
            messages=[UserMessage(id="u-c", role="user", content="hi")],
            tools=[],
            context=[],
            forwarded_props={},
        ).model_dump(by_alias=True, exclude_none=True),
    )
    assert cross_run.status_code == 404

    cross_cap = await client.get(
        f"/v1/agents/{agent_a}/agui/capabilities",
        headers=headers_b,
    )
    assert cross_cap.status_code == 404

    # 2. Simulated runtime error inside stream emits official `RUN_ERROR` (not `RUN_FINISHED`)
    err_resp = await client.post(
        f"/v1/agents/{agent_a}/agui",
        headers={**headers_a, "Accept": "text/event-stream"},
        json=RunAgentInput(
            thread_id="t-err-1",
            run_id="r-err-1",
            state={},
            messages=[UserMessage(id="u-err", role="user", content="[SIMULATE_PRIMARY_429]")],
            tools=[],
            context=[],
            forwarded_props={},
        ).model_dump(by_alias=True, exclude_none=True),
    )
    err_frames = _assert_official_agui_sse_stream(
        err_resp,
        expected_thread_id="t-err-1",
        expected_run_id="r-err-1",
    )
    err_types = [f["data"]["type"] for f in err_frames]
    assert err_types[-1] == EventType.RUN_ERROR.value
    assert EventType.RUN_FINISHED.value not in err_types

    # Wait briefly so background task settles cleanly before fixture teardown
    run_id = err_resp.headers["X-Run-Id"]
    for _ in range(20):
        st = (await client.get(f"/v1/runs/{run_id}", headers=headers_a)).json()["status"]
        if st in ("failed", "completed"):
            break
        await asyncio.sleep(0.05)

    # 3. Attempting to reuse a UUID conversation bound to agent_a with agent_a2 fails with 409
    conv_uuid = err_resp.headers["X-Conversation-Id"]
    # Create an agent under the same tenant A to test thread-agent mismatch
    agent_same_tenant = (
        await client.post(
            "/v1/agents",
            headers=headers_a,
            json={"slug": "second-agent-a", "name": "Second Agent"},
        )
    ).json()["id"]
    mismatch = await client.post(
        f"/v1/agents/{agent_same_tenant}/agui",
        headers={**headers_a, "Accept": "text/event-stream"},
        json=RunAgentInput(
            thread_id=conv_uuid,
            run_id="r-mismatch",
            state={},
            messages=[UserMessage(id="u-m", role="user", content="hello")],
            tools=[],
            context=[],
            forwarded_props={},
        ).model_dump(by_alias=True, exclude_none=True),
    )
    assert mismatch.status_code == 409
