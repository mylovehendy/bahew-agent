"""Phase 3 tests: P0 production hardening audit fixes.

Covers:
1. API/Worker decoupling via Redis `agui:run:dispatch_queue` + atomic `claim_queued_run`
   + PostgreSQL stale `queued` Run recovery fallback.
2. Graceful drain window on `RunExecutionCoordinator.shutdown()` and `WebhookDispatcher.shutdown()`
   + crash recovery for `pending` `webhook_deliveries` respecting `max_attempts`.
3. Public Platform Auth sliding-window rate limiting (`/register`, `/login`).
4. Streaming bounded file upload rejecting oversized payloads early + reusing `app.state.file_blob_store`.
5. Serialized concurrent Run quota (`max_concurrent_runs`) and storage quota enforcement under burst.
6. SQL pushdown accuracy for `/v1/platform/dashboard/overview`,
   `/v1/platform/dashboard/apps/{id}/analytics`, and `/v1/usage/analytics` (`day`/`agent`/`model`).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import uuid

from asgi_lifespan import LifespanManager
import httpx
import pytest
from sqlalchemy import select, text

from saas_agent.config import Settings
from saas_agent.domain.models import (
    AppModel,
    RunModel,
    RunStatus,
    UsageRecordModel,
    WebhookDeliveryModel,
    WebhookEndpointModel,
)
from saas_agent.domain.repositories import RunRepository
from saas_agent.main import create_app


@pytest.mark.asyncio
async def test_p0_1_api_node_dispatches_run_to_redis_and_worker_claims_once(
    test_settings: Settings,
) -> None:
    """Verify API-only node enqueues Runs to Redis, Worker claims atomically once, and sweeper recovers lost queue entries."""
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None
    api_settings = test_settings.model_copy(
        update={
            "enable_background_workers": False,
            "worker_id": "api-node-01",
        }
    )
    api_app = create_app(api_settings)
    async with LifespanManager(api_app):
        await api_app.state.redis_manager.client.flushdb()
        async with api_app.state.db_manager.engine.begin() as conn:
            await conn.execute(
                text(
                    "TRUNCATE TABLE platform_gateway_settings, refresh_tokens, apps, platform_users, plans CASCADE"
                )
            )

        transport = httpx.ASGITransport(app=api_app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Platform-Admin-Key": api_settings.platform_admin_api_key or ""},
        ) as client:
            app_data = (
                await client.post("/v1/apps", json={"slug": "split-run-app", "name": "Split Run App"})
            ).json()
            headers = {"Authorization": f"Bearer {app_data['access_token']}"}
            agent = (
                await client.post(
                    "/v1/agents",
                    headers=headers,
                    json={"slug": "split-bot", "name": "Split Bot", "model_provider": "mock"},
                )
            ).json()
            conv = (
                await client.post(
                    "/v1/conversations",
                    headers=headers,
                    json={"agent_id": agent["id"]},
                )
            ).json()

            # API node creates run -> stays queued locally and pushes to Redis queue
            run_resp = await client.post(
                f"/v1/conversations/{conv['id']}/runs",
                headers=headers,
                json={"message": "hello worker"},
            )
            assert run_resp.status_code == 202
            run_data = run_resp.json()
            run_id = uuid.UUID(run_data["id"])
            app_id = uuid.UUID(app_data["app_id"])
            assert run_data["status"] == "queued"
            assert len(api_app.state.coordinator._active_tasks) == 0

            redis_mgr = api_app.state.redis_manager
            assert await redis_mgr.client.llen(redis_mgr.RUN_DISPATCH_QUEUE_KEY) == 1

            # Worker node consumes dispatch descriptor and executes Run
            worker_settings = test_settings.model_copy(
                update={"enable_background_workers": True, "worker_id": "worker-node-02"}
            )
            worker_app = create_app(worker_settings)
            async with LifespanManager(worker_app):
                finished = None
                for _ in range(100):
                    r = await client.get(f"/v1/runs/{run_id}", headers=headers)
                    assert r.status_code == 200
                    cur = r.json()
                    if cur["status"] in ("completed", "failed"):
                        finished = cur
                        break
                    await asyncio.sleep(0.05)
                assert finished is not None
                assert finished["status"] == "completed"
                assert finished["worker_id"] == "worker-node-02"

                # Duplicate claim attempt must return None
                async with worker_app.state.db_manager.session(app_id=app_id) as db_sess:
                    second_claim = await RunRepository(db_sess).claim_queued_run(
                        app_id=app_id,
                        run_id=run_id,
                        worker_id="worker-node-03",
                        lease_ttl_seconds=30,
                    )
                    assert second_claim is None

                # Simulate Redis queue loss: stop consumer briefly, enqueue & delete Redis key,
                # age the queued row, then confirm recovery sweeper picks it up from PostgreSQL.
                consumer_task = worker_app.state.coordinator._queue_consumer_task
                if consumer_task is not None:
                    consumer_task.cancel()
                    try:
                        await consumer_task
                    except (asyncio.CancelledError, Exception):
                        pass
                lost_run_resp = await client.post(
                    f"/v1/conversations/{conv['id']}/runs",
                    headers=headers,
                    json={"message": "survive redis queue loss"},
                )
                assert lost_run_resp.status_code == 202
                lost_run_id = uuid.UUID(lost_run_resp.json()["id"])
                await redis_mgr.client.delete(redis_mgr.RUN_DISPATCH_QUEUE_KEY)
                async with api_app.state.db_manager.session(app_id=app_id) as db_sess:
                    lost_row = await db_sess.get(RunModel, lost_run_id)
                    assert lost_row is not None
                    assert lost_row.status == "queued"
                    lost_row.created_at = datetime.now(timezone.utc) - timedelta(seconds=30)
                    await db_sess.flush()

                recovered = await worker_app.state.recovery_manager.sweep_expired_runs()
                assert lost_run_id in recovered

                lost_finished = None
                for _ in range(100):
                    r = await client.get(f"/v1/runs/{lost_run_id}", headers=headers)
                    cur = r.json()
                    if cur["status"] in ("completed", "failed"):
                        lost_finished = cur
                        break
                    await asyncio.sleep(0.05)
                assert lost_finished is not None
                assert lost_finished["status"] == "completed"


@pytest.mark.asyncio
async def test_p0_2_graceful_shutdown_drains_inflight_run_and_webhook_recovery(
    app_client,
) -> None:
    """Verify shutdown drains short in-flight tasks without cancelling and recovers pending webhooks."""
    app, client = app_client
    coordinator = app.state.coordinator
    dispatcher = app.state.webhook_dispatcher

    # 1. Verify coordinator.shutdown waits for a short in-flight task to finish naturally
    completed = False

    async def _short_task() -> None:
        nonlocal completed
        await asyncio.sleep(0.15)
        completed = True

    fake_run_id = uuid.uuid4()
    t = asyncio.create_task(_short_task())
    coordinator._active_tasks[fake_run_id] = t
    t.add_done_callback(lambda _x: coordinator._active_tasks.pop(fake_run_id, None))

    await coordinator.shutdown(drain_timeout_seconds=3.0)
    assert completed is True
    assert not t.cancelled()
    coordinator._draining = False

    # 2. Verify pending webhook deliveries left behind by crash/restart are recovered once
    app_data = (
        await client.post("/v1/apps", json={"slug": "wh-rec-app", "name": "WH Rec App"})
    ).json()
    app_id = uuid.UUID(app_data["app_id"])
    vault = app.state.credential_vault

    received: list[dict] = []

    def _mock_handler(req: httpx.Request) -> httpx.Response:
        received.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True})

    dispatcher.set_transport(httpx.MockTransport(_mock_handler))
    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        ep = WebhookEndpointModel(
            app_id=app_id,
            url="https://example.com/hook",
            encrypted_secret=vault.encrypt_secret("whsec_test_recovery"),
            events=["run.completed"],
            is_active=True,
        )
        db_sess.add(ep)
        await db_sess.flush()

        d_stale = WebhookDeliveryModel(
            app_id=app_id,
            webhook_id=ep.id,
            event_type="run.completed",
            payload={"run_id": "stale-1"},
            status="pending",
            attempt_count=2,
            max_attempts=3,
            next_retry_at=datetime.now(timezone.utc) - timedelta(seconds=10),
        )
        d_exhausted = WebhookDeliveryModel(
            app_id=app_id,
            webhook_id=ep.id,
            event_type="run.completed",
            payload={"run_id": "exhausted-2"},
            status="pending",
            attempt_count=3,
            max_attempts=3,
            next_retry_at=datetime.now(timezone.utc) - timedelta(seconds=10),
        )
        db_sess.add_all([d_stale, d_exhausted])
        await db_sess.flush()
        stale_id = d_stale.id
        exhausted_id = d_exhausted.id

    recovered_ids = await app.state.recovery_manager.sweep_pending_webhooks()
    assert stale_id in recovered_ids
    assert exhausted_id not in recovered_ids

    await dispatcher.shutdown(drain_timeout_seconds=3.0)
    dispatcher._draining = False

    assert len(received) == 1
    assert received[0]["data"]["run_id"] == "stale-1"

    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        row = await db_sess.scalar(
            select(WebhookDeliveryModel).where(WebhookDeliveryModel.id == stale_id)
        )
        assert row is not None
        assert row.status == "delivered"
        # Resumed from attempt_count=2, so single success reaches exactly 3 (== max_attempts)
        assert row.attempt_count == 3
        assert row.next_retry_at is None


@pytest.mark.asyncio
async def test_p0_3_platform_auth_rate_limit_blocks_brute_force(app_client) -> None:
    """Verify `/v1/platform/auth/register` and `/login` enforce sliding-window 429 limits."""
    app, client = app_client
    app.state.auth_rate_limits = {
        "register_ip": 2,
        "login_ip": 10,
        "login_id": 2,
    }

    r1 = await client.post(
        "/v1/platform/auth/register",
        json={"email": "rl1@example.com", "password": "Password123!", "display_name": "U1"},
    )
    assert r1.status_code == 201
    r2 = await client.post(
        "/v1/platform/auth/register",
        json={"email": "rl2@example.com", "password": "Password123!", "display_name": "U2"},
    )
    assert r2.status_code == 201
    r3 = await client.post(
        "/v1/platform/auth/register",
        json={"email": "rl3@example.com", "password": "Password123!", "display_name": "U3"},
    )
    assert r3.status_code == 429
    assert r3.json()["error"]["code"] == "QUOTA_EXCEEDED"

    # Account-level login brute force limit
    l1 = await client.post(
        "/v1/platform/auth/login",
        json={"email": "rl1@example.com", "password": "wrong-password"},
    )
    assert l1.status_code == 401
    l2 = await client.post(
        "/v1/platform/auth/login",
        json={"email": "RL1@EXAMPLE.COM", "password": "wrong-password"},
    )
    assert l2.status_code == 401
    l3 = await client.post(
        "/v1/platform/auth/login",
        json={"email": "rl1@example.com", "password": "Password123!"},
    )
    assert l3.status_code == 429
    assert l3.json()["error"]["code"] == "QUOTA_EXCEEDED"


@pytest.mark.asyncio
async def test_p0_3_file_upload_streaming_rejects_oversized_early_and_reuses_blob_store(
    app_client,
    monkeypatch,
) -> None:
    """Verify bounded chunked upload aborts early on oversized files and reuses `app.state.file_blob_store`."""
    from fastapi import UploadFile
    from saas_agent.api_gateway.routers import files as files_router
    from saas_agent.domain.exceptions import DomainError

    app, client = app_client

    # 1. Verify _read_upload_bounded stops reading once max_bytes is exceeded
    class _CountingUploadFile:
        def __init__(self, chunk_size: int, total_chunks: int) -> None:
            self.chunk_size = chunk_size
            self.remaining = total_chunks
            self.reads = 0

        async def read(self, size: int = -1) -> bytes:
            if self.remaining <= 0:
                return b""
            self.reads += 1
            self.remaining -= 1
            return b"x" * self.chunk_size

    fake_upload = _CountingUploadFile(chunk_size=1024, total_chunks=100)
    with pytest.raises(DomainError, match="max_upload_bytes"):
        await files_router._read_upload_bounded(fake_upload, max_bytes=2048, chunk_size=1024)  # type: ignore[arg-type]
    # Should abort on chunk 3 (3072 > 2048), NOT read all 100 chunks
    assert fake_upload.reads == 3

    # 2. Verify app.state.file_blob_store is reused without calling create_blob_store per request
    class _InMemoryBlobStore:
        def __init__(self) -> None:
            self.data: dict[str, bytes] = {}
            self.puts = 0
            self.gets = 0
            self.deletes = 0

        async def put_bytes(self, *, key: str, data: bytes, mime_type: str | None) -> str:
            self.puts += 1
            self.data[key] = data
            return f"mem://{key}"

        async def get_bytes(self, *, key: str) -> bytes | None:
            self.gets += 1
            return self.data.get(key)

        async def delete_bytes(self, *, key: str) -> None:
            self.deletes += 1
            self.data.pop(key, None)

    mem_store = _InMemoryBlobStore()
    app.state.settings = app.state.settings.model_copy(
        update={"artifact_storage_backend": "s3"}
    )
    app.state.file_blob_store = mem_store

    def _boom(_settings):
        raise AssertionError("create_blob_store must not be called when app.state.file_blob_store is set")

    monkeypatch.setattr(files_router, "create_blob_store", _boom)

    app_data = (
        await client.post("/v1/apps", json={"slug": "blob-reuse-app", "name": "Blob Reuse"})
    ).json()
    headers = {"Authorization": f"Bearer {app_data['access_token']}"}
    up = await client.post(
        "/v1/files",
        headers=headers,
        files={"file": ("hello.txt", b"hello cached store", "text/plain")},
    )
    assert up.status_code == 201
    fid = up.json()["id"]
    assert mem_store.puts == 1

    dl = await client.get(f"/v1/files/{fid}/content", headers=headers)
    assert dl.status_code == 200
    assert dl.content == b"hello cached store"
    assert mem_store.gets == 1

    de = await client.delete(f"/v1/files/{fid}", headers=headers)
    assert de.status_code == 204
    assert mem_store.deletes == 1

    # Confirm UploadFile import is clean
    assert UploadFile is not None


@pytest.mark.asyncio
async def test_p0_3_concurrent_run_and_storage_quotas_serialized_under_burst(
    app_client,
) -> None:
    """Verify `apps FOR UPDATE` prevents concurrent bursts from exceeding run or storage quotas."""
    app, client = app_client
    app_data = (
        await client.post(
            "/v1/apps",
            json={
                "slug": "burst-quota-app",
                "name": "Burst Quota App",
                "rpm_limit": 100,
                "max_concurrent_runs": 2,
            },
        )
    ).json()
    app_id = uuid.UUID(app_data["app_id"])
    headers = {"Authorization": f"Bearer {app_data['access_token']}"}
    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={"slug": "burst-bot", "name": "Burst Bot", "model_provider": "mock"},
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"]},
        )
    ).json()

    # Keep spawned tasks paused on DB row limit by holding enable_background_workers=False
    # so queued rows accurately test concurrent start_run admission serialization.
    old_flag = app.state.settings.enable_background_workers
    app.state.settings.enable_background_workers = False
    try:
        run_results = await asyncio.gather(
            *[
                client.post(
                    f"/v1/conversations/{conv['id']}/runs",
                    headers=headers,
                    json={"message": f"burst-{i}"},
                )
                for i in range(6)
            ]
        )
    finally:
        app.state.settings.enable_background_workers = old_flag

    statuses = [r.status_code for r in run_results]
    assert statuses.count(202) == 2
    assert statuses.count(429) == 4

    # Configure storage quota = 250 bytes, burst 5 x 100-byte uploads -> exactly 2 succeed
    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        app_row = await db_sess.get(AppModel, app_id)
        assert app_row is not None
        app_row.settings = {**(app_row.settings or {}), "storage_quota_bytes": 250}
        await db_sess.flush()

    upload_results = await asyncio.gather(
        *[
            client.post(
                "/v1/files",
                headers=headers,
                files={"file": (f"f{i}.bin", b"a" * 100, "application/octet-stream")},
            )
            for i in range(5)
        ]
    )
    up_statuses = [r.status_code for r in upload_results]
    assert up_statuses.count(201) == 2
    assert up_statuses.count(429) == 3


@pytest.mark.asyncio
async def test_p0_4_dashboard_and_usage_analytics_sql_pushdown_accuracy(
    app_client,
) -> None:
    """Verify SQL-pushed dashboard overview, app analytics, and usage analytics match exact values."""
    app, client = app_client

    dev = (
        await client.post(
            "/v1/platform/auth/register",
            json={
                "email": "sqlagg@example.com",
                "password": "Password123!",
                "display_name": "SQL Agg Dev",
            },
        )
    ).json()
    dev_headers = {"Authorization": f"Bearer {dev['access_token']}"}

    app_data = (
        await client.post(
            "/v1/apps",
            headers=dev_headers,
            json={"slug": "sql-agg-app", "name": "SQL Agg App"},
        )
    ).json()
    app_id = uuid.UUID(app_data["app_id"])
    user_id = uuid.UUID(app_data["default_user_id"])
    app_headers = {"Authorization": f"Bearer {app_data['access_token']}"}

    a1 = (
        await client.post(
            "/v1/agents",
            headers=app_headers,
            json={"slug": "agg-a1", "name": "Agg A1", "model_provider": "mock"},
        )
    ).json()
    a2 = (
        await client.post(
            "/v1/agents",
            headers=app_headers,
            json={"slug": "agg-a2", "name": "Agg A2", "model_provider": "mock"},
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=app_headers,
            json={"agent_id": a1["id"]},
        )
    ).json()
    conv_id = uuid.UUID(conv["id"])
    agent1_id = uuid.UUID(a1["id"])
    agent2_id = uuid.UUID(a2["id"])

    now = datetime.now(timezone.utc)
    day1 = now - timedelta(days=2)
    day2 = now - timedelta(days=1)

    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        binding = await app.state.session_adapter.ensure_session_for_conversation(
            db_sess,
            app_id=app_id,
            user_id=user_id,
            conversation_id=conv_id,
            agent_id=agent1_id,
        )
        # 2 completed (1000ms and 3000ms -> avg 2000ms), 1 running, 1 failed -> total 4, err 0.25
        runs = [
            RunModel(
                app_id=app_id,
                user_id=user_id,
                conversation_id=conv_id,
                agent_id=agent1_id,
                adk_session_id=binding.adk_session_id,
                status=RunStatus.COMPLETED.value,
                started_at=day1,
                finished_at=day1 + timedelta(milliseconds=1000),
                created_at=day1,
            ),
            RunModel(
                app_id=app_id,
                user_id=user_id,
                conversation_id=conv_id,
                agent_id=agent1_id,
                adk_session_id=binding.adk_session_id,
                status=RunStatus.COMPLETED.value,
                started_at=day2,
                finished_at=day2 + timedelta(milliseconds=3000),
                created_at=day2,
            ),
            RunModel(
                app_id=app_id,
                user_id=user_id,
                conversation_id=conv_id,
                agent_id=agent1_id,
                adk_session_id=binding.adk_session_id,
                status=RunStatus.RUNNING.value,
                started_at=day2,
                created_at=day2,
            ),
            RunModel(
                app_id=app_id,
                user_id=user_id,
                conversation_id=conv_id,
                agent_id=agent2_id,
                adk_session_id=binding.adk_session_id,
                status=RunStatus.FAILED.value,
                created_at=day2,
            ),
        ]
        usages = [
            UsageRecordModel(
                app_id=app_id,
                user_id=user_id,
                agent_id=agent1_id,
                conversation_id=conv_id,
                run_id=uuid.uuid4(),
                model_provider="openai",
                model_name="gpt-4o-mini",
                prompt_tokens=100,
                completion_tokens=50,
                total_tokens=150,
                cost_usd_micros=500,
                created_at=day1,
            ),
            UsageRecordModel(
                app_id=app_id,
                user_id=user_id,
                agent_id=agent2_id,
                conversation_id=conv_id,
                run_id=uuid.uuid4(),
                model_provider="gemini",
                model_name="gemini-2.5-flash",
                prompt_tokens=200,
                completion_tokens=100,
                total_tokens=300,
                cost_usd_micros=900,
                created_at=day2,
            ),
            UsageRecordModel(
                app_id=app_id,
                user_id=user_id,
                agent_id=agent1_id,
                conversation_id=conv_id,
                run_id=uuid.uuid4(),
                model_provider="openai",
                model_name="gpt-4o-mini",
                prompt_tokens=50,
                completion_tokens=25,
                total_tokens=75,
                cost_usd_micros=250,
                created_at=day2,
            ),
        ]
        db_sess.add_all(runs + usages)
        await db_sess.flush()

    ov = (await client.get("/v1/platform/dashboard/overview?days=7", headers=dev_headers)).json()
    assert ov["runs"]["total"] == 4
    assert ov["runs"]["active"] == 1
    assert ov["runs"]["failed"] == 1
    assert ov["runs"]["error_rate"] == 0.25
    assert ov["usage"]["total_tokens"] == 525
    assert ov["usage"]["cost_usd_micros"] == 1650
    assert ov["apps"][0]["runs_in_window"] == 4

    aa = (
        await client.get(f"/v1/platform/dashboard/apps/{app_id}/analytics?days=7", headers=dev_headers)
    ).json()
    assert aa["total_runs"] == 4
    assert aa["status_counts"] == {"completed": 2, "running": 1, "failed": 1}
    assert aa["error_rate"] == 0.25
    assert aa["avg_latency_ms"] == 2000.0
    assert aa["total_tokens"] == 525
    assert aa["total_cost_usd_micros"] == 1650
    assert aa["daily_usage"] == [
        {
            "date": day1.date().isoformat(),
            "runs": 1,
            "total_tokens": 150,
            "cost_usd_micros": 500,
        },
        {
            "date": day2.date().isoformat(),
            "runs": 2,
            "total_tokens": 375,
            "cost_usd_micros": 1150,
        },
    ]

    ua_day = (
        await client.get("/v1/usage/analytics?days=7&group_by=day", headers=app_headers)
    ).json()
    assert ua_day["totals"]["runs"] == 3
    assert ua_day["totals"]["prompt_tokens"] == 350
    assert ua_day["totals"]["completion_tokens"] == 175
    assert ua_day["totals"]["total_tokens"] == 525
    assert ua_day["totals"]["cost_usd_micros"] == 1650
    assert len(ua_day["breakdown"]) == 2

    ua_agent = (
        await client.get("/v1/usage/analytics?days=7&group_by=agent", headers=app_headers)
    ).json()
    by_agent = {b["key"]: b for b in ua_agent["breakdown"]}
    assert by_agent[str(agent1_id)]["total_tokens"] == 225
    assert by_agent[str(agent2_id)]["total_tokens"] == 300

    ua_model = (
        await client.get("/v1/usage/analytics?days=7&group_by=model", headers=app_headers)
    ).json()
    by_model = {b["key"]: b for b in ua_model["breakdown"]}
    assert by_model["openai:gpt-4o-mini"]["total_tokens"] == 225
    assert by_model["gemini:gemini-2.5-flash"]["total_tokens"] == 300
