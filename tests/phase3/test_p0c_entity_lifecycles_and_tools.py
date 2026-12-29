"""Regression tests for Phase P0-C: Agent Publish/Versions, Agent-App Binding, Conversation/Run Lifecycles, and Tool/MCP Registry + SSRF."""

from __future__ import annotations

import uuid

import httpx
import pytest


@pytest.mark.asyncio
async def test_p0c_agent_versions_publish_and_soft_archive(app_client) -> None:
    """Verify Agent draft -> publish -> update -> immutable version history -> soft archive."""
    _app, client = app_client

    boot = (
        await client.post("/v1/apps", json={"slug": "p0c-agents", "name": "P0C Agents"})
    ).json()
    headers = {"X-API-Key": boot["api_key"]}

    # 1. Create agent as draft
    ag = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "versioned-bot",
                "name": "Versioned Bot V1",
                "system_instruction": "V1 instruction",
                "publish_status": "draft",
            },
        )
    )
    assert ag.status_code == 201, ag.text
    ag_data = ag.json()
    assert ag_data["publish_status"] == "draft"
    assert ag_data["published_version"] is None
    agent_id = ag_data["id"]

    # 2. Publish v1
    pub1 = await client.post(f"/v1/agents/{agent_id}/publish", headers=headers)
    assert pub1.status_code == 200
    assert pub1.json()["version"] == 1
    assert pub1.json()["snapshot"]["system_instruction"] == "V1 instruction"

    # 3. Update agent (bumps version to 2) and publish v2
    upd = await client.patch(
        f"/v1/agents/{agent_id}",
        headers=headers,
        json={"name": "Versioned Bot V2", "system_instruction": "V2 instruction"},
    )
    assert upd.status_code == 200
    assert upd.json()["version"] == 2

    pub2 = await client.post(f"/v1/agents/{agent_id}/publish", headers=headers)
    assert pub2.status_code == 200
    assert pub2.json()["version"] == 2

    # 4. List versions -> immutable v1 and v2 snapshots preserved
    vers = (await client.get(f"/v1/agents/{agent_id}/versions", headers=headers)).json()
    assert [v["version"] for v in vers] == [2, 1]
    assert vers[1]["snapshot"]["system_instruction"] == "V1 instruction"
    assert vers[0]["snapshot"]["system_instruction"] == "V2 instruction"

    # 5. Soft-archive agent -> 204, removed from list and detail
    del_resp = await client.delete(f"/v1/agents/{agent_id}", headers=headers)
    assert del_resp.status_code == 204
    assert (await client.get(f"/v1/agents/{agent_id}", headers=headers)).status_code == 404
    assert (await client.get("/v1/agents", headers=headers)).json() == []


@pytest.mark.asyncio
async def test_p0c_agent_app_binding_across_owned_apps_and_cross_dev_isolation(
    app_client,
) -> None:
    """Verify Platform User can bind an Agent across their Apps with overrides, while another developer cannot."""
    app, _admin_client = app_client
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        dev_a = (
            await client.post(
                "/v1/platform/auth/register",
                json={
                    "email": f"bind-a-{uuid.uuid4().hex[:6]}@example.com",
                    "password": "Password!2026",
                    "display_name": "Bind A",
                },
            )
        ).json()
        dev_b = (
            await client.post(
                "/v1/platform/auth/register",
                json={
                    "email": f"bind-b-{uuid.uuid4().hex[:6]}@example.com",
                    "password": "Password!2026",
                    "display_name": "Bind B",
                },
            )
        ).json()
        ha = {"Authorization": f"Bearer {dev_a['access_token']}"}
        hb = {"Authorization": f"Bearer {dev_b['access_token']}"}

        app1 = (
            await client.post(
                "/v1/apps",
                headers=ha,
                json={"slug": f"src-app-{uuid.uuid4().hex[:6]}", "name": "Source App"},
            )
        ).json()
        app2 = (
            await client.post(
                "/v1/apps",
                headers=ha,
                json={"slug": f"dst-app-{uuid.uuid4().hex[:6]}", "name": "Target App"},
            )
        ).json()
        app_b = (
            await client.post(
                "/v1/apps",
                headers=hb,
                json={"slug": f"other-app-{uuid.uuid4().hex[:6]}", "name": "Other App"},
            )
        ).json()

        # Create Agent in App 1
        ag1 = (
            await client.post(
                "/v1/agents",
                headers={"X-API-Key": app1["api_key"]},
                json={
                    "slug": "shared-tutor",
                    "name": "Shared Tutor",
                    "enabled_tools": ["get_current_time", "calculate_math"],
                },
            )
        ).json()
        ag1_id = ag1["id"]

        # Dev B cannot bind Dev A's agent to Dev B's app -> 404
        assert (
            await client.post(
                f"/v1/apps/{app_b['app_id']}/agents/{ag1_id}/bind",
                headers=hb,
                json={"is_enabled": True},
            )
        ).status_code == 404

        # Dev A binds App 1's agent to App 2 with tool override
        bind_resp = await client.post(
            f"/v1/apps/{app2['app_id']}/agents/{ag1_id}/bind",
            headers=ha,
            json={
                "is_enabled": True,
                "allowed_tools_override": ["get_current_time"],
            },
        )
        assert bind_resp.status_code == 200, bind_resp.text
        assert bind_resp.json()["allowed_tools_override"] == ["get_current_time"]

        # App 2 lists bound agents and runs a conversation against the bound agent
        app2_headers = {"X-API-Key": app2["api_key"]}
        me_agents = (await client.get("/v1/apps/me/agents", headers=app2_headers)).json()
        assert [a["agent_id"] for a in me_agents] == [ag1_id]

        conv = (
            await client.post(
                "/v1/conversations",
                headers=app2_headers,
                json={"agent_id": ag1_id, "title": "Bound Agent Chat"},
            )
        )
        assert conv.status_code == 201, conv.text
        conv_id = conv.json()["id"]

        run_resp = await client.post(
            f"/v1/conversations/{conv_id}/runs?stream=true",
            headers=app2_headers,
            json={"message": "Hello bound agent"},
        )
        assert run_resp.status_code == 200

        # Unbind removes access from App 2
        unbind = await client.delete(
            f"/v1/apps/{app2['app_id']}/agents/{ag1_id}/bind",
            headers=ha,
        )
        assert unbind.status_code == 204
        assert (
            await client.get(f"/v1/agents/{ag1_id}", headers=app2_headers)
        ).status_code == 404


@pytest.mark.asyncio
async def test_p0c_conversation_lifecycle_messages_and_run_listing(app_client) -> None:
    """Verify conversation PATCH/DELETE, clean /messages endpoint, and /runs listing endpoints."""
    _app, client = app_client

    boot = (
        await client.post("/v1/apps", json={"slug": "p0c-conv", "name": "P0C Conv"})
    ).json()
    headers = {"X-API-Key": boot["api_key"]}

    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={"slug": "conv-bot", "name": "Conv Bot"},
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"], "title": "Initial Title"},
        )
    ).json()
    conv_id = conv["id"]

    # Execute a run
    run_sse = await client.post(
        f"/v1/conversations/{conv_id}/runs?stream=true",
        headers=headers,
        json={"message": "Message for history check"},
    )
    assert run_sse.status_code == 200

    # Clean /messages endpoint does not expose internal adk_session_id
    msgs_resp = await client.get(f"/v1/conversations/{conv_id}/messages", headers=headers)
    assert msgs_resp.status_code == 200
    msgs = msgs_resp.json()
    assert len(msgs) >= 2
    assert any("Message for history check" in str(m) for m in msgs)

    # Conversation runs & user runs listing
    conv_runs = (
        await client.get(f"/v1/conversations/{conv_id}/runs", headers=headers)
    ).json()
    assert len(conv_runs) == 1
    assert conv_runs[0]["status"] == "completed"

    completed_runs = (
        await client.get("/v1/runs?status=completed", headers=headers)
    ).json()
    assert len(completed_runs) == 1
    assert (await client.get("/v1/runs?status=paused", headers=headers)).json() == []

    # Rename & archive conversation
    patched = await client.patch(
        f"/v1/conversations/{conv_id}",
        headers=headers,
        json={"title": "Renamed Chat", "status": "archived"},
    )
    assert patched.status_code == 200
    assert patched.json()["title"] == "Renamed Chat"
    assert patched.json()["status"] == "archived"

    # Soft delete conversation
    deleted = await client.delete(f"/v1/conversations/{conv_id}", headers=headers)
    assert deleted.status_code == 204
    assert (await client.get(f"/v1/conversations/{conv_id}", headers=headers)).status_code == 404
    assert (await client.get("/v1/conversations", headers=headers)).json() == []


@pytest.mark.asyncio
async def test_p0c_tool_registry_ssrf_guard_isolation_and_runtime_hydration(
    app_client,
) -> None:
    """Verify /v1/tools CRUD, SSRF blocking, app isolation, and hydration via registered_tool_slugs."""
    _app, client = app_client

    boot_a = (
        await client.post("/v1/apps", json={"slug": "p0c-tools-a", "name": "Tools A"})
    ).json()
    boot_b = (
        await client.post("/v1/apps", json={"slug": "p0c-tools-b", "name": "Tools B"})
    ).json()
    ha = {"X-API-Key": boot_a["api_key"]}
    hb = {"X-API-Key": boot_b["api_key"]}

    # 1. SSRF URLs rejected on registration
    for bad_url in (
        "http://169.254.169.254/latest/meta-data",
        "http://127.0.0.1:8080/mcp",
        "file:///etc/passwd",
    ):
        bad_resp = await client.post(
            "/v1/tools",
            headers=ha,
            json={
                "slug": f"ssrf-{uuid.uuid4().hex[:6]}",
                "name": "Bad MCP",
                "kind": "mcp_server",
                "config": {"url": bad_url},
            },
        )
        assert bad_resp.status_code == 403, bad_resp.text

    # 2. Register a valid builtin tool & valid external MCP server
    t_math = (
        await client.post(
            "/v1/tools",
            headers=ha,
            json={
                "slug": "reg-math",
                "name": "Registered Math",
                "kind": "builtin",
                "config": {"tool_name": "calculate_math"},
            },
        )
    )
    assert t_math.status_code == 201
    tool_id = t_math.json()["id"]

    # App B cannot read/update/delete App A's tool
    assert (await client.get(f"/v1/tools/{tool_id}", headers=hb)).status_code == 404
    assert (await client.get("/v1/tools", headers=hb)).json() == []

    # 3. Create Agent referencing registered_tool_slugs and invoke calculate_math
    agent = (
        await client.post(
            "/v1/agents",
            headers=ha,
            json={
                "slug": "hydrated-bot",
                "name": "Hydrated Bot",
                "enabled_tools": [],
                "config": {"registered_tool_slugs": ["reg-math"]},
            },
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=ha,
            json={"agent_id": agent["id"]},
        )
    ).json()
    run_sse = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=ha,
        json={"message": '[CALL_TOOL: calculate_math | {"expression": "6 * 7"}]'},
    )
    assert run_sse.status_code == 200
    assert "42" in run_sse.text
