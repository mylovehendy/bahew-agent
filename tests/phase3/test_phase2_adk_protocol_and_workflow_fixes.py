"""Phase 2 regression tests: AG-UI interrupt/cancel/LRO protocol, workflow semantics, & tree traversal."""

from __future__ import annotations

import asyncio
import base64
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
import uuid

from ag_ui.core import (
    EventType,
    ResumeEntry,
    RunAgentInput,
    ToolMessage,
)
from google.adk.agents import LlmAgent
from google.adk.agents.mcp_instruction_provider import McpInstructionProvider
from google.adk.events.event import Event as ADKEvent
from google.adk.events.event_actions import EventActions, EventCompaction
from google.adk.tools._node_tool import NodeTool
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.base_toolset import BaseToolset
from google.adk.tools.function_tool import FunctionTool
from google.adk.tools.long_running_tool import LongRunningFunctionTool
from google.adk.tools.tool_confirmation import ToolConfirmation
from google.adk.workflow import Edge, START, Workflow
from google.adk.workflow._parallel_worker import _ParallelWorker
from google.adk.workflow._tool_node import _ToolNode
from google.genai import types
import pytest

from saas_agent.agent_runtime.a2ui_staging import StagedA2uiPlugin
from saas_agent.agent_runtime.agent_spec import AgentNodeSpec
from saas_agent.agent_runtime.delegation import DelegationCoordinator, bind_delegation_runtime
from saas_agent.agent_runtime.graph_workflow import (
    _parse_retry_config,
    build_declarative_graph_workflow,
    resolve_pydantic_model_schema,
)
from saas_agent.agent_runtime.model_router import DeterministicMockLlm
from saas_agent.agent_runtime.presets import build_deep_research_agent_config
from saas_agent.agent_runtime.runner.app_assembly import _AppAssemblyMixin
from saas_agent.agent_runtime.runner.event_helpers import (
    _extract_adk_supplemental_agui_events,
    collect_lro_tool_names,
)
from saas_agent.agent_runtime.runner.node_builder import _NodeBuilderMixin
from saas_agent.agent_runtime.runner.recovery import (
    _AGUIProtocolGateError,
    _RecoveryMixin,
    _format_resume_entry_payload,
    _parse_tool_result_and_media,
)
from saas_agent.agent_runtime.runner.tree_utils import (
    close_unpooled_node_toolsets,
    iter_agent_tree_nodes,
)
from saas_agent.agent_runtime.runner_adapter import ADKRunnerAdapter
from saas_agent.agent_runtime.session_adapter import AppScopedSessionAdapter
from saas_agent.config import Settings
from google.adk.workflow._errors import NodeInterruptedError
from saas_agent.domain.exceptions import DomainError
from saas_agent.domain.models import AdkSessionBindingModel, AgentModel


def _make_binding(app_id: uuid.UUID | None = None, user_id: uuid.UUID | None = None) -> AdkSessionBindingModel:
    aid = app_id or uuid.uuid4()
    uid = user_id or uuid.uuid4()
    return AdkSessionBindingModel(
        id=uuid.uuid4(),
        app_id=aid,
        user_id=uid,
        conversation_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        adk_app_name=f"app_{aid.hex}_a_{uuid.uuid4().hex}",
        adk_user_id=f"app_{aid.hex}_u_{uid.hex}",
        adk_session_id="sess-1",
    )


def test_wf_tool_confirmation_formats_strict_tool_confirmation_payload() -> None:
    for entry, expected in (
        (ResumeEntry(interrupt_id="wf_tool_confirmation:n1", status="cancelled"), {"confirmed": False}),
        (ResumeEntry(interrupt_id="wf_tool_confirmation:n1", status="resolved", payload=False), {"confirmed": False}),
        (ResumeEntry(interrupt_id="wf_tool_confirmation:n1", status="resolved", payload={"approved": True}), {"confirmed": True}),
        (ResumeEntry(interrupt_id="wf_tool_confirmation:n1", status="resolved", payload={"approved": True, "hint": "ok", "extra": 1}), {"confirmed": True, "hint": "ok", "payload": {"extra": 1}}),
    ):
        formatted = _format_resume_entry_payload(
            "adk_request_input", entry, interrupt_id="wf_tool_confirmation:n1"
        )
        # Must pass ADK ToolConfirmation(extra='forbid') without ValidationError
        tc = ToolConfirmation.from_response_dict(formatted)
        assert tc.confirmed is expected["confirmed"]
        assert formatted == expected


def test_parse_tool_result_preserves_inline_media_parts() -> None:
    raw_bytes = b"hello-image"
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    resp_dict, media_parts = _parse_tool_result_and_media(
        [
            {"type": "text", "text": '{"ok": true}'},
            {"type": "image", "source": {"type": "data", "mimeType": "image/png", "value": b64}},
        ]
    )
    assert resp_dict == {"ok": True}
    assert len(media_parts) == 1
    assert media_parts[0].inline_data.mime_type == "image/png"
    assert media_parts[0].inline_data.data == raw_bytes


@pytest.mark.asyncio
async def test_open_interrupts_accept_tool_message_and_reject_unknown_resume() -> None:
    rec = _RecoveryMixin()
    binding = _make_binding()
    state = {"_ag_ui_open_interrupts": {"tc_fe_1": "frontend_tool"}}
    sess = SimpleNamespace(state=state, events=[])
    proxy = SimpleNamespace(
        get_session=AsyncMock(return_value=sess),
        append_event=AsyncMock(),
    )

    # 1. Standard AG-UI ToolMessage answers open interrupt without INTERRUPT_RESUME_REQUIRED
    ri_ok = RunAgentInput(
        thread_id="t1",
        run_id="r1",
        state={},
        messages=[ToolMessage(id="tm1", role="tool", tool_call_id="tc_fe_1", content='{"done": true}')],
        tools=[],
        context=[],
        forwarded_props={},
    )
    new_msg, _inv, delta = await rec._prepare_direct_run_invocation(
        guarded_session_service=proxy,  # type: ignore[arg-type]
        session_binding=binding,
        run_input=ri_ok,
        filtered_state={},
    )
    assert new_msg is not None
    assert new_msg.parts[0].function_response.id == "tc_fe_1"
    assert delta is not None and delta["_ag_ui_open_interrupts"] == {}

    # 2. Unknown interrupt_id in resume raises UNKNOWN_INTERRUPT
    ri_bad = RunAgentInput(
        thread_id="t1",
        run_id="r2",
        state={},
        messages=[],
        tools=[],
        context=[],
        forwarded_props={},
        resume=[ResumeEntry(interrupt_id="bogus_id", status="resolved", payload={"ok": True})],
    )
    with pytest.raises(_AGUIProtocolGateError) as exc_info:
        await rec._prepare_direct_run_invocation(
            guarded_session_service=proxy,  # type: ignore[arg-type]
            session_binding=binding,
            run_input=ri_bad,
            filtered_state={},
        )
    assert exc_info.value.code == "UNKNOWN_INTERRUPT"


@pytest.mark.asyncio
async def test_extract_latest_invocation_id_skips_compaction_events() -> None:
    real_ev = ADKEvent(
        invocation_id="inv_real_turn",
        author="user",
        content=types.Content(role="user", parts=[types.Part.from_text(text="hello")]),
    )
    comp_ev = ADKEvent(
        invocation_id="comp_random_uuid_999",
        author="user",
        actions=EventActions(
            compaction=EventCompaction(
                start_timestamp=1.0,
                end_timestamp=2.0,
                compacted_content=types.Content(role="model", parts=[types.Part.from_text(text="summary")]),
            )
        ),
    )
    rec = _RecoveryMixin()
    rec._session_adapter = SimpleNamespace(
        adk_db_service=SimpleNamespace(
            get_session=AsyncMock(return_value=SimpleNamespace(events=[real_ev, comp_ev], state={}))
        )
    )
    inv_id = await rec.extract_latest_invocation_id(_make_binding())
    assert inv_id == "inv_real_turn"


def test_staged_a2ui_plugin_event_output_and_custom_metadata_merge() -> None:
    # 1. StagedA2uiPlugin must NOT suppress fallback UI widget extraction
    plugin = StagedA2uiPlugin()
    assert not bool(getattr(plugin, "_emit_ui_widgets", False))

    # 2. Event.output is emitted even when event.content is present (Workflow output_schema / mode="task")
    ev = ADKEvent(
        author="composer",
        invocation_id="inv1",
        content=types.Content(role="model", parts=[types.Part.from_text(text='{"answer": 42}')]),
        output={"answer": 42},
    )
    sup = _extract_adk_supplemental_agui_events(ev)
    assert any(e.type == EventType.CUSTOM and e.name == "adk_workflow_output" for e in sup)

    # 3. run_config.custom_metadata merges overrides instead of clobbering
    assembler = _AppAssemblyMixin()
    assembler._settings = Settings(environment="development")
    agent = AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug="meta-agent",
        name="Meta Agent",
        model_provider="mock",
        model_name="mock-model",
        config={"run_config": {"custom_metadata": {"existing_key": "keep_me"}}},
    )
    rc = assembler._build_adk_run_config(
        agent,
        overrides={"custom_metadata": {"ag_ui_context": [{"description": "d", "value": "v"}]}},
    )
    assert rc.custom_metadata == {
        "existing_key": "keep_me",
        "ag_ui_context": [{"description": "d", "value": "v"}],
    }


def test_deep_research_preset_builds_research_pipeline_as_node_tool() -> None:
    settings = Settings(environment="development")
    adapter = ADKRunnerAdapter(
        AppScopedSessionAdapter(settings),
        settings=settings,
    )
    cfg = build_deep_research_agent_config(search_tools=["google_search"])
    agent = AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug="deep-research-test",
        name="Deep Research Test",
        model_provider="mock",
        model_name="mock-model",
        template_type="llm_assistant",
        enabled_tools=[],
        mcp_servers=[],
        skills=[],
        plugins=[],
        config=cfg,
    )
    root = adapter.build_adk_agent_tree(agent)
    node_tools = [t for t in (root.tools or []) if isinstance(t, NodeTool) and t.name == "research_pipeline"]
    assert len(node_tools) == 1
    assert isinstance(node_tools[0].node, Workflow)
    wf_node_names = {
        getattr(n, "name", "")
        for n in getattr(node_tools[0].node.graph, "nodes", ())
    }
    assert {
        "section_planner",
        "section_researcher",
        "iterative_refinement_loop",
        "report_composer_with_citations",
    } <= wf_node_names


def test_workflow_tool_node_clone_hard_caps_schema_and_spec_validation() -> None:
    # 1. kind="tool" with require_confirmation=True stays _ToolNode (not unwrapped FunctionNode)
    def sample_tool(x: str) -> dict[str, Any]:
        """Run sample tool."""
        return {"echo": x}

    ft = FunctionTool(func=sample_tool)
    wf = build_declarative_graph_workflow(
        workflow_name="wf_tool_confirm",
        workflow_spec={
            "nodes": [{"kind": "tool", "name": "step_tool", "require_confirmation": True}],
            "edges": [{"from": "START", "to": ["step_tool"]}],
        },
        llm_node_builder=lambda s: LlmAgent(name=s["name"], model=DeterministicMockLlm(model="mock"), instruction="i", mode="single_turn"),
        a2a_node_builder=lambda s: MagicMock(),
        tool_resolver=lambda _s: ft,
    )
    step_nodes = [n for n in wf.graph.nodes if getattr(n, "name", "") == "step_tool"]
    assert len(step_nodes) == 1
    assert isinstance(step_nodes[0], _ToolNode)
    assert step_nodes[0].tool._require_confirmation is True

    # 2. llm_agent with retry_config/timeout uses .clone() so sub_agent.parent_agent points to new instance
    child_agent = LlmAgent(name="sub_child", model=DeterministicMockLlm(model="mock"), instruction="c")
    wf_llm = build_declarative_graph_workflow(
        workflow_name="wf_clone_check",
        workflow_spec={
            "nodes": [{"kind": "llm_agent", "name": "parent_node", "timeout": 15.0}],
            "edges": [{"from": "START", "to": ["parent_node"]}],
        },
        llm_node_builder=lambda s: LlmAgent(
            name=s["name"],
            model=DeterministicMockLlm(model="mock"),
            instruction="p",
            sub_agents=[child_agent],
        ),
        a2a_node_builder=lambda s: MagicMock(),
    )
    parent_nodes = [n for n in wf_llm.graph.nodes if getattr(n, "name", "") == "parent_node"]
    assert len(parent_nodes) == 1
    assert parent_nodes[0].sub_agents[0].parent_agent is parent_nodes[0]

    # 3. RetryConfig & max_concurrency hard ceilings
    with pytest.raises(DomainError):
        _parse_retry_config({"max_attempts": 100})
    with pytest.raises(DomainError):
        _parse_retry_config({"initial_delay": 120.0})
    with pytest.raises(DomainError):
        build_declarative_graph_workflow(
            workflow_name="wf_conc",
            workflow_spec={
                "max_concurrency": 100,
                "nodes": [{"kind": "llm_agent", "name": "a"}],
                "edges": [{"from": "START", "to": ["a"]}],
            },
            llm_node_builder=lambda s: LlmAgent(name=s["name"], model=DeterministicMockLlm(model="mock"), instruction="i", mode="single_turn"),
            a2a_node_builder=lambda s: MagicMock(),
        )

    # 4. resolve_pydantic_model_schema rejects non-object root schema and differentiates enum/nested schemas
    with pytest.raises(DomainError):
        resolve_pydantic_model_schema({"type": "array", "items": {"type": "string"}}, "BadRoot")
    s1 = resolve_pydantic_model_schema({"type": "object", "properties": {"status": {"type": "string", "enum": ["a", "b"]}}, "required": ["status"]}, "S1")
    s2 = resolve_pydantic_model_schema({"type": "object", "properties": {"status": {"type": "string", "enum": ["c", "d"]}}, "required": ["status"]}, "S2")
    assert s1 is not s2

    # 5. AgentNodeSpec rejects max_parallel_workers without parallel_worker=True
    with pytest.raises(ValueError):
        AgentNodeSpec(name="bad_pw", max_parallel_workers=4)


def test_managed_agent_sets_vertexai_false(monkeypatch: pytest.MonkeyPatch) -> None:
    from saas_agent.agent_runtime.runner.tree_builder import _AgentTreeBuilderMixin

    captured_kwargs: dict[str, Any] = {}

    class _FakeGenaiClient:
        def __init__(self, **kwargs: Any) -> None:
            captured_kwargs.update(kwargs)
            self.vertexai = bool(kwargs.get("vertexai", False))
            self._api_client = SimpleNamespace(
                vertexai=bool(kwargs.get("vertexai", False)),
                location=None,
            )

    monkeypatch.setattr("google.genai.Client", _FakeGenaiClient)

    class _Builder(_AgentTreeBuilderMixin):
        def __init__(self) -> None:
            self._settings = Settings(environment="development")

        def _build_managed_agent_tools(self, *_a: Any, **_kw: Any) -> list[Any]:
            return []

    builder = _Builder()
    agent = AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug="mg-test",
        name="mg_test",
        model_provider="gemini",
        model_name="real-managed-id",
        template_type="managed_agent",
        config={"managed_agent_id": "real-managed-id"},
    )
    builder._build_managed_agent_node(
        agent_model=agent,
        root_spec=AgentNodeSpec(name="mg_test"),
        safe_name="mg_test",
        agent_cfg=agent.config,
        api_key="AIzaFakeKey",
        api_base=None,
        extra_tools=None,
    )
    assert captured_kwargs.get("vertexai") is False


@pytest.mark.asyncio
async def test_tree_walker_lro_cleanup_confirming_toolset_and_delegation_scheduler() -> None:
    def _long_fn(x: str) -> dict[str, Any]:
        return {"x": x}

    lro_tool = LongRunningFunctionTool(func=_long_fn)
    pw_agent = LlmAgent(name="pw_agent", model=DeterministicMockLlm(model="mock"), instruction="pw", tools=[lro_tool], mode="single_turn")
    pw_node = _ParallelWorker(node=pw_agent)
    wf = Workflow(name="pw_wf", edges=[Edge(from_node=START, to_node=pw_node)])
    root = LlmAgent(name="root_nt", model=DeterministicMockLlm(model="mock"), instruction="r", tools=[NodeTool(node=wf)])

    assert "pw_agent" in {getattr(n, "name", "") for n in iter_agent_tree_nodes(root)}
    assert "_long_fn" in collect_lro_tool_names(root)

    # Cleanup invokes RemoteA2aAgent.cleanup() and McpInstructionProvider._mcp_session_manager.close()
    cleanup_called = False
    mcp_close_called = False

    class _FakeRemote:
        async def cleanup(self) -> None:
            nonlocal cleanup_called
            cleanup_called = True

    class _FakeSessionMgr:
        async def close(self) -> None:
            nonlocal mcp_close_called
            mcp_close_called = True

    async def _wrapped_inst(_ctx: Any) -> str:
        return "hi"

    _wrapped_inst._mcp_instruction_provider = SimpleNamespace(  # type: ignore[attr-defined]
        _mcp_session_manager=_FakeSessionMgr()
    )
    node_with_res = SimpleNamespace(tools=[], sub_agents=[_FakeRemote()], instruction=_wrapped_inst)
    await close_unpooled_node_toolsets(node_with_res)
    assert cleanup_called is True
    assert mcp_close_called is True

    # _apply_require_confirmation wraps BaseToolset tools without mutating underlying tool
    class _FakeTool(BaseTool):
        def __init__(self, name: str) -> None:
            super().__init__(name=name, description="desc")

    class _FakeToolset(BaseToolset):
        async def get_tools(self, readonly_context: Any = None) -> list[BaseTool]:
            return [_FakeTool("danger_op"), _FakeTool("safe_op")]

        async def close(self) -> None:
            return None

    wrapped_tools = _NodeBuilderMixin._apply_require_confirmation([_FakeToolset()], ["danger_op"])
    got = await wrapped_tools[0].get_tools()
    by_name = {t.name: t for t in got}
    assert await by_name["danger_op"].check_require_confirmation({}) is True
    assert not await by_name["safe_op"].check_require_confirmation({}, None)

    # DelegationCoordinator cleans tool_context._workflow_scheduler._state.interrupt_ids
    app_id = uuid.uuid4()
    coord = DelegationCoordinator(
        app_id=app_id,
        user_id=uuid.uuid4(),
        root_agent_model=AgentModel(
            id=uuid.uuid4(),
            app_id=app_id,
            slug="root",
            name="root",
            model_provider="mock",
            model_name="mock-model",
            enabled_tools=["spawn_subagent"],
            config={"delegation": {"allow_hitl_resurface": False}},
        ),
        runner_adapter=SimpleNamespace(
            build_ephemeral_llm_node=lambda spec, **_kw: SimpleNamespace(name=spec.name),
            close_unpooled_node_toolsets=AsyncMock(return_value=None),
            acquire_blueprint_lease=lambda _n: __import__("contextlib").nullcontext(),
        ),
    )
    wf_int_ids = {"int_wf_1", "keep_me"}

    async def _raise_int(*_a: Any, **_kw: Any) -> Any:
        raise NodeInterruptedError(interrupt_ids={"int_wf_1"})

    tool_ctx = SimpleNamespace(
        _invocation_context=SimpleNamespace(branch=None, run_config=None),
        _workflow_scheduler=SimpleNamespace(_state=SimpleNamespace(interrupt_ids=wf_int_ids)),
        function_call_id="fc_1",
        run_node=_raise_int,
    )
    with bind_delegation_runtime(coord):
        outcome = await coord.spawn_subagent(
            tool_context=tool_ctx,
            role="worker",
            instruction="do work",
            task="go",
        )
    assert outcome["error_code"] == "SUBAGENT_INTERRUPTED"
    assert wf_int_ids == {"keep_me"}


@pytest.mark.asyncio
async def test_mcp_instruction_composes_with_a2ui_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    builder = _NodeBuilderMixin()
    builder._settings = Settings(environment="development")
    inst = builder._build_instruction(
        "Default",
        {
            "mcp_instruction": {
                "url": "https://mcp.example.com/mcp",
                "prompt_name": "system_prompt",
            },
            "a2ui": {"enabled": True, "mode": "hybrid"},
        },
    )
    assert callable(inst)
    assert isinstance(getattr(inst, "_mcp_instruction_provider", None), McpInstructionProvider)
    monkeypatch.setattr(
        McpInstructionProvider,
        "__call__",
        AsyncMock(return_value="Base MCP instruction."),
    )
    merged = await inst(SimpleNamespace(state={}))
    assert "Base MCP instruction." in merged
    assert len(merged) > len("Base MCP instruction.")
