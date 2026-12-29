"""P2 Integration Tests: Billing/Wallets, Granular Quotas, Usage Analytics, Dashboard API, and Python SDK."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import httpx
import pytest
from sqlalchemy import text

# Ensure local sdk/python package is importable without pip install step
_SDK_PY_DIR = str(Path(__file__).resolve().parents[2] / "sdk" / "python")
if _SDK_PY_DIR not in sys.path:
    sys.path.insert(0, _SDK_PY_DIR)

from saas_agent_sdk import SaasAgentApiError, SaasAgentAsyncClient, verify_webhook_signature  # noqa: E402


async def _wait_for_run_terminal(client, headers, run_id: str, timeout: float = 10.0) -> dict:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        resp = await client.get(f"/v1/runs/{run_id}", headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        if data["status"] in ("completed", "paused", "failed", "cancelled"):
            return data
        await asyncio.sleep(0.1)
    raise AssertionError(f"Run {run_id} did not reach terminal state within {timeout}s")


@pytest.mark.asyncio
async def test_p2_billing_plans_wallet_deduction_and_402_enforcement(app_client) -> None:
    """Verify plans, subscriptions, credit top-up, 402 pre-check, and post-run ledger deduction."""
    app, client = app_client

    # Plans auto-seeded
    plans = (await client.get("/v1/billing/plans")).json()
    slugs = {p["slug"] for p in plans}
    assert {"free", "pro", "enterprise"}.issubset(slugs)

    # Custom plan creation
    custom_plan = await client.post(
        "/v1/platform/plans",
        json={
            "slug": "starter-custom",
            "name": "Starter Custom",
            "price_cents_monthly": 900,
            "monthly_credits_micros": 100_000,
            "rpm_limit": 25,
            "tpm_limit": 25_000,
            "max_concurrent_runs": 4,
            "storage_quota_bytes": 4096,
            "monthly_token_limit": 50_000,
        },
    )
    assert custom_plan.status_code == 201

    app_data = (await client.post("/v1/apps", json={"slug": "bill-app", "name": "Billing App"})).json()
    headers = {"Authorization": f"Bearer {app_data['access_token']}"}

    # Unsubscribed App returns 200 OK with null instead of 404
    initial_sub = await client.get("/v1/billing/subscription", headers=headers)
    assert initial_sub.status_code == 200
    assert initial_sub.json() is None

    # Subscribe to custom plan -> syncs quotas and allocates credits
    sub = await client.post(
        "/v1/billing/subscription",
        headers=headers,
        json={"plan_slug": "starter-custom", "enforce_balance": True},
    )
    assert sub.status_code == 200
    assert sub.json()["plan"]["slug"] == "starter-custom"

    active_sub = await client.get("/v1/billing/subscription", headers=headers)
    assert active_sub.status_code == 200
    active_sub_data = active_sub.json()
    assert active_sub_data["plan"]["slug"] == "starter-custom"
    assert active_sub_data["status"] == "active"

    wallet = (await client.get("/v1/billing/wallet", headers=headers)).json()
    assert wallet["balance_micros"] == 9_100_000  # $9.00 plan price + $0.10 extra bonus
    assert wallet["enforce_balance"] is True

    # Verify Run executes and deducts cost into ledger
    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={"slug": "billed-agent", "name": "Billed Agent", "model_provider": "mock"},
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"], "title": "Billed Chat"},
        )
    ).json()
    run1 = (
        await client.post(
            f"/v1/conversations/{conv['id']}/runs",
            headers=headers,
            json={"message": "Count tokens and deduct credits please"},
        )
    ).json()
    done1 = await _wait_for_run_terminal(client, headers, run1["id"])
    assert done1["status"] == "completed"

    wallet_after = (await client.get("/v1/billing/wallet", headers=headers)).json()
    assert wallet_after["balance_micros"] < 9_100_000
    ledger = (await client.get("/v1/billing/ledger", headers=headers)).json()
    entry_types = [e["entry_type"] for e in ledger]
    assert "grant" in entry_types
    assert "usage_deduct" in entry_types
    grant_entries = [e for e in ledger if e["entry_type"] == "grant"]
    assert grant_entries[0]["amount_micros"] == 9_100_000

    # Simulate exhausted wallet -> new Run must be rejected with 402 Payment Required
    db_manager = app.state.db_manager
    async with db_manager.session(app_id=app_data["app_id"]) as db_sess:
        await db_sess.execute(
            text("UPDATE credit_wallets SET balance_micros = 0 WHERE app_id = :aid"),
            {"aid": app_data["app_id"]},
        )

    blocked_run = await client.post(
        f"/v1/conversations/{conv['id']}/runs",
        headers=headers,
        json={"message": "Should fail with 402"},
    )
    assert blocked_run.status_code == 402

    # Top up wallet -> Run succeeds again
    topup = await client.post(
        "/v1/billing/wallet/topup",
        headers=headers,
        json={"amount_micros": 500_000, "description": "Stripe invoice #1"},
    )
    assert topup.status_code == 200
    assert topup.json()["balance_micros"] == 500_000

    resumed_ok = await client.post(
        f"/v1/conversations/{conv['id']}/runs",
        headers=headers,
        json={"message": "Works after topup"},
    )
    assert resumed_ok.status_code == 202
    done2 = await _wait_for_run_terminal(client, headers, resumed_ok.json()["id"])
    assert done2["status"] == "completed"


@pytest.mark.asyncio
async def test_p2_granular_quotas_analytics_and_developer_dashboard(app_client) -> None:
    """Verify user RPM, storage quota, usage analytics, and PlatformUser multi-app dashboard."""
    app, client = app_client

    # Register two Platform Users to prove cross-developer dashboard isolation
    dev_a_resp = await client.post(
        "/v1/platform/auth/register",
        json={
            "email": "dev-a-p2@example.com",
            "password": "DevPassword!123",
            "display_name": "Dev A",
        },
    )
    assert dev_a_resp.status_code == 201, dev_a_resp.text
    dev_a = dev_a_resp.json()
    dev_b_resp = await client.post(
        "/v1/platform/auth/register",
        json={
            "email": "dev-b-p2@example.com",
            "password": "DevPassword!123",
            "display_name": "Dev B",
        },
    )
    assert dev_b_resp.status_code == 201, dev_b_resp.text
    dev_b = dev_b_resp.json()
    dh_a = {"Authorization": f"Bearer {dev_a['access_token']}"}
    dh_b = {"Authorization": f"Bearer {dev_b['access_token']}"}

    created_app = (
        await client.post(
            "/v1/apps",
            headers=dh_a,
            json={"slug": "dash-app", "name": "Dashboard App", "rpm_limit": 50},
        )
    ).json()
    app_id = created_app["app_id"]
    ah = {"Authorization": f"Bearer {created_app['access_token']}"}

    # Developer cannot modify platform-reserved storage_quota_bytes
    denied_storage = await client.patch(
        f"/v1/apps/{app_id}",
        headers=dh_a,
        json={"settings": {"user_rpm_limit": 1, "storage_quota_bytes": 20}},
    )
    assert denied_storage.status_code == 403

    # Developer can configure business-level user_rpm_limit=1
    patch_app = await client.patch(
        f"/v1/apps/{app_id}",
        headers=dh_a,
        json={"settings": {"user_rpm_limit": 1}},
    )
    assert patch_app.status_code == 200

    # Platform superadmin sets tight storage_quota_bytes=20 for enforcement test
    async with app.state.db_manager.session(system=True) as db_sess:
        await db_sess.execute(
            text(
                "UPDATE apps SET settings = jsonb_set(COALESCE(settings, '{}'::jsonb), '{storage_quota_bytes}', '20'::jsonb) "
                "WHERE id = :aid"
            ),
            {"aid": app_id},
        )

    # Create end user and verify per-user RPM=1 blocks second run within 60s
    eu = (
        await client.post(
            "/v1/apps/users",
            headers=ah,
            json={"external_sub": "user-rpm-1", "display_name": "RPM User"},
        )
    ).json()
    euh = {"Authorization": f"Bearer {eu['access_token']}"}

    agent = (
        await client.post(
            "/v1/agents",
            headers=ah,
            json={"slug": "dash-agent", "name": "Dash Agent", "model_provider": "mock"},
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=euh,
            json={"agent_id": agent["id"], "title": "User Quota Conv"},
        )
    ).json()
    r1 = await client.post(
        f"/v1/conversations/{conv['id']}/runs",
        headers=euh,
        json={"message": "First allowed run"},
    )
    assert r1.status_code == 202
    r2 = await client.post(
        f"/v1/conversations/{conv['id']}/runs",
        headers=euh,
        json={"message": "Blocked by user_rpm_limit"},
    )
    assert r2.status_code == 429
    await _wait_for_run_terminal(client, euh, r1.json()["id"])

    # Storage quota check: first 12B upload succeeds, second 12B exceeds 20B
    up1 = await client.post(
        "/v1/files",
        headers=euh,
        files={"file": ("a.txt", b"123456789012", "text/plain")},
    )
    assert up1.status_code == 201
    up2 = await client.post(
        "/v1/files",
        headers=euh,
        files={"file": ("b.txt", b"123456789012", "text/plain")},
    )
    assert up2.status_code == 429

    # App Usage Analytics
    analytics = (
        await client.get("/v1/usage/analytics?days=7&group_by=model", headers=ah)
    ).json()
    assert analytics["totals"]["runs"] >= 1
    assert analytics["totals"]["storage_bytes"] == 12
    assert len(analytics["breakdown"]) >= 1

    # Developer Dashboard overview + app analytics + run feed + isolation
    overview = (await client.get("/v1/platform/dashboard/overview", headers=dh_a)).json()
    assert overview["apps_count"] == 1
    assert overview["runs"]["total"] >= 1
    assert overview["storage_bytes"] == 12

    app_analytics = (
        await client.get(f"/v1/platform/dashboard/apps/{app_id}/analytics", headers=dh_a)
    ).json()
    assert app_analytics["total_runs"] >= 1
    assert app_analytics["avg_latency_ms"] >= 0.0

    dash_runs = (
        await client.get("/v1/platform/dashboard/runs?status=completed", headers=dh_a)
    ).json()
    assert len(dash_runs) >= 1

    # Dev B cannot see Dev A's overview or app analytics
    overview_b = (await client.get("/v1/platform/dashboard/overview", headers=dh_b)).json()
    assert overview_b["apps_count"] == 0
    assert (
        await client.get(f"/v1/platform/dashboard/apps/{app_id}/analytics", headers=dh_b)
    ).status_code == 404


@pytest.mark.asyncio
async def test_p2_official_python_sdk_end_to_end(app_client) -> None:
    """Verify `saas_agent_sdk.SaasAgentAsyncClient` end-to-end against live FastAPI ASGI app."""
    app, _client = app_client
    transport = httpx.ASGITransport(app=app)
    admin_key = app.state.settings.platform_admin_api_key

    async with SaasAgentAsyncClient(
        "http://testserver",
        platform_admin_key=admin_key,
        transport=transport,
    ) as sdk:
        app_info = await sdk.create_app(slug="sdk-app", name="SDK Demo App")
        sdk.set_token(app_info["access_token"])

        agent = await sdk.create_agent(
            {"slug": "sdk-agent", "name": "SDK Agent", "model_provider": "mock"}
        )
        conv = await sdk.create_conversation(agent_id=agent["id"], title="SDK Session")
        run = await sdk.start_run(
            conversation_id=conv["id"],
            message="Hello from Python SDK",
            idempotency_key="py-sdk-idem-1",
        )
        events = [evt async for evt in sdk.stream_run_events(run["id"])]
        event_types = [e["data"]["type"] for e in events]
        assert "RUN_STARTED" in event_types
        assert "RUN_FINISHED" in event_types

        steps = await sdk.get_run_steps(run["id"])
        assert steps["status"] == "completed"

        with pytest.raises(SaasAgentApiError) as exc_info:
            await sdk.get_run("00000000-0000-0000-0000-000000000000")
        assert exc_info.value.status_code == 404

    from saas_agent.event_engine.webhooks import sign_webhook_payload

    real_sig = sign_webhook_payload(
        secret="whsec_test_123", timestamp=1700000000, body_bytes=b"{}"
    )
    assert verify_webhook_signature(
        secret="whsec_test_123",
        signature_header=real_sig,
        timestamp_header=1700000000,
        raw_body=b"{}",
    )
    assert not verify_webhook_signature(
        secret="wrong_secret",
        signature_header=real_sig,
        timestamp_header=1700000000,
        raw_body=b"{}",
    )
