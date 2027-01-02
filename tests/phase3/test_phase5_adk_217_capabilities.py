"""Phase 5 regression & unit tests for ADK 2.17.1 native high-value capabilities."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

from google.adk.agents import LlmAgent, ManagedAgent
from google.adk.apps import App
from google.adk.auth.oauth2_discovery import (
    AuthorizationServerMetadata,
    ProtectedResourceMetadata,
)
from google.adk.evaluation.eval_case import IntermediateData, Invocation
from google.adk.evaluation.eval_metrics import (
    EvalMetricResult,
    EvalMetricResultDetails,
    EvalMetricResultPerInvocation,
    RubricScore,
    ToolParameterMatchCriterion,
)
from google.adk.evaluation.eval_result import EvalCaseResult, EvalStatus
from google.adk.evaluation.evaluator import EvaluationResult, PerInvocationResult
from google.adk.features import FeatureName, is_feature_enabled
from google.adk.features._feature_registry import _FEATURE_OVERRIDES
from google.adk.labs.classifiers import ClassifierNode
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.tools.function_tool import FunctionTool
from google.adk.tools.mcp_tool.mcp_session_manager import StreamableHTTPConnectionParams
from google.adk.tools.tool_args_matcher import ToolArgsMatcher
from google.adk.workflow import FunctionNode, START, Workflow
from google.adk.workflow._parallel_worker import _ParallelWorker
from google.genai import types
import pytest

from saas_agent.agent_runtime.agent_spec import collect_agent_provider_targets
from saas_agent.agent_runtime.catalog import build_agent_capability_catalog
from saas_agent.agent_runtime.eval_optimizer import (
    _execute_local_eval_service,
    _execute_optimize_agent_with_adk,
    _extract_metric_details,
)
from saas_agent.agent_runtime.graph_workflow import build_declarative_graph_workflow
from saas_agent.agent_runtime.mcp_skills import (
    build_mcp_connection_params,
    build_mcp_toolset,
    register_mcp_confirmation_predicate,
)
from saas_agent.agent_runtime.oauth_negotiation import SaasOAuth2DiscoveryManager
from saas_agent.agent_runtime.plugins import build_plugin_from_spec, install_otel_app_hooks
from saas_agent.agent_runtime.runner_adapter import ADKRunnerAdapter
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError, PermissionDeniedError
from saas_agent.domain.models import AgentModel
from saas_agent.main import configure_adk_feature_defaults


class _StubLlm(BaseLlm):
    model: str = "stub-model"

    async def generate_content_async(self, llm_request: Any, stream: bool = False):  # type: ignore[override]
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part.from_text(text="ok")])
        )


def _make_agent_model(**overrides: Any) -> AgentModel:
    defaults: dict[str, Any] = {
        "id": uuid.uuid4(),
        "app_id": uuid.uuid4(),
        "slug": "phase5-agent",
        "name": "Phase 5 Agent",
        "template_type": "llm_assistant",
        "model_provider": "openai_native",
        "model_name": "gpt-5-mini",
        "system_instruction": "You are helpful.",
        "description": "Test agent",
        "enabled_tools": [],
        "skills": [],
        "mcp_servers": [],
        "plugins": [],
        "config": {},
    }
    defaults.update(overrides)
    return AgentModel(**defaults)


def _make_runner_adapter(settings: Settings | None = None) -> ADKRunnerAdapter:
    return ADKRunnerAdapter(
        session_adapter=SimpleNamespace(),  # type: ignore[arg-type]
        settings=settings or Settings(environment="development", allow_mock_model_fallback=True),
    )


# ---------------------------------------------------------------------------
# 1. Eval / Optimizer: details, MultiRunConfig, Pareto, GEPA, BYOK sampler
# ---------------------------------------------------------------------------


def test_extract_metric_details_handles_rubrics_tokens_duration_and_legacy() -> None:
    details = EvalMetricResultDetails(
        rubric_scores=[
            RubricScore(rubric_id="r1", score=1.0, rationale="clear and accurate")
        ],
    )
    extracted = _extract_metric_details(details)
    assert extracted["rubric_scores"] == [
        {"rubric_id": "r1", "score": 1.0, "rationale": "clear and accurate"}
    ]

    legacy = SimpleNamespace(
        rationale="good",
        metadata={"judge": "v1"},
        overall_rubric_scores=[
            RubricScore(rubric_id="r2", score=0.5, rationale="partial")
        ],
        overall_token_usage_details=SimpleNamespace(
            model_dump=lambda mode="json", exclude_none=True: {"total_tokens": 120}
        ),
        overall_duration_details=SimpleNamespace(
            model_dump=lambda mode="json", exclude_none=True: {"total_seconds": 1.5}
        ),
    )
    ext_legacy = _extract_metric_details(legacy)
    assert ext_legacy["rationale"] == "good"
    assert ext_legacy["metadata"] == {"judge": "v1"}
    assert ext_legacy["rubric_scores"][0]["rubric_id"] == "r2"
    assert ext_legacy["token_usage_details"] == {"total_tokens": 120}
    assert ext_legacy["duration_details"] == {"total_seconds": 1.5}


@pytest.mark.asyncio
async def test_eval_service_emits_rubric_details_and_multi_run_summaries() -> None:
    agent = _make_agent_model()
    adk_app = App(name="test_eval", root_agent=LlmAgent(name="root", model=_StubLlm()))

    inv = Invocation(
        invocation_id="inv_1",
        user_content=types.Content(role="user", parts=[types.Part.from_text(text="hi")]),
        final_response=types.Content(role="model", parts=[types.Part.from_text(text="hello")]),
        intermediate_data=IntermediateData(tool_uses=[]),
    )
    rubric_details = EvalMetricResultDetails(
        rubric_scores=[RubricScore(rubric_id="clarity", score=1.0, rationale="crisp")]
    )
    mr = EvalMetricResult(
        metric_name="tool_trajectory_avg_score",
        threshold=1.0,
        score=1.0,
        eval_status=EvalStatus.PASSED,
        details=rubric_details,
    )
    case_res_0 = EvalCaseResult(
        eval_set_id="set_1",
        eval_id="c1",
        session_id="sess_1",
        repetition_index=0,
        final_eval_status=EvalStatus.PASSED,
        overall_eval_metric_results=[mr],
        eval_metric_result_per_invocation=[
            EvalMetricResultPerInvocation(
                actual_invocation=inv,
                expected_invocation=inv,
                eval_metric_results=[mr],
            )
        ],
    )
    case_res_1 = case_res_0.model_copy(update={"repetition_index": 1})

    from google.adk.evaluation.base_eval_service import InferenceResult, InferenceStatus

    async def _fake_inf(_req: Any):
        for idx in (0, 1):
            yield InferenceResult(
                app_name=adk_app.name,
                eval_set_id="set_1",
                eval_case_id="c1",
                repetition_index=idx,
                session_id=f"sess_{idx}",
                status=InferenceStatus.SUCCESS,
            )

    async def _fake_eval(_req: Any):
        assert _req.evaluate_config.multi_run_config is not None
        assert _req.evaluate_config.multi_run_config.num_runs == 2
        yield case_res_0
        yield case_res_1

    fake_service = SimpleNamespace(perform_inference=_fake_inf, evaluate=_fake_eval)
    with patch(
        "google.adk.evaluation.local_eval_service.LocalEvalService",
        return_value=fake_service,
    ):
        result = await _execute_local_eval_service(
            adk_app=adk_app,
            agent=agent,
            adk_user_id="app_u1",
            eval_set_id="set_1",
            cases=[{"eval_id": "c1", "user_query": "hi", "expected_response": "hello"}],
            metrics=[{"metric_name": "tool_trajectory_avg_score", "threshold": 1.0}],
            tool_trajectory_threshold=1.0,
            num_runs=2,
            parallelism=2,
            multi_run_config={"numRuns": 2, "crossRunScoring": "mean_over_invocations"},
        )

    assert len(result["cases"]) == 2
    assert result["cases"][0]["overall_metrics"][0]["rubric_scores"][0]["rubric_id"] == "clarity"
    assert result["cases"][0]["invocations"][0]["metrics"][0]["rubric_scores"][0]["rationale"] == "crisp"
    assert "multi_run_summaries" in result
    assert len(result["multi_run_summaries"]) == 1
    assert result["multi_run_summaries"][0]["num_runs"] == 2
    assert result["multi_run_summaries"][0]["passed_runs"] == 2

    # Invalid multi_run_config fails loudly with DomainError
    with pytest.raises(DomainError, match="Invalid multi_run_config"):
        await _execute_local_eval_service(
            adk_app=adk_app,
            agent=agent,
            adk_user_id="app_u1",
            eval_set_id="set_bad",
            cases=[{"eval_id": "c1", "user_query": "hi"}],
            metrics=None,
            tool_trajectory_threshold=1.0,
            num_runs=1,
            parallelism=1,
            multi_run_config={"numRuns": 0},
        )


@pytest.mark.asyncio
async def test_eval_fallback_path_preserves_rubric_details_and_tool_args_matcher() -> None:
    crit = ToolParameterMatchCriterion.model_validate(
        {
            "threshold": 0.5,
            "argsMatcher": {
                "perArgMatchers": {
                    "city": {"type": "casefold"},
                }
            },
        }
    )
    assert crit.args_matcher is not None

    agent = _make_agent_model()
    adk_app = App(name="test_fb", root_agent=LlmAgent(name="root", model=_StubLlm()))
    inv = Invocation(
        invocation_id="inv_fb",
        user_content=types.Content(role="user", parts=[types.Part.from_text(text="hi")]),
        final_response=types.Content(role="model", parts=[types.Part.from_text(text="ok")]),
        intermediate_data=IntermediateData(tool_uses=[]),
    )
    fake_ev_res = EvaluationResult(
        overall_score=0.9,
        overall_eval_status=EvalStatus.PASSED,
        overall_rubric_scores=[RubricScore(rubric_id="r_fb", score=0.9, rationale="solid")],
        per_invocation_results=[
            PerInvocationResult(
                actual_invocation=inv,
                expected_invocation=inv,
                score=0.9,
                eval_status=EvalStatus.PASSED,
                rubric_scores=[RubricScore(rubric_id="r_fb", score=0.9, rationale="solid")],
            )
        ],
    )
    fake_evaluator = SimpleNamespace(evaluate_invocations=MagicMock(return_value=fake_ev_res))
    with (
        patch(
            "google.adk.evaluation.local_eval_service.LocalEvalService",
            side_effect=ModuleNotFoundError("no gcp"),
        ),
        patch(
            "google.adk.evaluation.evaluation_generator.EvaluationGenerator._generate_inferences_from_root_agent",
            new=AsyncMock(return_value=[inv]),
        ),
        patch(
            "saas_agent.agent_runtime.eval_optimizer._build_local_evaluator_without_gcp",
            return_value=fake_evaluator,
        ),
    ):
        res = await _execute_local_eval_service(
            adk_app=adk_app,
            agent=agent,
            adk_user_id="app_u1",
            eval_set_id="set_fb",
            cases=[{"eval_id": "c1", "user_query": "hi"}],
            metrics=[{"metric_name": "tool_trajectory_avg_score", "threshold": 0.5}],
            tool_trajectory_threshold=0.5,
            num_runs=1,
            parallelism=1,
        )

    assert res["cases"][0]["overall_metrics"][0]["rubric_scores"][0]["rubric_id"] == "r_fb"
    assert res["cases"][0]["invocations"][0]["metrics"][0]["rubric_scores"][0]["score"] == 0.9


@pytest.mark.asyncio
async def test_optimizer_pareto_byok_sampler_simple_prompt_and_gepa() -> None:
    agent = _make_agent_model()
    stub_llm = _StubLlm(model="byok-opt-model")
    adk_app = App(name="test_opt", root_agent=LlmAgent(name="root", model=stub_llm))
    captured: dict[str, Any] = {}

    class _FakeGridOpt:
        def __init__(self, config: Any) -> None:
            captured["grid_cfg"] = config

        async def optimize(self, initial_agent: Any, sampler: Any) -> Any:
            captured["sampler"] = sampler
            return SimpleNamespace(
                optimized_agents=[
                    SimpleNamespace(
                        overall_score=0.95,
                        optimized_agent=initial_agent,
                        latency_sec=0.4,
                        token_usage={"total_tokens": 250},
                        metadata={"rank": 1},
                    )
                ]
            )

    class _FakeSimpleOpt:
        def __init__(self, config: Any) -> None:
            pass

        async def optimize(self, initial_agent: Any, sampler: Any) -> Any:
            captured["simple_llm"] = self._llm  # type: ignore[attr-defined]
            captured["simple_sampler"] = sampler
            return SimpleNamespace(
                optimized_agents=[SimpleNamespace(overall_score=0.9, optimized_agent=initial_agent)]
            )

    class _FakeGepaOpt:
        def __init__(self, config: Any) -> None:
            pass

        async def optimize(self, initial_agent: Any, sampler: Any) -> Any:
            captured["gepa_llm"] = self._llm_class(model="ignored")  # type: ignore[attr-defined]
            captured["gepa_cfg"] = self._config  # type: ignore[attr-defined]
            return SimpleNamespace(
                optimized_agents=[SimpleNamespace(overall_score=0.92, optimized_agent=initial_agent)]
            )

    fake_mem = object()
    with (
        patch(
            "saas_agent.agent_runtime.eval_optimizer._resolve_optimizer_byok_llm",
            return_value=stub_llm,
        ) as mock_resolve,
        patch(
            "google.adk.optimization._grid_search_agent_optimizer.GridSearchAgentOptimizer",
            _FakeGridOpt,
        ),
        patch(
            "google.adk.optimization.simple_prompt_optimizer.SimplePromptOptimizer",
            _FakeSimpleOpt,
        ),
        patch(
            "google.adk.optimization.gepa_root_agent_optimizer.GEPARootAgentOptimizer",
            _FakeGepaOpt,
        ),
    ):
        grid_res = await _execute_optimize_agent_with_adk(
            adk_app=adk_app,
            agent=agent,
            adk_user_id="app_u1",
            optimizer_type="grid_search",
            eval_set_id="opt_grid",
            cases=[{"eval_id": "c1", "user_query": "hi"}],
            metrics=None,
            param_grid={"model": ["gpt-5-mini"], "instruction": ["Concise."]},
            optimizer_model=None,
            num_iterations=1,
            batch_size=1,
            max_concurrent_candidates=2,
            min_quality_score=0.7,
            max_latency_sec=3.0,
            max_total_tokens=1000,
            quality_metric="tool_trajectory_avg_score",
            memory_service=fake_mem,
            api_key="sk-byok",
        )
        assert grid_res["optimized_agents"][0]["model"] == "byok-opt-model"
        assert captured["grid_cfg"].min_quality_score == 0.7
        assert captured["grid_cfg"].max_latency_sec == 3.0
        assert captured["grid_cfg"].max_total_tokens == 1000
        assert captured["grid_cfg"].param_grid["model"] == [stub_llm]
        assert captured["sampler"]._memory_service is fake_mem
        assert captured["sampler"]._adk_app is adk_app

        sp_res = await _execute_optimize_agent_with_adk(
            adk_app=adk_app,
            agent=agent,
            adk_user_id="app_u1",
            optimizer_type="simple_prompt",
            eval_set_id="opt_sp",
            cases=[{"eval_id": "c1", "user_query": "hi"}],
            metrics=None,
            param_grid=None,
            optimizer_model="gpt-5-mini",
            optimizer_model_provider="openai_native",
            num_iterations=2,
            batch_size=3,
            max_concurrent_candidates=2,
            memory_service=fake_mem,
            api_key="sk-byok",
        )
        assert sp_res["optimizer_type"] == "simple_prompt"
        assert captured["simple_llm"] is stub_llm

        gepa_res = await _execute_optimize_agent_with_adk(
            adk_app=adk_app,
            agent=agent,
            adk_user_id="app_u1",
            optimizer_type="gepa",
            eval_set_id="opt_gepa",
            cases=[{"eval_id": "c1", "user_query": "hi"}],
            metrics=None,
            param_grid=None,
            optimizer_model="gpt-5-mini",
            optimizer_model_provider="openai_native",
            num_iterations=1,
            batch_size=1,
            max_concurrent_candidates=2,
            max_metric_calls=12,
            reflection_minibatch_size=2,
            memory_service=fake_mem,
            api_key="sk-byok",
        )
        assert gepa_res["optimizer_type"] == "gepa"
        assert captured["gepa_llm"] is stub_llm
        assert captured["gepa_cfg"].max_metric_calls == 12
        assert captured["gepa_cfg"].reflection_minibatch_size == 2
        assert mock_resolve.call_count == 3


# ---------------------------------------------------------------------------
# 2. ClassifierNode, Workflow timeout/auth_config/parallel_worker, ManagedAgent
# ---------------------------------------------------------------------------


def test_classifier_node_workflow_parity_and_catalog() -> None:
    cat = build_agent_capability_catalog()
    assert any(n["kind"] == "classifier" for n in cat["workflow_node_kinds"])

    adapter = _make_runner_adapter()
    agent = _make_agent_model(
        template_type="graph_workflow",
        model_provider="mock",
        model_name="mock-model",
        config={
            "workflow": {
                "description": "Classified pipeline",
                "timeout": 45.0,
                "nodes": [
                    {
                        "name": "triage",
                        "kind": "classifier",
                        "generate_content_config": {
                            "temperature": 0.0,
                            "system_instruction": "should be stripped",
                            "response_schema": {"type": "object"},
                        },
                        "question": {
                            "type": "choice",
                            "criteria": {"billing": "Billing", "tech": "Technical"},
                        },
                    },
                    {
                        "name": "billing_step",
                        "kind": "transform",
                        "template": "BILL:{{input}}",
                        "parallel_worker": True,
                        "max_parallel_workers": 4,
                    },
                    {
                        "name": "tech_step",
                        "kind": "transform",
                        "template": "TECH:{{input}}",
                    },
                ],
                "edges": [
                    {"from": "START", "to": "triage"},
                    {"from": "triage", "route": "billing", "to": "billing_step"},
                    {"from": "triage", "route": "tech", "to": "tech_step"},
                ],
            }
        },
    )
    wf = adapter.build_adk_agent_tree(agent, include_agui_toolset=False)
    assert isinstance(wf, Workflow)
    assert wf.description == "Classified pipeline"
    assert wf.timeout == 45.0
    wf_nodes = {n.name: n for n in wf.graph.nodes}
    assert isinstance(wf_nodes["triage"], ClassifierNode)
    assert isinstance(wf_nodes["billing_step"], _ParallelWorker)
    assert wf_nodes["billing_step"].max_parallel_workers == 4

    # Negative: max_parallel_workers > 32 or without parallel_worker fails loudly
    with pytest.raises(DomainError, match="without 'parallel_worker=True'"):
        build_declarative_graph_workflow(
            workflow_name="bad_pw",
            workflow_spec={
                "nodes": [{"name": "t", "kind": "transform", "max_parallel_workers": 2}],
                "edges": [{"from": "START", "to": "t"}],
            },
            llm_node_builder=lambda s: LlmAgent(name=s["name"], model=_StubLlm()),
            a2a_node_builder=lambda s: LlmAgent(name=s["name"], model=_StubLlm()),
        )
    with pytest.raises(DomainError, match="between 1 and 32"):
        build_declarative_graph_workflow(
            workflow_name="bad_pw_cap",
            workflow_spec={
                "nodes": [
                    {
                        "name": "t",
                        "kind": "transform",
                        "parallel_worker": True,
                        "max_parallel_workers": 99,
                    }
                ],
                "edges": [{"from": "START", "to": "t"}],
            },
            llm_node_builder=lambda s: LlmAgent(name=s["name"], model=_StubLlm()),
            a2a_node_builder=lambda s: LlmAgent(name=s["name"], model=_StubLlm()),
        )

    # Negative: SSRF in workflow auth_config blocked
    with pytest.raises(PermissionDeniedError):
        build_declarative_graph_workflow(
            workflow_name="bad_ssrf_auth",
            workflow_spec={
                "nodes": [
                    {
                        "name": "t",
                        "kind": "transform",
                        "auth_config": {
                            "auth_scheme": {
                                "type": "oauth2",
                                "flows": {
                                    "clientCredentials": {
                                        "tokenUrl": "http://169.254.169.254/latest/meta-data/",
                                        "scopes": {},
                                    }
                                },
                            },
                            "credential_key": "ext",
                        },
                    }
                ],
                "edges": [{"from": "START", "to": "t"}],
            },
            llm_node_builder=lambda s: LlmAgent(name=s["name"], model=_StubLlm()),
            a2a_node_builder=lambda s: LlmAgent(name=s["name"], model=_StubLlm()),
            allow_private_urls=False,
        )

    # Positive: public auth_config attaches to FunctionNode
    ok_wf = build_declarative_graph_workflow(
        workflow_name="ok_auth",
        workflow_spec={
            "nodes": [
                {
                    "name": "t",
                    "kind": "transform",
                    "auth_config": {
                        "auth_scheme": {
                            "type": "oauth2",
                            "flows": {
                                "clientCredentials": {
                                    "tokenUrl": "https://auth.example.com/oauth/token",
                                    "scopes": {},
                                }
                            },
                        },
                        "credential_key": "ext",
                    },
                }
            ],
            "edges": [{"from": "START", "to": "t"}],
        },
        llm_node_builder=lambda s: LlmAgent(name=s["name"], model=_StubLlm()),
        a2a_node_builder=lambda s: LlmAgent(name=s["name"], model=_StubLlm()),
        allow_private_urls=False,
    )
    ok_nodes = {n.name: n for n in ok_wf.graph.nodes}
    assert isinstance(ok_nodes["t"], FunctionNode)
    assert ok_nodes["t"].auth_config is not None

    # Negative: auth_config on BaseTool (_ToolNode) fails loudly
    with pytest.raises(DomainError, match="requires a FunctionNode"):
        build_declarative_graph_workflow(
            workflow_name="bad_tool_auth",
            workflow_spec={
                "nodes": [
                    {
                        "name": "t",
                        "kind": "tool",
                        "tool": "dummy",
                        "auth_config": {
                            "auth_scheme": {"type": "http", "scheme": "bearer"},
                            "credential_key": "ext",
                        },
                    }
                ],
                "edges": [{"from": "START", "to": "t"}],
            },
            llm_node_builder=lambda s: LlmAgent(name=s["name"], model=_StubLlm()),
            a2a_node_builder=lambda s: LlmAgent(name=s["name"], model=_StubLlm()),
            tool_resolver=lambda _s: FunctionTool(lambda x: x),
        )


def test_managed_agent_parity_and_provider_targets() -> None:
    agent = _make_agent_model(
        template_type="managed_agent",
        model_provider="openai_native",
        model_name="agents/prod-agent-1",
        config={
            "managed_agent_id": "agents/prod-agent-1",
            "retry_config": {"max_attempts": 3},
            "timeout": 60.0,
            "rerun_on_resume": True,
            "wait_for_output": True,
            "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}},
            "output_schema": {"type": "object", "properties": {"answer": {"type": "string"}}},
            "state_schema": {"type": "object", "properties": {"flag": {"type": "boolean"}}},
            "workflow": {
                "nodes": [{"name": "sub", "model_name": "gpt-5-nano"}],
                "edges": [],
            },
        },
    )
    targets = collect_agent_provider_targets(agent)
    assert ("gemini", None) in targets
    assert ("openai_native", "gpt-5-nano") in targets

    adapter = _make_runner_adapter()
    managed = adapter.build_adk_agent_tree(
        agent,
        provider_credentials={("gemini", None): ("AIza-managed-byok", None)},
        include_agui_toolset=False,
    )
    assert isinstance(managed, ManagedAgent)
    assert managed.timeout == 60.0
    assert managed.retry_config is not None and managed.retry_config.max_attempts == 3
    assert managed.rerun_on_resume is True
    assert managed.wait_for_output is True
    assert managed.input_schema is not None
    assert managed.output_schema is not None
    assert managed.state_schema is not None
    assert managed.api_client is not None


# ---------------------------------------------------------------------------
# 3. MCP terminate_on_close & confirmation predicate / list
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_terminate_on_close_and_confirmation_modes() -> None:
    params = build_mcp_connection_params(
        {
            "url": "https://mcp.example.com/mcp",
            "transport": "streamable_http",
            "terminate_on_close": False,
        },
        allow_private_urls=False,
    )
    assert isinstance(params, StreamableHTTPConnectionParams)
    assert params.terminate_on_close is False

    # Callable & named predicate
    def _pred(amount: int = 0) -> bool:
        return amount > 100

    register_mcp_confirmation_predicate("high_amount", _pred)
    ts_callable = build_mcp_toolset(
        {"url": "https://mcp.example.com/mcp", "require_confirmation": _pred},
        allow_private_urls=False,
    )
    assert ts_callable._require_confirmation is _pred

    ts_named = build_mcp_toolset(
        {"url": "https://mcp.example.com/mcp", "require_confirmation": "high_amount"},
        allow_private_urls=False,
    )
    assert ts_named._require_confirmation is _pred

    # List mode clones matching tools without mutating originals
    ts_list = build_mcp_toolset(
        {
            "url": "https://mcp.example.com/mcp",
            "tool_name_prefix": "crm",
            "require_confirmation": ["delete_contact"],
        },
        allow_private_urls=False,
    )
    orig_del = SimpleNamespace(name="crm_delete_contact", _require_confirmation=False)
    orig_get = SimpleNamespace(name="crm_get_contact", _require_confirmation=False)
    with patch(
        "google.adk.tools.mcp_tool.McpToolset.get_tools",
        new=AsyncMock(return_value=[orig_del, orig_get]),
    ):
        tools = await ts_list.get_tools()
    assert tools[0]._require_confirmation is True
    assert tools[1]._require_confirmation is False
    assert orig_del._require_confirmation is False  # original untouched


# ---------------------------------------------------------------------------
# 4. SSRF-guarded OAuth2DiscoveryManager
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_saas_oauth2_discovery_manager_blocks_ssrf_and_poisoned_metadata() -> None:
    mgr = SaasOAuth2DiscoveryManager(allow_private_urls=False)

    with pytest.raises(PermissionDeniedError):
        await mgr.discover_auth_server_metadata("http://169.254.169.254/latest/meta-data")
    with pytest.raises(PermissionDeniedError):
        await mgr.discover_resource_metadata("http://127.0.0.1:8080/api")

    # Poisoned discovered token_endpoint
    poisoned_auth = AuthorizationServerMetadata(
        issuer="https://issuer.example.com",
        authorization_endpoint="https://issuer.example.com/auth",
        token_endpoint="http://169.254.169.254/steal",
    )
    with patch(
        "google.adk.auth.oauth2_discovery.OAuth2DiscoveryManager.discover_auth_server_metadata",
        new=AsyncMock(return_value=poisoned_auth),
    ):
        with pytest.raises(PermissionDeniedError):
            await mgr.discover_auth_server_metadata("https://issuer.example.com")

    # Poisoned discovered authorization_servers
    poisoned_res = ProtectedResourceMetadata(
        resource="https://api.example.com",
        authorization_servers=["http://127.0.0.1/evil-auth"],
    )
    with patch(
        "google.adk.auth.oauth2_discovery.OAuth2DiscoveryManager.discover_resource_metadata",
        new=AsyncMock(return_value=poisoned_res),
    ):
        with pytest.raises(PermissionDeniedError):
            await mgr.discover_resource_metadata("https://api.example.com")

    # Public metadata passes
    clean_auth = AuthorizationServerMetadata(
        issuer="https://issuer.example.com",
        authorization_endpoint="https://issuer.example.com/auth",
        token_endpoint="https://issuer.example.com/token",
    )
    with (
        patch(
            "saas_agent.agent_runtime.oauth_negotiation.async_validate_remote_url",
            new=AsyncMock(side_effect=lambda u, **_kw: u),
        ),
        patch(
            "google.adk.auth.oauth2_discovery.OAuth2DiscoveryManager.discover_auth_server_metadata",
            new=AsyncMock(return_value=clean_auth),
        ),
    ):
        assert await mgr.discover_auth_server_metadata("https://issuer.example.com") == clean_auth


# ---------------------------------------------------------------------------
# 5. FUNCTION_TOOL_ARG_VALIDATION, EnvironmentSimulation alias, OTelHooks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_function_tool_arg_validation_simulator_alias_and_otel_hooks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prev = _FEATURE_OVERRIDES.pop(FeatureName.FUNCTION_TOOL_ARG_VALIDATION, None)
    try:
        monkeypatch.setenv("ADK_DISABLE_FUNCTION_TOOL_ARG_VALIDATION", "1")
        configure_adk_feature_defaults()
        assert is_feature_enabled(FeatureName.FUNCTION_TOOL_ARG_VALIDATION) is False

        monkeypatch.delenv("ADK_DISABLE_FUNCTION_TOOL_ARG_VALIDATION", raising=False)
        configure_adk_feature_defaults()
        assert is_feature_enabled(FeatureName.FUNCTION_TOOL_ARG_VALIDATION) is True

        def _add(count: int) -> dict[str, int]:
            return {"count": count}

        ft = FunctionTool(_add)
        res = await ft.run_async(args={"count": "not-an-int"}, tool_context=SimpleNamespace())  # type: ignore[arg-type]
        assert isinstance(res, dict) and "error" in res
    finally:
        if prev is not None:
            _FEATURE_OVERRIDES[FeatureName.FUNCTION_TOOL_ARG_VALIDATION] = prev
        else:
            _FEATURE_OVERRIDES.pop(FeatureName.FUNCTION_TOOL_ARG_VALIDATION, None)

    sim_plugin = build_plugin_from_spec(
        {
            "type": "agent_simulator",
            "tool_simulation_configs": [
                {
                    "tool_name": "lookup_city",
                    "injection_configs": [
                        {
                            "injection_probability": 1.0,
                            "match_args": {"city": "tokyo"},
                            "args_matcher": {
                                "perArgMatchers": {"city": {"type": "casefold"}}
                            },
                            "injected_response": {"ok": True},
                        }
                    ],
                }
            ],
        }
    )
    assert sim_plugin is not None

    with patch("google.adk.telemetry.setup.maybe_set_otel_providers") as mock_setup:
        install_otel_app_hooks(
            metric_readers=[object()],
            log_record_processors=[object()],
        )
        assert mock_setup.called
        hooks_arg = mock_setup.call_args.kwargs["otel_hooks_to_setup"][0]
        assert len(hooks_arg.metric_readers) == 1
        assert len(hooks_arg.log_record_processors) == 1
