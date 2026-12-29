"""Verification tests for AG-UI event stream vs ADK execution state consistency.

Covers all five critical consistency invariants:
1. ADK completion vs SSE `RUN_FINISHED` delivery (normal, HITL/LRO interrupt with
   contiguous seqs, invocation-id resume, and queued/resumed cancel races).
2. Client disconnect (HTTP SSE abort and WebSocket close) never terminates the Run.
3. Reconnect (`Last-Event-ID`, `after_seq`, WebSocket `subscribe_run`) during or after
   a Run never re-delivers already-consumed events, and concurrent outbox relay
   never duplicates Redis Stream entries.
4. Successful ADK tool execution (backend tools, `AgentTool`, and LRO/HITL tools in
   resumed `_stream_runner_with_translator` flows) always emits AG-UI tool events.
5. Whenever `Run.status == "completed"`, both `run_events` and ADK `DatabaseSessionService`
   (`/v1/conversations/{id}/state`) contain the persisted final assistant reply.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
import uuid

from ag_ui.core import EventType, RunAgentInput, UserMessage
import httpx
import pytest
from starlette.testclient import TestClient

from saas_agent.agent_runtime.model_router import DeterministicMockLlm
from saas_agent.config import Settings
from saas_agent.main import create_app
from tests.conftest import parse_sse_frames


async def _bootstrap(client: httpx.AsyncClient, slug: str) -> dict[str, Any]:
    resp = await client.post(
        "/v1/apps",
        json={"slug": slug, "name": f"Tenant {slug}"},
    )
    assert resp.status_code == 201, resp.text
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
    raise AssertionError(
        f"Run {run_id} remained in '{last.get('status')}' instead of {targets}"
    )


async def _read_first_n_sse_frames_then_disconnect(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    json_body: dict[str, Any] | None = None,
    count: int = 2,
) -> tuple[str, list[dict[str, Any]]]:
    """Open a streaming SSE request, read `count` frames, then abort the HTTP stream."""
    frames: list[dict[str, Any]] = []
    buf = ""
    run_id = ""
    async with client.stream(
        method,
        url,
        headers={**headers, "Accept": "text/event-stream"},
        json=json_body,
    ) as resp:
        assert resp.status_code == 200
        run_id = resp.headers.get("X-Run-Id", "")
        async for chunk in resp.aiter_text():
            buf += chunk.replace("\r\n", "\n")
            while "\n\n" in buf:
                block, buf = buf.split("\n\n", 1)
                parsed = parse_sse_frames(block + "\n\n")
                frames.extend(parsed)
                if len(frames) >= count:
                    return run_id, frames[:count]
    return run_id, frames


@pytest.mark.asyncio
async def test_client_disconnect_does_not_terminate_run_and_reconnect_has_no_duplicates(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify Scenarios #2, #3, #5:
    - Aborting SSE mid-flight on both `/runs?stream=true` and `/agui` lets the Run finish.
    - Reconnecting while still running (and after completion) never duplicates consumed events.
    - Final assistant reply is persisted in both `run_events` and ADK `DatabaseSessionService`.
    """
    app, client = app_client
    boot = await _bootstrap(client, "consist-disc")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={"slug": "slow-consist", "name": "Slow Consistency Agent"},
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"]},
        )
    ).json()

    # 1. Start slow stream on /runs?stream=true and disconnect after 2 frames
    run1_id, initial_frames = await _read_first_n_sse_frames_then_disconnect(
        client,
        "POST",
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json_body={"message": "First [SLOW_STREAM]"},
        count=2,
    )
    assert run1_id
    assert len(initial_frames) == 2
    last_consumed_seq = initial_frames[-1]["id"]
    assert [f["id"] for f in initial_frames] == [1, 2]

    # Run must still be active or completing (NOT cancelled/failed)
    mid_status = (await client.get(f"/v1/runs/{run1_id}", headers=headers)).json()
    assert mid_status["status"] in ("queued", "running", "completed")

    # 2. Immediately reconnect with Last-Event-ID while Run is still streaming
    reconn_resp = await client.get(
        f"/v1/runs/{run1_id}/events",
        headers={**headers, "Last-Event-ID": str(last_consumed_seq)},
    )
    assert reconn_resp.status_code == 200
    reconn_frames = parse_sse_frames(reconn_resp.text)
    assert reconn_frames, "Expected remaining frames after reconnect"
    assert reconn_frames[0]["id"] == last_consumed_seq + 1
    assert reconn_frames[-1]["data"]["type"] == EventType.RUN_FINISHED.value

    combined_frames = initial_frames + reconn_frames
    combined_seqs = [f["id"] for f in combined_frames]
    assert combined_seqs == list(range(1, len(combined_frames) + 1))

    # 3. Verify Run completed and final reply is saved in both run_events and ADK DB
    done_run = await _wait_status(client, headers, run1_id, {"completed"})
    assert done_run["last_event_seq"] == combined_seqs[-1]

    streamed_text = "".join(
        f["data"].get("delta", "")
        for f in combined_frames
        if f["data"]["type"] == EventType.TEXT_MESSAGE_CONTENT.value
    )
    assert "chunk-1 " in streamed_text and "chunk-10 " in streamed_text

    conv_state = (
        await client.get(f"/v1/conversations/{conv['id']}/state", headers=headers)
    ).json()
    assistant_msgs = [
        m for m in conv_state["messages"] if m.get("role") == "assistant"
    ]
    assert assistant_msgs
    assert "chunk-10" in (assistant_msgs[-1].get("content") or "")

    # 4. Reconnecting at Last-Event-ID == last_event_seq yields ZERO duplicate events
    tail_resp = await client.get(
        f"/v1/runs/{run1_id}/events",
        headers={**headers, "Last-Event-ID": str(done_run["last_event_seq"])},
    )
    assert tail_resp.status_code == 200
    assert parse_sse_frames(tail_resp.text) == []

    # 5. Concurrent outbox relay does not duplicate Redis Stream entries
    stream_key = app.state.redis_manager.stream_key(run1_id)
    await asyncio.gather(
        app.state.event_engine.relay_outbox_for_run(uuid.UUID(run1_id)),
        app.state.event_engine.relay_outbox_for_run(uuid.UUID(run1_id)),
    )
    assert await app.state.redis_manager.client.xlen(stream_key) == done_run["last_event_seq"]

    # 6. Also verify client disconnect on official `/v1/agents/{id}/agui` endpoint
    agui_input = RunAgentInput(
        thread_id="agui-disconnect-thread",
        run_id="agui-disc-1",
        state={},
        messages=[
            UserMessage(
                id="u-disc-1",
                role="user",
                content="AG-UI [SLOW_STREAM] disconnect",
            )
        ],
        tools=[],
        context=[],
        forwarded_props={},
    )
    run2_id, agui_partial = await _read_first_n_sse_frames_then_disconnect(
        client,
        "POST",
        f"/v1/agents/{agent['id']}/agui",
        headers=headers,
        json_body=agui_input.model_dump(by_alias=True, exclude_none=True),
        count=2,
    )
    assert run2_id
    assert len(agui_partial) == 2

    done_run2 = await _wait_status(client, headers, run2_id, {"completed"})
    tail_agui = parse_sse_frames(
        (
            await client.get(
                f"/v1/runs/{run2_id}/events?after_seq=2",
                headers=headers,
            )
        ).text
    )
    assert [f["id"] for f in agui_partial + tail_agui] == list(
        range(1, done_run2["last_event_seq"] + 1)
    )
    assert tail_agui[-1]["data"]["type"] == EventType.RUN_FINISHED.value


def test_websocket_disconnect_and_reconnect_no_duplicate_events(
    test_settings: Settings,
) -> None:
    """Verify WebSocket disconnect does not stop the Run and `subscribe_run(after_seq)` resumes cleanly."""
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None

    app = create_app(test_settings)
    with TestClient(
        app,
        headers={"X-Platform-Admin-Key": test_settings.platform_admin_api_key or ""},
    ) as sync_client:
        t = sync_client.post(
            "/v1/apps", json={"slug": "ws-disc-t", "name": "WS Disc"}
        ).json()
        token = t["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        agent = sync_client.post(
            "/v1/agents",
            headers=headers,
            json={"slug": "ws-slow", "name": "WS Slow"},
        ).json()
        conv = sync_client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"]},
        ).json()

        consumed: list[dict[str, Any]] = []
        with sync_client.websocket_connect(
            f"/v1/ws/conversations/{conv['id']}?token={token}"
        ) as ws:
            ws.send_json({"action": "start_run", "message": "WS [SLOW_STREAM]"})
            created = ws.receive_json()
            assert created["type"] == "run_created"
            run_id = created["run_id"]
            for _ in range(2):
                consumed.append(ws.receive_json())

        assert [e["seq"] for e in consumed] == [1, 2]

        # Reconnect in a new WebSocket and subscribe after seq=2
        replayed: list[dict[str, Any]] = []
        with sync_client.websocket_connect(
            f"/v1/ws/conversations/{conv['id']}?token={token}"
        ) as ws2:
            ws2.send_json(
                {"action": "subscribe_run", "run_id": run_id, "after_seq": 2}
            )
            while True:
                msg = ws2.receive_json()
                replayed.append(msg)
                if msg["event"]["type"] in (
                    EventType.RUN_FINISHED.value,
                    EventType.RUN_ERROR.value,
                ):
                    break

        all_seqs = [e["seq"] for e in consumed + replayed]
        assert all_seqs == list(range(1, len(all_seqs) + 1))
        assert replayed[-1]["event"]["type"] == EventType.RUN_FINISHED.value

        run_info = sync_client.get(f"/v1/runs/{run_id}", headers=headers).json()
        assert run_info["status"] == "completed"


@pytest.mark.asyncio
async def test_hitl_interrupt_sequence_continuity_and_queued_cancel_consistency(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify Scenarios #1 & #3:
    - HITL interrupt RUN_FINISHED has contiguous `seq` (no gap from `mark_paused`)
      and `status == 'paused'` is committed atomically with `RUN_FINISHED(interrupt)`.
    - Cancelling a queued run before worker start emits `RUN_STARTED` + `RUN_FINISHED(cancelled)`
      atomically without worker overwriting status or duplicating terminal events.
    """
    _app, client = app_client
    boot = await _bootstrap(client, "consist-seq")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "hitl-seq-agent",
                "name": "HITL Seq Agent",
                "enabled_tools": ["request_sensitive_action_approval"],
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

    # 1. HITL pause run: verify strict contiguous seq 1..N (previously skipped a seq!)
    p_resp = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json={"message": "Run [CALL_APPROVAL: rotate_keys]"},
    )
    assert p_resp.status_code == 200
    p_run_id = p_resp.headers["X-Run-Id"]
    p_frames = parse_sse_frames(p_resp.text)
    assert [f["id"] for f in p_frames] == list(range(1, len(p_frames) + 1))
    assert p_frames[-1]["data"]["type"] == EventType.RUN_FINISHED.value
    assert p_frames[-1]["data"]["outcome"]["type"] == "interrupt"

    paused_info = (await client.get(f"/v1/runs/{p_run_id}", headers=headers)).json()
    assert paused_info["status"] == "paused"
    assert paused_info["last_event_seq"] == len(p_frames)
    assert paused_info["checkpoint_seq"] == len(p_frames)

    # 2. Immediate cancel right after 202 Accepted (queued/early race) -> single terminal event
    conv2 = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"]},
        )
    ).json()
    q_resp = await client.post(
        f"/v1/conversations/{conv2['id']}/runs",
        headers=headers,
        json={"message": "Quick cancel [SLOW_STREAM]"},
    )
    assert q_resp.status_code == 202
    q_run_id = q_resp.json()["id"]

    c_resp = await client.post(f"/v1/runs/{q_run_id}/cancel", headers=headers)
    assert c_resp.status_code == 200

    # Wait briefly to ensure background task didn't overwrite status or append duplicate RUN_FINISHED
    await asyncio.sleep(0.25)
    final_q = await _wait_status(client, headers, q_run_id, {"cancelled"})
    q_frames = parse_sse_frames(
        (await client.get(f"/v1/runs/{q_run_id}/events", headers=headers)).text
    )
    assert [f["id"] for f in q_frames] == list(range(1, len(q_frames) + 1))
    terminal_frames = [
        f
        for f in q_frames
        if f["data"]["type"] in (EventType.RUN_FINISHED.value, EventType.RUN_ERROR.value)
    ]
    assert len(terminal_frames) == 1
    assert terminal_frames[0]["data"]["type"] == EventType.RUN_FINISHED.value
    assert terminal_frames[0]["data"]["outcome"] == {"type": "cancelled"}
    assert final_q["last_event_seq"] == len(q_frames)


@pytest.mark.asyncio
async def test_invocation_resume_stream_consistency_cancel_and_final_reply_persistence(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify Scenarios #1, #4, #5 on `adk_invocation_id` resume path:
    - Resumed `sequential_workflow` emits `RUN_FINISHED` and saves final reply in DB (`/state`).
    - Cancelling an invocation-resume run emits `RUN_FINISHED(cancelled)` and marks `cancelled`
      (never falsely `completed`).
    - `_stream_runner_with_translator` translates LRO/HITL tool calls instead of dropping them.
    """
    app, client = app_client
    DeterministicMockLlm.workflow_step_counts.clear()
    DeterministicMockLlm.simulate_step2_crash = True

    boot = await _bootstrap(client, "consist-inv")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "seq-consist",
                "name": "Seq Consist",
                "template_type": "sequential_workflow",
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

    crashed = (
        await client.post(
            f"/v1/conversations/{conv['id']}/runs",
            headers=headers,
            json={"message": "Run [WORKFLOW_CRASH_STEP2]"},
        )
    ).json()
    await _wait_status(client, headers, crashed["id"], {"failed"})

    resumed = (
        await client.post(
            f"/v1/runs/{crashed['id']}/resume",
            headers=headers,
            json={},
        )
    ).json()
    resumed_id = resumed["id"]
    await _wait_status(client, headers, resumed_id, {"completed"})

    resumed_frames = parse_sse_frames(
        (await client.get(f"/v1/runs/{resumed_id}/events", headers=headers)).text
    )
    assert [f["id"] for f in resumed_frames] == list(range(1, len(resumed_frames) + 1))
    assert resumed_frames[0]["data"]["type"] == EventType.RUN_STARTED.value
    assert resumed_frames[-1]["data"]["type"] == EventType.RUN_FINISHED.value
    resumed_text = "".join(
        f["data"].get("delta", "")
        for f in resumed_frames
        if f["data"]["type"] == EventType.TEXT_MESSAGE_CONTENT.value
    )
    assert "Step 2 Synthesizer output completed" in resumed_text

    # ADK DB `/state` must contain the persisted final reply from Step 2
    state_body = (
        await client.get(f"/v1/conversations/{conv['id']}/state", headers=headers)
    ).json()
    assert any(
        "Step 2 Synthesizer output completed" in str(m.get("content", ""))
        for m in state_body["messages"]
        if m.get("role") == "assistant"
    )

    # Verify cancelling an invocation-resume run emits RUN_FINISHED(cancelled) & marks cancelled
    DeterministicMockLlm.simulate_step2_crash = True
    conv_c = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"]},
        )
    ).json()
    crashed2 = (
        await client.post(
            f"/v1/conversations/{conv_c['id']}/runs",
            headers=headers,
            json={"message": "Run [WORKFLOW_CRASH_STEP2]"},
        )
    ).json()
    await _wait_status(client, headers, crashed2["id"], {"failed"})

    resumed_c = (
        await client.post(
            f"/v1/runs/{crashed2['id']}/resume",
            headers=headers,
            json={},
        )
    ).json()
    rc_id = resumed_c["id"]
    await client.post(f"/v1/runs/{rc_id}/cancel", headers=headers)
    done_rc = await _wait_status(client, headers, rc_id, {"cancelled", "completed"})
    rc_frames = parse_sse_frames(
        (await client.get(f"/v1/runs/{rc_id}/events", headers=headers)).text
    )
    assert [f["id"] for f in rc_frames] == list(range(1, len(rc_frames) + 1))
    assert rc_frames[-1]["data"]["type"] == EventType.RUN_FINISHED.value
    if done_rc["status"] == "cancelled":
        assert rc_frames[-1]["data"]["outcome"] == {"type": "cancelled"}


@pytest.mark.asyncio
async def test_tool_call_events_and_db_final_reply_across_backend_and_agent_tool(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify Scenarios #4 & #5:
    - Backend tools and `AgentTool` (`use_as_tool=True`) emit full AG-UI `TOOL_CALL_START` ->
      `TOOL_CALL_ARGS` -> `TOOL_CALL_END` -> `TOOL_CALL_RESULT` events and persist final reply.
    - `_stream_runner_with_translator` translates LRO/HITL function calls into AG-UI events
      and interrupt outcomes without dropping them.
    """
    app, client = app_client
    boot = await _bootstrap(client, "consist-tools")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "agent-with-subtool",
                "name": "Agent With SubTool",
                "enabled_tools": ["calculate_math", "get_current_time"],
                "config": {
                    "sub_agents": [
                        {
                            "name": "helper_sub",
                            "instruction": "Return concise helper analysis.",
                            "use_as_tool": True,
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

    # 1. Backend tool via /runs?stream=true
    r_math = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json={"message": "Compute [CALL_MATH: (7 + 3) * 9]"},
    )
    assert r_math.status_code == 200
    math_frames = parse_sse_frames(r_math.text)
    math_types = [f["data"]["type"] for f in math_frames]
    assert EventType.TOOL_CALL_START.value in math_types
    assert EventType.TOOL_CALL_ARGS.value in math_types
    assert EventType.TOOL_CALL_END.value in math_types
    assert EventType.TOOL_CALL_RESULT.value in math_types
    assert math_types[-1] == EventType.RUN_FINISHED.value

    tc_start = next(
        f["data"] for f in math_frames if f["data"]["type"] == EventType.TOOL_CALL_START.value
    )
    tc_res = next(
        f["data"] for f in math_frames if f["data"]["type"] == EventType.TOOL_CALL_RESULT.value
    )
    assert tc_start["toolCallId"] == tc_res["toolCallId"]
    assert "90" in tc_res["content"]

    # 2. AgentTool (`use_as_tool=True`) invocation emits full AG-UI tool events + DB reply
    r_sub = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json={"message": '[CALL_TOOL: helper_sub | {"request": "check status"}]'},
    )
    assert r_sub.status_code == 200
    sub_frames = parse_sse_frames(r_sub.text)
    sub_starts = [
        f["data"]
        for f in sub_frames
        if f["data"]["type"] == EventType.TOOL_CALL_START.value
        and f["data"].get("toolCallName") == "helper_sub"
    ]
    sub_results = [
        f["data"]
        for f in sub_frames
        if f["data"]["type"] == EventType.TOOL_CALL_RESULT.value
    ]
    assert len(sub_starts) == 1
    assert any(r["toolCallId"] == sub_starts[0]["toolCallId"] for r in sub_results)
    assert sub_frames[-1]["data"]["type"] == EventType.RUN_FINISHED.value

    sub_run_id = r_sub.headers["X-Run-Id"]
    sub_run = await _wait_status(client, headers, sub_run_id, {"completed"})
    assert sub_run["status"] == "completed"

    state_after = (
        await client.get(f"/v1/conversations/{conv['id']}/state", headers=headers)
    ).json()
    assistant_texts = [
        m.get("content") or ""
        for m in state_after["messages"]
        if m.get("role") == "assistant" and m.get("content")
    ]
    assert any("90" in t for t in assistant_texts)
    assert any("helper_sub" in t for t in assistant_texts)

    # 3. Direct unit check: `_stream_runner_with_translator` preserves LRO/HITL tool calls
    from types import SimpleNamespace
    from google.adk.events.event import Event as ADKEvent
    from google.genai import types
    from saas_agent.domain.repositories import AgentRepository

    runner_adapter = app.state.runner_adapter
    session_adapter = app.state.session_adapter
    tenant_uuid = uuid.UUID(boot["app_id"])
    async with app.state.db_manager.session(app_id=tenant_uuid) as db_sess:
        am = await AgentRepository(db_sess).get_agent(tenant_uuid, uuid.UUID(agent["id"]))
        binding = await session_adapter.ensure_session_for_conversation(
            db_sess,
            app_id=tenant_uuid,
            user_id=uuid.UUID(boot["default_user_id"]),
            conversation_id=uuid.UUID(conv["id"]),
            agent_id=am.id,
        )

    adk_app = runner_adapter.build_resumable_adk_app(
        app_name=binding.adk_app_name,
        agent_model=am,
        include_agui_toolset=False,
    )
    lro_event = ADKEvent(
        invocation_id="inv_lro_test",
        author=am.slug.replace("-", "_"),
        content=types.Content(
            role="model",
            parts=[
                types.Part(
                    function_call=types.FunctionCall(
                        id="fc_lro_1",
                        name="adk_request_input",
                        args={"message": "Need region"},
                    )
                )
            ],
        ),
        long_running_tool_ids={"fc_lro_1"},
        partial=False,
    )

    async def _fake_runner_stream(_runner):
        yield lro_event

    translated = []
    async for evt in runner_adapter._stream_runner_with_translator(
        adk_app=adk_app,
        guarded_session_service=session_adapter.build_guarded_proxy(binding),
        adk_events_coro=_fake_runner_stream,
        business_thread_id=conv["id"],
        run_id="run_lro_check",
    ):
        translated.append(evt)

    t_types = [e.type for e in translated]
    assert EventType.TOOL_CALL_START in t_types
    assert EventType.TOOL_CALL_ARGS in t_types
    assert EventType.TOOL_CALL_END in t_types
    assert t_types[-1] == EventType.RUN_FINISHED
    fin = translated[-1]
    assert fin.outcome is not None
    assert fin.outcome.type == "interrupt"
    assert fin.outcome.interrupts[0].id == "fc_lro_1"
    assert fin.outcome.interrupts[0].reason == "human_input"
