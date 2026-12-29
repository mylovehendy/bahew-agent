"""Comprehensive tests for developer shared wallets, $1.00 trial credit, BYOK exemption, and anti-abuse."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import uuid

import pytest
from sqlalchemy import text

from saas_agent.domain.exceptions import PaymentRequiredError
from saas_agent.domain.models import utcnow
from saas_agent.worker.executor import _deduct_wallet_usage_credits


async def _wait_for_run_terminal(client, headers, run_id: str, timeout: float = 10.0) -> dict:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        resp = await client.get(f"/v1/runs/{run_id}", headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        if data["status"] in ("completed", "paused", "failed", "cancelled"):
            return data
        await asyncio.sleep(0.1)
    raise AssertionError(f"Run {run_id} did not finish within {timeout}s")


@pytest.mark.asyncio
async def test_developer_signup_trial_shared_wallet_and_multi_app_deduction(app_client) -> None:
    """New developers receive $1.00 trial credit shared across all owned Apps (no double grant)."""
    app, client = app_client

    cfg = await client.get("/v1/platform/auth/config")
    assert cfg.status_code == 200
    assert cfg.json()["trial_credits_micros"] == 1_000_000
    assert cfg.json()["trial_expire_days"] == 30

    # Register developer without verifying email
    reg = await client.post(
        "/v1/platform/auth/register",
        json={
            "email": "trial-owner@example.com",
            "password": "DevPassword!123",
            "display_name": "Trial Owner",
        },
    )
    assert reg.status_code == 201, reg.text
    dev_hdrs = {"Authorization": f"Bearer {reg.json()['access_token']}"}
    assert reg.json()["user"]["email_verified"] is False

    # Developer shared wallet immediately has $1.00 trial credit
    dw = (await client.get("/v1/platform/billing/wallet", headers=dev_hdrs)).json()
    assert dw["wallet_scope"] == "developer"
    assert dw["balance_micros"] == 1_000_000
    assert dw["paid_balance_micros"] == 0
    assert dw["trial_balance_micros"] == 1_000_000
    assert dw["trial_active_micros"] == 1_000_000
    assert dw["is_trial_restricted"] is True
    assert dw["has_paid_topup"] is False

    # Create two Apps under the same developer
    app1 = (
        await client.post(
            "/v1/apps",
            headers=dev_hdrs,
            json={"slug": "dev-shared-1", "name": "Dev Shared 1"},
        )
    ).json()
    app2 = (
        await client.post(
            "/v1/apps",
            headers=dev_hdrs,
            json={"slug": "dev-shared-2", "name": "Dev Shared 2"},
        )
    ).json()
    h1 = {"Authorization": f"Bearer {app1['access_token']}"}
    h2 = {"Authorization": f"Bearer {app2['access_token']}"}

    # Both Apps see the SAME $1.00 shared wallet (no 2nd grant)
    w1 = (await client.get("/v1/billing/wallet", headers=h1)).json()
    w2 = (await client.get("/v1/billing/wallet", headers=h2)).json()
    assert w1["id"] == w2["id"]
    assert w1["balance_micros"] == 1_000_000
    assert w2["balance_micros"] == 1_000_000

    # Execute a mock run on App 1 -> deducts from shared trial balance visible on App 2
    agent1 = (
        await client.post(
            "/v1/agents",
            headers=h1,
            json={"slug": "trial-mock", "name": "Trial Mock", "model_provider": "mock"},
        )
    ).json()
    conv1 = (
        await client.post(
            "/v1/conversations",
            headers=h1,
            json={"agent_id": agent1["id"], "title": "Shared test"},
        )
    ).json()
    run1 = await client.post(
        f"/v1/conversations/{conv1['id']}/runs",
        headers=h1,
        json={"message": "Hello shared developer wallet"},
    )
    assert run1.status_code == 202, run1.text
    done1 = await _wait_for_run_terminal(client, h1, run1.json()["id"])
    assert done1["status"] == "completed"

    w1_after = (await client.get("/v1/billing/wallet", headers=h1)).json()
    w2_after = (await client.get("/v1/billing/wallet", headers=h2)).json()
    assert w1_after["balance_micros"] == w2_after["balance_micros"]
    assert w1_after["trial_balance_micros"] < 1_000_000
    assert w1_after["paid_balance_micros"] == 0
    assert w1_after["monthly_spent_micros"] > 0

    # Developer ledger includes both trial_grant and usage_deduct tagged with app1 id
    d_ledger = (await client.get("/v1/platform/billing/ledger", headers=dev_hdrs)).json()
    assert any(e["entry_type"] == "trial_grant" for e in d_ledger)
    assert any(
        e["entry_type"] == "usage_deduct" and e["app_id"] == app1["app_id"]
        for e in d_ledger
    )


@pytest.mark.asyncio
async def test_registration_disposable_email_and_canonical_alias_dedup(app_client) -> None:
    """Block disposable email domains and prevent Gmail dot/+tag trial credit farming."""
    _app, client = app_client

    bad = await client.post(
        "/v1/platform/auth/register",
        json={
            "email": "throwaway@mailinator.com",
            "password": "DevPassword!123",
            "display_name": "Throwaway",
        },
    )
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "DISPOSABLE_EMAIL_NOT_ALLOWED"

    first = await client.post(
        "/v1/platform/auth/register",
        json={
            "email": "AliceDev@gmail.com",
            "password": "DevPassword!123",
            "display_name": "Alice 1",
        },
    )
    assert first.status_code == 201
    h_first = {"Authorization": f"Bearer {first.json()['access_token']}"}
    w_first = (await client.get("/v1/platform/billing/wallet", headers=h_first)).json()
    assert w_first["balance_micros"] == 1_000_000

    # Gmail dot + plus alias -> account allowed, but NO second $1.00 trial grant
    second = await client.post(
        "/v1/platform/auth/register",
        json={
            "email": "alice.dev+farming@gmail.com",
            "password": "DevPassword!123",
            "display_name": "Alice 2",
        },
    )
    assert second.status_code == 201
    h_second = {"Authorization": f"Bearer {second.json()['access_token']}"}
    w_second = (await client.get("/v1/platform/billing/wallet", headers=h_second)).json()
    assert w_second["balance_micros"] == 0
    assert w_second["trial_balance_micros"] == 0


@pytest.mark.asyncio
async def test_byok_exempts_wallet_check_and_deduction_even_at_zero_balance(app_client) -> None:
    """Active BYOK credentials allow running at $0 balance with enforce_balance=True and zero deduction."""
    app, client = app_client

    app_data = (
        await client.post(
            "/v1/apps",
            json={
                "slug": "byok-zero-app",
                "name": "BYOK Zero App",
                "initial_balance_micros": 0,
                "enforce_balance": True,
            },
        )
    ).json()
    headers = {"Authorization": f"Bearer {app_data['access_token']}"}
    app_id = uuid.UUID(app_data["app_id"])
    user_id = uuid.UUID(app_data["default_user_id"])

    # Configure BYOK credential for openai_native
    cred = await client.post(
        "/v1/credentials",
        headers=headers,
        json={
            "provider": "openai_native",
            "api_key": "sk-test-byok-key-123",
            "api_base": "https://api.openai.com/v1",
        },
    )
    assert cred.status_code in (200, 201), cred.text

    # verify_run_quotas fails without BYOK, passes with BYOK
    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        with pytest.raises(PaymentRequiredError) as exc_info:
            await app.state.rate_limiter.verify_run_quotas(
                db_sess,
                app_id=app_id,
                user_id=user_id,
                used_byok=False,
                model_provider="openai_native",
                model_name="gpt-4o",
                settings=app.state.settings,
            )
        assert exc_info.value.code == "APP_WALLET_EXHAUSTED"

        # With BYOK -> bypasses wallet & trial model restriction
        await app.state.rate_limiter.verify_run_quotas(
            db_sess,
            app_id=app_id,
            user_id=user_id,
            used_byok=True,
            model_provider="openai_native",
            model_name="gpt-5",
            settings=app.state.settings,
        )

        # _deduct_wallet_usage_credits skips deduction when used_byok=True
        trial_owner, is_trial = await _deduct_wallet_usage_credits(
            db_sess,
            app_id=app_id,
            run_id=uuid.uuid4(),
            model_name="gpt-5",
            total_tokens=1000,
            cost_micros=50_000,
            used_byok=True,
        )
        assert trial_owner is None
        assert is_trial is False

    # Ledger has no usage_deduct rows
    ledger = (await client.get("/v1/billing/ledger", headers=headers)).json()
    assert not any(e["entry_type"] == "usage_deduct" for e in ledger)


@pytest.mark.asyncio
async def test_trial_model_media_expiration_and_budget_guardrails(app_client) -> None:
    """Verify trial model restrictions, media block, expiration, paid unlock, and monthly_budget_micros."""
    app, client = app_client

    reg = await client.post(
        "/v1/platform/auth/register",
        json={
            "email": "guardrail-dev@example.com",
            "password": "DevPassword!123",
            "display_name": "Guardrail Dev",
        },
    )
    assert reg.status_code == 201
    dev_id = reg.json()["user"]["id"]
    dev_hdrs = {"Authorization": f"Bearer {reg.json()['access_token']}"}

    # Regular developer cannot set initial_balance_micros or disable enforce_balance
    assert (
        await client.post(
            "/v1/apps",
            headers=dev_hdrs,
            json={"slug": "no-cheat-1", "name": "No Cheat", "initial_balance_micros": 5_000_000},
        )
    ).status_code == 403
    assert (
        await client.post(
            "/v1/apps",
            headers=dev_hdrs,
            json={"slug": "no-cheat-2", "name": "No Cheat", "enforce_balance": False},
        )
    ).status_code == 403

    app_data = (
        await client.post(
            "/v1/apps",
            headers=dev_hdrs,
            json={
                "slug": "trial-guard-app",
                "name": "Trial Guard App",
                "monthly_budget_micros": 1_000,
            },
        )
    ).json()
    app_id = uuid.UUID(app_data["app_id"])
    app_hdrs = {"Authorization": f"Bearer {app_data['access_token']}"}

    # 1. Expensive non-BYOK model blocked on trial account
    exp_agent = (
        await client.post(
            "/v1/agents",
            headers=app_hdrs,
            json={
                "slug": "expensive-agent",
                "name": "Expensive",
                "model_provider": "openai_native",
                "model_name": "gpt-5",
            },
        )
    ).json()
    exp_conv = (
        await client.post(
            "/v1/conversations",
            headers=app_hdrs,
            json={"agent_id": exp_agent["id"], "title": "Expensive Chat"},
        )
    ).json()
    exp_run = await client.post(
        f"/v1/conversations/{exp_conv['id']}/runs",
        headers=app_hdrs,
        json={"message": "Try expensive model"},
    )
    assert exp_run.status_code == 402
    assert exp_run.json()["error"]["code"] == "TRIAL_MODEL_RESTRICTED"

    # 2. Platform media blocked on unpaid trial account
    app.state.settings.image_gateway_base_url = "https://z.hubway.cc/v1"
    app.state.settings.image_gateway_api_key = "test-hubway-key"
    end_user = (
        await client.post(
            "/v1/apps/users",
            headers=app_hdrs,
            json={"external_sub": "media-u1", "display_name": "Media User"},
        )
    ).json()
    await client.post(
        f"/v1/apps/users/{end_user['id']}/credits/topup",
        headers=app_hdrs,
        json={"amount_credits": 100, "idempotency_key": "trial-media-seed"},
    )
    await client.get("/v1/media/models", headers={"Authorization": f"Bearer {end_user['access_token']}"})
    media_resp = await client.post(
        "/v1/media/images/generate",
        headers={"Authorization": f"Bearer {end_user['access_token']}"},
        json={"prompt": "test trial media block", "model": "gpt-image-2"},
    )
    assert media_resp.status_code == 402
    assert media_resp.json()["error"]["code"] == "TRIAL_MEDIA_RESTRICTED"

    # 3. Expired trial blocks non-BYOK runs with DEVELOPER_WALLET_EXHAUSTED
    async with app.state.db_manager.session(system=True) as sys_sess:
        await sys_sess.execute(
            text(
                "UPDATE developer_credit_wallets SET trial_expires_at = :past "
                "WHERE platform_user_id = :uid"
            ),
            {"past": utcnow() - timedelta(days=1), "uid": dev_id},
        )
    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        with pytest.raises(PaymentRequiredError) as exp_exc:
            await app.state.rate_limiter.verify_run_quotas(
                db_sess,
                app_id=app_id,
                used_byok=False,
                model_provider="gemini",
                model_name="gemini-2.5-flash",
                settings=app.state.settings,
            )
        assert exp_exc.value.code == "DEVELOPER_WALLET_EXHAUSTED"

    # 4. Superadmin top-up to developer wallet unlocks paid status & removes trial restriction
    topup = await client.post(
        f"/v1/platform/users/{dev_id}/wallet/topup",
        json={"amount_micros": 5_000_000, "description": "Dev topup"},
    )
    assert topup.status_code == 200
    assert topup.json()["has_paid_topup"] is True
    assert topup.json()["is_trial_restricted"] is False
    assert topup.json()["paid_balance_micros"] == 5_000_000

    # After paid topup, expensive model passes quota/trial check
    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        await app.state.rate_limiter.verify_run_quotas(
            db_sess,
            app_id=app_id,
            used_byok=False,
            model_provider="openai_native",
            model_name="gpt-5",
            settings=app.state.settings,
        )

    # 5. Per-app monthly_budget_micros (1_000) blocks further non-BYOK runs once reached
    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        await _deduct_wallet_usage_credits(
            db_sess,
            app_id=app_id,
            run_id=uuid.uuid4(),
            model_name="gpt-5",
            total_tokens=100,
            cost_micros=1_500,
            used_byok=False,
        )
    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        with pytest.raises(PaymentRequiredError) as budget_exc:
            await app.state.rate_limiter.verify_run_quotas(
                db_sess,
                app_id=app_id,
                used_byok=False,
                model_provider="openai_native",
                model_name="gpt-5",
                settings=app.state.settings,
            )
        assert budget_exc.value.code == "APP_BUDGET_EXCEEDED"

    # Superadmin toggling developer wallet enforce_balance works
    toggled = await client.patch(
        f"/v1/platform/users/{dev_id}/wallet",
        json={"enforce_balance": False},
    )
    assert toggled.status_code == 200
    assert toggled.json()["enforce_balance"] is False
