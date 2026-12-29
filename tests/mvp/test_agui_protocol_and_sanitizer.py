"""Tests for Requirement #6 & #8:
- Strict compliance with official AG-UI event schemas (`ag_ui.core`)
- Hiding internal model reasoning/thoughts (`REASONING_*` / `THINKING_*`) while surfacing
  `StepStartedEvent(stepName="thinking")` and `StepFinishedEvent(stepName="thinking")`
- Basic built-in tool calling (`calculate_math`)
"""

from __future__ import annotations

from ag_ui.core import EventType
import pytest

from tests.conftest import parse_sse_frames


@pytest.mark.asyncio
async def test_agui_sse_stream_hides_internal_thoughts_and_validates_schema(
    app_client,
) -> None:
    """Verify internal model thoughts are never exposed raw and convert to official STEP_STARTED/STEP_FINISHED."""
    _app, client = app_client

    t = (
        await client.post("/v1/apps", json={"slug": "agui-tenant", "name": "AGUI"})
    ).json()
    headers = {"Authorization": f"Bearer {t['access_token']}"}
    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={"slug": "thinker", "name": "Thinker Agent"},
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"]},
        )
    ).json()

    sse_resp = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers={**headers, "Accept": "text/event-stream"},
        json={"message": "Explain quantum computing briefly"},
    )
    assert sse_resp.status_code == 200
    frames = parse_sse_frames(sse_resp.text)
    assert len(frames) >= 5

    # Verify monotonic sequence IDs 1..N
    seqs = [f["id"] for f in frames]
    assert seqs == list(range(1, len(frames) + 1))

    event_types = [f["data"]["type"] for f in frames]
    assert event_types[0] == EventType.RUN_STARTED.value
    assert event_types[-1] == EventType.RUN_FINISHED.value

    # CRITICAL Requirement #6 check:
    # No REASONING_* or THINKING_* event may ever reach the client!
    forbidden_types = {
        EventType.REASONING_START.value,
        EventType.REASONING_MESSAGE_START.value,
        EventType.REASONING_MESSAGE_CONTENT.value,
        EventType.REASONING_MESSAGE_END.value,
        EventType.REASONING_END.value,
        EventType.REASONING_ENCRYPTED_VALUE.value,
        "THINKING_START",
        "THINKING_END",
        "THINKING_TEXT_MESSAGE_START",
        "THINKING_TEXT_MESSAGE_CONTENT",
        "THINKING_TEXT_MESSAGE_END",
    }
    assert forbidden_types.isdisjoint(set(event_types))

    # Instead, internal reasoning is surfaced as STEP_STARTED(stepName="thinking") -> STEP_FINISHED(stepName="thinking")
    assert EventType.STEP_STARTED.value in event_types
    assert EventType.STEP_FINISHED.value in event_types
    step_started = next(
        f["data"] for f in frames if f["data"]["type"] == EventType.STEP_STARTED.value
    )
    assert step_started["stepName"] == "thinking"

    # And raw chain-of-thought text ("Internal chain-of-thought reasoning") is completely absent
    full_payload_str = sse_resp.text
    assert "Internal chain-of-thought reasoning" not in full_payload_str

    # While actual user-facing response text IS streamed via TEXT_MESSAGE_CONTENT
    content_deltas = [
        f["data"]["delta"]
        for f in frames
        if f["data"]["type"] == EventType.TEXT_MESSAGE_CONTENT.value
    ]
    assert "Processed: Explain quantum computing briefly" in "".join(content_deltas)


@pytest.mark.asyncio
async def test_basic_tool_calling_over_agui_sse(app_client) -> None:
    """Verify ADK tool execution emits standard TOOL_CALL_START, TOOL_CALL_ARGS, TOOL_CALL_END, TOOL_CALL_RESULT."""
    _app, client = app_client

    t = (
        await client.post("/v1/apps", json={"slug": "tool-tenant", "name": "Tools"})
    ).json()
    headers = {"Authorization": f"Bearer {t['access_token']}"}
    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "math-agent",
                "name": "Math Agent",
                "enabled_tools": ["calculate_math", "get_current_time"],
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

    sse_resp = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json={"message": "Please compute [CALL_MATH: (15 + 5) * 4]"},
    )
    assert sse_resp.status_code == 200
    frames = parse_sse_frames(sse_resp.text)
    event_types = [f["data"]["type"] for f in frames]

    assert EventType.TOOL_CALL_START.value in event_types
    assert EventType.TOOL_CALL_ARGS.value in event_types
    assert EventType.TOOL_CALL_END.value in event_types
    assert EventType.TOOL_CALL_RESULT.value in event_types
    assert event_types[-1] == EventType.RUN_FINISHED.value

    tool_result_frame = next(
        f["data"] for f in frames if f["data"]["type"] == EventType.TOOL_CALL_RESULT.value
    )
    assert "80" in tool_result_frame["content"]
