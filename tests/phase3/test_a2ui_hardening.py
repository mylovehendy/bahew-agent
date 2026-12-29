"""Regression tests for A2UI hardening (P0-1..P0-4, P1-1..P1-4, P2-1..P2-3)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
import json
import sys
import time
from types import SimpleNamespace
from typing import Any

from ag_ui.core import (
    ActivitySnapshotEvent,
    EventType,
    TextMessageContentEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
)
from ag_ui_adk.a2ui_protocol import validate_v1_components
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
import httpx
import openai
import pytest

from saas_agent.agent_runtime.a2ui_service import (
    A2uiStreamTagFilter,
    SaasA2uiSchemaManager,
    SaasA2UISubAgentTool,
    _MeteredA2uiLlm,
    _build_universal_examples,
    bind_a2ui_run_runtime,
    build_a2ui_subagent_tool,
    get_builtin_catalog,
    repair_v1_a2ui_args,
    sanitize_v1_a2ui_guidelines,
)
from saas_agent.agent_runtime.agent_spec import A2uiConfigSpec
from saas_agent.agent_runtime.plugins import AguiProtocolBridgePlugin, SubagentEventTracker


class _FakeToolContext:
    def __init__(self, *, session_events: list[Any] | None = None) -> None:
        self.function_call_id = "fc_test_1"
        self.state: dict[str, Any] = {}
        self.session = SimpleNamespace(events=session_events or [])


class _RecordingSubagentLlm(BaseLlm):
    model: str = "fake-subagent-model"
    responses: list[Any]
    delay_seconds: float = 0.0
    recorded_requests: list[LlmRequest] = []

    async def generate_content_async(
        self,
        llm_request: LlmRequest,
        stream: bool = False,
    ) -> AsyncGenerator[LlmResponse, None]:
        del stream
        self.recorded_requests.append(llm_request)
        if self.delay_seconds > 0:
            await asyncio.sleep(self.delay_seconds)
        idx = min(len(self.recorded_requests) - 1, len(self.responses) - 1)
        item = self.responses[idx]
        if callable(item):
            item = item(llm_request)
        yield item


def _render_fc_response(
    *,
    surface_id: str = "main",
    components: list[dict[str, Any]],
    data: dict[str, Any] | None = None,
) -> LlmResponse:
    args: dict[str, Any] = {
        "surfaceId": surface_id,
        "components": json.dumps(components, ensure_ascii=False),
    }
    if data is not None:
        args["data"] = json.dumps(data, ensure_ascii=False)
    return LlmResponse(
        content=types.Content(
            role="model",
            parts=[types.Part.from_function_call(name="render_a2ui", args=args)],
        ),
        partial=False,
        turn_complete=True,
    )


def _v1_catalog_doc() -> dict[str, Any]:
    cat = get_builtin_catalog("universal", "1.0")
    doc = cat.to_json()
    doc["protocolVersion"] = "1.0"
    return doc


def test_p0_1_v1_guidelines_no_hyphenated_ids_and_examples_validate() -> None:
    sanitized = sanitize_v1_a2ui_guidelines(None, direct_json=True)
    gen = sanitized["generation_guidelines"]
    for forbidden in (
        "card-id",
        "avatar-img",
        "form-col",
        "name-field",
        "submit-row",
        "submit-btn",
        "btn-text",
        "product-comparison",
    ):
        assert forbidden not in gen
    assert "UAX #31" in gen
    assert "NEVER use hyphens `-`" in gen

    cat_doc = _v1_catalog_doc()
    from a2ui.core.schema import ProtocolVersion

    examples = _build_universal_examples(cat_doc["catalogId"], ProtocolVersion.V1_0)
    assert len(examples) >= 2
    for turn in examples:
        for msg in turn:
            cs = msg["createSurface"]
            res = validate_v1_components(
                components=cs["components"],
                data=cs.get("dataModel") or {},
                catalog=cat_doc,
                validate_schema=True,
            )
            assert res["valid"] is True, res["errors"]


@pytest.mark.asyncio
async def test_p0_2_create_intent_passes_changes_without_mutating_system_prompt() -> None:
    fake_llm = _RecordingSubagentLlm(
        responses=[
            _render_fc_response(
                components=[{"id": "root", "component": "Text", "text": "ok"}]
            )
        ]
    )
    mgr = SaasA2uiSchemaManager(catalog="universal", protocol_version="1.0")
    tool = build_a2ui_subagent_tool(model=fake_llm, schema_manager=mgr)
    q: asyncio.Queue[Any] = asyncio.Queue()
    run_tool = tool.for_run(q)

    result = await run_tool.run_async(
        args={"intent": "create", "changes": "ID 只用字母数字，极简 3 张卡片"},
        tool_context=_FakeToolContext(),
    )
    assert "a2ui_operations" in result
    assert len(fake_llm.recorded_requests) == 1
    req = fake_llm.recorded_requests[0]
    user_texts = "\n".join(
        part.text
        for content in (req.contents or [])
        for part in (content.parts or [])
        if getattr(part, "text", None)
    )
    assert "ID 只用字母数字，极简 3 张卡片" in user_texts
    assert "ID 只用字母数字" not in str(req.config.system_instruction or "")


def test_p0_3_local_auto_repair_fixes_real_run_failures() -> None:
    cat_doc = _v1_catalog_doc()
    broken_args = {
        "surfaceId": "voiceover-studio",
        "components": [
            {
                "id": "root",
                "component": "Column",
                "children": ["page-title", "kpi-row", "seg-list", "voice-picker", "speed-slider"],
            },
            {"id": "page-title", "component": "Text", "text": "配音方案"},
            {"id": "kpi-row", "component": "Row", "children": ["seg-badge", "action-btn"]},
            {"id": "seg-badge", "component": "Badge", "text": "s3-pro", "variant": {"@path": "badgeVariant"}},
            {"id": "action-btn", "component": "Button", "child": "btn-text", "action": {"event": {"name": "go"}}},
            {"id": "btn-text", "component": "Text", "text": "生成"},
            {
                "id": "seg-list",
                "component": "List",
                "children": {"componentId": "seg-card", "path": "/segments"},
            },
            {"id": "seg-card", "component": "Card", "child": "seg-card-txt"},
            {"id": "seg-card-txt", "component": "Text", "text": "台词"},
            {
                "id": "voice-picker",
                "component": "ChoicePicker",
                "label": "音色",
                "options": [{"label": "女声", "value": "v1"}],
                "value": {"@path": "/form/voice"},
            },
            {
                "id": "speed-slider",
                "component": "Slider",
                "label": "语速",
                "min": 0.5,
                "max": 2.0,
                "value": {"@path": "/form/speed"},
            },
        ],
    }

    before = validate_v1_components(
        components=broken_args["components"],
        data={},
        catalog=cat_doc,
        validate_schema=True,
    )
    assert before["valid"] is False

    repaired, actions = repair_v1_a2ui_args(broken_args, cat_doc)
    assert "normalized_component_ids" in actions
    assert "inlined_enum_bindings" in actions
    assert "initialized_missing_data_bindings" in actions

    after = validate_v1_components(
        components=repaired["components"],
        data=repaired.get("data") or {},
        catalog=cat_doc,
        validate_schema=True,
    )
    assert after["valid"] is True, after["errors"]


@pytest.mark.asyncio
async def test_p0_3_tool_repairs_without_retry_and_retains_cumulative_prohibitions() -> None:
    # 1. Repairable broken payload succeeds on attempt 1 with 1 LLM call
    fake_llm = _RecordingSubagentLlm(
        responses=[
            _render_fc_response(
                components=[
                    {"id": "root", "component": "Column", "children": ["title-text", "status-badge"]},
                    {"id": "title-text", "component": "Text", "text": "Hello"},
                    {"id": "status-badge", "component": "Badge", "text": "New", "variant": {"@path": "/badgeVar"}},
                ]
            )
        ]
    )
    mgr = SaasA2uiSchemaManager(catalog="universal", protocol_version="1.0")
    tool = build_a2ui_subagent_tool(model=fake_llm, schema_manager=mgr, max_attempts=3)
    q: asyncio.Queue[Any] = asyncio.Queue()
    res = await tool.for_run(q).run_async(args={"intent": "create"}, tool_context=_FakeToolContext())
    assert "a2ui_operations" in res
    assert len(fake_llm.recorded_requests) == 1

    # 2. Unrepairable payloads accumulate prohibition constraints in trailing user turns while system prompt stays static
    bad_llm = _RecordingSubagentLlm(
        responses=[
            _render_fc_response(
                components=[{"id": "root", "component": "UnknownWidget", "text": "x"}]
            )
        ]
    )
    tool2 = build_a2ui_subagent_tool(model=bad_llm, schema_manager=mgr, max_attempts=3)
    res2 = await tool2.for_run(asyncio.Queue()).run_async(
        args={"intent": "create"}, tool_context=_FakeToolContext()
    )
    assert res2.get("degraded_to_text") is True
    assert len(bad_llm.recorded_requests) == 3
    sys_prompts = {str(r.config.system_instruction) for r in bad_llm.recorded_requests}
    assert len(sys_prompts) == 1  # KV prefix remains identical across retries
    retry_user_text = "\n".join(
        p.text for p in (bad_llm.recorded_requests[1].contents[-1].parts or []) if getattr(p, "text", None)
    )
    assert "UnknownWidget" in retry_user_text


@pytest.mark.asyncio
async def test_p0_4_timeout_call_cap_and_remaining_run_budget_degrade_gracefully() -> None:
    mgr = SaasA2uiSchemaManager(catalog="universal", protocol_version="1.0")

    # 1. Timeout on hanging subagent degrades cleanly
    slow_llm = _RecordingSubagentLlm(
        responses=[_render_fc_response(components=[{"id": "root", "component": "Text", "text": "late"}])],
        delay_seconds=1.0,
    )
    tool_timeout = build_a2ui_subagent_tool(
        model=slow_llm,
        schema_manager=mgr,
        max_attempts=2,
        attempt_timeout_seconds=0.1,
        total_timeout_seconds=0.25,
    )
    res_to = await tool_timeout.for_run(asyncio.Queue()).run_async(
        args={"intent": "create"}, tool_context=_FakeToolContext()
    )
    assert res_to["degraded_to_text"] is True
    assert res_to["code"] in ("a2ui_recovery_exhausted", "a2ui_total_timeout")

    # 2. max_calls_per_run=2 caps the 3rd call with 0 extra LLM invocations
    ok_llm = _RecordingSubagentLlm(
        responses=[_render_fc_response(components=[{"id": "root", "component": "Text", "text": "ok"}])]
    )
    tool_capped = build_a2ui_subagent_tool(
        model=ok_llm,
        schema_manager=mgr,
        max_calls_per_run=2,
        min_remaining_run_seconds=10.0,
    ).for_run(asyncio.Queue())
    with bind_a2ui_run_runtime(run_deadline_monotonic=time.monotonic() + 200.0, run_id="r-cap"):
        r1 = await tool_capped.run_async(args={"intent": "create"}, tool_context=_FakeToolContext())
        r2 = await tool_capped.run_async(args={"intent": "create"}, tool_context=_FakeToolContext())
        r3 = await tool_capped.run_async(args={"intent": "create"}, tool_context=_FakeToolContext())
    assert "a2ui_operations" in r1
    assert "a2ui_operations" in r2
    assert r3["degraded_to_text"] is True
    assert r3["code"] == "a2ui_call_limit_reached"
    assert len(ok_llm.recorded_requests) == 2

    # 3. Remaining run time < min_remaining_run_seconds skips LLM call
    ok_llm2 = _RecordingSubagentLlm(
        responses=[_render_fc_response(components=[{"id": "root", "component": "Text", "text": "ok"}])]
    )
    tool_budget = build_a2ui_subagent_tool(
        model=ok_llm2,
        schema_manager=mgr,
        min_remaining_run_seconds=60.0,
    ).for_run(asyncio.Queue())
    with bind_a2ui_run_runtime(run_deadline_monotonic=time.monotonic() + 20.0, run_id="r-low"):
        r_low = await tool_budget.run_async(args={"intent": "create"}, tool_context=_FakeToolContext())
    assert r_low["degraded_to_text"] is True
    assert r_low["code"] == "a2ui_insufficient_run_budget"
    assert len(ok_llm2.recorded_requests) == 0


def test_p1_1_hybrid_instruction_compact_and_allowed_components_pruning() -> None:
    full_mgr = SaasA2uiSchemaManager(catalog="universal", protocol_version="1.0")
    pruned_mgr = SaasA2uiSchemaManager(
        catalog="universal",
        protocol_version="1.0",
        allowed_components=["Column", "Row", "Card", "Text", "Badge", "Divider", "Button", "List", "AudioPlayer", "Table"],
    )
    concise = pruned_mgr.generate_tool_mode_instruction()
    assert len(concise) < 1500
    assert "generate_a2ui" in concise

    full_prompt = full_mgr.generate_system_prompt()
    pruned_prompt = pruned_mgr.generate_system_prompt()
    assert len(pruned_prompt) < len(full_prompt) * 0.75


@pytest.mark.asyncio
async def test_p1_2_readonly_tool_cache_in_plugin() -> None:
    plugin = AguiProtocolBridgePlugin(tracker=SubagentEventTracker(root_agent_name="director"))
    tool_search = SimpleNamespace(name="search_demo_items")
    tool_a2ui = SimpleNamespace(name="generate_a2ui")
    ctx = SimpleNamespace(
        function_call_id="fc_1",
        _invocation_context=SimpleNamespace(agent=SimpleNamespace(name="director"), branch=None),
    )

    first = await plugin.before_tool_callback(
        tool=tool_search, tool_args={"q": "女声", "language": "zh"}, tool_context=ctx
    )
    assert first is None
    await plugin.after_tool_callback(
        tool=tool_search,
        tool_args={"language": "zh", "q": "女声"},
        tool_context=ctx,
        result={"voices": [{"voice_id": "v1"}], "count": 1},
    )
    hit = await plugin.before_tool_callback(
        tool=tool_search, tool_args={"q": "女声", "language": "zh"}, tool_context=ctx
    )
    assert hit == {"voices": [{"voice_id": "v1"}], "count": 1}

    # generate_a2ui must never be cached
    await plugin.after_tool_callback(
        tool=tool_a2ui,
        tool_args={"intent": "create"},
        tool_context=ctx,
        result={"a2ui_operations": []},
    )
    assert await plugin.before_tool_callback(
        tool=tool_a2ui, tool_args={"intent": "create"}, tool_context=ctx
    ) is None


@pytest.mark.asyncio
async def test_p1_4_metered_a2ui_llm_applies_effort_and_max_tokens() -> None:
    class _FakeOpenAIChatLlm(_RecordingSubagentLlm):
        default_reasoning_effort: str | None = None

    inner = _FakeOpenAIChatLlm(responses=[LlmResponse(content=types.Content(role="model", parts=[types.Part.from_text(text="ok")]))])
    wrapped = _MeteredA2uiLlm(
        model="fake-openai",
        inner=inner,
        subagent_max_tokens=4096,
        subagent_reasoning_effort="low",
    )
    req = LlmRequest(
        model="fake-openai",
        contents=[types.Content(role="user", parts=[types.Part.from_text(text="hi")])],
        config=types.GenerateContentConfig(system_instruction="sys"),
    )
    async for _ in wrapped.generate_content_async(req, stream=False):
        pass
    sent = inner.recorded_requests[0]
    assert sent.config.max_output_tokens == 4096
    assert getattr(sent.config, "effort", None) == "low"


@pytest.mark.asyncio
async def test_p2_1_progress_heartbeats_for_subagent_and_tag_filter() -> None:
    # 1. SaasA2UISubAgentTool emits PROGRESS heartbeats
    mgr = SaasA2uiSchemaManager(catalog="universal", protocol_version="1.0")
    slow_ok_llm = _RecordingSubagentLlm(
        responses=[_render_fc_response(components=[{"id": "root", "component": "Text", "text": "ok"}])],
        delay_seconds=0.18,
    )
    tool = build_a2ui_subagent_tool(model=slow_ok_llm, schema_manager=mgr)
    q: asyncio.Queue[Any] = asyncio.Queue()
    run_tool = tool.for_run(q)
    run_tool._heartbeat_interval_seconds = 0.05
    res = await run_tool.run_async(args={"intent": "create"}, tool_context=_FakeToolContext())
    assert "a2ui_operations" in res
    emitted: list[Any] = []
    while not q.empty():
        emitted.append(q.get_nowait())
    progress_evts = [
        e for e in emitted
        if isinstance(e, ActivitySnapshotEvent) and e.activity_type == "PROGRESS"
    ]
    assert len(progress_evts) >= 2
    assert any(e.content.get("phase") == "a2ui_generating" for e in progress_evts)

    # 2. A2uiStreamTagFilter emits PROGRESS during long buffering
    tag_filter = A2uiStreamTagFilter(progress_interval_seconds=0.01)
    out1 = tag_filter.process(
        TextMessageContentEvent(type=EventType.TEXT_MESSAGE_CONTENT, message_id="m1", delta="Intro <a2ui-json>[")
    )
    assert len(out1) == 1 and isinstance(out1[0], TextMessageContentEvent) and out1[0].delta == "Intro "
    await asyncio.sleep(0.05)
    out2 = tag_filter.process(
        TextMessageContentEvent(type=EventType.TEXT_MESSAGE_CONTENT, message_id="m1", delta='{"version":"1.0"}')
    )
    assert any(isinstance(e, ActivitySnapshotEvent) and e.activity_type == "PROGRESS" for e in out2)
    out3 = tag_filter.process(
        TextMessageContentEvent(type=EventType.TEXT_MESSAGE_CONTENT, message_id="m1", delta="]</a2ui-json>\nDone")
    )
    assert any(isinstance(e, TextMessageContentEvent) and "Done" in e.delta for e in out3)


def test_provision_demo_spec_validates_against_a2ui_config_spec() -> None:
    from pathlib import Path

    scripts_dir = str(Path(__file__).resolve().parents[2] / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import provision_demo

    specs = provision_demo.build_agent_specs("kb_1", provision_demo.OPENAPI_TOOL_SLUG, None, None)
    assistant = next(s for s in specs if s["slug"] == "demo-assistant")
    parsed = A2uiConfigSpec.model_validate(assistant["config"]["a2ui"])
    assert parsed.enabled is True
    assert parsed.max_calls_per_run == 2
    assert parsed.subagent_reasoning_effort == "none"
    assert "并行" in assistant["system_instruction"] or "in parallel" in assistant["system_instruction"]
    assert "Do NOT also call `generate_a2ui`" in assistant["system_instruction"]
    assert assistant["config"]["model_config"]["tool_turn_reasoning_effort"] == "none"
    assert assistant["config"]["model_config"]["reasoning_budget_tokens"] == 512

    from saas_agent.event_engine.sanitizer import AGUIEventSanitizer

    sanitizer = AGUIEventSanitizer.from_agent_config(assistant["config"])
    assert sanitizer._expose_reasoning is True
    assert sanitizer._expose_encrypted_reasoning is False


@pytest.mark.asyncio
async def test_thinking_layer_1_2_3_role_aware_and_auto_fallback() -> None:
    from ag_ui.core import ReasoningMessageContentEvent
    from saas_agent.agent_runtime.model_router import (
        _OPENAI_THINKING_FALLBACK_CACHE,
        _resolve_default_chat_reasoning_effort,
        resolve_adk_model,
    )
    from saas_agent.config import Settings
    from saas_agent.event_engine.sanitizer import AGUIEventSanitizer

    settings = Settings()
    # 1. Explicit reasoning_effort is honored even when ADK is_reasoning_model(deepseek-v4.1-flash-1017) is False
    assert (
        _resolve_default_chat_reasoning_effort(
            "deepseek-v4.1-flash-1017",
            {"reasoning_effort": "low"},
            settings,
        )
        == "low"
    )
    assert (
        _resolve_default_chat_reasoning_effort(
            "deepseek-v4.1-flash-1017",
            {"reasoning_effort": "off"},
            settings,
        )
        == "none"
    )

    captured_kwargs: list[dict[str, Any]] = []

    async def _fake_create(**kwargs: Any) -> Any:
        captured_kwargs.append(dict(kwargs))
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="done", tool_calls=None, reasoning_content=None),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )

    llm = resolve_adk_model(
        model_provider="openai_native",
        model_name="deepseek-v4.1-flash-1017",
        api_key="test-key",
        api_base="https://thinking-role-test.local/v1",
        model_config={
            "reasoning_effort": "low",
            "tool_turn_reasoning_effort": "none",
            "reasoning_budget_tokens": 512,
        },
        settings=settings,
    )
    object.__setattr__(
        llm,
        "client",
        SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_fake_create))),
    )

    dummy_tool = types.Tool(
        function_declarations=[types.FunctionDeclaration(name="search_demo_items", description="s")]
    )
    # 2a. Initial tool-dispatch turn -> reasoning disabled ("none" + extra_body.thinking.disabled)
    tool_req = LlmRequest(
        model="deepseek-v4.1-flash-1017",
        contents=[types.Content(role="user", parts=[types.Part.from_text(text="找个女声")])],
        config=types.GenerateContentConfig(tools=[dummy_tool]),
    )
    async for _ in llm.generate_content_async(tool_req, stream=False):
        pass
    assert captured_kwargs[-1]["reasoning_effort"] == "none"
    assert captured_kwargs[-1]["extra_body"]["thinking"] == {"type": "disabled"}

    # 2b. Post-tool synthesis turn -> "low" + budget_tokens=512
    synth_req = LlmRequest(
        model="deepseek-v4.1-flash-1017",
        contents=[
            types.Content(role="user", parts=[types.Part.from_text(text="找个女声")]),
            types.Content(
                role="user",
                parts=[
                    types.Part.from_function_response(
                        name="search_demo_items", response={"voices": []}
                    )
                ],
            ),
        ],
        config=types.GenerateContentConfig(tools=[dummy_tool]),
    )
    async for _ in llm.generate_content_async(synth_req, stream=False):
        pass
    assert captured_kwargs[-1]["reasoning_effort"] == "low"
    assert captured_kwargs[-1]["extra_body"]["thinking"] == {"type": "enabled", "budget_tokens": 512}

    # 2c. generate_a2ui subagent wrapper (_MeteredA2uiLlm) defaults to "none" and overrides main "low" without error
    a2ui_llm = _MeteredA2uiLlm(model="deepseek-v4.1-flash-1017", inner=llm)
    assert a2ui_llm.subagent_reasoning_effort == "none"
    async for _ in a2ui_llm.generate_content_async(synth_req, stream=False):
        pass
    assert captured_kwargs[-1]["reasoning_effort"] == "none"
    assert captured_kwargs[-1]["extra_body"]["thinking"] == {"type": "disabled"}

    # 3. Auto-fallback on HTTP 400 rejecting extra_body.thinking and reasoning_effort="none"
    fallback_attempts: list[dict[str, Any]] = []

    class _FakeBadRequest(Exception):
        def __init__(self, msg: str) -> None:
            super().__init__(msg)
            self.status_code = 400

    async def _rejecting_create(**kwargs: Any) -> Any:
        fallback_attempts.append(dict(kwargs))
        eb = kwargs.get("extra_body") or {}
        if "thinking" in eb:
            raise _FakeBadRequest("Unknown extra_body parameter: thinking is not permitted")
        if kwargs.get("reasoning_effort") == "none":
            raise _FakeBadRequest("Invalid reasoning_effort value 'none'; supported: low, medium, high")
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="ok", tool_calls=None, reasoning_content=None),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=3, total_tokens=13),
        )

    fb_base = "https://thinking-fallback-test.local/v1"
    _OPENAI_THINKING_FALLBACK_CACHE.pop((fb_base, "deepseek-v4.1-flash-1017"), None)
    fb_llm = resolve_adk_model(
        model_provider="openai_native",
        model_name="deepseek-v4.1-flash-1017",
        api_key="test-key",
        api_base=fb_base,
        model_config={"reasoning_effort": "low", "tool_turn_reasoning_effort": "none"},
        settings=settings,
    )
    object.__setattr__(
        fb_llm,
        "client",
        SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_rejecting_create))),
    )
    resps = [r async for r in fb_llm.generate_content_async(tool_req, stream=False)]
    assert len(resps) == 1
    assert len(fallback_attempts) == 3  # 1: extra_body+none -> 2: none -> 3: low
    assert fallback_attempts[-1]["reasoning_effort"] == "low"
    assert "extra_body" not in fallback_attempts[-1]

    # Cached flags apply immediately on next call (0 wasted 400 retries)
    fallback_attempts.clear()
    async for _ in fb_llm.generate_content_async(tool_req, stream=False):
        pass
    assert len(fallback_attempts) == 1
    assert fallback_attempts[0]["reasoning_effort"] == "low"

    # 4. Layer 3: Sanitizer with capabilities.reasoning.supported=True passes readable reasoning delta
    vis_san = AGUIEventSanitizer.from_agent_config({"capabilities": {"reasoning": {"supported": True}}})
    delta_evt = ReasoningMessageContentEvent(
        type=EventType.REASONING_MESSAGE_CONTENT, message_id="r1", delta="正在分析音色"
    )
    assert vis_san.process_event(delta_evt) == [delta_evt]


def test_repair_v1_wraps_flat_button_action_from_run_2c1a9f49() -> None:
    """Flat Button.action payload from Run 2c1a9f49 is wrapped into {'event': ...} and passes v1.0 schema."""
    from ag_ui_adk.a2ui_google_sdk import normalize_catalog_dict
    from saas_agent.agent_runtime.a2ui_service import classify_a2ui_errors

    cat = get_builtin_catalog("universal", "1.0").to_json()
    cat["protocolVersion"] = "1.0"
    vcat = normalize_catalog_dict(cat, default_catalog_id=cat["catalogId"])

    failing_args = {
        "surfaceId": "voice_direction_proposal",
        "components": [
            {"id": "root", "component": "Column", "children": ["title", "gen_all"]},
            {"id": "title", "component": "Text", "text": "配音方案 · drama-3"},
            {"id": "gen_lbl", "component": "Text", "text": "生成整段音频"},
            {
                "id": "gen_all",
                "component": "Button",
                "child": "gen_lbl",
                "action": {
                    "name": "generate_audio",
                    "context": {
                        "model": "drama-3",
                        "speakers": ["narrator_calm_male", "maid_wancui_young_f", "shen_qingci_cool_f"],
                        "segments": 8,
                    },
                },
            },
        ],
    }

    pre_check = validate_v1_components(
        components=failing_args["components"], data={}, catalog=vcat, validate_schema=True
    )
    assert pre_check["valid"] is False
    assert "invalid_action_schema" in classify_a2ui_errors(pre_check["errors"])

    repaired, actions = repair_v1_a2ui_args(failing_args, vcat)
    assert "wrapped_action_event" in actions
    gen_btn = next(c for c in repaired["components"] if c["id"] == "gen_all")
    assert gen_btn["action"] == {
        "event": {
            "name": "generate_audio",
            "context": {
                "model": "drama-3",
                "speakers": ["narrator_calm_male", "maid_wancui_young_f", "shen_qingci_cool_f"],
                "segments": 8,
            },
        }
    }

    post_check = validate_v1_components(
        components=repaired["components"], data={}, catalog=vcat, validate_schema=True
    )
    assert post_check["valid"] is True, post_check["errors"]


def test_subagent_conversation_keeps_parent_text_with_tool_call() -> None:
    """Text emitted alongside generate_a2ui in the same ADK event is preserved for the A2UI subagent."""
    user_evt = SimpleNamespace(
        partial=False,
        content=types.Content(role="user", parts=[types.Part.from_text(text="帮我配音")]),
        get_function_calls=lambda: [],
        get_function_responses=lambda: [],
    )
    tool_resp_evt = SimpleNamespace(
        partial=False,
        content=types.Content(
            role="user",
            parts=[types.Part.from_function_response(name="search_demo_items", response={"count": 1})],
        ),
        get_function_calls=lambda: [],
        get_function_responses=lambda: [SimpleNamespace(name="search_demo_items")],
    )
    parent_text_and_call_evt = SimpleNamespace(
        partial=False,
        content=types.Content(
            role="model",
            parts=[
                types.Part(text="internal thought", thought=True),
                types.Part.from_text(text="推荐音色 voice_id=5f341611fc1c4ffcbc3c1fb2d3728cfe"),
                types.Part.from_function_call(name="generate_a2ui", args={"intent": "create"}),
            ],
        ),
        get_function_calls=lambda: [SimpleNamespace(name="generate_a2ui")],
        get_function_responses=lambda: [],
    )
    partial_evt = SimpleNamespace(
        partial=True,
        content=types.Content(role="model", parts=[types.Part.from_text(text="partial")]),
    )

    extracted = SaasA2UISubAgentTool._extract_subagent_conversation(
        [user_evt, tool_resp_evt, parent_text_and_call_evt, partial_evt]
    )
    assert len(extracted) == 2
    assert extracted[0].parts[0].text == "帮我配音"
    assert extracted[1].role == "model"
    assert len(extracted[1].parts) == 1
    assert "5f341611fc1c4ffcbc3c1fb2d3728cfe" in extracted[1].parts[0].text
    assert "internal thought" not in extracted[1].parts[0].text


def test_extract_conversation_messages_attaches_reasoning_preserving_count() -> None:
    """History extraction attaches reasoning onto assistant turns without adding extra message items."""
    from saas_agent.api_gateway.routers.conversations import _extract_conversation_messages

    # 1. Thought parts in ADK events (invocation inv_1)
    events_with_thought = [
        SimpleNamespace(
            id="ev_u1",
            invocation_id="inv_1",
            author="user",
            partial=False,
            actions=None,
            content=types.Content(role="user", parts=[types.Part.from_text(text="Hello")]),
            get_function_calls=lambda: [],
            get_function_responses=lambda: [],
        ),
        SimpleNamespace(
            id="ev_a1",
            invocation_id="inv_1",
            author="demo_assistant",
            partial=False,
            actions=None,
            content=types.Content(
                role="model",
                parts=[
                    types.Part(text="Step 1: analyze user prompt", thought=True),
                    types.Part.from_text(text="Here is your voiceover plan."),
                ],
            ),
            get_function_calls=lambda: [],
            get_function_responses=lambda: [],
        ),
    ]
    msgs_from_parts = _extract_conversation_messages(events_with_thought)
    assert len(msgs_from_parts) == 2
    assert [m["role"] for m in msgs_from_parts] == ["user", "assistant"]
    assert msgs_from_parts[1]["reasoning"] == "Step 1: analyze user prompt"

    # 2. Fallback from RunEventModel reasoning_by_invocation when ADK events have no thought parts (Run 2c1a9f49 pattern)
    events_no_thought = [
        SimpleNamespace(
            id="ev_u1",
            invocation_id="e-inv-run1",
            author="user",
            partial=False,
            actions=None,
            content=types.Content(role="user", parts=[types.Part.from_text(text="脚本配音")]),
            get_function_calls=lambda: [],
            get_function_responses=lambda: [],
        ),
        SimpleNamespace(
            id="ev_tc1",
            invocation_id="e-inv-run1",
            author="demo_assistant",
            partial=False,
            actions=None,
            content=types.Content(
                role="model",
                parts=[types.Part.from_function_call(name="search_demo_items", args={"q": "少女"})],
            ),
            get_function_calls=lambda: [SimpleNamespace(id="call_1", name="search_demo_items", args={"q": "少女"})],
            get_function_responses=lambda: [],
        ),
        SimpleNamespace(
            id="ev_tr1",
            invocation_id="e-inv-run1",
            author="user",
            partial=False,
            actions=None,
            content=types.Content(
                role="user",
                parts=[types.Part.from_function_response(name="search_demo_items", response={"count": 1})],
            ),
            get_function_calls=lambda: [],
            get_function_responses=lambda: [SimpleNamespace(id="call_1", name="search_demo_items", response={"count": 1})],
        ),
        SimpleNamespace(
            id="ev_a2",
            invocation_id="e-inv-run1",
            author="demo_assistant",
            partial=False,
            actions=None,
            content=types.Content(role="model", parts=[types.Part.from_text(text="推荐少女音色")]),
            get_function_calls=lambda: [],
            get_function_responses=lambda: [],
        ),
    ]
    msgs_from_run_events = _extract_conversation_messages(
        events_no_thought,
        reasoning_by_invocation={"e-inv-run1": "Need to search young female voices first."},
    )
    assert len(msgs_from_run_events) == 4
    assert msgs_from_run_events[1]["reasoning"] == "Need to search young female voices first."
    assert "reasoning" not in msgs_from_run_events[3]  # attached once per invocation


class _ScriptedSubagentStreamLlm(BaseLlm):
    """Subagent LLM mock that executes per-call async generator scripts (including mid-stream errors)."""

    model: str = "fake-scripted-subagent"
    scripts: list[Any]
    recorded_requests: list[LlmRequest] = []

    async def generate_content_async(
        self,
        llm_request: LlmRequest,
        stream: bool = False,
    ) -> AsyncGenerator[LlmResponse, None]:
        del stream
        self.recorded_requests.append(llm_request)
        idx = min(len(self.recorded_requests) - 1, len(self.scripts) - 1)
        script = self.scripts[idx]
        async for item in script(llm_request):
            yield item


def _drain_queue(q: asyncio.Queue[Any]) -> list[Any]:
    out: list[Any] = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


def _assert_render_a2ui_tool_calls_balanced(events: list[Any]) -> None:
    starts = [
        e.tool_call_id
        for e in events
        if isinstance(e, ToolCallStartEvent) and e.tool_call_name == "render_a2ui"
    ]
    ends = [
        e.tool_call_id
        for e in events
        if isinstance(e, ToolCallEndEvent) and e.tool_call_id in starts
    ]
    assert len(starts) == len(ends)
    assert set(starts) == set(ends)


@pytest.mark.asyncio
async def test_a2ui_transient_midstream_api_error_retries_and_succeeds() -> None:
    """Run d99c65dc regression: transient mid-stream openai.APIError retries cleanly and succeeds."""
    req = httpx.Request("POST", "https://example.invalid/v1/chat/completions")

    async def _attempt_1_midstream_fail(_req: LlmRequest) -> AsyncGenerator[LlmResponse, None]:
        yield LlmResponse(
            partial=True,
            content=types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            id="fc_partial",
                            name="render_a2ui",
                            partial_args=None,
                            will_continue=True,
                        )
                    )
                ],
            ),
        )
        raise openai.APIError(
            "The service is temporarily unavailable. Please retry later.",
            request=req,
            body=None,
        )

    async def _attempt_2_ok(_req: LlmRequest) -> AsyncGenerator[LlmResponse, None]:
        yield _render_fc_response(
            components=[{"id": "root", "component": "Text", "text": "已恢复卡片"}]
        )

    llm = _ScriptedSubagentStreamLlm(scripts=[_attempt_1_midstream_fail, _attempt_2_ok])
    mgr = SaasA2uiSchemaManager(catalog="universal", protocol_version="1.0")
    q: asyncio.Queue[Any] = asyncio.Queue()
    run_tool = build_a2ui_subagent_tool(model=llm, schema_manager=mgr, max_attempts=3).for_run(q)
    run_tool._llm_retry_backoff_seconds = 0.0

    res = await run_tool.run_async(args={"intent": "create"}, tool_context=_FakeToolContext())
    assert "a2ui_operations" in res
    assert len(llm.recorded_requests) == 2

    # Transport/LLM error retry must NOT inject bogus validation error feedback into retry prompt
    retry_tail = "\n".join(
        p.text
        for p in (llm.recorded_requests[1].contents[-1].parts or [])
        if getattr(p, "text", None)
    )
    assert "Previous attempt failed A2UI validation" not in retry_tail

    events = _drain_queue(q)
    _assert_render_a2ui_tool_calls_balanced(events)
    assert any(
        isinstance(e, ActivitySnapshotEvent)
        and e.activity_type == "PROGRESS"
        and e.content.get("attempt") == 2
        and "上游服务波动" in str(e.content.get("message") or "")
        for e in events
    )


@pytest.mark.asyncio
async def test_a2ui_exhausted_transient_api_error_degrades_to_text_without_crashing() -> None:
    """Repeated transient openai.APIError exhausts attempts and degrades cleanly to text."""
    req = httpx.Request("POST", "https://example.invalid/v1/chat/completions")

    async def _always_unavailable(_req: LlmRequest) -> AsyncGenerator[LlmResponse, None]:
        raise openai.APIError(
            "The service is temporarily unavailable. Please retry later.",
            request=req,
            body=None,
        )
        yield  # pragma: no cover

    llm = _ScriptedSubagentStreamLlm(scripts=[_always_unavailable])
    mgr = SaasA2uiSchemaManager(catalog="universal", protocol_version="1.0")
    q: asyncio.Queue[Any] = asyncio.Queue()
    run_tool = build_a2ui_subagent_tool(model=llm, schema_manager=mgr, max_attempts=3).for_run(q)
    run_tool._llm_retry_backoff_seconds = 0.0

    res = await run_tool.run_async(args={"intent": "create"}, tool_context=_FakeToolContext())
    assert res["degraded_to_text"] is True
    assert res["code"] == "a2ui_llm_error"
    assert len(llm.recorded_requests) == 3
    assert len(res["attempts"]) == 3
    assert all(a["errors"][0]["code"] == "a2ui_llm_error" for a in res["attempts"])

    events = _drain_queue(q)
    _assert_render_a2ui_tool_calls_balanced(events)
    progress = [
        e for e in events if isinstance(e, ActivitySnapshotEvent) and e.activity_type == "PROGRESS"
    ]
    assert progress[-1].content["status"] == "degraded"


@pytest.mark.asyncio
async def test_a2ui_non_transient_400_error_degrades_immediately_without_retries() -> None:
    """Non-transient 4xx errors do not waste retries and degrade cleanly to text."""

    class _BadRequestError(Exception):
        def __init__(self, msg: str) -> None:
            super().__init__(msg)
            self.status_code = 400

    async def _bad_request(_req: LlmRequest) -> AsyncGenerator[LlmResponse, None]:
        raise _BadRequestError("Invalid schema parameter")
        yield  # pragma: no cover

    llm = _ScriptedSubagentStreamLlm(scripts=[_bad_request])
    mgr = SaasA2uiSchemaManager(catalog="universal", protocol_version="1.0")
    q: asyncio.Queue[Any] = asyncio.Queue()
    run_tool = build_a2ui_subagent_tool(model=llm, schema_manager=mgr, max_attempts=3).for_run(q)
    run_tool._llm_retry_backoff_seconds = 0.0

    res = await run_tool.run_async(args={"intent": "create"}, tool_context=_FakeToolContext())
    assert res["degraded_to_text"] is True
    assert res["code"] == "a2ui_llm_error"
    assert len(llm.recorded_requests) == 1
    _assert_render_a2ui_tool_calls_balanced(_drain_queue(q))


@pytest.mark.asyncio
async def test_a2ui_timeout_leaves_no_orphan_render_tool_call() -> None:
    """Timed-out direct_json attempts must never emit an unclosed TOOL_CALL_START(render_a2ui)."""
    slow_llm = _RecordingSubagentLlm(
        responses=[_render_fc_response(components=[{"id": "root", "component": "Text", "text": "late"}])],
        delay_seconds=0.5,
    )
    mgr = SaasA2uiSchemaManager(catalog="universal", protocol_version="1.0")
    q: asyncio.Queue[Any] = asyncio.Queue()
    run_tool = build_a2ui_subagent_tool(
        model=slow_llm,
        schema_manager=mgr,
        max_attempts=2,
        attempt_timeout_seconds=0.05,
        total_timeout_seconds=0.2,
    ).for_run(q)

    res = await run_tool.run_async(args={"intent": "create"}, tool_context=_FakeToolContext())
    assert res["degraded_to_text"] is True
    events = _drain_queue(q)
    render_starts = [
        e for e in events if isinstance(e, ToolCallStartEvent) and e.tool_call_name == "render_a2ui"
    ]
    assert render_starts == []


@pytest.mark.asyncio
async def test_a2ui_cancelled_error_propagates_without_swallowing() -> None:
    """asyncio.CancelledError must propagate instead of degrading."""

    async def _cancelled(_req: LlmRequest) -> AsyncGenerator[LlmResponse, None]:
        raise asyncio.CancelledError()
        yield  # pragma: no cover

    llm = _ScriptedSubagentStreamLlm(scripts=[_cancelled])
    mgr = SaasA2uiSchemaManager(catalog="universal", protocol_version="1.0")
    run_tool = build_a2ui_subagent_tool(model=llm, schema_manager=mgr, max_attempts=3).for_run(
        asyncio.Queue()
    )

    with pytest.raises(asyncio.CancelledError):
        await run_tool.run_async(args={"intent": "create"}, tool_context=_FakeToolContext())


@pytest.mark.asyncio
async def test_a2ui_express_mode_llm_error_degrades_to_text() -> None:
    """Express inference format also catches upstream LLM failures and degrades cleanly."""
    req = httpx.Request("POST", "https://example.invalid/v1/chat/completions")

    async def _express_fail(_req: LlmRequest) -> AsyncGenerator[LlmResponse, None]:
        raise openai.APIError(
            "The service is temporarily unavailable. Please retry later.",
            request=req,
            body=None,
        )
        yield  # pragma: no cover

    llm = _ScriptedSubagentStreamLlm(scripts=[_express_fail])
    mgr = SaasA2uiSchemaManager(catalog="universal", protocol_version="1.0", inference_format="express")
    q: asyncio.Queue[Any] = asyncio.Queue()
    run_tool = build_a2ui_subagent_tool(model=llm, schema_manager=mgr, max_attempts=2).for_run(q)

    res = await run_tool.run_async(args={"intent": "create"}, tool_context=_FakeToolContext())
    assert res["degraded_to_text"] is True
    assert res["code"] == "a2ui_llm_error"
    events = _drain_queue(q)
    progress = [
        e for e in events if isinstance(e, ActivitySnapshotEvent) and e.activity_type == "PROGRESS"
    ]
    assert progress and progress[-1].content["status"] == "degraded"

