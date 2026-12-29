"""Regression tests for Phase P0-B: Platform User Auth, Multi-App Management, Dual-Auth Separation, and Runtime Refresh/Logout."""

from __future__ import annotations

import uuid

import httpx
import pytest


@pytest.mark.asyncio
async def test_p0b_platform_auth_lifecycle_and_token_separation(app_client) -> None:
    """Verify platform register, verify-email, login, refresh reuse detection, password reset, logout, and dual-plane isolation."""
    app, client = app_client
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as anon_client:
        # 1. Register Platform User
        reg_resp = await anon_client.post(
            "/v1/platform/auth/register",
            json={
                "email": "Dev.Alice@Example.com",
                "password": "StrongPassword!2026",
                "display_name": "Developer Alice",
            },
        )
        assert reg_resp.status_code == 201, reg_resp.text
        reg_data = reg_resp.json()
        assert reg_data["user"]["email"] == "dev.alice@example.com"
        assert reg_data["user"]["email_verified"] is False
        assert reg_data["verification_token"]

        plat_headers = {"Authorization": f"Bearer {reg_data['access_token']}"}

        # Platform JWT cannot be used on runtime endpoints
        assert (await anon_client.get("/v1/apps/me", headers=plat_headers)).status_code == 401
        assert (await anon_client.get("/v1/users/me", headers=plat_headers)).status_code == 401
        assert (await anon_client.get("/v1/agents", headers=plat_headers)).status_code == 401

        # 2. Verify email
        ver_resp = await anon_client.post(
            "/v1/platform/auth/verify-email",
            json={"token": reg_data["verification_token"]},
        )
        assert ver_resp.status_code == 200
        assert ver_resp.json()["email_verified"] is True

        # 3. Login with email + password
        bad_login = await anon_client.post(
            "/v1/platform/auth/login",
            json={"email": "dev.alice@example.com", "password": "wrong-password"},
        )
        assert bad_login.status_code == 401

        login_resp = await anon_client.post(
            "/v1/platform/auth/login",
            json={"email": "dev.alice@example.com", "password": "StrongPassword!2026"},
        )
        assert login_resp.status_code == 200
        rt1 = login_resp.json()["refresh_token"]

        # 4. Rotate refresh token -> rt1 becomes invalid, and reusing rt1 revokes rt2 too
        ref_resp = await anon_client.post(
            "/v1/platform/auth/refresh",
            json={"refresh_token": rt1},
        )
        assert ref_resp.status_code == 200
        rt2 = ref_resp.json()["refresh_token"]
        assert rt2 != rt1

        # Reusing rt1 triggers family revocation -> 401 for rt1 AND subsequently rt2
        assert (
            await anon_client.post(
                "/v1/platform/auth/refresh", json={"refresh_token": rt1}
            )
        ).status_code == 401
        assert (
            await anon_client.post(
                "/v1/platform/auth/refresh", json={"refresh_token": rt2}
            )
        ).status_code == 401

        # 5. Password reset request & confirm
        reset_req = await anon_client.post(
            "/v1/platform/auth/password-reset/request",
            json={"email": "dev.alice@example.com"},
        )
        assert reset_req.status_code == 202
        reset_tok = reset_req.json()["reset_token"]
        assert reset_tok

        reset_conf = await anon_client.post(
            "/v1/platform/auth/password-reset/confirm",
            json={"token": reset_tok, "new_password": "NewStrongPassword!2027"},
        )
        assert reset_conf.status_code == 204

        assert (
            await anon_client.post(
                "/v1/platform/auth/login",
                json={"email": "dev.alice@example.com", "password": "StrongPassword!2026"},
            )
        ).status_code == 401
        login2 = await anon_client.post(
            "/v1/platform/auth/login",
            json={"email": "dev.alice@example.com", "password": "NewStrongPassword!2027"},
        )
        assert login2.status_code == 200
        plat_token2 = login2.json()["access_token"]
        plat_rt2 = login2.json()["refresh_token"]

        # 6. Platform logout immediately revokes access token jti & refresh token
        logout_resp = await anon_client.post(
            "/v1/platform/auth/logout",
            headers={"Authorization": f"Bearer {plat_token2}"},
            json={"refresh_token": plat_rt2},
        )
        assert logout_resp.status_code == 204
        assert (
            await anon_client.get(
                "/v1/platform/auth/me",
                headers={"Authorization": f"Bearer {plat_token2}"},
            )
        ).status_code == 401
        assert (
            await anon_client.post(
                "/v1/platform/auth/refresh",
                json={"refresh_token": plat_rt2},
            )
        ).status_code == 401


@pytest.mark.asyncio
async def test_p0b_platform_user_multi_app_management_and_isolation(app_client) -> None:
    """Verify one Platform User can own/manage multiple isolated Apps while another Platform User cannot."""
    app, _admin_client = app_client
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        dev_a = (
            await client.post(
                "/v1/platform/auth/register",
                json={
                    "email": f"dev-a-{uuid.uuid4().hex[:6]}@example.com",
                    "password": "Password123!",
                    "display_name": "Dev A",
                },
            )
        ).json()
        dev_b = (
            await client.post(
                "/v1/platform/auth/register",
                json={
                    "email": f"dev-b-{uuid.uuid4().hex[:6]}@example.com",
                    "password": "Password123!",
                    "display_name": "Dev B",
                },
            )
        ).json()
        ha = {"Authorization": f"Bearer {dev_a['access_token']}"}
        hb = {"Authorization": f"Bearer {dev_b['access_token']}"}

        # Dev A creates two distinct Apps: AI Diary and AI Education
        diary = (
            await client.post(
                "/v1/apps",
                headers=ha,
                json={"slug": f"ai-diary-{uuid.uuid4().hex[:6]}", "name": "AI Diary"},
            )
        )
        assert diary.status_code == 201, diary.text
        diary_data = diary.json()
        assert diary_data["owner_user_id"] == dev_a["user"]["id"]

        edu = (
            await client.post(
                "/v1/apps",
                headers=ha,
                json={"slug": f"ai-edu-{uuid.uuid4().hex[:6]}", "name": "AI Education"},
            )
        )
        assert edu.status_code == 201
        edu_data = edu.json()

        # App API Key cannot create Apps or call platform endpoints
        assert (
            await client.post(
                "/v1/apps",
                headers={"Authorization": f"Bearer {diary_data['api_key']}"},
                json={"slug": "blocked-app", "name": "Blocked"},
            )
        ).status_code == 403
        assert (
            await client.get(
                "/v1/apps",
                headers={"Authorization": f"Bearer {diary_data['access_token']}"},
            )
        ).status_code == 401

        # Dev A lists both Apps; Dev B lists 0
        apps_a = (await client.get("/v1/apps", headers=ha)).json()
        assert {a["id"] for a in apps_a} == {diary_data["app_id"], edu_data["app_id"]}
        assert (await client.get("/v1/apps", headers=hb)).json() == []

        # Dev B cannot read/update/delete/mint token for Dev A's App
        assert (await client.get(f"/v1/apps/{diary_data['app_id']}", headers=hb)).status_code == 404
        assert (
            await client.patch(
                f"/v1/apps/{diary_data['app_id']}",
                headers=hb,
                json={"name": "Hijacked"},
            )
        ).status_code == 404
        assert (
            await client.delete(f"/v1/apps/{diary_data['app_id']}", headers=hb)
        ).status_code == 404
        assert (
            await client.post(f"/v1/apps/{diary_data['app_id']}/token", headers=hb)
        ).status_code == 404

        # Dev A cannot unilaterally raise rpm_limit (reserved for billing plans / superadmin)
        rpm_denied = await client.patch(
            f"/v1/apps/{diary_data['app_id']}",
            headers=ha,
            json={"rpm_limit": 240},
        )
        assert rpm_denied.status_code == 403

        # Dev A suspends App 1 -> runtime calls immediately fail (403); re-activates -> succeeds (200)
        susp = await client.patch(
            f"/v1/apps/{diary_data['app_id']}",
            headers=ha,
            json={"name": "AI Diary Pro", "status": "suspended"},
        )
        assert susp.status_code == 200
        assert susp.json()["status"] == "suspended"
        assert susp.json()["name"] == "AI Diary Pro"
        assert (
            await client.get(
                "/v1/apps/me",
                headers={"X-API-Key": diary_data["api_key"]},
            )
        ).status_code == 403

        react = await client.patch(
            f"/v1/apps/{diary_data['app_id']}",
            headers=ha,
            json={"status": "active"},
        )
        assert react.status_code == 200
        assert (
            await client.get(
                "/v1/apps/me",
                headers={"X-API-Key": diary_data["api_key"]},
            )
        ).status_code == 200

        # Dev A mints an app management token for App 2 and creates an agent
        mgmt_tok_resp = await client.post(
            f"/v1/apps/{edu_data['app_id']}/token", headers=ha
        )
        assert mgmt_tok_resp.status_code == 200
        mgmt_token = mgmt_tok_resp.json()["access_token"]
        ag = await client.post(
            "/v1/agents",
            headers={"Authorization": f"Bearer {mgmt_token}"},
            json={"slug": "tutor-bot", "name": "Tutor Bot"},
        )
        assert ag.status_code == 201

        # Dev A soft-deletes App 1 -> removed from list & runtime blocked
        del_resp = await client.delete(f"/v1/apps/{diary_data['app_id']}", headers=ha)
        assert del_resp.status_code == 204
        remaining_ids = {a["id"] for a in (await client.get("/v1/apps", headers=ha)).json()}
        assert remaining_ids == {edu_data["app_id"]}
        assert (
            await client.get(
                "/v1/apps/me",
                headers={"X-API-Key": diary_data["api_key"]},
            )
        ).status_code == 403


@pytest.mark.asyncio
async def test_p0b_runtime_refresh_token_rotation_and_logout_revocation(app_client) -> None:
    """Verify runtime exchange-token -> /v1/auth/refresh rotation -> /v1/auth/logout jti & refresh revocation."""
    _app, client = app_client

    boot = (
        await client.post(
            "/v1/apps",
            json={"slug": "p0b-runtime-auth", "name": "P0B Runtime Auth"},
        )
    ).json()
    app_headers = {"X-API-Key": boot["api_key"]}

    ex = (
        await client.post(
            "/v1/apps/users/exchange-token",
            headers=app_headers,
            json={"external_sub": "mobile-user-01", "display_name": "Mobile User"},
        )
    )
    assert ex.status_code == 200
    ex_data = ex.json()
    at1 = ex_data["access_token"]
    rt1 = ex_data["refresh_token"]
    assert rt1 and rt1.startswith("rt_user_")

    # End-user can access /v1/users/me with at1
    assert (
        await client.get("/v1/users/me", headers={"Authorization": f"Bearer {at1}"})
    ).status_code == 200

    # Refresh rotates rt1 -> (at2, rt2)
    ref = await client.post("/v1/auth/refresh", json={"refresh_token": rt1})
    assert ref.status_code == 200
    ref_data = ref.json()
    at2 = ref_data["access_token"]
    rt2 = ref_data["refresh_token"]
    assert rt2 != rt1

    # Logout with revoke_all=True immediately invalidates at2 (Redis jti blocklist) and rt2
    out = await client.post(
        "/v1/auth/logout",
        headers={"Authorization": f"Bearer {at2}"},
        json={"revoke_all": True},
    )
    assert out.status_code == 204

    assert (
        await client.get("/v1/users/me", headers={"Authorization": f"Bearer {at2}"})
    ).status_code == 401
    assert (
        await client.post("/v1/auth/refresh", json={"refresh_token": rt2})
    ).status_code == 401
