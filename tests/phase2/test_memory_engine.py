"""Tests for Requirement #3:
- Independent Memory Engine implementing ADK `BaseMemoryService`
- Semantic vector retrieval, extraction from ADK events/sessions, update, SHA-256 deduplication, deletion, and user CRUD APIs
- Strict multi-tenant memory isolation
"""

from __future__ import annotations

import asyncio
import uuid

from google.adk.events.event import Event as ADKEvent
from google.genai import types
import pytest


@pytest.mark.asyncio
async def test_memory_engine_crud_dedup_semantic_search_and_tenant_isolation(
    app_client,
) -> None:
    """Verify user memory creation, SHA-256 deduplication, semantic search, update, delete, and tenant isolation."""
    app, client = app_client

    # Tenant A & Tenant B
    ta = (
        await client.post("/v1/apps", json={"slug": "mem-alpha", "name": "Alpha"})
    ).json()
    tb = (
        await client.post("/v1/apps", json={"slug": "mem-beta", "name": "Beta"})
    ).json()
    headers_a = {"Authorization": f"Bearer {ta['access_token']}"}
    headers_b = {"Authorization": f"Bearer {tb['access_token']}"}

    # 1. Create memory items in Tenant A
    m1 = await client.post(
        "/v1/memories",
        headers=headers_a,
        json={
            "content": "User prefers Python 3.12 with FastAPI and PostgreSQL for backend services.",
            "category": "preference",
            "importance": 2.0,
        },
    )
    assert m1.status_code == 201
    m1_data = m1.json()
    assert m1_data["deduplicated"] is False
    mem_id = m1_data["id"]

    # 2. Insert duplicate content (with different casing/whitespace) -> verify SHA-256 deduplication
    m1_dup = await client.post(
        "/v1/memories",
        headers=headers_a,
        json={
            "content": "  user prefers python 3.12 with fastapi and postgresql for backend services. ",
            "category": "preference",
            "importance": 5.0,
        },
    )
    assert m1_dup.status_code == 201
    m1_dup_data = m1_dup.json()
    assert m1_dup_data["id"] == mem_id
    assert m1_dup_data["deduplicated"] is True
    assert m1_dup_data["importance"] == 5.0

    # Add a second distinct memory
    m2 = await client.post(
        "/v1/memories",
        headers=headers_a,
        json={
            "content": "User is allergic to peanuts and prefers oat milk latte.",
            "category": "personal",
            "importance": 3.0,
        },
    )
    assert m2.status_code == 201

    # 3. Semantic search for backend stack
    search_resp = await client.post(
        "/v1/memories/search",
        headers=headers_a,
        json={"query": "Python FastAPI PostgreSQL backend", "top_k": 2},
    )
    assert search_resp.status_code == 200
    results = search_resp.json()
    assert len(results) >= 1
    assert results[0]["id"] == mem_id
    assert results[0]["score"] > 0.3

    # 4. Verify Tenant B cannot see or search Tenant A's memories
    b_list = (await client.get("/v1/memories", headers=headers_b)).json()
    assert b_list == []
    b_search = (
        await client.post(
            "/v1/memories/search",
            headers=headers_b,
            json={"query": "Python FastAPI PostgreSQL"},
        )
    ).json()
    assert b_search == []

    # 5. Verify ADK BaseMemoryService interface directly (`add_events_to_memory` & `search_memory`)
    mem_service = app.state.memory_service
    adk_app_name = f"app_{uuid.UUID(ta['app_id']).hex}_a_{uuid.uuid4().hex}"
    adk_user_id = f"app_{uuid.UUID(ta['app_id']).hex}_u_{uuid.UUID(ta['default_user_id']).hex}"

    await mem_service.add_events_to_memory(
        app_name=adk_app_name,
        user_id=adk_user_id,
        events=[
            ADKEvent(
                author="user",
                content=types.Content(
                    role="user",
                    parts=[
                        types.Part(text="Hidden internal thought", thought=True),
                        types.Part.from_text(
                            text="Production cluster is deployed in Tokyo region ap-northeast-1."
                        ),
                    ],
                ),
            )
        ],
    )
    adk_search = await mem_service.search_memory(
        app_name=adk_app_name,
        user_id=adk_user_id,
        query="Tokyo region ap-northeast-1",
    )
    assert len(adk_search.memories) >= 1
    texts = [m.content.parts[0].text for m in adk_search.memories]
    assert any("Tokyo region ap-northeast-1" in t for t in texts)
    # Hidden thought must never be extracted into memory
    assert not any("Hidden internal thought" in t for t in texts)

    # 6. Update and delete memory via REST API
    upd_resp = await client.put(
        f"/v1/memories/{mem_id}",
        headers=headers_a,
        json={
            "content": "User prefers Python 3.12, FastAPI, PostgreSQL 17, and Redis Streams.",
            "importance": 8.0,
        },
    )
    assert upd_resp.status_code == 200
    assert "Redis Streams" in upd_resp.json()["content"]

    del_resp = await client.delete(f"/v1/memories/{mem_id}", headers=headers_a)
    assert del_resp.status_code == 204


@pytest.mark.asyncio
async def test_agent_with_memory_enabled_auto_ingests_session_turns(
    app_client,
) -> None:
    """Verify running an Agent with `memory_enabled=True` automatically extracts conversation turns into MemoryEngine."""
    _app, client = app_client

    t = (
        await client.post("/v1/apps", json={"slug": "auto-mem-t", "name": "AutoMem"})
    ).json()
    headers = {"Authorization": f"Bearer {t['access_token']}"}
    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "mem-assistant",
                "name": "Memory Assistant",
                "memory_enabled": True,
            },
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"]},
        )
    ).json()

    run_resp = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json={"message": "Remember that our release deadline is December 15."},
    )
    assert run_resp.status_code == 200

    # Wait briefly for post-run memory ingestion to complete
    for _ in range(20):
        mems = (await client.get("/v1/memories", headers=headers)).json()
        if len(mems) >= 1:
            break
        await asyncio.sleep(0.05)

    mems = (await client.get("/v1/memories", headers=headers)).json()
    assert len(mems) >= 1
    assert any("December 15" in m["content"] for m in mems)
