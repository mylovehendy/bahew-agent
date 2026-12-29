"""Regression tests for Phase P0-A security hardening, sliding-window RPM, CORS, AG-UI caps, and audit logs."""

from __future__ import annotations

import uuid

from asgi_lifespan import LifespanManager
import httpx
import pytest

from saas_agent.api_gateway.rate_limit import AppRateLimiter
from saas_agent.config import Settings
from saas_agent.domain.exceptions import QuotaExceededError
from saas_agent.main import create_app


@pytest.mark.asyncio
async def test_p0a_end_user_jwt_and_restricted_api_key_cannot_access_admin_endpoints(
    app_client,
) -> None:
    """Verify end-user JWTs, delegated keys, and non-manage API keys receive 403 on management endpoints."""
    _app, client = app_client

    boot = (
        await client.post(
            "/v1/apps",
            json={"slug": "p0a-scope-app", "name": "P0A Scope App"},
        )
    ).json()
    app_headers = {"X-API-Key": boot["api_key"]}

    # Bootstrap app client creates an agent and an end user
    agent = (
        await client.post(
            "/v1/agents",
            headers=app_headers,
            json={"slug": "p0a-bot", "name": "P0A Bot"},
        )
    ).json()
    agent_id = agent["id"]

    user = (
        await client.post(
            "/v1/apps/users",
            headers=app_headers,
            json={"external_sub": "p0a-user-1", "display_name": "P0A User"},
        )
    ).json()
    user_headers = {"Authorization": f"Bearer {user['access_token']}"}
    delegated_headers = {"X-API-Key": boot["api_key"], "X-User-Id": user["id"]}

    # Restricted API key with only agents:read (no app:manage, no agents:write)
    ro_key = (
        await client.post(
            "/v1/apps/api-keys",
            headers=app_headers,
            json={"name": "readonly-key", "scopes": ["agents:read"]},
        )
    ).json()
    ro_headers = {"X-API-Key": ro_key["raw_api_key"]}

    # End-user can read agents
    assert (await client.get("/v1/agents", headers=user_headers)).status_code == 200
    assert (await client.get(f"/v1/agents/{agent_id}", headers=user_headers)).status_code == 200
    assert (await client.get("/v1/agents", headers=ro_headers)).status_code == 200

    # End-user JWT, delegated API key, and read-only API key are all blocked (403) on write/admin paths
    for bad_headers in (user_headers, delegated_headers, ro_headers):
        assert (
            await client.post(
                "/v1/agents",
                headers=bad_headers,
                json={"slug": f"illegal-{uuid.uuid4().hex[:6]}", "name": "Illegal"},
            )
        ).status_code == 403
        assert (
            await client.patch(
                f"/v1/agents/{agent_id}",
                headers=bad_headers,
                json={"name": "Tampered"},
            )
        ).status_code == 403
        assert (
            await client.post(
                f"/v1/agents/{agent_id}/evaluate",
                headers=bad_headers,
                json={"cases": [{"user_query": "hi", "expected_response": "hi"}]},
            )
        ).status_code == 403
        assert (
            await client.post(
                f"/v1/agents/{agent_id}/optimize",
                headers=bad_headers,
                json={"cases": [{"user_query": "hi", "expected_response": "hi"}]},
            )
        ).status_code == 403
        assert (
            await client.post(
                "/v1/credentials",
                headers=bad_headers,
                json={"provider": "openai", "api_key": "sk-test-secret-1234"},
            )
        ).status_code == 403
        assert (await client.get("/v1/credentials", headers=bad_headers)).status_code == 403
        assert (
            await client.delete("/v1/credentials/openai", headers=bad_headers)
        ).status_code == 403
        assert (await client.get("/v1/usage/summary", headers=bad_headers)).status_code == 403
        assert (await client.get("/v1/usage/records", headers=bad_headers)).status_code == 403
        assert (await client.get("/v1/audit-logs", headers=bad_headers)).status_code == 403
        assert (await client.get("/v1/apps/users", headers=bad_headers)).status_code == 403
        assert (await client.get("/v1/apps/api-keys", headers=bad_headers)).status_code == 403


@pytest.mark.asyncio
async def test_p0a_sliding_window_rpm_enforced_across_minute_boundary(
    app_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify trailing 60-second sliding window enforces rpm_limit even across minute boundaries."""
    app, _client = app_client
    limiter: AppRateLimiter = app.state.rate_limiter
    aid = uuid.uuid4()

    # T = 59.900s (right before minute boundary) and T = 60.100s (just after)
    timestamps = iter([59.9, 59.95, 60.1, 120.2])
    monkeypatch.setattr("saas_agent.api_gateway.rate_limit.time.time", lambda: next(timestamps))

    assert await limiter.check_and_consume_rpm(app_id=aid, rpm_limit=2) == 1
    assert await limiter.check_and_consume_rpm(app_id=aid, rpm_limit=2) == 2

    # 60.1s is only 0.2s after 59.9s (different calendar minute, same 60s sliding window) -> rejected
    with pytest.raises(QuotaExceededError, match="RPM limit"):
        await limiter.check_and_consume_rpm(app_id=aid, rpm_limit=2)

    # 120.2s is >60s after both prior requests -> window cleared and allowed
    assert await limiter.check_and_consume_rpm(app_id=aid, rpm_limit=2) == 1


@pytest.mark.asyncio
async def test_p0a_agui_capabilities_and_audit_logs_and_cors(
    test_settings: Settings,
    app_client,
) -> None:
    """Verify fixed AG-UI decoupledRuns path, audit_logs recording & isolation, and CORS middleware."""
    _app, client = app_client

    boot_a = (
        await client.post("/v1/apps", json={"slug": "p0a-audit-a", "name": "Audit A"})
    ).json()
    boot_b = (
        await client.post("/v1/apps", json={"slug": "p0a-audit-b", "name": "Audit B"})
    ).json()
    headers_a = {"X-API-Key": boot_a["api_key"]}
    headers_b = {"X-API-Key": boot_b["api_key"]}

    agent_a = (
        await client.post(
            "/v1/agents",
            headers=headers_a,
            json={"slug": "audit-bot", "name": "Audit Bot"},
        )
    ).json()
    await client.patch(
        f"/v1/agents/{agent_a['id']}",
        headers=headers_a,
        json={"name": "Audit Bot V2"},
    )
    await client.post(
        "/v1/credentials",
        headers=headers_a,
        json={"provider": "openai", "api_key": "sk-audit-test-123456"},
    )
    await client.delete("/v1/credentials/openai", headers=headers_a)

    # Check AG-UI capabilities extension path
    caps_resp = await client.get(
        f"/v1/agents/{agent_a['id']}/agui/capabilities", headers=headers_a
    )
    assert caps_resp.status_code == 200
    assert (
        caps_resp.json()["custom"]["extensions"]["decoupledRuns"]
        == "/v1/conversations/{conversationId}/runs"
    )

    # Check audit logs recorded & isolated to App A
    logs_a = (await client.get("/v1/audit-logs", headers=headers_a)).json()
    actions_a = {entry["action"] for entry in logs_a}
    assert {"app.create", "agent.create", "agent.update", "credential.upsert", "credential.delete"}.issubset(
        actions_a
    )
    assert all(entry["app_id"] == boot_a["app_id"] for entry in logs_a)
    assert all(entry["created_at"] for entry in logs_a)

    logs_b = (await client.get("/v1/audit-logs", headers=headers_b)).json()
    assert all(entry["app_id"] == boot_b["app_id"] for entry in logs_b)

    # Verify CORS middleware when cors_allow_origins is configured
    cors_settings = test_settings.model_copy(
        update={"cors_allow_origins": ["https://app.example.com"]}
    )
    cors_app = create_app(cors_settings)
    async with LifespanManager(cors_app):
        transport = httpx.ASGITransport(app=cors_app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as cors_client:
            preflight = await cors_client.options(
                "/healthz",
                headers={
                    "Origin": "https://app.example.com",
                    "Access-Control-Request-Method": "GET",
                },
            )
            assert preflight.status_code == 200
            assert (
                preflight.headers.get("access-control-allow-origin")
                == "https://app.example.com"
            )
