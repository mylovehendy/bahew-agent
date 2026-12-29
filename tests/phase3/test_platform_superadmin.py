"""Regression tests for Platform Superadmin bootstrap, global visibility, and user management."""

from __future__ import annotations

import os
import uuid

from asgi_lifespan import LifespanManager
import httpx
import pytest
from sqlalchemy import text

from saas_agent.config import Settings
from saas_agent.main import create_app, ensure_platform_superadmin, init_database_schemas


@pytest.mark.asyncio
async def test_superadmin_bootstrap_global_management_and_developer_isolation(
    test_settings: Settings,
) -> None:
    """Verify configured superadmin can manage all Apps, Runs, Plans, Media, and Platform Users."""
    cfg = test_settings.model_copy(
        update={
            "platform_superadmin_email": "SuperAdmin@Example.com",
            "platform_superadmin_password": "SuperSecretPassword!2026",
            "platform_superadmin_display_name": "Root Operator",
        }
    )
    app = create_app(cfg)
    async with LifespanManager(app):
        db_manager = app.state.db_manager
        redis_manager = app.state.redis_manager
        await redis_manager.client.flushdb()
        await init_database_schemas(db_manager)
        async with db_manager.engine.begin() as conn:
            await conn.execute(
                text("TRUNCATE TABLE refresh_tokens, apps, platform_users, plans CASCADE")
            )
        # Re-run bootstrap after TRUNCATE (idempotent startup sync)
        await ensure_platform_superadmin(db_manager, cfg)
        await ensure_platform_superadmin(db_manager, cfg)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            # 1. Superadmin login succeeds with normalized email
            sa_login = await client.post(
                "/v1/platform/auth/login",
                json={
                    "email": "superadmin@example.com",
                    "password": "SuperSecretPassword!2026",
                },
            )
            assert sa_login.status_code == 200, sa_login.text
            sa_data = sa_login.json()
            assert sa_data["user"]["role"] == "superadmin"
            assert sa_data["user"]["email_verified"] is True
            sa_headers = {"Authorization": f"Bearer {sa_data['access_token']}"}
            sa_user_id = sa_data["user"]["id"]

            # 2. Register two regular developers (role must remain 'developer')
            dev_a = (
                await client.post(
                    "/v1/platform/auth/register",
                    json={
                        "email": f"dev-a-{uuid.uuid4().hex[:6]}@example.com",
                        "password": "DevPassword!123",
                        "display_name": "Dev A",
                    },
                )
            ).json()
            dev_b = (
                await client.post(
                    "/v1/platform/auth/register",
                    json={
                        "email": f"dev-b-{uuid.uuid4().hex[:6]}@example.com",
                        "password": "DevPassword!123",
                        "display_name": "Dev B",
                    },
                )
            ).json()
            assert dev_a["user"]["role"] == "developer"
            dev_a_headers = {"Authorization": f"Bearer {dev_a['access_token']}"}
            dev_b_headers = {"Authorization": f"Bearer {dev_b['access_token']}"}

            # 3. Create Apps across Dev A, Dev B, and ownerless admin-key bootstrap
            app_a = (
                await client.post(
                    "/v1/apps",
                    headers=dev_a_headers,
                    json={"slug": "sa-test-app-a", "name": "Dev A App"},
                )
            ).json()
            app_b = (
                await client.post(
                    "/v1/apps",
                    headers=dev_b_headers,
                    json={"slug": "sa-test-app-b", "name": "Dev B App"},
                )
            ).json()
            app_admin = (
                await client.post(
                    "/v1/apps",
                    headers={"X-Platform-Admin-Key": cfg.platform_admin_api_key or ""},
                    json={"slug": "sa-test-app-boot", "name": "Bootstrap App"},
                )
            ).json()

            # Regular developer only sees own app and cannot access superadmin endpoints
            dev_a_apps = (await client.get("/v1/apps", headers=dev_a_headers)).json()
            assert [a["id"] for a in dev_a_apps] == [app_a["app_id"]]
            assert (
                await client.get("/v1/platform/admin/users", headers=dev_a_headers)
            ).status_code in (401, 403)
            assert (
                await client.post(
                    "/v1/platform/plans",
                    headers=dev_a_headers,
                    json={
                        "slug": "dev-unauth-plan",
                        "name": "No Access",
                        "price_cents_monthly": 0,
                        "monthly_credits_micros": 0,
                    },
                )
            ).status_code in (401, 403)

            # 4. Superadmin sees ALL 3 Apps with owner_email metadata
            all_apps = (await client.get("/v1/apps", headers=sa_headers)).json()
            all_app_ids = {a["id"] for a in all_apps}
            assert {app_a["app_id"], app_b["app_id"], app_admin["app_id"]} <= all_app_ids
            by_id = {a["id"]: a for a in all_apps}
            assert by_id[app_a["app_id"]]["owner_email"] == dev_a["user"]["email"]
            assert by_id[app_admin["app_id"]]["owner_email"] is None

            # 5. Superadmin can inspect, update, and mint management tokens for ANY App
            patch_b = await client.patch(
                f"/v1/apps/{app_b['app_id']}",
                headers=sa_headers,
                json={"name": "Dev B App (Managed)"},
            )
            assert patch_b.status_code == 200
            assert patch_b.json()["name"] == "Dev B App (Managed)"

            tok_b = await client.post(
                f"/v1/apps/{app_b['app_id']}/token",
                headers=sa_headers,
                json={"expires_in_minutes": 30},
            )
            assert tok_b.status_code == 200
            assert tok_b.json()["app_id"] == app_b["app_id"]

            # 6. Superadmin dashboard aggregates ALL Apps across all owners
            overview = (
                await client.get("/v1/platform/dashboard/overview", headers=sa_headers)
            ).json()
            assert overview["is_superadmin"] is True
            assert overview["apps_count"] >= 3
            assert overview["platform_users_count"] >= 3

            analytics_b = await client.get(
                f"/v1/platform/dashboard/apps/{app_b['app_id']}/analytics",
                headers=sa_headers,
            )
            assert analytics_b.status_code == 200

            # 7. Superadmin JWT authorizes /v1/platform/plans and /v1/platform/media/* without X-Platform-Admin-Key
            plan_resp = await client.post(
                "/v1/platform/plans",
                headers=sa_headers,
                json={
                    "slug": f"sa-plan-{uuid.uuid4().hex[:6]}",
                    "name": "Superadmin Plan",
                    "price_cents_monthly": 2900,
                    "monthly_credits_micros": 25_000_000,
                },
            )
            assert plan_resp.status_code == 201, plan_resp.text
            media_models = await client.get(
                "/v1/platform/media/models", headers=sa_headers
            )
            assert media_models.status_code == 200

            # 8. Superadmin can list and manage Platform Users (and cannot self-disable or self-demote)
            users_list = (
                await client.get("/v1/platform/admin/users", headers=sa_headers)
            ).json()
            assert len(users_list) >= 3
            assert (
                await client.patch(
                    f"/v1/platform/admin/users/{sa_user_id}",
                    headers=sa_headers,
                    json={"status": "disabled"},
                )
            ).status_code == 400
            assert (
                await client.patch(
                    f"/v1/platform/admin/users/{sa_user_id}",
                    headers=sa_headers,
                    json={"role": "developer"},
                )
            ).status_code == 400

            disable_b = await client.patch(
                f"/v1/platform/admin/users/{dev_b['user']['id']}",
                headers=sa_headers,
                json={"status": "disabled"},
            )
            assert disable_b.status_code == 200
            assert disable_b.json()["status"] == "disabled"
            assert (
                await client.get("/v1/apps", headers=dev_b_headers)
            ).status_code == 403


def test_production_rejects_weak_superadmin_password() -> None:
    """Production must reject short or known-insecure superadmin passwords."""
    db_url = os.getenv(
        "SAAS_AGENT_TEST_DATABASE_URL",
        "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/saasagent_test",
    )
    with pytest.raises(ValueError, match="SAAS_AGENT_PLATFORM_SUPERADMIN_PASSWORD"):
        Settings(
            environment="production",
            allow_mock_model_fallback=False,
            database_url=db_url,
            jwt_secret_key="a" * 40,
            master_encryption_key="b" * 40,
            platform_superadmin_email="admin@example.com",
            platform_superadmin_password="short",
        )
