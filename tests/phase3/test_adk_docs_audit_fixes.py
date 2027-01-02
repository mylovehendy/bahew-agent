"""Regression tests for ADK 2.15.1 & official docs audit fixes (P0 + P1)."""

from __future__ import annotations

import asyncio
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from typing import Any
import uuid

from ag_ui.core import EventType, ResumeEntry, RunAgentInput, UserMessage
from google.adk.agents import LlmAgent
from google.adk.events.event import Event as ADKEvent
from google.adk.events.event_actions import EventActions
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.optimization._grid_search_agent_optimizer import (
    GridSearchAgentOptimizer,
    GridSearchAgentWithScores,
)
from google.adk.optimization.data_types import OptimizerResult
from google.adk.sessions.base_session_service import GetSessionConfig
from google.genai import types
import httpx
import pytest

from saas_agent.agent_runtime.eval_optimizer import optimize_agent_with_adk
from saas_agent.agent_runtime.runner_adapter import ADKRunnerAdapter
from saas_agent.agent_runtime.session_adapter import AppScopedSessionAdapter
from saas_agent.config import Settings
from saas_agent.domain.exceptions import PermissionDeniedError
from saas_agent.domain.models import AdkSessionBindingModel, AgentModel
from saas_agent.domain.repositories import ConversationRepository
from tests.conftest import TEST_PLATFORM_ADMIN_KEY, parse_sse_frames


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


class _ErrorEventLlm(BaseLlm):
    model: str = "error-event-llm"

    async def generate_content_async(self, llm_request: Any, stream: bool = False):
        del llm_request, stream
        yield LlmResponse(
            error_code="SAFETY",
            error_message="Blocked by safety policy",
            finish_reason=types.FinishReason.SAFETY,
        )


@pytest.mark.asyncio
async def test_p0_1_adk_error_code_event_surfaces_run_error_instead_of_run_finished(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    app, client = app_client
    boot = await _bootstrap_app(client, "p0-err-evt")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    app_id = uuid.UUID(boot["app_id"])
    user_id = uuid.UUID(boot["default_user_id"])

    agent_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={"slug": "p0-err-agent", "name": "Error Event Agent"},
    )
    assert agent_resp.status_code == 201
    agent_id = uuid.UUID(agent_resp.json()["id"])

    conv_resp = await client.post(
        "/v1/conversations",
        headers=headers,
        json={"agent_id": str(agent_id)},
    )
    assert conv_resp.status_code == 201
    conv_id = uuid.UUID(conv_resp.json()["id"])

    runner_adapter: ADKRunnerAdapter = app.state.runner_adapter
    session_adapter: AppScopedSessionAdapter = app.state.session_adapter
    db_manager = app.state.db_manager

    async with db_manager.session(app_id=app_id) as db_session:
        binding = await session_adapter.ensure_session_for_conversation(
            db_session,
            app_id=app_id,
            user_id=user_id,
            conversation_id=conv_id,
            agent_id=agent_id,
        )

    agent_model = AgentModel(
        id=agent_id,
        app_id=app_id,
        slug="p0-err-agent",
        name="Error Event Agent",
        template_type="llm_assistant",
        model_provider="mock",
        model_name="mock-adk-model",
        system_instruction="Test error event",
        enabled_tools=[],
        skills=[],
        mcp_servers=[],
        plugins=[],
        config={"enable_agui_frontend_tools": False},
        version=1,
    )

    orig_build = runner_adapter.build_resumable_adk_app

    def _patched_build(*args: Any, **kwargs: Any):
        adk_app = orig_build(*args, **kwargs)
        err_root = adk_app.root_agent.clone(update={"model": _ErrorEventLlm()})
        return adk_app.model_copy(update={"root_agent": err_root})

    runner_adapter.build_resumable_adk_app = _patched_build  # type: ignore[method-assign]
    try:
        events = [
            ev
            async for ev in runner_adapter.run_agui_stream(
                agent_model=agent_model,
                session_binding=binding,
                run_input=RunAgentInput(
                    thread_id=str(conv_id),
                    run_id=str(uuid.uuid4()),
                    state={},
                    messages=[UserMessage(id="m_err", content="trigger safety")],
                    tools=[],
                    context=[],
                    forwarded_props={},
                ),
            )
        ]
    finally:
        runner_adapter.build_resumable_adk_app = orig_build  # type: ignore[method-assign]

    assert events[-1].type == EventType.RUN_ERROR
    assert events[-1].code == "SAFETY"
    assert "Blocked by safety policy" in events[-1].message
    assert not any(ev.type == EventType.RUN_FINISHED for ev in events)


@pytest.mark.asyncio
async def test_p0_2_synthetic_confirm_changes_and_mcp_approval_resume_without_function_call_in_session(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    app, client = app_client
    boot = await _bootstrap_app(client, "p0-synth-resume")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    app_id = uuid.UUID(boot["app_id"])
    user_id = uuid.UUID(boot["default_user_id"])

    agent_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={"slug": "p0-synth-agent", "name": "Synth Resume Agent"},
    )
    assert agent_resp.status_code == 201
    agent_id = uuid.UUID(agent_resp.json()["id"])

    conv_resp = await client.post(
        "/v1/conversations",
        headers=headers,
        json={"agent_id": str(agent_id)},
    )
    assert conv_resp.status_code == 201
    conv_id = uuid.UUID(conv_resp.json()["id"])

    runner_adapter: ADKRunnerAdapter = app.state.runner_adapter
    session_adapter: AppScopedSessionAdapter = app.state.session_adapter
    db_manager = app.state.db_manager

    async with db_manager.session(app_id=app_id) as db_session:
        binding = await session_adapter.ensure_session_for_conversation(
            db_session,
            app_id=app_id,
            user_id=user_id,
            conversation_id=conv_id,
            agent_id=agent_id,
        )

    guarded = session_adapter.build_guarded_proxy(binding)
    sess = await guarded.get_session(
        app_name=binding.adk_app_name,
        user_id=binding.adk_user_id,
        session_id=binding.adk_session_id,
    )
    assert sess is not None
    await guarded.append_event(
        sess,
        ADKEvent(
            invocation_id="state_update_synth",
            author="user",
            actions=EventActions(
                state_delta={
                    "_ag_ui_open_interrupts": {
                        "synth_confirm_1": "confirm_changes",
                        "mcpr_synth_1": "mcp_approval",
                    }
                }
            ),
        ),
    )

    agent_model = AgentModel(
        id=agent_id,
        app_id=app_id,
        slug="p0-synth-agent",
        name="Synth Resume Agent",
        template_type="llm_assistant",
        model_provider="mock",
        model_name="mock-adk-model",
        system_instruction="Test synthetic resume",
        enabled_tools=[],
        skills=[],
        mcp_servers=[],
        plugins=[],
        config={"enable_agui_frontend_tools": False},
        version=1,
    )

    # Resuming synthetic interrupts must convert to user decision text rather than
    # sending unpersisted FunctionResponses that trigger ADK ValueError.
    events = [
        ev
        async for ev in runner_adapter.run_agui_stream(
            agent_model=agent_model,
            session_binding=binding,
            run_input=RunAgentInput(
                thread_id=str(conv_id),
                run_id=str(uuid.uuid4()),
                state={},
                messages=[],
                tools=[],
                context=[],
                forwarded_props={},
                resume=[
                    ResumeEntry(
                        interrupt_id="synth_confirm_1",
                        status="resolved",
                        payload={"accepted": True},
                    ),
                    ResumeEntry(
                        interrupt_id="mcpr_synth_1",
                        status="resolved",
                        payload={"approve": True},
                    ),
                ],
            ),
        )
    ]
    assert events[-1].type == EventType.RUN_FINISHED
    assert events[-1].outcome is None

    # Subsequent turn should not be wedged
    follow_events = [
        ev
        async for ev in runner_adapter.run_agui_stream(
            agent_model=agent_model,
            session_binding=binding,
            run_input=RunAgentInput(
                thread_id=str(conv_id),
                run_id=str(uuid.uuid4()),
                state={},
                messages=[UserMessage(id="m_after", content="Next question")],
                tools=[],
                context=[],
                forwarded_props={},
            ),
        )
    ]
    assert follow_events[-1].type == EventType.RUN_FINISHED


@pytest.mark.asyncio
async def test_p0_3_credential_resume_and_cancel_paused_run_clear_open_interrupts(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    app, client = app_client
    boot = await _bootstrap_app(client, "p0-cred-clear")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    app_id = uuid.UUID(boot["app_id"])
    user_id = uuid.UUID(boot["default_user_id"])

    agent_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": "p0-cred-agent",
            "name": "Credential Agent",
            "enabled_tools": [
                "authenticated_service_echo",
                "request_sensitive_action_approval",
            ],
        },
    )
    assert agent_resp.status_code == 201
    agent_id = uuid.UUID(agent_resp.json()["id"])

    # Case A: adk_request_credential resume clears _ag_ui_open_interrupts and remaps ID
    conv_resp = await client.post(
        "/v1/conversations",
        headers=headers,
        json={"agent_id": str(agent_id)},
    )
    assert conv_resp.status_code == 201
    conv_id = conv_resp.json()["id"]

    run1 = await client.post(
        f"/v1/conversations/{conv_id}/runs?stream=true",
        headers=headers,
        json={
            "agui_input": {
                "threadId": conv_id,
                "runId": str(uuid.uuid4()),
                "state": {},
                "messages": [{"id": "m1", "role": "user", "content": "Fetch [CALL_AUTH_TOOL: invoices]"}],
                "tools": [],
                "context": [],
                "forwardedProps": {},
            }
        },
    )
    assert run1.status_code == 200
    frames1 = parse_sse_frames(run1.text)
    fin1 = next(f["data"] for f in reversed(frames1) if f["data"]["type"] == "RUN_FINISHED")
    assert fin1["outcome"]["type"] == "interrupt"
    int_id = fin1["outcome"]["interrupts"][0]["id"]
    paused_run_id = run1.headers["X-Run-Id"]

    resumed = await client.post(
        f"/v1/runs/{paused_run_id}/resume",
        headers=headers,
        json={
            "interrupt_id": int_id,
            "confirmed": True,
            "payload": {
                "auth_type": "http",
                "http": {"scheme": "bearer", "credentials": {"token": "tok_ok_123"}},
            },
        },
    )
    assert resumed.status_code == 200
    resumed_run_id = resumed.json()["id"]
    for _ in range(40):
        st = (await client.get(f"/v1/runs/{resumed_run_id}", headers=headers)).json()["status"]
        if st in ("completed", "failed", "paused"):
            break
        await asyncio.sleep(0.05)
    assert st == "completed"
    resumed_frames = parse_sse_frames(
        (await client.get(f"/v1/runs/{resumed_run_id}/events", headers=headers)).text
    )
    assert resumed_frames[-1]["data"]["type"] == "RUN_FINISHED"
    assert resumed_frames[-1]["data"].get("outcome") is None

    # Normal follow-up turn must succeed (not wedged with INTERRUPT_RESUME_REQUIRED)
    follow = await client.post(
        f"/v1/conversations/{conv_id}/runs?stream=true",
        headers=headers,
        json={
            "agui_input": {
                "threadId": conv_id,
                "runId": str(uuid.uuid4()),
                "state": {},
                "messages": [{"id": "m2", "role": "user", "content": "Hello again"}],
                "tools": [],
                "context": [],
                "forwardedProps": {},
            }
        },
    )
    assert follow.status_code == 200
    follow_frames = parse_sse_frames(follow.text)
    assert follow_frames[-1]["data"]["type"] == "RUN_FINISHED"

    # Case B: cancelling a PAUSED run clears _ag_ui_open_interrupts so conversation can continue
    conv2_id = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": str(agent_id)},
        )
    ).json()["id"]
    run2 = await client.post(
        f"/v1/conversations/{conv2_id}/runs?stream=true",
        headers=headers,
        json={
            "agui_input": {
                "threadId": conv2_id,
                "runId": str(uuid.uuid4()),
                "state": {},
                "messages": [{"id": "m3", "role": "user", "content": "Run [CALL_APPROVAL: delete_records]"}],
                "tools": [],
                "context": [],
                "forwardedProps": {},
            }
        },
    )
    assert run2.status_code == 200
    paused2_id = run2.headers["X-Run-Id"]
    cancel_resp = await client.post(f"/v1/runs/{paused2_id}/cancel", headers=headers)
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["status"] == "cancelled"

    follow2 = await client.post(
        f"/v1/conversations/{conv2_id}/runs?stream=true",
        headers=headers,
        json={
            "agui_input": {
                "threadId": conv2_id,
                "runId": str(uuid.uuid4()),
                "state": {},
                "messages": [{"id": "m4", "role": "user", "content": "Continue after cancel"}],
                "tools": [],
                "context": [],
                "forwardedProps": {},
            }
        },
    )
    assert follow2.status_code == 200
    follow2_frames = parse_sse_frames(follow2.text)
    assert follow2_frames[-1]["data"]["type"] == "RUN_FINISHED"


@pytest.mark.asyncio
async def test_p0_4_conversation_state_endpoint_filters_non_whitelisted_user_state(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    app, client = app_client
    boot = await _bootstrap_app(client, "p0-user-state")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    app_id = uuid.UUID(boot["app_id"])
    user_id = uuid.UUID(boot["default_user_id"])

    agent_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": "p0-user-state-agent",
            "name": "User State Filter Agent",
            "config": {"allow_scoped_state_keys": ["user:pref"]},
        },
    )
    assert agent_resp.status_code == 201
    agent_id = uuid.UUID(agent_resp.json()["id"])

    conv_id = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": str(agent_id)},
        )
    ).json()["id"]

    session_adapter: AppScopedSessionAdapter = app.state.session_adapter
    db_manager = app.state.db_manager
    async with db_manager.session(app_id=app_id) as db_session:
        binding = await session_adapter.ensure_session_for_conversation(
            db_session,
            app_id=app_id,
            user_id=user_id,
            conversation_id=uuid.UUID(conv_id),
            agent_id=agent_id,
        )

    guarded = session_adapter.build_guarded_proxy(binding)
    sess = await guarded.get_session(
        app_name=binding.adk_app_name,
        user_id=binding.adk_user_id,
        session_id=binding.adk_session_id,
    )
    assert sess is not None
    await guarded.append_event(
        sess,
        ADKEvent(
            invocation_id="server_write_user_state",
            author="agent",
            actions=EventActions(
                state_delta={
                    "user:pref": "compact",
                    "user:secret_token": "shh_internal_secret",
                }
            ),
        ),
    )

    state_resp = await client.get(f"/v1/conversations/{conv_id}/state", headers=headers)
    assert state_resp.status_code == 200
    body = state_resp.json()
    assert body["state"].get("user:pref") == "compact"
    assert "user:secret_token" not in body["state"]
    assert body["user_state"] == {"pref": "compact"}
    assert "secret_token" not in body["user_state"]


def test_p0_5_remote_a2a_agent_rejects_local_file_path_agent_card(
    test_settings: Settings,
) -> None:
    session_adapter = AppScopedSessionAdapter(test_settings)
    runner_adapter = ADKRunnerAdapter(session_adapter=session_adapter, settings=test_settings)

    with pytest.raises(PermissionDeniedError, match="local file paths are not allowed"):
        runner_adapter._build_remote_a2a_agent(
            {
                "name": "evil_local_reader",
                "agent_card": "/etc/passwd",
            }
        )


@pytest.mark.asyncio
async def test_p0_6_grid_search_optimizer_reads_actual_adk_score_fields(
    monkeypatch: pytest.MonkeyPatch,
    test_settings: Settings,
) -> None:
    session_adapter = AppScopedSessionAdapter(test_settings)
    runner_adapter = ADKRunnerAdapter(session_adapter=session_adapter, settings=test_settings)

    agent = AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug="p0-grid-agent",
        name="Grid Agent",
        template_type="llm_assistant",
        model_provider="mock",
        model_name="mock-adk-model",
        system_instruction="Grid instruction",
        enabled_tools=[],
        skills=[],
        mcp_servers=[],
        plugins=[],
        config={"enable_agui_frontend_tools": False},
        version=1,
    )

    async def _fake_optimize(self: Any, *, initial_agent: LlmAgent, sampler: Any) -> OptimizerResult:
        del self, sampler
        return OptimizerResult(
            optimized_agents=[
                GridSearchAgentWithScores(
                    optimized_agent=initial_agent,
                    overall_score=0.95,
                    latency_sec=1.25,
                    token_usage={"input_tokens": 10.0, "output_tokens": 20.0, "total_tokens": 30.0},
                    metadata={"temperature": 0.2},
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
    monkeypatch.setitem(sys.modules, "google.adk.optimization.local_eval_sampler", fake_sampler_mod)

    out = await optimize_agent_with_adk(
        runner_adapter=runner_adapter,
        agent=agent,
        app_id=agent.app_id,
        user_id=uuid.uuid4(),
        optimizer_type="grid_search",
        eval_set_id="grid_set_1",
        cases=[{"eval_id": "c1", "user_query": "Hi", "expected_response": "Processed: Hi"}],
        param_grid={"generate_content_config.temperature": [0.2]},
    )
    assert out["optimizer_type"] == "grid_search"
    assert len(out["optimized_agents"]) == 1
    assert out["optimized_agents"][0]["mean_latency_sec"] == 1.25
    assert out["optimized_agents"][0]["mean_total_tokens"] == 30.0


@pytest.mark.asyncio
async def test_p1_2_1_cooperative_cancel_sets_abort_signal_before_cancel_scope(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """2.1: _trigger_cooperative_cancel sets abort_signal immediately and delays CancelScope fallback."""
    from anyio import CancelScope

    app, _client = app_client
    coordinator = app.state.coordinator
    run_id = uuid.uuid4()
    scope = CancelScope()
    abort_signal = asyncio.Event()
    coordinator._cancel_scopes[run_id] = scope
    try:
        coordinator._trigger_cooperative_cancel(
            run_id, scope, abort_signal, grace_seconds=0.05
        )
        assert abort_signal.is_set()
        assert not scope.cancel_called
        await asyncio.sleep(0.1)
        assert scope.cancel_called
    finally:
        coordinator._clear_cancel_grace_task(run_id)
        coordinator._cancel_scopes.pop(run_id, None)


@pytest.mark.asyncio
async def test_p1_2_2_extract_latest_invocation_id_ignores_rewound_and_synthetic_events(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """2.2: extract_latest_invocation_id scans active (non-rewound) events before INVOCATION_ID_STATE_KEY."""
    from ag_ui_adk.session_manager import INVOCATION_ID_STATE_KEY

    app, _client = app_client
    runner_adapter = app.state.runner_adapter
    app_id = uuid.uuid4()
    user_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    adk_app_name = f"app_{app_id.hex}_a_{agent_id.hex}"
    adk_user_id = f"app_{app_id.hex}_u_{user_id.hex}"
    adk_sess_id = f"sess-{uuid.uuid4().hex[:8]}"

    db_svc = runner_adapter._session_adapter.adk_db_service
    sess = await db_svc.create_session(
        app_name=adk_app_name,
        user_id=adk_user_id,
        session_id=adk_sess_id,
        state={INVOCATION_ID_STATE_KEY: "stale-state-inv"},
    )
    await db_svc.append_event(
        sess,
        ADKEvent(
            invocation_id="inv-keep-1",
            author="assistant",
            content=types.Content(role="model", parts=[types.Part.from_text(text="kept")]),
        ),
    )
    await db_svc.append_event(
        sess,
        ADKEvent(
            invocation_id="inv-rewound-2",
            author="assistant",
            content=types.Content(role="model", parts=[types.Part.from_text(text="rolled back")]),
        ),
    )
    await db_svc.append_event(
        sess,
        ADKEvent(
            invocation_id="rewind-marker-3",
            author="user",
            actions=EventActions(rewind_before_invocation_id="inv-rewound-2"),
        ),
    )
    await db_svc.append_event(
        sess,
        ADKEvent(
            invocation_id="a2ui_caps_xyz",
            author="system",
            content=None,
        ),
    )
    binding = AdkSessionBindingModel(
        app_id=app_id,
        user_id=user_id,
        conversation_id=uuid.uuid4(),
        agent_id=agent_id,
        adk_app_name=adk_app_name,
        adk_user_id=adk_user_id,
        adk_session_id=adk_sess_id,
    )
    extracted = await runner_adapter.extract_latest_invocation_id(binding)
    assert extracted == "inv-keep-1"


@pytest.mark.asyncio
async def test_p1_2_3_rewind_stub_and_active_run_conflict_guard(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """2.3: rewind works without BYOK agent tree and rejects active runs with HTTP 409."""
    from saas_agent.domain.models import RunModel, RunStatus

    app, client = app_client
    boot = await _bootstrap_app(client, "p1-rewind")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    # Intentionally pick a provider/model with no platform key or BYOK credential configured.
    agent_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "name": "Rewind NoKey Agent",
            "slug": f"rewind-nokey-{uuid.uuid4().hex[:6]}",
            "template_type": "llm_assistant",
            "model_provider": "mock",
            "model_name": "mock-adk-model",
            "system_instruction": "Hello.",
        },
    )
    assert agent_resp.status_code in (200, 201), agent_resp.text
    agent_id = agent_resp.json()["id"]

    conv_resp = await client.post(
        "/v1/conversations",
        headers=headers,
        json={"agent_id": agent_id, "title": "Rewind Test"},
    )
    assert conv_resp.status_code in (200, 201), conv_resp.text
    conv_id = conv_resp.json()["id"]

    state_resp = await client.get(f"/v1/conversations/{conv_id}/state", headers=headers)
    assert state_resp.status_code == 200

    # Inject two invocations directly into the ADK session
    async with app.state.db_manager.session(app_id=uuid.UUID(boot["app_id"])) as db_sess:
        binding = await ConversationRepository(db_sess).get_verified_session_binding(
            app_id=uuid.UUID(boot["app_id"]),
            adk_session_id=state_resp.json()["adk_session_id"],
            user_id=uuid.UUID(boot["default_user_id"]),
        )
    db_svc = app.state.session_adapter.adk_db_service
    adk_sess = await db_svc.get_session(
        app_name=binding.adk_app_name,
        user_id=binding.adk_user_id,
        session_id=binding.adk_session_id,
    )
    assert adk_sess is not None
    await db_svc.append_event(
        adk_sess,
        ADKEvent(
            invocation_id="inv-turn-1",
            author="user",
            content=types.Content(role="user", parts=[types.Part.from_text(text="turn1")]),
        ),
    )
    await db_svc.append_event(
        adk_sess,
        ADKEvent(
            invocation_id="inv-turn-2",
            author="assistant",
            content=types.Content(role="model", parts=[types.Part.from_text(text="turn2")]),
        ),
    )

    # Insert an active RUNNING run and confirm rewind returns 409 CONFLICT
    active_run_id = uuid.uuid4()
    async with app.state.db_manager.session(app_id=uuid.UUID(boot["app_id"])) as db_sess:
        db_sess.add(
            RunModel(
                id=active_run_id,
                app_id=uuid.UUID(boot["app_id"]),
                conversation_id=uuid.UUID(conv_id),
                agent_id=uuid.UUID(agent_id),
                user_id=uuid.UUID(boot["default_user_id"]),
                adk_session_id=binding.adk_session_id,
                status=RunStatus.RUNNING.value,
                input_payload={},
            )
        )
    conflict_resp = await client.post(
        f"/v1/conversations/{conv_id}/rewind",
        headers=headers,
        json={"rewind_before_invocation_id": "inv-turn-2"},
    )
    assert conflict_resp.status_code == 409

    # Mark run completed -> rewind succeeds using lightweight BaseAgent stub
    async with app.state.db_manager.session(app_id=uuid.UUID(boot["app_id"])) as db_sess:
        row = await db_sess.get(RunModel, active_run_id)
        assert row is not None
        row.status = RunStatus.COMPLETED.value

    ok_resp = await client.post(
        f"/v1/conversations/{conv_id}/rewind",
        headers=headers,
        json={"rewind_before_invocation_id": "inv-turn-2"},
    )
    assert ok_resp.status_code == 200, ok_resp.text
    texts = [str(m.get("content", "")) for m in ok_resp.json()["messages"]]
    assert any("turn1" in t for t in texts)
    assert not any("turn2" in t for t in texts)


def test_p1_2_4_service_tier_deferred_downgrades_sse_to_none(
    test_settings: Settings,
) -> None:
    """2.4: service_tier='deferred' automatically downgrades StreamingMode.SSE to StreamingMode.NONE."""
    from google.adk.agents.run_config import StreamingMode

    session_adapter = AppScopedSessionAdapter(test_settings)
    runner_adapter = ADKRunnerAdapter(session_adapter=session_adapter, settings=test_settings)
    agent = AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug="tier-agent",
        name="Tier Agent",
        template_type="llm_assistant",
        model_provider="mock",
        model_name="mock-adk-model",
        system_instruction="sys",
        enabled_tools=[],
        skills=[],
        mcp_servers=[],
        plugins=[],
        config={"run_config": {"service_tier": "deferred"}},
        version=1,
    )
    rc = runner_adapter._build_adk_run_config(agent, streaming_mode=StreamingMode.SSE)
    assert rc.service_tier == "deferred"
    assert rc.streaming_mode == StreamingMode.NONE


@pytest.mark.asyncio
async def test_p1_2_5_postgres_artifact_service_tombstone_ref_and_concurrent_save(
    app_client: tuple[Any, httpx.AsyncClient],
    tmp_path: Path,
) -> None:
    """2.5: PostgresArtifactService returns None on rewind tombstones, follows artifact:// refs, and handles concurrent saves."""
    from google.adk.artifacts import artifact_util
    from saas_agent.agent_runtime.artifact_service import (
        FilesystemArtifactBlobStore,
        PostgresArtifactService,
    )

    app, client = app_client
    boot = await _bootstrap_app(client, "p1-art")
    artifact_svc = app.state.artifact_service
    app_id = uuid.UUID(boot["app_id"])
    user_id = uuid.UUID(boot["default_user_id"])
    agent_id = uuid.uuid4()
    app_name = f"app_{app_id.hex}_a_{agent_id.hex}"
    adk_uid = f"app_{app_id.hex}_u_{user_id.hex}"
    sess_id = f"sess-{uuid.uuid4().hex[:8]}"

    # 1. Rewind tombstone returns None (both JSONB and FilesystemArtifactBlobStore paths)
    tombstone = artifact_util._new_rewind_tombstone()
    await artifact_svc.save_artifact(
        app_name=app_name,
        user_id=adk_uid,
        session_id=sess_id,
        filename="rewound.bin",
        artifact=tombstone,
    )
    assert (
        await artifact_svc.load_artifact(
            app_name=app_name,
            user_id=adk_uid,
            session_id=sess_id,
            filename="rewound.bin",
        )
        is None
    )

    blob_svc = PostgresArtifactService(
        app.state.db_manager,
        blob_store=FilesystemArtifactBlobStore(tmp_path),
    )
    await blob_svc.save_artifact(
        app_name=app_name,
        user_id=adk_uid,
        session_id=sess_id,
        filename="rewound_blob.bin",
        artifact=tombstone,
    )
    assert (
        await blob_svc.load_artifact(
            app_name=app_name,
            user_id=adk_uid,
            session_id=sess_id,
            filename="rewound_blob.bin",
        )
        is None
    )

    # 2. Artifact ref resolution recursively loads target
    target_ver = await artifact_svc.save_artifact(
        app_name=app_name,
        user_id=adk_uid,
        session_id=sess_id,
        filename="target.txt",
        artifact=types.Part.from_text(text="resolved payload"),
    )
    ref_uri = artifact_util.get_artifact_uri(
        app_name=app_name,
        user_id=adk_uid,
        session_id=sess_id,
        filename="target.txt",
        version=target_ver,
    )
    await artifact_svc.save_artifact(
        app_name=app_name,
        user_id=adk_uid,
        session_id=sess_id,
        filename="alias.txt",
        artifact=types.Part(file_data=types.FileData(file_uri=ref_uri, mime_type="text/plain")),
    )
    resolved = await artifact_svc.load_artifact(
        app_name=app_name,
        user_id=adk_uid,
        session_id=sess_id,
        filename="alias.txt",
    )
    assert resolved is not None and resolved.text == "resolved payload"

    # 3. Concurrent saves produce distinct sequential versions without IntegrityError
    versions = await asyncio.gather(
        *[
            artifact_svc.save_artifact(
                app_name=app_name,
                user_id=adk_uid,
                session_id=sess_id,
                filename="concurrent.txt",
                artifact=types.Part.from_text(text=f"v-{idx}"),
            )
            for idx in range(5)
        ]
    )
    assert sorted(versions) == [0, 1, 2, 3, 4]


def test_p1_2_6_a2a_session_service_normalizes_user_id_for_parse_adk_scope(
    test_settings: Settings,
) -> None:
    """2.6: AppBoundA2aSessionService emits app_<hex>_u_<32hex> compatible with _parse_adk_scope."""
    from saas_agent.agent_runtime.artifact_service import _parse_adk_scope
    from saas_agent.agent_runtime.session_adapter import AppBoundA2aSessionService

    session_adapter = AppScopedSessionAdapter(test_settings)
    app_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    app_name = f"app_{app_id.hex}_a_{agent_id.hex}"
    svc = AppBoundA2aSessionService(
        session_adapter.adk_db_service,
        app_id=app_id,
        expected_app_name=app_name,
    )
    norm = svc._normalize_scope(app_name, "A2A_USER_ext-client-42")
    assert norm.startswith(f"app_{app_id.hex}_u_")
    parsed_app, parsed_uid = _parse_adk_scope(app_name, norm)
    assert parsed_app == app_id
    assert isinstance(parsed_uid, uuid.UUID)
    # Already-valid canonical ID passes through unchanged
    assert svc._normalize_scope(app_name, norm) == norm


def test_p1_3_1_graph_workflow_schema_dedup_and_join_workflow_output_schema() -> None:
    """3.1: Matching JSON schemas return identical Pydantic class, and JoinNode/Workflow resolve output_schema."""
    from google.adk.agents import BaseAgent, Context
    from google.adk.events.event import Event
    from google.adk.workflow import JoinNode
    from pydantic import BaseModel

    from saas_agent.agent_runtime.graph_workflow import (
        build_declarative_graph_workflow,
        resolve_pydantic_model_schema,
    )

    schema_spec = {
        "type": "object",
        "properties": {"answer": {"type": "string"}, "score": {"type": "integer"}},
        "required": ["answer"],
    }
    cls_a = resolve_pydantic_model_schema(schema_spec, "NodeA_Output")
    cls_b = resolve_pydantic_model_schema(dict(schema_spec), "NodeB_Input")
    assert cls_a is cls_b

    class _DummyNode(BaseAgent):
        async def _run_async_impl(self, ctx: Context):
            yield Event(invocation_id=ctx.invocation_id, author=self.name)

    wf = build_declarative_graph_workflow(
        workflow_name="wf_schema_test",
        workflow_spec={
            "output_schema": schema_spec,
            "nodes": [
                {"name": "worker", "kind": "llm_agent"},
                {
                    "name": "agg",
                    "kind": "join",
                    "input_schema": schema_spec,
                    "output_schema": schema_spec,
                },
            ],
            "edges": [
                {"from": "START", "to": "worker"},
                {"from": "worker", "to": "agg"},
            ],
        },
        llm_node_builder=lambda s: _DummyNode(name=s["name"]),
        a2a_node_builder=lambda s: _DummyNode(name=s["name"]),
    )
    assert isinstance(wf.output_schema, type) and issubclass(wf.output_schema, BaseModel)
    join_nodes = [n for n in wf.graph.nodes if isinstance(n, JoinNode)]
    assert len(join_nodes) == 1
    assert isinstance(join_nodes[0].output_schema, type) and issubclass(
        join_nodes[0].output_schema, BaseModel
    )
    assert join_nodes[0].input_schema is join_nodes[0].output_schema


def test_p1_3_2_shallow_copy_agent_tree_rebuilds_mode_tools_without_duplication() -> None:
    """3.2: _shallow_copy_agent_tree strips _constructed_mode_tools and rebuilds fresh wrappers bound to copied sub-agents."""
    from google.adk.tools.function_tool import FunctionTool

    from saas_agent.agent_runtime.runner_adapter import _shallow_copy_agent_tree

    def user_fn(x: str) -> str:
        return x

    child = LlmAgent(
        name="child_helper",
        model="gemini-2.5-flash",
        instruction="help",
        mode="single_turn",
    )
    parent = LlmAgent(
        name="parent_mgr",
        model="gemini-2.5-flash",
        instruction="manage",
        mode="task",
        tools=[FunctionTool(func=user_fn)],
        sub_agents=[child],
    )
    copied = _shallow_copy_agent_tree(parent)
    assert copied is not parent
    assert copied.sub_agents[0] is not child
    assert copied.sub_agents[0].parent_agent is copied
    tool_names = [getattr(t, "name", None) for t in copied.tools]
    assert tool_names.count("user_fn") == 1
    assert tool_names.count("finish_task") == 1
    assert tool_names.count("child_helper") == 1
    # Rebuilt mode tool wraps copied child rather than original child
    child_tool = next(t for t in copied.tools if getattr(t, "name", None) == "child_helper")
    orig_child_tool = next(t for t in parent.tools if getattr(t, "name", None) == "child_helper")
    assert child_tool is not orig_child_tool


@pytest.mark.asyncio
async def test_p1_3_3_delegation_sets_node_timeout_and_clears_suppressed_interrupt_ids(
    test_settings: Settings,
) -> None:
    """3.3: Delegation passes effective_timeout onto BaseNode and scrubs suppressed NodeInterruptedError IDs."""
    from google.adk.workflow._errors import NodeInterruptedError

    from saas_agent.agent_runtime.delegation import DelegationCoordinator

    session_adapter = AppScopedSessionAdapter(test_settings)
    runner_adapter = ADKRunnerAdapter(session_adapter=session_adapter, settings=test_settings)
    root_agent = AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug="dlg-root",
        name="Dlg Root",
        template_type="llm_assistant",
        model_provider="mock",
        model_name="mock-adk-model",
        system_instruction="sys",
        enabled_tools=[],
        skills=[],
        mcp_servers=[],
        plugins=[],
        config={},
        version=1,
    )
    coord = DelegationCoordinator(
        app_id=root_agent.app_id,
        user_id=uuid.uuid4(),
        root_agent_model=root_agent,
        runner_adapter=runner_adapter,
    )
    seen: dict[str, Any] = {}
    sched_state = SimpleNamespace(interrupt_ids={"int-child-1", "int-parent-keep"})
    inv_ctx = SimpleNamespace(
        branch=None,
        _interrupt_ids={"int-child-1", "int-parent-keep"},
        _dynamic_node_scheduler=SimpleNamespace(_state=sched_state),
    )

    async def _fake_run_node(node: Any, **_kwargs: Any) -> Any:
        seen["timeout"] = getattr(node, "timeout", None)
        raise NodeInterruptedError(interrupt_ids={"int-child-1"})

    tool_ctx = SimpleNamespace(
        function_call_id="fc_123",
        _invocation_context=inv_ctx,
        _interrupt_ids={"int-child-1"},
        run_node=_fake_run_node,
    )

    from saas_agent.agent_runtime.delegation import bind_delegation_runtime

    child_node = LlmAgent(name="sub_child", model="gemini-2.5-flash", instruction="hi")
    with bind_delegation_runtime(coord):
        out = await coord._execute_delegated_node(
            mode="spawn_subagent",
            agent_name="sub_child",
            node=child_node,
            node_input="go",
            tool_context=tool_ctx,  # type: ignore[arg-type]
            parent_frame=SimpleNamespace(depth=0, branch=None),  # type: ignore[arg-type]
            child_frame=SimpleNamespace(depth=1, branch=None, memory_enabled=False),  # type: ignore[arg-type]
            seq=1,
            timeout_seconds=12.5,
            max_tokens=None,
            is_cached_blueprint=False,
        )
    assert out.status == "error"
    assert out.error_code == "SUBAGENT_INTERRUPTED"
    assert seen["timeout"] == 12.5
    assert "int-child-1" in coord.suppressed_interrupt_ids
    assert inv_ctx._interrupt_ids == {"int-parent-keep"}
    assert sched_state.interrupt_ids == {"int-parent-keep"}


def test_p1_3_4_graph_tool_unwrap_temp_state_reserved_user_and_root_single_turn(
    test_settings: Settings,
) -> None:
    """3.4: FunctionTool unwrap on graph tool node, max_parallel_workers validation, temp: state keys, reserved 'user', and root single_turn rejection."""
    from google.adk.agents import BaseAgent, Context
    from google.adk.events.event import Event
    from google.adk.tools.base_tool import BaseTool
    from google.adk.tools.function_tool import FunctionTool

    from saas_agent.agent_runtime.agent_spec import (
        sanitize_adk_agent_name,
        validate_agent_config_payload,
    )
    from saas_agent.agent_runtime.graph_workflow import (
        build_declarative_graph_workflow,
        build_loop_workflow,
        sanitize_node_name,
    )
    from saas_agent.domain.exceptions import DomainError

    assert sanitize_adk_agent_name("user") == "user_agent"
    assert sanitize_node_name("user") == "user_agent"

    with pytest.raises(DomainError, match="single_turn"):
        validate_agent_config_payload(
            slug="root_st",
            template_type="llm_assistant",
            config={"mode": "single_turn"},
        )

    session_adapter = AppScopedSessionAdapter(test_settings)
    runner_adapter = ADKRunnerAdapter(session_adapter=session_adapter, settings=test_settings)
    st_agent = AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug="root-st",
        name="Root ST",
        template_type="llm_assistant",
        model_provider="mock",
        model_name="mock-adk-model",
        system_instruction="sys",
        enabled_tools=[],
        skills=[],
        mcp_servers=[],
        plugins=[],
        config={"mode": "single_turn", "enable_agui_frontend_tools": False},
        version=1,
    )
    with pytest.raises(DomainError, match="single_turn"):
        runner_adapter.build_adk_agent_tree(st_agent)

    # ManagedAgent rejects google_maps_grounding now
    ma = AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug="ma-no-maps",
        name="MA",
        template_type="managed_agent",
        model_provider="gemini",
        model_name="gemini-2.5-flash",
        system_instruction="sys",
        enabled_tools=["google_maps_grounding"],
        skills=[],
        mcp_servers=[],
        plugins=[],
        config={"managed_agent_id": "antigravity-preview-09-2026"},
        version=1,
    )
    with pytest.raises(DomainError, match="google_maps_grounding"):
        runner_adapter.build_adk_agent_tree(ma)

    class _DummyNode(BaseAgent):
        async def _run_async_impl(self, ctx: Context):
            yield Event(invocation_id=ctx.invocation_id, author=self.name)

    def _step_fn(x: str = "ok") -> str:
        return x

    # FunctionTool unwrapped cleanly when require_confirmation is set
    wf = build_declarative_graph_workflow(
        workflow_name="wf_tool_unwrap",
        workflow_spec={
            "nodes": [
                {"name": "tool_a", "kind": "tool", "tool_name": "step_fn", "require_confirmation": True}
            ],
            "edges": [{"from": "START", "to": "tool_a"}],
        },
        llm_node_builder=lambda s: _DummyNode(name=s["name"]),
        a2a_node_builder=lambda s: _DummyNode(name=s["name"]),
        tool_resolver=lambda _s: FunctionTool(func=_step_fn),
    )
    assert any(getattr(n, "name", None) == "tool_a" for n in wf.graph.nodes)

    # Non-callable BaseTool with require_confirmation wraps as ADK _ToolNode
    class _OpaqueTool(BaseTool):
        def __init__(self) -> None:
            super().__init__(name="opaque", description="opaque")

    wf_opaque = build_declarative_graph_workflow(
        workflow_name="wf_tool_opaque",
        workflow_spec={
            "nodes": [
                {"name": "tool_b", "kind": "tool", "tool_name": "opaque", "require_confirmation": True}
            ],
            "edges": [{"from": "START", "to": "tool_b"}],
        },
        llm_node_builder=lambda s: _DummyNode(name=s["name"]),
        a2a_node_builder=lambda s: _DummyNode(name=s["name"]),
        tool_resolver=lambda _s: _OpaqueTool(),
    )
    tool_b_node = next(n for n in wf_opaque.graph.nodes if getattr(n, "name", None) == "tool_b")
    assert getattr(tool_b_node, "tool", None) is not None

    # Non-callable BaseTool with parameter_binding="state" still raises DomainError
    with pytest.raises(DomainError, match="requires a Python callable or FunctionTool"):
        build_declarative_graph_workflow(
            workflow_name="wf_tool_bad",
            workflow_spec={
                "nodes": [
                    {
                        "name": "tool_b",
                        "kind": "tool",
                        "tool_name": "opaque",
                        "parameter_binding": "state",
                        "require_confirmation": True,
                    }
                ],
                "edges": [{"from": "START", "to": "tool_b"}],
            },
            llm_node_builder=lambda s: _DummyNode(name=s["name"]),
            a2a_node_builder=lambda s: _DummyNode(name=s["name"]),
            tool_resolver=lambda _s: _OpaqueTool(),
        )

    # max_parallel_workers without parallel_worker=True raises DomainError
    with pytest.raises(DomainError, match="parallel_worker"):
        build_declarative_graph_workflow(
            workflow_name="wf_parallel_bad",
            workflow_spec={
                "nodes": [
                    {"name": "tool_c", "kind": "tool", "tool_name": "step_fn", "max_parallel_workers": 2}
                ],
                "edges": [{"from": "START", "to": "tool_c"}],
            },
            llm_node_builder=lambda s: _DummyNode(name=s["name"]),
            a2a_node_builder=lambda s: _DummyNode(name=s["name"]),
            tool_resolver=lambda _s: _step_fn,
        )

    # Loop workflow emits temp:-prefixed scratch state keys
    loop_wf = build_loop_workflow(workflow_name="wf_loop_temp", nodes=[_DummyNode(name="w1")])
    gate = next(n for n in loop_wf.graph.nodes if getattr(n, "name", None) == "wf_loop_temp_loop_gate")
    ctx_stub = SimpleNamespace(
        invocation_id="inv1",
        session=SimpleNamespace(events=[]),
        state={},
        user_content=None,
        branch=None,
    )
    evts = list(gate._func("hi", ctx_stub))
    assert evts
    state_delta = getattr(getattr(evts[0], "actions", None), "state_delta", None) or {}
    assert state_delta and all(k.startswith("temp:") for k in state_delta)


@pytest.mark.asyncio
async def test_p1_3_5_live_bidi_supplemental_events_and_open_live_run_tree_creds(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """3.5: _extract_adk_supplemental_agui_events emits live turn/status/error events and open_live_run returns tree_creds."""
    from saas_agent.agent_runtime.runner_adapter import _extract_adk_supplemental_agui_events

    live_ev = SimpleNamespace(
        partial=False,
        author="assistant",
        turn_complete=True,
        interaction_status="IDLE",
        error_code="LIVE_WARN",
        error_message="Transient jitter",
        content=None,
        actions=None,
    )
    customs = _extract_adk_supplemental_agui_events(live_ev, include_live_events=True)
    names = {c.name: c.value for c in customs}
    assert names["adk_live_turn_complete"]["turn_complete"] is True
    assert names["adk_live_interaction_status"]["interaction_status"] == "IDLE"
    assert names["adk_live_error"]["error_code"] == "LIVE_WARN"

    app, client = app_client
    boot = await _bootstrap_app(client, "p1-live")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    agent_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "name": "Live Creds Agent",
            "slug": f"live-creds-{uuid.uuid4().hex[:6]}",
            "template_type": "llm_assistant",
            "model_provider": "mock",
            "model_name": "mock-adk-model",
            "system_instruction": "Live hi",
        },
    )
    assert agent_resp.status_code in (200, 201)
    conv_resp = await client.post(
        "/v1/conversations",
        headers=headers,
        json={"agent_id": agent_resp.json()["id"], "title": "Live"},
    )
    assert conv_resp.status_code in (200, 201)

    res_6 = await app.state.coordinator.open_live_run(
        app_id=uuid.UUID(boot["app_id"]),
        user_id=uuid.UUID(boot["default_user_id"]),
        conversation_id=uuid.UUID(conv_resp.json()["id"]),
        live_id="live_test_1",
        include_tree_credentials=True,
    )
    assert len(res_6) == 6
    assert isinstance(res_6[5], dict)


@pytest.mark.asyncio
async def test_p1_4_1_resume_a2ui_snapshot_emitted_after_run_started(
    test_settings: Settings,
) -> None:
    """4.1: initial_events in _stream_runner_with_translator are yielded strictly AFTER RunStartedEvent."""
    from ag_ui.core import CustomEvent
    from google.adk.apps import App

    session_adapter = AppScopedSessionAdapter(test_settings)
    runner_adapter = ADKRunnerAdapter(session_adapter=session_adapter, settings=test_settings)
    try:
        app_id = uuid.uuid4()
        user_id = uuid.uuid4()
        agent_id = uuid.uuid4()
        binding = AdkSessionBindingModel(
            app_id=app_id,
            user_id=user_id,
            conversation_id=uuid.uuid4(),
            agent_id=agent_id,
            adk_app_name=f"app_{app_id.hex}_a_{agent_id.hex}",
            adk_user_id=f"app_{app_id.hex}_u_{user_id.hex}",
            adk_session_id=f"sess-{uuid.uuid4().hex[:8]}",
        )
        sess = await session_adapter.adk_db_service.create_session(
            app_name=binding.adk_app_name,
            user_id=binding.adk_user_id,
            session_id=binding.adk_session_id,
        )
        assert sess is not None
        adk_app = App(
            name=binding.adk_app_name,
            root_agent=LlmAgent(name="init_evt_agent", model="gemini-2.5-flash", instruction="hi"),
        )

        async def _empty_runner(_runner: Any):
            if False:
                yield None

        init_evt = CustomEvent(type=EventType.CUSTOM, name="resume_a2ui_marker", value={"ok": True})
        evts = []
        async for ev in runner_adapter._stream_runner_with_translator(
            adk_app=adk_app,
            guarded_session_service=session_adapter.build_guarded_proxy(binding),
            adk_events_coro=_empty_runner,
            business_thread_id=str(binding.conversation_id),
            run_id="run-init-order",
            session_binding=binding,
            initial_events=[init_evt],
        ):
            evts.append(ev)
        assert evts[0].type == EventType.RUN_STARTED
        assert evts[1].type == EventType.CUSTOM
        assert getattr(evts[1], "name", None) == "resume_a2ui_marker"
    finally:
        await session_adapter.close()


@pytest.mark.asyncio
async def test_p1_4_2_a2a_multimodal_parts_card_byok_and_cancel_finalization(
    app_client: tuple[Any, httpx.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4.2: A2A parses text/file/data parts, resolves BYOK on agent card, and finalizes canceled runs on CancelledError."""
    import base64
    from saas_agent.agent_runtime.a2a_server import (
        _extract_a2a_message_parts,
        build_agent_card,
        execute_a2a_message_send,
    )
    from saas_agent.domain.models import RunModel, RunStatus

    parts = _extract_a2a_message_parts(
        {
            "message": {
                "parts": [
                    {"kind": "text", "text": "Analyze attachment"},
                    {
                        "kind": "file",
                        "file": {
                            "mimeType": "text/plain",
                            "bytes": base64.b64encode(b"hello-file").decode("ascii"),
                        },
                    },
                    {"kind": "file", "file": {"mimeType": "application/pdf", "uri": "https://example.com/a.pdf"}},
                    {"kind": "data", "data": {"k": 123}},
                ]
            }
        }
    )
    assert len(parts) == 4
    assert parts[0].text == "Analyze attachment"
    assert parts[1].inline_data is not None and parts[1].inline_data.data == b"hello-file"
    # Default FileUriPolicy denies caller-supplied file URIs and replaces with a placeholder.
    assert parts[2].file_data is None
    assert parts[2].text is not None and "not loaded" in parts[2].text
    assert parts[3].text == '{"k": 123}'

    allowed_parts = _extract_a2a_message_parts(
        {
            "message": {
                "parts": [
                    {"kind": "file", "file": {"mimeType": "application/pdf", "uri": "https://example.com/a.pdf"}},
                ]
            }
        },
        file_uri_policy={"allowed_prefixes": ["https://example.com/"]},
    )
    assert len(allowed_parts) == 1
    assert (
        allowed_parts[0].file_data is not None
        and allowed_parts[0].file_data.file_uri == "https://example.com/a.pdf"
    )

    app, client = app_client
    boot = await _bootstrap_app(client, "p1-a2a")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    agent_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "name": "A2A Card BYOK",
            "slug": f"a2a-byok-{uuid.uuid4().hex[:6]}",
            "template_type": "llm_assistant",
            "model_provider": "mock",
            "model_name": "mock-adk-model",
            "system_instruction": "hi",
        },
    )
    assert agent_resp.status_code in (200, 201)
    agent_id = uuid.UUID(agent_resp.json()["id"])

    card_resp = await client.get(f"/v1/agents/{agent_id}/agent-card", headers=headers)
    assert card_resp.status_code == 200

    # Verify build_agent_card forwards provider_credentials
    seen_creds: dict[str, Any] = {}
    orig_build = app.state.runner_adapter.build_adk_agent_tree

    def _spy_build(*args: Any, **kwargs: Any) -> Any:
        seen_creds["provider_credentials"] = kwargs.get("provider_credentials")
        return orig_build(*args, **kwargs)

    monkeypatch.setattr(app.state.runner_adapter, "build_adk_agent_tree", _spy_build)
    from saas_agent.domain.repositories import AgentRepository

    agent_model = await AgentRepository.resolve_effective_agent(
        app.state.db_manager, app_id=uuid.UUID(boot["app_id"]), agent_id=agent_id
    )
    await build_agent_card(
        agent=agent_model,
        runner_adapter=app.state.runner_adapter,
        rpc_url="https://example.com/a2a",
        provider_credentials={("openai", "gpt-4o"): ("sk-test", None)},
    )
    assert seen_creds["provider_credentials"] == {("openai", "gpt-4o"): ("sk-test", None)}

    # Verify CancelledError in execute_a2a_message_send marks the Run cancelled
    monkeypatch.undo()
    run_id = uuid.uuid4()

    class _CancellingRunner:
        async def run_async(self, **_kwargs: Any):
            if False:
                yield None
            raise asyncio.CancelledError()

        async def close(self) -> None:
            return None

    monkeypatch.setattr(
        app.state.runner_adapter, "create_runner", lambda **_kw: _CancellingRunner()
    )
    with pytest.raises(asyncio.CancelledError):
        await execute_a2a_message_send(
            rpc_id="rpc-cancel",
            params={"id": str(run_id), "message": {"parts": [{"kind": "text", "text": "hi"}]}},
            agent=agent_model,
            app_id=uuid.UUID(boot["app_id"]),
            user_id=uuid.UUID(boot["default_user_id"]),
            db_manager=app.state.db_manager,
            session_adapter=app.state.session_adapter,
            runner_adapter=app.state.runner_adapter,
            coordinator=app.state.coordinator,
        )
    async with app.state.db_manager.session(app_id=uuid.UUID(boot["app_id"])) as db_sess:
        run_row = await db_sess.get(RunModel, run_id)
        assert run_row is not None
        assert run_row.status == RunStatus.CANCELLED.value


def test_p1_4_3_cross_provider_fallback_models_isolate_byok_credentials(
    test_settings: Settings,
) -> None:
    """4.3: Cross-provider fallback_models never inherit primary BYOK api_key/api_base and resolve per-provider creds."""
    from saas_agent.agent_runtime.agent_spec import collect_agent_provider_targets
    from saas_agent.agent_runtime.model_router import resolve_adk_model

    model = resolve_adk_model(
        model_provider="openai",
        model_name="gpt-4o",
        api_key="sk-openai-primary",
        api_base="https://openai-proxy.example/v1",
        fallback_models=[
            {"model_provider": "anthropic", "model_name": "claude-3-7-sonnet-latest"},
            {"model_provider": "openai", "model_name": "gpt-4o-mini"},
        ],
        provider_credentials={
            ("anthropic", "claude-3-7-sonnet-latest"): ("sk-ant-byok", None),
        },
        settings=test_settings,
    )
    chain = getattr(model, "models", None) or [model]
    assert len(chain) == 3
    ant_llm = chain[1]
    oai_fb_llm = chain[2]
    assert getattr(ant_llm, "_additional_args", {}).get("api_key", getattr(ant_llm, "api_key", None)) != "sk-openai-primary"
    assert getattr(ant_llm, "_additional_args", {}).get("api_base", getattr(ant_llm, "api_base", None)) is None
    assert getattr(ant_llm, "api_key", None) == "sk-ant-byok" or getattr(ant_llm, "_additional_args", {}).get("api_key") == "sk-ant-byok"
    assert getattr(oai_fb_llm, "api_key", None) == "sk-openai-primary" or getattr(oai_fb_llm, "_additional_args", {}).get("api_key") == "sk-openai-primary"

    agent = AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug="fb-targets",
        name="FB Targets",
        template_type="llm_assistant",
        model_provider="openai",
        model_name="gpt-4o",
        system_instruction="sys",
        enabled_tools=[],
        skills=[],
        mcp_servers=[],
        plugins=[],
        config={
            "fallback_models": [
                {"model_provider": "anthropic", "model_name": "claude-3-7-sonnet-latest"}
            ]
        },
        version=1,
    )
    targets = collect_agent_provider_targets(agent)
    assert ("anthropic", "claude-3-7-sonnet-latest") in targets


@pytest.mark.asyncio
async def test_p1_4_4_azure_responses_native_tools_and_mcp_system_headers() -> None:
    """4.4: is_openai_responses_provider recognizes azure_openai_responses and MCP header provider reads system:* keys."""
    from saas_agent.agent_runtime.mcp_skills import _build_mcp_header_provider
    from saas_agent.agent_runtime.provider_tools import is_openai_responses_provider

    assert is_openai_responses_provider("azure_openai_responses") is True
    assert is_openai_responses_provider("azure-openai-responses") is True

    provider_fn = _build_mcp_header_provider({"forward_app_headers": True})
    assert provider_fn is not None
    headers = await provider_fn(
        SimpleNamespace(
            state={
                "system:app_id": "app-sys-1",
                "system:user_id": "user-sys-2",
                "system:external_sub": "ext-sub-3",
            }
        )
    )
    assert headers == {
        "X-App-Id": "app-sys-1",
        "X-User-Id": "user-sys-2",
        "X-External-Sub": "ext-sub-3",
    }


@pytest.mark.asyncio
async def test_p1_4_5_resolve_plugins_ordering_and_quota_cause_unwrapping(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """4.5: resolve_plugins puts extra_plugins ahead of configured/default plugins; RuntimeError.__cause__ unwraps QuotaExceededError."""
    from google.adk.plugins import BasePlugin

    from saas_agent.agent_runtime.delegation import DelegationCoordinator
    from saas_agent.agent_runtime.plugins import ToolCallIntegrityPlugin, resolve_plugins
    from saas_agent.domain.exceptions import QuotaExceededError

    class _DummyRuntimePlugin(BasePlugin):
        def __init__(self) -> None:
            super().__init__(name="runtime_meter")

    resolved = resolve_plugins(
        ["context_filter"],
        default_plugins=["tool_call_integrity", "reflect_retry_tool"],
        extra_plugins=[_DummyRuntimePlugin()],
    )
    names = [p.name for p in resolved]
    assert isinstance(resolved[0], ToolCallIntegrityPlugin)
    other_idx = [i for i, p in enumerate(resolved) if i > 0 and p.name != "runtime_meter"]
    assert other_idx and names.index("runtime_meter") < min(other_idx)

    # Verify delegation unwraps RuntimeError(__cause__=QuotaExceededError)
    app, _client = app_client
    root_agent = AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug="quota-unwrap",
        name="Quota Unwrap",
        template_type="llm_assistant",
        model_provider="mock",
        model_name="mock-adk-model",
        system_instruction="sys",
        enabled_tools=[],
        skills=[],
        mcp_servers=[],
        plugins=[],
        config={},
        version=1,
    )
    coord = DelegationCoordinator(
        app_id=root_agent.app_id,
        user_id=uuid.uuid4(),
        root_agent_model=root_agent,
        runner_adapter=app.state.runner_adapter,
    )

    async def _fail_wrapped(_node: Any, **_kw: Any) -> Any:
        try:
            raise QuotaExceededError("Monthly token quota exceeded")
        except QuotaExceededError as q:
            raise RuntimeError("ADK plugin wrapper failed") from q

    outcome = await coord._execute_delegated_node(
        mode="spawn_subagent",
        agent_name="q_child",
        node=LlmAgent(name="q_child", model="gemini-2.5-flash", instruction="hi"),
        node_input="go",
        tool_context=SimpleNamespace(
            function_call_id="fc_q",
            _invocation_context=SimpleNamespace(branch=None),
            run_node=_fail_wrapped,
        ),  # type: ignore[arg-type]
        parent_frame=SimpleNamespace(depth=0, branch=None),  # type: ignore[arg-type]
        child_frame=SimpleNamespace(depth=1, branch=None, memory_enabled=False),  # type: ignore[arg-type]
        seq=1,
        timeout_seconds=10.0,
        max_tokens=None,
        is_cached_blueprint=False,
    )
    assert outcome.status == "error"
    assert outcome.error_code == "QUOTA_EXCEEDED"


def test_p1_4_6_telemetry_config_tristate_leaves_experimental_opt_in_unset_by_default(
    test_settings: Settings,
) -> None:
    """4.6: TelemetryConfig.adk_experimental_telemetry_opt_in is None unless explicitly enabled, allowing experimental_features_opt_in."""
    session_adapter = AppScopedSessionAdapter(test_settings)
    runner_adapter = ADKRunnerAdapter(session_adapter=session_adapter, settings=test_settings)
    agent = AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug="otel-tristate",
        name="OTel Tristate",
        template_type="llm_assistant",
        model_provider="mock",
        model_name="mock-adk-model",
        system_instruction="sys",
        enabled_tools=[],
        skills=[],
        mcp_servers=[],
        plugins=[],
        config={"run_config": {"otel_experimental_features": ["skills", "compaction"]}},
        version=1,
    )
    rc = runner_adapter._build_adk_run_config(agent)
    assert rc.telemetry is not None
    assert rc.telemetry.adk_experimental_telemetry_opt_in is None
    assert rc.telemetry.experimental_features_opt_in == frozenset({"skills", "compaction"})
    assert rc.telemetry._experimental_feature_enabled("skills") is True


@pytest.mark.asyncio
async def test_p1_4_7_eval_criterion_threshold_backfill_optimizer_criteria_and_efficiency_metrics(
    monkeypatch: pytest.MonkeyPatch,
    test_settings: Settings,
) -> None:
    """4.7: _resolve_eval_metrics backfills criterion threshold, optimize_agent_with_adk preserves criteria & drops informational metrics."""
    from saas_agent.agent_runtime.eval_optimizer import _resolve_eval_metrics

    resolved = _resolve_eval_metrics(
        [
            {
                "metric_name": "final_response_match_v2",
                "threshold": 0.75,
                "criterion": {"judge_model_options": {"judge_model": "gemini-2.5-flash"}},
            },
            {"metric_name": "token_usage_v1"},
        ]
    )
    assert resolved[0].criterion is not None
    # Dict criterion received backfilled threshold=0.75 before ADK validated it
    assert getattr(resolved[0].criterion, "threshold", None) == 0.75

    captured_eval_cfg: dict[str, Any] = {}
    fake_sampler_mod = ModuleType("google.adk.optimization.local_eval_sampler")

    class _SpySamplerConfig:
        def __init__(self, **kwargs: Any) -> None:
            captured_eval_cfg["eval_config"] = kwargs.get("eval_config")

    class _SpySampler:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    fake_sampler_mod.LocalEvalSamplerConfig = _SpySamplerConfig  # type: ignore[attr-defined]
    fake_sampler_mod.LocalEvalSampler = _SpySampler  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "google.adk.optimization.local_eval_sampler", fake_sampler_mod)

    async def _fake_opt(self: Any, *, initial_agent: LlmAgent, sampler: Any) -> OptimizerResult:
        del self, sampler
        return OptimizerResult(
            optimized_agents=[
                GridSearchAgentWithScores(
                    optimized_agent=initial_agent,
                    overall_score=0.9,
                    metadata={},
                )
            ]
        )

    monkeypatch.setattr(GridSearchAgentOptimizer, "optimize", _fake_opt)
    session_adapter = AppScopedSessionAdapter(test_settings)
    runner_adapter = ADKRunnerAdapter(session_adapter=session_adapter, settings=test_settings)
    agent = AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug="p1-eval-opt",
        name="Eval Opt",
        template_type="llm_assistant",
        model_provider="mock",
        model_name="mock-adk-model",
        system_instruction="sys",
        enabled_tools=[],
        skills=[],
        mcp_servers=[],
        plugins=[],
        config={"enable_agui_frontend_tools": False},
        version=1,
    )
    await optimize_agent_with_adk(
        runner_adapter=runner_adapter,
        agent=agent,
        app_id=agent.app_id,
        user_id=uuid.uuid4(),
        optimizer_type="grid_search",
        eval_set_id="opt_criteria_set",
        cases=[{"eval_id": "c1", "user_query": "Hi", "expected_response": "Processed: Hi"}],
        metrics=[
            {"metric_name": "tool_trajectory_avg_score", "threshold": 0.9, "criterion": {"threshold": 0.9}},
            {"metric_name": "token_usage_v1"},
        ],
        param_grid={"generate_content_config.temperature": [0.1]},
    )
    criteria = captured_eval_cfg["eval_config"].criteria
    assert "token_usage_v1" not in criteria
    assert "tool_trajectory_avg_score" in criteria
