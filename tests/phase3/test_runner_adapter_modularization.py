"""Regression tests confirming `runner_adapter.py` modularization preserves all contracts."""

from __future__ import annotations

import pathlib
from types import SimpleNamespace
from typing import Any
import uuid

from ag_ui.core import EventType, RunAgentInput, RunFinishedEvent, RunStartedEvent
from google.adk.agents.llm_agent import LlmAgent
from google.adk.agents.live_request_queue import LiveRequestQueue
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.genai import types
import pytest

from saas_agent.agent_runtime import runner_adapter as ra_mod
from saas_agent.agent_runtime.agent_spec import AgentNodeSpec
from saas_agent.agent_runtime.runner import tree_utils
from saas_agent.agent_runtime.runner_adapter import ADKRunnerAdapter
from saas_agent.config import Settings
from saas_agent.domain.models import AdkSessionBindingModel, AgentModel


class _StubLlm(BaseLlm):
    model: str = "stub-model"

    async def generate_content_async(self, llm_request: Any, stream: bool = False):
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part.from_text(text="ok")])
        )


def _make_agent_model(config: dict[str, Any] | None = None) -> AgentModel:
    return AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug="mod_test_agent",
        name="Mod Test Agent",
        description="Test agent",
        template_type="llm_assistant",
        model_provider="openai",
        model_name="gpt-4o-mini",
        system_instruction="You are helpful.",
        temperature=0.0,
        memory_enabled=False,
        enabled_tools=[],
        skills=[],
        mcp_servers=[],
        config=config or {},
    )


def _make_session_binding(agent_model: AgentModel) -> AdkSessionBindingModel:
    return AdkSessionBindingModel(
        id=uuid.uuid4(),
        app_id=agent_model.app_id,
        user_id=uuid.uuid4(),
        conversation_id=uuid.uuid4(),
        agent_id=agent_model.id,
        adk_app_name=f"app_{agent_model.app_id.hex[:8]}",
        adk_user_id=f"u_{uuid.uuid4().hex[:8]}",
        adk_session_id=f"s_{uuid.uuid4().hex[:8]}",
    )


def test_reexports_and_shared_langgraph_registry_identity() -> None:
    expected_exports = [
        "ADKRunnerAdapter",
        "resolve_adk_model",
        "_LANGGRAPH_REGISTRY",
        "register_langgraph",
        "_ensure_default_langgraph_registered",
        "_resolve_registered_langgraph",
        "_OPENAI_REASONING_PROVIDERS",
        "_resolve_planner",
        "_WhitespaceMessageGuard",
        "_build_interrupt_for_tool_call",
        "_extract_adk_supplemental_agui_events",
        "_AGUIProtocolGateError",
        "_parse_tool_result_dict",
        "_format_resume_entry_payload",
        "_shallow_copy_workflow_graph",
        "_shallow_copy_agent_tree",
        "_tool_declaration_name",
        "_sanitize_agent_tree_tools",
        "_sanitize_adk_agent_name",
        "_collect_output_schema_agent_names",
        "_tree_contains_agui_toolset",
        "_replace_agui_toolsets_in_tree",
        "get_transfer_targets",
        "_BlueprintCacheEntry",
    ]
    for symbol in expected_exports:
        assert hasattr(ra_mod, symbol), f"Missing re-export: {symbol}"

    assert ra_mod._LANGGRAPH_REGISTRY is tree_utils._LANGGRAPH_REGISTRY

    expected_adapter_members = [
        "acquire_blueprint_lease",
        "invalidate_agent_blueprint",
        "invalidate_and_broadcast",
        "start_cache_invalidation_listener",
        "stop_cache_invalidation_listener",
        "close",
        "_build_generate_content_config",
        "_parse_static_instruction",
        "_apply_require_confirmation",
        "_build_instruction",
        "_extract_ui_widget_events",
        "_build_llm_agent_from_spec",
        "_resolve_node_credentials",
        "_build_remote_a2a_agent",
        "build_ephemeral_llm_node",
        "close_unpooled_node_toolsets",
        "build_adk_agent_tree",
        "_MANAGED_AGENT_SERVER_BUILTIN_TOOLS",
        "_build_managed_agent_tools",
        "_resolve_node_kb_tools",
        "_build_node_tools_and_skills",
        "_build_adk_agent_tree_uncached",
        "_has_active_compaction",
        "_build_compaction_config",
        "_build_adk_run_config",
        "_build_context_cache_config",
        "_extract_predict_state",
        "build_resumable_adk_app",
        "ensure_production_services",
        "create_runner",
        "build_mcp_server",
        "extract_latest_invocation_id",
        "_ADK_PROTOCOL_HITL_TOOLS",
        "close_app_plugins",
        "_is_internal_state_key",
        "_build_state_delta_event",
        "_build_state_snapshot_event",
        "_prepare_bridge_plugins",
        "close_app_resources",
        "close_runner",
        "_close_runner_and_plugins",
        "_stream_runner_with_translator",
        "resolve_allowed_scoped_state_keys",
        "_prepare_direct_run_invocation",
        "_run_credential_resume_direct",
        "_detect_credential_resume_from_session",
        "run_agui_stream",
        "resume_adk_invocation_stream",
        "rewind_session_async",
        "resolve_live_architecture",
        "_detect_tree_live_architecture",
        "_validate_live_agent_tree",
        "run_live_stream",
    ]
    for member in expected_adapter_members:
        assert hasattr(ADKRunnerAdapter, member), f"Missing ADKRunnerAdapter member: {member}"


def test_runner_submodule_line_budgets() -> None:
    root = pathlib.Path(__file__).resolve().parents[2] / "src" / "saas_agent" / "agent_runtime"
    facade = root / "runner_adapter.py"
    submodules = sorted((root / "runner").glob("*.py"))
    assert len(submodules) == 11
    assert len(facade.read_text(encoding="utf-8").splitlines()) < 200
    for path in submodules:
        line_count = len(path.read_text(encoding="utf-8").splitlines())
        assert line_count < 900, f"{path.name} exceeded 900 lines ({line_count})"


def test_resolve_adk_model_monkeypatch_honored_across_builders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def _fake_resolve(**kwargs: Any) -> BaseLlm:
        calls.append(str(kwargs.get("model_name")))
        return _StubLlm(model=str(kwargs.get("model_name") or "stub"))

    monkeypatch.setattr(ra_mod, "resolve_adk_model", _fake_resolve)

    adapter = ADKRunnerAdapter(
        session_adapter=SimpleNamespace(),  # type: ignore[arg-type]
        settings=Settings(agent_blueprint_cache_size=0),
    )
    agent_model = _make_agent_model(
        config={
            "events_compaction": {
                "enabled": True,
                "compaction_interval": 4,
                "overlap_size": 1,
                "summarizer_model_name": "stub-summarizer",
            }
        }
    )

    built_tree = adapter.build_adk_agent_tree(agent_model, include_agui_toolset=False)
    assert isinstance(built_tree, LlmAgent)
    assert isinstance(built_tree.model, _StubLlm)

    ephemeral_spec = AgentNodeSpec(
        name="ephemeral_child",
        description="child",
        instruction="Help briefly.",
        model_provider="openai",
        model_name="stub-ephemeral",
        mode="single_turn",
    )
    ephemeral_node = adapter.build_ephemeral_llm_node(
        ephemeral_spec,
        root_agent_model=agent_model,
    )
    assert isinstance(ephemeral_node.model, _StubLlm)

    compaction_cfg = adapter._build_compaction_config(agent_model)
    assert compaction_cfg is not None
    assert calls == ["gpt-4o-mini", "stub-ephemeral", "stub-summarizer"]


@pytest.mark.asyncio
async def test_stream_runner_with_translator_monkeypatch_honored_across_entrypoints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream_calls: list[str] = []

    async def _fake_stream(self: Any, **kwargs: Any):
        stream_calls.append(str(kwargs["run_id"]))
        yield RunStartedEvent(
            type=EventType.RUN_STARTED,
            thread_id=str(kwargs["business_thread_id"]),
            run_id=str(kwargs["run_id"]),
        )
        yield RunFinishedEvent(
            type=EventType.RUN_FINISHED,
            thread_id=str(kwargs["business_thread_id"]),
            run_id=str(kwargs["run_id"]),
        )

    class _DummySessionProxy:
        async def get_session(self, **kwargs: Any) -> Any:
            return SimpleNamespace(state={}, events=[])

        async def append_event(self, *args: Any, **kwargs: Any) -> None:
            return None

    class _DummySessionAdapter:
        def build_guarded_proxy(self, binding: Any) -> _DummySessionProxy:
            return _DummySessionProxy()

    monkeypatch.setattr(ADKRunnerAdapter, "_stream_runner_with_translator", _fake_stream)
    monkeypatch.setattr(ra_mod, "resolve_adk_model", lambda **kw: _StubLlm(model="stub"))

    adapter = ADKRunnerAdapter(
        session_adapter=_DummySessionAdapter(),  # type: ignore[arg-type]
        settings=Settings(agent_blueprint_cache_size=0),
    )
    agent_model = _make_agent_model()
    binding = _make_session_binding(agent_model)

    run_input = RunAgentInput(
        thread_id=str(binding.conversation_id),
        run_id="run-agui-1",
        state={},
        messages=[],
        tools=[],
        context=[],
        forwarded_props={},
    )
    agui_events = [
        ev
        async for ev in adapter.run_agui_stream(
            agent_model=agent_model,
            session_binding=binding,
            run_input=run_input,
        )
    ]
    assert [e.type for e in agui_events] == [EventType.RUN_STARTED, EventType.RUN_FINISHED]

    resume_events = [
        ev
        async for ev in adapter.resume_adk_invocation_stream(
            agent_model=agent_model,
            session_binding=binding,
            business_thread_id=str(binding.conversation_id),
            run_id="run-resume-1",
            adk_invocation_id="inv-123",
        )
    ]
    assert [e.type for e in resume_events] == [EventType.RUN_STARTED, EventType.RUN_FINISHED]

    live_events = [
        ev
        async for ev in adapter.run_live_stream(
            agent_model=agent_model,
            session_binding=binding,
            live_request_queue=LiveRequestQueue(),
            business_thread_id=str(binding.conversation_id),
            run_id="run-live-1",
        )
    ]
    assert [e.type for e in live_events] == [EventType.RUN_STARTED, EventType.RUN_FINISHED]
    assert stream_calls == ["run-agui-1", "run-resume-1", "run-live-1"]
