"""Regression tests for incremental tool-call streaming and reasoning exposure."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from ag_ui.core import EventType
from google.adk.events.event import Event as ADKEvent
from google.adk.models.llm_response import LlmResponse
from google.genai import types

from saas_agent.agent_runtime.openai_responses_adapter import _SaasStreamAccumulator
from saas_agent.agent_runtime.runner.event_helpers import SaasEventTranslator
from saas_agent.event_engine.sanitizer import AGUIEventSanitizer


@pytest.mark.asyncio
async def test_saas_stream_accumulator_emits_incremental_raw_fc_metadata():
    acc = _SaasStreamAccumulator(include_response_metadata=True)

    events = [
        {"type": "response.created", "response": {"id": "resp_1", "model": "gpt-6.3-astra"}},
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {"type": "function_call", "call_id": "call_img_1", "name": "generate_image"},
        },
        {
            "type": "response.function_call_arguments.delta",
            "output_index": 0,
            "call_id": "call_img_1",
            "delta": '{"size":"1024x1536",',
        },
        {
            "type": "response.function_call_arguments.delta",
            "output_index": 0,
            "call_id": "call_img_1",
            "delta": '"n":1,"prompt":"超真实自拍"}',
        },
        {
            "type": "response.function_call_arguments.done",
            "output_index": 0,
            "call_id": "call_img_1",
            "name": "generate_image",
            "arguments": '{"size":"1024x1536","n":1,"prompt":"超真实自拍"}',
        },
    ]

    metas = []
    for ev in events:
        for resp in acc.process_event(ev):
            cm = resp.custom_metadata or {}
            if "saas_streaming_fc" in cm:
                metas.append(cm["saas_streaming_fc"])

    assert [m["phase"] for m in metas] == ["start", "delta", "delta", "end"]
    assert all(m["call_id"] == "call_img_1" and m["name"] == "generate_image" for m in metas)
    joined = "".join(m["delta"] for m in metas if m["phase"] == "delta")
    assert json.loads(joined) == {"size": "1024x1536", "n": 1, "prompt": "超真实自拍"}


@pytest.mark.asyncio
async def test_saas_event_translator_streams_fc_without_duplicate_on_final_event():
    translator = SaasEventTranslator(streaming_function_call_arguments=True)
    emitted = []

    partial_events = [
        ADKEvent(
            author="jmfork_omni_creator",
            partial=True,
            content=types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            id="call_img_1",
                            name="generate_image",
                            will_continue=True,
                        )
                    )
                ],
            ),
            custom_metadata={
                "saas_streaming_fc": {
                    "call_id": "call_img_1",
                    "name": "generate_image",
                    "phase": "start",
                    "delta": "",
                }
            },
        ),
        ADKEvent(
            author="jmfork_omni_creator",
            partial=True,
            custom_metadata={
                "saas_streaming_fc": {
                    "call_id": "call_img_1",
                    "name": "generate_image",
                    "phase": "delta",
                    "delta": '{"size":"1024x1536","n":1,',
                }
            },
        ),
        ADKEvent(
            author="jmfork_omni_creator",
            partial=True,
            custom_metadata={
                "saas_streaming_fc": {
                    "call_id": "call_img_1",
                    "name": "generate_image",
                    "phase": "delta",
                    "delta": '"prompt":"超真实自拍"}',
                }
            },
        ),
        ADKEvent(
            author="jmfork_omni_creator",
            partial=True,
            custom_metadata={
                "saas_streaming_fc": {
                    "call_id": "call_img_1",
                    "name": "generate_image",
                    "phase": "end",
                    "delta": "",
                }
            },
        ),
    ]

    for pe in partial_events:
        async for ev in translator.translate(pe, "thread_1", "run_1"):
            emitted.append(ev)

    # Final aggregated event arrives from ADK with same call_id
    final_fc_event = ADKEvent(
        author="jmfork_omni_creator",
        partial=False,
        content=types.Content(
            role="model",
            parts=[
                types.Part(
                    function_call=types.FunctionCall(
                        id="call_img_1",
                        name="generate_image",
                        args={"size": "1024x1536", "n": 1, "prompt": "超真实自拍"},
                    )
                )
            ],
        ),
    )
    async for ev in translator.translate(final_fc_event, "thread_1", "run_1"):
        emitted.append(ev)

    # Tool result arrives and must preserve matching tool_call_id
    tool_result_event = ADKEvent(
        author="jmfork_omni_creator",
        partial=False,
        content=types.Content(
            role="user",
            parts=[
                types.Part(
                    function_response=types.FunctionResponse(
                        id="call_img_1",
                        name="generate_image",
                        response={"status": "completed"},
                    )
                )
            ],
        ),
    )
    async for ev in translator.translate(tool_result_event, "thread_1", "run_1"):
        emitted.append(ev)

    types_list = [e.type for e in emitted]
    assert types_list == [
        EventType.TOOL_CALL_START,
        EventType.TOOL_CALL_ARGS,
        EventType.TOOL_CALL_ARGS,
        EventType.TOOL_CALL_END,
        EventType.TOOL_CALL_RESULT,
    ]
    args_json = "".join(e.delta for e in emitted if e.type == EventType.TOOL_CALL_ARGS)
    assert json.loads(args_json) == {"size": "1024x1536", "n": 1, "prompt": "超真实自拍"}
    assert emitted[0].tool_call_id == "call_img_1"
    assert emitted[-1].tool_call_id == "call_img_1"


@pytest.mark.asyncio
async def test_saas_event_translator_parallel_tool_calls_do_not_clobber():
    translator = SaasEventTranslator(streaming_function_call_arguments=True)
    emitted = []

    partials = [
        {"call_id": "call_a", "name": "generate_image", "phase": "start", "delta": ""},
        {"call_id": "call_b", "name": "web_search", "phase": "start", "delta": ""},
        {"call_id": "call_a", "name": "generate_image", "phase": "delta", "delta": '{"prompt":"cat"}'},
        {"call_id": "call_b", "name": "web_search", "phase": "delta", "delta": '{"query":"2026 trends"}'},
        {"call_id": "call_a", "name": "generate_image", "phase": "end", "delta": ""},
        {"call_id": "call_b", "name": "web_search", "phase": "end", "delta": ""},
    ]
    for meta in partials:
        ev = ADKEvent(
            author="agent",
            partial=True,
            custom_metadata={"saas_streaming_fc": meta},
        )
        async for out in translator.translate(ev, "t1", "r1"):
            emitted.append(out)

    # Final event carrying both aggregated tool calls must not duplicate either
    final_ev = ADKEvent(
        author="agent",
        partial=False,
        content=types.Content(
            role="model",
            parts=[
                types.Part(
                    function_call=types.FunctionCall(
                        id="call_a", name="generate_image", args={"prompt": "cat"}
                    )
                ),
                types.Part(
                    function_call=types.FunctionCall(
                        id="call_b", name="web_search", args={"query": "2026 trends"}
                    )
                ),
            ],
        ),
    )
    async for out in translator.translate(final_ev, "t1", "r1"):
        emitted.append(out)

    starts = [e for e in emitted if e.type == EventType.TOOL_CALL_START]
    ends = [e for e in emitted if e.type == EventType.TOOL_CALL_END]
    assert {e.tool_call_id for e in starts} == {"call_a", "call_b"}
    assert len(starts) == 2
    assert len(ends) == 2

    args_a = "".join(e.delta for e in emitted if e.type == EventType.TOOL_CALL_ARGS and e.tool_call_id == "call_a")
    args_b = "".join(e.delta for e in emitted if e.type == EventType.TOOL_CALL_ARGS and e.tool_call_id == "call_b")
    assert json.loads(args_a) == {"prompt": "cat"}
    assert json.loads(args_b) == {"query": "2026 trends"}


@pytest.mark.asyncio
async def test_saas_event_translator_skips_lro_hitl_and_client_tools():
    translator = SaasEventTranslator(
        streaming_function_call_arguments=True,
        client_tool_names={"canvas_ui_control"},
        excluded_streaming_tool_names={"generate_video"},
    )
    emitted = []

    for call_id, name in [
        ("c_lro", "generate_video"),
        ("c_conf", "adk_request_confirmation"),
        ("c_cred", "adk_request_credential"),
        ("c_cli", "canvas_ui_control"),
    ]:
        ev = ADKEvent(
            author="agent",
            partial=True,
            custom_metadata={
                "saas_streaming_fc": {
                    "call_id": call_id,
                    "name": name,
                    "phase": "start",
                    "delta": '{"a":1}',
                }
            },
        )
        async for out in translator.translate(ev, "t1", "r1"):
            emitted.append(out)

    assert emitted == []


@pytest.mark.asyncio
async def test_reasoning_streams_before_tool_call_and_respects_sanitizer():
    translator = SaasEventTranslator(streaming_function_call_arguments=True)
    raw_events = []

    thought_ev = ADKEvent(
        author="agent",
        partial=True,
        content=types.Content(
            role="model",
            parts=[types.Part(text="构思自然窗光与前置自拍透视", thought=True)],
        ),
    )
    async for out in translator.translate(thought_ev, "t1", "r1"):
        raw_events.append(out)

    tc_start_ev = ADKEvent(
        author="agent",
        partial=True,
        custom_metadata={
            "saas_streaming_fc": {
                "call_id": "call_r1",
                "name": "generate_image",
                "phase": "start",
                "delta": '{"size":"1024x1536"}',
            }
        },
    )
    async for out in translator.translate(tc_start_ev, "t1", "r1"):
        raw_events.append(out)

    tc_end_ev = ADKEvent(
        author="agent",
        partial=True,
        custom_metadata={
            "saas_streaming_fc": {
                "call_id": "call_r1",
                "name": "generate_image",
                "phase": "end",
                "delta": "",
            }
        },
    )
    async for out in translator.translate(tc_end_ev, "t1", "r1"):
        raw_events.append(out)

    raw_types = [e.type for e in raw_events]
    assert EventType.REASONING_MESSAGE_CONTENT in raw_types
    assert raw_types.index(EventType.REASONING_MESSAGE_CONTENT) < raw_types.index(EventType.TOOL_CALL_START)
    assert raw_types.index(EventType.REASONING_END) < raw_types.index(EventType.TOOL_CALL_START)

    # Visible when capabilities.reasoning.supported=True
    visible_san = AGUIEventSanitizer.from_agent_config(
        {"capabilities": {"reasoning": {"supported": True, "streaming": True}}}
    )
    visible_out = []
    for e in raw_events:
        visible_out.extend(visible_san.process_event(e))
    assert any(
        e.type == EventType.REASONING_MESSAGE_CONTENT and "自然窗光" in e.delta
        for e in visible_out
    )

    # Hidden by default when capabilities.reasoning.supported is false/unset
    hidden_san = AGUIEventSanitizer.from_agent_config({})
    hidden_out = []
    for e in raw_events:
        hidden_out.extend(hidden_san.process_event(e))
    assert all(e.type != EventType.REASONING_MESSAGE_CONTENT for e in hidden_out)


@pytest.mark.asyncio
async def test_partial_args_nested_objects_arrays_empty_containers_and_closing_chunk():
    """Gemini / LiteLLM / Anthropic nested JSONPath, empty containers, and closing chunk without empty sentinel."""
    translator = SaasEventTranslator(streaming_function_call_arguments=True)
    emitted = []

    partial_events = [
        ADKEvent(
            author="agent",
            partial=True,
            content=types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            id="fc_geo",
                            name="pin_location",
                            will_continue=True,
                            partial_args=[
                                types.PartialArg(json_path="$.location.lat", number_value=37.77),
                                types.PartialArg(json_path="$.location.lng", number_value=-122.42),
                            ],
                        )
                    )
                ],
            ),
        ),
        ADKEvent(
            author="agent",
            partial=True,
            content=types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            id="fc_geo",
                            name="pin_location",
                            will_continue=True,
                            partial_args=[
                                types.PartialArg(json_path="$.items[0].name", string_value="alpha", will_continue=False),
                                types.PartialArg(json_path="$.items[1].name", string_value="be", will_continue=True),
                                types.PartialArg(json_path="$.items[1].name", string_value="ta", will_continue=False),
                            ],
                        )
                    )
                ],
            ),
        ),
        # Vertex/Gemini closing chunk carrying partial_args with will_continue=None
        ADKEvent(
            author="agent",
            partial=True,
            content=types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            id="fc_geo",
                            name="pin_location",
                            will_continue=None,
                            partial_args=[
                                types.PartialArg(json_path="$.tags[]"),
                                types.PartialArg(json_path="$.meta{}"),
                                types.PartialArg(json_path="$.verified", bool_value=True),
                            ],
                        )
                    )
                ],
            ),
        ),
    ]

    for pe in partial_events:
        async for ev in translator.translate(pe, "t1", "r1"):
            emitted.append(ev)

    assert [e.type for e in emitted].count(EventType.TOOL_CALL_START) == 1
    assert [e.type for e in emitted].count(EventType.TOOL_CALL_END) == 1
    args_json = "".join(e.delta for e in emitted if e.type == EventType.TOOL_CALL_ARGS)
    assert json.loads(args_json) == {
        "location": {"lat": 37.77, "lng": -122.42},
        "items": [{"name": "alpha"}, {"name": "beta"}],
        "tags": [],
        "meta": {},
        "verified": True,
    }

    # Final aggregated event with a DIFFERENT call_id must be suppressed and remapped for TOOL_CALL_RESULT
    final_ev = ADKEvent(
        author="agent",
        partial=False,
        content=types.Content(
            role="model",
            parts=[
                types.Part(
                    function_call=types.FunctionCall(
                        id="fc_geo_final",
                        name="pin_location",
                        args={"location": {"lat": 37.77, "lng": -122.42}},
                    )
                )
            ],
        ),
    )
    final_out = [ev async for ev in translator.translate(final_ev, "t1", "r1")]
    assert not any(ev.type == EventType.TOOL_CALL_START for ev in final_out)
    assert translator._confirmed_to_streaming_id["fc_geo_final"] == "fc_geo"


@pytest.mark.asyncio
async def test_partial_args_parallel_calls_and_interactions_raw_deltas():
    """Interleaved parallel partial_args calls stay isolated; Interactions API raw string deltas work verbatim."""
    translator = SaasEventTranslator(streaming_function_call_arguments=True)
    emitted = []

    partials = [
        types.FunctionCall(
            id="p_1",
            name="tool_a",
            will_continue=True,
            partial_args=[types.PartialArg(json_path="$.city", string_value="Tok", will_continue=True)],
        ),
        types.FunctionCall(
            id="p_2",
            name="tool_b",
            will_continue=True,
            partial_args=[types.PartialArg(json_path="$.query", string_value="AI news", will_continue=False)],
        ),
        types.FunctionCall(
            id="p_1",
            name="tool_a",
            will_continue=False,
            partial_args=[types.PartialArg(json_path="$.city", string_value="yo", will_continue=False)],
        ),
        types.FunctionCall(
            id="p_2",
            name="tool_b",
            will_continue=False,
            partial_args=[types.PartialArg(json_path="$.limit", number_value=5)],
        ),
    ]
    for fc in partials:
        ev = ADKEvent(
            author="agent",
            partial=True,
            content=types.Content(role="model", parts=[types.Part(function_call=fc)]),
        )
        async for out in translator.translate(ev, "t1", "r1"):
            emitted.append(out)

    args_1 = "".join(e.delta for e in emitted if e.type == EventType.TOOL_CALL_ARGS and e.tool_call_id == "p_1")
    args_2 = "".join(e.delta for e in emitted if e.type == EventType.TOOL_CALL_ARGS and e.tool_call_id == "p_2")
    assert json.loads(args_1) == {"city": "Tokyo"}
    assert json.loads(args_2) == {"query": "AI news", "limit": 5}

    # Interactions API raw delta stream (no json_path, will_continue=None)
    ia_translator = SaasEventTranslator(streaming_function_call_arguments=True)
    ia_emitted = []
    for chunk in ('{"x":', '42,"ok":true}'):
        ev = ADKEvent(
            author="managed_agent",
            partial=True,
            content=types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            name="compute",
                            partial_args=[types.PartialArg(string_value=chunk)],
                        )
                    )
                ],
            ),
        )
        async for out in ia_translator.translate(ev, "t1", "r1"):
            ia_emitted.append(out)

    # Kept open until final non-partial event closes it
    assert not any(e.type == EventType.TOOL_CALL_END for e in ia_emitted)
    final_ia = ADKEvent(
        author="managed_agent",
        partial=False,
        content=types.Content(
            role="model",
            parts=[
                types.Part(
                    function_call=types.FunctionCall(
                        id="ia_final_1",
                        name="compute",
                        args={"x": 42, "ok": True},
                    )
                )
            ],
        ),
    )
    async for out in ia_translator.translate(final_ia, "t1", "r1"):
        ia_emitted.append(out)

    assert [e.type for e in ia_emitted].count(EventType.TOOL_CALL_START) == 1
    assert [e.type for e in ia_emitted].count(EventType.TOOL_CALL_END) == 1
    ia_args = "".join(e.delta for e in ia_emitted if e.type == EventType.TOOL_CALL_ARGS)
    assert json.loads(ia_args) == {"x": 42, "ok": True}


def test_live_and_adk_217_supplemental_events_and_transient_video():
    """Verify P1 Live events (video hot-path, turn_complete_reason, user artifact, usage) and P2 ADK 2.17 metadata."""
    from saas_agent.agent_runtime.runner.event_helpers import _extract_adk_supplemental_agui_events
    from saas_agent.api_gateway.routers.ws import _is_transient_live_event

    # 1. Live event with avatar video, turn_complete_reason, usage_metadata & cache_creation_token_count
    live_ev = SimpleNamespace(
        partial=False,
        author="avatar_agent",
        turn_complete=True,
        turn_complete_reason="RESPONSE_REJECTED",
        cache_creation_token_count=33,
        model_version="gemini-2.5-live",
        usage_metadata=SimpleNamespace(
            prompt_token_count=100,
            candidates_token_count=25,
            thoughts_token_count=10,
            cached_content_token_count=40,
            total_token_count=135,
        ),
        actions=None,
        content=types.Content(
            role="model",
            parts=[
                types.Part(
                    inline_data=types.Blob(mime_type="video/mp4", data=b"\x00\x01\x02")
                )
            ],
        ),
    )
    live_out = _extract_adk_supplemental_agui_events(live_ev, include_live_events=True)
    by_name = {e.name: e for e in live_out}
    assert by_name["adk_live_turn_complete"].value["turn_complete_reason"] == "RESPONSE_REJECTED"
    assert by_name["adk_live_video"].value["mime_type"] == "video/mp4"
    assert _is_transient_live_event(by_name["adk_live_video"]) is True
    assert by_name["adk_live_usage"].value["prompt_tokens"] == 100
    assert by_name["adk_live_usage"].value["output_tokens"] == 35
    assert by_name["adk_live_usage"].value["cached_input_tokens"] == 40
    assert by_name["adk_live_usage"].value["cache_write_input_tokens"] == 33
    assert "adk_model_artifact" not in by_name

    # 2. save_live_blob=True user-side artifact:// file_data passes through in live mode only
    user_blob_ev = SimpleNamespace(
        partial=False,
        author="user",
        actions=None,
        content=types.Content(
            role="user",
            parts=[
                types.Part(
                    file_data=types.FileData(
                        file_uri="artifact://app/u/s/_adk_live/input_audio.wav#0",
                        mime_type="audio/wav",
                    )
                )
            ],
        ),
    )
    assert any(
        e.name == "adk_model_artifact"
        for e in _extract_adk_supplemental_agui_events(user_blob_ev, include_live_events=True)
    )
    assert _extract_adk_supplemental_agui_events(user_blob_ev, include_live_events=False) == []

    # 3. P2: tool_display_names, public custom_metadata (strips __adk_internal_* & bridge keys), control actions, response metadata
    p2_ev = SimpleNamespace(
        partial=False,
        author="router_agent",
        model_version="claude-sonnet-4-5",
        finish_reason="MAX_TOKENS",
        cache_creation_token_count=200,
        interaction_id="int_123",
        environment_id="env_456",
        custom_metadata={
            "adk:tool_display_names": {"fetch_orders": "Fetch Orders"},
            "__adk_internal_restored_event": True,
            "saas_streaming_fc": {"call_id": "x"},
            "model_armor_blocked": True,
            "a2a:task_id": "task_99",
        },
        actions=SimpleNamespace(
            artifact_delta=None,
            transfer_to_agent="billing_agent",
            transfer_reason="User asked for refund",
            escalate=True,
            route="BILLING",
        ),
        content=None,
    )
    p2_out = {e.name: e.value for e in _extract_adk_supplemental_agui_events(p2_ev)}
    assert p2_out["adk_tool_display_names"]["tool_display_names"] == {"fetch_orders": "Fetch Orders"}
    assert p2_out["adk_custom_metadata"]["metadata"] == {
        "model_armor_blocked": True,
        "a2a:task_id": "task_99",
    }
    assert p2_out["adk_control_action"] == {
        "transfer_to_agent": "billing_agent",
        "transfer_reason": "User asked for refund",
        "escalate": True,
        "route": "BILLING",
        "author": "router_agent",
    }
    assert p2_out["adk_response_metadata"]["cache_creation_token_count"] == 200
    assert p2_out["adk_response_metadata"]["interaction_id"] == "int_123"
    assert p2_out["adk_response_metadata"]["environment_id"] == "env_456"
    assert p2_out["adk_response_metadata"]["finish_reason"] == "MAX_TOKENS"

    # Ordinary STOP event without noteworthy response metadata does NOT emit adk_response_metadata
    plain_stop_ev = SimpleNamespace(
        partial=False,
        author="agent",
        model_version="gemini-2.5-flash",
        finish_reason="STOP",
        actions=None,
        content=None,
    )
    assert _extract_adk_supplemental_agui_events(plain_stop_ev) == []


@pytest.mark.asyncio
async def test_usage_metering_and_bridge_tool_title_propagation():
    """Verify cache_creation_token_count flows into AG-UI TokenUsage and tool.title into PROGRESS snapshots."""
    from saas_agent.agent_runtime.plugins import (
        AguiProtocolBridgePlugin,
        SubagentEventTracker,
        TokenUsageTotals,
        UsageMeteringPlugin,
    )
    from saas_agent.worker.executor import _build_agui_token_usage

    totals = TokenUsageTotals()
    plugin = UsageMeteringPlugin(totals=totals)
    resp = LlmResponse(
        model_version="claude-sonnet-4-5",
        cache_creation_token_count=512,
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=1000,
            candidates_token_count=200,
            cached_content_token_count=300,
            total_token_count=1200,
        ),
    )
    await plugin.after_model_callback(callback_context=SimpleNamespace(), llm_response=resp)
    assert totals.cache_write_input_tokens == 512

    agent_stub = SimpleNamespace(model_provider="anthropic", model_name="claude-sonnet-4-5")
    agui_usage = _build_agui_token_usage(agent_stub, totals)
    assert agui_usage is not None
    assert agui_usage[0].cache_write_input_tokens == 512

    tracker = SubagentEventTracker(root_agent_name="root")
    bridge = AguiProtocolBridgePlugin(tracker=tracker)
    tool_stub = SimpleNamespace(name="fetch_orders", title="Fetch Orders")
    await bridge.before_tool_callback(
        tool=tool_stub,
        tool_args={"limit": 5},
        tool_context=SimpleNamespace(function_call_id="fc_1"),
    )
    sideband = tracker.drain_sideband()
    assert sideband
    assert sideband[-1].content["tool"] == "fetch_orders"
    assert sideband[-1].content["toolTitle"] == "Fetch Orders"


@pytest.mark.asyncio
async def test_recovery_and_live_runner_propagate_streaming_fc_flag():
    """Verify recovery.py and live_runner.py propagate `streaming_function_call_arguments`."""
    from unittest.mock import AsyncMock, MagicMock

    from saas_agent.agent_runtime.runner.live_runner import _LiveRunnerMixin
    from saas_agent.agent_runtime.runner.recovery import _RecoveryMixin

    captured_flags: list[bool] = []

    async def _fake_stream(**kwargs):
        captured_flags.append(bool(kwargs.get("streaming_function_call_arguments")))
        if False:
            yield None

    agent_false = SimpleNamespace(
        slug="test-agent",
        template_type="llm_assistant",
        config={"streaming_function_call_arguments": False},
    )
    binding = SimpleNamespace(
        adk_app_name="app_x",
        adk_user_id="u_x",
        adk_session_id="s_x",
    )

    rec = object.__new__(_RecoveryMixin)
    rec._session_adapter = SimpleNamespace(build_guarded_proxy=lambda _b: MagicMock())
    rec._prepare_bridge_plugins = lambda *_a, **_k: (SimpleNamespace(root_agent_name=""), [])
    rec.build_resumable_adk_app = lambda **_k: SimpleNamespace(root_agent=SimpleNamespace(name="r"))
    rec._build_adk_run_config = lambda *_a, **_k: MagicMock()
    rec._extract_predict_state = lambda *_a, **_k: None
    rec._stream_runner_with_translator = _fake_stream
    rec.resolve_allowed_scoped_state_keys = lambda _c: frozenset()

    _ = [
        e
        async for e in rec.resume_adk_invocation_stream(
            agent_model=agent_false,
            session_binding=binding,
            business_thread_id="t1",
            run_id="r1",
            adk_invocation_id="inv_1",
        )
    ]

    live = object.__new__(_LiveRunnerMixin)
    live._settings = SimpleNamespace(live_default_session_resumption=False)
    live._session_adapter = SimpleNamespace(build_guarded_proxy=lambda _b: MagicMock())
    live._prepare_bridge_plugins = lambda *_a, **_k: (SimpleNamespace(root_agent_name=""), [])
    live.build_resumable_adk_app = lambda **_k: SimpleNamespace(root_agent=SimpleNamespace(name="r", sub_agents=[]))
    live._validate_live_agent_tree = lambda *_a, **_k: None
    live._build_adk_run_config = lambda *_a, **_k: SimpleNamespace(
        input_audio_transcription=None,
        output_audio_transcription=None,
        session_resumption=None,
        context_window_compression=None,
        model_copy=lambda update: SimpleNamespace(**update),
    )
    live._detect_tree_live_architecture = lambda _r: "cascade"
    live._extract_predict_state = lambda *_a, **_k: None
    live._stream_runner_with_translator = _fake_stream

    fake_q = MagicMock()
    fake_q.close = MagicMock()
    _ = [
        e
        async for e in live.run_live_stream(
            agent_model=agent_false,
            session_binding=binding,
            live_request_queue=fake_q,
            business_thread_id="t1",
            run_id="r1",
        )
    ]
    assert captured_flags == [False, False]

    # When unset, default must be True
    agent_default = SimpleNamespace(
        slug="test-agent",
        template_type="llm_assistant",
        config={},
    )
    _ = [
        e
        async for e in rec.resume_adk_invocation_stream(
            agent_model=agent_default,
            session_binding=binding,
            business_thread_id="t1",
            run_id="r1",
            adk_invocation_id="inv_1",
        )
    ]
    _ = [
        e
        async for e in live.run_live_stream(
            agent_model=agent_default,
            session_binding=binding,
            live_request_queue=fake_q,
            business_thread_id="t1",
            run_id="r1",
        )
    ]
    assert captured_flags == [False, False, True, True]
    _ = AsyncMock
