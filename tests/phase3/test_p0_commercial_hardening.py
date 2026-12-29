"""P0 Security, Quotas, Idempotency, and PostgreSQL RLS Verification."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import uuid

from asgi_lifespan import LifespanManager
import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from saas_agent.config import Settings
from saas_agent.infra.database import ALL_RLS_TABLES
from saas_agent.main import create_app


@pytest.mark.asyncio
async def test_p0_app_bootstrap_requires_platform_admin_key(
    test_settings: Settings,
    app_client,
) -> None:
    """Verify POST /v1/apps is disabled when unconfigured and requires X-Platform-Admin-Key when configured."""
    app, client = app_client

    # 1. Missing X-Platform-Admin-Key header -> 401 Unauthorized
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as anon_client:
        no_key_resp = await anon_client.post(
            "/v1/apps",
            json={"slug": "unauth-app", "name": "Unauth"},
        )
        assert no_key_resp.status_code == 401

        wrong_key_resp = await anon_client.post(
            "/v1/apps",
            headers={"X-Platform-Admin-Key": "wrong-platform-key"},
            json={"slug": "unauth-app", "name": "Unauth"},
        )
        assert wrong_key_resp.status_code == 401

    # 2. Valid X-Platform-Admin-Key (configured on app_client) -> 201 Created
    ok_resp = await client.post(
        "/v1/apps",
        json={"slug": "authorized-app", "name": "Authorized"},
    )
    assert ok_resp.status_code == 201

    # 3. When platform_admin_api_key is None -> 403 Forbidden (disabled by default)
    disabled_settings = test_settings.model_copy(update={"platform_admin_api_key": None})
    disabled_app = create_app(disabled_settings)
    async with LifespanManager(disabled_app):
        disabled_transport = httpx.ASGITransport(app=disabled_app)
        async with httpx.AsyncClient(
            transport=disabled_transport, base_url="http://testserver"
        ) as disabled_client:
            disabled_resp = await disabled_client.post(
                "/v1/apps",
                headers={"X-Platform-Admin-Key": "any-key"},
                json={"slug": "disabled-app", "name": "Disabled"},
            )
            assert disabled_resp.status_code == 403


def test_p0_production_rejects_default_or_weak_secrets() -> None:
    """Verify Settings refuses published default secrets or short secrets when environment=production."""
    strong_jwt = "prod_jwt_secret_" + "x" * 32
    strong_master = "prod_master_key_" + "y" * 32
    strong_platform = "prod_platform_key_" + "z" * 32

    # Default jwt_secret_key in production -> ValueError
    with pytest.raises(ValueError, match="SAAS_AGENT_JWT_SECRET_KEY"):
        Settings(
            environment="production",
            master_encryption_key=strong_master,
        )

    # Default master_encryption_key in production -> ValueError
    with pytest.raises(ValueError, match="SAAS_AGENT_MASTER_ENCRYPTION_KEY"):
        Settings(
            environment="production",
            jwt_secret_key=strong_jwt,
        )

    # Published docker-compose fallback secret in production -> ValueError
    with pytest.raises(ValueError, match="SAAS_AGENT_JWT_SECRET_KEY"):
        Settings(
            environment="production",
            jwt_secret_key="prod-docker-multi-tenant-jwt-secret-key-2026",
            master_encryption_key=strong_master,
        )

    # Short (<32 chars) secret in production -> ValueError
    with pytest.raises(ValueError, match="at least 32 characters"):
        Settings(
            environment="production",
            jwt_secret_key="too-short-secret",
            master_encryption_key=strong_master,
        )

    # Short platform_admin_api_key in production -> ValueError
    with pytest.raises(ValueError, match="SAAS_AGENT_PLATFORM_ADMIN_API_KEY"):
        Settings(
            environment="production",
            jwt_secret_key=strong_jwt,
            master_encryption_key=strong_master,
            platform_admin_api_key="short-key",
        )

    # Strong secrets in production -> succeeds
    prod_cfg = Settings(
        environment="production",
        jwt_secret_key=strong_jwt,
        master_encryption_key=strong_master,
        platform_admin_api_key=strong_platform,
    )
    assert prod_cfg.is_production is True


@pytest.mark.asyncio
async def test_p0_tpm_rate_limit_enforcement(app_client) -> None:
    """Verify per-app tpm_limit blocks new Runs once trailing 60-second token usage reaches tpm_limit."""
    app, client = app_client

    t = (
        await client.post(
            "/v1/apps",
            json={
                "slug": "tpm-quota-a",
                "name": "TPM Quota App",
                "rpm_limit": 100,
                "tpm_limit": 30,
            },
        )
    ).json()
    headers = {"Authorization": f"Bearer {t['access_token']}"}
    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={"slug": "tpm-bot", "name": "TPM Bot"},
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"]},
        )
    ).json()

    # Run #1 consumes >30 tokens and completes
    r1 = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json={"message": "Consume initial token budget"},
    )
    assert r1.status_code == 200

    for _ in range(20):
        summary = (await client.get("/v1/usage/summary", headers=headers)).json()
        if summary["total_tokens"] >= 30:
            break
        await asyncio.sleep(0.05)

    # Run #2 exceeds tpm_limit=30 -> 429 QUOTA_EXCEEDED
    r2 = await client.post(
        f"/v1/conversations/{conv['id']}/runs",
        headers=headers,
        json={"message": "Second run should hit TPM quota"},
    )
    assert r2.status_code == 429
    assert r2.json()["error"]["code"] == "QUOTA_EXCEEDED"
    assert "TPM limit" in r2.json()["error"]["message"]

    # Even if Redis volatile cache is flushed, PostgreSQL usage_records trailing window still enforces TPM
    await app.state.redis_manager.client.flushdb()
    r3 = await client.post(
        f"/v1/conversations/{conv['id']}/runs",
        headers=headers,
        json={"message": "Third run still blocked by PostgreSQL usage_records TPM window"},
    )
    assert r3.status_code == 429
    assert "TPM limit" in r3.json()["error"]["message"]


@pytest.mark.asyncio
async def test_p0_user_and_api_key_lifecycle_and_guard(app_client) -> None:
    """Verify user & API key listing, rotation, revocation, expiration, disablement, and app-client guard."""
    _app, client = app_client

    ta = (
        await client.post(
            "/v1/apps",
            json={"slug": "lifecycle-a", "name": "Lifecycle A"},
        )
    ).json()
    tb = (
        await client.post(
            "/v1/apps",
            json={"slug": "lifecycle-b", "name": "Lifecycle B"},
        )
    ).json()
    app_headers = {"X-API-Key": ta["api_key"]}

    # Create an end user
    user_resp = await client.post(
        "/v1/apps/users",
        headers=app_headers,
        json={
            "external_sub": "member-01",
            "display_name": "Member One",
            "email": "member1@example.com",
        },
    )
    assert user_resp.status_code == 201
    end_user = user_resp.json()
    user_headers = {"Authorization": f"Bearer {end_user['access_token']}"}

    # End-user JWT cannot access app management endpoints
    assert (await client.get("/v1/apps/users", headers=user_headers)).status_code == 403
    assert (await client.get("/v1/apps/api-keys", headers=user_headers)).status_code == 403

    # App client lists users
    users_list = (await client.get("/v1/apps/users", headers=app_headers)).json()
    assert len(users_list) == 2

    # App client disables user -> user's JWT immediately stops working
    disable_resp = await client.patch(
        f"/v1/apps/users/{end_user['id']}",
        headers=app_headers,
        json={"status": "disabled"},
    )
    assert disable_resp.status_code == 200
    assert disable_resp.json()["status"] == "disabled"
    assert (await client.get("/v1/apps/me", headers=user_headers)).status_code == 403

    # Re-enable user -> JWT works again
    enable_resp = await client.patch(
        f"/v1/apps/users/{end_user['id']}",
        headers=app_headers,
        json={"status": "active"},
    )
    assert enable_resp.status_code == 200
    assert (await client.get("/v1/apps/me", headers=user_headers)).status_code == 200

    # Creating API key bound to another app's user is rejected (404)
    cross_key_resp = await client.post(
        "/v1/apps/api-keys",
        headers=app_headers,
        json={"name": "Cross App Key", "default_user_id": tb["default_user_id"]},
    )
    assert cross_key_resp.status_code == 404

    # Creating API key with past expires_at is rejected (400)
    past_expiry = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    past_key_resp = await client.post(
        "/v1/apps/api-keys",
        headers=app_headers,
        json={"name": "Expired Key", "expires_at": past_expiry},
    )
    assert past_key_resp.status_code == 400

    # Create a valid API key with future expires_at
    future_expiry = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
    created_key = (
        await client.post(
            "/v1/apps/api-keys",
            headers=app_headers,
            json={"name": "Service Key V1", "expires_at": future_expiry},
        )
    ).json()
    raw_v1 = created_key["raw_api_key"]
    key_id = created_key["id"]

    # List API keys -> raw_api_key is never exposed in list responses
    key_list = (await client.get("/v1/apps/api-keys", headers=app_headers)).json()
    assert len(key_list) >= 2
    assert all("raw_api_key" not in item for item in key_list)

    # Rotate API key -> old secret fails (401), new secret succeeds (200)
    rotated_resp = await client.post(
        f"/v1/apps/api-keys/{key_id}/rotate",
        headers=app_headers,
    )
    assert rotated_resp.status_code == 201
    rotated_key = rotated_resp.json()
    raw_v2 = rotated_key["raw_api_key"]
    assert raw_v2 != raw_v1

    assert (
        await client.get("/v1/apps/me", headers={"X-API-Key": raw_v1})
    ).status_code == 401
    assert (
        await client.get("/v1/apps/me", headers={"X-API-Key": raw_v2})
    ).status_code == 200

    # Rotating an already-revoked key fails with 409
    assert (
        await client.post(
            f"/v1/apps/api-keys/{key_id}/rotate",
            headers=app_headers,
        )
    ).status_code == 409

    # Revoke rotated key -> 204, and key stops working immediately
    del_resp = await client.delete(
        f"/v1/apps/api-keys/{rotated_key['id']}",
        headers=app_headers,
    )
    assert del_resp.status_code == 204
    assert (
        await client.get("/v1/apps/me", headers={"X-API-Key": raw_v2})
    ).status_code == 401


@pytest.mark.asyncio
async def test_p0_run_idempotency_key_deduplication_and_conflict(app_client) -> None:
    """Verify Idempotency-Key deduplicates Run creation without extra quota consumption and rejects payload mismatch."""
    _app, client = app_client

    t = (
        await client.post(
            "/v1/apps",
            json={"slug": "idem-app", "name": "Idem App", "rpm_limit": 2},
        )
    ).json()
    headers = {"Authorization": f"Bearer {t['access_token']}"}
    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={"slug": "idem-agent", "name": "Idem Agent"},
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"]},
        )
    ).json()

    idem_headers = {**headers, "Idempotency-Key": "req-idem-001"}
    r1 = await client.post(
        f"/v1/conversations/{conv['id']}/runs",
        headers=idem_headers,
        json={"message": "Hello idempotent world"},
    )
    assert r1.status_code == 202
    run1_id = r1.json()["id"]
    assert r1.json()["idempotency_key"] == "req-idem-001"

    # Retry with same Idempotency-Key and identical payload -> returns same Run ID (no extra RPM consumed)
    r2 = await client.post(
        f"/v1/conversations/{conv['id']}/runs",
        headers=idem_headers,
        json={"message": "Hello idempotent world"},
    )
    assert r2.status_code == 202
    assert r2.json()["id"] == run1_id

    # Reusing the same Idempotency-Key with a different payload -> 409 Conflict
    r_conflict = await client.post(
        f"/v1/conversations/{conv['id']}/runs",
        headers=idem_headers,
        json={"message": "Different payload with same key"},
    )
    assert r_conflict.status_code == 409
    assert r_conflict.json()["error"]["code"] == "CONFLICT"


@pytest.mark.asyncio
async def test_p0_postgresql_rls_enforced_at_database_engine_level(app_client) -> None:
    """Verify PostgreSQL Row-Level Security policies are active and enforce app isolation on raw SQL."""
    app, client = app_client
    db_manager = app.state.db_manager

    ta = (
        await client.post(
            "/v1/apps",
            json={"slug": "rls-alpha", "name": "RLS Alpha"},
        )
    ).json()
    tb = (
        await client.post(
            "/v1/apps",
            json={"slug": "rls-beta", "name": "RLS Beta"},
        )
    ).json()

    await client.post(
        "/v1/agents",
        headers={"Authorization": f"Bearer {ta['access_token']}"},
        json={"slug": "alpha-only-agent", "name": "Alpha Only"},
    )
    await client.post(
        "/v1/agents",
        headers={"Authorization": f"Bearer {tb['access_token']}"},
        json={"slug": "beta-only-agent", "name": "Beta Only"},
    )

    aid_a = uuid.UUID(ta["app_id"])
    aid_b = uuid.UUID(tb["app_id"])

    # 1. Verify pg_class has relrowsecurity=true and relforcerowsecurity=true on all 14 business tables
    async with db_manager.session(system=True) as sys_sess:
        for table_name in ALL_RLS_TABLES:
            row = (
                await sys_sess.execute(
                    text(
                        "SELECT relrowsecurity, relforcerowsecurity "
                        "FROM pg_class WHERE relname = :tname"
                    ),
                    {"tname": table_name},
                )
            ).one()
            assert row[0] is True, f"RLS not enabled on {table_name}"
            assert row[1] is True, f"FORCE RLS not enabled on {table_name}"

    # 2. Unfiltered SELECT inside App A session only sees App A rows
    async with db_manager.session(app_id=aid_a) as sess_a:
        visible_apps = (
            await sess_a.scalars(text("SELECT id FROM apps"))
        ).all()
        assert visible_apps == [aid_a]

        visible_agent_slugs = (
            await sess_a.scalars(text("SELECT slug FROM agents"))
        ).all()
        assert visible_agent_slugs == ["alpha-only-agent"]

    # 3. Attempting to INSERT a row for App B inside App A's session is rejected by PostgreSQL RLS
    with pytest.raises(DBAPIError, match="row-level security policy"):
        async with db_manager.session(app_id=aid_a) as sess_a:
            await sess_a.execute(
                text(
                    "INSERT INTO agents (id, app_id, slug, name, template_type, "
                    "system_instruction, model_provider, model_name, config, "
                    "enabled_tools, mcp_servers, skills, plugins, memory_enabled, version, is_active) "
                    "VALUES (:id, :aid, 'spoof', 'Spoof', 'llm_agent', '', 'mock', 'mock', "
                    "'{}'::jsonb, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb, true, 1, true)"
                ),
                {"id": uuid.uuid4(), "aid": aid_b},
            )

    # 4. Unscoped session() without app_id or system=True fails closed (0 rows visible)
    async with db_manager.session() as unscoped_sess:
        count = await unscoped_sess.scalar(text("SELECT count(*) FROM agents"))
        assert count == 0
