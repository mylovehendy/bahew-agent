"""Vertical-slice seam tests across real ADK Runner, BaseLlmFlow, Sanitizer, Invariants & Golden Tape."""

from __future__ import annotations

from collections.abc import AsyncGenerator
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import uuid

from ag_ui.core import (
    ActivitySnapshotEvent,
    CustomEvent,
    EventType,
    RunAgentInput,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
    UserMessage,
)
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
import httpx
import pytest
from typing_extensions import override

from saas_agent.agent_runtime.openai_responses_adapter import SaasOpenAIResponsesLlm
from saas_agent.agent_runtime.runner_adapter import ADKRunnerAdapter
from saas_agent.agent_runtime.session_adapter import AppScopedSessionAdapter
from saas_agent.api_gateway.routers.usage import STREAM_INVARIANT_VIOLATIONS_TOTAL
from saas_agent.domain.models import AdkSessionBindingModel, AgentModel
from saas_agent.event_engine.invariants import RunStreamInvariantMonitor
from saas_agent.event_engine.sanitizer import AGUIEventSanitizer

_GOLDEN_TAPE_PATH = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "agui_golden_streams"
    / "openai_responses_native_tools.jsonl"
)


class _FakeAsyncStream:
    def __init__(self, events: list[Any]) -> None:
        self._events = events

    def __aiter__(self):
        self._iter = iter(self._events)
        return self

    async def __anext__(self) -> Any:
        try:
            return next(self._iter)
        except StopIteration as exc:
            raise StopAsyncIteration from exc


class _CaptureClient:
    def __init__(self, result: Any) -> None:
        self.calls: list[dict[str, Any]] = []
        self._result = result
        self.responses = SimpleNamespace(create=self._create)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if callable(self._result):
            return self._result(kwargs)
        return self._result


class _ScriptedBaseLlm(BaseLlm):
    """Minimal official BaseLlm subclass yielding scripted turns through real ADK BaseLlmFlow."""

    model: str = "gemini-2.5-pro"

    def __init__(self, turns: list[list[LlmResponse]], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._turns = list(turns)
        self._call_idx = 0

    @override
    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        del llm_request, stream
        idx = self._call_idx
        self._call_idx += 1
        batch = self._turns[idx] if idx < len(self._turns) else []
        for item in batch:
            yield item


def _event_signature(ev: dict[str, Any]) -> tuple[Any, ...]:
    ev_type = ev.get("type")
    if ev_type == "CUSTOM":
        name = ev.get("name")
        val = ev.get("value") if isinstance(ev.get("value"), dict) else {}
        return (ev_type, name, val.get("tool_type"), val.get("phase"))
    if ev_type == "ACTIVITY_SNAPSHOT":
        content = ev.get("content") if isinstance(ev.get("content"), dict) else {}
        return (
            ev_type,
            ev.get("activityType"),
            content.get("phase"),
            content.get("toolType"),
            content.get("toolPhase"),
        )
    return (ev_type,)


@pytest.mark.asyncio
async def test_backend_stream_matches_golden_native_tools_tape(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify real ADKRunnerAdapter + BaseLlmFlow + Sanitizer matches the shared 4-SDK golden tape."""
    app, _client = app_client
    app_id = uuid.uuid4()
    user_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    conv_id = uuid.uuid4()

    agent_model = AgentModel(
        id=agent_id,
        app_id=app_id,
        slug="native-golden-agent",
        name="Native Golden Agent",
        template_type="llm_assistant",
        system_instruction="Use web search and code interpreter.",
        model_provider="openai_responses",
        model_name="gpt-5",
        temperature=0.0,
        enabled_tools=["web_search", "code_interpreter"],
        mcp_servers=[],
        skills=[],
        plugins=[],
        memory_enabled=False,
        config={"enable_agui_frontend_tools": False},
    )
    runner_adapter: ADKRunnerAdapter = app.state.runner_adapter
    session_adapter: AppScopedSessionAdapter = app.state.session_adapter
    binding = AdkSessionBindingModel(
        app_id=app_id,
        user_id=user_id,
        conversation_id=conv_id,
        adk_app_name="app_golden_tape",
        adk_user_id="user_golden_tape",
        adk_session_id=f"sess_{uuid.uuid4().hex[:8]}",
    )
    await session_adapter.adk_db_service.create_session(
        app_name=binding.adk_app_name,
        user_id=binding.adk_user_id,
        session_id=binding.adk_session_id,
    )
    adk_agent = runner_adapter.build_adk_agent_tree(agent_model, api_key="sk-test")
    assert isinstance(adk_agent.model, SaasOpenAIResponsesLlm)

    stream_events = [
        {"type": "response.created", "response": {"id": "resp_golden_1", "model": "gpt-5"}},
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {"type": "web_search_call", "id": "ws_e2e_1", "status": "in_progress"},
        },
        {"type": "response.web_search_call.in_progress", "output_index": 0, "item_id": "ws_e2e_1"},
        {"type": "response.web_search_call.searching", "output_index": 0, "item_id": "ws_e2e_1"},
        {"type": "response.web_search_call.completed", "output_index": 0, "item_id": "ws_e2e_1"},
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {
                "type": "web_search_call",
                "id": "ws_e2e_1",
                "status": "completed",
                "action": {
                    "type": "search",
                    "query": "ADK streaming events",
                    "sources": [{"url": "https://google.github.io/adk-docs/", "title": "ADK Docs"}],
                },
            },
        },
        {
            "type": "response.code_interpreter_call.in_progress",
            "output_index": 1,
            "item_id": "ci_e2e_1",
        },
        {
            "type": "response.code_interpreter_call_code.delta",
            "output_index": 1,
            "item_id": "ci_e2e_1",
            "delta": "x = 1\n",
        },
        {
            "type": "response.code_interpreter_call_code.delta",
            "output_index": 1,
            "item_id": "ci_e2e_1",
            "delta": "print(x + 1)",
        },
        {
            "type": "response.code_interpreter_call.completed",
            "output_index": 1,
            "item_id": "ci_e2e_1",
        },
        {
            "type": "response.output_text.delta",
            "output_index": 2,
            "content_index": 0,
            "delta": "Here are the results.",
        },
        {
            "type": "response.output_text.annotation.added",
            "output_index": 2,
            "content_index": 0,
            "annotation_index": 0,
            "annotation": {
                "type": "url_citation",
                "url": "https://google.github.io/adk-docs/",
                "title": "ADK Docs",
            },
        },
        {
            "type": "response.completed",
            "response": {
                "id": "resp_golden_1",
                "model": "gpt-5",
                "status": "completed",
                "output": [
                    {
                        "type": "web_search_call",
                        "id": "ws_e2e_1",
                        "status": "completed",
                        "action": {
                            "type": "search",
                            "query": "ADK streaming events",
                            "sources": [
                                {"url": "https://google.github.io/adk-docs/", "title": "ADK Docs"}
                            ],
                        },
                    },
                    {
                        "type": "code_interpreter_call",
                        "id": "ci_e2e_1",
                        "status": "completed",
                        "code": "x = 1\nprint(x + 1)",
                        "outputs": [{"type": "logs", "logs": "2\n"}],
                    },
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "Here are the results.",
                                "annotations": [
                                    {
                                        "type": "url_citation",
                                        "url": "https://google.github.io/adk-docs/",
                                        "title": "ADK Docs",
                                    }
                                ],
                            }
                        ],
                    },
                ],
                "usage": {"input_tokens": 12, "output_tokens": 8, "total_tokens": 20},
            },
        },
    ]
    adk_agent.model.__dict__["_openai_client"] = _CaptureClient(_FakeAsyncStream(stream_events))

    sanitizer = AGUIEventSanitizer.from_agent_config(agent_model.config)
    monitor = RunStreamInvariantMonitor(run_id="run_golden_1", model_provider="openai_responses")
    run_input = RunAgentInput(
        thread_id=str(conv_id),
        run_id="run_golden_1",
        state={},
        messages=[UserMessage(id="m1", content="Search ADK docs")],
        tools=[],
        context=[],
        forwarded_props={},
    )
    emitted_dicts: list[dict[str, Any]] = []
    async for raw_ev in runner_adapter.run_agui_stream(
        agent_model=agent_model,
        session_binding=binding,
        run_input=run_input,
        api_key="sk-test",
    ):
        for safe_ev in sanitizer.process_event(raw_ev):
            monitor.observe(safe_ev)
            emitted_dicts.append(safe_ev.model_dump(mode="json", by_alias=True, exclude_none=True))

    assert monitor.finalize(llm_calls=1, total_tokens=20) == []

    golden_events = [
        json.loads(line)["event"]
        for line in _GOLDEN_TAPE_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    # Filter to contract events shared between backend run output and fixture tape
    # (golden tape also includes adk_tool_display_names to validate SDK reducer parity).
    golden_sigs = [
        _event_signature(e)
        for e in golden_events
        if not (e.get("type") == "CUSTOM" and e.get("name") == "adk_tool_display_names")
    ]
    actual_sigs = [
        _event_signature(e)
        for e in emitted_dicts
        if not (
            e.get("type") == "CUSTOM"
            and e.get("name") in ("provider_native_annotations", "provider_tool_usage", "adk_grounding_metadata", "adk_citation_metadata", "adk_code_execution", "adk_response_metadata")
        )
    ]
    assert actual_sigs == golden_sigs


@pytest.mark.asyncio
async def test_gemini_partial_args_grounding_and_code_execution_vertical_slice(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify Gemini partial grounding, code_execution, nested partial_args, and ADK 2.17 metadata through real Runner."""
    app, _client = app_client
    app_id = uuid.uuid4()
    user_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    conv_id = uuid.uuid4()

    def lookup_item(item: dict[str, Any]) -> dict[str, Any]:
        """Look up a nested item."""
        return {"found": True, "item": item}

    agent_model = AgentModel(
        id=agent_id,
        app_id=app_id,
        slug="gemini-slice-agent",
        name="Gemini Slice Agent",
        template_type="llm_assistant",
        system_instruction="Use tools and search.",
        model_provider="gemini",
        model_name="gemini-2.5-pro",
        temperature=0.0,
        enabled_tools=[],
        mcp_servers=[],
        skills=[],
        plugins=[],
        memory_enabled=False,
        config={"enable_agui_frontend_tools": False},
    )
    runner_adapter: ADKRunnerAdapter = app.state.runner_adapter
    session_adapter: AppScopedSessionAdapter = app.state.session_adapter
    binding = AdkSessionBindingModel(
        app_id=app_id,
        user_id=user_id,
        conversation_id=conv_id,
        adk_app_name="app_gemini_slice",
        adk_user_id="user_gemini_slice",
        adk_session_id=f"sess_{uuid.uuid4().hex[:8]}",
    )
    await session_adapter.adk_db_service.create_session(
        app_name=binding.adk_app_name,
        user_id=binding.adk_user_id,
        session_id=binding.adk_session_id,
    )

    turn1 = [
        LlmResponse(
            partial=True,
            grounding_metadata=types.GroundingMetadata(web_search_queries=["gemini adk"]),
            content=types.Content(
                role="model",
                parts=[
                    types.Part(
                        executable_code=types.ExecutableCode(
                            language=types.Language.PYTHON,
                            code="print(7)",
                        )
                    )
                ],
            ),
        ),
        LlmResponse(
            partial=True,
            grounding_metadata=types.GroundingMetadata(
                web_search_queries=["gemini adk"],
                grounding_chunks=[
                    types.GroundingChunk(
                        web=types.GroundingChunkWeb(uri="https://ai.google.dev/", title="Google AI")
                    )
                ],
            ),
            content=types.Content(
                role="model",
                parts=[
                    types.Part(
                        code_execution_result=types.CodeExecutionResult(
                            outcome=types.Outcome.OUTCOME_OK,
                            output="7\n",
                        )
                    )
                ],
            ),
        ),
        LlmResponse(
            partial=True,
            content=types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            id="fc_gem_1",
                            name="lookup_item",
                            partial_args=[
                                types.PartialArg(json_path="$.item.name", string_value="widget")
                            ],
                            will_continue=True,
                        )
                    )
                ],
            ),
        ),
        LlmResponse(
            partial=True,
            content=types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            id="fc_gem_1",
                            will_continue=False,
                        )
                    )
                ],
            ),
        ),
        LlmResponse(
            partial=False,
            content=types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            id="fc_gem_1",
                            name="lookup_item",
                            args={"item": {"name": "widget"}},
                        )
                    )
                ],
            ),
            grounding_metadata=types.GroundingMetadata(
                web_search_queries=["gemini adk"],
                grounding_chunks=[
                    types.GroundingChunk(
                        web=types.GroundingChunkWeb(uri="https://ai.google.dev/", title="Google AI")
                    )
                ],
            ),
            custom_metadata={
                "adk:tool_display_names": {"lookup_item": "Lookup Item"},
                "tenant_trace": "public-ok",
                "_adk_internal_secret": "must-be-stripped",
            },
        ),
    ]
    turn2 = [
        LlmResponse(
            partial=True,
            content=types.Content(role="model", parts=[types.Part.from_text(text="Done.")]),
        ),
        LlmResponse(
            partial=False,
            content=types.Content(role="model", parts=[types.Part.from_text(text="Done.")]),
            finish_reason=types.FinishReason.STOP,
        ),
    ]
    scripted_llm = _ScriptedBaseLlm(turns=[turn1, turn2], model="gemini-2.5-pro")

    original_builder = runner_adapter.build_adk_agent_tree

    def _patched_builder(*args: Any, **kwargs: Any) -> Any:
        tree = original_builder(*args, **kwargs)
        tree.model = scripted_llm
        tree.tools = [lookup_item]
        return tree

    runner_adapter.build_adk_agent_tree = _patched_builder  # type: ignore[method-assign]
    try:
        sanitizer = AGUIEventSanitizer.from_agent_config(agent_model.config)
        monitor = RunStreamInvariantMonitor(run_id="run_gem_1", model_provider="gemini")
        run_input = RunAgentInput(
            thread_id=str(conv_id),
            run_id="run_gem_1",
            state={},
            messages=[UserMessage(id="m1", content="Lookup widget")],
            tools=[],
            context=[],
            forwarded_props={},
        )
        events: list[Any] = []
        async for raw_ev in runner_adapter.run_agui_stream(
            agent_model=agent_model,
            session_binding=binding,
            run_input=run_input,
            api_key="sk-gem-test",
        ):
            for safe_ev in sanitizer.process_event(raw_ev):
                monitor.observe(safe_ev)
                events.append(safe_ev)
    finally:
        runner_adapter.build_adk_agent_tree = original_builder  # type: ignore[method-assign]

    assert monitor.finalize(llm_calls=2, total_tokens=40) == []

    first_text_idx = next(i for i, e in enumerate(events) if e.type == EventType.TEXT_MESSAGE_CONTENT)
    ws_progress = [
        (i, e.value)
        for i, e in enumerate(events)
        if e.type == EventType.CUSTOM
        and e.name == "provider_native_tool_progress"
        and e.value.get("tool_type") == "web_search"
    ]
    assert [v["phase"] for _, v in ws_progress] == ["searching", "completed"]
    assert all(i < first_text_idx for i, _ in ws_progress)

    code_progress = [
        (i, e.value)
        for i, e in enumerate(events)
        if e.type == EventType.CUSTOM
        and e.name == "provider_native_tool_progress"
        and e.value.get("tool_type") == "code_interpreter"
    ]
    assert [v["phase"] for _, v in code_progress] == ["code_done", "completed"]
    assert all(i < first_text_idx for i, _ in code_progress)

    assert any(
        e.type == EventType.ACTIVITY_SNAPSHOT
        and e.activity_type == "PROGRESS"
        and e.content.get("phase") == "provider_native_tool"
        and e.content.get("toolType") == "web_search"
        for e in events
    )

    tc_starts = [e for e in events if e.type == EventType.TOOL_CALL_START and e.tool_call_name == "lookup_item"]
    tc_args = "".join(
        e.delta for e in events if e.type == EventType.TOOL_CALL_ARGS and e.tool_call_id == tc_starts[0].tool_call_id
    )
    assert len(tc_starts) == 1
    assert json.loads(tc_args) == {"item": {"name": "widget"}}

    display_ev = next(
        e for e in events if e.type == EventType.CUSTOM and e.name == "adk_tool_display_names"
    )
    assert display_ev.value["tool_display_names"]["lookup_item"] == "Lookup Item"

    custom_meta_ev = next(
        e for e in events if e.type == EventType.CUSTOM and e.name == "adk_custom_metadata"
    )
    assert custom_meta_ev.value["metadata"].get("tenant_trace") == "public-ok"
    assert "_adk_internal_secret" not in custom_meta_ev.value["metadata"]


@pytest.mark.asyncio
async def test_openai_chat_reasoning_and_streaming_tool_calls_vertical_slice(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify SaasOpenAILlm reasoning deltas + streaming tool calls cross real Runner & Sanitizer cleanly."""
    app, _client = app_client
    app_id = uuid.uuid4()
    user_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    conv_id = uuid.uuid4()

    def get_status() -> dict[str, str]:
        """Return status."""
        return {"status": "ok"}

    agent_model = AgentModel(
        id=agent_id,
        app_id=app_id,
        slug="oai-chat-slice-agent",
        name="OpenAI Chat Slice Agent",
        template_type="llm_assistant",
        system_instruction="Check status.",
        model_provider="openai_native",
        model_name="gpt-4.1",
        temperature=0.0,
        enabled_tools=[],
        mcp_servers=[],
        skills=[],
        plugins=[],
        memory_enabled=False,
        config={
            "enable_agui_frontend_tools": False,
            "capabilities": {"reasoning": {"supported": True}},
        },
    )
    runner_adapter: ADKRunnerAdapter = app.state.runner_adapter
    session_adapter: AppScopedSessionAdapter = app.state.session_adapter
    binding = AdkSessionBindingModel(
        app_id=app_id,
        user_id=user_id,
        conversation_id=conv_id,
        adk_app_name="app_oai_chat_slice",
        adk_user_id="user_oai_chat_slice",
        adk_session_id=f"sess_{uuid.uuid4().hex[:8]}",
    )
    await session_adapter.adk_db_service.create_session(
        app_name=binding.adk_app_name,
        user_id=binding.adk_user_id,
        session_id=binding.adk_session_id,
    )
    adk_agent = runner_adapter.build_adk_agent_tree(agent_model, api_key="sk-test")
    adk_agent.tools = [get_status]

    call_count = 0

    def _next_stream(_kwargs: dict[str, Any]) -> _FakeAsyncStream:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return _FakeAsyncStream(
                [
                    SimpleNamespace(
                        choices=[SimpleNamespace(delta=SimpleNamespace(reasoning_content="Checking...", content=None, tool_calls=None), finish_reason=None)],
                        usage=None,
                    ),
                    SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                delta=SimpleNamespace(
                                    reasoning_content=None,
                                    content=None,
                                    tool_calls=[
                                        SimpleNamespace(
                                            index=0,
                                            id="call_chat_1",
                                            function=SimpleNamespace(name="get_status", arguments="{"),
                                        )
                                    ],
                                ),
                                finish_reason=None,
                            )
                        ],
                        usage=None,
                    ),
                    SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                delta=SimpleNamespace(
                                    reasoning_content=None,
                                    content=None,
                                    tool_calls=[
                                        SimpleNamespace(
                                            index=0,
                                            id=None,
                                            function=SimpleNamespace(name=None, arguments="}"),
                                        )
                                    ],
                                ),
                                finish_reason="tool_calls",
                            )
                        ],
                        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                    ),
                ]
            )
        return _FakeAsyncStream(
            [
                SimpleNamespace(
                    choices=[SimpleNamespace(delta=SimpleNamespace(reasoning_content=None, content="All good.", tool_calls=None), finish_reason="stop")],
                    usage=SimpleNamespace(prompt_tokens=12, completion_tokens=4, total_tokens=16),
                )
            ]
        )

    adk_agent.model.__dict__["_openai_client"] = _CaptureClient(_next_stream)

    for expose_reasoning in (True, False):
        cfg = dict(agent_model.config)
        cfg["capabilities"] = {"reasoning": {"supported": expose_reasoning}}
        sanitizer = AGUIEventSanitizer.from_agent_config(cfg)
        monitor = RunStreamInvariantMonitor(run_id=f"run_chat_{expose_reasoning}", model_provider="openai_native")
        call_count = 0
        run_input = RunAgentInput(
            thread_id=str(conv_id),
            run_id=f"run_chat_{expose_reasoning}",
            state={},
            messages=[UserMessage(id=f"m_{expose_reasoning}", content="Status?")],
            tools=[],
            context=[],
            forwarded_props={},
        )
        events: list[Any] = []
        async for raw_ev in runner_adapter.run_agui_stream(
            agent_model=agent_model,
            session_binding=binding,
            run_input=run_input,
            api_key="sk-test",
        ):
            for safe_ev in sanitizer.process_event(raw_ev):
                monitor.observe(safe_ev)
                events.append(safe_ev)

        assert monitor.finalize(llm_calls=2, total_tokens=31) == []
        tc_idx = next(i for i, e in enumerate(events) if e.type == EventType.TOOL_CALL_START)
        txt_idx = next(i for i, e in enumerate(events) if e.type == EventType.TEXT_MESSAGE_CONTENT)
        if expose_reasoning:
            r_idx = next(i for i, e in enumerate(events) if e.type == EventType.REASONING_MESSAGE_CONTENT)
            assert r_idx < tc_idx < txt_idx
        else:
            step_idx = next(
                i for i, e in enumerate(events) if e.type == EventType.STEP_STARTED and e.step_name == "thinking"
            )
            assert not any(e.type == EventType.REASONING_MESSAGE_CONTENT for e in events)
            assert step_idx < tc_idx < txt_idx


def test_runtime_stream_invariant_monitor_detects_silent_regressions() -> None:
    """Verify RunStreamInvariantMonitor catches all 5 silent anomalies and increments Prometheus counters."""
    # Clean run
    clean = RunStreamInvariantMonitor(run_id="r_clean", model_provider="openai_responses", started_mono=10.0)
    clean.observe(
        ActivitySnapshotEvent(
            message_id="p1",
            activity_type="PROGRESS",
            content={"phase": "provider_native_tool"},
        ),
        now_mono=10.2,
    )
    clean.observe(
        CustomEvent(
            name="provider_native_tool_progress",
            value={"tool_type": "web_search", "phase": "searching"},
        ),
        now_mono=10.3,
    )
    clean.observe(ToolCallStartEvent(tool_call_id="tc1", tool_call_name="foo"), now_mono=10.4)
    clean.observe(ToolCallEndEvent(tool_call_id="tc1"), now_mono=10.5)
    clean.observe(TextMessageStartEvent(message_id="m1", role="assistant"), now_mono=10.6)
    clean.observe(TextMessageContentEvent(message_id="m1", delta="hi"), now_mono=10.7)
    clean.observe(TextMessageEndEvent(message_id="m1"), now_mono=10.8)
    clean.observe(
        CustomEvent(
            name="provider_native_tool_result",
            value={"tool_type": "web_search", "status": "completed"},
        ),
        now_mono=10.9,
    )
    assert clean.finalize(llm_calls=1, total_tokens=20) == []

    # Violating run triggers all 5 invariants
    before = {
        inv: STREAM_INVARIANT_VIOLATIONS_TOTAL.labels(
            model_provider="test_inv_provider",
            invariant=inv,
        )._value.get()
        for inv in (
            "native_tool_missing_progress",
            "unbalanced_tool_calls",
            "unbalanced_text_messages",
            "zero_tokens_with_llm_calls",
            "slow_first_event_without_progress",
        )
    }

    bad = RunStreamInvariantMonitor(
        run_id="r_bad",
        model_provider="test_inv_provider",
        started_mono=100.0,
        slow_start_threshold_seconds=5.0,
    )
    # Annotation progress should NOT satisfy native_tool_missing_progress
    bad.observe(
        CustomEvent(
            name="provider_native_tool_progress",
            value={"tool_type": "annotation", "phase": "added"},
        ),
        now_mono=106.0,
    )
    bad.observe(TextMessageStartEvent(message_id="m1", role="assistant"), now_mono=106.1)
    bad.observe(TextMessageContentEvent(message_id="m1", delta="late"), now_mono=106.2)
    bad.observe(ToolCallStartEvent(tool_call_id="tc_open", tool_call_name="ping"), now_mono=106.3)
    bad.observe(
        CustomEvent(
            name="provider_native_tool_result",
            value={"tool_type": "web_search", "status": "completed"},
        ),
        now_mono=106.4,
    )

    violations = bad.finalize(llm_calls=1, total_tokens=0)
    assert set(violations) == set(before.keys())
    for inv, prev_val in before.items():
        cur_val = STREAM_INVARIANT_VIOLATIONS_TOTAL.labels(
            model_provider="test_inv_provider",
            invariant=inv,
        )._value.get()
        assert cur_val == prev_val + 1

    # Cancelled/error runs skip completion-dependent invariant noise
    assert bad.finalize(llm_calls=1, total_tokens=0, is_cancelled_or_error=True) == []
