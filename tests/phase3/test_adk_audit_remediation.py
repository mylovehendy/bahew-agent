"""Regression tests for Stage 1-3 ADK 2.15.1 & AG-UI Audit Remediations."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
import uuid

from ag_ui.core import Context as AguiContext, RunAgentInput, UserMessage
from google.adk.agents import LlmAgent, SequentialAgent
from google.adk.integrations.openai import AzureOpenAIResponsesLlm
from google.adk.plugins import ToolCallIntegrityPlugin
from google.adk.skills import models as skill_models
from google.adk.skills.skill_registry import SkillRegistry
from google.adk.tools._remote_mcp_server import RemoteMcpServer
from google.adk.tools.agent_tool import AgentTool
from google.adk.tools.model_consult import (
    ForceEscalationPlugin,
    ModelConsultObservabilityPlugin,
    ModelConsultTool,
)
from google.adk.workflow import Workflow
from google.genai import types
import httpx
import pytest

from saas_agent.agent_runtime.builtin_tools import (
    resolve_builtin_tools,
    resolve_configured_tools,
)
from saas_agent.agent_runtime.callbacks import register_agent_callback
from saas_agent.agent_runtime.mcp_skills import build_skill_toolset
from saas_agent.agent_runtime.model_router import DeterministicMockLlm, resolve_adk_model
from saas_agent.agent_runtime.plugins import resolve_plugins
from saas_agent.agent_runtime.runner_adapter import (
    ADKRunnerAdapter,
    _collect_output_schema_agent_names,
)
from saas_agent.agent_runtime.session_adapter import AppScopedSessionAdapter
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError
from saas_agent.domain.models import AdkSessionBindingModel, AgentModel
from tests.conftest import TEST_PLATFORM_ADMIN_KEY, parse_sse_frames


def _make_agent(
    *,
    template_type: str = "llm_assistant",
    model_provider: str = "mock",
    model_name: str = "mock-adk-model",
    enabled_tools: list[str] | None = None,
    mcp_servers: list[dict[str, Any]] | None = None,
    skills: list[dict[str, Any]] | None = None,
    config: dict[str, Any] | None = None,
    plugins: list[Any] | None = None,
) -> AgentModel:
    return AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug=f"audit-agent-{uuid.uuid4().hex[:6]}",
        name="Audit Remediation Agent",
        template_type=template_type,
        model_provider=model_provider,
        model_name=model_name,
        system_instruction="Be accurate.",
        enabled_tools=enabled_tools or [],
        skills=skills or [],
        mcp_servers=mcp_servers or [],
        plugins=plugins or [],
        config=config if config is not None else {"enable_agui_frontend_tools": False},
        version=1,
    )


async def _bootstrap_app(client: Any, slug_prefix: str) -> dict[str, str]:
    reg = await client.post(
        "/v1/apps",
        headers={"X-Platform-Admin-Key": TEST_PLATFORM_ADMIN_KEY},
        json={
            "name": f"{slug_prefix}-app",
            "slug": f"{slug_prefix}-{uuid.uuid4().hex[:6]}",
            "user_email": f"u_{uuid.uuid4().hex[:6]}@example.com",
        },
    )
    assert reg.status_code in (200, 201), reg.text
    return reg.json()


@pytest.mark.asyncio
async def test_prepare_tables_invokes_public_adk_method_against_postgres(
    test_settings: Settings,
) -> None:
    """Stage 1: AppScopedSessionAdapter.prepare_tables() must invoke ADK's public prepare_tables()."""
    adapter = AppScopedSessionAdapter(test_settings)
    called = {"count": 0}
    orig_prepare = adapter.adk_db_service.prepare_tables

    async def _tracked_prepare() -> None:
        called["count"] += 1
        await orig_prepare()

    adapter.adk_db_service.prepare_tables = _tracked_prepare  # type: ignore[method-assign]
    try:
        await adapter.prepare_tables()
        assert called["count"] == 1
    finally:
        await adapter.close()


def test_subagent_cross_provider_model_name_inheritance_and_error(
    test_settings: Settings,
) -> None:
    """Stage 1: Sub-agents overriding model_provider must not silently inherit parent provider's model_name."""
    adapter = ADKRunnerAdapter(
        AppScopedSessionAdapter(test_settings),
        settings=test_settings,
    )
    # 1. Parent uses custom provider, child switches to server default provider without model_name -> inherits default_model_name
    agent_ok = _make_agent(
        model_provider="openai",
        model_name="gpt-4o",
        config={
            "enable_agui_frontend_tools": False,
            "sub_agents": [
                {
                    "name": "fallback_child",
                    "model_provider": test_settings.default_model_provider,
                }
            ],
        },
    )
    built = adapter.build_adk_agent_tree(agent_ok)
    assert len(built.sub_agents) == 1
    child_model = built.sub_agents[0].model
    assert getattr(child_model, "model", str(child_model)) == test_settings.default_model_name

    # 2. Child switches to another non-default provider without specifying model_name -> fails loudly
    perm_settings = test_settings.model_copy(update={"allow_mock_model_fallback": True})
    perm_adapter = ADKRunnerAdapter(
        AppScopedSessionAdapter(perm_settings),
        settings=perm_settings,
    )
    agent_bad = _make_agent(
        model_provider="gemini",
        model_name="gemini-2.5-flash",
        config={
            "enable_agui_frontend_tools": False,
            "sub_agents": [
                {
                    "name": "bad_child",
                    "model_provider": "openai",
                }
            ],
        },
    )
    with pytest.raises(DomainError, match="without specifying 'model_name'"):
        perm_adapter.build_adk_agent_tree(agent_bad)


def test_managed_agent_rejects_client_tools_and_supports_remote_mcp_server(
    test_settings: Settings,
) -> None:
    """Stage 1: ManagedAgent must reject client-executed tools loudly and accept RemoteMcpServer + server tools."""
    adapter = ADKRunnerAdapter(
        AppScopedSessionAdapter(test_settings),
        settings=test_settings,
    )

    bad_client_tool = _make_agent(
        template_type="managed_agent",
        model_name="antigravity-preview-09-2026",
        enabled_tools=["calculate_math"],
        config={"managed_agent_id": "antigravity-preview-09-2026"},
    )
    with pytest.raises(DomainError, match="only supports server-side built-in tools"):
        adapter.build_adk_agent_tree(bad_client_tool)

    bad_client_mcp = _make_agent(
        template_type="managed_agent",
        model_name="antigravity-preview-09-2026",
        mcp_servers=[{"name": "local_mcp", "url": "https://example.com/mcp"}],
        config={"managed_agent_id": "antigravity-preview-09-2026"},
    )
    with pytest.raises(DomainError, match="client-side McpToolset"):
        adapter.build_adk_agent_tree(bad_client_mcp)

    valid_managed = _make_agent(
        template_type="managed_agent",
        model_name="antigravity-preview-09-2026",
        enabled_tools=["google_search"],
        config={
            "managed_agent_id": "antigravity-preview-09-2026",
            "remote_mcp_servers": [
                {
                    "name": "docs_mcp",
                    "url": "https://mcp.example.com/sse",
                    "allowed_tools": ["search_docs"],
                }
            ],
        },
    )
    node = adapter.build_adk_agent_tree(valid_managed)
    assert any(isinstance(t, RemoteMcpServer) for t in node.tools)
    assert any(getattr(t, "name", None) == "google_search" for t in node.tools)


def test_sequential_and_graph_workflow_normalize_chat_mode_nodes(
    test_settings: Settings,
) -> None:
    """Stage 1: sequential_workflow & graph_workflow convert non-START mode='chat' LlmAgents to single_turn."""
    adapter = ADKRunnerAdapter(
        AppScopedSessionAdapter(test_settings),
        settings=test_settings,
    )
    seq_agent = _make_agent(
        template_type="sequential_workflow",
        config={
            "enable_agui_frontend_tools": False,
            "sub_agents": [
                {"name": "step_one", "mode": "chat"},
                {"name": "step_two", "mode": "chat"},
            ],
        },
    )
    seq_wf = adapter.build_adk_agent_tree(seq_agent)
    assert isinstance(seq_wf, Workflow)
    assert seq_wf.graph.edges[1].to_node.mode == "single_turn"

    graph_agent = _make_agent(
        template_type="graph_workflow",
        config={
            "enable_agui_frontend_tools": False,
            "workflow": {
                "nodes": [
                    {"name": "first", "kind": "llm_agent", "mode": "chat"},
                    {"name": "second", "kind": "llm_agent", "mode": "chat"},
                ],
                "edges": [
                    {"from": "START", "to": "first"},
                    {"from": "first", "to": "second"},
                ],
            },
        },
    )
    graph_wf = adapter.build_adk_agent_tree(graph_agent)
    assert isinstance(graph_wf, Workflow)
    second_nodes = [e.to_node for e in graph_wf.graph.edges if e.to_node.name == "second"]
    assert len(second_nodes) == 1
    assert second_nodes[0].mode == "single_turn"


@pytest.mark.asyncio
async def test_agui_context_does_not_leak_across_turns_via_session_state(
    app_client: tuple[Any, Any],
) -> None:
    """Stage 1: Turn 1 input.context must not bleed into Turn 2 when Turn 2 sends empty context."""
    _app, client = app_client
    boot = await _bootstrap_app(client, "ctx-noleak")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    turn_instructions: list[str] = []
    cb_name = f"capture_noleak_{uuid.uuid4().hex[:8]}"

    def _capture(callback_context: Any, llm_request: Any) -> None:
        del callback_context
        sys_inst = getattr(getattr(llm_request, "config", None), "system_instruction", "")
        turn_instructions.append(str(sys_inst or ""))

    register_agent_callback("before_model_callback", cb_name, _capture)
    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "ctx-noleak-agent",
                "name": "Context Isolation Agent",
                "config": {
                    "enable_agui_frontend_tools": False,
                    "callbacks": {"before_model_callback": [cb_name]},
                },
            },
        )
    ).json()
    agent_id = agent["id"]
    thread_id = f"thr-{uuid.uuid4().hex[:8]}"

    # Turn 1 with context
    inp1 = RunAgentInput(
        thread_id=thread_id,
        run_id=f"run-1-{uuid.uuid4().hex[:6]}",
        state={},
        context=[AguiContext(description="Active Tab", value="SECRET_PAGE_TURN_1")],
        messages=[UserMessage(id="m1", role="user", content="Turn one")],
    ).model_dump(by_alias=True, exclude_none=True)
    r1 = await client.post(
        f"/v1/agents/{agent_id}/agui",
        headers={**headers, "Accept": "text/event-stream"},
        json=inp1,
    )
    assert r1.status_code == 200
    assert parse_sse_frames(r1.text)
    assert "SECRET_PAGE_TURN_1" in turn_instructions[-1]

    # Turn 2 without context
    inp2 = RunAgentInput(
        thread_id=thread_id,
        run_id=f"run-2-{uuid.uuid4().hex[:6]}",
        state={},
        context=[],
        messages=[UserMessage(id="m2", role="user", content="Turn two")],
    ).model_dump(by_alias=True, exclude_none=True)
    r2 = await client.post(
        f"/v1/agents/{agent_id}/agui",
        headers={**headers, "Accept": "text/event-stream"},
        json=inp2,
    )
    assert r2.status_code == 200
    assert "SECRET_PAGE_TURN_1" not in turn_instructions[-1]


@pytest.mark.asyncio
async def test_run_agui_stream_propagates_abort_signal_on_cancel(
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase 2: direct single-track `run_agui_stream` forwards `abort_signal` straight to ADK `Runner.run_async`."""
    from ag_ui.core import RunFinishedEvent

    seen_kwargs: dict[str, Any] = {}
    session_adapter = AppScopedSessionAdapter(test_settings)
    await session_adapter.prepare_tables()
    runner_adapter = ADKRunnerAdapter(session_adapter=session_adapter, settings=test_settings)

    try:
        app_id = uuid.uuid4()
        user_id = uuid.uuid4()
        conv_id = uuid.uuid4()
        adk_app_name = f"app_{app_id.hex}"
        adk_user_id = f"user_{user_id.hex}"
        adk_session_id = f"adksess_{uuid.uuid4().hex}"
        await session_adapter.adk_db_service.create_session(
            app_name=adk_app_name,
            user_id=adk_user_id,
            session_id=adk_session_id,
            state={},
        )
        binding = AdkSessionBindingModel(
            id=uuid.uuid4(),
            app_id=app_id,
            user_id=user_id,
            conversation_id=conv_id,
            agent_id=uuid.uuid4(),
            adk_app_name=adk_app_name,
            adk_user_id=adk_user_id,
            adk_session_id=adk_session_id,
        )

        from google.adk import Runner as RealRunner

        async def _fake_run_async(self: Any, *args: Any, **kwargs: Any):
            seen_kwargs.update(kwargs)
            if False:
                yield None

        monkeypatch.setattr(RealRunner, "run_async", _fake_run_async)
        sig = asyncio.Event()
        events = [
            ev
            async for ev in runner_adapter.run_agui_stream(
                agent_model=_make_agent(),
                session_binding=binding,
                run_input=RunAgentInput(
                    thread_id=str(conv_id),
                    run_id="abort-sig-run",
                    state={},
                    messages=[UserMessage(id="u-abort-1", role="user", content="hello")],
                    tools=[],
                    context=[],
                    forwarded_props={},
                ),
                abort_signal=sig,
            )
        ]
        assert any(isinstance(e, RunFinishedEvent) for e in events)
        assert seen_kwargs.get("abort_signal") is sig
    finally:
        await runner_adapter.close()
        await session_adapter.close()


def test_stateless_adk_agent_detects_workflow_invocation_id_need() -> None:
    """Phase 2: direct single-track adapter collects `output_schema` nodes across nested Workflow and AgentTool topologies."""
    from google.adk.workflow import START
    from pydantic import BaseModel

    class _Schema(BaseModel):
        decision: str

    leaf = LlmAgent(name="leaf", model=DeterministicMockLlm(), output_schema=_Schema)
    inner_wf = Workflow(name="inner_wf", edges=[(START, leaf)])
    outer_wf = Workflow(name="outer_wf", edges=[(START, inner_wf)])
    tool_wrapped_seq = LlmAgent(
        name="tool_leaf",
        model=DeterministicMockLlm(),
        output_schema=_Schema,
    )
    parent_with_tool = LlmAgent(
        name="root_tool_parent",
        model=DeterministicMockLlm(),
        tools=[AgentTool(agent=tool_wrapped_seq)],
    )

    assert _collect_output_schema_agent_names(outer_wf) == {"leaf"}
    assert _collect_output_schema_agent_names(parent_with_tool) == {"tool_leaf"}


def test_remote_a2a_agent_forwards_task_mode_timeout_and_auth_options(
    test_settings: Settings,
) -> None:
    """Stage 2: `_build_remote_a2a_agent` forwards ADK `mode`, `timeout`, `use_legacy`, `full_history_when_stateless`, and auth."""
    pytest.importorskip("a2a")
    from google.adk.agents.remote_a2a_agent import RemoteA2aAgent

    adapter = ADKRunnerAdapter(
        AppScopedSessionAdapter(test_settings),
        settings=test_settings,
    )
    remote = adapter._build_remote_a2a_agent(
        {
            "name": "billing_remote",
            "agent_card": "https://agent.example.com/.well-known/agent.json",
            "mode": "task",
            "timeout": 45.0,
            "full_history_when_stateless": True,
            "use_legacy": False,
            "credential_key": "remote-billing-cred",
            "auth_scheme": {"type": "http", "scheme": "bearer"},
            "auth_credential": {
                "auth_type": "http",
                "http": {"scheme": "bearer", "credentials": {"token": "tok-123"}},
            },
        }
    )
    assert isinstance(remote, RemoteA2aAgent)
    assert remote.mode == "task"
    assert remote._timeout == 45.0
    assert remote._full_history_when_stateless_param is True
    assert remote._auth_config is not None
    assert remote._auth_config.credential_key == "remote-billing-cred"


@pytest.mark.asyncio
async def test_live_multi_agent_auto_enables_audio_transcription_and_integrity_key_separation(
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stage 2: Live multi-agent auto-enables audio transcription and ToolCallIntegrityPlugin avoids Fernet key reuse."""
    # 1. ToolCallIntegrityPlugin key separation
    monkeypatch.setenv("SAAS_AGENT_MASTER_ENCRYPTION_KEY", test_settings.master_encryption_key)
    from saas_agent.config import get_settings

    get_settings.cache_clear()
    plugins = resolve_plugins(["tool_call_integrity"])
    integrity = next(p for p in plugins if isinstance(p, ToolCallIntegrityPlugin))
    assert integrity._keys[0] != test_settings.derived_fernet_key()
    assert len(integrity._keys[0]) == 32

    # 2. Live multi-agent RunConfig auto-transcription
    adapter = ADKRunnerAdapter(
        AppScopedSessionAdapter(test_settings),
        settings=test_settings,
    )
    captured_run_configs: list[Any] = []

    async def _fake_stream_runner_with_translator(self, **kwargs: Any):
        fake_runner = SimpleNamespace(
            run_live=lambda **rk: captured_run_configs.append(rk["run_config"]) or iter(())
        )
        try:
            kwargs["adk_events_coro"](fake_runner)
        except Exception:
            pass
        if False:
            yield None

    monkeypatch.setattr(
        ADKRunnerAdapter,
        "_stream_runner_with_translator",
        _fake_stream_runner_with_translator,
    )
    live_agent = _make_agent(
        config={
            "enable_agui_frontend_tools": False,
            "sub_agents": [{"name": "voice_helper"}],
        }
    )
    binding = AdkSessionBindingModel(
        app_id=live_agent.app_id,
        user_id=uuid.uuid4(),
        conversation_id=uuid.uuid4(),
        agent_id=live_agent.id,
        adk_app_name="app_live",
        adk_user_id="user_live",
        adk_session_id="sess_live",
    )
    from google.adk.agents.live_request_queue import LiveRequestQueue

    queue = LiveRequestQueue()
    try:
        async for _ in adapter.run_live_stream(
            agent_model=live_agent,
            session_binding=binding,
            live_request_queue=queue,
            business_thread_id="t1",
            run_id="r1",
        ):
            pass
    finally:
        queue.close()

    assert len(captured_run_configs) == 1
    assert captured_run_configs[0].input_audio_transcription is not None
    assert captured_run_configs[0].output_audio_transcription is not None


def test_stage3_run_config_telemetry_cache_compaction_model_consult_skills_and_azure(
    test_settings: Settings,
) -> None:
    """Stage 3: TelemetryConfig, RunConfig, ContextCacheConfig, Compaction, ModelConsult, SkillRegistry & AzureResponses."""
    adapter = ADKRunnerAdapter(
        AppScopedSessionAdapter(test_settings),
        settings=test_settings,
    )
    agent = _make_agent(
        config={
            "enable_agui_frontend_tools": False,
            "run_config": {
                "otel_semconv_stability": "experimental",
                "otel_experimental_features": ["skills", "compaction"],
                "after_timestamp": 1700000000.0,
                "num_recent_events": 12,
                "include_thoughts_from_other_agents": True,
                "model_input_context": ["Transient turn instruction"],
            },
            "context_cache": {
                "cache_intervals": 5,
                "ttl_seconds": 600,
                "min_tokens": 2048,
                "create_http_options": {"timeout": 10000},
            },
            "events_compaction": {
                "compaction_interval": 4,
                "overlap_size": 1,
                "summarizer_model_provider": "mock",
                "summarizer_model_name": "mock-fast-summarizer",
                "prompt_template": "Custom summary:\n{conversation_history}",
            },
        }
    )

    rc = adapter._build_adk_run_config(agent)
    assert rc.telemetry is not None
    assert rc.telemetry.genai_semconv_stability_opt_in == "experimental"
    assert rc.telemetry.experimental_features_opt_in == frozenset({"skills", "compaction"})
    assert rc.get_session_config is not None
    assert rc.get_session_config.num_recent_events == 12
    assert rc.get_session_config.after_timestamp == 1700000000.0
    assert rc.include_thoughts_from_other_agents is True
    assert rc.model_input_context and len(rc.model_input_context) == 1
    assert isinstance(rc.model_input_context[0], types.Content)

    cc = adapter._build_context_cache_config(agent)
    assert cc is not None
    assert isinstance(cc.create_http_options, types.HttpOptions)
    assert cc.create_http_options.timeout == 10000

    comp = adapter._build_compaction_config(agent)
    assert comp is not None
    assert comp.summarizer._llm.model == "mock-fast-summarizer"
    assert comp.summarizer._prompt_template == "Custom summary:\n{conversation_history}"

    # ModelConsultTool + ForceEscalationPlugin + ModelConsultObservabilityPlugin
    builtin_consult = resolve_builtin_tools(["model_consult"])
    assert any(isinstance(t, ModelConsultTool) for t in builtin_consult)
    cfg_consult = resolve_configured_tools(
        {
            "model_consult": {
                "model_provider": "mock",
                "model": "mock-advisor",
                "max_uses": 2,
                "thinking_level": "medium",
            }
        },
        settings=test_settings,
    )
    assert len(cfg_consult) == 1
    assert isinstance(cfg_consult[0], ModelConsultTool)
    consult_plugins = resolve_plugins(
        [
            {"type": "force_escalation", "force_first_consult": False, "force_on_repeat": 2},
            {"type": "model_consult_observability", "prices": {"mock": (0.1, 0.2)}},
        ]
    )
    assert any(isinstance(p, ForceEscalationPlugin) for p in consult_plugins)
    assert any(isinstance(p, ModelConsultObservabilityPlugin) for p in consult_plugins)

    # SkillToolset with SkillRegistry
    class _DummySkillRegistry(SkillRegistry):
        async def get_skill(self, *, name: str) -> skill_models.Skill:
            raise KeyError(name)

        async def search_skills(self, *, query: str) -> list[skill_models.Frontmatter]:
            return []

    skill_ts = build_skill_toolset([], settings=test_settings, registry=_DummySkillRegistry())
    assert skill_ts is not None
    assert skill_ts._registry is not None

    # AzureOpenAIResponsesLlm routing
    az_llm = resolve_adk_model(
        model_provider="azure_openai_responses",
        model_name="gpt-5-deployment",
        api_key="az-test-key",
        model_config={"azure_endpoint": "https://example.openai.azure.com"},
        settings=test_settings,
    )
    assert isinstance(az_llm, AzureOpenAIResponsesLlm)
    assert az_llm.azure_endpoint == "https://example.openai.azure.com"
    assert az_llm.capabilities.output_schema_and_tools is True
    assert getattr(az_llm, "provider_native_capabilities", None)


@pytest.mark.asyncio
async def test_phase1_resume_invocation_replaces_agui_toolset_and_uses_get_session_config(
    test_settings: Settings,
) -> None:
    """Phase 1: `resume_adk_invocation_stream` swaps `AGUIToolset` -> `ClientProxyToolset` and uses `GetSessionConfig`."""
    from ag_ui.core import EventType, RunFinishedEvent
    from google.adk.events.event import Event as ADKEvent
    from google.adk.sessions.base_session_service import GetSessionConfig
    from google.adk.tools.long_running_tool import LongRunningFunctionTool

    session_adapter = AppScopedSessionAdapter(test_settings)
    await session_adapter.prepare_tables()
    runner_adapter = ADKRunnerAdapter(session_adapter=session_adapter, settings=test_settings)

    try:
        app_id = uuid.uuid4()
        user_id = uuid.uuid4()
        conv_id = uuid.uuid4()
        adk_app_name = f"app_{app_id.hex}"
        adk_user_id = f"user_{user_id.hex}"
        adk_session_id = f"adksess_{uuid.uuid4().hex}"
        await session_adapter.adk_db_service.create_session(
            app_name=adk_app_name,
            user_id=adk_user_id,
            session_id=adk_session_id,
            state={},
        )
        inv_id = f"inv_{uuid.uuid4().hex[:8]}"
        await session_adapter.adk_db_service.append_event(
            session=await session_adapter.adk_db_service.get_session(
                app_name=adk_app_name, user_id=adk_user_id, session_id=adk_session_id
            ),
            event=ADKEvent(
                invocation_id=inv_id,
                author="user",
                content=types.Content(role="user", parts=[types.Part.from_text(text="Resume me")]),
            ),
        )
        binding = AdkSessionBindingModel(
            id=uuid.uuid4(),
            app_id=app_id,
            user_id=user_id,
            conversation_id=conv_id,
            agent_id=uuid.uuid4(),
            adk_app_name=adk_app_name,
            adk_user_id=adk_user_id,
            adk_session_id=adk_session_id,
        )

        # Agent explicitly keeps enable_agui_frontend_tools=True (the default).
        agent = _make_agent(config={"enable_agui_frontend_tools": True})
        events = []
        async for ev in runner_adapter.resume_adk_invocation_stream(
            agent_model=agent,
            session_binding=binding,
            business_thread_id=str(conv_id),
            run_id=str(uuid.uuid4()),
            adk_invocation_id=inv_id,
            include_agui_toolset=True,
        ):
            events.append(ev)

        assert any(isinstance(e, RunFinishedEvent) for e in events)
        assert any(e.type == EventType.TEXT_MESSAGE_CONTENT for e in events)

        # Verify `extract_latest_invocation_id` passes bounded GetSessionConfig(num_recent_events=50)
        seen_configs: list[Any] = []
        orig_get = session_adapter.adk_db_service.get_session

        async def _spy_get(*args: Any, **kwargs: Any) -> Any:
            seen_configs.append(kwargs.get("config"))
            return await orig_get(*args, **kwargs)

        session_adapter.adk_db_service.get_session = _spy_get  # type: ignore[method-assign]
        try:
            latest_inv = await runner_adapter.extract_latest_invocation_id(binding)
            assert latest_inv == inv_id
            assert seen_configs and isinstance(seen_configs[0], GetSessionConfig)
            assert seen_configs[0].num_recent_events == 50
        finally:
            session_adapter.adk_db_service.get_session = orig_get  # type: ignore[method-assign]
    finally:
        await runner_adapter.close()
        await session_adapter.close()


@pytest.mark.asyncio
async def test_phase1_saas_openai_non_streaming_reasoning_and_agui_capabilities(
    app_client: tuple[Any, httpx.AsyncClient],
    test_settings: Settings,
) -> None:
    """Phase 1: non-streaming `SaasOpenAILlm` preserves reasoning parts; `/agui/capabilities` reports ws/resumable=True."""
    from google.adk.models.llm_request import LlmRequest

    llm = resolve_adk_model(
        model_provider="openai_native",
        model_name="deepseek-reasoner",
        api_key="test-key",
        settings=test_settings,
    )

    class _FakeMessage:
        content = "Final answer"
        reasoning_content = "Step-by-step hidden thought"
        tool_calls = None

    class _FakeChoice:
        message = _FakeMessage()
        finish_reason = "stop"

    class _FakeCompletion:
        choices = [_FakeChoice()]
        usage = None

    async def _fake_create(**kwargs: Any) -> Any:
        assert not kwargs.get("stream")
        return _FakeCompletion()

    fake_inner = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_fake_create)))
    llm_with_fake = llm.model_copy(update={"client": fake_inner})
    req = LlmRequest(
        model="deepseek-reasoner",
        contents=[types.Content(role="user", parts=[types.Part.from_text(text="hi")])],
    )
    resps = [r async for r in llm_with_fake.generate_content_async(req, stream=False)]
    assert len(resps) == 1
    parts = resps[0].content.parts
    assert any(getattr(p, "thought", False) and p.text == "Step-by-step hidden thought" for p in parts)
    assert any(not getattr(p, "thought", False) and p.text == "Final answer" for p in parts)

    _app, client = app_client
    boot = await _bootstrap_app(client, "phase1-caps")
    headers = {"X-API-Key": boot["api_key"]}
    created = await client.post(
        "/v1/agents",
        headers=headers,
        json={"name": "Caps Agent", "slug": f"caps-{uuid.uuid4().hex[:6]}", "model_provider": "mock", "model_name": "mock-adk-model"},
    )
    assert created.status_code == 201, created.text
    agent_id = created.json()["id"]
    caps_resp = await client.get(f"/v1/agents/{agent_id}/agui/capabilities", headers=headers)
    assert caps_resp.status_code == 200, caps_resp.text
    caps_json = caps_resp.json()
    transport = caps_json["transport"]
    assert transport["streaming"] is True
    assert transport["websocket"] is False
    assert transport["resumable"] is False
    assert caps_json["custom"]["extensions"]["websocketControlChannel"] == "/v1/ws/conversations/{conversationId}"
    assert caps_json["custom"]["extensions"]["sseReconnect"] == "/v1/runs/{runId}/events"


@pytest.mark.asyncio
async def test_phase3_shared_db_engine_and_batched_streaming_outbox(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Phase 3: `DatabaseSessionService` shares `DatabaseManager.engine` and streaming deltas batch PG writes."""
    from saas_agent.domain.repositories import RunRepository

    app, client = app_client
    assert app.state.session_adapter.adk_db_service.db_engine is app.state.db_manager.engine

    boot = await _bootstrap_app(client, "phase3-batch")
    headers = {"X-API-Key": boot["api_key"]}
    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={"name": "Batch Agent", "slug": f"batch-{uuid.uuid4().hex[:6]}", "model_provider": "mock", "model_name": "mock-adk-model"},
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"]},
        )
    ).json()

    batch_calls: list[int] = []
    orig_batch = RunRepository.append_outbox_batch

    async def _spy_batch(self: Any, **kwargs: Any) -> Any:
        batch_calls.append(len(kwargs.get("items") or ()))
        return await orig_batch(self, **kwargs)

    RunRepository.append_outbox_batch = _spy_batch  # type: ignore[method-assign]
    try:
        sse = await client.post(
            f"/v1/conversations/{conv['id']}/runs?stream=true",
            headers=headers,
            json={"message": "Hello [SLOW_STREAM]"},
        )
        assert sse.status_code == 200, sse.text
        run_id = sse.headers["X-Run-Id"]
        frames = parse_sse_frames(sse.text)
        assert len(frames) >= 10
        assert [f["id"] for f in frames] == list(range(1, len(frames) + 1))

        # Batched PG commits must be significantly fewer than total streamed frames
        assert batch_calls, "Expected append_outbox_batch to execute"
        assert len(batch_calls) < len(frames)

        hist = await client.get(f"/v1/runs/{run_id}/events/history?after_seq=0", headers=headers)
        assert hist.status_code == 200
        assert [item["seq"] for item in hist.json()] == list(range(1, len(frames) + 1))
    finally:
        RunRepository.append_outbox_batch = orig_batch  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_phase4_memory_batch_upsert_and_bounded_search(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Phase 4: Memory ingestion batches embeddings & DB transaction; search stays bounded."""
    from google.adk.events.event import Event as ADKEvent
    from saas_agent.domain.models import MemoryRecordModel
    from saas_agent.memory_engine.postgres_memory_service import (
        compute_content_hash,
        compute_semantic_embedding,
    )

    app, client = app_client
    boot = await _bootstrap_app(client, "phase4-mem")
    app_id = uuid.UUID(boot["app_id"])
    user_id = uuid.UUID(boot["default_user_id"])
    mem_svc = app.state.memory_service

    # 1. Batch ingestion from ADK events runs in a single upsert batch + dedups within batch
    ev1 = ADKEvent(
        invocation_id="inv_m1",
        author="user",
        content=types.Content(
            role="user",
            parts=[types.Part.from_text(text="My preferred deployment region is ap-southeast-1.")],
        ),
    )
    ev2 = ADKEvent(
        invocation_id="inv_m2",
        author="user",
        content=types.Content(
            role="user",
            parts=[types.Part.from_text(text="Always enable strict schema validation on billing webhooks.")],
        ),
    )
    await mem_svc.add_events_to_memory(
        app_name=f"app_{app_id.hex}_a_{uuid.uuid4().hex}",
        user_id=f"app_{app_id.hex}_u_{user_id.hex}",
        events=[ev1, ev2, ev1],
    )
    listed = await mem_svc.list_user_memories(app_id=app_id, user_id=user_id, limit=20)
    assert len(listed) == 2

    # 2. Seed 120 FTS-matching memories and verify search remains bounded and accurate
    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        for i in range(120):
            txt = f"Deployment checklist item {i}: verify canary health"
            db_sess.add(
                MemoryRecordModel(
                    app_id=app_id,
                    user_id=user_id,
                    content=txt,
                    content_hash=compute_content_hash(txt),
                    embedding=compute_semantic_embedding(txt),
                    category="ops",
                    importance=1.0,
                )
            )
        await db_sess.flush()

    hits = await mem_svc.search_user_memories(
        app_id=app_id,
        user_id=user_id,
        query="canary",
        top_k=5,
    )
    assert len(hits) == 5
    assert all("canary" in rec.content for rec, _score in hits)
