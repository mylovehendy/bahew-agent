"""Unit tests for Python SDK AG-UI 1.0 parser, JSON Patch, reducer, A2UI, and audio meter."""

from __future__ import annotations

from pathlib import Path
import struct
import sys

_SDK_PY = str(Path(__file__).resolve().parents[1])
if _SDK_PY not in sys.path:
    sys.path.insert(0, _SDK_PY)

from saas_agent_sdk import (  # noqa: E402
    A2uiSurfaceEngine,
    AguiEventParser,
    AguiEventReducer,
    ActivitySnapshotEvent,
    JsonPatchApplier,
    JsonPatchOperation,
    PcmAudioMeter,
    RunPhase,
    StateDeltaEvent,
    StateSnapshotEvent,
    TextMessageContentEvent,
    TextMessageStartEvent,
)


def test_json_patch_rfc6902_operations() -> None:
    base = {"user": {"name": "Alice"}, "items": ["a", "b"], "a/b": 1}
    patched = JsonPatchApplier.apply(
        base,
        [
            JsonPatchOperation(op="replace", path="/user/name", value="Bob", has_value=True),
            JsonPatchOperation(op="add", path="/items/-", value="c", has_value=True),
            JsonPatchOperation(op="copy", path="/user/alias", from_path="/user/name"),
            JsonPatchOperation(op="move", path="/moved", from_path="/a~1b"),
            JsonPatchOperation(op="remove", path="/items/0"),
        ],
    )
    assert patched == {
        "user": {"name": "Bob", "alias": "Bob"},
        "items": ["b", "c"],
        "moved": 1,
    }
    assert base["user"]["name"] == "Alice"


def test_agui_parser_and_reducer_with_seq_dedup_and_a2ui() -> None:
    reducer = AguiEventReducer()
    reducer.apply(1, AguiEventParser.parse({"type": "RUN_STARTED", "threadId": "t1", "runId": "r1"}))
    reducer.apply(2, TextMessageStartEvent(message_id="m1"))
    reducer.apply(3, TextMessageContentEvent(message_id="m1", delta="Hello "))
    # Duplicate seq <= watermark must be ignored
    reducer.apply(3, TextMessageContentEvent(message_id="m1", delta="DUP "))
    reducer.apply(4, TextMessageContentEvent(message_id="m1", delta="World"))
    reducer.apply(5, StateSnapshotEvent(snapshot={"count": 1}))
    reducer.apply(
        6,
        StateDeltaEvent(
            delta=[JsonPatchOperation(op="replace", path="/count", value=2, has_value=True)]
        ),
    )
    reducer.apply(
        7,
        ActivitySnapshotEvent(
            message_id="surf-1",
            activity_type="a2ui-surface",
            content={
                "a2ui_operations": [
                    {
                        "version": "1.0",
                        "createSurface": {
                            "surfaceId": "kpi",
                            "catalogId": "https://saasagent.dev/a2ui/v1_0/universal_catalog.json",
                            "components": [
                                {"id": "root", "component": "Text", "text": {"@path": "/title"}},
                                {
                                    "id": "btn",
                                    "component": "Button",
                                    "action": {
                                        "event": {
                                            "name": "confirm",
                                            "context": {"id": {"@path": "/id"}},
                                        }
                                    },
                                },
                            ],
                            "dataModel": {"title": "Revenue", "id": "42"},
                        },
                    }
                ]
            },
        ),
    )
    state = reducer.apply(
        8,
        AguiEventParser.parse(
            {
                "type": "RUN_FINISHED",
                "threadId": "t1",
                "runId": "r1",
                "outcome": {
                    "type": "interrupt",
                    "interrupts": [{"id": "i1", "reason": "long_running_tool"}],
                },
                "usage": [{"provider": "openai", "inputTokens": 10, "outputTokens": 5, "totalTokens": 15}],
            }
        ),
    )
    assert state.last_seq == 8
    assert state.messages[0].text == "Hello World"
    assert state.shared_state == {"count": 2}
    assert state.phase == RunPhase.INTERRUPTED
    assert state.is_awaiting_background_tool is True
    assert state.is_awaiting_human_approval is False
    assert len(state.parsed_a2ui_surfaces) == 1
    surface = state.parsed_a2ui_surfaces[0]
    assert A2uiSurfaceEngine.eval_string({"@path": "/title"}, surface.data_model) == "Revenue"
    action = A2uiSurfaceEngine.resolve_action(
        surface.surface_id, surface.components["btn"]["action"], surface.data_model
    )
    assert action is not None
    assert action.name == "confirm"
    assert action.context == {"id": "42"}


def test_a2ui_strip_inline_tags_and_extract() -> None:
    raw = (
        "Summary:\n"
        '<a2ui-json>[{"createSurface":{"surfaceId":"s1","components":[{"id":"root"}],"dataModel":{"x":1}}}]</a2ui-json>'
        "\n<a2ui-express>partial tail"
    )
    res = A2uiSurfaceEngine.extract_and_strip_from_text(raw)
    assert res.clean_text == "Summary:"
    assert len(res.extracted_surfaces) == 1
    assert res.extracted_surfaces[0].data_model == {"x": 1}


def test_pcm_audio_meter() -> None:
    silence = struct.pack("<8h", *([0] * 8))
    assert PcmAudioMeter.compute_rms_normalized(silence) == 0.0
    assert PcmAudioMeter.compute_ui_level(silence) == 0.0

    loud = struct.pack("<8h", *([16000, -16000] * 4))
    rms = PcmAudioMeter.compute_rms_normalized(loud)
    assert 0.45 < rms < 0.55
    level = PcmAudioMeter.compute_ui_level(loud)
    assert level > 0.5
    assert PcmAudioMeter.decay_ui_level(0.03) == 0.0


def test_reducer_applies_adk_tool_display_names():
    from saas_agent_sdk.protocol.agui import CustomEvent, ToolCallStartEvent
    from saas_agent_sdk.runtime.reducer import AguiEventReducer

    reducer = AguiEventReducer()
    reducer.apply(1, ToolCallStartEvent(tool_call_id="tc_1", tool_call_name="fetch_orders"))
    state = reducer.apply(
        2,
        CustomEvent(
            name="adk_tool_display_names",
            value={"tool_display_names": {"fetch_orders": "Fetch Orders", "list_items": "List Items"}},
        ),
    )
    assert state.tool_display_names["fetch_orders"] == "Fetch Orders"
    assert state.tool_calls[0].display_name == "Fetch Orders"

    state2 = reducer.apply(3, ToolCallStartEvent(tool_call_id="tc_2", tool_call_name="list_items"))
    assert state2.tool_calls[1].display_name == "List Items"


def test_reducer_applies_provider_native_tool_progress_and_result():
    from saas_agent_sdk.protocol.agui import ActivitySnapshotEvent, CustomEvent
    from saas_agent_sdk.runtime.reducer import AguiEventReducer, create_initial_run_ui_state

    reducer = AguiEventReducer()
    s1 = reducer.apply(
        1,
        CustomEvent(
            name="provider_native_tool_progress",
            value={"tool_type": "web_search", "phase": "searching", "item_id": "ws_1", "output_index": 0},
        ),
    )
    assert len(s1.provider_native_tools) == 1
    assert s1.provider_native_tools[0].call_id == "ws_1"
    assert s1.provider_native_tools[0].status == "in_progress"
    assert s1.provider_native_tools[0].is_finished is False

    # Annotation progress events are ignored
    s_ann = reducer.apply(
        2,
        CustomEvent(
            name="provider_native_tool_progress",
            value={"tool_type": "annotation", "phase": "added", "annotation": {"type": "url_citation"}},
        ),
    )
    assert len(s_ann.provider_native_tools) == 1

    # Code delta and remote MCP arguments delta accumulate
    reducer.apply(
        3,
        CustomEvent(
            name="provider_native_tool_progress",
            value={"tool_type": "code_interpreter", "phase": "code_delta", "item_id": "ci_1", "delta": "print("},
        ),
    )
    s_code = reducer.apply(
        4,
        CustomEvent(
            name="provider_native_tool_progress",
            value={"tool_type": "code_interpreter", "phase": "code_delta", "item_id": "ci_1", "delta": "42)"},
        ),
    )
    ci = next(t for t in s_code.provider_native_tools if t.call_id == "ci_1")
    assert ci.code == "print(42)"

    reducer.apply(
        5,
        CustomEvent(
            name="provider_native_tool_progress",
            value={"tool_type": "remote_mcp", "phase": "arguments_delta", "item_id": "mcp_1", "delta": '{"q":'},
        ),
    )
    s_mcp = reducer.apply(
        6,
        CustomEvent(
            name="provider_native_tool_progress",
            value={
                "tool_type": "remote_mcp",
                "phase": "arguments_delta",
                "item_id": "mcp_1",
                "delta": '"hi"}',
                "server_label": "deepwiki",
                "name": "ask",
            },
        ),
    )
    mcp = next(t for t in s_mcp.provider_native_tools if t.call_id == "mcp_1")
    assert mcp.arguments == '{"q":"hi"}'
    assert mcp.server_label == "deepwiki"
    assert mcp.tool_name == "ask"

    # Web search done + result merge on same call_id
    s_done = reducer.apply(
        7,
        CustomEvent(
            name="provider_native_tool_progress",
            value={
                "tool_type": "web_search",
                "phase": "done",
                "item": {
                    "id": "ws_1",
                    "status": "completed",
                    "action": {"query": "adk python", "sources": [{"url": "https://example.com", "title": "Ex"}]},
                },
            },
        ),
    )
    ws = next(t for t in s_done.provider_native_tools if t.call_id == "ws_1")
    assert ws.query == "adk python"
    assert ws.sources == [{"url": "https://example.com", "title": "Ex"}]
    assert ws.is_finished is True

    s_res = reducer.apply(
        8,
        CustomEvent(
            name="provider_native_tool_result",
            value={
                "tool_type": "web_search",
                "call_id": "ws_1",
                "status": "completed",
                "action": {"query": "adk python", "sources": [{"url": "https://example.com", "title": "Ex"}]},
            },
        ),
    )
    ws_res = next(t for t in s_res.provider_native_tools if t.call_id == "ws_1")
    assert len(ws_res.sources) == 1
    assert ws_res.result is not None

    # Bridged ACTIVITY_SNAPSHOT(PROGRESS) surfaces in progress_activities
    s_act = reducer.apply(
        9,
        ActivitySnapshotEvent(
            message_id="act_progress_1",
            activity_type="PROGRESS",
            content={"phase": "provider_native_tool", "toolType": "web_search", "message": "Searching the web..."},
            replace=True,
        ),
    )
    assert len(s_act.progress_activities) == 1
    assert s_act.progress_activities[0].content["toolType"] == "web_search"

    # Initial state hydration preserves provider_native_tools
    hydrated = AguiEventReducer(create_initial_run_ui_state(provider_native_tools=s_res.provider_native_tools))
    assert len(hydrated.snapshot().provider_native_tools) == 3


def test_reducer_replays_backend_golden_native_tools_tape():
    import json
    from pathlib import Path

    from saas_agent_sdk.protocol.agui import AguiEventParser, UnknownEvent
    from saas_agent_sdk.runtime.reducer import AguiEventReducer, RunPhase

    tape_path = None
    for parent in Path(__file__).resolve().parents:
        cand = parent / "tests" / "fixtures" / "agui_golden_streams" / "openai_responses_native_tools.jsonl"
        if cand.exists():
            tape_path = cand
            break
    assert tape_path is not None, "Golden event tape fixture not found"

    reducer = AguiEventReducer()
    for line in tape_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        frame = json.loads(line)
        event = AguiEventParser.parse(frame["event"])
        assert not isinstance(event, UnknownEvent), f"Unexpected UnknownEvent for {frame}"
        reducer.apply(frame["seq"], event)

    state = reducer.snapshot()
    assert state.phase == RunPhase.COMPLETED
    assert len(state.messages) == 1
    assert state.messages[0].text == "Here are the results."
    assert state.messages[0].is_complete is True

    assert len(state.provider_native_tools) == 2
    ws = next(t for t in state.provider_native_tools if t.call_id == "ws_e2e_1")
    assert ws.tool_type == "web_search"
    assert ws.query == "ADK streaming events"
    assert len(ws.sources) == 1
    assert ws.result is not None
    assert ws.is_finished is True

    ci = next(t for t in state.provider_native_tools if t.call_id == "ci_e2e_1")
    assert ci.tool_type == "code_interpreter"
    assert ci.code == "x = 1\nprint(x + 1)"
    assert ci.result is not None
    assert ci.is_finished is True

    assert len(state.progress_activities) >= 1
    assert state.tool_display_names["fetch_orders"] == "Fetch Orders"
