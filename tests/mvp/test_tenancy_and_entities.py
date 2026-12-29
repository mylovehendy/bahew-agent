"""Tests for App-Centric Core Entities, ADK Session Isolation, and Simplified App Key Delegation:
- Strict separation of App, User, Agent, Conversation, ADK Session, Run, Event
- Prohibition of SQLite
- ADK DatabaseSessionService multi-app isolation & server-side permission checks
- Anti-impersonation for JWT vs simplified App API Key delegation (`X-User-Id` / `X-User-Sub`)
"""

from __future__ import annotations

import uuid
import pytest
from pydantic import ValidationError

from saas_agent.config import Settings
from saas_agent.domain.exceptions import PermissionDeniedError


def test_sqlite_is_strictly_prohibited() -> None:
    """Verify SQLite is rejected at configuration validation time."""
    with pytest.raises(ValidationError, match="SQLite is strictly prohibited"):
        Settings(database_url="sqlite+aiosqlite:///./test.db")


@pytest.mark.asyncio
async def test_seven_entities_separation_and_adk_session_rotation(app_client) -> None:
    """Verify Conversation is decoupled from ADK Session and supports rotation without changing conversation_id."""
    app, client = app_client

    # 1. Register App A (e.g., AI Diary)
    t_resp = await client.post(
        "/v1/apps",
        json={"slug": "ai-diary", "name": "AI Diary"},
    )
    assert t_resp.status_code == 201
    t_data = t_resp.json()
    app_a_id = t_data["app_id"]
    token_a = t_data["access_token"]
    api_key_a = t_data["api_key"]
    assert api_key_a.startswith("sk-app-")
    headers_a = {"Authorization": f"Bearer {token_a}"}

    # Verify API Key authentication also works
    me_resp = await client.get(
        "/v1/apps/me",
        headers={"X-API-Key": api_key_a},
    )
    assert me_resp.status_code == 200
    assert me_resp.json()["id"] == app_a_id
    assert me_resp.json()["auth_type"] == "api_key"
    assert me_resp.json()["is_app_client"] is True

    # 2. Create Agent in App A
    ag_resp = await client.post(
        "/v1/agents",
        headers=headers_a,
        json={
            "slug": "support-bot",
            "name": "Support Bot",
            "model_provider": "mock",
            "model_name": "mock-adk-model",
        },
    )
    assert ag_resp.status_code == 201
    agent_a_id = ag_resp.json()["id"]

    # 3. Create Business Conversation
    conv_resp = await client.post(
        "/v1/conversations",
        headers=headers_a,
        json={"agent_id": agent_a_id, "title": "Order Inquiry"},
    )
    assert conv_resp.status_code == 201
    conv_data = conv_resp.json()
    conv_id = conv_data["id"]
    first_adk_session_id = conv_data["active_adk_session_id"]
    assert first_adk_session_id is not None
    assert first_adk_session_id != conv_id
    assert conv_data["session_generation"] == 1

    # 4. Rotate underlying ADK Session while keeping Business Conversation ID unchanged
    rot_resp = await client.post(
        f"/v1/conversations/{conv_id}/rotate-session",
        headers=headers_a,
    )
    assert rot_resp.status_code == 200
    rot_data = rot_resp.json()
    second_adk_session_id = rot_data["active_adk_session_id"]
    assert rot_data["id"] == conv_id
    assert second_adk_session_id != first_adk_session_id
    assert rot_data["session_generation"] == 2

    # 5. List ADK Session Bindings for this Conversation
    bindings_resp = await client.get(
        f"/v1/conversations/{conv_id}/adk-sessions",
        headers=headers_a,
    )
    assert bindings_resp.status_code == 200
    bindings = bindings_resp.json()
    assert len(bindings) == 2
    assert bindings[0]["adk_session_id"] == second_adk_session_id
    assert bindings[0]["status"] == "active"
    expected_app_name = f"app_{uuid.UUID(app_a_id).hex}_a_{uuid.UUID(agent_a_id).hex}"
    assert bindings[0]["adk_app_name"] == expected_app_name
    assert bindings[1]["adk_session_id"] == first_adk_session_id
    assert bindings[1]["status"] == "rotated"


@pytest.mark.asyncio
async def test_multi_app_adk_session_and_resource_isolation(app_client) -> None:
    """Verify App B cannot access App A's Agents, Conversations, ADK Sessions, or Runs."""
    app, client = app_client

    # App A setup
    ta = (
        await client.post("/v1/apps", json={"slug": "app-alpha", "name": "Alpha"})
    ).json()
    headers_a = {"Authorization": f"Bearer {ta['access_token']}"}
    agent_a = (
        await client.post(
            "/v1/agents",
            headers=headers_a,
            json={"slug": "alpha-agent", "name": "Alpha Agent"},
        )
    ).json()
    conv_a = (
        await client.post(
            "/v1/conversations",
            headers=headers_a,
            json={"agent_id": agent_a["id"], "title": "Alpha Secret Chat"},
        )
    ).json()

    # App B setup
    tb = (
        await client.post("/v1/apps", json={"slug": "app-beta", "name": "Beta"})
    ).json()
    headers_b = {"Authorization": f"Bearer {tb['access_token']}"}

    # App B tries to access App A's agent and conversation -> 404
    assert (
        await client.get(f"/v1/agents/{agent_a['id']}", headers=headers_b)
    ).status_code == 404
    assert (
        await client.get(f"/v1/conversations/{conv_a['id']}", headers=headers_b)
    ).status_code == 404
    assert (
        await client.post(
            f"/v1/conversations/{conv_a['id']}/runs",
            headers=headers_b,
            json={"message": "Cross-app attack"},
        )
    ).status_code == 404

    # Direct server-side verification on AppScopedSessionAdapter:
    # App B attempting to load App A's active_adk_session_id raises PermissionDeniedError
    session_adapter = app.state.session_adapter
    db_manager = app.state.db_manager
    async with db_manager.session(app_id=uuid.UUID(tb["app_id"])) as db_session:
        with pytest.raises(PermissionDeniedError):
            await session_adapter.get_verified_adk_session(
                db_session,
                app_id=uuid.UUID(tb["app_id"]),
                adk_session_id=conv_a["active_adk_session_id"],
            )


@pytest.mark.asyncio
async def test_auth_anti_impersonation_and_app_key_delegation(app_client) -> None:
    """Verify simplified App-centric auth rules:
    - End-user JWT requests cannot impersonate another user via X-User-Id or X-User-Sub (403 Forbidden).
    - App API Key (`sk-app-*`) can directly act for any user in the same App via `X-User-Id` or
      auto-provision & act via `X-User-Sub` without complex role/allowlist boilerplate.
    - App API Key cannot cross into another App's `X-User-Id` (403 Forbidden).
    """
    _app, client = app_client

    app_a = (
        await client.post("/v1/apps", json={"slug": "auth-guard-a", "name": "AuthGuard A"})
    ).json()
    app_b = (
        await client.post("/v1/apps", json={"slug": "auth-guard-b", "name": "AuthGuard B"})
    ).json()
    api_key_a = app_a["api_key"]
    app_headers_a = {"X-API-Key": api_key_a}

    # Create two users in App A: Alice and Bob
    alice = (
        await client.post(
            "/v1/apps/users",
            headers=app_headers_a,
            json={"external_sub": "alice-01", "display_name": "Alice"},
        )
    ).json()
    bob = (
        await client.post(
            "/v1/apps/users",
            headers=app_headers_a,
            json={"external_sub": "bob-01", "display_name": "Bob"},
        )
    ).json()

    # 1. Alice's JWT cannot impersonate Bob via X-User-Id or X-User-Sub -> 403 Forbidden
    jwt_impersonate_resp = await client.get(
        "/v1/apps/me",
        headers={
            "Authorization": f"Bearer {alice['access_token']}",
            "X-User-Id": bob["id"],
        },
    )
    assert jwt_impersonate_resp.status_code == 403
    assert "forbidden for JWT" in jwt_impersonate_resp.json()["detail"]

    jwt_sub_resp = await client.get(
        "/v1/apps/me",
        headers={
            "Authorization": f"Bearer {alice['access_token']}",
            "X-User-Sub": "bob-01",
        },
    )
    assert jwt_sub_resp.status_code == 403

    # 2. App A's API Key can act directly as Alice via X-User-Id (without allowlist boilerplate)
    ok_uid_resp = await client.get(
        "/v1/users/me",
        headers={"X-API-Key": api_key_a, "X-User-Id": alice["id"]},
    )
    assert ok_uid_resp.status_code == 200
    assert ok_uid_resp.json()["id"] == alice["id"]
    assert ok_uid_resp.json()["delegated"] is True
    assert ok_uid_resp.json()["is_app_client"] is False

    # 3. App A's API Key can auto-provision & act directly via X-User-Sub
    ok_sub_resp = await client.get(
        "/v1/users/me",
        headers={"X-API-Key": api_key_a, "X-User-Sub": "diary-user-999"},
    )
    assert ok_sub_resp.status_code == 200
    assert ok_sub_resp.json()["external_sub"] == "diary-user-999"
    assert ok_sub_resp.json()["app_id"] == app_a["app_id"]
    assert ok_sub_resp.json()["delegated"] is True

    # 4. App A's API Key cannot target App B's user via X-User-Id -> 403 Forbidden
    cross_app_resp = await client.get(
        "/v1/apps/me",
        headers={"X-API-Key": api_key_a, "X-User-Id": app_b["default_user_id"]},
    )
    assert cross_app_resp.status_code == 403
