"""Regression tests ensuring `/evaluate`, `/optimize`, `/agent-card`, and `/mcp-server` use unified BYOK & tool hydration."""

from __future__ import annotations

from typing import Any
import uuid

import httpx
import pytest


@pytest.mark.asyncio
async def test_evaluate_and_optimize_use_app_byok_when_mock_fallback_disabled(
    app_client: tuple[Any, httpx.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`/evaluate` and `/optimize` resolve App BYOK credentials when platform keys and mock fallback are disabled."""
    app, client = app_client

    for cfg in (
        app.state.settings,
        app.state.runner_adapter._settings,
        app.state.coordinator._settings,
    ):
        monkeypatch.setattr(cfg, "allow_mock_model_fallback", False)
        monkeypatch.setattr(cfg, "openai_api_key", None)

    boot = (
        await client.post(
            "/v1/apps",
            json={"slug": f"byok-eval-{uuid.uuid4().hex[:6]}", "name": "BYOK Eval App"},
        )
    ).json()
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    cred_resp = await client.post(
        "/v1/credentials",
        headers=headers,
        json={
            "provider": "openai_native",
            "api_key": "sk-byok-eval-test-1234",
            "api_base": "https://api.example.com/v1",
            "allowed_models": ["deepseek-v4.1-flash"],
        },
    )
    assert cred_resp.status_code == 201, cred_resp.text

    agent_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": "demo-eval-bot",
            "name": "Demo Eval Bot",
            "model_provider": "openai_native",
            "model_name": "deepseek-v4.1-flash",
            "enabled_tools": ["get_current_time"],
        },
    )
    assert agent_resp.status_code == 201, agent_resp.text
    agent_id = agent_resp.json()["id"]

    disallowed_agent_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": "demo-blocked-bot",
            "name": "Demo Blocked Bot",
            "model_provider": "openai_native",
            "model_name": "gpt-4o-disallowed",
        },
    )
    assert disallowed_agent_resp.status_code == 201, disallowed_agent_resp.text
    disallowed_agent_id = disallowed_agent_resp.json()["id"]

    captured_apps: list[Any] = []
    orig_build = app.state.runner_adapter.build_resumable_adk_app

    def _spy_build(*args: Any, **kwargs: Any) -> Any:
        adk_app = orig_build(*args, **kwargs)
        captured_apps.append(adk_app)
        return adk_app

    async def _fake_eval(**kwargs: Any) -> dict[str, Any]:
        return {
            "agent_id": str(kwargs["agent"].id),
            "eval_set_id": kwargs["eval_set_id"],
            "cases": [],
        }

    async def _fake_opt(**kwargs: Any) -> dict[str, Any]:
        return {
            "agent_id": str(kwargs["agent"].id),
            "optimizer_type": kwargs["optimizer_type"],
            "eval_set_id": kwargs["eval_set_id"],
            "optimized_agents": [],
        }

    monkeypatch.setattr(app.state.runner_adapter, "build_resumable_adk_app", _spy_build)
    monkeypatch.setattr(
        "saas_agent.agent_runtime.eval_optimizer._execute_local_eval_service",
        _fake_eval,
    )
    monkeypatch.setattr(
        "saas_agent.agent_runtime.eval_optimizer._execute_optimize_agent_with_adk",
        _fake_opt,
    )

    eval_resp = await client.post(
        f"/v1/agents/{agent_id}/evaluate",
        headers=headers,
        json={
            "eval_set_id": "inline_eval_set",
            "num_runs": 1,
            "tool_trajectory_threshold": 1.0,
            "cases": [
                {
                    "eval_id": "case_1",
                    "user_query": "hi",
                    "expected_response": "hello",
                    "expected_tool_calls": [],
                }
            ],
        },
    )
    assert eval_resp.status_code == 200, eval_resp.text
    assert len(captured_apps) == 1
    eval_model = captured_apps[0].root_agent.model
    assert eval_model.model == "deepseek-v4.1-flash"
    assert eval_model.api_key == "sk-byok-eval-test-1234"
    assert eval_model.base_url == "https://api.example.com/v1"

    opt_resp = await client.post(
        f"/v1/agents/{agent_id}/optimize",
        headers=headers,
        json={
            "optimizer_type": "grid_search",
            "eval_set_id": "opt_eval_set",
            "cases": [{"eval_id": "case_1", "user_query": "hi", "expected_response": "hello"}],
            "param_grid": {"instruction": ["Be concise."]},
        },
    )
    assert opt_resp.status_code == 200, opt_resp.text
    assert len(captured_apps) == 2
    opt_model = captured_apps[1].root_agent.model
    assert opt_model.model == "deepseek-v4.1-flash"
    assert opt_model.api_key == "sk-byok-eval-test-1234"
    assert opt_model.base_url == "https://api.example.com/v1"

    # Negative: model outside allowed_models is rejected with 403 PermissionDeniedError
    blocked_resp = await client.post(
        f"/v1/agents/{disallowed_agent_id}/evaluate",
        headers=headers,
        json={"cases": [{"eval_id": "c1", "user_query": "hi"}]},
    )
    assert blocked_resp.status_code == 403, blocked_resp.text

    # Negative: after deleting BYOK credential, /evaluate fails loudly with 400 DOMAIN_ERROR
    del_resp = await client.delete("/v1/credentials/openai_native", headers=headers)
    assert del_resp.status_code in (200, 204), del_resp.text
    missing_key_resp = await client.post(
        f"/v1/agents/{agent_id}/evaluate",
        headers=headers,
        json={"cases": [{"eval_id": "c1", "user_query": "hi"}]},
    )
    assert missing_key_resp.status_code == 400, missing_key_resp.text
    err_body = missing_key_resp.json()["error"]
    assert err_body["code"] == "DOMAIN_ERROR"
    assert "SAAS_AGENT_ALLOW_MOCK_MODEL_FALLBACK=false" in err_body["message"]


@pytest.mark.asyncio
async def test_evaluate_agent_card_and_mcp_server_hydrate_registered_tools_and_primary_byok_fallback(
    app_client: tuple[Any, httpx.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`/evaluate`, `/agent-card`, and `/mcp-server` hydrate `registered_tool_slugs` and apply primary BYOK fallback."""
    app, client = app_client

    for cfg in (
        app.state.settings,
        app.state.runner_adapter._settings,
        app.state.coordinator._settings,
    ):
        monkeypatch.setattr(cfg, "allow_mock_model_fallback", False)
        monkeypatch.setattr(cfg, "openai_api_key", None)

    boot = (
        await client.post(
            "/v1/apps",
            json={"slug": f"byok-uni-{uuid.uuid4().hex[:6]}", "name": "BYOK Unified App"},
        )
    ).json()
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    cred_resp = await client.post(
        "/v1/credentials",
        headers=headers,
        json={
            "provider": "openai_native",
            "api_key": "sk-byok-fallback-5678",
            "api_base": "https://api.example.com/v1",
            "allowed_models": ["deepseek-v4.1-flash"],
        },
    )
    assert cred_resp.status_code == 201, cred_resp.text

    tool_resp = await client.post(
        "/v1/tools",
        headers=headers,
        json={
            "slug": "reg-calc-math",
            "name": "Registered Calculator",
            "kind": "builtin",
            "config": {"tool_name": "calculate_math"},
        },
    )
    assert tool_resp.status_code == 201, tool_resp.text

    # Agent uses `openai` provider (no direct `openai` BYOK row & no platform key),
    # triggering primary BYOK fallback to active `openai_native` credential.
    agent_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": "unified-fallback-bot",
            "name": "Unified Fallback Bot",
            "model_provider": "openai",
            "model_name": "gpt-4o-mini",
            "enabled_tools": [],
            "config": {"registered_tool_slugs": ["reg-calc-math"]},
        },
    )
    assert agent_resp.status_code == 201, agent_resp.text
    agent_id = agent_resp.json()["id"]

    captured_apps: list[Any] = []
    orig_build = app.state.runner_adapter.build_resumable_adk_app

    def _spy_build(*args: Any, **kwargs: Any) -> Any:
        adk_app = orig_build(*args, **kwargs)
        captured_apps.append(adk_app)
        return adk_app

    async def _fake_eval(**kwargs: Any) -> dict[str, Any]:
        return {
            "agent_id": str(kwargs["agent"].id),
            "eval_set_id": kwargs["eval_set_id"],
            "cases": [],
        }

    monkeypatch.setattr(app.state.runner_adapter, "build_resumable_adk_app", _spy_build)
    monkeypatch.setattr(
        "saas_agent.agent_runtime.eval_optimizer._execute_local_eval_service",
        _fake_eval,
    )

    eval_resp = await client.post(
        f"/v1/agents/{agent_id}/evaluate",
        headers=headers,
        json={"cases": [{"eval_id": "c1", "user_query": "hi"}]},
    )
    assert eval_resp.status_code == 200, eval_resp.text

    card_resp = await client.get(f"/v1/agents/{agent_id}/agent-card", headers=headers)
    assert card_resp.status_code == 200, card_resp.text

    mcp_resp = await client.get(f"/v1/agents/{agent_id}/mcp-server", headers=headers)
    assert mcp_resp.status_code == 200, mcp_resp.text

    assert len(captured_apps) >= 2
    for adk_app in captured_apps:
        model = adk_app.root_agent.model
        assert model.model == "deepseek-v4.1-flash"
        assert model.api_key == "sk-byok-fallback-5678"
        assert model.base_url == "https://api.example.com/v1"
        tool_names = {
            getattr(t, "name", None) or getattr(t, "__name__", None)
            for t in (adk_app.root_agent.tools or [])
        }
        assert "calculate_math" in tool_names


@pytest.mark.asyncio
async def test_evaluate_and_optimize_translate_upstream_llm_errors_to_structured_5xx(
    app_client: tuple[Any, httpx.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`/evaluate` and `/optimize` translate upstream LLM SDK failures to structured 502/503/504 JSON."""
    import openai

    _app, client = app_client
    boot = (
        await client.post(
            "/v1/apps",
            json={"slug": f"upstream-err-{uuid.uuid4().hex[:6]}", "name": "Upstream Err App"},
        )
    ).json()
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    cred_resp = await client.post(
        "/v1/credentials",
        headers=headers,
        json={
            "provider": "openai_responses",
            "api_key": "sk-upstream-err-test-1234",
            "api_base": "https://api.example.com/v1",
            "allowed_models": ["gpt-6.1-terra"],
        },
    )
    assert cred_resp.status_code == 201, cred_resp.text

    agent_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": "upstream-err-bot",
            "name": "Upstream Err Bot",
            "model_provider": "openai_responses",
            "model_name": "gpt-6.1-terra",
        },
    )
    assert agent_resp.status_code == 201, agent_resp.text
    agent_id = agent_resp.json()["id"]

    req_obj = httpx.Request("POST", "https://example.invalid/v1/responses")
    resp_400 = httpx.Response(400, request=req_obj)

    async def _raise_no_accounts(**_kwargs: Any) -> dict[str, Any]:
        raise openai.BadRequestError(
            "Error code: 400 - No available accounts: no available accounts",
            response=resp_400,
            body={"message": "No available accounts: no available accounts"},
        )

    async def _raise_timeout(**_kwargs: Any) -> dict[str, Any]:
        raise openai.APITimeoutError(request=req_obj)

    monkeypatch.setattr(
        "saas_agent.agent_runtime.eval_optimizer._execute_local_eval_service",
        _raise_no_accounts,
    )
    eval_resp = await client.post(
        f"/v1/agents/{agent_id}/evaluate",
        headers=headers,
        json={
            "eval_set_id": "inline_eval_set",
            "cases": [{"eval_id": "c1", "user_query": "hi"}],
        },
    )
    assert eval_resp.status_code == 503, eval_resp.text
    eval_err = eval_resp.json()["error"]
    assert eval_err["code"] == "UPSTREAM_MODEL_UNAVAILABLE"
    assert "no available accounts" in eval_err["message"].lower()

    monkeypatch.setattr(
        "saas_agent.agent_runtime.eval_optimizer._execute_optimize_agent_with_adk",
        _raise_timeout,
    )
    opt_resp = await client.post(
        f"/v1/agents/{agent_id}/optimize",
        headers=headers,
        json={
            "optimizer_type": "grid_search",
            "eval_set_id": "opt_eval_set",
            "cases": [{"eval_id": "c1", "user_query": "hi"}],
            "param_grid": {"temperature": [0.2]},
        },
    )
    assert opt_resp.status_code == 504, opt_resp.text
    opt_err = opt_resp.json()["error"]
    assert opt_err["code"] == "UPSTREAM_MODEL_TIMEOUT"

    # Upstream auth failure must return 502 (never 401) so admin UI doesn't treat it as expired JWT
    resp_401 = httpx.Response(401, request=req_obj)

    async def _raise_upstream_auth(**_kwargs: Any) -> dict[str, Any]:
        raise openai.AuthenticationError(
            "Invalid upstream API key",
            response=resp_401,
            body={"message": "Invalid upstream API key"},
        )

    monkeypatch.setattr(
        "saas_agent.agent_runtime.eval_optimizer._execute_local_eval_service",
        _raise_upstream_auth,
    )
    auth_eval_resp = await client.post(
        f"/v1/agents/{agent_id}/evaluate",
        headers=headers,
        json={"cases": [{"eval_id": "c1", "user_query": "hi"}]},
    )
    assert auth_eval_resp.status_code == 502, auth_eval_resp.text
    assert auth_eval_resp.json()["error"]["code"] == "UPSTREAM_MODEL_AUTH_ERROR"


@pytest.mark.asyncio
async def test_local_eval_service_is_installed_and_surfaces_case_inference_error(
    test_settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Native `LocalEvalService` imports cleanly via `google-adk[eval]` and propagates failure `error_message`."""
    from google.adk.evaluation.base_eval_service import InferenceResult, InferenceStatus
    from google.adk.evaluation.local_eval_service import LocalEvalService

    from saas_agent.agent_runtime.eval_optimizer import evaluate_agent_with_local_eval_service
    from saas_agent.agent_runtime.runner_adapter import ADKRunnerAdapter
    from saas_agent.agent_runtime.session_adapter import AppScopedSessionAdapter
    from saas_agent.domain.models import AgentModel

    adapter = ADKRunnerAdapter(
        session_adapter=AppScopedSessionAdapter(settings=test_settings),
        settings=test_settings,
    )
    agent_model = AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug="native-local-eval",
        name="Native Local Eval",
        model_provider="mock",
        model_name="mock-model",
        system_instruction="Be helpful.",
        template_type="llm_assistant",
        config={},
    )

    perform_calls = 0
    orig_perform = LocalEvalService.perform_inference

    async def _spy_perform(self: LocalEvalService, req: Any):
        nonlocal perform_calls
        perform_calls += 1
        async for item in orig_perform(self, req):
            yield item

    def _forbid_fallback(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Fallback evaluator should not run when LocalEvalService is installed")

    monkeypatch.setattr(LocalEvalService, "perform_inference", _spy_perform)
    monkeypatch.setattr(
        "saas_agent.agent_runtime.eval_optimizer._build_local_evaluator_without_gcp",
        _forbid_fallback,
    )

    res = await evaluate_agent_with_local_eval_service(
        runner_adapter=adapter,
        agent=agent_model,
        app_id=agent_model.app_id,
        user_id=uuid.uuid4(),
        eval_set_id="native_eval_set",
        cases=[{"eval_id": "c_ok", "user_query": "hello", "expected_response": "hi"}],
    )
    assert perform_calls == 1
    assert len(res["cases"]) == 1
    assert "error_message" not in res["cases"][0]

    async def _failing_perform(self: LocalEvalService, req: Any):
        yield InferenceResult(
            app_name=req.app_name,
            eval_set_id=req.eval_set_id,
            eval_case_id="c_fail",
            session_id="sess-fail",
            status=InferenceStatus.FAILURE,
            error_message="boom",
            repetition_index=0,
        )

    monkeypatch.setattr(LocalEvalService, "perform_inference", _failing_perform)
    fail_res = await evaluate_agent_with_local_eval_service(
        runner_adapter=adapter,
        agent=agent_model,
        app_id=agent_model.app_id,
        user_id=uuid.uuid4(),
        eval_set_id="native_eval_fail",
        cases=[{"eval_id": "c_fail", "user_query": "hello", "expected_response": "hi"}],
    )
    assert len(fail_res["cases"]) == 1
    assert fail_res["cases"][0]["final_eval_status"] == "FAILED"
    assert fail_res["cases"][0]["error_message"] == "boom"
