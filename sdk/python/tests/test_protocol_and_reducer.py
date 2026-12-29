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
