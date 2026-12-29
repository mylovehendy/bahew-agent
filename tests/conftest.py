"""Pytest fixtures wired to real PostgreSQL and Redis (Zero SQLite)."""

from __future__ import annotations

from collections.abc import AsyncGenerator
import json
from typing import Any

from asgi_lifespan import LifespanManager
import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text

from saas_agent.config import Settings
from saas_agent.main import create_app, init_database_schemas

TEST_PLATFORM_ADMIN_KEY = "test-platform-admin-key-for-pytest-suite-2026"


def parse_sse_frames(raw_sse_text: str) -> list[dict[str, Any]]:
    """Parse raw SSE response text into a list of `{id, event, data}` frames."""
    frames: list[dict[str, Any]] = []
    for block in raw_sse_text.replace("\r\n", "\n").split("\n\n"):
        lines = [ln for ln in block.split("\n") if ln.strip() and not ln.startswith(":")]
        if not lines:
            continue
        frame_id = None
        event_name = None
        data_lines: list[str] = []
        for line in lines:
            if line.startswith("id:"):
                frame_id = int(line[len("id:") :].strip())
            elif line.startswith("event:"):
                event_name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].strip())
        if data_lines:
            raw_data = "\n".join(data_lines)
            frames.append(
                {
                    "id": frame_id,
                    "event": event_name,
                    "data": json.loads(raw_data),
                }
            )
    return frames


@pytest.fixture
def test_settings() -> Settings:
    import os

    db_url = os.getenv(
        "SAAS_AGENT_TEST_DATABASE_URL",
        "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/saasagent_test",
    )
    redis_url = os.getenv(
        "SAAS_AGENT_TEST_REDIS_URL",
        "redis://127.0.0.1:6379/1",
    )
    return Settings(
        database_url=db_url,
        redis_url=redis_url,
        platform_admin_api_key=TEST_PLATFORM_ADMIN_KEY,
        default_model_provider="mock",
        default_model_name="mock-adk-model",
        embedding_provider="local",
        memory_extraction_mode="rule",
        run_lease_ttl_seconds=10,
        run_heartbeat_interval_seconds=2,
        recovery_sweep_interval_seconds=60,
    )


@pytest_asyncio.fixture
async def app_client(test_settings: Settings) -> AsyncGenerator[tuple[Any, httpx.AsyncClient], None]:
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None

    app = create_app(test_settings)
    async with LifespanManager(app):
        db_manager = app.state.db_manager
        redis_manager = app.state.redis_manager
        await redis_manager.client.flushdb()
        await init_database_schemas(db_manager)
        async with db_manager.engine.begin() as conn:
            await conn.execute(
                text(
                    "TRUNCATE TABLE platform_gateway_settings, refresh_tokens, apps, platform_users, plans CASCADE"
                )
            )

        default_headers: dict[str, str] = {}
        if test_settings.platform_admin_api_key:
            default_headers["X-Platform-Admin-Key"] = test_settings.platform_admin_api_key

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers=default_headers,
        ) as client:
            yield app, client

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None
