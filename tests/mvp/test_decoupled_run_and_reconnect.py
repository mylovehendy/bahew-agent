"""Tests for Requirement #4:
- Run lifecycle is strictly decoupled from SSE connections
- PostgreSQL persists Run status and events (`run_events`)
- Redis Streams distributes live events
- Reconnection via `Last-Event-ID` or `after_seq` replays missed events in exact sequence order
"""

from __future__ import annotations

import asyncio
from ag_ui.core import EventType
import pytest

from tests.conftest import parse_sse_frames


@pytest.mark.asyncio
async def test_decoupled_run_completes_without_sse_and_supports_last_event_id_reconnect(
    app_client,
) -> None:
    """Trigger a Run asynchronously (202 Accepted), wait for background completion, and reconnect from seq=3."""
    _app, client = app_client

    t = (
        await client.post("/v1/apps", json={"slug": "reconnect-t", "name": "Reconnect"})
    ).json()
    headers = {"Authorization": f"Bearer {t['access_token']}"}
    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={"slug": "stream-bot", "name": "Stream Bot"},
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"]},
        )
    ).json()

    # 1. Start Run without SSE connection (HTTP 202 Accepted)
    start_resp = await client.post(
        f"/v1/conversations/{conv['id']}/runs",
        headers=headers,
        json={"message": "Decoupled background execution test"},
    )
    assert start_resp.status_code == 202
    run_id = start_resp.json()["id"]

    # 2. Poll GET /v1/runs/{run_id} until completed in background Worker
    for _ in range(30):
        status_resp = await client.get(f"/v1/runs/{run_id}", headers=headers)
        assert status_resp.status_code == 200
        if status_resp.json()["status"] == "completed":
            break
        await asyncio.sleep(0.05)

    final_run = (await client.get(f"/v1/runs/{run_id}", headers=headers)).json()
    assert final_run["status"] == "completed"
    total_events = final_run["last_event_seq"]
    assert total_events >= 5
    assert final_run["checkpoint_seq"] == total_events

    # 3. Connect to SSE from the beginning (after_seq=0) to get all frames
    full_sse = await client.get(f"/v1/runs/{run_id}/events", headers=headers)
    all_frames = parse_sse_frames(full_sse.text)
    assert len(all_frames) == total_events
    assert [f["id"] for f in all_frames] == list(range(1, total_events + 1))

    # 4. Simulate client disconnect after seq=3 and reconnect with `Last-Event-ID: 3`
    resumed_sse = await client.get(
        f"/v1/runs/{run_id}/events",
        headers={**headers, "Last-Event-ID": "3"},
    )
    resumed_frames = parse_sse_frames(resumed_sse.text)
    assert [f["id"] for f in resumed_frames] == list(range(4, total_events + 1))
    assert resumed_frames[-1]["data"]["type"] == EventType.RUN_FINISHED.value

    # 5. Verify PostgreSQL persisted event history matches
    history_resp = await client.get(
        f"/v1/runs/{run_id}/events/history?after_seq=3",
        headers=headers,
    )
    assert history_resp.status_code == 200
    history_items = history_resp.json()
    assert [item["seq"] for item in history_items] == list(range(4, total_events + 1))


@pytest.mark.asyncio
async def test_postgres_outbox_consistency_and_redis_failure_recovery(
    app_client,
) -> None:
    """Verify Requirement #3:
    - PostgreSQL Outbox (`run_events`) is the single authoritative persistence store for ALL events
      (including every `TEXT_MESSAGE_CONTENT` delta).
    - Even if Redis loses all data (`FLUSHDB` / failure), SSE replay and history endpoints recover
      100% of events from PostgreSQL in exact sequence order, and `rebuild_redis_stream_from_postgres`
      reconstructs the Redis Stream.
    """
    app, client = app_client
    import uuid

    t = (
        await client.post("/v1/apps", json={"slug": "outbox-t", "name": "Outbox"})
    ).json()
    headers = {"Authorization": f"Bearer {t['access_token']}"}
    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={"slug": "outbox-bot", "name": "Outbox Bot"},
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"]},
        )
    ).json()

    # 1. Run a streaming turn
    sse_resp = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json={"message": "Outbox durability verification test"},
    )
    assert sse_resp.status_code == 200
    run_id = sse_resp.headers["X-Run-Id"]
    original_frames = parse_sse_frames(sse_resp.text)
    assert len(original_frames) >= 5

    # Verify text deltas are persisted in PostgreSQL `run_events`
    pg_history = (
        await client.get(f"/v1/runs/{run_id}/events/history", headers=headers)
    ).json()
    assert len(pg_history) == len(original_frames)
    delta_events_in_pg = [
        e for e in pg_history if e["event_type"] == EventType.TEXT_MESSAGE_CONTENT.value
    ]
    assert len(delta_events_in_pg) >= 2

    # 2. Simulate complete Redis data loss (wiping all Redis Streams and keys)
    redis_manager = app.state.redis_manager
    await redis_manager.client.flushdb()
    stream_key = redis_manager.stream_key(run_id)
    assert await redis_manager.client.xlen(stream_key) == 0

    # 3. Reconnect via SSE after Redis data loss -> must recover 100% of events from PostgreSQL!
    recovered_sse = await client.get(f"/v1/runs/{run_id}/events", headers=headers)
    assert recovered_sse.status_code == 200
    recovered_frames = parse_sse_frames(recovered_sse.text)
    assert len(recovered_frames) == len(original_frames)
    assert [f["id"] for f in recovered_frames] == [f["id"] for f in original_frames]
    assert [f["data"] for f in recovered_frames] == [f["data"] for f in original_frames]

    # 4. Rebuild Redis Stream from PostgreSQL Outbox and verify stream length matches
    rebuilt_count = await app.state.event_engine.rebuild_redis_stream_from_postgres(
        app_id=uuid.UUID(t["app_id"]),
        run_id=uuid.UUID(run_id),
    )
    assert rebuilt_count == len(original_frames)
    assert await redis_manager.client.xlen(stream_key) == len(original_frames)
