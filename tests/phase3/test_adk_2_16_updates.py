"""Regression tests for Google ADK 2.16.1+ upgrades and compatibility fixes."""

from __future__ import annotations

import importlib
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from typing import Any
import uuid

from google.adk.evaluation.eval_metrics import EvalMetric, PrebuiltMetrics
from google.adk.errors.input_validation_error import InputValidationError
from google.adk.plugins import LoggingPlugin
from google.genai import types
import httpx
import pytest

from saas_agent.agent_runtime.a2a_server import (
    _extract_a2a_message_parts,
    build_adk_a2a_starlette_app,
    build_adk_file_uri_policy,
)
from saas_agent.agent_runtime.agent_spec import A2aAgentSpec
from saas_agent.agent_runtime.artifact_service import PostgresArtifactService
from saas_agent.agent_runtime.eval_optimizer import (
    _build_local_evaluator_without_gcp,
    optimize_agent_with_adk,
)
from saas_agent.agent_runtime.mcp_skills import (
    build_adk_skill_from_spec,
    build_mcp_toolset,
    build_skill_toolset,
)
from saas_agent.agent_runtime.plugins import resolve_plugins
from saas_agent.agent_runtime.runner_adapter import ADKRunnerAdapter
from saas_agent.agent_runtime.session_adapter import (
    format_adk_app_name,
    format_adk_user_id,
)
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError, PermissionDeniedError
from saas_agent.domain.models import AgentModel, SandboxStatus
from saas_agent.sandbox.environment import SaasManagedEnvironment
from saas_agent.sandbox.manager import SandboxManager, SandboxRuntimeBinding
from tests.conftest import TEST_PLATFORM_ADMIN_KEY


async def _bootstrap_app(client: httpx.AsyncClient, slug_prefix: str) -> dict[str, Any]:
    resp = await client.post(
        "/v1/apps",
        headers={"X-Platform-Admin-Key": TEST_PLATFORM_ADMIN_KEY},
        json={
            "name": f"{slug_prefix}-app",
            "slug": f"{slug_prefix}-{uuid.uuid4().hex[:6]}",
            "user_email": f"u_{uuid.uuid4().hex[:6]}@example.com",
        },
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


def test_efficiency_evaluators_and_public_get_active_events_import() -> None:
    """Verify dual-version resolution for efficiency evaluators and public get_active_events."""
    for metric_name in (
        PrebuiltMetrics.TOOL_CALL_COUNT_V1.value,
        PrebuiltMetrics.INFERENCE_CALL_COUNT_V1.value,
        PrebuiltMetrics.TOKEN_USAGE_V1.value,
        PrebuiltMetrics.INVOCATION_DURATION_V1.value,
    ):
        ev = _build_local_evaluator_without_gcp(
            EvalMetric(metric_name=metric_name)
        )
        assert ev is not None

    eval_runner_mod = importlib.import_module("tests.evaluation.adk_eval_runner")
    assert eval_runner_mod._InvocationDurationV1Evaluator is not None
    assert eval_runner_mod._ToolCallCountV1Evaluator is not None

    from google.adk.events import get_active_events

    assert callable(get_active_events)


def test_a2a_file_uri_policy_modes_and_sdk_wiring(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify default-deny, allow_prefixes, drop, reject, and ADK config wiring."""
    app, _ = app_client
    runner_adapter: ADKRunnerAdapter = app.state.runner_adapter

    raw_params = {
        "message": {
            "parts": [
                {
                    "kind": "file",
                    "file": {
                        "name": "secret\n\".pdf",
                        "mimeType": "application/pdf",
                        "uri": "https://evil.example.com/secret.pdf",
                    },
                },
                {
                    "kind": "file",
                    "file": {
                        "name": "public.pdf",
                        "mimeType": "application/pdf",
                        "uri": "https://trusted.example.com/docs/public.pdf",
                    },
                },
            ]
        }
    }

    # 1. Default policy denies all URIs with sanitized placeholder text
    default_parts = _extract_a2a_message_parts(raw_params)
    assert len(default_parts) == 2
    assert all(p.file_data is None for p in default_parts)
    assert default_parts[0].text is not None
    assert "[A2A file reference not loaded:" in default_parts[0].text
    assert "\n" not in default_parts[0].text

    # 2. allow_prefixes allows trusted prefix only
    prefix_parts = _extract_a2a_message_parts(
        raw_params,
        file_uri_policy={"allowed_prefixes": ["https://trusted.example.com/docs/"]},
    )
    assert len(prefix_parts) == 2
    assert prefix_parts[0].file_data is None
    assert prefix_parts[0].text is not None and "not loaded" in prefix_parts[0].text
    assert (
        prefix_parts[1].file_data is not None
        and prefix_parts[1].file_data.file_uri
        == "https://trusted.example.com/docs/public.pdf"
    )

    # 3. drop omits disallowed URI
    drop_parts = _extract_a2a_message_parts(
        raw_params,
        file_uri_policy={
            "mode": "allow_prefixes",
            "allowed_prefixes": ["https://trusted.example.com/"],
            "on_disallowed": "drop",
        },
    )
    assert len(drop_parts) == 1
    assert (
        drop_parts[0].file_data is not None
        and drop_parts[0].file_data.file_uri
        == "https://trusted.example.com/docs/public.pdf"
    )

    # 4. reject raises PermissionDeniedError
    with pytest.raises(PermissionDeniedError):
        _extract_a2a_message_parts(
            raw_params,
            file_uri_policy={"mode": "deny_all", "on_disallowed": "reject"},
        )

    # 5. ADK native FileUriPolicy wiring on RemoteA2aAgent & to_a2a
    from google.adk.a2a.agent.config import A2aRemoteAgentConfig
    from google.adk.a2a.executor.config import A2aAgentExecutorConfig

    if "file_uri_policy" in A2aRemoteAgentConfig.model_fields:
        spec = A2aAgentSpec(
            name="remote_policy_agent",
            agent_card={
                "name": "remote_policy_agent",
                "description": "Remote",
                "url": "https://a2a.example.com/rpc",
                "version": "1.0.0",
                "capabilities": {},
                "defaultInputModes": ["text/plain"],
                "defaultOutputModes": ["text/plain"],
                "skills": [],
            },
            file_uri_policy={"allowed_prefixes": ["https://trusted.example.com/"]},
        )
        remote_agent = runner_adapter._build_remote_a2a_agent(spec)
        expected_policy = build_adk_file_uri_policy(
            {"allowed_prefixes": ["https://trusted.example.com/"]}
        )
        assert remote_agent._config.file_uri_policy == expected_policy

    if "file_uri_policy" in A2aAgentExecutorConfig.model_fields:
        agent_model = AgentModel(
            id=uuid.uuid4(),
            app_id=uuid.uuid4(),
            slug="a2a-policy-srv",
            name="A2A Policy Server",
            description="desc",
            system_instruction="hi",
            model_provider="mock",
            model_name="mock-adk-model",
            template_type="llm_assistant",
            enabled_tools=[],
            config={
                "a2a_file_uri_policy": {
                    "allowed_prefixes": ["https://trusted.example.com/"]
                }
            },
        )
        starlette_app = build_adk_a2a_starlette_app(
            agent=agent_model,
            runner_adapter=runner_adapter,
        )
        assert starlette_app is not None


@pytest.mark.asyncio
async def test_postgres_artifact_service_session_id_none_user_namespace(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """session_id=None maps bare filename to user:<filename> in user namespace."""
    app, client = app_client
    boot = await _bootstrap_app(client, "art-none")
    app_id = uuid.UUID(boot["app_id"])
    user_id = uuid.UUID(boot["default_user_id"])
    app_name = format_adk_app_name(app_id, uuid.uuid4())
    adk_uid = format_adk_user_id(app_id, user_id)

    svc = PostgresArtifactService(app.state.db_manager)

    ver = await svc.save_artifact(
        app_name=app_name,
        user_id=adk_uid,
        filename="prefs.txt",
        artifact=types.Part.from_text(text="dark-mode"),
        session_id=None,
    )
    assert ver == 0

    loaded_none = await svc.load_artifact(
        app_name=app_name,
        user_id=adk_uid,
        filename="prefs.txt",
        session_id=None,
    )
    assert loaded_none is not None and loaded_none.text == "dark-mode"

    loaded_prefixed = await svc.load_artifact(
        app_name=app_name,
        user_id=adk_uid,
        filename="user:prefs.txt",
        session_id="any-session-id",
    )
    assert loaded_prefixed is not None and loaded_prefixed.text == "dark-mode"

    keys = await svc.list_artifact_keys(
        app_name=app_name,
        user_id=adk_uid,
        session_id=None,
    )
    assert keys == ["user:prefs.txt"]

    assert await svc.list_versions(
        app_name=app_name, user_id=adk_uid, filename="prefs.txt", session_id=None
    ) == [0]

    await svc.delete_artifact(
        app_name=app_name, user_id=adk_uid, filename="prefs.txt", session_id=None
    )
    assert (
        await svc.load_artifact(
            app_name=app_name,
            user_id=adk_uid,
            filename="user:prefs.txt",
            session_id=None,
        )
        is None
    )

    with pytest.raises(InputValidationError):
        await svc.save_artifact(
            app_name=app_name,
            user_id=adk_uid,
            filename="invalid.txt",
            artifact=types.Part.from_text(text="bad"),
            session_id="",
        )


@pytest.mark.asyncio
async def test_saas_managed_environment_release_closes_and_is_idempotent(
    app_client: tuple[Any, httpx.AsyncClient],
    tmp_path: Path,
) -> None:
    """BaseEnvironment.release(ctx) closes active sandbox, works uncached, and is idempotent."""
    app, client = app_client
    boot = await _bootstrap_app(client, "sbx-release")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    app_id = uuid.UUID(boot["app_id"])
    user_id = uuid.UUID(boot["default_user_id"])

    agent_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={"slug": "sbx-rel-agent", "name": "Sandbox Release Agent"},
    )
    assert agent_resp.status_code == 201
    agent_id = uuid.UUID(agent_resp.json()["id"])

    conv_resp = await client.post(
        "/v1/conversations",
        headers=headers,
        json={"agent_id": str(agent_id)},
    )
    assert conv_resp.status_code == 201
    conv = conv_resp.json()
    conv_id = uuid.UUID(conv["id"])
    adk_sid = conv["active_adk_session_id"]

    local_settings = Settings(
        database_url=app.state.settings.database_url,
        redis_url=app.state.settings.redis_url,
        platform_admin_api_key=TEST_PLATFORM_ADMIN_KEY,
        allow_local_environment=True,
        sandbox_local_root=str(tmp_path / "sbx"),
        sandbox_default_backend="local",
    )
    sbx_mgr = SandboxManager(
        db_manager=app.state.db_manager,
        redis_manager=app.state.redis_manager,
        settings=local_settings,
    )
    binding = SandboxRuntimeBinding(
        app_id=app_id,
        user_id=user_id,
        adk_session_id=adk_sid,
        conversation_id=conv_id,
        agent_id=agent_id,
        run_id=uuid.uuid4(),
        sandbox_manager=sbx_mgr,
    )
    ctx = SimpleNamespace(
        session=SimpleNamespace(
            app_name=format_adk_app_name(app_id, agent_id),
            user_id=format_adk_user_id(app_id, user_id),
            id=adk_sid,
        )
    )

    env1 = SaasManagedEnvironment(
        env_spec={"type": "local", "scope": "session", "env_key": "work"},
        sandbox_manager=sbx_mgr,
        runtime_binding=binding,
        settings=local_settings,
    )
    await env1.initialize(ctx=ctx)  # type: ignore[arg-type]
    rows_before = await sbx_mgr.list_sandboxes(app_id=app_id, user_id=user_id)
    assert len(rows_before) == 1
    assert rows_before[0].status == SandboxStatus.ACTIVE.value

    # Uncached instance release destroys DB + backend resource cleanly
    env_fresh = SaasManagedEnvironment(
        env_spec={"type": "local", "scope": "session", "env_key": "work"},
        sandbox_manager=sbx_mgr,
        runtime_binding=binding,
        settings=local_settings,
    )
    await env_fresh.release(ctx)  # type: ignore[arg-type]
    rows_after = await sbx_mgr.list_sandboxes(app_id=app_id, user_id=user_id)
    assert rows_after[0].status == SandboxStatus.CLOSED.value
    assert any(
        getattr(evt, "name", None) == "adk_sandbox_lifecycle"
        and evt.value.get("action") == "released"
        for evt in binding.pending_events
    )

    # Idempotent repeat release on cached instance does not fail
    await env1.release(ctx)  # type: ignore[arg-type]

    # Next initialize creates a new sandbox
    await env1.initialize(ctx=ctx)  # type: ignore[arg-type]
    rows_recreated = await sbx_mgr.list_sandboxes(app_id=app_id, user_id=user_id)
    assert len(rows_recreated) == 2
    assert any(r.status == SandboxStatus.ACTIVE.value for r in rows_recreated)
    await env1.release(ctx)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_optional_adk_2_16_plus_capabilities(
    app_client: tuple[Any, httpx.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify markdown skills, MCP include_output_schema, LoggingPlugin limits, optimizer scheduler, and live context updates."""
    app, client = app_client

    # 1. Skills load_skill_from_markdown (without top-level name, with resources)
    md_skill = """---
name: markdown-helper
description: Helpful markdown skill
---
Follow step 1 and step 2.
"""
    skills = build_adk_skill_from_spec(
        {
            "markdown": md_skill,
            "resources": {"references": {"guide.md": "Reference content"}},
        }
    )
    assert len(skills) == 1
    assert skills[0].name == "markdown-helper"
    assert skills[0].resources.references["guide.md"] == "Reference content"

    toolset = build_skill_toolset(
        [{"markdown": md_skill}],
        settings=app.state.settings,
    )
    assert toolset is not None

    with pytest.raises(DomainError):
        build_adk_skill_from_spec({"source": "markdown", "markdown": "missing frontmatter"})

    # 2. MCP include_output_schema passthrough (guarded by ADK signature)
    import inspect
    from google.adk.tools.mcp_tool import McpToolset

    if "include_output_schema" in inspect.signature(McpToolset.__init__).parameters:
        mcp_ts = build_mcp_toolset(
            {
                "name": "mcp_schema_flag",
                "url": "https://mcp.example.com/mcp",
                "include_output_schema": False,
            },
            allow_private_urls=False,
        )
        assert mcp_ts._include_output_schema is False

    # 3. LoggingPlugin max_content_length / max_args_length
    if "max_content_length" in inspect.signature(LoggingPlugin.__init__).parameters:
        plugins = resolve_plugins(
            [
                {
                    "type": "logging",
                    "max_content_length": 512,
                    "max_args_length": None,
                }
            ]
        )
        log_plugins = [p for p in plugins if isinstance(p, LoggingPlugin)]
        assert len(log_plugins) == 1
        assert log_plugins[0]._max_content_length == 512
        assert log_plugins[0]._max_args_length is None

        with pytest.raises(DomainError):
            resolve_plugins([{"type": "logging", "max_content_length": -5}])

    # 4. RunConfig.enable_live_context_updates passthrough
    from google.adk.agents.run_config import RunConfig as ADKRunConfig

    runner_adapter: ADKRunnerAdapter = app.state.runner_adapter
    if "enable_live_context_updates" in ADKRunConfig.model_fields:
        dummy_agent = AgentModel(
            id=uuid.uuid4(),
            app_id=uuid.uuid4(),
            slug="live-ctx-agent",
            name="Live Ctx Agent",
            description="desc",
            system_instruction="hi",
            model_provider="mock",
            model_name="mock-adk-model",
            template_type="llm_assistant",
            enabled_tools=[],
            config={"run_config": {"enable_live_context_updates": False}},
        )
        rc = runner_adapter._build_adk_run_config(dummy_agent)
        assert rc.enable_live_context_updates is False

    # 5. GridSearchAgentOptimizer scheduler & seed forwarding
    from google.adk.optimization._grid_search_agent_optimizer import (
        GridSearchAgentOptimizer,
        GridSearchAgentOptimizerConfig,
        GridSearchAgentWithScores,
    )
    from google.adk.optimization.data_types import OptimizerResult

    if "scheduler" in GridSearchAgentOptimizerConfig.model_fields:
        boot = await _bootstrap_app(client, "opt-sched")
        headers = {"Authorization": f"Bearer {boot['access_token']}"}
        agent_resp = await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "opt-sched-agent",
                "name": "Opt Scheduler Agent",
                "model_provider": "mock",
                "model_name": "mock-adk-model",
                "system_instruction": "Answer concisely.",
            },
        )
        assert agent_resp.status_code == 201
        agent_id = agent_resp.json()["id"]

        captured: dict[str, Any] = {}

        async def _fake_optimize(self, *, initial_agent, sampler):
            del sampler
            captured["scheduler"] = self._config.scheduler
            captured["seed"] = self._config.seed
            return OptimizerResult(
                optimized_agents=[
                    GridSearchAgentWithScores(
                        optimized_agent=initial_agent,
                        overall_score=0.9,
                        latency_sec=0.1,
                        token_usage={"total_tokens": 10},
                        metadata={},
                    )
                ]
            )

        monkeypatch.setattr(GridSearchAgentOptimizer, "optimize", _fake_optimize)

        fake_sampler_mod = ModuleType("google.adk.optimization.local_eval_sampler")

        class _FakeSamplerConfig:
            def __init__(self, **kwargs: Any) -> None:
                self.kwargs = kwargs

        class _FakeSampler:
            def __init__(self, **kwargs: Any) -> None:
                self.kwargs = kwargs

        fake_sampler_mod.LocalEvalSamplerConfig = _FakeSamplerConfig  # type: ignore[attr-defined]
        fake_sampler_mod.LocalEvalSampler = _FakeSampler  # type: ignore[attr-defined]
        monkeypatch.setitem(
            sys.modules, "google.adk.optimization.local_eval_sampler", fake_sampler_mod
        )

        opt_resp = await client.post(
            f"/v1/agents/{agent_id}/optimize",
            headers=headers,
            json={
                "optimizer_type": "grid_search",
                "cases": [{"user_query": "hi", "expected_response": "hello"}],
                "param_grid": {"instruction": ["a", "b"]},
                "scheduler": "successive_halving",
                "seed": 42,
            },
        )
        assert opt_resp.status_code == 200, opt_resp.text
        assert captured == {"scheduler": "successive_halving", "seed": 42}

        # Invalid scheduler rejected by Pydantic validator -> 422 from FastAPI
        bad_resp = await client.post(
            f"/v1/agents/{agent_id}/optimize",
            headers=headers,
            json={
                "optimizer_type": "grid_search",
                "cases": [{"user_query": "hi", "expected_response": "hello"}],
                "param_grid": {"instruction": ["a"]},
                "scheduler": "unknown_sched",
            },
        )
        assert bad_resp.status_code == 422

        # Direct call with unsupported scheduler raises DomainError
        async with app.state.db_manager.session(app_id=uuid.UUID(boot["app_id"])) as db_s:
            from saas_agent.domain.repositories import AgentRepository

            ag_row = await AgentRepository(db_s).get_agent(
                uuid.UUID(boot["app_id"]), uuid.UUID(agent_id)
            )
        with pytest.raises(DomainError):
            await optimize_agent_with_adk(
                runner_adapter=runner_adapter,
                agent=ag_row,
                app_id=uuid.UUID(boot["app_id"]),
                user_id=uuid.UUID(boot["default_user_id"]),
                optimizer_type="grid_search",
                eval_set_id="bad",
                cases=[{"user_query": "hi", "expected_response": "hello"}],
                param_grid={"instruction": ["a"]},
                scheduler="invalid",
            )
