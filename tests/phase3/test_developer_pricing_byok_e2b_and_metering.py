"""Phase 1 monetization foundation tests:
- Anti-subsidy default plans (non-restrictive free, indie $19/$4, pro $49/$10, enterprise $299/$60)
- Superadmin PATCH /v1/platform/plans/{slug}
- Developer-level subscriptions, quota propagation, and GET /v1/platform/billing/usage-quotas
- Plan gates (max_apps, monthly_run_limit incl. BYOK, features.sandbox / features.routines)
- Per-plan retention_days in DataRetentionService
- Ordinary developer E2B Sandbox BYOK credential (upsert, masked list, probe, LLM fallback isolation)
- SandboxManager BYOK key resolution ($0 wallet deduction) vs. platform E2B wallet precheck & idempotent metering
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

from asgi_lifespan import LifespanManager
import httpx
import pytest
from sqlalchemy import select

from saas_agent.billing.plan_guard import (
    check_sandbox_plan_and_wallet,
    settle_sandbox_usage,
)
from saas_agent.config import Settings
from saas_agent.domain.exceptions import (
    PaymentRequiredError,
    PermissionDeniedError,
    QuotaExceededError,
)
from saas_agent.domain.models import (
    AdkSessionBindingModel,
    AgentModel,
    AppModel,
    ConversationModel,
    PlanModel,
    RunEventModel,
    RunModel,
    RunStatus,
    SandboxModel,
    SandboxStatus,
    UserModel,
    utcnow,
)
from saas_agent.infra.retention import DataRetentionService
from saas_agent.main import create_app


async def _register_dev_and_login(
    client: httpx.AsyncClient, email: str, password: str = "StrongPass123!"
) -> tuple[str, dict[str, str]]:
    reg = await client.post(
        "/v1/platform/auth/register",
        json={"email": email, "password": password, "display_name": "Dev User"},
    )
    assert reg.status_code == 201, reg.text
    token = reg.json()["access_token"]
    user_id = reg.json()["user"]["id"]
    return user_id, {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_default_plans_non_restrictive_and_superadmin_patch(test_settings: Settings) -> None:
    app = create_app(test_settings)
    admin_hdrs = {"X-Platform-Admin-Key": test_settings.platform_admin_api_key or ""}
    async with LifespanManager(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            plans_resp = await client.get("/v1/billing/plans")
            assert plans_resp.status_code == 200
            by_slug = {p["slug"]: p for p in plans_resp.json()}
            assert {"free", "indie", "pro", "enterprise"} <= set(by_slug.keys())

            free_p = by_slug["free"]
            assert free_p["price_cents_monthly"] == 0
            assert free_p["monthly_credits_micros"] == 0
            assert free_p["max_apps"] == 0
            assert free_p["monthly_run_limit"] == 0
            assert free_p["retention_days"] == 0
            assert free_p["sandbox_minutes_monthly"] == 0
            assert free_p["features"]["sandbox"] is True
            assert free_p["features"]["routines"] is True

            assert by_slug["indie"]["price_cents_monthly"] == 1900
            assert by_slug["indie"]["monthly_credits_micros"] == 4_000_000
            assert by_slug["pro"]["price_cents_monthly"] == 4900
            assert by_slug["pro"]["monthly_credits_micros"] == 10_000_000
            assert by_slug["enterprise"]["price_cents_monthly"] == 29900
            assert by_slug["enterprise"]["monthly_credits_micros"] == 60_000_000

            # Regular developer cannot PATCH global plan
            _uid, dev_hdrs = await _register_dev_and_login(
                client, f"no-patch-{uuid.uuid4().hex[:8]}@example.com"
            )
            deny = await client.patch(
                "/v1/platform/plans/free",
                headers=dev_hdrs,
                json={"max_apps": 1},
            )
            assert deny.status_code in (401, 403)

            # Superadmin / Admin Key can tune plan quotas dynamically
            upd = await client.patch(
                "/v1/platform/plans/indie",
                headers=admin_hdrs,
                json={"max_apps": 5, "monthly_run_limit": 20000, "retention_days": 60},
            )
            assert upd.status_code == 200, upd.text
            assert upd.json()["max_apps"] == 5
            assert upd.json()["monthly_run_limit"] == 20000
            assert upd.json()["retention_days"] == 60


@pytest.mark.asyncio
async def test_developer_subscription_max_apps_and_monthly_run_limit(
    test_settings: Settings,
) -> None:
    app = create_app(test_settings)
    admin_hdrs = {"X-Platform-Admin-Key": test_settings.platform_admin_api_key or ""}
    async with LifespanManager(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # Create a custom capped plan for testing explicit limits (leaving default free untouched)
            plan_slug = f"capped-{uuid.uuid4().hex[:6]}"
            p_resp = await client.post(
                "/v1/platform/plans",
                headers=admin_hdrs,
                json={
                    "slug": plan_slug,
                    "name": "Capped Test Plan",
                    "price_cents_monthly": 0,
                    "monthly_credits_micros": 0,
                    "rpm_limit": 60,
                    "tpm_limit": 200_000,
                    "max_concurrent_runs": 10,
                    "storage_quota_bytes": 100 * 1024 * 1024,
                    "max_apps": 1,
                    "monthly_run_limit": 2,
                    "retention_days": 30,
                    "features": {"sandbox": False, "routines": False},
                },
            )
            assert p_resp.status_code == 201, p_resp.text

            _uid, dev_hdrs = await _register_dev_and_login(
                client, f"dev-sub-{uuid.uuid4().hex[:8]}@example.com"
            )
            app1 = await client.post(
                "/v1/apps",
                headers=dev_hdrs,
                json={"slug": f"dev-app1-{uuid.uuid4().hex[:6]}", "name": "App 1"},
            )
            assert app1.status_code == 201, app1.text
            app1_data = app1.json()
            app1_id = uuid.UUID(app1_data["app_id"])
            app1_hdrs = {"Authorization": f"Bearer {app1_data['access_token']}"}

            # Subscribe developer to capped plan
            sub = await client.post(
                "/v1/platform/billing/subscription",
                headers=dev_hdrs,
                json={"plan_slug": plan_slug},
            )
            assert sub.status_code == 200, sub.text
            assert sub.json()["scope"] == "developer"

            # max_apps=1 blocks 2nd app creation
            app2 = await client.post(
                "/v1/apps",
                headers=dev_hdrs,
                json={"slug": f"dev-app2-{uuid.uuid4().hex[:6]}", "name": "App 2"},
            )
            assert app2.status_code == 429

            # features.routines=False blocks routine creation
            agent = await client.post(
                "/v1/agents",
                headers=app1_hdrs,
                json={"slug": "rt-agent", "name": "RT Agent", "model_provider": "mock"},
            )
            assert agent.status_code == 201
            rt_resp = await client.post(
                "/v1/routines",
                headers=app1_hdrs,
                json={
                    "agent_id": agent.json()["id"],
                    "name": "Blocked Routine",
                    "prompt": "hi",
                    "cron_expression": "0 9 * * *",
                },
            )
            assert rt_resp.status_code == 403
            assert rt_resp.json()["error"]["code"] == "PLAN_FEATURE_DISABLED"

            # features.sandbox=False blocks sandbox creation check
            async with app.state.db_manager.session(app_id=app1_id) as db_session:
                with pytest.raises(PermissionDeniedError) as exc_info:
                    await check_sandbox_plan_and_wallet(
                        db_session,
                        app_id=app1_id,
                        used_byok=True,
                        settings=test_settings,
                    )
                assert exc_info.value.code == "PLAN_FEATURE_DISABLED"

            # monthly_run_limit=2 applies even when used_byok=True
            async with app.state.db_manager.session(app_id=app1_id) as db_session:
                aid = uuid.UUID(agent.json()["id"])
                uid = uuid.UUID(app1_data["default_user_id"])
                conv = ConversationModel(app_id=app1_id, user_id=uid, agent_id=aid, title="cap")
                db_session.add(conv)
                await db_session.flush()
                sess_id = f"cap-sess-{uuid.uuid4().hex[:8]}"
                db_session.add(
                    AdkSessionBindingModel(
                        app_id=app1_id,
                        user_id=uid,
                        conversation_id=conv.id,
                        agent_id=aid,
                        adk_app_name=f"app_{app1_id.hex}_a_{aid.hex}",
                        adk_user_id=f"app_{app1_id.hex}_u_{uid.hex}",
                        adk_session_id=sess_id,
                    )
                )
                await db_session.flush()
                for idx in range(2):
                    db_session.add(
                        RunModel(
                            app_id=app1_id,
                            user_id=uid,
                            conversation_id=conv.id,
                            agent_id=aid,
                            adk_session_id=sess_id,
                            status=RunStatus.COMPLETED.value,
                            finished_at=utcnow(),
                        )
                    )
                await db_session.flush()
                with pytest.raises(QuotaExceededError):
                    await app.state.rate_limiter.verify_run_quotas(
                        db_session,
                        app_id=app1_id,
                        user_id=uid,
                        used_byok=True,
                        settings=test_settings,
                    )

            # Usage quotas endpoint returns developer-level aggregates
            quotas = await client.get("/v1/platform/billing/usage-quotas", headers=dev_hdrs)
            assert quotas.status_code == 200, quotas.text
            q = quotas.json()
            assert q["apps_count"] == 1
            assert q["max_apps"] == 1
            assert q["monthly_run_limit"] == 2
            assert q["retention_days"] == 30


@pytest.mark.asyncio
async def test_e2b_byok_credential_probe_llm_exclusion_and_sandbox_metering(
    test_settings: Settings,
) -> None:
    strict_settings = test_settings.model_copy(
        update={
            "sandbox_e2b_cost_micros_per_minute": 2000,
            "developer_trial_credits_micros": 0,
        }
    )
    app = create_app(strict_settings)
    async with LifespanManager(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            _uid, dev_hdrs = await _register_dev_and_login(
                client, f"e2b-dev-{uuid.uuid4().hex[:8]}@example.com"
            )
            app_resp = await client.post(
                "/v1/apps",
                headers=dev_hdrs,
                json={"slug": f"e2b-app-{uuid.uuid4().hex[:6]}", "name": "E2B App"},
            )
            assert app_resp.status_code == 201
            app_data = app_resp.json()
            app_id = uuid.UUID(app_data["app_id"])
            user_id = uuid.UUID(app_data["default_user_id"])
            app_hdrs = {"Authorization": f"Bearer {app_data['access_token']}"}

            # 1. Upsert E2B BYOK key (encrypted) and verify list masks it
            up = await client.post(
                "/v1/credentials",
                headers=app_hdrs,
                json={"provider": "e2b", "api_key": "e2b_secret_key_1234567890"},
            )
            assert up.status_code == 201, up.text
            assert up.json()["provider"] == "e2b"
            assert "1234567890" not in up.json()["masked_api_key"]

            # 2. Verify /v1/credentials/probe calls E2B /sandboxes with X-API-Key
            mock_resp = MagicMock()
            mock_resp.is_success = True
            mock_resp.status_code = 200
            mock_resp.json.return_value = []
            with patch("saas_agent.api_gateway.routers.credentials.httpx.AsyncClient") as mock_cli:
                inst = AsyncMock()
                inst.get.return_value = mock_resp
                mock_cli.return_value.__aenter__.return_value = inst
                probe = await client.post(
                    "/v1/credentials/probe",
                    headers=app_hdrs,
                    json={"provider": "e2b"},
                )
            assert probe.status_code == 200, probe.text
            assert probe.json()["ok"] is True
            assert probe.json()["probe_url"] == "https://api.e2b.dev/sandboxes"
            called_headers = inst.get.call_args.kwargs["headers"]
            assert called_headers["X-API-Key"] == "e2b_secret_key_1234567890"

            # 3. Verify e2b BYOK key is NEVER picked up as an LLM fallback credential
            fake_agent = AgentModel(
                id=uuid.uuid4(),
                app_id=app_id,
                slug="llm-check",
                name="LLM Check",
                model_provider="openai_native",
                model_name="gpt-4o-mini",
            )
            async with app.state.db_manager.session(app_id=app_id) as db_session:
                fb_agent, fb_key, _fb_base = (
                    await app.state.coordinator._apply_primary_byok_fallback_if_needed(
                        db_session,
                        app_id=app_id,
                        agent_model=fake_agent,
                        root_key=None,
                        root_base=None,
                    )
                )
                assert fb_agent.model_provider == "openai_native"
                assert fb_key is None

            # 4. SandboxManager resolves E2B BYOK key (used_byok=True) and skips wallet precheck
            async with app.state.db_manager.session(app_id=app_id) as db_session:
                resolved_key, used_byok = await app.state.sandbox_manager._resolve_e2b_api_key(
                    db_session, app_id=app_id
                )
                assert resolved_key == "e2b_secret_key_1234567890"
                assert used_byok is True
                # $0 wallet still passes when used_byok=True
                await check_sandbox_plan_and_wallet(
                    db_session,
                    app_id=app_id,
                    used_byok=True,
                    settings=strict_settings,
                )
                # Platform-managed E2B (used_byok=False) fails loudly with 402 DEVELOPER_WALLET_EXHAUSTED
                with pytest.raises(PaymentRequiredError) as pay_exc:
                    await check_sandbox_plan_and_wallet(
                        db_session,
                        app_id=app_id,
                        used_byok=False,
                        settings=strict_settings,
                    )
                assert pay_exc.value.code == "DEVELOPER_WALLET_EXHAUSTED"

            # 5. Idempotent metering: BYOK sandbox charges $0, platform sandbox charges ceil(min)*rate
            now = utcnow()
            async with app.state.db_manager.session(app_id=app_id) as db_session:
                s_byok = SandboxModel(
                    app_id=app_id,
                    user_id=user_id,
                    adk_session_id="sess-byok-1",
                    scope="session",
                    env_key="default",
                    backend_type="e2b",
                    status=SandboxStatus.ACTIVE.value,
                    ttl_seconds=600,
                    expires_at=now + timedelta(minutes=10),
                    used_byok=True,
                    created_at=now - timedelta(seconds=125),
                )
                s_plat = SandboxModel(
                    app_id=app_id,
                    user_id=user_id,
                    adk_session_id="sess-plat-1",
                    scope="session",
                    env_key="default",
                    backend_type="e2b",
                    status=SandboxStatus.ACTIVE.value,
                    ttl_seconds=600,
                    expires_at=now + timedelta(minutes=10),
                    used_byok=False,
                    created_at=now - timedelta(seconds=125),  # 125s -> ceil = 3 min -> 6000 micros
                )
                db_session.add_all([s_byok, s_plat])
                await db_session.flush()

                sec1, cost1 = await settle_sandbox_usage(
                    db_session, sandbox_row=s_byok, closed_at=now, settings=strict_settings
                )
                assert sec1 >= 120
                assert cost1 == 0

                sec2, cost2 = await settle_sandbox_usage(
                    db_session, sandbox_row=s_plat, closed_at=now, settings=strict_settings
                )
                assert sec2 >= 120
                assert cost2 == 6000

                # Second call is idempotent
                sec2_dup, cost2_dup = await settle_sandbox_usage(
                    db_session, sandbox_row=s_plat, closed_at=now + timedelta(minutes=5), settings=strict_settings
                )
                assert sec2_dup == sec2
                assert cost2_dup == cost2


@pytest.mark.asyncio
async def test_data_retention_respects_per_plan_retention_days(test_settings: Settings) -> None:
    app = create_app(test_settings)
    admin_hdrs = {"X-Platform-Admin-Key": test_settings.platform_admin_api_key or ""}
    async with LifespanManager(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            short_plan_slug = f"ret10-{uuid.uuid4().hex[:6]}"
            await client.post(
                "/v1/platform/plans",
                headers=admin_hdrs,
                json={
                    "slug": short_plan_slug,
                    "name": "Short Retention",
                    "price_cents_monthly": 0,
                    "retention_days": 10,
                },
            )
            _u1, h1 = await _register_dev_and_login(
                client, f"ret-short-{uuid.uuid4().hex[:8]}@example.com"
            )
            a1 = (
                await client.post(
                    "/v1/apps",
                    headers=h1,
                    json={"slug": f"ret-a1-{uuid.uuid4().hex[:6]}", "name": "Short Ret App"},
                )
            ).json()
            await client.post(
                "/v1/platform/billing/subscription",
                headers=h1,
                json={"plan_slug": short_plan_slug},
            )
            _u2, h2 = await _register_dev_and_login(
                client, f"ret-def-{uuid.uuid4().hex[:8]}@example.com"
            )
            a2 = (
                await client.post(
                    "/v1/apps",
                    headers=h2,
                    json={"slug": f"ret-a2-{uuid.uuid4().hex[:6]}", "name": "Default Ret App"},
                )
            ).json()

            old_ts = utcnow() - timedelta(days=20)
            ev_ids: list[uuid.UUID] = []
            for a in (a1, a2):
                aid = uuid.UUID(a["app_id"])
                uid = uuid.UUID(a["default_user_id"])
                async with app.state.db_manager.session(app_id=aid) as db_session:
                    ag = AgentModel(
                        app_id=aid, slug="ret-bot", name="Ret Bot", model_provider="mock"
                    )
                    db_session.add(ag)
                    await db_session.flush()
                    conv = ConversationModel(app_id=aid, user_id=uid, agent_id=ag.id, title="t")
                    db_session.add(conv)
                    await db_session.flush()
                    sess_id = f"ret-sess-{uuid.uuid4().hex[:8]}"
                    db_session.add(
                        AdkSessionBindingModel(
                            app_id=aid,
                            user_id=uid,
                            conversation_id=conv.id,
                            agent_id=ag.id,
                            adk_app_name=f"app_{aid.hex}_a_{ag.id.hex}",
                            adk_user_id=f"app_{aid.hex}_u_{uid.hex}",
                            adk_session_id=sess_id,
                        )
                    )
                    await db_session.flush()
                    run = RunModel(
                        app_id=aid,
                        user_id=uid,
                        conversation_id=conv.id,
                        agent_id=ag.id,
                        adk_session_id=sess_id,
                        status=RunStatus.COMPLETED.value,
                        finished_at=old_ts,
                        created_at=old_ts,
                    )
                    db_session.add(run)
                    await db_session.flush()
                    ev = RunEventModel(
                        app_id=aid,
                        conversation_id=conv.id,
                        run_id=run.id,
                        seq=1,
                        event_type="RUN_STARTED",
                        payload={},
                        created_at=old_ts,
                    )
                    db_session.add(ev)
                    await db_session.flush()
                    ev_ids.append(ev.id)

            svc = DataRetentionService(app.state.db_manager, run_event_retention_days=90)
            counts = await svc.prune_expired_records()
            assert counts["run_events"] >= 1

            async with app.state.db_manager.session(system=True) as db_session:
                ev1_after = await db_session.scalar(
                    select(RunEventModel.id).where(RunEventModel.id == ev_ids[0])
                )
                ev2_after = await db_session.scalar(
                    select(RunEventModel.id).where(RunEventModel.id == ev_ids[1])
                )
                assert ev1_after is None  # 20d > 10d retention
                assert ev2_after is not None  # 20d < 90d default retention


@pytest.mark.asyncio
async def test_plan_subscription_and_renewal_credit_price_plus_bonus(
    test_settings: Settings,
) -> None:
    """Developer subscription and admin app renewal both credit `plan_price + extra_bonus`."""
    strict_settings = test_settings.model_copy(
        update={
            "developer_trial_credits_micros": 0,
            "platform_superadmin_email": "plan-grant-root@example.com",
            "platform_superadmin_password": "RootPassword!123",
        }
    )
    app = create_app(strict_settings)
    admin_hdrs = {"X-Platform-Admin-Key": strict_settings.platform_admin_api_key or ""}
    async with LifespanManager(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # Paid plan with 0 extra bonus must still credit its full plan price ($10.00)
            zero_bonus_slug = f"price-only-{uuid.uuid4().hex[:6]}"
            p_resp = await client.post(
                "/v1/platform/plans",
                headers=admin_hdrs,
                json={
                    "slug": zero_bonus_slug,
                    "name": "Price Only Plan",
                    "price_cents_monthly": 1000,
                    "monthly_credits_micros": 0,
                    "rpm_limit": 60,
                    "tpm_limit": 200_000,
                    "max_concurrent_runs": 10,
                    "storage_quota_bytes": 100 * 1024 * 1024,
                },
            )
            assert p_resp.status_code == 201, p_resp.text

            _uid, dev_hdrs = await _register_dev_and_login(
                client, f"plan-grant-{uuid.uuid4().hex[:8]}@example.com"
            )
            app_resp = await client.post(
                "/v1/apps",
                headers=dev_hdrs,
                json={"slug": f"pg-app-{uuid.uuid4().hex[:6]}", "name": "PG App"},
            )
            assert app_resp.status_code == 201, app_resp.text
            app_data = app_resp.json()
            app_id = app_data["app_id"]
            app_hdrs = {"Authorization": f"Bearer {app_data['access_token']}"}

            # 1. Developer subscribes to paid plan with 0 bonus -> receives $10.00 (10_000_000 micros)
            sub_zero = await client.post(
                "/v1/platform/billing/subscription",
                headers=dev_hdrs,
                json={"plan_slug": zero_bonus_slug},
            )
            assert sub_zero.status_code == 200, sub_zero.text
            w1 = (await client.get("/v1/platform/billing/wallet", headers=dev_hdrs)).json()
            assert w1["balance_micros"] == 10_000_000

            # 2. Developer upgrades to indie ($19 + $4 = $23) -> balance becomes $33.00
            sub_indie = await client.post(
                "/v1/platform/billing/subscription",
                headers=dev_hdrs,
                json={"plan_slug": "indie"},
            )
            assert sub_indie.status_code == 200, sub_indie.text
            w2 = (await client.get("/v1/platform/billing/wallet", headers=dev_hdrs)).json()
            assert w2["balance_micros"] == 33_000_000

            # 3. Admin renews/re-applies indie on the app -> adds another $23.00 -> balance becomes $56.00
            renew_indie = await client.post(
                f"/v1/platform/apps/{app_id}/subscription",
                headers=admin_hdrs,
                json={"plan_slug": "indie", "enforce_balance": True},
            )
            assert renew_indie.status_code == 200, renew_indie.text
            w3 = (await client.get("/v1/billing/wallet", headers=app_hdrs)).json()
            assert w3["balance_micros"] == 56_000_000

            ledger = (await client.get("/v1/billing/ledger", headers=app_hdrs)).json()
            grants = [e for e in ledger if e["entry_type"] == "grant"]
            assert [g["amount_micros"] for g in grants[:3]] == [
                23_000_000,
                23_000_000,
                10_000_000,
            ]
