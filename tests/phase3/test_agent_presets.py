"""Tests for deep-search preset state interpolation fix and `/v1/agents/presets` API."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from saas_agent.agent_runtime.agent_spec import validate_agent_config_payload
from saas_agent.agent_runtime.graph_workflow import (
    _build_human_input_node,
    _build_router_node,
    build_declarative_graph_workflow,
)
from saas_agent.agent_runtime.presets import (
    AMBIENT_APPROVAL_REVIEW_INSTRUCTION,
    DEEP_RESEARCH_ROOT_INSTRUCTION,
    KNOWLEDGE_RAG_INSTRUCTION,
    KNOWLEDGE_RAG_STRICT_INSTRUCTION,
    VOICE_ASSISTANT_INSTRUCTION,
    build_deep_research_agent_config,
    list_agent_presets,
    resolve_agent_preset,
)
from saas_agent.agent_runtime.runner_adapter import ADKRunnerAdapter
from saas_agent.agent_runtime.session_adapter import AppScopedSessionAdapter
from saas_agent.api_gateway.auth import PrincipalContext, get_current_principal
from saas_agent.api_gateway.routers import agents as agents_router
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError
from saas_agent.domain.models import AgentModel, utcnow


def _index_nodes(cfg: dict) -> dict[str, dict]:
    found: dict[str, dict] = {}
    for sa in cfg.get("sub_agents") or []:
        found[sa["name"]] = sa
        wf = sa.get("workflow")
        if isinstance(wf, dict):
            for node in wf.get("nodes") or []:
                found[node["name"]] = node
                sub_wf = node.get("workflow")
                if isinstance(sub_wf, dict):
                    for sub_node in sub_wf.get("nodes") or []:
                        found[sub_node["name"]] = sub_node
    return found


def test_deep_research_state_interpolation_placeholders() -> None:
    cfg = build_deep_research_agent_config(
        search_tools=["google_search"],
        knowledge_base_ids=["kb-1"],
        max_search_iterations=2,
    )
    validate_agent_config_payload(
        config=cfg,
        model_provider="mock",
        model_name="mock-model",
    )
    nodes = _index_nodes(cfg)

    assert "{research_plan?}" in nodes["plan_generator"]["instruction"]
    assert "{research_plan}" in nodes["section_planner"]["instruction"]
    assert "{research_plan}" in nodes["section_researcher"]["instruction"]
    assert "{section_research_findings}" in nodes["research_evaluator"]["instruction"]
    assert "{research_plan?}" in nodes["research_evaluator"]["instruction"]
    assert "{research_evaluation}" in nodes["enhanced_search_executor"]["instruction"]
    assert "{section_research_findings}" in nodes["enhanced_search_executor"]["instruction"]

    composer = nodes["report_composer_with_citations"]
    assert composer["include_contents"] == "none"
    for placeholder in (
        "{research_plan}",
        "{report_sections}",
        "{section_research_findings}",
        "{sources?}",
    ):
        assert placeholder in composer["instruction"]


def test_preset_registry_listing_and_param_validation() -> None:
    catalog = list_agent_presets()
    assert any(item["id"] == "deep_research" for item in catalog)

    bp = resolve_agent_preset(
        "DEEP_RESEARCH",
        {"search_tools": ["google_search"], "max_search_iterations": 4},
    )
    assert bp.template_type == "llm_assistant"
    assert bp.system_instruction == DEEP_RESEARCH_ROOT_INSTRUCTION
    assert bp.enabled_tools == []
    assert [sa["name"] for sa in bp.config["sub_agents"]] == [
        "plan_generator",
        "research_pipeline",
    ]

    with pytest.raises(DomainError, match="Unknown agent preset"):
        resolve_agent_preset("does_not_exist")
    with pytest.raises(DomainError, match="Unknown preset_params"):
        resolve_agent_preset("deep_research", {"bogus": 1})
    with pytest.raises(DomainError, match="max_search_iterations"):
        resolve_agent_preset("deep_research", {"max_search_iterations": 0})
    with pytest.raises(DomainError, match="max_search_iterations"):
        resolve_agent_preset("deep_research", {"max_search_iterations": True})
    with pytest.raises(DomainError, match="search_tools"):
        resolve_agent_preset("deep_research", {"search_tools": "google_search"})


def test_create_agent_request_expands_preset_and_honors_overrides() -> None:
    req = agents_router.CreateAgentRequest(
        slug="deep-research-bot",
        name="Deep Research Bot",
        preset="deep_research",
        preset_params={"max_search_iterations": 2},
    )
    assert req.template_type == "llm_assistant"
    assert req.system_instruction == DEEP_RESEARCH_ROOT_INSTRUCTION
    assert req.enabled_tools == []
    assert req.config["output_key"] == "research_plan"
    assert [sa["name"] for sa in req.config["sub_agents"]] == [
        "plan_generator",
        "research_pipeline",
    ]

    # Explicit overrides win without losing preset sub_agents
    overridden = agents_router.CreateAgentRequest(
        slug="custom-dr",
        name="Custom DR",
        preset="deep_research",
        system_instruction="Custom coordinator prompt.",
        config={"enable_agui_frontend_tools": True},
    )
    assert overridden.system_instruction == "Custom coordinator prompt."
    assert overridden.config["enable_agui_frontend_tools"] is True
    assert len(overridden.config["sub_agents"]) == 2

    with pytest.raises(ValidationError):
        agents_router.CreateAgentRequest(
            slug="bad-dr",
            name="Bad DR",
            preset="unknown_preset",
        )


def test_agents_presets_route_not_shadowed_and_creates_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_id = uuid.uuid4()
    user_id = uuid.uuid4()
    captured_create: dict = {}

    class _FakeRepo:
        def __init__(self, _sess) -> None:
            pass

        async def create_agent(self, **kwargs):
            captured_create.update(kwargs)
            now = utcnow()
            return SimpleNamespace(
                id=uuid.uuid4(),
                app_id=kwargs["app_id"],
                slug=kwargs["slug"],
                name=kwargs["name"],
                description=kwargs.get("description"),
                template_type=kwargs["template_type"],
                system_instruction=kwargs["system_instruction"],
                model_provider=kwargs["model_provider"],
                model_name=kwargs["model_name"],
                temperature=kwargs["temperature"],
                enabled_tools=kwargs["enabled_tools"],
                mcp_servers=kwargs["mcp_servers"],
                skills=kwargs["skills"],
                plugins=kwargs["plugins"],
                memory_enabled=kwargs["memory_enabled"],
                publish_status=kwargs["publish_status"],
                published_version=1 if kwargs["publish_status"] == "published" else None,
                is_active=True,
                version=1,
                config=kwargs["config"],
                created_at=now,
                updated_at=now,
            )

    audit_spy = SimpleNamespace(record_event=AsyncMock())
    monkeypatch.setattr("saas_agent.api_gateway.routers.agents.AgentRepository", _FakeRepo)
    monkeypatch.setattr(
        "saas_agent.api_gateway.routers.agents.AuditLogRepository",
        lambda _sess: audit_spy,
    )
    monkeypatch.setattr(
        "saas_agent.api_gateway.routers.agents.resolve_app_default_model",
        AsyncMock(return_value=("mock", "mock-model")),
    )
    monkeypatch.setattr(
        "saas_agent.api_gateway.routers.agents._validate_tree_knowledge_base_ids",
        AsyncMock(return_value=None),
    )

    db_manager = MagicMock()

    @asynccontextmanager
    async def _ctx(*, app_id=None):
        del app_id
        yield SimpleNamespace()

    db_manager.session = _ctx

    api = FastAPI()
    api.state.db_manager = db_manager
    api.state.settings = Settings(environment="development")
    api.dependency_overrides[get_current_principal] = lambda: PrincipalContext(
        app_id=app_id,
        user_id=user_id,
        scopes=["agents:read", "agents:write"],
    )
    api.include_router(agents_router.router)

    client = TestClient(api)
    presets_res = client.get("/v1/agents/presets")
    assert presets_res.status_code == 200, presets_res.text
    ids = [item["id"] for item in presets_res.json()]
    assert "deep_research" in ids
    assert "knowledge_rag" in ids
    assert "voice_assistant" in ids
    assert "ambient_approval_workflow" in ids

    create_res = client.post(
        "/v1/agents",
        json={
            "slug": "my-deep-researcher",
            "name": "My Deep Researcher",
            "preset": "deep_research",
            "preset_params": {"max_search_iterations": 2},
        },
    )
    assert create_res.status_code == 201, create_res.text
    assert captured_create["system_instruction"] == DEEP_RESEARCH_ROOT_INSTRUCTION
    assert captured_create["enabled_tools"] == []
    assert [sa["name"] for sa in captured_create["config"]["sub_agents"]] == [
        "plan_generator",
        "research_pipeline",
    ]
    assert audit_spy.record_event.await_args.kwargs["details"]["preset"] == "deep_research"


def test_knowledge_rag_preset_resolution_validation_and_expansion() -> None:
    catalog_ids = [item["id"] for item in list_agent_presets()]
    assert "knowledge_rag" in catalog_ids

    default_bp = resolve_agent_preset("knowledge_rag")
    assert default_bp.template_type == "llm_assistant"
    assert default_bp.system_instruction == KNOWLEDGE_RAG_STRICT_INSTRUCTION
    assert default_bp.enabled_tools == []
    assert default_bp.config == {
        "enable_agui_frontend_tools": False,
        "knowledge_base_ids": ["*"],
    }
    validate_agent_config_payload(
        config=default_bp.config,
        model_provider="mock",
        model_name="mock-model",
    )

    custom_bp = resolve_agent_preset(
        "knowledge_rag",
        {
            "knowledge_base_ids": ["kb-1"],
            "knowledge_filters": {"fixed_filters": {"lang": "zh"}},
            "strict_grounding": False,
        },
    )
    assert custom_bp.system_instruction == KNOWLEDGE_RAG_INSTRUCTION
    assert custom_bp.config["knowledge_base_ids"] == ["kb-1"]
    assert custom_bp.config["knowledge_filters"] == {"fixed_filters": {"lang": "zh"}}
    validate_agent_config_payload(
        config=custom_bp.config,
        model_provider="mock",
        model_name="mock-model",
    )

    with pytest.raises(DomainError, match="Unknown preset_params"):
        resolve_agent_preset("knowledge_rag", {"unknown": 1})
    with pytest.raises(DomainError, match="non-empty list"):
        resolve_agent_preset("knowledge_rag", {"knowledge_base_ids": []})
    with pytest.raises(DomainError, match="JSON object"):
        resolve_agent_preset("knowledge_rag", {"knowledge_filters": "bad"})
    with pytest.raises(DomainError, match="boolean"):
        resolve_agent_preset("knowledge_rag", {"strict_grounding": "yes"})

    req = agents_router.CreateAgentRequest(
        slug="kb-qa",
        name="KB QA",
        preset="knowledge_rag",
        preset_params={"knowledge_base_ids": ["*"]},
        config={"enable_agui_frontend_tools": True},
    )
    assert req.system_instruction == KNOWLEDGE_RAG_STRICT_INSTRUCTION
    assert req.enabled_tools == []
    assert req.config["knowledge_base_ids"] == ["*"]
    assert req.config["enable_agui_frontend_tools"] is True


def test_voice_assistant_preset_validation_and_run_config(
    test_settings: Settings,
) -> None:
    catalog_ids = [item["id"] for item in list_agent_presets()]
    assert "voice_assistant" in catalog_ids

    s2s_bp = resolve_agent_preset("voice_assistant", {"voice_name": "Aoede"})
    assert s2s_bp.system_instruction == VOICE_ASSISTANT_INSTRUCTION
    assert s2s_bp.enabled_tools == []
    assert s2s_bp.config["live"]["mode"] == "speech_to_speech"
    assert (
        s2s_bp.config["run_config"]["speech_config"]["voice_config"]["prebuilt_voice_config"]["voice_name"]
        == "Aoede"
    )
    validate_agent_config_payload(
        config=s2s_bp.config,
        model_provider="mock",
        model_name="mock-model",
    )

    cascade_bp = resolve_agent_preset(
        "voice_assistant",
        {
            "mode": "cascade",
            "voice_name": "Kore",
            "stt": {"provider": "mock"},
            "tts": {"provider": "mock"},
            "knowledge_base_ids": ["kb-1"],
            "idle_timeout_seconds": 120,
        },
    )
    assert cascade_bp.config["live"]["mode"] == "cascade"
    assert cascade_bp.config["live"]["tts"]["voice"] == "Kore"
    assert cascade_bp.config["knowledge_base_ids"] == ["kb-1"]
    validate_agent_config_payload(
        config=cascade_bp.config,
        model_provider="mock",
        model_name="mock-model",
    )

    with pytest.raises(DomainError, match="only allowed when mode == 'cascade'"):
        resolve_agent_preset("voice_assistant", {"stt": {"provider": "mock"}})
    with pytest.raises(DomainError, match="Unsupported voice_assistant mode"):
        resolve_agent_preset("voice_assistant", {"mode": "invalid"})
    with pytest.raises(DomainError, match="Unknown preset_params"):
        resolve_agent_preset("voice_assistant", {"extra_key": 1})

    adapter = ADKRunnerAdapter(AppScopedSessionAdapter(test_settings), settings=test_settings)
    agent_opt_out = AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug="voice-opt-out",
        name="Voice Opt Out",
        template_type="llm_assistant",
        model_provider="mock",
        model_name="mock-model",
        system_instruction=VOICE_ASSISTANT_INSTRUCTION,
        enabled_tools=[],
        skills=[],
        mcp_servers=[],
        plugins=[],
        config={"run_config": {"context_window_compression": False}},
        version=1,
    )
    rc_opt_out = adapter._build_adk_run_config(agent_opt_out)
    assert rc_opt_out.context_window_compression is None


@pytest.mark.asyncio
async def test_live_runner_auto_enables_sliding_window_compression(
    test_settings: Settings,
) -> None:
    adapter = ADKRunnerAdapter(AppScopedSessionAdapter(test_settings), settings=test_settings)
    agent_s2s = AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug="voice-s2s-auto",
        name="Voice S2S",
        template_type="llm_assistant",
        model_provider="mock",
        model_name="mock-model",
        system_instruction=VOICE_ASSISTANT_INSTRUCTION,
        enabled_tools=[],
        skills=[],
        mcp_servers=[],
        plugins=[],
        config={"enable_agui_frontend_tools": False},
        version=1,
    )
    captured: list = []

    async def _empty_async_gen():
        if False:
            yield None

    async def _fake_stream_runner(**kwargs):
        stub_runner = SimpleNamespace(
            run_live=lambda **rl_kw: captured.append(rl_kw["run_config"]) or _empty_async_gen()
        )
        async for _ in kwargs["adk_events_coro"](stub_runner):
            pass
        if False:
            yield None

    adapter._stream_runner_with_translator = _fake_stream_runner  # type: ignore[method-assign]
    binding = SimpleNamespace(
        app_id=agent_s2s.app_id,
        user_id=uuid.uuid4(),
        adk_app_name=f"app_{agent_s2s.app_id.hex}_a_{agent_s2s.id.hex}",
        adk_user_id=f"app_{agent_s2s.app_id.hex}_u_{uuid.uuid4().hex}",
        adk_session_id="sess-live-1",
    )

    captured.clear()
    _ = [
        evt
        async for evt in adapter.run_live_stream(
            session_binding=binding,  # type: ignore[arg-type]
            agent_model=agent_s2s,
            live_request_queue=SimpleNamespace(close=lambda: None),
            business_thread_id="t1",
            run_id="r1",
        )
    ]
    assert len(captured) == 1
    assert captured[0].context_window_compression is not None
    assert captured[0].context_window_compression.sliding_window is not None

    captured.clear()
    _ = [
        evt
        async for evt in adapter.run_live_stream(
            session_binding=binding,  # type: ignore[arg-type]
            agent_model=agent_s2s,
            live_request_queue=SimpleNamespace(close=lambda: None),
            business_thread_id="t1",
            run_id="r2",
            run_config_overrides={"context_window_compression": False},
        )
    ]
    assert len(captured) == 1
    assert captured[0].context_window_compression is None

    captured.clear()
    adapter._detect_tree_live_architecture = lambda _root: "cascade"  # type: ignore[method-assign]
    _ = [
        evt
        async for evt in adapter.run_live_stream(
            session_binding=binding,  # type: ignore[arg-type]
            agent_model=agent_s2s,
            live_request_queue=SimpleNamespace(close=lambda: None),
            business_thread_id="t1",
            run_id="r3",
        )
    ]
    assert len(captured) == 1
    assert captured[0].context_window_compression is None


def test_graph_workflow_numeric_router_json_extract_and_human_input_state_payload() -> None:
    router_node = _build_router_node(
        "threshold_router",
        {
            "save_parsed_to_state": "event_data",
            "rules": [
                {"field": "amount", "gte": 100, "lt": 1000, "route": "NEEDS_REVIEW"},
                {"field": "amount", "gte": 1000, "route": "ESCALATE"},
            ],
            "default_route": "AUTO_APPROVE",
        },
        retry_config=None,
        timeout=None,
    )
    ctx_low = SimpleNamespace(state={}, branch="root", invocation_id="inv-1")
    low_msg = "Event 'expense.submitted' from 'finance-app':\n{\"amount\": 45, \"submitter\": \"alice\"}"
    low_evt = next(router_node._func(low_msg, ctx_low))
    assert low_evt.actions.route == "AUTO_APPROVE"
    assert low_evt.actions.state_delta["event_data"] == {"amount": 45, "submitter": "alice"}

    ctx_mid = SimpleNamespace(state={}, branch="root", invocation_id="inv-2")
    mid_msg = "Event 'expense.submitted':\n{\"amount\": 250, \"submitter\": \"bob\"}"
    mid_evt = next(router_node._func(mid_msg, ctx_mid))
    assert mid_evt.actions.route == "NEEDS_REVIEW"
    assert mid_evt.actions.state_delta["event_data"] == {"amount": 250, "submitter": "bob"}

    ctx_high = SimpleNamespace(state={}, branch="root", invocation_id="inv-3")
    high_evt = next(router_node._func({"amount": 1500, "submitter": "carol"}, ctx_high))
    assert high_evt.actions.route == "ESCALATE"

    # Booleans must NOT coerce as numeric 1/0 for threshold rules.
    ctx_bool = SimpleNamespace(state={}, branch="root", invocation_id="inv-4")
    bool_evt = next(router_node._func({"amount": True}, ctx_bool))
    assert bool_evt.actions.route == "AUTO_APPROVE"

    human_node = _build_human_input_node(
        "manager_approval",
        {
            "message": "Please approve",
            "payload_state_key": "event_data",
        },
        retry_config=None,
        timeout=None,
    )
    h_ctx = SimpleNamespace(state={"event_data": {"amount": 250, "submitter": "bob"}})
    req_input = next(human_node._func("Medium risk review", h_ctx))
    assert req_input.payload == {
        "event_data": {"amount": 250, "submitter": "bob"},
        "previous_output": "Medium risk review",
    }


def test_ambient_approval_workflow_preset_builds_declarative_workflow() -> None:
    catalog_ids = [item["id"] for item in list_agent_presets()]
    assert "ambient_approval_workflow" in catalog_ids

    req = agents_router.CreateAgentRequest(
        slug="expense-flow",
        name="Expense Flow",
        preset="ambient_approval_workflow",
        preset_params={"threshold_field": "amount", "review_threshold": 500},
    )
    assert req.template_type == "graph_workflow"
    assert req.system_instruction == AMBIENT_APPROVAL_REVIEW_INSTRUCTION
    assert req.enabled_tools == []
    validate_agent_config_payload(
        config=req.config,
        template_type=req.template_type,
        model_provider="mock",
        model_name="mock-model",
    )

    from google.adk.agents import LlmAgent

    wf = build_declarative_graph_workflow(
        workflow_name="expense_flow",
        workflow_spec=req.config["workflow"],
        llm_node_builder=lambda spec: LlmAgent(
            name=spec["name"],
            model="gemini-2.5-flash",
            instruction=spec["instruction"],
        ),
        a2a_node_builder=lambda spec: LlmAgent(name=spec["name"], model="gemini-2.5-flash"),
    )
    assert wf.name == "expense_flow"

    with pytest.raises(DomainError, match="review_threshold"):
        resolve_agent_preset("ambient_approval_workflow", {"review_threshold": True})
    with pytest.raises(DomainError, match="threshold_field"):
        resolve_agent_preset("ambient_approval_workflow", {"threshold_field": "   "})
    with pytest.raises(DomainError, match="Unknown preset_params"):
        resolve_agent_preset("ambient_approval_workflow", {"bogus": 1})
