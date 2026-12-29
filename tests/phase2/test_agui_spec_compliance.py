"""Comprehensive AG-UI 1.0 Specification & Google ADK Compliance Tests.

Covers all audit remediation items:
1. `AGUIEventSanitizer`: `REASONING_MESSAGE_CHUNK` suppression, per-owner `subagentRunId` step tracking,
   internal state key stripping (`STATE_SNAPSHOT`, `STATE_DELTA`), and passthrough of `RAW`/`*_CHUNK`/`ACTIVITY_*`.
2. Pre-run validation & versioning: 422 on non-object `state`, 400 on unsupported major `protocolVersion`,
   minor version tolerance, non-UUID `parentRunId` preservation.
3. `STATE_SNAPSHOT` internal-key cleanliness, `RunAgentInput.context` injection to LLM, and
   `/v1/runs/{id}/events` client identifier projection on reconnect with `\n\n` LF framing.
4. Direct `RunAgentInput.resume` closure & `INTERRUPT_RESUME_REQUIRED` enforcement via `/v1/agents/{id}/agui`
   (including `adk_request_credential` auto-detection without custom `forwardedProps`).
5. Multi-agent `SUBAGENT_STARTED` / `SUBAGENT_FINISHED` + `subagentRunId` attribution + `/agui/capabilities`,
   `CUSTOM("adk_ui_widget")` on main path, `STATE_DELTA`, `MESSAGES_SNAPSHOT`, and `RUN_FINISHED.usage`.
"""

from __future__ import annotations

import asyncio
from typing import Any
import uuid

from ag_ui.core import (
    ActivityDeltaEvent,
    ActivitySnapshotEvent,
    Context,
    CustomEvent,
    Event,
    EventType,
    RawEvent,
    ReasoningEncryptedValueEvent,
    ReasoningEndEvent,
    ReasoningMessageChunkEvent,
    ReasoningMessageContentEvent,
    ReasoningMessageEndEvent,
    ReasoningMessageStartEvent,
    ReasoningStartEvent,
    ResumeEntry,
    RunAgentInput,
    StateDeltaEvent,
    StateSnapshotEvent,
    StepFinishedEvent,
    StepStartedEvent,
    TextMessageChunkEvent,
    ToolCallChunkEvent,
    UserMessage,
)
from ag_ui.core.capabilities import AgentCapabilities
from google.adk.events.event_actions import EventActions
from google.adk.events.ui_widget import UiWidget
from google.adk.plugins import BasePlugin
from google.genai import types
from pydantic import TypeAdapter
import pytest

from saas_agent.agent_runtime.callbacks import CALLBACK_REGISTRY, register_agent_callback
from saas_agent.agent_runtime.plugins import PLUGIN_FACTORY_REGISTRY, register_plugin_factory
from saas_agent.event_engine.sanitizer import AGUIEventSanitizer
from tests.conftest import parse_sse_frames

_EVENT_ADAPTER: TypeAdapter[Event] = TypeAdapter(Event)


def _assert_agui_stream_invariants(frames: list[dict[str, Any]]) -> list[Event]:
    """Validate every frame against official `ag_ui.core.Event` and AG-UI 1.0 invariants."""
    events: list[Event] = []
    open_msgs: dict[str, str | None] = {}
    open_tools: dict[str, str | None] = {}
    open_steps: dict[tuple[str, str | None], bool] = {}
    active_subagents: set[str] = set()
    closed_subagents: set[str] = set()
    seen_terminal = False

    for frame in frames:
        assert not seen_terminal, f"Event emitted after terminal event: {frame}"
        evt = _EVENT_ADAPTER.validate_python(frame["data"])
        events.append(evt)
        etype = evt.type
        sub_id = getattr(evt, "subagent_run_id", None)

        if sub_id is not None and etype not in (
            EventType.SUBAGENT_STARTED,
            EventType.SUBAGENT_FINISHED,
            EventType.SUBAGENT_ERROR,
        ):
            assert sub_id in active_subagents, (
                f"Event {etype} attributed to non-active subagent {sub_id}"
            )

        if etype == EventType.SUBAGENT_STARTED:
            assert evt.subagent_run_id not in active_subagents
            assert evt.subagent_run_id not in closed_subagents
            active_subagents.add(evt.subagent_run_id)
        elif etype == EventType.SUBAGENT_FINISHED:
            assert evt.subagent_run_id in active_subagents
            active_subagents.remove(evt.subagent_run_id)
            closed_subagents.add(evt.subagent_run_id)
        elif etype == EventType.STEP_STARTED:
            open_steps[(evt.step_name, sub_id)] = True
        elif etype == EventType.STEP_FINISHED:
            assert open_steps.pop((evt.step_name, sub_id), False), (
                f"STEP_FINISHED without matching opener: {(evt.step_name, sub_id)}"
            )
        elif etype == EventType.TEXT_MESSAGE_START:
            open_msgs[evt.message_id] = sub_id
        elif etype == EventType.TEXT_MESSAGE_CONTENT:
            if sub_id is not None:
                assert open_msgs[evt.message_id] == sub_id
        elif etype == EventType.TEXT_MESSAGE_END:
            opener_sub = open_msgs.pop(evt.message_id)
            if sub_id is not None:
                assert opener_sub == sub_id
        elif etype == EventType.TOOL_CALL_START:
            open_tools[evt.tool_call_id] = sub_id
        elif etype == EventType.TOOL_CALL_ARGS:
            if sub_id is not None:
                assert open_tools[evt.tool_call_id] == sub_id
        elif etype == EventType.TOOL_CALL_END:
            opener_tool_sub = open_tools.pop(evt.tool_call_id, None)
            if sub_id is not None:
                assert opener_tool_sub == sub_id
        elif etype in (EventType.RUN_FINISHED, EventType.RUN_ERROR):
            seen_terminal = True

    assert events[0].type == EventType.RUN_STARTED
    assert events[-1].type in (EventType.RUN_FINISHED, EventType.RUN_ERROR)
    if events[-1].type == EventType.RUN_FINISHED:
        assert not open_steps, f"Unclosed steps: {open_steps}"
        assert not open_msgs, f"Unclosed messages: {open_msgs}"
        assert not open_tools, f"Unclosed tools: {open_tools}"
        assert not active_subagents, f"Unclosed subagents before RUN_FINISHED: {active_subagents}"
    return events


async def _bootstrap(client: Any, slug: str) -> tuple[dict[str, str], str]:
    t = (
        await client.post(
            "/v1/apps",
            json={
                "name": f"Spec Tenant {slug}",
                "slug": f"spec-{slug}",
                "admin_email": f"admin-{slug}@example.com",
            },
        )
    ).json()
    return {"Authorization": f"Bearer {t['access_token']}"}, t["app_id"]


def test_sanitizer_chunks_subagent_steps_and_state_filtering() -> None:
    """Verify REASONING_MESSAGE_CHUNK suppression, per-subagent thinking steps, state filtering & passthrough."""
    san = AGUIEventSanitizer()

    # 1. Reasoning chunk for subagent opens StepStarted with matching subagent_run_id and hides chunk
    out1 = san.process_event(
        ReasoningMessageChunkEvent(
            type=EventType.REASONING_MESSAGE_CHUNK,
            message_id="rm-1",
            delta="secret thought chunk",
            subagent_run_id="sub_a",
        )
    )
    assert len(out1) == 1
    assert isinstance(out1[0], StepStartedEvent)
    assert out1[0].step_name == "thinking"
    assert out1[0].subagent_run_id == "sub_a"

    # 2. Text message for parent runs alongside without closing sub_a's thinking step until sub_a speaks or flushes
    out2 = san.process_event(
        TextMessageChunkEvent(
            type=EventType.TEXT_MESSAGE_CHUNK,
            message_id="m-parent",
            delta="hello ",
        )
    )
    assert len(out2) == 1 and isinstance(out2[0], TextMessageChunkEvent)

    # 3. Subagent non-reasoning event closes sub_a thinking step with subagent_run_id="sub_a"
    out3 = san.process_event(
        ToolCallChunkEvent(
            type=EventType.TOOL_CALL_CHUNK,
            tool_call_id="tc-1",
            tool_call_name="ping",
            delta="{}",
            subagent_run_id="sub_a",
        )
    )
    assert len(out3) == 2
    assert isinstance(out3[0], StepFinishedEvent)
    assert out3[0].subagent_run_id == "sub_a"
    assert isinstance(out3[1], ToolCallChunkEvent)

    # 4. StateSnapshot & StateDelta strip all server/middleware internal keys
    out4 = san.process_event(
        StateSnapshotEvent(
            type=EventType.STATE_SNAPSHOT,
            snapshot={
                "tenant_id": "t-1",
                "conversation_id": "c-1",
                "_ag_ui_thread_id": "thr-1",
                "_ag_ui_context": [{"description": "x", "value": "y"}],
                "temp:scratch": 123,
                "pending_tool_calls": ["tc-x"],
                "lro_tool_call_id_remap": {"a": "b"},
                "workspace": "billing",
            },
        )
    )
    assert out4[0].snapshot == {"workspace": "billing"}  # type: ignore[union-attr]

    assert (
        san.process_event(
            StateDeltaEvent(
                type=EventType.STATE_DELTA,
                delta=[
                    {"op": "add", "path": "/tenant_id", "value": "t-1"},
                    {"op": "replace", "path": "/_ag_ui_context", "value": []},
                ],
            )
        )
        == []
    )
    kept_delta = san.process_event(
        StateDeltaEvent(
            type=EventType.STATE_DELTA,
            delta=[
                {"op": "add", "path": "/temp:foo", "value": 1},
                {"op": "add", "path": "/counter", "value": 42},
            ],
        )
    )
    assert [
        op.model_dump(by_alias=True, exclude_none=True)
        for op in kept_delta[0].delta  # type: ignore[union-attr]
    ] == [{"op": "add", "path": "/counter", "value": 42}]

    # 5. Passthrough of Raw, ActivitySnapshot, ActivityDelta
    for passthrough_evt in (
        RawEvent(type=EventType.RAW, event={"vendor": "custom"}, source="test"),
        ActivitySnapshotEvent(
            type=EventType.ACTIVITY_SNAPSHOT,
            message_id="act-1",
            activity_type="PROGRESS",
            content={"pct": 50},
        ),
        ActivityDeltaEvent(
            type=EventType.ACTIVITY_DELTA,
            message_id="act-1",
            activity_type="PROGRESS",
            patch=[{"op": "replace", "path": "/pct", "value": 100}],
        ),
    ):
        res = san.process_event(passthrough_evt)
        assert len(res) == 1 and res[0].type == passthrough_evt.type

    # 6. Reasoning started without end gets closed on flush_Before_terminal
    san.process_event(ReasoningStartEvent(type=EventType.REASONING_START, message_id="r2"))
    flushed = san.flush_Before_terminal()
    assert len(flushed) == 1 and isinstance(flushed[0], StepFinishedEvent)


@pytest.mark.asyncio
async def test_agui_input_validation_versioning_and_parent_run_id(app_client: tuple[Any, Any]) -> None:
    """Verify pre-run HTTP 422 state rejection, protocolVersion rules, and non-UUID parentRunId retention."""
    _app, client = app_client
    headers, _tid = await _bootstrap(client, "val-ver")
    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={"slug": "val-agent", "name": "Validation Agent"},
        )
    ).json()
    agent_id = agent["id"]

    # 1. Non-object state -> HTTP 422 before RUN_STARTED
    bad_state_payload = RunAgentInput(
        thread_id="thr-bad-state",
        run_id="run-bad-state",
        state=[["k", "v"]],  # type: ignore[arg-type]
        messages=[UserMessage(id="u1", role="user", content="hi")],
    ).model_dump(by_alias=True, exclude_none=True)
    resp_422 = await client.post(f"/v1/agents/{agent_id}/agui", headers=headers, json=bad_state_payload)
    assert resp_422.status_code == 422

    # 2. Unsupported major protocolVersion -> HTTP 400 before RUN_STARTED
    bad_ver_payload = RunAgentInput(
        thread_id="thr-bad-ver",
        run_id="run-bad-ver",
        protocol_version="2.0",
        state={},
        messages=[UserMessage(id="u1", role="user", content="hi")],
    ).model_dump(by_alias=True, exclude_none=True)
    resp_400 = await client.post(f"/v1/agents/{agent_id}/agui", headers=headers, json=bad_ver_payload)
    assert resp_400.status_code == 400

    # 3. Newer minor protocolVersion ("1.3") + non-UUID parentRunId -> succeeds with protocolVersion="1.0"
    ok_payload = RunAgentInput(
        thread_id="thr-minor-ver",
        run_id="run-minor-ver",
        parent_run_id="ext-parent-run-99",
        protocol_version="1.3",
        state={"mode": "draft"},
        messages=[UserMessage(id="u1", role="user", content="Hello version check")],
    ).model_dump(by_alias=True, exclude_none=True)
    resp_ok = await client.post(
        f"/v1/agents/{agent_id}/agui",
        headers={**headers, "Accept": "text/event-stream"},
        json=ok_payload,
    )
    assert resp_ok.status_code == 200
    frames = parse_sse_frames(resp_ok.text)
    events = _assert_agui_stream_invariants(frames)
    assert events[0].type == EventType.RUN_STARTED
    assert events[0].protocol_version == "1.0"
    assert events[0].parent_run_id == "ext-parent-run-99"


@pytest.mark.asyncio
async def test_agui_state_cleanliness_context_injection_and_reconnect_id_projection(
    app_client: tuple[Any, Any],
) -> None:
    """Verify RunAgentInput.context reaches LlmRequest, STATE_SNAPSHOT has no internal keys, and reconnect restores IDs."""
    _app, client = app_client
    headers, _tid = await _bootstrap(client, "ctx-state")

    seen_instructions: list[str] = []
    cb_name = f"capture_ctx_{uuid.uuid4().hex[:8]}"

    def _capture_before_model(callback_context: Any, llm_request: Any) -> None:
        del callback_context
        sys_inst = getattr(getattr(llm_request, "config", None), "system_instruction", None)
        if isinstance(sys_inst, str):
            seen_instructions.append(sys_inst)
        elif isinstance(sys_inst, list):
            seen_instructions.append(" ".join(str(x) for x in sys_inst))

    register_agent_callback("before_model_callback", cb_name, _capture_before_model)
    try:
        agent = (
            await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": "ctx-agent",
                    "name": "Context Agent",
                    "config": {
                        "callbacks": {"before_model_callback": [cb_name]},
                    },
                },
            )
        ).json()
        agent_id = agent["id"]

        # 1. Context injection & clean STATE_SNAPSHOT check
        inp = RunAgentInput(
            thread_id="ctx-thread-1",
            run_id="ctx-run-1",
            state={"workspace": "invoices", "plan": "pro"},
            context=[Context(description="Active Page", value="Invoice #2026-09")],
            messages=[UserMessage(id="u-ctx", role="user", content="Summarize context")],
        ).model_dump(by_alias=True, exclude_none=True)

        resp = await client.post(
            f"/v1/agents/{agent_id}/agui",
            headers={**headers, "Accept": "text/event-stream"},
            json=inp,
        )
        assert resp.status_code == 200
        frames = parse_sse_frames(resp.text)
        _assert_agui_stream_invariants(frames)

        assert any("Invoice #2026-09" in s for s in seen_instructions), (
            f"RunAgentInput.context was not injected into LLM request: {seen_instructions}"
        )

        snapshots = [
            f["data"]["snapshot"]
            for f in frames
            if f["data"]["type"] == EventType.STATE_SNAPSHOT.value
        ]
        assert snapshots, "Expected STATE_SNAPSHOT event"
        latest_snap = snapshots[-1]
        assert latest_snap.get("workspace") == "invoices"
        assert latest_snap.get("plan") == "pro"
        for forbidden in ("tenant_id", "conversation_id", "pending_tool_calls", "lro_tool_call_id_remap"):
            assert forbidden not in latest_snap
        assert not any(str(k).startswith(("_ag_ui_", "temp:")) for k in latest_snap)

        # 2. Disconnecting from `/agui` then reconnecting on `/v1/runs/{id}/events` projects client IDs + LF framing
        slow_inp = RunAgentInput(
            thread_id="ctx-thread-1",
            run_id="client-slow-run-77",
            parent_run_id="ctx-run-1",
            state={"workspace": "invoices"},
            messages=[
                UserMessage(id="u-ctx", role="user", content="Summarize context"),
                UserMessage(id="u-slow", role="user", content="Run [SLOW_STREAM]"),
            ],
        ).model_dump(by_alias=True, exclude_none=True)

        server_run_id = ""
        async with client.stream(
            "POST",
            f"/v1/agents/{agent_id}/agui",
            headers={**headers, "Accept": "text/event-stream"},
            json=slow_inp,
        ) as stream_resp:
            server_run_id = stream_resp.headers["X-Run-Id"]
            buf = ""
            seen = 0
            async for chunk in stream_resp.aiter_text():
                buf += chunk
                while "\n\n" in buf:
                    _, buf = buf.split("\n\n", 1)
                    seen += 1
                    if seen >= 1:
                        break
                if seen >= 1:
                    break

        for _ in range(40):
            r = (await client.get(f"/v1/runs/{server_run_id}", headers=headers)).json()
            if r["status"] == "completed":
                break
            await asyncio.sleep(0.05)

        reconn = await client.get(f"/v1/runs/{server_run_id}/events", headers=headers)
        assert reconn.status_code == 200
        assert "\r\n\r\n" not in reconn.text
        reconn_frames = parse_sse_frames(reconn.text)
        _assert_agui_stream_invariants(reconn_frames)
        assert reconn_frames[0]["data"]["threadId"] == "ctx-thread-1"
        assert reconn_frames[0]["data"]["runId"] == "client-slow-run-77"
        assert reconn_frames[0]["data"]["parentRunId"] == "ctx-run-1"
        assert reconn_frames[-1]["data"]["threadId"] == "ctx-thread-1"
        assert reconn_frames[-1]["data"]["runId"] == "client-slow-run-77"
    finally:
        CALLBACK_REGISTRY["before_model_callback"].pop(cb_name, None)


@pytest.mark.asyncio
async def test_agui_direct_resume_interrupt_gating_and_credential_resume(
    app_client: tuple[Any, Any],
) -> None:
    """Verify official `RunAgentInput.resume` closure & `adk_request_credential` directly via `/agui`."""
    _app, client = app_client
    headers, _tid = await _bootstrap(client, "direct-resume")

    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "resume-agui-agent",
                "name": "Resume AGUI Agent",
                "enabled_tools": [
                    "request_sensitive_action_approval",
                    "authenticated_service_echo",
                ],
            },
        )
    ).json()
    agent_id = agent["id"]

    # Part A: HITL Confirmation interrupt -> reject bypass -> resolve via official RunAgentInput.resume on /agui
    thread_hitl = "hitl-direct-thread"
    p_resp = await client.post(
        f"/v1/agents/{agent_id}/agui",
        headers={**headers, "Accept": "text/event-stream"},
        json=RunAgentInput(
            thread_id=thread_hitl,
            run_id="hitl-r1",
            state={},
            messages=[UserMessage(id="u1", role="user", content="Do [CALL_APPROVAL: purge_cache]")],
        ).model_dump(by_alias=True, exclude_none=True),
    )
    assert p_resp.status_code == 200
    paused_server_run_id = p_resp.headers["X-Run-Id"]
    p_frames = parse_sse_frames(p_resp.text)
    p_events = _assert_agui_stream_invariants(p_frames)
    fin_int = p_events[-1]
    assert fin_int.outcome is not None and fin_int.outcome.type == "interrupt"  # type: ignore[union-attr]
    int_id = fin_int.outcome.interrupts[0].id  # type: ignore[union-attr]

    # Wait briefly for paused commit
    for _ in range(20):
        st = (await client.get(f"/v1/runs/{paused_server_run_id}", headers=headers)).json()
        if st["status"] == "paused":
            break
        await asyncio.sleep(0.05)

    # Bypassing open interrupt with plain UserMessage (no resume) -> RUN_ERROR(INTERRUPT_RESUME_REQUIRED)
    bypass_resp = await client.post(
        f"/v1/agents/{agent_id}/agui",
        headers={**headers, "Accept": "text/event-stream"},
        json=RunAgentInput(
            thread_id=thread_hitl,
            run_id="hitl-bypass",
            state={},
            messages=[UserMessage(id="u2", role="user", content="ignore approval")],
        ).model_dump(by_alias=True, exclude_none=True),
    )
    bypass_frames = parse_sse_frames(bypass_resp.text)
    assert bypass_frames[-1]["data"]["type"] == EventType.RUN_ERROR.value
    assert bypass_frames[-1]["data"]["code"] == "INTERRUPT_RESUME_REQUIRED"

    # Resolve officially via RunAgentInput.resume directly on POST /v1/agents/{id}/agui
    res_resp = await client.post(
        f"/v1/agents/{agent_id}/agui",
        headers={**headers, "Accept": "text/event-stream"},
        json=RunAgentInput(
            thread_id=thread_hitl,
            run_id="hitl-r2",
            state={},
            messages=[UserMessage(id="u1", role="user", content="Do [CALL_APPROVAL: purge_cache]")],
            resume=[
                ResumeEntry(
                    interrupt_id=int_id,
                    status="resolved",
                    payload={"approved": True},
                )
            ],
        ).model_dump(by_alias=True, exclude_none=True),
    )
    res_frames = parse_sse_frames(res_resp.text)
    res_events = _assert_agui_stream_invariants(res_frames)
    assert res_events[-1].type == EventType.RUN_FINISHED
    assert getattr(res_events[-1], "outcome", None) is None
    assert res_events[0].parent_run_id == "hitl-r1"

    new_server_run_id = res_resp.headers["X-Run-Id"]
    paused_after = (await client.get(f"/v1/runs/{paused_server_run_id}", headers=headers)).json()
    assert paused_after["resumed_by_run_id"] == new_server_run_id

    # Part B: adk_request_credential direct resume on /agui WITHOUT forwardedProps.resume_reason
    cred_thread = "cred-direct-thread"
    c_resp = await client.post(
        f"/v1/agents/{agent_id}/agui",
        headers={**headers, "Accept": "text/event-stream"},
        json=RunAgentInput(
            thread_id=cred_thread,
            run_id="cred-r1",
            state={},
            messages=[UserMessage(id="uc1", role="user", content="Fetch [CALL_AUTH_TOOL: invoices]")],
        ).model_dump(by_alias=True, exclude_none=True),
    )
    c_paused_id = c_resp.headers["X-Run-Id"]
    c_frames = parse_sse_frames(c_resp.text)
    c_events = _assert_agui_stream_invariants(c_frames)
    c_int = c_events[-1].outcome.interrupts[0]  # type: ignore[union-attr]
    assert c_int.reason == "credential"

    c_res = await client.post(
        f"/v1/agents/{agent_id}/agui",
        headers={**headers, "Accept": "text/event-stream"},
        json=RunAgentInput(
            thread_id=cred_thread,
            run_id="cred-r2",
            state={},
            messages=[UserMessage(id="uc1", role="user", content="Fetch [CALL_AUTH_TOOL: invoices]")],
            resume=[
                ResumeEntry(
                    interrupt_id=c_int.id,
                    status="resolved",
                    payload={
                        "auth_type": "http",
                        "http": {
                            "scheme": "bearer",
                            "credentials": {"token": "tok-direct-agui-888"},
                        },
                    },
                )
            ],
        ).model_dump(by_alias=True, exclude_none=True),
    )
    c_res_frames = parse_sse_frames(c_res.text)
    c_res_events = _assert_agui_stream_invariants(c_res_frames)
    assert c_res_events[-1].type == EventType.RUN_FINISHED
    assert any(
        f["data"].get("type") == EventType.TOOL_CALL_RESULT.value
        and "bearer:tok-***" in str(f["data"].get("content", ""))
        for f in c_res_frames
    )
    c_paused_after = (await client.get(f"/v1/runs/{c_paused_id}", headers=headers)).json()
    assert c_paused_after["resumed_by_run_id"] == c_res.headers["X-Run-Id"]


@pytest.mark.asyncio
async def test_subagent_lifecycle_custom_widgets_state_delta_messages_snapshot_and_usage(
    app_client: tuple[Any, Any],
) -> None:
    """Verify SUBAGENT_*, subagentRunId, CUSTOM(adk_ui_widget), STATE_DELTA, MESSAGES_SNAPSHOT & TokenUsage."""
    _app, client = app_client
    headers, _tid = await _bootstrap(client, "subagent-full")

    plugin_key = f"agui_test_fx_{uuid.uuid4().hex[:8]}"

    class _FxPlugin(BasePlugin):
        def __init__(self) -> None:
            super().__init__(name=plugin_key)
            self._emitted_widget = False

        async def after_model_callback(self, *, callback_context: Any, llm_response: Any) -> Any:
            del callback_context
            if not getattr(llm_response, "partial", False):
                llm_response.usage_metadata = types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=100,
                    candidates_token_count=40,
                    thoughts_token_count=10,
                    cached_content_token_count=20,
                    total_token_count=150,
                )
            return None

        async def on_event_callback(self, *, invocation_context: Any, event: Any) -> Any:
            del invocation_context
            if not getattr(event, "partial", False) and getattr(event, "author", None) == "researcher":
                actions = getattr(event, "actions", None) or EventActions()
                actions.state_delta = dict(getattr(actions, "state_delta", None) or {})
                actions.state_delta["research_done"] = True
                if not self._emitted_widget:
                    self._emitted_widget = True
                    actions.render_ui_widgets = [
                        UiWidget(id="w-res-1", provider="mcp", payload={"html": "<b>Research Card</b>"})
                    ]
                event.actions = actions
            return None

    register_plugin_factory(plugin_key, lambda _cfg: _FxPlugin())
    try:
        agent = (
            await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": "multi-spec-agent",
                    "name": "Multi Spec Agent",
                    "template_type": "sequential_workflow",
                    "plugins": [plugin_key],
                    "config": {
                        "emit_messages_snapshot": True,
                        "sub_agents": [
                            {"name": "researcher", "instruction": "Research step."},
                            {"name": "writer", "instruction": "Writer step."},
                        ],
                    },
                },
            )
        ).json()
        agent_id = agent["id"]

        # 1. Verify updated accurate AgentCapabilities
        caps_resp = await client.get(f"/v1/agents/{agent_id}/agui/capabilities", headers=headers)
        assert caps_resp.status_code == 200
        caps = AgentCapabilities.model_validate(caps_resp.json())
        assert caps.transport is not None
        assert caps.transport.streaming is True
        assert caps.transport.websocket is False
        assert caps.transport.resumable is False
        assert caps.multi_agent is not None and caps.multi_agent.supported is True
        assert [s.name for s in (caps.multi_agent.subagents or [])] == ["researcher", "writer"]
        assert caps.multimodal is not None and caps.multimodal.input is not None
        assert caps.multimodal.input.image is True
        assert caps.multimodal.input.file is True

        # 2. Execute sequential subagents & validate all emitted events
        resp = await client.post(
            f"/v1/agents/{agent_id}/agui",
            headers={**headers, "Accept": "text/event-stream"},
            json=RunAgentInput(
                thread_id="subagent-thr-1",
                run_id="subagent-run-1",
                state={"topic": "agui"},
                messages=[UserMessage(id="us1", role="user", content="Analyze AG-UI 1.0")],
            ).model_dump(by_alias=True, exclude_none=True),
        )
        assert resp.status_code == 200
        frames = parse_sse_frames(resp.text)
        events = _assert_agui_stream_invariants(frames)
        types_list = [e.type for e in events]

        # Subagent lifecycle events
        sub_starts = [e for e in events if e.type == EventType.SUBAGENT_STARTED]
        sub_finishes = [e for e in events if e.type == EventType.SUBAGENT_FINISHED]
        assert [s.name for s in sub_starts] == ["researcher", "writer"]  # type: ignore[attr-defined]
        assert len(sub_finishes) == 2

        # Attributed text messages inside subagents
        attributed_msgs = [
            e
            for e in events
            if e.type == EventType.TEXT_MESSAGE_START and getattr(e, "subagent_run_id", None) is not None
        ]
        assert len(attributed_msgs) >= 2

        # CUSTOM(adk_ui_widget) emitted on main ADKAgent path!
        custom_widgets = [
            e
            for e in events
            if isinstance(e, CustomEvent) and e.name == "adk_ui_widget"
        ]
        assert len(custom_widgets) == 1
        assert custom_widgets[0].value["id"] == "w-res-1"

        # STATE_DELTA, STATE_SNAPSHOT, and MESSAGES_SNAPSHOT all present!
        assert EventType.STATE_DELTA in types_list
        assert EventType.STATE_SNAPSHOT in types_list
        assert EventType.MESSAGES_SNAPSHOT in types_list

        # TokenUsage populated on RUN_FINISHED per AG-UI 1.0 accounting!
        fin_evt = events[-1]
        assert fin_evt.type == EventType.RUN_FINISHED
        assert fin_evt.usage and len(fin_evt.usage) == 1  # type: ignore[attr-defined]
        tu = fin_evt.usage[0]  # type: ignore[attr-defined]
        assert tu.input_tokens == 200  # 2 subagent calls * 100
        assert tu.output_tokens == 100  # 2 * (40 + 10 reasoning)
        assert tu.total_tokens == 300
        assert tu.reasoning_tokens == 20
        assert tu.cached_input_tokens == 40
    finally:
        PLUGIN_FACTORY_REGISTRY.pop(plugin_key, None)


def test_sanitizer_configurable_reasoning_and_encrypted_gating() -> None:
    """Verify REASONING_* events pass through when enabled while REASONING_ENCRYPTED_VALUE stays gated."""
    # 1. supported=True, encrypted omitted/False -> readable REASONING_* pass through, encrypted dropped, state filtered
    san_visible = AGUIEventSanitizer.from_agent_config(
        {"capabilities": {"reasoning": {"supported": True, "streaming": True}}}
    )
    seq_in = [
        ReasoningStartEvent(type=EventType.REASONING_START, message_id="r-vis-1"),
        ReasoningMessageStartEvent(type=EventType.REASONING_MESSAGE_START, message_id="r-vis-1", role="reasoning"),
        ReasoningMessageContentEvent(type=EventType.REASONING_MESSAGE_CONTENT, message_id="r-vis-1", delta="step 1"),
        ReasoningEncryptedValueEvent(
            type=EventType.REASONING_ENCRYPTED_VALUE,
            subtype="message",
            entity_id="r-vis-1",
            encrypted_value="opaque-sig",
        ),
        ReasoningMessageEndEvent(type=EventType.REASONING_MESSAGE_END, message_id="r-vis-1"),
        ReasoningEndEvent(type=EventType.REASONING_END, message_id="r-vis-1"),
        StateSnapshotEvent(
            type=EventType.STATE_SNAPSHOT,
            snapshot={"tenant_id": "t-secret", "visible_key": "ok"},
        ),
    ]
    out_visible = [e for raw in seq_in for e in san_visible.process_event(raw)]
    assert [e.type for e in out_visible] == [
        EventType.REASONING_START,
        EventType.REASONING_MESSAGE_START,
        EventType.REASONING_MESSAGE_CONTENT,
        EventType.REASONING_MESSAGE_END,
        EventType.REASONING_END,
        EventType.STATE_SNAPSHOT,
    ]
    assert out_visible[-1].snapshot == {"visible_key": "ok"}  # type: ignore[union-attr]

    # 2. supported=True, encrypted=True -> REASONING_ENCRYPTED_VALUE also passes through
    san_encrypted = AGUIEventSanitizer.from_agent_config(
        {"capabilities": {"reasoning": {"supported": True, "encrypted": True}}}
    )
    enc_evt = ReasoningEncryptedValueEvent(
        type=EventType.REASONING_ENCRYPTED_VALUE,
        subtype="tool-call",
        entity_id="tc-1",
        encrypted_value="opaque-tool-sig",
    )
    assert san_encrypted.process_event(enc_evt) == [enc_evt]

    # 3. SubagentEventTracker keeps subagent_run_id consistent across REASONING_START .. REASONING_END
    from google.adk.agents import LlmAgent
    from saas_agent.agent_runtime.plugins import SubagentEventTracker

    tracker = SubagentEventTracker(root_agent_name="root")
    sub_agent = LlmAgent(name="analyst", model="gemini-2.5-flash")
    started = tracker.start_subagent(agent=sub_agent, branch="root.analyst")
    assert started is not None
    sub_id = started.subagent_run_id

    r_start = tracker.attribute_event(
        ReasoningStartEvent(type=EventType.REASONING_START, message_id="r-sub-1"),
        active_subagent_id=sub_id,
    )
    r_msg_start = tracker.attribute_event(
        ReasoningMessageStartEvent(type=EventType.REASONING_MESSAGE_START, message_id="r-sub-1", role="reasoning"),
        active_subagent_id=sub_id,
    )
    r_msg_end = tracker.attribute_event(
        ReasoningMessageEndEvent(type=EventType.REASONING_MESSAGE_END, message_id="r-sub-1"),
        active_subagent_id=sub_id,
    )
    # Even if active_subagent_id drops to None before REASONING_END drains, ownership stays bound
    r_end = tracker.attribute_event(
        ReasoningEndEvent(type=EventType.REASONING_END, message_id="r-sub-1"),
        active_subagent_id=None,
    )
    assert r_start.subagent_run_id == sub_id
    assert r_msg_start.subagent_run_id == sub_id
    assert r_msg_end.subagent_run_id == sub_id
    assert r_end.subagent_run_id == sub_id


@pytest.mark.asyncio
async def test_agui_agent_exposes_reasoning_events_when_capability_enabled(
    app_client: tuple[Any, Any],
) -> None:
    """Verify `/agui` streams official REASONING_* events when `capabilities.reasoning.supported=True`."""
    _app, client = app_client
    headers, _tid = await _bootstrap(client, "reasoning-open")

    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "open-thinker",
                "name": "Open Thinker Agent",
                "config": {
                    "capabilities": {
                        "reasoning": {"supported": True, "streaming": True, "encrypted": False}
                    }
                },
            },
        )
    ).json()
    agent_id = agent["id"]

    caps_resp = await client.get(f"/v1/agents/{agent_id}/agui/capabilities", headers=headers)
    assert caps_resp.status_code == 200
    caps = AgentCapabilities.model_validate(caps_resp.json())
    assert caps.reasoning is not None
    assert caps.reasoning.supported is True
    assert caps.reasoning.streaming is True
    assert caps.reasoning.encrypted is False

    sse_resp = await client.post(
        f"/v1/agents/{agent_id}/agui",
        headers={**headers, "Accept": "text/event-stream"},
        json=RunAgentInput(
            thread_id="reason-thr-1",
            run_id="reason-run-1",
            messages=[UserMessage(id="ur-1", role="user", content="Explain gravity briefly")],
        ).model_dump(by_alias=True, exclude_none=True),
    )
    assert sse_resp.status_code == 200
    frames = parse_sse_frames(sse_resp.text)
    events = _assert_agui_stream_invariants(frames)
    types_list = [e.type for e in events]

    assert EventType.REASONING_START in types_list
    assert EventType.REASONING_MESSAGE_START in types_list
    assert EventType.REASONING_MESSAGE_CONTENT in types_list
    assert EventType.REASONING_MESSAGE_END in types_list
    assert EventType.REASONING_END in types_list
    assert EventType.REASONING_ENCRYPTED_VALUE not in types_list

    reasoning_text = "".join(
        e.delta for e in events if isinstance(e, ReasoningMessageContentEvent)
    )
    assert "Internal chain-of-thought reasoning" in reasoning_text

    thinking_steps = [
        e
        for e in events
        if isinstance(e, (StepStartedEvent, StepFinishedEvent)) and e.step_name == "thinking"
    ]
    assert thinking_steps == []
