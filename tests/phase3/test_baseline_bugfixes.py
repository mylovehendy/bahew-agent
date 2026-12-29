"""Regression tests for baseline bugfixes before Phase 4+ hardening."""

from __future__ import annotations

import uuid

import pytest

from saas_agent.agent_runtime.plugins import TokenUsageTotals
from saas_agent.domain.models import RunStatus


@pytest.mark.asyncio
async def test_finalize_live_run_completes_and_queues_webhook_without_name_error(
    app_client,
) -> None:
    """Regression: `finalize_live_run` previously referenced undefined `run_user_id`."""
    app, client = app_client

    app_data = (
        await client.post("/v1/apps", json={"slug": "live-fix-app", "name": "Live Fix App"})
    ).json()
    headers = {"Authorization": f"Bearer {app_data['access_token']}"}

    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={"slug": "live-fix-agent", "name": "Live Fix Agent", "model_provider": "mock"},
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"], "title": "Live Fix Conv"},
        )
    ).json()

    coordinator = app.state.coordinator
    live_run, agent_model, binding, _, _ = await coordinator.open_live_run(
        app_id=uuid.UUID(app_data["app_id"]),
        user_id=uuid.UUID(app_data["default_user_id"]),
        conversation_id=uuid.UUID(conv["id"]),
        live_id="live-fix-01",
    )

    await coordinator.finalize_live_run(
        app_id=uuid.UUID(app_data["app_id"]),
        user_id=uuid.UUID(app_data["default_user_id"]),
        conversation_id=uuid.UUID(conv["id"]),
        run_id=live_run.id,
        agent_model=agent_model,
        session_binding=binding,
        usage_totals=TokenUsageTotals(prompt_tokens=10, completion_tokens=5, total_tokens=15, model_calls=1),
        last_seq=1,
        final_status=RunStatus.COMPLETED.value,
    )

    run_resp = await client.get(f"/v1/runs/{live_run.id}", headers=headers)
    assert run_resp.status_code == 200
    assert run_resp.json()["status"] == "completed"


@pytest.mark.asyncio
async def test_platform_user_cannot_create_global_plan_requires_platform_admin(
    app_client,
) -> None:
    """Regression: `POST /v1/platform/plans` must reject regular Platform User JWTs."""
    _app, client = app_client

    reg = await client.post(
        "/v1/platform/auth/register",
        json={
            "email": "plan-attacker@example.com",
            "password": "DevPassword!123",
            "display_name": "Plan Attacker",
        },
    )
    assert reg.status_code == 201
    dev_token = reg.json()["access_token"]

    # Regular Platform User JWT must be rejected even if they do NOT send X-Platform-Admin-Key
    unauth = await client.post(
        "/v1/platform/plans",
        headers={
            "Authorization": f"Bearer {dev_token}",
            "X-Platform-Admin-Key": "",
        },
        json={
            "slug": "free-unlimited",
            "name": "Abuse Plan",
            "price_cents_monthly": 0,
            "monthly_credits_micros": 999_999_999,
        },
    )
    assert unauth.status_code == 401

    # Valid platform admin key succeeds
    ok = await client.post(
        "/v1/platform/plans",
        json={
            "slug": "admin-verified-plan",
            "name": "Admin Plan",
            "price_cents_monthly": 1900,
            "monthly_credits_micros": 10_000_000,
        },
    )
    assert ok.status_code == 201
