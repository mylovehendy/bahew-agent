"""Phase 2 Tests for:
- Tenant BYOK encrypted credentials (`POST/GET/DELETE /v1/credentials`)
- MCP & Skills tool resolution on Agent
- Token Metering, Billing Ledger (`/v1/usage/summary`, `/v1/usage/records`) & Prometheus `/metrics`
- Redis RPM Rate Limiting (`429 QuotaExceededError`)
- WebSocket bidirectional AG-UI transport (`WS /v1/ws/conversations/{id}`)
"""

from __future__ import annotations

import asyncio
from ag_ui.core import EventType
import pytest
from starlette.testclient import TestClient

from saas_agent.agent_runtime.mcp_skills import resolve_skills_and_mcp_tools


@pytest.mark.asyncio
async def test_mcp_and_skills_tool_resolution() -> None:
    """Verify tenant Skills and MCP server specs compile into native ADK SkillToolset & McpToolset."""
    from google.adk.tools.mcp_tool import McpToolset
    from google.adk.tools.mcp_tool.mcp_session_manager import StreamableHTTPConnectionParams
    from google.adk.tools.skill_toolset import SkillToolset

    toolsets = resolve_skills_and_mcp_tools(
        skills=[
            {
                "name": "sql-auditor",
                "description": "Audit PostgreSQL queries for tenant safety",
                "instructions": "Always check WHERE tenant_id = ...",
            }
        ],
        mcp_servers=[
            {
                "name": "github-mcp",
                "url": "https://example.invalid/mcp",
            }
        ],
    )
    assert len(toolsets) == 2
    assert isinstance(toolsets[0], SkillToolset)
    assert isinstance(toolsets[1], McpToolset)
    assert isinstance(toolsets[1]._connection_params, StreamableHTTPConnectionParams)

    skill_tools = await toolsets[0].get_tools()
    skill_tool_names = {t.name for t in skill_tools}
    assert {"list_skills", "load_skill", "load_skill_resource"}.issubset(skill_tool_names)


@pytest.mark.asyncio
async def test_byok_credentials_encryption_and_masking(app_client) -> None:
    """Verify BYOK API keys are encrypted in PostgreSQL and masked on API read."""
    _app, client = app_client

    t = (
        await client.post("/v1/apps", json={"slug": "byok-t", "name": "BYOK"})
    ).json()
    headers = {"Authorization": f"Bearer {t['access_token']}"}

    raw_key = "sk-proj-super-secret-tenant-key-9876"
    create_resp = await client.post(
        "/v1/credentials",
        headers=headers,
        json={
            "provider": "openai",
            "api_key": raw_key,
            "api_base": "https://api.openai.com/v1",
            "allowed_models": ["gpt-4o", "gpt-4o-mini"],
        },
    )
    assert create_resp.status_code == 201
    c_data = create_resp.json()
    assert c_data["provider"] == "openai"
    assert c_data["masked_api_key"] == "sk-p...9876"
    assert raw_key not in create_resp.text

    list_resp = await client.get("/v1/credentials", headers=headers)
    assert list_resp.status_code == 200
    assert len(list_resp.json()) == 1
    assert list_resp.json()[0]["masked_api_key"] == "sk-p...9876"

    del_resp = await client.delete("/v1/credentials/openai", headers=headers)
    assert del_resp.status_code == 204
    assert (await client.get("/v1/credentials", headers=headers)).json() == []


@pytest.mark.asyncio
async def test_usage_metering_prometheus_metrics_and_rpm_rate_limiting(
    app_client,
) -> None:
    """Verify completed Runs record token billing usage, update Prometheus metrics, and enforce RPM limits."""
    _app, client = app_client

    # Create tenant with strict rpm_limit=2
    t = (
        await client.post(
            "/v1/apps",
            json={"slug": "quota-t", "name": "Quota Tenant", "rpm_limit": 2},
        )
    ).json()
    headers = {"Authorization": f"Bearer {t['access_token']}"}
    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={"slug": "metered-bot", "name": "Metered Bot"},
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"]},
        )
    ).json()

    # Run #1 (within RPM limit)
    r1 = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json={"message": "First metered request"},
    )
    assert r1.status_code == 200

    # Run #2 (within RPM limit)
    r2 = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json={"message": "Second metered request"},
    )
    assert r2.status_code == 200

    # Run #3 (exceeds rpm_limit=2) -> must return 429 QUOTA_EXCEEDED
    r3 = await client.post(
        f"/v1/conversations/{conv['id']}/runs",
        headers=headers,
        json={"message": "Third request exceeding RPM quota"},
    )
    assert r3.status_code == 429
    assert r3.json()["error"]["code"] == "QUOTA_EXCEEDED"

    # Wait briefly for usage records to flush
    for _ in range(20):
        summary = (await client.get("/v1/usage/summary", headers=headers)).json()
        if summary["total_billed_runs"] >= 2:
            break
        await asyncio.sleep(0.05)

    summary = (await client.get("/v1/usage/summary", headers=headers)).json()
    assert summary["total_billed_runs"] == 2
    assert summary["total_tokens"] > 50
    assert summary["cost_usd_micros"] > 0

    records = (await client.get("/v1/usage/records", headers=headers)).json()
    assert len(records) == 2

    metrics_resp = await client.get("/metrics")
    assert metrics_resp.status_code == 200
    assert "saas_agent_runs_completed_total" in metrics_resp.text
    assert "saas_agent_tokens_consumed_total" in metrics_resp.text


def test_websocket_bidirectional_agui_streaming(test_settings) -> None:
    """Verify WebSocket `/v1/ws/conversations/{id}` starts a Run and streams official AG-UI events."""
    from sse_starlette.sse import AppStatus
    from saas_agent.main import create_app

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None

    app = create_app(test_settings)
    with TestClient(
        app,
        headers={"X-Platform-Admin-Key": test_settings.platform_admin_api_key or ""},
    ) as sync_client:
        t = sync_client.post(
            "/v1/apps",
            json={"slug": "ws-tenant", "name": "WS Tenant"},
        ).json()
        token = t["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        agent = sync_client.post(
            "/v1/agents",
            headers=headers,
            json={"slug": "ws-agent", "name": "WS Agent"},
        ).json()
        conv = sync_client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"]},
        ).json()

        with sync_client.websocket_connect(
            f"/v1/ws/conversations/{conv['id']}?token={token}"
        ) as ws:
            ws.send_json({"action": "start_run", "message": "Hello over WebSocket!"})
            first_msg = ws.receive_json()
            assert first_msg["type"] == "run_created"
            run_id = first_msg["run_id"]

            received_events: list[dict] = []
            while True:
                frame = ws.receive_json()
                assert frame["type"] == "agui_event"
                assert frame["run_id"] == run_id
                received_events.append(frame)
                if frame["event"]["type"] in (
                    EventType.RUN_FINISHED.value,
                    EventType.RUN_ERROR.value,
                ):
                    break

            assert [e["seq"] for e in received_events] == list(
                range(1, len(received_events) + 1)
            )
            assert received_events[0]["event"]["type"] == EventType.RUN_STARTED.value
            assert received_events[-1]["event"]["type"] == EventType.RUN_FINISHED.value


def test_select_default_model_from_credentials_prefers_active_byok() -> None:
    """Verify BYOK credential provider and first allowed model override `.env` defaults."""
    from types import SimpleNamespace
    from saas_agent.agent_runtime.model_router import (
        platform_has_provider_key,
        select_default_model_from_credentials,
    )
    from saas_agent.config import Settings

    settings = Settings(
        default_model_provider="openai_responses",
        default_model_name="gpt-5.6-sol",
        openai_api_key="",
        openai_api_base="",
        google_api_key="",
        anthropic_api_key="",
        deepseek_api_key="",
    )

    assert not platform_has_provider_key("openai_responses", settings)
    assert not platform_has_provider_key("openai_native", settings)

    # No BYOK credentials -> falls back to .env defaults
    assert select_default_model_from_credentials([], settings=settings) == (
        "openai_responses",
        "gpt-5.6-sol",
    )

    # Active BYOK credential -> overrides provider and first allowed model
    cred = SimpleNamespace(provider="openai_native", allowed_models=["gpt-6.1-sol"])
    assert select_default_model_from_credentials([cred], settings=settings) == (
        "openai_native",
        "gpt-6.1-sol",
    )

    # Explicit provider without model -> keeps explicit provider and picks matched allowed model
    assert select_default_model_from_credentials(
        [cred],
        settings=settings,
        requested_provider="openai_native",
    ) == ("openai_native", "gpt-6.1-sol")

    # Explicit provider + model -> preserved verbatim
    assert select_default_model_from_credentials(
        [cred],
        settings=settings,
        requested_provider="openai_responses",
        requested_model="gpt-5.6-sol",
    ) == ("openai_responses", "gpt-5.6-sol")
