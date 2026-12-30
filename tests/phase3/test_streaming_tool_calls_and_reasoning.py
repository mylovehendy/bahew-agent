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
