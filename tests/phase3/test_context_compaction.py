"""End-to-end & unit regression tests for ADK Context Compaction (P0/P1/P2 fixes)."""

from __future__ import annotations

import logging
from typing import Any
import uuid

import httpx
import pytest
from sqlalchemy import select

from saas_agent.agent_runtime.agent_spec import (
    EventsCompactionSpec,
    collect_agent_provider_targets,
    validate_agent_config_payload,
)
from saas_agent.agent_runtime.plugins import SaasLlmEventSummarizer
from saas_agent.agent_runtime.runner_adapter import ADKRunnerAdapter
from saas_agent.agent_runtime.session_adapter import AppScopedSessionAdapter
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError, PermissionDeniedError
from saas_agent.domain.models import AgentModel, RunModel, UsageRecordModel
from tests.conftest import TEST_PLATFORM_ADMIN_KEY, parse_sse_frames


async def _bootstrap_app(client: httpx.AsyncClient, slug_prefix: str) -> dict[str, str]:
    reg = await client.post(
        "/v1/apps",
        headers={"X-Platform-Admin-Key": TEST_PLATFORM_ADMIN_KEY},
        json={
            "name": f"{slug_prefix}-app",
            "slug": f"{slug_prefix}-{uuid.uuid4().hex[:6]}",
        },
    )
    assert reg.status_code == 201, reg.text
    body = reg.json()
    return {
        "app_id": body["app_id"],
        "access_token": body["access_token"],
        "api_key": body["api_key"],
    }


def _make_agent(
    *,
    model_provider: str = "mock",
    model_name: str = "mock-adk-model",
    config: dict[str, Any] | None = None,
    plugins: list[Any] | None = None,
) -> AgentModel:
    return AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug=f"compact-agent-{uuid.uuid4().hex[:6]}",
        name="Compaction Test Agent",
        template_type="llm_assistant",
        model_provider=model_provider,
        model_name=model_name,
        system_instruction="Remember facts accurately.",
        enabled_tools=[],
        skills=[],
        mcp_servers=[],
        plugins=plugins or [],
        config=config if config is not None else {"enable_agui_frontend_tools": False},
        version=1,
    )


def test_events_compaction_validation_rejects_invalid_and_accepts_valid_specs() -> None:
    """Validate EventsCompactionSpec, validate_agent_config_payload, and Settings validation."""
    # Valid specs
    validate_agent_config_payload(
        config={"events_compaction": {"token_threshold": 4000, "event_retention_size": 5}},
        model_provider="mock",
        model_name="mock-adk-model",
    )
    validate_agent_config_payload(
        config={
            "events_compaction": {
                "compaction_interval": 3,
                "overlap_size": 1,
                "summarizer_model_provider": "mock",
                "summarizer_model_name": "mock-fast-summarizer",
                "summarizer_model_config": {"temperature": 0.1},
                "summarizer_fallback_models": ["mock-backup"],
                "prompt_template": "Summarize concisely:\n{conversation_history}",
            }
        },
        model_provider="mock",
        model_name="mock-adk-model",
    )
    validate_agent_config_payload(config={"events_compaction": {"enabled": False}})
    validate_agent_config_payload(config={"events_compaction": {}})

    # Invalid specs
    invalid_configs: list[dict[str, Any]] = [
        {"events_compaction": True},
        {"event_compaction": {"compaction_interval": 3}},
        {"events_compaction": {"enabled": True}},
        {"events_compaction": {"compaction_interval": 0, "overlap_size": 1}},
        {"events_compaction": {"token_threshold": -10, "event_retention_size": 2}},
        {"events_compaction": {"overlap_size": 1}},
        {"events_compaction": {"event_retention_size": 4}},
        {"events_compaction": {"compaction_interval": 3, "unknown_key": 123}},
        {
            "events_compaction": {
                "compaction_interval": 3,
                "prompt_template": "Missing placeholder entirely",
            }
        },
        {
            "events_compaction": {
                "compaction_interval": 3,
                "prompt_template": "Unescaped {bad_var} in {conversation_history}",
            }
        },
        {
            "events_compaction": {
                "compaction_interval": 3,
                "summarizer_model_provider": "anthropic",
            }
        },
    ]
    for bad_cfg in invalid_configs:
        with pytest.raises(DomainError):
            validate_agent_config_payload(
                config=bad_cfg,
                model_provider="mock",
                model_name="mock-adk-model",
            )

    # Settings.default_events_compaction eager validation & empty-string normalization
    assert Settings.normalize_optional_json_dict("   ") is None
    with pytest.raises(ValueError):
        Settings(default_events_compaction={"overlap_size": 1})

    spec = EventsCompactionSpec.model_validate(
        {"token_threshold": 2000, "event_retention_size": 3}
    )
    assert spec.token_threshold == 2000


def test_compaction_byok_targets_include_same_provider_fallbacks_and_server_defaults() -> None:
    """collect_agent_provider_targets captures same-provider summarizer models, fallbacks, and defaults."""
    agent_same_provider = _make_agent(
        model_provider="openai",
        model_name="gpt-4o",
        config={
            "events_compaction": {
                "token_threshold": 4000,
                "summarizer_model_name": "gpt-4o-mini",
                "summarizer_fallback_models": [
                    "gpt-4.1-mini",
                    {"model_provider": "anthropic", "model_name": "claude-haiku-3-5"},
                ],
            }
        },
    )
    targets = collect_agent_provider_targets(agent_same_provider)
    assert ("openai", "gpt-4o") in targets
    assert ("openai", "gpt-4o-mini") in targets
    assert ("openai", "gpt-4.1-mini") in targets
    assert ("anthropic", "claude-haiku-3-5") in targets

    # Server-level default_events_compaction when agent config omits events_compaction
    agent_plain = _make_agent(model_provider="openai", model_name="gpt-4o")
    default_targets = collect_agent_provider_targets(
        agent_plain,
        default_events_compaction={
            "compaction_interval": 5,
            "summarizer_model_provider": "gemini",
            "summarizer_model_name": "gemini-2.5-flash",
        },
    )
    assert ("openai", "gpt-4o") in default_targets
    assert ("gemini", "gemini-2.5-flash") in default_targets


def test_compaction_guards_default_recent_events_and_warns_explicit_conflicts(
    test_settings: Settings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Platform default_get_session_recent_events must not truncate compaction-enabled agents."""
    settings_with_recent = test_settings.model_copy(
        update={"default_get_session_recent_events": 6}
    )
    adapter = ADKRunnerAdapter(
        AppScopedSessionAdapter(settings_with_recent),
        settings=settings_with_recent,
    )

    # 1. Agent with active compaction skips platform-default recent-events truncation
    comp_agent = _make_agent(
        config={
            "enable_agui_frontend_tools": False,
            "events_compaction": {
                "token_threshold": 4000,
                "event_retention_size": 3,
                "summarizer_model_config": {"temperature": 0.2},
                "summarizer_fallback_models": ["mock-backup-summarizer"],
            },
        },
        plugins=[{"type": "context_filter", "num_invocations_to_keep": 4}],
    )
    with caplog.at_level(logging.INFO):
        rc = adapter._build_adk_run_config(comp_agent)
    assert rc.get_session_config is None
    assert "Skipping default_get_session_recent_events=6" in caplog.text

    # 2. Explicit agent-level num_recent_events is honored with a warning
    explicit_agent = _make_agent(
        config={
            "enable_agui_frontend_tools": False,
            "events_compaction": {"compaction_interval": 3},
            "run_config": {"num_recent_events": 10},
        }
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        rc_explicit = adapter._build_adk_run_config(explicit_agent)
        adk_app = adapter.build_resumable_adk_app(
            app_name="test_compact_warn",
            agent_model=comp_agent,
        )
    assert rc_explicit.get_session_config is not None
    assert rc_explicit.get_session_config.num_recent_events == 10
    assert "truncated session reads may drop prior compaction summary events" in caplog.text
    assert "ContextFilterPlugin may slice off earlier compaction summaries" in caplog.text
    assert isinstance(adk_app.events_compaction_config.summarizer, SaasLlmEventSummarizer)


@pytest.mark.asyncio
async def test_compaction_api_validation_and_byok_allowed_models_enforcement(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """API rejects invalid compaction payloads with 422 and BYOK allowed_models blocks disallowed summarizer models."""
    app, client = app_client
    boot = await _bootstrap_app(client, "compact-val")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    # 1. Invalid events_compaction rejected with 422 on POST /v1/agents
    bad_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": "bad-compact-agent",
            "name": "Bad Compact Agent",
            "model_provider": "mock",
            "model_name": "mock-adk-model",
            "config": {
                "events_compaction": {
                    "compaction_interval": 3,
                    "prompt_template": "No history placeholder",
                }
            },
        },
    )
    assert bad_resp.status_code == 422, bad_resp.text

    # 2. Register BYOK credential restricting openai allowed_models to ["gpt-4o"]
    cred_resp = await client.post(
        "/v1/credentials",
        headers=headers,
        json={
            "provider": "openai",
            "api_key": "sk-test-allowed-models-12345",
            "allowed_models": ["gpt-4o"],
        },
    )
    assert cred_resp.status_code in (200, 201), cred_resp.text

    # 3. Create agent using allowed main model ("gpt-4o") + disallowed same-provider summarizer ("gpt-4o-mini")
    ag_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": "byok-compact-agent",
            "name": "BYOK Compact Agent",
            "model_provider": "openai",
            "model_name": "gpt-4o",
            "config": {
                "events_compaction": {
                    "token_threshold": 4000,
                    "summarizer_model_name": "gpt-4o-mini",
                }
            },
        },
    )
    assert ag_resp.status_code == 201, ag_resp.text
    agent_id = uuid.UUID(ag_resp.json()["id"])
    app_id = uuid.UUID(boot["app_id"])

    db_manager = app.state.db_manager
    coordinator = app.state.coordinator
    from saas_agent.domain.repositories import AgentRepository

    async with db_manager.session(app_id=app_id) as db_sess:
        agent_model = await AgentRepository.resolve_effective_agent(
            db_manager, app_id=app_id, agent_id=agent_id, db_session=db_sess
        )
        with pytest.raises(PermissionDeniedError, match="gpt-4o-mini"):
            await coordinator.resolve_tree_byok_credentials(
                db_sess, app_id=app_id, agent_model=agent_model
            )


@pytest.mark.asyncio
async def test_sliding_window_compaction_e2e_metering_billing_progress_and_state(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Sliding-window compaction runs end-to-end, meters distinct summarizer tokens, emits progress, and updates state."""
    app, client = app_client
    boot = await _bootstrap_app(client, "compact-sw")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    app_id = uuid.UUID(boot["app_id"])

    agent_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": "sliding-compact-e2e",
            "name": "Sliding Compaction Agent",
            "model_provider": "mock",
            "model_name": "mock-primary-chat",
            "system_instruction": "Remember user facts.",
            "config": {
                "enable_agui_frontend_tools": False,
                "events_compaction": {
                    "compaction_interval": 2,
                    "overlap_size": 1,
                    "summarizer_model_provider": "mock",
                    "summarizer_model_name": "mock-fast-summarizer",
                },
            },
        },
    )
    assert agent_resp.status_code == 201, agent_resp.text
    agent_id = agent_resp.json()["id"]

    conv_resp = await client.post(
        "/v1/conversations",
        headers=headers,
        json={"agent_id": agent_id, "title": "Sliding Compaction E2E"},
    )
    assert conv_resp.status_code == 201, conv_resp.text
    conv_id = conv_resp.json()["id"]

    # Turn 1: below compaction_interval=2 (no compaction yet)
    t1 = await client.post(
        f"/v1/conversations/{conv_id}/runs?stream=true",
        headers=headers,
        json={"message": "Fact 1: favorite color is cobalt blue."},
    )
    assert t1.status_code == 200
    t1_frames = parse_sse_frames(t1.text)
    t1_fin = [f["data"] for f in t1_frames if f["data"].get("type") == "RUN_FINISHED"][-1]
    assert len(t1_fin.get("usage") or []) == 1

    # Turn 2: reaches compaction_interval=2 -> post-invocation compaction executes!
    t2 = await client.post(
        f"/v1/conversations/{conv_id}/runs?stream=true",
        headers=headers,
        json={"message": "Fact 2: team codename is Aurora-9."},
    )
    assert t2.status_code == 200
    t2_frames = parse_sse_frames(t2.text)

    # 1) Verify AG-UI ACTIVITY_SNAPSHOT(PROGRESS) emitted context_compacting phase
    progress_phases = [
        (f["data"]["content"].get("phase"), f["data"]["content"].get("status"))
        for f in t2_frames
        if f["data"].get("type") == "ACTIVITY_SNAPSHOT"
        and f["data"].get("activityType") == "PROGRESS"
    ]
    assert ("context_compacting", "in_progress") in progress_phases
    assert ("context_compacting", "completed") in progress_phases

    # 2) Verify RUN_FINISHED.usage contains separate entries for main & distinct summarizer model
    t2_fin = [f["data"] for f in t2_frames if f["data"].get("type") == "RUN_FINISHED"][-1]
    usage_entries = t2_fin.get("usage") or []
    assert len(usage_entries) == 2
    by_model = {u["model"]: u for u in usage_entries}
    assert "mock-primary-chat" in by_model
    assert "mock-fast-summarizer" in by_model
    assert by_model["mock-fast-summarizer"]["totalTokens"] > 0

    # 3) Verify PostgreSQL RunModel & per-model UsageRecordModel reflect compaction usage
    db_manager = app.state.db_manager
    run2_id = uuid.UUID(t2_fin["runId"])
    async with db_manager.session(app_id=app_id) as db_sess:
        run_row = await db_sess.get(RunModel, run2_id)
        assert run_row is not None
        expected_prompt = sum(u["inputTokens"] for u in usage_entries)
        expected_comp = sum(u["outputTokens"] for u in usage_entries)
        assert run_row.prompt_tokens == expected_prompt
        assert run_row.completion_tokens == expected_comp

        rec_rows = (
            await db_sess.scalars(
                select(UsageRecordModel).where(UsageRecordModel.run_id == run2_id)
            )
        ).all()
        assert {r.model_name for r in rec_rows} == {"mock-primary-chat", "mock-fast-summarizer"}

    # 4) Verify GET /messages hides internal compaction event while GET /state surfaces metadata
    msgs_resp = await client.get(f"/v1/conversations/{conv_id}/messages", headers=headers)
    assert msgs_resp.status_code == 200
    msgs = msgs_resp.json()
    assert len(msgs) == 4  # 2 user + 2 assistant messages, no leaked summary event
    assert all("Compacted summary" not in str(m.get("content", "")) for m in msgs)

    state_resp = await client.get(f"/v1/conversations/{conv_id}/state", headers=headers)
    assert state_resp.status_code == 200
    state_body = state_resp.json()
    assert state_body["compaction_count"] == 1
    assert len(state_body["compactions"]) == 1
    assert state_body["compactions"][0]["start_timestamp"] is not None
    assert state_body["compactions"][0]["end_timestamp"] is not None


@pytest.mark.asyncio
async def test_token_threshold_compaction_e2e_with_tool_call_and_metering(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Token-threshold pre-call compaction compacts history cleanly across tool calls and meters tokens."""
    app, client = app_client
    boot = await _bootstrap_app(client, "compact-tok")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    agent_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": "token-compact-e2e",
            "name": "Token Threshold Agent",
            "model_provider": "mock",
            "model_name": "mock-adk-model",
            "enabled_tools": ["calculate_math"],
            "config": {
                "enable_agui_frontend_tools": False,
                "events_compaction": {
                    "token_threshold": 15,
                    "event_retention_size": 2,
                },
            },
        },
    )
    assert agent_resp.status_code == 201, agent_resp.text
    agent_id = agent_resp.json()["id"]

    conv_resp = await client.post(
        "/v1/conversations",
        headers=headers,
        json={"agent_id": agent_id, "title": "Token Compaction E2E"},
    )
    assert conv_resp.status_code == 201
    conv_id = conv_resp.json()["id"]

    # Turn 1: initial turn builds >15 prompt tokens
    t1 = await client.post(
        f"/v1/conversations/{conv_id}/runs?stream=true",
        headers=headers,
        json={"message": "Please remember project budget is 125000 USD for Q4 rollout."},
    )
    assert t1.status_code == 200

    # Turn 2: triggers tool call + pre-call/post-call token compaction cleanly
    t2 = await client.post(
        f"/v1/conversations/{conv_id}/runs?stream=true",
        headers=headers,
        json={"message": "[CALL_MATH: 6 * 7] Also compute six times seven."},
    )
    assert t2.status_code == 200
    t2_frames = parse_sse_frames(t2.text)
    text_out = "".join(
        f["data"].get("delta", "")
        for f in t2_frames
        if f["data"].get("type") == "TEXT_MESSAGE_CONTENT"
    )
    assert "42" in text_out

    # Turn 3: continues smoothly after compaction without orphaned tool call/response errors
    t3 = await client.post(
        f"/v1/conversations/{conv_id}/runs?stream=true",
        headers=headers,
        json={"message": "Confirm everything is healthy after token compaction."},
    )
    assert t3.status_code == 200
    t3_frames = parse_sse_frames(t3.text)
    assert any(f["data"].get("type") == "RUN_FINISHED" for f in t3_frames)

    state_resp = await client.get(f"/v1/conversations/{conv_id}/state", headers=headers)
    assert state_resp.status_code == 200
    assert state_resp.json()["compaction_count"] >= 1
