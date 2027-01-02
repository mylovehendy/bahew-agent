"""LRU agent blueprint cache, lease tracking, and cluster invalidation mixin."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
import json
import logging
from typing import Any, Optional

from google.adk.workflow import BaseNode

from saas_agent.agent_runtime.mcp_skills import _PooledMcpToolset
from saas_agent.agent_runtime.runner.tree_utils import (
    collect_node_external_resources,
    collect_pooled_mcp_toolsets,
)

logger = logging.getLogger(__name__)


@dataclass(eq=False)
class _BlueprintCacheEntry:
    """Tracks cached ADK blueprint usage so pooled MCP handles outlive active runs."""

    cache_key: Optional[tuple[Any, ...]]
    root_node: BaseNode
    active_leases: int = 0
    retired: bool = False



class _BlueprintCacheMixin:
    """Manages LRU blueprint caching, pooled MCP leases, and Redis Pub/Sub invalidation."""

    _blueprint_cache: OrderedDict[tuple[Any, ...], _BlueprintCacheEntry]
    _entry_by_node_id: dict[int, _BlueprintCacheEntry]
    _retired_entries: set[_BlueprintCacheEntry]
    _evicted_toolsets: list[_PooledMcpToolset]
    _pending_eviction_tasks: set[asyncio.Task[Any]]
    _invalidation_task: Optional[asyncio.Task[None]]

    @staticmethod
    def _collect_pooled_mcp_toolsets(root: Any) -> list[_PooledMcpToolset]:
        return collect_pooled_mcp_toolsets(root)

    def _queue_evicted_blueprint(self, evicted: BaseNode) -> None:
        pooled = self._collect_pooled_mcp_toolsets(evicted)
        external = collect_node_external_resources(evicted)
        if not pooled and not external:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._evicted_toolsets.extend(pooled)
            self._evicted_toolsets.extend(external)
            return

        async def _close_batch(items: list[Any]) -> None:
            for item in items:
                close_fn = getattr(item, "force_close", None) or getattr(item, "cleanup", None) or getattr(item, "close", None)
                if not callable(close_fn):
                    continue
                try:
                    out = close_fn()
                    if hasattr(out, "__await__"):
                        await out
                except Exception:
                    logger.warning(
                        "Failed closing evicted resource %s",
                        getattr(item, "tool_name_prefix", None) or type(item).__name__,
                        exc_info=True,
                    )

        task = loop.create_task(_close_batch([*pooled, *external]))
        self._pending_eviction_tasks.add(task)
        task.add_done_callback(self._pending_eviction_tasks.discard)

    def _retire_blueprint_entry(self, entry: _BlueprintCacheEntry) -> None:
        entry.retired = True
        if entry.active_leases > 0:
            self._retired_entries.add(entry)
            return
        self._retired_entries.discard(entry)
        self._entry_by_node_id.pop(id(entry.root_node), None)
        self._queue_evicted_blueprint(entry.root_node)

    @contextmanager
    def acquire_blueprint_lease(self, root_node: Any) -> Iterator[None]:
        """Hold a lease on any cached blueprint owning `root_node` during execution."""
        entry = self._entry_by_node_id.get(id(root_node))
        if entry is None:
            yield
            return
        entry.active_leases += 1
        try:
            yield
        finally:
            entry.active_leases = max(0, entry.active_leases - 1)
            if entry.retired and entry.active_leases == 0:
                self._retired_entries.discard(entry)
                self._entry_by_node_id.pop(id(entry.root_node), None)
                self._queue_evicted_blueprint(entry.root_node)

    def invalidate_agent_blueprint(
        self,
        app_id: Any,
        agent_id: Any,
    ) -> int:
        """Remove cached agent blueprints for `(app_id, agent_id)` and schedule safe MCP cleanup."""
        t_str = str(app_id)
        a_str = str(agent_id)
        stale_keys = [k for k in self._blueprint_cache if k[0] == t_str and k[1] == a_str]
        for key in stale_keys:
            entry = self._blueprint_cache.pop(key)
            self._retire_blueprint_entry(entry)
        return len(stale_keys)

    def invalidate_all_blueprints(self) -> int:
        """Retire all cached agent blueprints (e.g. after platform gateway settings reload)."""
        stale_keys = list(self._blueprint_cache.keys())
        for key in stale_keys:
            entry = self._blueprint_cache.pop(key)
            self._retire_blueprint_entry(entry)
        return len(stale_keys)

    async def invalidate_and_broadcast(
        self,
        app_id: Any,
        agent_id: Any,
        redis_manager: Optional[Any] = None,
    ) -> int:
        """Invalidate local blueprint cache and broadcast invalidation across cluster workers."""
        removed = self.invalidate_agent_blueprint(app_id, agent_id)
        if redis_manager is not None:
            try:
                await redis_manager.client.publish(
                    redis_manager.BLUEPRINT_INVALIDATION_CHANNEL,
                    json.dumps({"app_id": str(app_id), "agent_id": str(agent_id)}),
                )
            except Exception:
                logger.warning(
                    "Failed broadcasting blueprint invalidation for (%s, %s)",
                    app_id,
                    agent_id,
                    exc_info=True,
                )
        return removed

    def start_cache_invalidation_listener(self, redis_manager: Any) -> None:
        """Subscribe to Redis Pub/Sub blueprint invalidations from sibling worker processes."""
        if self._invalidation_task is None or self._invalidation_task.done():
            self._invalidation_task = asyncio.create_task(
                self._cache_invalidation_loop(redis_manager),
                name="blueprint-cache-invalidation-listener",
            )

    async def _cache_invalidation_loop(self, redis_manager: Any) -> None:
        channel = redis_manager.BLUEPRINT_INVALIDATION_CHANNEL
        while True:
            pubsub = redis_manager.client.pubsub()
            try:
                await pubsub.subscribe(channel)
                async for msg in pubsub.listen():
                    if msg.get("type") != "message":
                        continue
                    raw = msg.get("data")
                    try:
                        payload = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else str(raw))
                        aid = payload.get("app_id")
                        agid = payload.get("agent_id")
                        if aid and agid:
                            self.invalidate_agent_blueprint(aid, agid)
                    except Exception:
                        logger.debug("Ignored malformed blueprint invalidation payload: %r", raw)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Blueprint invalidation listener reconnecting: %s", exc)
                await asyncio.sleep(1.0)
            finally:
                with suppress(Exception):
                    await pubsub.unsubscribe(channel)
                with suppress(Exception):
                    await pubsub.aclose()

    async def stop_cache_invalidation_listener(self) -> None:
        if self._invalidation_task is not None:
            self._invalidation_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._invalidation_task
            self._invalidation_task = None

    async def close(self) -> None:
        """Close all pooled MCP toolsets held in the blueprint cache and eviction queue."""
        await self.stop_cache_invalidation_listener()
        if self._pending_eviction_tasks:
            pending = list(self._pending_eviction_tasks)
            self._pending_eviction_tasks.clear()
            results = await asyncio.gather(*pending, return_exceptions=True)
            for res in results:
                if isinstance(res, Exception):
                    logger.warning("Pending MCP eviction task failed", exc_info=res)
        to_close: list[Any] = list(self._evicted_toolsets)
        self._evicted_toolsets.clear()
        for entry in list(self._blueprint_cache.values()):
            entry.retired = True
            to_close.extend(self._collect_pooled_mcp_toolsets(entry.root_node))
            to_close.extend(collect_node_external_resources(entry.root_node))
        self._blueprint_cache.clear()
        for retired_entry in list(self._retired_entries):
            to_close.extend(self._collect_pooled_mcp_toolsets(retired_entry.root_node))
            to_close.extend(collect_node_external_resources(retired_entry.root_node))
        self._retired_entries.clear()
        self._entry_by_node_id.clear()
        seen: set[int] = set()
        for item in to_close:
            if id(item) in seen:
                continue
            seen.add(id(item))
            close_fn = getattr(item, "force_close", None) or getattr(item, "cleanup", None) or getattr(item, "close", None)
            if not callable(close_fn):
                continue
            try:
                out = close_fn()
                if hasattr(out, "__await__"):
                    await out
            except Exception:
                logger.warning(
                    "Failed closing pooled/external resource during adapter shutdown",
                    exc_info=True,
                )
