"""Tests for OpenAI Responses API Provider Native Tools, Citations, Streaming & AG-UI Bridge."""

from __future__ import annotations

import base64
from types import SimpleNamespace
from typing import Any
import uuid

from ag_ui.core import EventType, RunAgentInput, UserMessage
from google.adk import Runner
from google.adk.agents import LlmAgent
from google.adk.apps import App
from google.adk.models.llm_request import LlmRequest
from google.adk.sessions import InMemorySessionService
from google.adk.tools.google_search_tool import GoogleSearchTool
from google.genai import types
import httpx
import pytest
from pydantic import BaseModel

from saas_agent.agent_runtime.builtin_tools import (
    resolve_builtin_tools,
    resolve_configured_tools,
)
from saas_agent.agent_runtime.mcp_skills import resolve_skills_and_mcp_tools
from saas_agent.agent_runtime.model_router import resolve_adk_model
from saas_agent.agent_runtime.openai_responses_adapter import SaasOpenAIResponsesLlm
from saas_agent.agent_runtime.plugins import (
    AppToolPolicyPlugin,
    TokenUsageTotals,
    UsageMeteringPlugin,
)
from saas_agent.agent_runtime.provider_tools import (
    ProviderNativeTool,
    get_request_provider_tools,
)
from saas_agent.agent_runtime.runner_adapter import (
    ADKRunnerAdapter,
    _extract_adk_supplemental_agui_events,
)
from saas_agent.agent_runtime.session_adapter import AppScopedSessionAdapter
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError
from saas_agent.domain.models import AdkSessionBindingModel, AgentModel


class _FakeAsyncStream:
    def __init__(self, events: list[dict[str, Any]]) -> None:
        self._events = events

    def __aiter__(self):
        self._iter = iter(self._events)
        return self

    async def __anext__(self) -> dict[str, Any]:
        try:
            return next(self._iter)
        except StopIteration as exc:
            raise StopAsyncIteration from exc


class _CaptureResponsesClient:
    def __init__(self, result: Any) -> None:
        self.calls: list[dict[str, Any]] = []
        self._result = result
        self.responses = SimpleNamespace(create=self._create)

    async def _create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if callable(self._result):
            return self._result(kwargs)
        return self._result


class _AnswerSchema(BaseModel):
    summary: str
    confidence: float


def test_provider_tool_routing_and_validation() -> None:
    """Verify web_search / code_interpreter / file_search / remote_mcp routing and validation."""
    oai_tools = resolve_builtin_tools(
        ["web_search", "code_interpreter", "calculate_math"],
        model_provider="openai_responses",
    )
    assert isinstance(oai_tools[0], ProviderNativeTool)
    assert oai_tools[0].capability == "web_search"
    assert isinstance(oai_tools[1], ProviderNativeTool)
    assert oai_tools[1].capability == "code_interpreter"
    assert callable(oai_tools[2])

    gem_tools = resolve_builtin_tools(["web_search"], model_provider="gemini")
    assert isinstance(gem_tools[0], GoogleSearchTool)
    assert gem_tools[0].bypass_multi_tools_limit is False

    gem_multi = resolve_builtin_tools(["web_search", "calculate_math"], model_provider="gemini")
    assert isinstance(gem_multi[0], GoogleSearchTool)
    assert gem_multi[0].bypass_multi_tools_limit is True
    assert callable(gem_multi[1])

    with pytest.raises(DomainError, match="not supported"):
        resolve_builtin_tools(["web_search"], model_provider="anthropic_native")

    cfg_tools = resolve_configured_tools(
        {
            "provider_tools": [
                {"type": "web_search", "search_context_size": "high"},
                {"type": "file_search", "vector_store_ids": ["vs_123"]},
                {"type": "custom", "tool": {"type": "local_shell"}},
            ],
            "code_executor": "built_in",
        },
        model_provider="openai_responses",
    )
    caps = [t.capability for t in cfg_tools if isinstance(t, ProviderNativeTool)]
    assert caps == ["web_search", "file_search", "custom", "code_interpreter"]

    with pytest.raises(DomainError, match="vector_store_ids"):
        resolve_configured_tools(
            {"provider_tools": [{"type": "file_search"}]},
            model_provider="openai_responses",
        )

    mcp_tools = resolve_skills_and_mcp_tools(
        [],
        [
            {
                "transport": "provider_remote",
                "server_label": "deepwiki",
                "server_url": "https://mcp.deepwiki.com/mcp",
                "require_approval": "always",
            }
        ],
        model_provider="openai_responses",
    )
    assert len(mcp_tools) == 1
    assert isinstance(mcp_tools[0], ProviderNativeTool)
    assert mcp_tools[0].capability == "remote_mcp"
    assert mcp_tools[0].spec["server_label"] == "deepwiki"

    with pytest.raises(DomainError, match="openai_responses"):
        resolve_skills_and_mcp_tools(
            [],
            [{"transport": "provider_remote", "server_label": "dw", "server_url": "https://mcp.deepwiki.com/mcp"}],
            model_provider="gemini",
        )


@pytest.mark.asyncio
async def test_llm_agent_merges_adk_function_tools_provider_tools_extra_args_and_output_schema() -> None:
    """Verify full LlmAgent -> LlmRequest -> SaasOpenAIResponsesLlm merges all tools and respects output_schema."""
    llm = resolve_adk_model(
        model_provider="openai_responses",
        model_name="gpt-5",
        api_key="sk-test-oai",
        model_config={
            "extra_request_args": {
                "tools": [{"type": "image_generation", "quality": "high"}]
            }
        },
    )
    assert isinstance(llm, SaasOpenAIResponsesLlm)
    assert llm.capabilities.output_schema_and_tools is True

    fake_resp = {
        "id": "resp_merged_1",
        "model": "gpt-5",
        "status": "completed",
        "output": [
            {
                "type": "web_search_call",
                "id": "ws_1",
                "status": "completed",
                "action": {"type": "search", "query": "OpenAI Responses API"},
            },
            {
                "type": "message",
                "role": "assistant",
                "content": [
                    {
                        "type": "output_text",
                        "text": '{"summary": "Verified", "confidence": 0.99}',
                        "annotations": [
                            {
                                "type": "url_citation",
                                "url": "https://platform.openai.com/docs/api-reference/responses",
                                "title": "Responses API",
                                "start_index": 13,
                                "end_index": 21,
                            }
                        ],
                    }
                ],
            },
        ],
        "usage": {
            "input_tokens": 20,
            "output_tokens": 15,
            "total_tokens": 35,
            "input_tokens_details": {"cached_tokens": 5},
            "output_tokens_details": {"reasoning_tokens": 6},
        },
    }
    capture = _CaptureResponsesClient(fake_resp)
    llm.__dict__["_openai_client"] = capture

    def get_weather(city: str) -> dict[str, str]:
        """Get current weather."""
        return {"city": city, "weather": "sunny"}

    native_tools = resolve_configured_tools(
        {
            "provider_tools": [
                {"type": "web_search", "search_context_size": "medium"},
                {"type": "file_search", "vector_store_ids": ["vs_abc"]},
                {
                    "type": "remote_mcp",
                    "server_label": "docs",
                    "server_url": "https://mcp.example.com/mcp",
                },
            ],
            "code_executor": "built_in",
        },
        model_provider="openai_responses",
    )

    agent = LlmAgent(
        name="merged_agent",
        model=llm,
        instruction="Answer with sources.",
        tools=[get_weather, *native_tools],
        output_schema=_AnswerSchema,
    )
    usage_totals = TokenUsageTotals()
    usage_plugin = UsageMeteringPlugin(totals=usage_totals)
    session_service = InMemorySessionService()
    await session_service.create_session(app_name="test_app", user_id="u1", session_id="s1")
    runner = Runner(
        app=App(name="test_app", root_agent=agent, plugins=[usage_plugin]),
        session_service=session_service,
    )

    events = [
        ev
        async for ev in runner.run_async(
            user_id="u1",
            session_id="s1",
            new_message=types.Content(
                role="user",
                parts=[types.Part.from_text(text="Summarize OpenAI Responses API.")],
            ),
        )
    ]

    assert len(capture.calls) == 1
    sent = capture.calls[0]
    sent_types = [t["type"] for t in sent["tools"]]
    assert "function" in sent_types
    assert "web_search" in sent_types
    assert "file_search" in sent_types
    assert "mcp" in sent_types
    assert "code_interpreter" in sent_types
    assert "image_generation" in sent_types

    fn_names = [t["name"] for t in sent["tools"] if t["type"] == "function"]
    assert fn_names == ["get_weather"]
    assert "set_model_response" not in fn_names
    assert sent["text"]["format"]["type"] == "json_schema"

    final_ev = events[-1]
    assert final_ev.grounding_metadata is not None
    assert final_ev.grounding_metadata.web_search_queries == ["OpenAI Responses API"]
    assert final_ev.grounding_metadata.grounding_chunks[0].web.uri == (
        "https://platform.openai.com/docs/api-reference/responses"
    )
    assert final_ev.citation_metadata is not None
    assert final_ev.citation_metadata.citations[0].title == "Responses API"

    # UsageMeteringPlugin must NOT double count reasoning tokens (6) into completion_tokens (15).
    assert usage_totals.prompt_tokens == 20
    assert usage_totals.completion_tokens == 15
    assert usage_totals.total_tokens == 35
    assert usage_totals.provider_tool_usage == {"web_search_calls": 1}


@pytest.mark.asyncio
async def test_streaming_and_nonstreaming_parse_all_native_items_and_citations() -> None:
    """Verify streaming SSE native tool events, code_interpreter artifacts, file_search, MCP, and annotations."""
    png_bytes = b"\x89PNG\r\n\x1a\nfake"
    png_b64 = base64.b64encode(png_bytes).decode("ascii")

    stream_events = [
        {
            "type": "response.created",
            "response": {"id": "resp_s1", "model": "gpt-5"},
        },
        {
            "type": "response.web_search_call.in_progress",
            "output_index": 0,
            "item_id": "ws_s1",
        },
        {
            "type": "response.web_search_call.searching",
            "output_index": 0,
            "item_id": "ws_s1",
        },
        {
            "type": "response.web_search_call.completed",
            "output_index": 0,
            "item_id": "ws_s1",
        },
        {
            "type": "response.code_interpreter_call.in_progress",
            "output_index": 1,
            "item_id": "ci_s1",
        },
        {
            "type": "response.code_interpreter_call_code.delta",
            "output_index": 1,
            "item_id": "ci_s1",
            "delta": "print(6*7)",
        },
        {
            "type": "response.code_interpreter_call.completed",
            "output_index": 1,
            "item_id": "ci_s1",
        },
        {
            "type": "response.file_search_call.completed",
            "output_index": 2,
            "item_id": "fs_s1",
        },
        {
            "type": "response.mcp_call.completed",
            "output_index": 3,
            "item_id": "mcp_s1",
        },
        {
            "type": "response.output_text.delta",
            "output_index": 4,
            "content_index": 0,
            "delta": "Result is 42.",
        },
        {
            "type": "response.output_text.annotation.added",
            "output_index": 4,
            "content_index": 0,
            "annotation_index": 0,
            "annotation": {
                "type": "file_citation",
                "file_id": "file-123",
                "filename": "report.pdf",
                "index": 12,
            },
        },
        {
            "type": "response.completed",
            "response": {
                "id": "resp_s1",
                "model": "gpt-5",
                "status": "completed",
                "output": [
                    {
                        "type": "web_search_call",
                        "id": "ws_s1",
                        "status": "completed",
                        "action": {
                            "type": "search",
                            "query": "meaning of life",
                            "sources": [{"url": "https://example.org/42", "title": "42"}],
                        },
                    },
                    {
                        "type": "code_interpreter_call",
                        "id": "ci_s1",
                        "status": "completed",
                        "container_id": "cntr_1",
                        "code": "print(6*7)",
                        "outputs": [
                            {"type": "logs", "logs": "42\n"},
                            {"type": "image", "url": f"data:image/png;base64,{png_b64}"},
                        ],
                    },
                    {
                        "type": "file_search_call",
                        "id": "fs_s1",
                        "status": "completed",
                        "queries": ["forty two"],
                        "results": [
                            {
                                "file_id": "file-123",
                                "filename": "report.pdf",
                                "score": 0.91,
                                "text": "The answer is 42.",
                            }
                        ],
                    },
                    {
                        "type": "mcp_call",
                        "id": "mcp_s1",
                        "server_label": "deepwiki",
                        "name": "ask_question",
                        "arguments": '{"q":"42"}',
                        "output": "DeepWiki confirms 42.",
                        "status": "completed",
                    },
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "Result is 42.",
                                "annotations": [
                                    {
                                        "type": "file_citation",
                                        "file_id": "file-123",
                                        "filename": "report.pdf",
                                        "index": 12,
                                    }
                                ],
                            }
                        ],
                    },
                ],
                "usage": {"input_tokens": 30, "output_tokens": 12, "total_tokens": 42},
            },
        },
    ]

    llm = SaasOpenAIResponsesLlm(model="gpt-5", api_key="sk-test")
    llm.__dict__["_openai_client"] = _CaptureResponsesClient(_FakeAsyncStream(stream_events))

    req = LlmRequest(
        contents=[types.Content(role="user", parts=[types.Part.from_text(text="Go")])]
    )
    yielded = [item async for item in llm.generate_content_async(req, stream=True)]

    partials = [r for r in yielded if r.partial]
    stream_phases = [
        (
            r.custom_metadata["provider_native_stream_event"]["tool_type"],
            r.custom_metadata["provider_native_stream_event"]["phase"],
        )
        for r in partials
        if r.custom_metadata and "provider_native_stream_event" in r.custom_metadata
    ]
    assert ("web_search", "in_progress") in stream_phases
    assert ("web_search", "searching") in stream_phases
    assert ("web_search", "completed") in stream_phases
    assert ("code_interpreter", "code_delta") in stream_phases
    assert ("file_search", "completed") in stream_phases
    assert ("remote_mcp", "completed") in stream_phases
    assert ("annotation", "added") in stream_phases

    final = yielded[-1]
    assert final.partial is False
    assert final.usage_metadata is not None
    assert final.usage_metadata.total_token_count == 42

    parts = final.content.parts
    assert any(p.executable_code and p.executable_code.code == "print(6*7)" for p in parts)
    assert any(
        p.code_execution_result and p.code_execution_result.output == "42\n"
        for p in parts
    )
    assert any(p.inline_data and p.inline_data.data == png_bytes for p in parts)
    assert any(p.text == "Result is 42." for p in parts)

    assert final.grounding_metadata is not None
    assert final.grounding_metadata.web_search_queries == ["meaning of life"]
    assert len(final.grounding_metadata.grounding_chunks) == 2
    assert final.citation_metadata is not None
    assert final.citation_metadata.citations[0].title == "report.pdf"

    assert final.custom_metadata["provider_tool_usage"] == {
        "web_search_calls": 1,
        "file_search_calls": 1,
        "code_interpreter_calls": 1,
        "remote_mcp_calls": 1,
        "code_interpreter_containers": ["cntr_1"],
    }

    sup_events = _extract_adk_supplemental_agui_events(
        SimpleNamespace(
            partial=False,
            author="agent",
            grounding_metadata=final.grounding_metadata,
            citation_metadata=final.citation_metadata,
            actions=None,
            content=final.content,
            custom_metadata=final.custom_metadata,
        )
    )
    sup_names = {e.name for e in sup_events}
    assert {
        "adk_grounding_metadata",
        "adk_citation_metadata",
        "adk_code_execution",
        "adk_model_artifact",
        "provider_native_tool_result",
        "provider_native_annotations",
        "provider_tool_usage",
    } <= sup_names


@pytest.mark.asyncio
async def test_mcp_approval_request_interrupt_and_input_replay(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify mcp_approval_request surfaces AG-UI Interrupt and replays mcp_approval_response."""
    app, client = app_client
    app_id = uuid.uuid4()
    user_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    conv_id = uuid.uuid4()

    agent_model = AgentModel(
        id=agent_id,
        app_id=app_id,
        slug="mcp-approval-agent",
        name="MCP Approval Agent",
        template_type="llm_assistant",
        system_instruction="Use remote MCP.",
        model_provider="openai_responses",
        model_name="gpt-5",
        temperature=0.2,
        enabled_tools=[],
        mcp_servers=[
            {
                "transport": "provider_remote",
                "server_label": "deepwiki",
                "server_url": "https://mcp.deepwiki.com/mcp",
                "require_approval": "always",
            }
        ],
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
        adk_app_name="app_mcp_test",
        adk_user_id="user_mcp_test",
        adk_session_id=f"sess_{uuid.uuid4().hex[:8]}",
    )
    await session_adapter.adk_db_service.create_session(
        app_name=binding.adk_app_name,
        user_id=binding.adk_user_id,
        session_id=binding.adk_session_id,
    )

    adk_agent = runner_adapter.build_adk_agent_tree(agent_model, api_key="sk-test")
    assert isinstance(adk_agent.model, SaasOpenAIResponsesLlm)

    approval_stream = _FakeAsyncStream(
        [
            {
                "type": "response.created",
                "response": {"id": "resp_mcpr", "model": "gpt-5"},
            },
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "mcp_approval_request",
                    "id": "mcpr_1",
                    "server_label": "deepwiki",
                    "name": "read_wiki",
                    "arguments": '{"repo":"google/adk-python"}',
                },
            },
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_mcpr",
                    "model": "gpt-5",
                    "status": "completed",
                    "output": [
                        {
                            "type": "mcp_approval_request",
                            "id": "mcpr_1",
                            "server_label": "deepwiki",
                            "name": "read_wiki",
                            "arguments": '{"repo":"google/adk-python"}',
                        }
                    ],
                },
            },
        ]
    )
    capture = _CaptureResponsesClient(approval_stream)
    adk_agent.model.__dict__["_openai_client"] = capture

    run_input = RunAgentInput(
        thread_id=str(conv_id),
        run_id=str(uuid.uuid4()),
        state={},
        messages=[UserMessage(id="m1", content="Check deepwiki")],
        tools=[],
        context=[],
        forwarded_props={},
    )
    agui_events = [
        ev
        async for ev in runner_adapter.run_agui_stream(
            agent_model=agent_model,
            session_binding=binding,
            run_input=run_input,
            api_key="sk-test",
        )
    ]
    custom_evts = [e for e in agui_events if e.type == EventType.CUSTOM]
    assert any(
        e.name == "provider_native_tool_result"
        and e.value.get("tool_type") == "mcp_approval_request"
        and e.value.get("approval_request_id") == "mcpr_1"
        for e in custom_evts
    )
    fin = agui_events[-1]
    assert fin.type == EventType.RUN_FINISHED
    assert fin.outcome is not None
    assert fin.outcome.type == "interrupt"
    assert fin.outcome.interrupts[0].reason == "mcp_approval"
    assert fin.outcome.interrupts[0].id == "mcpr_1"

    # Also verify _get_response_input serializes openai_mcp_approval FunctionResponse cleanly
    llm_req = LlmRequest(
        contents=[
            types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            id="mcpr_1",
                            name="openai_mcp_approval",
                            response={"approval_request_id": "mcpr_1", "approve": True},
                        )
                    )
                ],
            )
        ]
    )
    replayed_items = adk_agent.model._get_response_input(llm_req)
    assert replayed_items == [
        {
            "type": "mcp_approval_response",
            "approval_request_id": "mcpr_1",
            "approve": True,
        }
    ]


@pytest.mark.asyncio
async def test_tenant_tool_policy_plugin_and_agent_capabilities_endpoint(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify AppToolPolicyPlugin enforces allow/block on ProviderNativeTool and /capabilities exposes native capabilities."""
    app, client = app_client

    # 1. Policy plugin blocks provider native tool before hitting OpenAI
    llm = SaasOpenAIResponsesLlm(model="gpt-5", api_key="sk-test")
    capture = _CaptureResponsesClient(
        {"id": "resp_should_not_run", "model": "gpt-5", "status": "completed", "output": []}
    )
    llm.__dict__["_openai_client"] = capture
    tools = resolve_configured_tools(
        {"provider_tools": [{"type": "web_search"}]},
        model_provider="openai_responses",
    )
    agent = LlmAgent(name="policy_agent", model=llm, instruction="Hi", tools=tools)
    session_service = InMemorySessionService()
    await session_service.create_session(app_name="pol_app", user_id="u1", session_id="s1")
    runner = Runner(
        app=App(
            name="pol_app",
            root_agent=agent,
            plugins=[AppToolPolicyPlugin(blocked_tools=["web_search"])],
        ),
        session_service=session_service,
    )
    policy_events = [
        ev
        async for ev in runner.run_async(
            user_id="u1",
            session_id="s1",
            new_message=types.Content(role="user", parts=[types.Part.from_text(text="search")]),
        )
    ]
    assert len(capture.calls) == 0
    assert any(
        getattr(ev, "error_code", None) == "TOOL_PERMISSION_DENIED"
        and "AppToolPolicyPlugin" in str(getattr(ev, "error_message", ""))
        for ev in policy_events
    )

    # 2. Verify /v1/agents/{id}/capabilities reports provider_native_capabilities
    t_resp = await client.post("/v1/apps", json={"slug": "native-caps", "name": "Native Caps"})
    assert t_resp.status_code == 201
    token = t_resp.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    ag_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": "oai-native-agent",
            "name": "OAI Native Agent",
            "model_provider": "openai_responses",
            "model_name": "gpt-5",
            "enabled_tools": ["web_search"],
            "config": {
                "provider_tools": [{"type": "file_search", "vector_store_ids": ["vs_1"]}]
            },
        },
    )
    assert ag_resp.status_code == 201, ag_resp.text
    agent_id = ag_resp.json()["id"]

    caps_resp = await client.get(f"/v1/agents/{agent_id}/capabilities", headers=headers)
    assert caps_resp.status_code == 200
    caps = caps_resp.json()
    assert caps["annotations_grounding"] is True
    assert set(caps["provider_native_capabilities"]) == {
        "code_interpreter",
        "custom",
        "file_search",
        "image_generation",
        "remote_mcp",
        "web_search",
    }
    assert caps["provider_tools"] == [{"type": "file_search", "vector_store_ids": ["vs_1"]}]


def test_extract_adk_tools_fenced_arg_compatibility(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify _extract_adk_tools_from_config gates `fenced` by import-time signature detection."""
    import saas_agent.agent_runtime.openai_responses_adapter as adapter

    def _legacy_fn(fd: types.FunctionDeclaration) -> dict[str, Any]:
        return {"type": "function", "name": fd.name}

    def _fenced_fn(fd: types.FunctionDeclaration, *, fenced: bool = False) -> dict[str, Any]:
        return {"type": "function", "name": fd.name, "fenced": fenced}

    def _var_kw_fn(fd: types.FunctionDeclaration, **kwargs: Any) -> dict[str, Any]:
        return {"type": "function", "name": fd.name, **kwargs}

    assert adapter._supports_keyword_arg(_legacy_fn, "fenced") is False
    assert adapter._supports_keyword_arg(_fenced_fn, "fenced") is True
    assert adapter._supports_keyword_arg(_var_kw_fn, "fenced") is True

    config = types.GenerateContentConfig(
        tools=[
            types.Tool(
                function_declarations=[
                    types.FunctionDeclaration(name="trusted_tool", description="ok"),
                    types.FunctionDeclaration(name="mcp_tool", description="external"),
                ]
            )
        ]
    )

    monkeypatch.setattr(adapter, "_function_declaration_to_response_tool", _legacy_fn)
    monkeypatch.setattr(adapter, "_RESPONSE_TOOL_SUPPORTS_FENCED", False)
    legacy_out = adapter._extract_adk_tools_from_config(
        config,
        fenced_names=frozenset({"mcp_tool"}),
    )
    assert legacy_out == [
        {"type": "function", "name": "trusted_tool"},
        {"type": "function", "name": "mcp_tool"},
    ]

    monkeypatch.setattr(adapter, "_function_declaration_to_response_tool", _fenced_fn)
    monkeypatch.setattr(adapter, "_RESPONSE_TOOL_SUPPORTS_FENCED", True)
    fenced_out = adapter._extract_adk_tools_from_config(
        config,
        fenced_names=frozenset({"mcp_tool"}),
    )
    assert fenced_out == [
        {"type": "function", "name": "trusted_tool", "fenced": False},
        {"type": "function", "name": "mcp_tool", "fenced": True},
    ]


@pytest.mark.asyncio
async def test_non_stream_falls_back_to_streaming_on_no_available_accounts_and_stream_required() -> None:
    """Verify non-streaming Responses calls fall back to SSE aggregation only for targeted relay errors."""
    import httpx
    import openai

    class _ScriptedStream:
        def __init__(self, events: list[dict[str, Any]]) -> None:
            self._events = list(events)
            self._idx = 0
            self.closed = False

        def __aiter__(self) -> _ScriptedStream:
            return self

        async def __anext__(self) -> dict[str, Any]:
            if self._idx < len(self._events):
                item = self._events[self._idx]
                self._idx += 1
                return item
            raise StopAsyncIteration

        async def aclose(self) -> None:
            self.closed = True

    class _FallbackClient:
        def __init__(self, non_stream_exc: Exception, stream_events: list[dict[str, Any]]) -> None:
            self.calls: list[dict[str, Any]] = []
            self._non_stream_exc = non_stream_exc
            self._stream_events = stream_events
            self.last_stream: _ScriptedStream | None = None
            self.responses = self

        async def create(self, **kwargs: Any) -> Any:
            self.calls.append(dict(kwargs))
            if not kwargs.get("stream"):
                raise self._non_stream_exc
            self.last_stream = _ScriptedStream(self._stream_events)
            return self.last_stream

    stream_events = [
        {
            "type": "response.created",
            "response": {"id": "resp_fb_1", "model": "gpt-6.1-terra"},
        },
        {
            "type": "response.output_text.delta",
            "output_index": 0,
            "content_index": 0,
            "delta": "Hello from ",
        },
        {
            "type": "response.output_text.delta",
            "output_index": 0,
            "content_index": 0,
            "delta": "fallback stream.",
        },
        {
            "type": "response.completed",
            "response": {
                "id": "resp_fb_1",
                "model": "gpt-6.1-terra",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {"type": "output_text", "text": "Hello from fallback stream."}
                        ],
                    },
                    {
                        "type": "function_call",
                        "id": "fc_1",
                        "call_id": "call_1",
                        "name": "search_knowledge_base",
                        "arguments": '{"query":"capabilities"}',
                    },
                ],
                "usage": {"input_tokens": 12, "output_tokens": 8, "total_tokens": 20},
            },
        },
    ]

    req_obj = httpx.Request("POST", "https://example.invalid/v1/responses")
    resp_400 = httpx.Response(400, request=req_obj)
    resp_401 = httpx.Response(401, request=req_obj)
    llm_req = LlmRequest(
        contents=[types.Content(role="user", parts=[types.Part.from_text(text="Hi")])]
    )

    # 1. Falls back on `No available accounts` and aggregates into a single partial=False response
    err_no_accounts = openai.BadRequestError(
        "Error code: 400 - No available accounts: no available accounts",
        response=resp_400,
        body={"message": "No available accounts: no available accounts"},
    )
    llm = SaasOpenAIResponsesLlm(
        model="gpt-6.1-terra",
        api_key="sk-test",
        stream_max_retries=1,
        stream_retry_initial_delay_seconds=0.0,
        stream_retry_max_delay_seconds=0.0,
    )
    client = _FallbackClient(err_no_accounts, stream_events)
    llm.__dict__["_openai_client"] = client

    yielded = [item async for item in llm.generate_content_async(llm_req, stream=False)]
    assert len(client.calls) == 2
    assert client.calls[0]["stream"] is False
    assert client.calls[1]["stream"] is True
    assert client.last_stream is not None and client.last_stream.closed is True
    assert len(yielded) == 1
    final = yielded[0]
    assert final.partial is False
    assert any(p.text == "Hello from fallback stream." for p in final.content.parts)
    assert any(
        p.function_call
        and p.function_call.name == "search_knowledge_base"
        and p.function_call.args == {"query": "capabilities"}
        for p in final.content.parts
    )
    assert final.usage_metadata is not None
    assert final.usage_metadata.total_token_count == 20

    # 2. Falls back on `stream must be set to true`
    err_stream_req = openai.BadRequestError(
        "stream must be set to true",
        response=resp_400,
        body={"error": {"message": "stream must be set to true"}},
    )
    client2 = _FallbackClient(err_stream_req, stream_events)
    llm.__dict__["_openai_client"] = client2
    yielded2 = [item async for item in llm.generate_content_async(llm_req, stream=False)]
    assert len(client2.calls) == 2
    assert len(yielded2) == 1
    assert yielded2[0].partial is False

    # 3. Does NOT fall back when `service_tier="deferred"`
    deferred_llm = SaasOpenAIResponsesLlm(
        model="gpt-6.1-terra",
        api_key="sk-test",
        service_tier="deferred",
    )
    client_deferred = _FallbackClient(err_no_accounts, stream_events)
    deferred_llm.__dict__["_openai_client"] = client_deferred
    with pytest.raises(openai.BadRequestError):
        _ = [item async for item in deferred_llm.generate_content_async(llm_req, stream=False)]
    assert len(client_deferred.calls) == 1

    # 4. Does NOT fall back on unrelated BadRequestError or AuthenticationError
    err_invalid_model = openai.BadRequestError(
        "Invalid model 'unknown-model'",
        response=resp_400,
        body={"message": "Invalid model 'unknown-model'"},
    )
    client_bad = _FallbackClient(err_invalid_model, stream_events)
    llm.__dict__["_openai_client"] = client_bad
    with pytest.raises(openai.BadRequestError):
        _ = [item async for item in llm.generate_content_async(llm_req, stream=False)]
    assert len(client_bad.calls) == 1

    err_auth = openai.AuthenticationError(
        "Incorrect API key",
        response=resp_401,
        body={"message": "Incorrect API key"},
    )
    client_auth = _FallbackClient(err_auth, stream_events)
    llm.__dict__["_openai_client"] = client_auth
    with pytest.raises(openai.AuthenticationError):
        _ = [item async for item in llm.generate_content_async(llm_req, stream=False)]
    assert len(client_auth.calls) == 1


@pytest.mark.asyncio
async def test_runner_e2e_streams_native_tool_progress_and_activity_snapshot_before_text(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify full ADK Runner + BaseLlmFlow does NOT drop native tool progress or FC end frames."""
    from saas_agent.agent_runtime.plugins import AguiProtocolBridgePlugin, SubagentEventTracker

    app, _client = app_client
    app_id = uuid.uuid4()
    user_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    conv_id = uuid.uuid4()

    agent_model = AgentModel(
        id=agent_id,
        app_id=app_id,
        slug="native-stream-e2e-agent",
        name="Native Stream E2E Agent",
        template_type="llm_assistant",
        system_instruction="Use web search and code interpreter.",
        model_provider="openai_responses",
        model_name="gpt-5",
        temperature=0.2,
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
        adk_app_name="app_native_stream_e2e",
        adk_user_id="user_native_stream_e2e",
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
        {"type": "response.created", "response": {"id": "resp_e2e_1", "model": "gpt-5"}},
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {"type": "web_search_call", "id": "ws_e2e_1", "status": "in_progress"},
        },
        {
            "type": "response.web_search_call.in_progress",
            "output_index": 0,
            "item_id": "ws_e2e_1",
        },
        {
            "type": "response.web_search_call.searching",
            "output_index": 0,
            "item_id": "ws_e2e_1",
        },
        {
            "type": "response.web_search_call.completed",
            "output_index": 0,
            "item_id": "ws_e2e_1",
        },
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
            "type": "response.image_generation_call.partial_image",
            "output_index": 2,
            "item_id": "img_e2e_1",
            "partial_image_index": 0,
            "partial_image_b64": "AAAA",
        },
        {
            "type": "response.output_text.delta",
            "output_index": 3,
            "content_index": 0,
            "delta": "Here are the results.",
        },
        {
            "type": "response.output_text.annotation.added",
            "output_index": 3,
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
                "id": "resp_e2e_1",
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
                "usage": {"input_tokens": 10, "output_tokens": 10, "total_tokens": 20},
            },
        },
    ]
    adk_agent.model.__dict__["_openai_client"] = _CaptureResponsesClient(
        _FakeAsyncStream(stream_events)
    )

    run_input = RunAgentInput(
        thread_id=str(conv_id),
        run_id=str(uuid.uuid4()),
        state={},
        messages=[UserMessage(id="m1", content="Search ADK docs")],
        tools=[],
        context=[],
        forwarded_props={},
    )
    agui_events = [
        ev
        async for ev in runner_adapter.run_agui_stream(
            agent_model=agent_model,
            session_binding=binding,
            run_input=run_input,
            api_key="sk-test",
        )
    ]

    # No spurious empty text message frames from empty Content(parts=[]) carriers
    text_contents = [
        e.delta for e in agui_events if e.type == EventType.TEXT_MESSAGE_CONTENT
    ]
    assert "".join(text_contents) == "Here are the results."

    first_text_idx = next(
        i for i, e in enumerate(agui_events) if e.type == EventType.TEXT_MESSAGE_CONTENT
    )
    first_result_idx = next(
        i
        for i, e in enumerate(agui_events)
        if e.type == EventType.CUSTOM and e.name == "provider_native_tool_result"
    )
    progress_indices = [
        (i, e.value)
        for i, e in enumerate(agui_events)
        if e.type == EventType.CUSTOM and e.name == "provider_native_tool_progress"
    ]
    assert progress_indices, "Expected real-time provider_native_tool_progress events through Runner!"

    ws_progress = [(i, v) for i, v in progress_indices if v.get("tool_type") == "web_search"]
    assert [v.get("phase") for _, v in ws_progress] == [
        "added",
        "in_progress",
        "searching",
        "completed",
        "done",
    ]
    assert all(i < first_text_idx for i, _ in ws_progress)
    assert all(i < first_result_idx for i, _ in ws_progress)
    assert ws_progress[-1][1].get("query") == "ADK streaming events"
    assert ws_progress[-1][1].get("sources")[0]["url"] == "https://google.github.io/adk-docs/"

    partial_img_evts = [
        v for _, v in progress_indices if v.get("tool_type") == "image_generation"
    ]
    assert any(
        v.get("phase") == "partial_image" and v.get("partial_image_b64") == "AAAA"
        for v in partial_img_evts
    )

    # Bridged ACTIVITY_SNAPSHOT(PROGRESS) events should track native tools without delta/annotation spam
    native_progress_acts = [
        e
        for e in agui_events
        if e.type == EventType.ACTIVITY_SNAPSHOT
        and e.activity_type == "PROGRESS"
        and e.content.get("phase") == "provider_native_tool"
    ]
    assert any(
        a.content.get("toolType") == "web_search"
        and a.content.get("toolPhase") == "searching"
        and a.content.get("status") == "in_progress"
        for a in native_progress_acts
    )
    assert any(
        a.content.get("toolType") == "web_search"
        and a.content.get("toolPhase") == "done"
        and a.content.get("query") == "ADK streaming events"
        and a.content.get("sourcesCount") == 1
        for a in native_progress_acts
    )
    assert not any(a.content.get("toolType") == "annotation" for a in native_progress_acts)
    code_delta_acts = [
        a
        for a in native_progress_acts
        if a.content.get("toolType") == "code_interpreter"
        and a.content.get("toolPhase") == "code_delta"
    ]
    assert len(code_delta_acts) == 0  # Already active from code_interpreter in_progress

    # Verify AguiProtocolBridgePlugin.drain_waiting_heartbeats preserves active native tool phase
    tracker = SubagentEventTracker(root_agent_name="agent")
    bridge = AguiProtocolBridgePlugin(tracker=tracker)
    bridge._active_llm_calls["__root__"] = {
        "started_at": 0.0,
        "last_heartbeat_at": 0.0,
        "agent_name": "agent",
        "model": "gpt-5",
        "subagent_run_id": None,
        "msg_id": bridge._progress_msg_id_for(None),
    }
    bridge.sync_provider_native_progress(
        content={
            "phase": "provider_native_tool",
            "status": "in_progress",
            "tool": "web_search",
            "toolType": "web_search",
            "toolPhase": "searching",
            "callId": "ws_1",
            "message": "Searching the web...",
        }
    )
    # Force heartbeat due
    bridge._active_llm_calls["__root__"]["last_heartbeat_at"] -= 10.0
    hbs = bridge.drain_waiting_heartbeats(interval_seconds=1.0)
    assert len(hbs) == 1
    assert hbs[0].content["phase"] == "provider_native_tool"
    assert hbs[0].content["toolType"] == "web_search"
    assert hbs[0].content["callId"] == "ws_1"

    bridge.sync_provider_native_progress(
        content={
            "phase": "provider_native_tool",
            "status": "completed",
            "tool": "web_search",
            "toolType": "web_search",
            "toolPhase": "completed",
            "callId": "ws_1",
            "message": "Web search completed",
        }
    )
    bridge._active_llm_calls["__root__"]["last_heartbeat_at"] -= 10.0
    hbs_after = bridge.drain_waiting_heartbeats(interval_seconds=1.0)
    assert len(hbs_after) == 1
    assert hbs_after[0].content["phase"] == "llm_generating"
    assert "toolType" not in hbs_after[0].content


@pytest.mark.asyncio
async def test_runner_e2e_emits_openai_function_call_end_before_final_response(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify unattached saas_streaming_fc phase=end carrier survives BaseLlmFlow."""
    app, _client = app_client
    app_id = uuid.uuid4()
    user_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    conv_id = uuid.uuid4()

    agent_model = AgentModel(
        id=agent_id,
        app_id=app_id,
        slug="fc-end-e2e-agent",
        name="FC End E2E Agent",
        template_type="llm_assistant",
        system_instruction="Call ping tool.",
        model_provider="openai_responses",
        model_name="gpt-5",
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
        adk_app_name="app_fc_end_e2e",
        adk_user_id="user_fc_end_e2e",
        adk_session_id=f"sess_{uuid.uuid4().hex[:8]}",
    )
    await session_adapter.adk_db_service.create_session(
        app_name=binding.adk_app_name,
        user_id=binding.adk_user_id,
        session_id=binding.adk_session_id,
    )
    adk_agent = runner_adapter.build_adk_agent_tree(agent_model, api_key="sk-test")

    stream_events = [
        {"type": "response.created", "response": {"id": "resp_fc_1", "model": "gpt-5"}},
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {"type": "function_call", "call_id": "call_1", "name": "unknown_noop", "arguments": ""},
        },
        {
            "type": "response.function_call_arguments.delta",
            "output_index": 0,
            "call_id": "call_1",
            "delta": '{"a": 1}',
        },
        {
            "type": "response.function_call_arguments.done",
            "output_index": 0,
            "call_id": "call_1",
            "arguments": '{"a": 1}',
        },
        {
            "type": "response.output_text.delta",
            "output_index": 1,
            "content_index": 0,
            "delta": "Done.",
        },
        {
            "type": "response.completed",
            "response": {
                "id": "resp_fc_1",
                "model": "gpt-5",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Done."}],
                    }
                ],
                "usage": {"input_tokens": 5, "output_tokens": 5, "total_tokens": 10},
            },
        },
    ]
    adk_agent.model.__dict__["_openai_client"] = _CaptureResponsesClient(
        _FakeAsyncStream(stream_events)
    )

    run_input = RunAgentInput(
        thread_id=str(conv_id),
        run_id=str(uuid.uuid4()),
        state={},
        messages=[UserMessage(id="m1", content="Ping")],
        tools=[],
        context=[],
        forwarded_props={},
    )
    agui_events = [
        ev
        async for ev in runner_adapter.run_agui_stream(
            agent_model=agent_model,
            session_binding=binding,
            run_input=run_input,
            api_key="sk-test",
        )
    ]
    tc_end_idx = next(
        i for i, e in enumerate(agui_events) if e.type == EventType.TOOL_CALL_END
    )
    first_text_idx = next(
        i for i, e in enumerate(agui_events) if e.type == EventType.TEXT_MESSAGE_CONTENT
    )
    assert tc_end_idx < first_text_idx


def test_gemini_partial_native_tool_tracker_deduplicates_and_bridges() -> None:
    """Verify Gemini partial grounding_metadata, url_context_metadata, and code execution."""
    from saas_agent.agent_runtime.runner.event_helpers import (
        ProviderNativeStreamTracker,
        build_provider_native_progress_activity_content,
    )

    tracker = ProviderNativeStreamTracker()
    chunk1 = SimpleNamespace(
        partial=True,
        author="agent",
        custom_metadata=None,
        grounding_metadata=types.GroundingMetadata(web_search_queries=["gemini adk"]),
        url_context_metadata=None,
        content=types.Content(
            role="model",
            parts=[
                types.Part(
                    executable_code=types.ExecutableCode(
                        language=types.Language.PYTHON,
                        code="print(123)",
                    )
                )
            ],
        ),
    )
    evts1 = tracker.extract_partial_gemini_progress(chunk1)
    assert [e.value["tool_type"] for e in evts1] == ["web_search", "code_interpreter"]
    assert evts1[0].value["phase"] == "searching"
    assert evts1[0].value["query"] == "gemini adk"
    assert evts1[1].value["phase"] == "code_done"
    assert evts1[1].value["code"] == "print(123)"

    ws_act = build_provider_native_progress_activity_content(evts1[0].value, agent_name="agent")
    assert ws_act is not None
    assert ws_act["phase"] == "provider_native_tool"
    assert ws_act["toolType"] == "web_search"
    assert ws_act["query"] == "gemini adk"
    assert "gemini adk" in ws_act["message"]

    # Duplicate chunk should emit nothing new; new source + code result emit incremental progress
    chunk2 = SimpleNamespace(
        partial=True,
        author="agent",
        custom_metadata=None,
        grounding_metadata=types.GroundingMetadata(
            web_search_queries=["gemini adk"],
            grounding_chunks=[
                types.GroundingChunk(
                    web=types.GroundingChunkWeb(uri="https://ai.google.dev/", title="Google AI")
                )
            ],
        ),
        url_context_metadata=SimpleNamespace(
            url_metadata=[SimpleNamespace(retrieved_url="https://ai.google.dev/docs")]
        ),
        content=types.Content(
            role="model",
            parts=[
                types.Part(
                    executable_code=types.ExecutableCode(
                        language=types.Language.PYTHON,
                        code="print(123)",
                    )
                ),
                types.Part(
                    code_execution_result=types.CodeExecutionResult(
                        outcome=types.Outcome.OUTCOME_OK,
                        output="123\n",
                    )
                ),
            ],
        ),
    )
    evts2 = tracker.extract_partial_gemini_progress(chunk2)
    assert [e.value["tool_type"] for e in evts2] == [
        "web_search",
        "url_context",
        "code_interpreter",
    ]
    assert evts2[0].value["phase"] == "completed"
    assert evts2[0].value["sources"][0]["url"] == "https://ai.google.dev/"
    assert evts2[1].value["urls"] == ["https://ai.google.dev/docs"]
    assert evts2[2].value["phase"] == "completed"
    assert evts2[2].value["output"] == "123\n"

    # Re-emitting chunk2 should yield zero duplicate events
    assert tracker.extract_partial_gemini_progress(chunk2) == []

    # After non-partial model event, next turn resets dedup and advances call_id index
    tracker.on_non_partial_event(SimpleNamespace(author="agent", partial=False))
    evts3 = tracker.extract_partial_gemini_progress(chunk1)
    assert evts3[0].value["call_id"] == "gemini_web_search_1"
    assert evts3[1].value["call_id"] == "gemini_code_exec_1_0"
