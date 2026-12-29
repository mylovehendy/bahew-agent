"""Phase 3 tests: Multi-instance distributed task locks, cross-worker blueprint invalidation, and Redis memory queue."""

from __future__ import annotations

import asyncio
import uuid

from asgi_lifespan import LifespanManager
import httpx
import pytest
from sqlalchemy import text

from saas_agent.agent_runtime.runner_adapter import ADKRunnerAdapter, _BlueprintCacheEntry
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError
from saas_agent.main import create_app
from saas_agent.memory_engine.postgres_memory_service import PostgresMemoryService


@pytest.mark.asyncio
async def test_redis_distributed_task_lock_exclusivity_and_owner_release(
    app_client,
) -> None:
    """Verify cluster task locks prevent concurrent sweeps across multiple server instances."""
    app, _client = app_client
    redis_mgr = app.state.redis_manager

    assert await redis_mgr.try_acquire_task_lock("recovery_sweep", "worker-a", 30) is True
    assert await redis_mgr.try_acquire_task_lock("recovery_sweep", "worker-b", 30) is False

    # Non-owner release must not steal the lock
    await redis_mgr.release_task_lock("recovery_sweep", "worker-b")
    assert await redis_mgr.try_acquire_task_lock("recovery_sweep", "worker-b", 30) is False

    # Owner release frees lock for worker-b
    await redis_mgr.release_task_lock("recovery_sweep", "worker-a")
    assert await redis_mgr.try_acquire_task_lock("recovery_sweep", "worker-b", 30) is True
    await redis_mgr.release_task_lock("recovery_sweep", "worker-b")


@pytest.mark.asyncio
async def test_cross_process_blueprint_cache_invalidation_via_redis_pubsub(
    app_client,
) -> None:
    """Verify PATCH /v1/agents/{id} broadcasts Redis Pub/Sub invalidation to sibling adapter instances."""
    app, client = app_client
    redis_mgr = app.state.redis_manager

    sibling = ADKRunnerAdapter(
        session_adapter=app.state.session_adapter,
        memory_service=app.state.memory_service,
        artifact_service=app.state.artifact_service,
        credential_service=app.state.credential_service,
        settings=app.state.settings,
    )
    sibling.start_cache_invalidation_listener(redis_mgr)
    try:
        # Give pubsub subscription a moment to attach
        await asyncio.sleep(0.15)

        app_data = (
            await client.post("/v1/apps", json={"slug": "pub-cache-app", "name": "Pub Cache App"})
        ).json()
        headers = {"Authorization": f"Bearer {app_data['access_token']}"}
        agent = (
            await client.post(
                "/v1/agents",
                headers=headers,
                json={"slug": "cached-bot", "name": "Cached Bot", "model_provider": "mock"},
            )
        ).json()

        fake_node = type("FakeNode", (), {"name": "cached_bot"})()
        cache_key = (app_data["app_id"], agent["id"], 1, "hash", False, "cred")
        sibling._blueprint_cache[cache_key] = _BlueprintCacheEntry(
            cache_key=cache_key, root_node=fake_node
        )
        assert len(sibling._blueprint_cache) == 1

        patch_resp = await client.patch(
            f"/v1/agents/{agent['id']}",
            headers=headers,
            json={"instruction": "Updated instruction across cluster"},
        )
        assert patch_resp.status_code == 200

        for _ in range(30):
            if cache_key not in sibling._blueprint_cache:
                break
            await asyncio.sleep(0.05)

        assert cache_key not in sibling._blueprint_cache
    finally:
        await sibling.close()


@pytest.mark.asyncio
async def test_durable_redis_memory_queue_survives_api_worker_split(
    test_settings: Settings,
) -> None:
    """Verify API node (`enable_background_workers=False`) enqueues to Redis and Worker node extracts."""
    from google.genai import types
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None
    api_settings = test_settings.model_copy(
        update={
            "enable_background_workers": False,
            "memory_async_background": True,
        }
    )
    api_app = create_app(api_settings)
    async with LifespanManager(api_app):
        await api_app.state.redis_manager.client.flushdb()
        async with api_app.state.db_manager.engine.begin() as conn:
            await conn.execute(
                text("TRUNCATE TABLE refresh_tokens, apps, platform_users, plans CASCADE")
            )

        transport = httpx.ASGITransport(app=api_app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Platform-Admin-Key": api_settings.platform_admin_api_key or ""},
        ) as client:
            app_data = (
                await client.post("/v1/apps", json={"slug": "split-mem-app", "name": "Split Mem"})
            ).json()
            headers = {"Authorization": f"Bearer {app_data['access_token']}"}
            agent = (
                await client.post(
                    "/v1/agents",
                    headers=headers,
                    json={
                        "slug": "mem-split-bot",
                        "name": "Mem Split Bot",
                        "model_provider": "mock",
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

            # Create an ADK session with a real event and enqueue via API node (worker disabled)
            app_id = uuid.UUID(app_data["app_id"])
            user_id = uuid.UUID(app_data["default_user_id"])
            agent_id = uuid.UUID(agent["id"])
            async with api_app.state.db_manager.session(app_id=app_id) as db_sess:
                binding = await api_app.state.session_adapter.ensure_session_for_conversation(
                    db_sess,
                    app_id=app_id,
                    user_id=user_id,
                    conversation_id=uuid.UUID(conv["id"]),
                    agent_id=agent_id,
                )
            adk_sess = await api_app.state.session_adapter.adk_db_service.get_session(
                app_name=binding.adk_app_name,
                user_id=binding.adk_user_id,
                session_id=binding.adk_session_id,
            )
            assert adk_sess is not None
            from google.adk.events.event import Event as ADKEvent

            await api_app.state.session_adapter.adk_db_service.append_event(
                adk_sess,
                ADKEvent(
                    author="user",
                    content=types.Content(
                        role="user",
                        parts=[types.Part.from_text(text="Remember that I deploy on Kubernetes clusters.")],
                    ),
                ),
            )
            refreshed = await api_app.state.session_adapter.adk_db_service.get_session(
                app_name=binding.adk_app_name,
                user_id=binding.adk_user_id,
                session_id=binding.adk_session_id,
            )
            assert refreshed is not None
            await api_app.state.memory_service.enqueue_session_ingestion(refreshed)
            assert (
                await api_app.state.redis_manager.client.llen(
                    api_app.state.redis_manager.MEMORY_INGEST_QUEUE_KEY
                )
                == 1
            )

            # Separate Worker-mode MemoryService picks up from Redis and writes to PostgreSQL
            worker_mem = PostgresMemoryService(
                api_app.state.db_manager,
                settings=test_settings.model_copy(
                    update={"enable_background_workers": True, "memory_async_background": True}
                ),
                credential_vault=api_app.state.credential_vault,
                redis_manager=api_app.state.redis_manager,
                session_adapter=api_app.state.session_adapter,
            )
            worker_mem.start_background_worker()
            try:
                await worker_mem.flush_pending_ingestions(timeout=5.0)
            finally:
                await worker_mem.stop_background_worker()

            mems = (await client.get("/v1/memories", headers=headers)).json()
            assert any("Kubernetes" in m["content"] for m in mems)


@pytest.mark.asyncio
async def test_schema_init_mode_alembic_only_and_invalid_mode_fails_loud(
    test_settings: Settings,
) -> None:
    """Verify `schema_init_mode='alembic_only'` skips runtime DDL and unknown mode fails loud."""
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None
    bad_app = create_app(test_settings.model_copy(update={"schema_init_mode": "invalid_mode"}))
    with pytest.raises(DomainError):
        async with LifespanManager(bad_app):
            pass

    alembic_only_app = create_app(
        test_settings.model_copy(
            update={"schema_init_mode": "alembic_only", "enable_background_workers": False}
        )
    )
    async with LifespanManager(alembic_only_app):
        assert alembic_only_app.state.recovery_manager._sweep_task is None
        assert alembic_only_app.state.sandbox_manager._reaper_task is None
        assert alembic_only_app.state.runner_adapter._invalidation_task is not None
