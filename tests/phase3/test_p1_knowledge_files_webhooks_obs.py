"""P1 Integration Tests: Memory Merge/Scope, BYOK allowed_models, /v1/models, /steps, /metrics, Knowledge/RAG, Files, and Webhooks."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import uuid

import httpx
import pytest

from saas_agent.event_engine.webhooks import sign_webhook_payload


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
async def test_p1_memory_agent_isolation_merge_and_byok_allowed_models(app_client) -> None:
    """Verify cross-app memory agent_id rejection, /v1/memories/merge, /v1/models, and allowed_models enforcement."""
    _app, client = app_client

    app_a = (await client.post("/v1/apps", json={"slug": "p1-mem-a", "name": "P1 Mem A"})).json()
    app_b = (await client.post("/v1/apps", json={"slug": "p1-mem-b", "name": "P1 Mem B"})).json()
    h_a = {"Authorization": f"Bearer {app_a['access_token']}"}
    h_b = {"Authorization": f"Bearer {app_b['access_token']}"}

    # Create an agent in app B and verify app A cannot attach memories to it
    agent_b = (
        await client.post(
            "/v1/agents",
            headers=h_b,
            json={"slug": "agent-b", "name": "Agent B"},
        )
    ).json()
    bad_mem = await client.post(
        "/v1/memories",
        headers=h_a,
        json={"content": "Should fail cross-app", "agent_id": agent_b["id"]},
    )
    assert bad_mem.status_code == 404

    # Create two memories in app A and merge them
    m1 = (
        await client.post(
            "/v1/memories",
            headers=h_a,
            json={"content": "User prefers concise bullet replies.", "category": "preference", "importance": 3.0},
        )
    ).json()
    m2 = (
        await client.post(
            "/v1/memories",
            headers=h_a,
            json={"content": "User works in Pacific timezone.", "category": "profile", "importance": 5.0},
        )
    ).json()
    merged_resp = await client.post(
        "/v1/memories/merge",
        headers=h_a,
        json={
            "memory_ids": [m1["id"], m2["id"]],
            "merged_content": "Prefers concise bullet replies; located in Pacific timezone.",
            "category": "profile",
        },
    )
    assert merged_resp.status_code == 200
    merged = merged_resp.json()
    assert merged["importance"] == 5.0
    assert set(merged["metadata"]["merged_from"]) == {m1["id"], m2["id"]}
    remaining = (await client.get("/v1/memories", headers=h_a)).json()
    assert len(remaining) == 1
    assert remaining[0]["id"] == merged["id"]

    # BYOK allowed_models & /v1/models catalog
    cred_resp = await client.post(
        "/v1/credentials",
        headers=h_a,
        json={
            "provider": "openai",
            "api_key": "sk-test-byok-allowed-1234",
            "allowed_models": ["gpt-4o-mini"],
        },
    )
    assert cred_resp.status_code == 201

    catalog = (await client.get("/v1/models", headers=h_a)).json()
    openai_entry = next(p for p in catalog["providers"] if p["provider"] == "openai")
    assert openai_entry["byok_configured"] is True
    assert openai_entry["byok_allowed_models"] == ["gpt-4o-mini"]
    assert openai_entry["models"] == ["gpt-4o-mini"]

    disallowed_agent = (
        await client.post(
            "/v1/agents",
            headers=h_a,
            json={
                "slug": "disallowed-model-agent",
                "name": "Disallowed Agent",
                "model_provider": "openai_native",
                "model_name": "gpt-4o",
            },
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=h_a,
            json={"agent_id": disallowed_agent["id"], "title": "Blocked Model"},
        )
    ).json()
    run_resp = await client.post(
        f"/v1/conversations/{conv['id']}/runs",
        headers=h_a,
        json={"message": "hello"},
    )
    assert run_resp.status_code == 403


@pytest.mark.asyncio
async def test_p1_files_knowledge_rag_and_steps_and_metrics_guard(app_client) -> None:
    """Verify /v1/files, /v1/knowledge-bases + RAG ADK tool, /v1/runs/{id}/steps, and /metrics auth."""
    app, client = app_client

    app_a = (await client.post("/v1/apps", json={"slug": "p1-rag-a", "name": "P1 RAG A"})).json()
    app_b = (await client.post("/v1/apps", json={"slug": "p1-rag-b", "name": "P1 RAG B"})).json()
    h_a = {"Authorization": f"Bearer {app_a['access_token']}"}
    h_b = {"Authorization": f"Bearer {app_b['access_token']}"}

    # Upload a file under app A
    raw_doc = (
        "Atlas SaaS Refund Policy: Customers qualify for a full refund within 14 days.\n\n"
        "Enterprise SLA guarantees 99.95% monthly uptime and 24/7 incident escalation."
    ).encode("utf-8")
    up_resp = await client.post(
        "/v1/files",
        headers=h_a,
        files={"file": ("policy.txt", raw_doc, "text/plain")},
        data={"purpose": "knowledge", "metadata_json": json.dumps({"dept": "support"})},
    )
    assert up_resp.status_code == 201
    f_meta = up_resp.json()
    assert f_meta["size_bytes"] == len(raw_doc)
    assert f_meta["sha256"] == hashlib.sha256(raw_doc).hexdigest()

    dl = await client.get(f"/v1/files/{f_meta['id']}/content", headers=h_a)
    assert dl.status_code == 200
    assert dl.content == raw_doc

    # App B must not see App A's file
    assert (await client.get(f"/v1/files/{f_meta['id']}", headers=h_b)).status_code == 404

    # Oversized upload rejected
    orig_max = app.state.settings.max_upload_bytes
    app.state.settings.max_upload_bytes = 10
    try:
        too_big = await client.post(
            "/v1/files",
            headers=h_a,
            files={"file": ("big.txt", b"0123456789ABCDEF", "text/plain")},
        )
        assert too_big.status_code == 400
    finally:
        app.state.settings.max_upload_bytes = orig_max

    # Knowledge Base + ingest directly from uploaded file
    kb = (
        await client.post(
            "/v1/knowledge-bases",
            headers=h_a,
            json={"name": "Support Docs", "chunk_size": 120, "chunk_overlap": 20},
        )
    ).json()
    ingested = await client.post(
        f"/v1/knowledge-bases/{kb['id']}/documents",
        headers=h_a,
        json={"source_file_id": f_meta["id"]},
    )
    assert ingested.status_code == 201
    doc_data = ingested.json()
    assert doc_data["title"] == "policy.txt"
    assert doc_data["chunk_count"] >= 2

    hits = (
        await client.post(
            f"/v1/knowledge-bases/{kb['id']}/search",
            headers=h_a,
            json={"query": "refund policy days", "top_k": 3},
        )
    ).json()
    assert len(hits) >= 1
    assert "refund" in hits[0]["content"].lower()

    # Cross-app KB search denied
    assert (
        await client.post(
            f"/v1/knowledge-bases/{kb['id']}/search",
            headers=h_b,
            json={"query": "refund", "top_k": 2},
        )
    ).status_code == 404

    # Wire KB onto an Agent (verifies extra_tools FunctionTool injection) and inspect /steps
    agent = (
        await client.post(
            "/v1/agents",
            headers=h_a,
            json={
                "slug": "rag-assistant",
                "name": "RAG Assistant",
                "model_provider": "mock",
                "model_name": "mock-adk-model",
                "config": {"knowledge_base_ids": [kb["id"]]},
            },
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=h_a,
            json={"agent_id": agent["id"], "title": "RAG Chat"},
        )
    ).json()
    run_start = (
        await client.post(
            f"/v1/conversations/{conv['id']}/runs",
            headers=h_a,
            json={"message": "What is the refund policy?"},
        )
    ).json()
    done = await _wait_for_run_terminal(client, h_a, run_start["id"])
    assert done["status"] == "completed"

    steps_resp = await client.get(f"/v1/runs/{run_start['id']}/steps", headers=h_a)
    assert steps_resp.status_code == 200
    steps_data = steps_resp.json()
    assert steps_data["status"] == "completed"
    assert steps_data["total_events"] >= 3
    assert "RUN_STARTED" in steps_data["event_counts"]

    # /metrics bearer token guard
    assert (await client.get("/metrics")).status_code == 200
    app.state.settings.metrics_auth_token = "metrics-secret-token"
    try:
        assert (await client.get("/metrics")).status_code == 401
        assert (
            await client.get(
                "/metrics",
                headers={"Authorization": "Bearer metrics-secret-token"},
            )
        ).status_code == 200
    finally:
        app.state.settings.metrics_auth_token = None


@pytest.mark.asyncio
async def test_p1_webhooks_ssrf_hmac_test_ping_and_run_completed_delivery(app_client) -> None:
    """Verify webhook SSRF protection, HMAC signature, /test ping, and async run.completed delivery."""
    app, client = app_client
    received_requests: list[tuple[str, dict[str, str], bytes]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        received_requests.append((str(request.url), dict(request.headers), request.content))
        return httpx.Response(200, json={"ok": True})

    dispatcher = app.state.webhook_dispatcher
    dispatcher.set_transport(httpx.MockTransport(_handler))
    try:
        t = (await client.post("/v1/apps", json={"slug": "p1-wh", "name": "P1 Webhook"})).json()
        headers = {"Authorization": f"Bearer {t['access_token']}"}

        # Private SSRF URL blocked
        ssrf_resp = await client.post(
            "/v1/webhooks",
            headers=headers,
            json={"url": "http://127.0.0.1:9000/hook", "events": ["run.completed"]},
        )
        assert ssrf_resp.status_code == 403

        # Create valid public HTTPS webhook
        wh_resp = await client.post(
            "/v1/webhooks",
            headers=headers,
            json={
                "url": "https://hooks.example.com/saasagent",
                "description": "Production webhook",
                "events": ["run.completed"],
            },
        )
        assert wh_resp.status_code == 201
        wh = wh_resp.json()
        secret = wh["signing_secret"]
        assert secret and secret.startswith("whsec_")

        # Synchronous test ping + HMAC signature validation
        ping_resp = await client.post(f"/v1/webhooks/{wh['id']}/test", headers=headers)
        assert ping_resp.status_code == 200
        assert ping_resp.json()["status"] == "delivered"
        assert ping_resp.json()["last_status_code"] == 200
        assert len(received_requests) == 1
        _url, hdrs, body = received_requests[0]
        ts = int(hdrs["x-saasagent-timestamp"])
        expected_sig = sign_webhook_payload(secret=secret, timestamp=ts, body_bytes=body)
        assert hmac.compare_digest(hdrs["x-saasagent-signature"], expected_sig)

        # Trigger a real run.completed webhook delivery
        agent = (
            await client.post(
                "/v1/agents",
                headers=headers,
                json={"slug": "wh-agent", "name": "WH Agent", "model_provider": "mock"},
            )
        ).json()
        conv = (
            await client.post(
                "/v1/conversations",
                headers=headers,
                json={"agent_id": agent["id"], "title": "WH Run"},
            )
        ).json()
        run = (
            await client.post(
                f"/v1/conversations/{conv['id']}/runs",
                headers=headers,
                json={"message": "Ping webhook on completion"},
            )
        ).json()
        done = await _wait_for_run_terminal(client, headers, run["id"])
        assert done["status"] == "completed"

        # Wait briefly for async background delivery task to finish
        deadline = asyncio.get_running_loop().time() + 5.0
        while asyncio.get_running_loop().time() < deadline:
            deliveries = (
                await client.get(f"/v1/webhooks/{wh['id']}/deliveries", headers=headers)
            ).json()
            completed_deliv = [d for d in deliveries if d["event_type"] == "run.completed"]
            if completed_deliv and completed_deliv[0]["status"] == "delivered":
                break
            await asyncio.sleep(0.1)
        else:
            raise AssertionError("Webhook run.completed delivery did not complete in time")

        assert completed_deliv[0]["payload"]["run_id"] == run["id"]
    finally:
        dispatcher.set_transport(None)
