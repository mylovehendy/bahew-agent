"""Redis async client wrapper for Streams, Pub/Sub control channels, and leases."""

from __future__ import annotations

from typing import Any, Optional

import redis.asyncio as aioredis

from saas_agent.config import Settings, get_settings


class RedisManager:
    """Manages async Redis connection pool for Event Streams, leases, and rate limiting."""

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self._settings = settings or get_settings()
        self._client: Optional[aioredis.Redis] = None

    @property
    def client(self) -> aioredis.Redis:
        if self._client is None:
            self._client = aioredis.from_url(
                self._settings.redis_url,
                decode_responses=True,
                health_check_interval=15,
            )
        return self._client

    BLUEPRINT_INVALIDATION_CHANNEL = "agui:cache:blueprint:invalidate"
    PLATFORM_GATEWAY_RELOAD_CHANNEL = "agui:cache:platform_gateways:reload"
    CORS_RELOAD_CHANNEL = "agui:cache:cors:reload"
    MEMORY_INGEST_QUEUE_KEY = "agui:memory:ingest_queue"
    RUN_DISPATCH_QUEUE_KEY = "agui:run:dispatch_queue"

    @staticmethod
    def stream_key(run_id: str) -> str:
        return f"agui:stream:run:{run_id}"

    @staticmethod
    def control_channel(run_id: str) -> str:
        return f"agui:control:run:{run_id}"

    @staticmethod
    def lease_key(run_id: str) -> str:
        return f"agui:lease:run:{run_id}"

    @staticmethod
    def seq_key(run_id: str) -> str:
        return f"agui:seq:run:{run_id}"

    @staticmethod
    def task_lock_key(lock_name: str) -> str:
        return f"agui:lock:task:{lock_name}"

    async def try_acquire_task_lock(
        self,
        lock_name: str,
        owner_id: str,
        ttl_seconds: int,
    ) -> bool:
        """Try to acquire an exclusive cluster-wide periodic task lock in Redis."""
        key = self.task_lock_key(lock_name)
        acquired = await self.client.set(
            key,
            owner_id,
            ex=max(1, int(ttl_seconds)),
            nx=True,
        )
        return bool(acquired)

    async def release_task_lock(self, lock_name: str, owner_id: str) -> None:
        """Release a cluster task lock only if still owned by `owner_id`."""
        key = self.task_lock_key(lock_name)
        script = """
        if redis.call('GET', KEYS[1]) == ARGV[1] then
            return redis.call('DEL', KEYS[1])
        end
        return 0
        """
        await self.client.eval(script, 1, key, owner_id)

    async def acquire_or_refresh_lease(
        self,
        run_id: str,
        worker_id: str,
        ttl_seconds: int,
    ) -> bool:
        """Acquire or refresh a distributed worker lease on a Run in Redis."""
        key = self.lease_key(run_id)
        script = """
        local current = redis.call('GET', KEYS[1])
        if current == false or current == ARGV[1] then
            redis.call('SET', KEYS[1], ARGV[1], 'EX', tonumber(ARGV[2]))
            return 1
        end
        return 0
        """
        res = await self.client.eval(script, 1, key, worker_id, str(ttl_seconds))
        return bool(res)

    async def release_lease(self, run_id: str, worker_id: str) -> None:
        """Release the lease only if still owned by worker_id."""
        key = self.lease_key(run_id)
        script = """
        if redis.call('GET', KEYS[1]) == ARGV[1] then
            return redis.call('DEL', KEYS[1])
        end
        return 0
        """
        await self.client.eval(script, 1, key, worker_id)

    async def check_health(self) -> bool:
        return bool(await self.client.ping())

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
