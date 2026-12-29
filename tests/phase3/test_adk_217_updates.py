"""Regression tests covering ADK 2.17.0 / 2.17.1 (+ main 0a39bd4e6) & adk-docs sync updates."""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

from google.adk.apps import App
from google.adk.agents import LlmAgent
from google.adk.events.event import Event as ADKEvent
from google.adk.events.event_actions import EventActions
from google.adk.features import FeatureName
from google.adk.features._feature_registry import _FEATURE_OVERRIDES
from google.adk.models import FallbackModel
from google.adk.models.llm_request import LlmRequest
from google.adk.sessions._rewind_utils import compute_artifact_delta_for_rewind
from google.genai import types
import pytest
from pydantic import ValidationError

from saas_agent.agent_runtime.agent_spec import AgentNodeSpec
from saas_agent.agent_runtime.eval_optimizer import (
    _build_eval_set_cases,
    _execute_local_eval_service,
)
from saas_agent.agent_runtime.graph_workflow import _parse_retry_config
from saas_agent.agent_runtime.model_router import (
    _TRANSIENT_HTTP_STATUS_CODES,
    resolve_adk_model,
)
from saas_agent.agent_runtime.openai_responses_adapter import (
    SaasOpenAIResponsesLlm,
    _extract_adk_tools_from_config,
)
from saas_agent.agent_runtime.plugins import _parse_usage_metadata_counts
from saas_agent.agent_runtime.runner_adapter import (
    ADKRunnerAdapter,
    _extract_adk_supplemental_agui_events,
)
from saas_agent.agent_runtime.session_adapter import GuardedSessionServiceProxy
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError
from saas_agent.sandbox.backends import _build_agent_engine_adapter
from saas_agent.sandbox.policy import SandboxSecurityPolicy


def test_pyproject_and_dockerfile_declare_adk_217_constraints() -> None:
    root = Path(__file__).resolve().parents[2]
    pyproject_text = (root / "pyproject.toml").read_text(encoding="utf-8")
    dockerfile_text = (root / "Dockerfile").read_text(encoding="utf-8")

    assert (
        '"google-adk>=2.17.1,<3"' in pyproject_text
        or '"google-adk[eval]>=2.17.1,<3"' in pyproject_text
    )
    assert '"litellm>=1.84,!=1.107.*,<1.109.2"' in pyproject_text
    assert '"openai>=2.20,<4"' in pyproject_text

    # Dockerfile installs dependencies strictly from pyproject.toml (single source of truth)
    assert "COPY pyproject.toml /app/" in dockerfile_text
    assert 'pip install --no-cache-dir --index-url "${PIP_INDEX_URL}" .' in dockerfile_text
    assert "pytest" not in dockerfile_text


def test_migrated_branch_path_and_get_transfer_targets_imports() -> None:
    from saas_agent.agent_runtime import delegation, runner_adapter

    branch = delegation.BranchPath.create_sub_branch("root", name="worker", run_id="r1")
    assert "worker" in branch and "r1" in branch

    child = LlmAgent(name="child_agent", model="gemini-2.5-flash")
    parent = LlmAgent(name="parent_agent", model="gemini-2.5-flash", sub_agents=[child])
    assert len(runner_adapter.get_transfer_targets(parent)) == 1


def test_openai_responses_adapter_forwards_fenced_tool_output_schema() -> None:
    if not hasattr(FeatureName, "TOOL_OUTPUT_SCHEMA_IN_DESCRIPTION"):
        pytest.skip(
            "Installed google-adk does not expose FeatureName.TOOL_OUTPUT_SCHEMA_IN_DESCRIPTION yet"
        )
    fd = types.FunctionDeclaration(
        name="lookup_order",
        description="Look up an order.",
        parameters=types.Schema(type=types.Type.OBJECT, properties={}),
        response=types.Schema(
            type=types.Type.OBJECT,
            properties={"status": types.Schema(type=types.Type.STRING)},
        ),
    )
    config = types.GenerateContentConfig(tools=[types.Tool(function_declarations=[fd])])

    prev_override = _FEATURE_OVERRIDES.get(FeatureName.TOOL_OUTPUT_SCHEMA_IN_DESCRIPTION)
    _FEATURE_OVERRIDES[FeatureName.TOOL_OUTPUT_SCHEMA_IN_DESCRIPTION] = True
    try:
        fenced_tools = _extract_adk_tools_from_config(
            config, fenced_names=frozenset({"lookup_order"})
        )
        unfenced_tools = _extract_adk_tools_from_config(config, fenced_names=frozenset())

        assert len(fenced_tools) == 1
        assert len(unfenced_tools) == 1
        fenced_desc = fenced_tools[0]["description"]
        unfenced_desc = unfenced_tools[0]["description"]
        assert "status" in fenced_desc
        assert "status" in unfenced_desc
        assert fenced_desc != unfenced_desc or "```" in fenced_desc

        llm = SaasOpenAIResponsesLlm(model="gpt-5-mini", api_key="test-key")
        req = LlmRequest(model="gpt-5-mini", config=config)
        with patch(
            "saas_agent.agent_runtime.openai_responses_adapter.fenced_tool_names",
            return_value=frozenset({"lookup_order"}),
        ) as mock_fenced:
            kwargs = llm._get_response_create_kwargs(req, stream=False)
        mock_fenced.assert_called_once()
        assert kwargs["tools"][0]["description"] == fenced_desc
    finally:
        if prev_override is None:
            _FEATURE_OVERRIDES.pop(FeatureName.TOOL_OUTPUT_SCHEMA_IN_DESCRIPTION, None)
        else:
            _FEATURE_OVERRIDES[FeatureName.TOOL_OUTPUT_SCHEMA_IN_DESCRIPTION] = prev_override


def test_http_529_transient_and_fallback_retriable_status_codes() -> None:
    assert 529 in _TRANSIENT_HTTP_STATUS_CODES

    settings = Settings(environment="development", allow_mock_model_fallback=True)
    default_fb = resolve_adk_model(
        model_provider="mock",
        model_name="mock-primary",
        fallback_models=["mock-backup"],
        settings=settings,
    )
    assert isinstance(default_fb, FallbackModel)
    assert 529 in default_fb.retriable_status_codes

    custom_fb = resolve_adk_model(
        model_provider="mock",
        model_name="mock-primary",
        fallback_models=["mock-backup"],
        fallback_retriable_status_codes=[429, 529],
        settings=settings,
    )
    assert isinstance(custom_fb, FallbackModel)
    assert custom_fb.retriable_status_codes == frozenset({429, 529})

    disabled_fb = resolve_adk_model(
        model_provider="mock",
        model_name="mock-primary",
        fallback_models=["mock-backup"],
        fallback_retriable_status_codes=[],
        settings=settings,
    )
    assert isinstance(disabled_fb, FallbackModel)
    assert disabled_fb.retriable_status_codes == frozenset()

    spec = AgentNodeSpec(
        name="agent",
        fallback_models=["mock-backup"],
        fallback_retriable_status_codes=[429, 529],
    )
    assert spec.fallback_retriable_status_codes == [429, 529]

    for bad_codes in ([99], [600], [True], ["529"]):
        with pytest.raises(ValidationError):
            AgentNodeSpec(name="agent", fallback_retriable_status_codes=bad_codes)  # type: ignore[arg-type]


def test_parse_usage_metadata_counts_disjoint_and_combined_totals() -> None:
    # Disjoint candidates + thoughts with omitted total_token_count (0)
    u_disjoint = types.GenerateContentResponseUsageMetadata(
        prompt_token_count=100,
        candidates_token_count=40,
        thoughts_token_count=25,
        total_token_count=0,
    )
    p, out, total, reasoning, _cached = _parse_usage_metadata_counts(u_disjoint)
    assert (p, out, total, reasoning) == (100, 65, 165, 25)

    # Provider already rolled thoughts into candidates_token_count (total == prompt + candidates)
    u_combined = types.GenerateContentResponseUsageMetadata(
        prompt_token_count=100,
        candidates_token_count=65,
        thoughts_token_count=25,
        total_token_count=165,
    )
    p2, out2, total2, reasoning2, _cached2 = _parse_usage_metadata_counts(u_combined)
    assert (p2, out2, total2, reasoning2) == (100, 65, 165, 25)


def test_extract_adk_url_context_metadata_only_on_final_events() -> None:
    ucm = types.UrlContextMetadata(
        url_metadata=[
            types.UrlMetadata(
                retrieved_url="https://example.com/doc",
                url_retrieval_status=types.UrlRetrievalStatus.URL_RETRIEVAL_STATUS_SUCCESS,
            )
        ]
    )
    partial_event = SimpleNamespace(
        id="e1",
        author="agent",
        partial=True,
        url_context_metadata=ucm,
        grounding_metadata=None,
        citation_metadata=None,
        custom_metadata=None,
        actions=None,
        content=None,
    )
    assert _extract_adk_supplemental_agui_events(partial_event) == []

    final_event = SimpleNamespace(
        id="e2",
        author="agent",
        partial=False,
        url_context_metadata=ucm,
        grounding_metadata=None,
        citation_metadata=None,
        custom_metadata=None,
        actions=None,
        content=None,
    )
    emitted = _extract_adk_supplemental_agui_events(final_event)
    url_events = [e for e in emitted if e.name == "adk_url_context_metadata"]
    assert len(url_events) == 1
    assert url_events[0].value["urlMetadata"][0]["retrievedUrl"] == "https://example.com/doc"


def test_build_mcp_server_passes_adk_app_to_to_mcp_server() -> None:
    root_agent = LlmAgent(name="demo_agent", model="gemini-2.5-flash")
    fake_app = App(name="app_demo", root_agent=root_agent)
    fake_runner = MagicMock()
    fake_server = MagicMock()
    adapter = object.__new__(ADKRunnerAdapter)
    adapter._session_adapter = SimpleNamespace(adk_db_service=MagicMock())
    adapter.build_resumable_adk_app = MagicMock(return_value=fake_app)
    adapter.create_runner = MagicMock(return_value=fake_runner)

    agent_model = SimpleNamespace(
        id=uuid.uuid4(),
        slug="demo_agent",
        system_instruction="Be helpful.",
    )
    with patch("google.adk.tools.mcp_tool.to_mcp_server", return_value=fake_server) as mock_to_mcp:
        server, runner, adk_app = adapter.build_mcp_server(
            agent_model=agent_model,
            app_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
        )

    assert server is fake_server
    assert runner is fake_runner
    assert adk_app is fake_app
    assert mock_to_mcp.call_args.args[0] is fake_app


def test_eval_build_cases_supports_initial_events_and_rejects_invalid() -> None:
    ev_dict = {
        "author": "user",
        "content": {"role": "user", "parts": [{"text": "Prior turn"}]},
    }
    manager, set_id = _build_eval_set_cases(
        app_name="app_eval",
        user_id="user_eval",
        eval_set_id="seed_set",
        raw_cases=[
            {
                "eval_id": "c1",
                "user_query": "Follow up",
                "initial_state": {"k": "v"},
                "initial_events": [ev_dict],
            }
        ],
    )
    eval_set = manager.get_eval_set(app_name="app_eval", eval_set_id=set_id)
    assert eval_set is not None
    session_input = eval_set.eval_cases[0].session_input
    assert session_input is not None
    assert session_input.state == {"k": "v"}
    assert session_input.events is not None
    assert len(session_input.events) == 1
    assert isinstance(session_input.events[0], ADKEvent)
    assert session_input.events[0].content.parts[0].text == "Prior turn"

    with pytest.raises(DomainError, match="initial_events"):
        _build_eval_set_cases(
            app_name="app_eval",
            user_id="user_eval",
            eval_set_id="bad_list",
            raw_cases=[{"eval_id": "c2", "user_query": "Hi", "initial_events": "not-a-list"}],
        )

    with pytest.raises(DomainError, match="initial_events"):
        _build_eval_set_cases(
            app_name="app_eval",
            user_id="user_eval",
            eval_set_id="bad_item",
            raw_cases=[
                {"eval_id": "c3", "user_query": "Hi", "initial_events": [{"content": 123}]}
            ],
        )


@pytest.mark.asyncio
async def test_eval_surfaces_rationale_and_metadata_in_local_and_fallback_paths() -> None:
    root_agent = LlmAgent(name="eval_agent", model="gemini-2.5-flash")
    fake_app = App(name="app_eval", root_agent=root_agent)
    agent_model = SimpleNamespace(id=uuid.uuid4())
    actual_inv = SimpleNamespace(
        final_response=types.Content(role="model", parts=[types.Part.from_text(text="ok")]),
        intermediate_data=None,
    )

    # 1. LocalEvalService path (rationale/metadata on mr.details)
    class _FakeLocalEvalService:
        def __init__(self, **_kwargs):
            pass

        async def perform_inference(self, _req):
            from google.adk.evaluation.base_eval_service import InferenceResult

            yield InferenceResult(
                app_name="app_eval",
                eval_set_id="s1",
                eval_case_id="c1",
                session_id="sess_eval",
            )

        async def evaluate(self, _req):
            mr_with = SimpleNamespace(
                metric_name="final_response_match_v2",
                score=1.0,
                eval_status=SimpleNamespace(name="PASSED"),
                threshold=0.8,
                details=SimpleNamespace(
                    rationale="Matches expected answer.",
                    metadata={"sentences": [{"label": "supported"}]},
                ),
            )
            mr_without = SimpleNamespace(
                metric_name="tool_trajectory_avg_score",
                score=1.0,
                eval_status=SimpleNamespace(name="PASSED"),
                threshold=1.0,
                details=SimpleNamespace(rationale=None, metadata=None),
            )
            yield SimpleNamespace(
                eval_id="c1",
                repetition_index=0,
                final_eval_status=SimpleNamespace(name="PASSED"),
                overall_eval_metric_results=[mr_with, mr_without],
                eval_metric_result_per_invocation=[
                    SimpleNamespace(
                        actual_invocation=actual_inv,
                        eval_metric_results=[mr_with, mr_without],
                    )
                ],
            )

    fake_local_mod = SimpleNamespace(LocalEvalService=_FakeLocalEvalService)
    with patch.dict(
        sys.modules,
        {"google.adk.evaluation.local_eval_service": fake_local_mod},
    ):
        local_res = await _execute_local_eval_service(
            adk_app=fake_app,
            agent=agent_model,
            adk_user_id="user_eval",
            eval_set_id="s1",
            cases=[{"eval_id": "c1", "user_query": "hi"}],
            metrics=None,
            tool_trajectory_threshold=1.0,
            num_runs=1,
            parallelism=1,
        )
    inv_metrics = local_res["cases"][0]["invocations"][0]["metrics"]
    assert inv_metrics[0]["rationale"] == "Matches expected answer."
    assert inv_metrics[0]["metadata"] == {"sentences": [{"label": "supported"}]}
    assert "rationale" not in inv_metrics[1]
    assert "metadata" not in inv_metrics[1]

    # 2. Direct-evaluator fallback path (rationale/metadata on pir)
    class _FakeEvaluator:
        def evaluate_invocations(self, **_kwargs):
            return SimpleNamespace(
                overall_score=0.5,
                overall_eval_status=SimpleNamespace(name="FAILED"),
                per_invocation_results=[
                    SimpleNamespace(
                        score=0.5,
                        eval_status=SimpleNamespace(name="FAILED"),
                        rationale="One claim unsupported.",
                        metadata={"sentences": [{"label": "unsupported"}]},
                    )
                ],
            )

    class _MissingLocalEvalModule:
        def __getattr__(self, name: str):
            raise ModuleNotFoundError("no agentplatform")

    with (
        patch.dict(
            sys.modules,
            {"google.adk.evaluation.local_eval_service": _MissingLocalEvalModule()},
        ),
        patch(
            "saas_agent.agent_runtime.eval_optimizer._build_local_evaluator_without_gcp",
            return_value=_FakeEvaluator(),
        ),
        patch(
            "saas_agent.agent_runtime.eval_optimizer.EvaluationGenerator._generate_inferences_from_root_agent",
            new=AsyncMock(return_value=[actual_inv]),
        ),
    ):
        fb_res = await _execute_local_eval_service(
            adk_app=fake_app,
            agent=agent_model,
            adk_user_id="user_eval",
            eval_set_id="s2",
            cases=[{"eval_id": "c1", "user_query": "hi"}],
            metrics=[{"metric_name": "hallucinations_v1", "threshold": 0.8}],
            tool_trajectory_threshold=1.0,
            num_runs=1,
            parallelism=1,
        )
    fb_metric = fb_res["cases"][0]["invocations"][0]["metrics"][0]
    assert fb_metric["rationale"] == "One claim unsupported."
    assert fb_metric["metadata"] == {"sentences": [{"label": "unsupported"}]}


def test_graph_workflow_parse_retry_config_rejects_bad_exceptions() -> None:
    cfg_list = _parse_retry_config({"max_attempts": 3, "exceptions": ["TimeoutError"]})
    assert cfg_list is not None
    assert cfg_list.exceptions == ["TimeoutError"]

    cfg_tuple = _parse_retry_config({"max_attempts": 2, "exceptions": ("ValueError",)})
    assert cfg_tuple is not None
    assert cfg_tuple.exceptions == ["ValueError"]

    for bad_exc in ("TimeoutError", b"TimeoutError", {"TimeoutError": True}, 123):
        with pytest.raises(DomainError, match="retry_config.exceptions"):
            _parse_retry_config({"max_attempts": 2, "exceptions": bad_exc})


def test_agent_engine_environment_idle_pause_seconds_validation_and_passthrough() -> None:
    captured: list[dict] = []

    class _FakeAgentEngineEnv:
        def __init__(
            self,
            *,
            project_id=None,
            location="us-central1",
            agent_engine_name=None,
            sandbox_name=None,
            sandbox_template_name=None,
            sandbox_ttl_seconds=None,
            idle_pause_seconds=None,
        ):
            captured.append(
                {
                    "project_id": project_id,
                    "location": location,
                    "sandbox_ttl_seconds": sandbox_ttl_seconds,
                    "idle_pause_seconds": idle_pause_seconds,
                }
            )

    fake_mod = SimpleNamespace(AgentEngineEnvironment=_FakeAgentEngineEnv)
    policy = SandboxSecurityPolicy(ttl_seconds=600)

    with patch.dict(
        sys.modules,
        {"google.adk.integrations.vmaas._agent_engine_environment": fake_mod},
    ):
        _build_agent_engine_adapter(
            env_spec={"project_id": "p1", "idle_pause_seconds": 30},
            policy=policy,
        )
        assert captured[-1]["idle_pause_seconds"] == 30.0
        assert captured[-1]["project_id"] == "p1"

        from saas_agent.agent_runtime.mcp_skills import _create_environment

        _create_environment(
            {"type": "agent_engine", "project_id": "p2", "idle_pause_seconds": 15.5},
            settings=Settings(),
        )
        assert captured[-1]["idle_pause_seconds"] == 15.5
        assert captured[-1]["project_id"] == "p2"

        for bad_idle in (-1, True, float("inf"), float("nan"), "30"):
            with pytest.raises(DomainError, match="idle_pause_seconds"):
                _build_agent_engine_adapter(
                    env_spec={"idle_pause_seconds": bad_idle},
                    policy=policy,
                )


@pytest.mark.asyncio
async def test_guarded_session_proxy_delegates_append_events_batch() -> None:
    delegate = MagicMock()
    ev1 = ADKEvent(author="user", content=types.Content(role="user", parts=[types.Part(text="1")]))
    ev2 = ADKEvent(author="user", content=types.Content(role="user", parts=[types.Part(text="2")]))
    delegate.append_events = AsyncMock(return_value=[ev1, ev2])

    proxy = GuardedSessionServiceProxy(
        delegate,
        app_id=uuid.uuid4(),
        expected_app_name="app_1",
        expected_user_id="user_1",
        allowed_session_id="sess_1",
    )
    sess = SimpleNamespace(app_name="app_1", user_id="user_1", id="sess_1")
    out = await proxy.append_events(session=sess, events=[ev1, ev2])  # type: ignore[arg-type]
    assert out == [ev1, ev2]
    delegate.append_events.assert_awaited_once_with(session=sess, events=[ev1, ev2])


@pytest.mark.asyncio
async def test_adk_rewind_preserves_artifact_custom_metadata() -> None:
    if "custom_metadata" not in inspect.getsource(compute_artifact_delta_for_rewind):
        pytest.skip(
            "Installed google-adk compute_artifact_delta_for_rewind does not preserve custom_metadata yet"
        )
    from google.adk.artifacts.in_memory_artifact_service import InMemoryArtifactService

    artifact_service = InMemoryArtifactService()
    app_name = "app_rewind"
    user_id = "user_rewind"
    session_id = "sess_rewind"
    await artifact_service.save_artifact(
        app_name=app_name,
        user_id=user_id,
        session_id=session_id,
        filename="report.txt",
        artifact=types.Part.from_text(text="v0"),
        custom_metadata={"origin": "turn1"},
    )
    await artifact_service.save_artifact(
        app_name=app_name,
        user_id=user_id,
        session_id=session_id,
        filename="report.txt",
        artifact=types.Part.from_text(text="v1"),
        custom_metadata={"origin": "turn2"},
    )
    ev1 = ADKEvent(
        invocation_id="inv_1",
        author="agent",
        actions=EventActions(artifact_delta={"report.txt": 0}, state_delta={}),
    )
    ev2 = ADKEvent(
        invocation_id="inv_2",
        author="agent",
        actions=EventActions(artifact_delta={"report.txt": 1}, state_delta={}),
    )
    session = SimpleNamespace(
        app_name=app_name,
        user_id=user_id,
        id=session_id,
        events=[ev1, ev2],
    )
    delta = await compute_artifact_delta_for_rewind(
        session=session,  # type: ignore[arg-type]
        rewind_event_index=1,
        artifact_service=artifact_service,
    )
    assert delta["report.txt"] == 2
    latest_ver = await artifact_service.get_artifact_version(
        app_name=app_name,
        user_id=user_id,
        session_id=session_id,
        filename="report.txt",
        version=2,
    )
    assert latest_ver is not None
    assert latest_ver.custom_metadata == {"origin": "turn1"}
