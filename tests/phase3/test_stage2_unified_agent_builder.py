"""Stage 2 Regression Tests: Unified Agent Spec & Recursive Capability Parity."""

from __future__ import annotations

from typing import Any
import uuid

from google.adk.agents import LlmAgent
from google.adk.code_executors import BuiltInCodeExecutor
from google.adk.planners import PlanReActPlanner
from google.adk.tools.mcp_tool import McpToolset
from google.adk.tools.openapi_tool import OpenAPIToolset
from google.adk.tools.skill_toolset import SkillToolset
from google.adk.workflow import START, Workflow
from pydantic import BaseModel
import pytest

from saas_agent.agent_runtime.agent_spec import tree_has_ephemeral_resources
from saas_agent.agent_runtime.builtin_tools import load_artifacts_tool
from saas_agent.agent_runtime.runner_adapter import ADKRunnerAdapter
from saas_agent.agent_runtime.session_adapter import AppScopedSessionAdapter
from saas_agent.config import Settings
from saas_agent.domain.models import AgentModel


def _make_agent(
    *,
    template_type: str = "llm_assistant",
    model_provider: str = "mock",
    model_name: str = "mock-fast",
    enabled_tools: list[str] | None = None,
    config: dict[str, Any] | None = None,
) -> AgentModel:
    return AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug=f"s2-{uuid.uuid4().hex[:6]}",
        name="Stage 2 Agent",
        template_type=template_type,
        model_provider=model_provider,
        model_name=model_name,
        system_instruction="Be concise.",
        enabled_tools=enabled_tools or [],
        skills=[],
        mcp_servers=[],
        plugins=[],
        config=config or {},
        version=1,
    )


def test_stage2_subagent_and_workflow_node_resolve_full_capabilities() -> None:
    """Sub-agents and workflow LLM nodes support MCP, Skills, OpenAPI, artifacts, callbacks, planner, and nested sub_agents."""
    settings = Settings()
    session_adapter = AppScopedSessionAdapter(settings)
    adapter = ADKRunnerAdapter(session_adapter=session_adapter, settings=settings)

    async def _cb(**_kw: Any) -> None:
        return None

    rich_child = {
        "name": "research_specialist",
        "description": "Specializes in deep research",
        "instruction": "Use MCP, skills, and artifacts.",
        "artifacts_enabled": True,
        "planner": "plan_react",
        "code_executor": "built_in",
        "callbacks": {"before_model_callback": _cb},
        "mcp_servers": [{"name": "child_mcp", "url": "https://mcp.example.com/mcp"}],
        "skills": [
            {
                "name": "child-skill",
                "description": "Child inline skill",
                "instructions": "Run child skill carefully.",
            }
        ],
        "openapi_tools": [
            {
                "spec_dict": {
                    "openapi": "3.0.0",
                    "info": {"title": "ChildAPI", "version": "1.0.0"},
                    "servers": [{"url": "https://api.example.com"}],
                    "paths": {
                        "/items": {
                            "get": {
                                "operationId": "get_items",
                                "responses": {"200": {"description": "OK"}},
                            }
                        }
                    },
                }
            }
        ],
        "sub_agents": [
            {
                "name": "nested_leaf",
                "description": "Leaf helper",
                "enabled_tools": ["get_current_time"],
            }
        ],
    }

    root_model = _make_agent(
        config={
            "enable_agui_frontend_tools": False,
            "sub_agents": [rich_child],
        }
    )
    root_tree = adapter.build_adk_agent_tree(root_model, include_agui_toolset=False)
    assert isinstance(root_tree, LlmAgent)
    assert len(root_tree.sub_agents) == 1
    sub = root_tree.sub_agents[0]
    assert isinstance(sub, LlmAgent)
    assert any(isinstance(t, McpToolset) for t in sub.tools)
    assert any(isinstance(t, SkillToolset) for t in sub.tools)
    assert any(isinstance(t, OpenAPIToolset) for t in sub.tools)
    assert load_artifacts_tool in sub.tools
    assert isinstance(sub.planner, PlanReActPlanner)
    assert isinstance(sub.code_executor, BuiltInCodeExecutor)
    assert sub.before_model_callback is _cb
    assert len(sub.sub_agents) == 1
    assert sub.sub_agents[0].name == "nested_leaf"

    # Workflow LLM node receives exact same full capability set
    wf_model = _make_agent(
        template_type="graph_workflow",
        config={
            "enable_agui_frontend_tools": False,
            "workflow": {
                "nodes": [
                    {
                        "name": "mcp_worker",
                        "kind": "llm_agent",
                        "instruction": "Work with MCP and Skill.",
                        "artifacts_enabled": True,
                        "mcp_servers": [{"name": "wf_mcp", "url": "https://mcp.example.com/mcp"}],
                        "skills": [
                            {
                                "name": "wf-skill",
                                "description": "Workflow node skill",
                                "instructions": "Execute workflow skill.",
                            }
                        ],
                    }
                ],
                "edges": [{"from": "START", "to": "mcp_worker"}],
            },
        },
    )
    wf_tree = adapter.build_adk_agent_tree(wf_model, include_agui_toolset=False)
    assert isinstance(wf_tree, Workflow)
    wf_worker = next(n for n in wf_tree.graph.nodes if getattr(n, "name", "") == "mcp_worker")
    assert isinstance(wf_worker, LlmAgent)
    assert any(isinstance(t, McpToolset) for t in wf_worker.tools)
    assert any(isinstance(t, SkillToolset) for t in wf_worker.tools)
    assert load_artifacts_tool in wf_worker.tools


def test_stage2_independent_node_byok_credentials_and_isolation() -> None:
    """Child agents with different `model_provider` resolve their own BYOK credentials and do not inherit parent's key."""
    settings = Settings()
    session_adapter = AppScopedSessionAdapter(settings)
    adapter = ADKRunnerAdapter(session_adapter=session_adapter, settings=settings)

    model = _make_agent(
        model_provider="mock",
        model_name="mock-fast",
        config={
            "enable_agui_frontend_tools": False,
            "sub_agents": [
                {
                    "name": "openai_sub",
                    "model_provider": "openai",
                    "model_name": "gpt-5.6-sol",
                    "instruction": "OpenAI helper.",
                },
                {
                    "name": "other_sub",
                    "model_provider": "openai_compatible",
                    "model_name": "custom-m",
                    "instruction": "No key fallback.",
                },
            ],
        },
    )
    tree = adapter.build_adk_agent_tree(
        model,
        api_key="root-mock-secret",
        api_base="https://root.mock.local",
        provider_credentials={
            ("openai", "gpt-5.6-sol"): ("sk-sub-openai-secret", "https://api.openai.com/v1"),
        },
        include_agui_toolset=False,
    )
    assert isinstance(tree, LlmAgent)
    sub_openai = next(s for s in tree.sub_agents if s.name == "openai_sub")
    sub_other = next(s for s in tree.sub_agents if s.name == "other_sub")

    sub_openai_args = getattr(sub_openai.model, "_additional_args", {})
    sub_other_args = getattr(sub_other.model, "_additional_args", {})
    assert sub_openai_args.get("api_key") == "sk-sub-openai-secret"
    assert sub_openai_args.get("api_base") == "https://api.openai.com/v1"
    # Unconfigured distinct provider must not silently receive root's mock key
    assert sub_other_args.get("api_key") != "root-mock-secret"


def test_stage2_default_workflow_nodes_inherit_callbacks_planner_and_isolate_tools() -> None:
    """Default sequential/parallel/loop template nodes flow through unified builder with independent tools & callbacks."""
    settings = Settings()
    session_adapter = AppScopedSessionAdapter(settings)
    adapter = ADKRunnerAdapter(session_adapter=session_adapter, settings=settings)

    async def _cb(**_kw: Any) -> None:
        return None

    par_model = _make_agent(
        template_type="parallel_workflow",
        enabled_tools=["calculate_math"],
        config={
            "planner": "plan_react",
            "callbacks": {"before_model_callback": _cb},
            "require_confirmation_tools": ["calculate_math"],
        },
    )
    par_tree = adapter.build_adk_agent_tree(par_model, include_agui_toolset=True)
    assert isinstance(par_tree, Workflow)
    branches = [
        n
        for n in par_tree.graph.nodes
        if isinstance(n, LlmAgent) and n.name.endswith(("_branch_a", "_branch_b"))
    ]
    assert len(branches) == 2
    assert branches[0].tools is not branches[1].tools
    for b in branches:
        assert isinstance(b.planner, PlanReActPlanner)
        assert b.before_model_callback is _cb
        math_tool = next(t for t in b.tools if getattr(t, "name", None) == "calculate_math")
        assert bool(getattr(math_tool, "_require_confirmation", False)) is True

    # Loop workflow with chat sub-agent clones cleanly via ADK clone()
    loop_model = _make_agent(
        template_type="loop_workflow",
        config={
            "sub_agents": [
                {
                    "name": "loop_chat_worker",
                    "mode": "chat",
                    "instruction": "Work",
                }
            ]
        },
    )
    loop_tree = adapter.build_adk_agent_tree(loop_model, include_agui_toolset=False)
    assert isinstance(loop_tree, Workflow)
    loop_worker = next(
        n for n in loop_tree.graph.nodes if getattr(n, "name", "") == "loop_chat_worker"
    )
    assert isinstance(loop_worker, LlmAgent)
    assert loop_worker.mode == "single_turn"


def test_stage2_output_schema_and_nested_ephemeral_cache_bypass() -> None:
    """`output_schema` dicts compile into Pydantic BaseModels and nested ephemeral resources bypass cache."""
    settings = Settings(agent_blueprint_cache_size=8)
    session_adapter = AppScopedSessionAdapter(settings)
    adapter = ADKRunnerAdapter(session_adapter=session_adapter, settings=settings)

    schema_agent = _make_agent(
        config={
            "enable_agui_frontend_tools": False,
            "output_schema": {
                "type": "object",
                "properties": {"verdict": {"type": "string"}},
                "required": ["verdict"],
            },
        }
    )
    built = adapter.build_adk_agent_tree(schema_agent, include_agui_toolset=False)
    assert isinstance(built, LlmAgent)
    assert isinstance(built.output_schema, type) and issubclass(built.output_schema, BaseModel)
    assert "verdict" in built.output_schema.model_fields

    nested_env_agent = _make_agent(
        config={
            "enable_agui_frontend_tools": False,
            "sub_agents": [
                {
                    "name": "sandbox_sub",
                    "environments": [{"type": "e2b", "api_key": "dummy"}],
                }
            ],
        }
    )
    assert tree_has_ephemeral_resources(nested_env_agent) is True


@pytest.mark.asyncio
async def test_stage2_api_validation_and_multi_provider_tree_byok(app_client) -> None:
    """API rejects typo/malformed agent configs with 422, and coordinator resolves tree BYOK keys."""
    app, client = app_client
    boot = (
        await client.post("/v1/apps", json={"slug": "s2-app", "name": "Stage 2 App"})
    ).json()
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    app_id = uuid.UUID(boot["app_id"])

    # Invalid config typo caught at registration (422) instead of exploding at run time
    bad_typo = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": "bad-typo-agent",
            "name": "Bad Typo",
            "config": {"callback": {"before_model_callback": "log_prompt"}},
        },
    )
    assert bad_typo.status_code == 422

    bad_mcp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": "bad-mcp-agent",
            "name": "Bad MCP",
            "mcp_servers": ["https://mcp.example.com"],  # must be object
        },
    )
    assert bad_mcp.status_code == 422

    # Register multi-provider BYOK credentials and resolve full tree credentials
    cred_resp = await client.post(
        "/v1/credentials",
        headers={"X-API-Key": boot["api_key"]},
        json={
            "provider": "openai",
            "api_key": "sk-tree-openai-key",
            "api_base": "https://openai.tree.test/v1",
        },
    )
    assert cred_resp.status_code == 201

    coordinator = app.state.coordinator
    multi_agent = _make_agent(
        model_provider="mock",
        model_name="mock-fast",
        config={
            "sub_agents": [
                {
                    "name": "openai_child",
                    "model_provider": "openai",
                    "model_name": "gpt-5.6-sol",
                }
            ]
        },
    )
    multi_agent.app_id = app_id
    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        _rk, _rb, tree_creds = await coordinator.resolve_tree_byok_credentials(
            db_sess,
            app_id=app_id,
            agent_model=multi_agent,
        )
    assert tree_creds[("openai", "gpt-5.6-sol")] == (
        "sk-tree-openai-key",
        "https://openai.tree.test/v1",
    )
