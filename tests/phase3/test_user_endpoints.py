"""Tests for end-user self-service (`/v1/users/me*`) and app-level user lifecycle endpoints."""

from __future__ import annotations

import asyncio
import pytest

from saas_agent.api_gateway.auth import APP_MANAGE_SCOPE, decode_access_token


@pytest.mark.asyncio
async def test_user_self_service_profile_token_and_usage(app_client) -> None:
    """Verify GET/PATCH /v1/users/me, POST /v1/users/me/token, and GET /v1/users/me/usage*."""
    app, client = app_client

    # 1. Register App A and create an agent
    ta = (
        await client.post(
            "/v1/apps",
            json={
                "slug": "user-self-service",
                "name": "User Self Service",
                "service_external_sub": "app-svc-01",
                "service_display_name": "App Service",
                "service_email": "svc@example.com",
            },
        )
    ).json()
    app_headers = {"X-API-Key": ta["api_key"]}

    agent = (
        await client.post(
            "/v1/agents",
            headers=app_headers,
            json={"slug": "helper-bot", "name": "Helper Bot"},
        )
    ).json()

    # 2. Create two users: Alice and Bob
    alice = (
        await client.post(
            "/v1/apps/users",
            headers=app_headers,
            json={
                "external_sub": "alice-sub",
                "display_name": "Alice",
                "email": "alice@example.com",
            },
        )
    ).json()
    alice_headers = {"Authorization": f"Bearer {alice['access_token']}"}

    bob = (
        await client.post(
            "/v1/apps/users",
            headers=app_headers,
            json={
                "external_sub": "bob-sub",
                "display_name": "Bob",
                "email": "bob@example.com",
            },
        )
    ).json()
    bob_headers = {"Authorization": f"Bearer {bob['access_token']}"}

    # 3. Alice inspects her own profile via GET /v1/users/me
    me_resp = await client.get("/v1/users/me", headers=alice_headers)
    assert me_resp.status_code == 200
    me = me_resp.json()
    assert me["id"] == alice["id"]
    assert me["app_id"] == ta["app_id"]
    assert me["external_sub"] == "alice-sub"
    assert me["display_name"] == "Alice"
    assert me["email"] == "alice@example.com"
    assert me["status"] == "active"
    assert me["auth_type"] == "jwt"
    assert me["is_app_client"] is False
    assert me["delegated"] is False

    # 4. Alice updates her profile via PATCH /v1/users/me
    #    Attempting to inject status="disabled" must NOT take effect.
    patch_resp = await client.patch(
        "/v1/users/me",
        headers=alice_headers,
        json={
            "display_name": "Alice Updated",
            "status": "disabled",
        },
    )
    assert patch_resp.status_code == 200
    patched = patch_resp.json()
    assert patched["display_name"] == "Alice Updated"
    assert patched["email"] == "alice@example.com"  # untouched when omitted
    assert patched["status"] == "active"

    # Explicit null clears email
    clear_email_resp = await client.patch(
        "/v1/users/me",
        headers=alice_headers,
        json={"email": None},
    )
    assert clear_email_resp.status_code == 200
    assert clear_email_resp.json()["email"] is None

    # 5. Alice refreshes her own token via POST /v1/users/me/token
    refresh_resp = await client.post(
        "/v1/users/me/token",
        headers=alice_headers,
        json={"expires_in_minutes": 30},
    )
    assert refresh_resp.status_code == 200
    refreshed = refresh_resp.json()
    assert refreshed["token_type"] == "bearer"
    assert refreshed["expires_in"] == 1800
    assert refreshed["user_id"] == alice["id"]
    assert APP_MANAGE_SCOPE not in refreshed["scopes"]
    decoded = decode_access_token(refreshed["access_token"], settings=app.state.settings)
    assert str(decoded.user_id) == alice["id"]
    assert decoded.is_app_client is False

    # 6. Execute one Run as Alice and one Run as Bob, then verify personal usage isolation
    conv_alice = (
        await client.post(
            "/v1/conversations",
            headers=alice_headers,
            json={"agent_id": agent["id"], "title": "Alice Chat"},
        )
    ).json()
    conv_bob = (
        await client.post(
            "/v1/conversations",
            headers=bob_headers,
            json={"agent_id": agent["id"], "title": "Bob Chat"},
        )
    ).json()

    r_alice = await client.post(
        f"/v1/conversations/{conv_alice['id']}/runs?stream=true",
        headers=alice_headers,
        json={"message": "Hello from Alice"},
    )
    assert r_alice.status_code == 200

    r_bob = await client.post(
        f"/v1/conversations/{conv_bob['id']}/runs?stream=true",
        headers=bob_headers,
        json={"message": "Hello from Bob"},
    )
    assert r_bob.status_code == 200

    for _ in range(20):
        alice_usage = (await client.get("/v1/users/me/usage", headers=alice_headers)).json()
        bob_usage = (await client.get("/v1/users/me/usage", headers=bob_headers)).json()
        if alice_usage["total_billed_runs"] >= 1 and bob_usage["total_billed_runs"] >= 1:
            break
        await asyncio.sleep(0.05)

    assert alice_usage["user_id"] == alice["id"]
    assert alice_usage["total_billed_runs"] == 1
    assert alice_usage["total_tokens"] > 0

    alice_records = (
        await client.get("/v1/users/me/usage/records", headers=alice_headers)
    ).json()
    assert len(alice_records) == 1
    assert alice_records[0]["conversation_id"] == conv_alice["id"]

    app_usage = (await client.get("/v1/usage/summary", headers=app_headers)).json()
    assert app_usage["total_billed_runs"] == 2
    assert app_usage["total_tokens"] == alice_usage["total_tokens"] + bob_usage["total_tokens"]


@pytest.mark.asyncio
async def test_delegated_api_key_cannot_mint_app_manage_jwt_via_me_token(app_client) -> None:
    """Verify an API key acting on behalf of a user only receives an end-user JWT (no app:manage) from /v1/users/me/token."""
    _app, client = app_client

    ta = (
        await client.post(
            "/v1/apps",
            json={"slug": "delegate-guard", "name": "Delegate Guard"},
        )
    ).json()
    app_headers = {"X-API-Key": ta["api_key"]}

    alice = (
        await client.post(
            "/v1/apps/users",
            headers=app_headers,
            json={"external_sub": "alice-dlg", "display_name": "Alice"},
        )
    ).json()
    imp_headers = {
        "X-API-Key": ta["api_key"],
        "X-User-Id": alice["id"],
    }

    me = (await client.get("/v1/users/me", headers=imp_headers)).json()
    assert me["id"] == alice["id"]
    assert me["is_app_client"] is False
    assert me["delegated"] is True
    assert me["auth_type"] == "api_key"

    tok_resp = await client.post("/v1/users/me/token", headers=imp_headers)
    assert tok_resp.status_code == 200
    assert APP_MANAGE_SCOPE not in tok_resp.json()["scopes"]

    # App-management endpoints remain forbidden to the delegated API key call
    assert (
        await client.post(f"/v1/apps/users/{alice['id']}/token", headers=imp_headers)
    ).status_code == 403


@pytest.mark.asyncio
async def test_app_user_query_detail_token_exchange_and_deactivate(app_client) -> None:
    """Verify GET /v1/apps/users filters, GET/{id}, DELETE/{id}, POST/{id}/token, and POST/exchange-token."""
    _app, client = app_client

    ta = (
        await client.post("/v1/apps", json={"slug": "ops-app-a", "name": "Ops App A"})
    ).json()
    tb = (
        await client.post("/v1/apps", json={"slug": "ops-app-b", "name": "Ops App B"})
    ).json()
    headers_a = {"X-API-Key": ta["api_key"]}
    headers_b = {"X-API-Key": tb["api_key"]}

    # 1. Exchange-token with create_if_missing=False for unknown external_sub -> 404
    missing_resp = await client.post(
        "/v1/apps/users/exchange-token",
        headers=headers_a,
        json={"external_sub": "sso-user-01", "create_if_missing": False},
    )
    assert missing_resp.status_code == 404

    # 2. Exchange-token with default create_if_missing=True provisions user and issues JWT
    provision_resp = await client.post(
        "/v1/apps/users/exchange-token",
        headers=headers_a,
        json={
            "external_sub": "sso-user-01",
            "display_name": "SSO User One",
            "email": "sso1@example.com",
            "expires_in_minutes": 15,
        },
    )
    assert provision_resp.status_code == 200
    provisioned = provision_resp.json()
    sso_uid = provisioned["id"]
    assert provisioned["external_sub"] == "sso-user-01"
    assert provisioned["display_name"] == "SSO User One"
    assert provisioned["token_type"] == "bearer"
    assert provisioned["expires_in"] == 900
    assert provisioned["access_token"]

    # Calling exchange-token again returns the SAME user
    re_exchange = await client.post(
        "/v1/apps/users/exchange-token",
        headers=headers_a,
        json={"external_sub": "sso-user-01"},
    )
    assert re_exchange.status_code == 200
    assert re_exchange.json()["id"] == sso_uid

    # 3. GET /v1/apps/users/{user_id} and filtering on GET /v1/apps/users
    detail_resp = await client.get(f"/v1/apps/users/{sso_uid}", headers=headers_a)
    assert detail_resp.status_code == 200
    assert detail_resp.json()["external_sub"] == "sso-user-01"
    assert detail_resp.json()["created_at"] is not None

    filtered_sub = (
        await client.get("/v1/apps/users?external_sub=sso-user-01", headers=headers_a)
    ).json()
    assert len(filtered_sub) == 1
    assert filtered_sub[0]["id"] == sso_uid

    filtered_q = (
        await client.get("/v1/apps/users?q=SSO%20User", headers=headers_a)
    ).json()
    assert len(filtered_q) == 1

    # 4. POST /v1/apps/users/{user_id}/token mints fresh JWT for active user
    mint_resp = await client.post(
        f"/v1/apps/users/{sso_uid}/token",
        headers=headers_a,
        json={"expires_in_minutes": 45},
    )
    assert mint_resp.status_code == 200
    minted = mint_resp.json()
    assert minted["user_id"] == sso_uid
    assert minted["expires_in"] == 2700
    assert (
        await client.get(
            "/v1/users/me",
            headers={"Authorization": f"Bearer {minted['access_token']}"},
        )
    ).status_code == 200

    # 5. Cross-app isolation: App B cannot read, mint, exchange, or delete App A's user
    assert (await client.get(f"/v1/apps/users/{sso_uid}", headers=headers_b)).status_code == 404
    assert (
        await client.post(f"/v1/apps/users/{sso_uid}/token", headers=headers_b)
    ).status_code == 404
    assert (
        await client.delete(f"/v1/apps/users/{sso_uid}", headers=headers_b)
    ).status_code == 404
    assert (
        await client.post(
            "/v1/apps/users/exchange-token",
            headers=headers_b,
            json={"external_sub": "sso-user-01", "create_if_missing": False},
        )
    ).status_code == 404

    # 6. DELETE /v1/apps/users/{user_id} soft-disables user (idempotent, 204)
    del_member = await client.delete(f"/v1/apps/users/{sso_uid}", headers=headers_a)
    assert del_member.status_code == 204
    del_member_again = await client.delete(f"/v1/apps/users/{sso_uid}", headers=headers_a)
    assert del_member_again.status_code == 204

    # Disabled user's existing JWT is rejected (403) and token mint/exchange is rejected (409)
    assert (
        await client.get(
            "/v1/users/me",
            headers={"Authorization": f"Bearer {minted['access_token']}"},
        )
    ).status_code == 403
    assert (
        await client.post(f"/v1/apps/users/{sso_uid}/token", headers=headers_a)
    ).status_code == 409
    assert (
        await client.post(
            "/v1/apps/users/exchange-token",
            headers=headers_a,
            json={"external_sub": "sso-user-01"},
        )
    ).status_code == 409

    # Status filter confirms user is disabled while record is preserved
    disabled_list = (
        await client.get("/v1/apps/users?status=disabled", headers=headers_a)
    ).json()
    assert len(disabled_list) == 1
    assert disabled_list[0]["id"] == sso_uid
