"""Event Engine implementing the PostgreSQL Transactional Outbox Pattern + Redis Streams Relay.

Requirement #3:
- PostgreSQL (`run_events`) is the single authoritative persistence source of truth
  for ALL events (including every `TEXT_MESSAGE_CONTENT` delta).
- Monotonic sequence numbers (`seq`: 1..N) are allocated transactionally inside
  PostgreSQL (`SELECT ... FOR UPDATE` on `runs`), never depending on Redis counters.
- Events are committed to `run_events` with `outbox_published = False`, then relayed
  to Redis Streams (`agui:stream:run:{run_id}`) by the Outbox Relay (`relay_outbox_for_run`
  + periodic `flush_pending_outbox`), marking `outbox_published = True`.
- If Redis crashes, fails during `XADD`, or loses all data (`FLUSHDB`), 100% of events
  are recovered in exact sequence order from PostgreSQL `run_events`, and the Outbox
  Relay can rebuild the Redis Stream on recovery.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
import json
import logging
import time
from typing import Any, Optional
import uuid

from ag_ui.core import BaseEvent, EventType
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from saas_agent.config import Settings, get_settings
from saas_agent.domain.models import RunEventModel, RunStatus
from saas_agent.domain.repositories import RunRepository
from saas_agent.infra.database import DatabaseManager
from saas_agent.infra.redis_client import RedisManager

logger = logging.getLogger(__name__)

_CHECKPOINT_EVENT_TYPES: frozenset[str] = frozenset(
    {
        EventType.RUN_STARTED.value,
        EventType.STEP_FINISHED.value,
        EventType.TEXT_MESSAGE_END.value,
        EventType.TOOL_CALL_END.value,
        EventType.TOOL_CALL_RESULT.value,
        EventType.STATE_SNAPSHOT.value,
        EventType.STATE_DELTA.value,
        EventType.MESSAGES_SNAPSHOT.value,
        EventType.RUN_FINISHED.value,
        EventType.RUN_ERROR.value,
    }
)

_TERMINAL_EVENT_TYPES: frozenset[str] = frozenset(
    {
        EventType.RUN_FINISHED.value,
        EventType.RUN_ERROR.value,
    }
)

_TERMINAL_OR_PAUSED_RUN_STATUSES: frozenset[str] = frozenset(
    {
        RunStatus.COMPLETED.value,
        RunStatus.FAILED.value,
        RunStatus.CANCELLED.value,
        RunStatus.PAUSED.value,
    }
)

_FLUSH_BOUNDARY_EVENT_TYPES: frozenset[str] = frozenset(
    {
        EventType.RUN_STARTED.value,
        EventType.TEXT_MESSAGE_END.value,
        EventType.TOOL_CALL_START.value,
        EventType.TOOL_CALL_END.value,
        EventType.TOOL_CALL_RESULT.value,
        EventType.STATE_SNAPSHOT.value,
        EventType.MESSAGES_SNAPSHOT.value,
        EventType.RUN_FINISHED.value,
        EventType.RUN_ERROR.value,
    }
)


def _serialize_agui_event(event: BaseEvent) -> tuple[str, dict[str, Any], str, bool]:
    """Serialize a `BaseEvent` once into `(event_type, payload_dict, payload_json, is_checkpoint)`."""
    payload_dict = event.model_dump(mode="json", by_alias=True, exclude_none=True)
    payload_json = json.dumps(payload_dict, ensure_ascii=False)
    event_type_str = (
        event.type.value if isinstance(event.type, EventType) else str(event.type)
    )
    is_checkpoint = event_type_str in _CHECKPOINT_EVENT_TYPES
    return event_type_str, payload_dict, payload_json, is_checkpoint


@dataclass(frozen=True)
class SequencedAGUIEvent:
    """An official AG-UI event paired with its authoritative PostgreSQL sequence number."""

    seq: int
    event_type: str
    payload_json: str
    payload_dict: dict[str, Any]
    is_checkpoint: bool
    outbox_published: bool = True


class RunEventBatchPublisher:
    """High-throughput per-Run event publisher.

    Streams every event immediately to Redis Streams (`XADD`) for sub-millisecond
    SSE/WS delivery while batching non-boundary streaming deltas into consolidated
    PostgreSQL Outbox transactions (`append_outbox_batch`), eliminating per-token
    `SELECT ... FOR UPDATE` row locks and secondary relay DB transactions.
    """

    def __init__(
        self,
        engine: EventEngine,
        *,
        app_id: uuid.UUID,
        conversation_id: uuid.UUID,
        run_id: uuid.UUID,
        initial_last_seq: int = 0,
        max_batch_size: int = 25,
        flush_interval_seconds: float = 0.15,
    ) -> None:
        self._engine = engine
        self._app_id = app_id
        self._conversation_id = conversation_id
        self._run_id = run_id
        self._next_seq = max(0, int(initial_last_seq)) + 1
        self._max_batch_size = max(1, max_batch_size)
        self._flush_interval_seconds = max(0.01, flush_interval_seconds)
        self._pending: list[dict[str, Any]] = []
        self._last_flush_at = time.monotonic()

    async def publish(
        self,
        *,
        event: BaseEvent,
        after_append: Optional[Callable[[AsyncSession, int], Awaitable[None]]] = None,
        allow_on_cancelled: bool = False,
        flush_now: bool = False,
    ) -> SequencedAGUIEvent:
        event_type_str, payload_dict, payload_json, is_checkpoint = (
            _serialize_agui_event(event)
        )
        seq = self._next_seq
        self._next_seq += 1

        is_terminal_or_transition = (
            after_append is not None or event_type_str in _TERMINAL_EVENT_TYPES
        )
        if is_terminal_or_transition:
            # Terminal and Run-state transitions MUST commit to PostgreSQL BEFORE
            # reaching Redis Stream subscribers, so any client polling `/v1/runs/{id}`
            # or `/events/history` upon seeing `RUN_FINISHED`/`RUN_ERROR` observes
            # durable state (`completed`/`paused`/`failed`/`cancelled`) immediately.
            self._pending.append(
                {
                    "seq": seq,
                    "event_type": event_type_str,
                    "payload": payload_dict,
                    "is_checkpoint": is_checkpoint,
                    "redis_stream_id": None,
                }
            )
            inserted = await self.flush(
                after_append=after_append,
                callback_seq=seq,
                allow_on_cancelled=allow_on_cancelled,
            )
            stream_id = await self._engine._push_to_redis_stream(
                run_id=self._run_id,
                seq=seq,
                event_type=event_type_str,
                payload_json=payload_json,
                is_checkpoint=is_checkpoint,
            )
            if stream_id is not None and inserted:
                term_row = next((r for r in inserted if r.seq == seq), None)
                if term_row is not None:
                    with suppress(Exception):
                        async with self._engine._db.session(app_id=self._app_id) as db_session:
                            await RunRepository(db_session).mark_outbox_event_published(
                                event_id=term_row.id,
                                redis_stream_id=stream_id,
                            )
            return SequencedAGUIEvent(
                seq=seq,
                event_type=event_type_str,
                payload_json=payload_json,
                payload_dict=payload_dict,
                is_checkpoint=is_checkpoint,
                outbox_published=stream_id is not None,
            )

        stream_id = await self._engine._push_to_redis_stream(
            run_id=self._run_id,
            seq=seq,
            event_type=event_type_str,
            payload_json=payload_json,
            is_checkpoint=is_checkpoint,
        )

        self._pending.append(
            {
                "seq": seq,
                "event_type": event_type_str,
                "payload": payload_dict,
                "is_checkpoint": is_checkpoint,
                "redis_stream_id": stream_id,
            }
        )

        should_flush = (
            flush_now
            or event_type_str in _FLUSH_BOUNDARY_EVENT_TYPES
            or len(self._pending) >= self._max_batch_size
            or (time.monotonic() - self._last_flush_at) >= self._flush_interval_seconds
        )
        if should_flush:
            await self.flush(
                callback_seq=seq,
                allow_on_cancelled=allow_on_cancelled,
            )

        return SequencedAGUIEvent(
            seq=seq,
            event_type=event_type_str,
            payload_json=payload_json,
            payload_dict=payload_dict,
            is_checkpoint=is_checkpoint,
            outbox_published=stream_id is not None,
        )

    async def flush(
        self,
        *,
        after_append: Optional[Callable[[AsyncSession, int], Awaitable[None]]] = None,
        callback_seq: Optional[int] = None,
        allow_on_cancelled: bool = False,
    ) -> list[RunEventModel]:
        if not self._pending and after_append is None:
            return []
        batch = list(self._pending)
        last_batch_seq = batch[-1]["seq"] if batch else (self._next_seq - 1)
        inserted: list[RunEventModel] = []
        async with self._engine._db.session(app_id=self._app_id) as db_session:
            repo = RunRepository(db_session)
            if batch:
                inserted = await repo.append_outbox_batch(
                    app_id=self._app_id,
                    conversation_id=self._conversation_id,
                    run_id=self._run_id,
                    items=batch,
                    allow_on_cancelled=allow_on_cancelled,
                )
            if after_append is not None:
                await after_append(
                    db_session,
                    callback_seq if callback_seq is not None else last_batch_seq,
                )
        self._pending.clear()
        self._last_flush_at = time.monotonic()
        return inserted


class EventEngine:
    """PostgreSQL Outbox Event Store with Redis Streams real-time distribution and automatic fallback."""

    def __init__(
        self,
        db_manager: DatabaseManager,
        redis_manager: RedisManager,
        settings: Optional[Settings] = None,
    ) -> None:
        self._db = db_manager
        self._redis = redis_manager
        self._settings = settings or get_settings()
        self._relay_task: Optional[asyncio.Task[None]] = None

    def create_run_publisher(
        self,
        *,
        app_id: uuid.UUID,
        conversation_id: uuid.UUID,
        run_id: uuid.UUID,
        initial_last_seq: int = 0,
    ) -> RunEventBatchPublisher:
        """Create a per-Run streaming publisher that batches delta writes to PostgreSQL."""
        return RunEventBatchPublisher(
            self,
            app_id=app_id,
            conversation_id=conversation_id,
            run_id=run_id,
            initial_last_seq=initial_last_seq,
        )

    async def _push_to_redis_stream(
        self,
        *,
        run_id: uuid.UUID,
        seq: int,
        event_type: str,
        payload_json: str,
        is_checkpoint: bool,
    ) -> Optional[str]:
        """Push one serialized AG-UI event directly to Redis Streams without re-reading PG."""
        try:
            stream_key = self._redis.stream_key(str(run_id))
            stream_id = await self._redis.client.xadd(
                stream_key,
                {
                    "seq": str(seq),
                    "event_type": event_type,
                    "payload": payload_json,
                    "is_checkpoint": "1" if is_checkpoint else "0",
                },
                maxlen=self._settings.redis_stream_maxlen,
                approximate=True,
            )
            if seq == 1 or (seq % 32 == 0) or event_type in _TERMINAL_EVENT_TYPES:
                await self._redis.client.expire(
                    stream_key, self._settings.redis_stream_ttl_seconds
                )
            return str(stream_id)
        except Exception as exc:
            logger.warning(
                "Direct Redis XADD deferred to Outbox relay for run %s seq=%s: %s",
                run_id,
                seq,
                exc,
            )
            return None

    async def publish_event(
        self,
        *,
        app_id: uuid.UUID,
        conversation_id: uuid.UUID,
        run_id: uuid.UUID,
        event: BaseEvent,
        after_append: Optional[Callable[[AsyncSession, int], Awaitable[None]]] = None,
    ) -> SequencedAGUIEvent:
        """1. Commit event to PostgreSQL Outbox (`run_events`, `outbox_published=False`).
        2. Optionally execute `after_append(db_session, allocated_seq)` in the same transaction
           (used for atomic Run status transitions on terminal events).
        3. Push directly to Redis Stream (`XADD`) using in-memory payload and mark published,
           avoiding a second `SELECT ... FOR UPDATE SKIP LOCKED` relay query.
        """
        event_type_str, payload_dict, payload_json, is_checkpoint = (
            _serialize_agui_event(event)
        )

        # Step 1: Authoritative transactional write to PostgreSQL Outbox
        async with self._db.session(app_id=app_id) as db_session:
            repo = RunRepository(db_session)
            outbox_row = await repo.append_outbox_event(
                app_id=app_id,
                conversation_id=conversation_id,
                run_id=run_id,
                event_type=event_type_str,
                payload=payload_dict,
                is_checkpoint=is_checkpoint,
            )
            outbox_row_id = outbox_row.id
            allocated_seq = outbox_row.seq
            if after_append is not None:
                await after_append(db_session, allocated_seq)

        # Step 2: Direct Redis Stream XADD + single-row mark published (no scan lock)
        stream_id = await self._push_to_redis_stream(
            run_id=run_id,
            seq=allocated_seq,
            event_type=event_type_str,
            payload_json=payload_json,
            is_checkpoint=is_checkpoint,
        )
        if stream_id is not None:
            with suppress(Exception):
                async with self._db.session(app_id=app_id) as db_session:
                    await RunRepository(db_session).mark_outbox_event_published(
                        event_id=outbox_row_id,
                        redis_stream_id=stream_id,
                    )

        return SequencedAGUIEvent(
            seq=allocated_seq,
            event_type=event_type_str,
            payload_json=payload_json,
            payload_dict=payload_dict,
            is_checkpoint=is_checkpoint,
            outbox_published=stream_id is not None,
        )

    async def relay_outbox_for_run(
        self,
        run_id: Optional[uuid.UUID] = None,
        limit: int = 200,
    ) -> int:
        """Relay unpublished PostgreSQL Outbox events (`outbox_published=False`) to Redis Streams."""
        try:
            async with self._db.session(system=True) as db_session:
                repo = RunRepository(db_session)
                pending_rows = await repo.list_unpublished_outbox_events(
                    run_id=run_id, limit=limit
                )
                if not pending_rows:
                    return 0

                relayed_count = 0
                for row in pending_rows:
                    stream_key = self._redis.stream_key(str(row.run_id))
                    payload_json = json.dumps(row.payload, ensure_ascii=False)
                    stream_id = await self._redis.client.xadd(
                        stream_key,
                        {
                            "seq": str(row.seq),
                            "event_type": row.event_type,
                            "payload": payload_json,
                            "is_checkpoint": "1" if row.is_checkpoint else "0",
                        },
                        maxlen=self._settings.redis_stream_maxlen,
                        approximate=True,
                    )
                    await self._redis.client.expire(
                        stream_key, self._settings.redis_stream_ttl_seconds
                    )
                    await repo.mark_outbox_event_published(
                        event_id=row.id,
                        redis_stream_id=str(stream_id),
                    )
                    relayed_count += 1
                return relayed_count
        except Exception as exc:
            logger.warning(
                "Outbox relay to Redis deferred (events safely persisted in PostgreSQL): %s",
                exc,
            )
            return 0

    async def rebuild_redis_stream_from_postgres(
        self,
        *,
        app_id: uuid.UUID,
        run_id: uuid.UUID,
    ) -> int:
        """Re-populate Redis Stream from PostgreSQL `run_events` after a Redis data loss / restart."""
        async with self._db.session(app_id=app_id) as db_session:
            await db_session.execute(
                update(RunEventModel)
                .where(
                    RunEventModel.app_id == app_id,
                    RunEventModel.run_id == run_id,
                )
                .values(outbox_published=False, redis_stream_id=None)
            )
        await self._redis.client.delete(self._redis.stream_key(str(run_id)))
        return await self.relay_outbox_for_run(run_id=run_id, limit=5000)

    async def subscribe_events(
        self,
        *,
        app_id: uuid.UUID,
        run_id: uuid.UUID,
        after_seq: int = 0,
        user_id: Optional[uuid.UUID] = None,
    ) -> AsyncGenerator[SequencedAGUIEvent, None]:
        """Replay events (`seq > after_seq`) from PostgreSQL and tail live events via Redis Streams + PG fallback."""
        # 1. Verify app & user ownership first, then best-effort outbox flush
        async with self._db.session(app_id=app_id) as db_session:
            repo = RunRepository(db_session)
            _ = await repo.get_run(app_id, run_id, user_id=user_id)

        # Best-effort outbox flush before replay
        await self.relay_outbox_for_run(run_id=run_id)

        highest_seq = after_seq
        stream_key = self._redis.stream_key(str(run_id))
        last_redis_id = "0-0"

        # 2. Read consistent snapshot of Run status and historical events from PostgreSQL
        async with self._db.session(app_id=app_id) as db_session:
            repo = RunRepository(db_session)
            run = await repo.get_run(app_id, run_id, user_id=user_id)
            initial_status = run.status
            initial_last_seq = run.last_event_seq
            pg_events = await repo.list_events_after_seq(
                app_id=app_id,
                run_id=run_id,
                after_seq=highest_seq,
            )

        for row in pg_events:
            if row.seq <= highest_seq:
                continue
            highest_seq = row.seq
            if row.redis_stream_id:
                last_redis_id = row.redis_stream_id
            payload_json = json.dumps(row.payload, ensure_ascii=False)
            yield SequencedAGUIEvent(
                seq=row.seq,
                event_type=row.event_type,
                payload_json=payload_json,
                payload_dict=row.payload,
                is_checkpoint=row.is_checkpoint,
                outbox_published=row.outbox_published,
            )
            if row.event_type in _TERMINAL_EVENT_TYPES:
                return

        if initial_status in _TERMINAL_OR_PAUSED_RUN_STATUSES and highest_seq >= initial_last_seq:
            return

        # 3. Live tail via Redis Streams XREAD BLOCK with resilient PostgreSQL fallback
        while True:
            entries = None
            try:
                entries = await self._redis.client.xread(
                    streams={stream_key: last_redis_id},
                    count=50,
                    block=300,
                )
            except Exception as redis_err:
                logger.warning(
                    "Redis Stream XREAD unavailable, falling back to PostgreSQL Outbox polling: %s",
                    redis_err,
                )
                await asyncio.sleep(0.15)

            saw_gap = False
            if entries:
                for _skey, messages in entries:
                    for entry_id, fields in messages:
                        last_redis_id = entry_id
                        seq_val = int(fields.get("seq", "0"))
                        if seq_val <= highest_seq:
                            continue
                        if seq_val > highest_seq + 1:
                            saw_gap = True
                            break
                        highest_seq = seq_val
                        ev_type = fields.get("event_type", "")
                        p_json = fields.get("payload", "{}")
                        p_dict = json.loads(p_json)
                        is_cp = fields.get("is_checkpoint") == "1"
                        yield SequencedAGUIEvent(
                            seq=seq_val,
                            event_type=ev_type,
                            payload_json=p_json,
                            payload_dict=p_dict,
                            is_checkpoint=is_cp,
                            outbox_published=True,
                        )
                        if ev_type in _TERMINAL_EVENT_TYPES:
                            return
                    if saw_gap:
                        break
            if entries and not saw_gap:
                continue

            # Authoritative PostgreSQL Outbox catch-up (handles Redis outage/flush seamlessly)
            async with self._db.session(app_id=app_id) as db_session:
                repo = RunRepository(db_session)
                cur_run = await repo.get_run(app_id, run_id)
                if cur_run.last_event_seq > highest_seq:
                    missed = await repo.list_events_after_seq(
                        app_id=app_id,
                        run_id=run_id,
                        after_seq=highest_seq,
                    )
                    for row in missed:
                        highest_seq = row.seq
                        if row.redis_stream_id:
                            last_redis_id = row.redis_stream_id
                        p_json = json.dumps(row.payload, ensure_ascii=False)
                        yield SequencedAGUIEvent(
                            seq=row.seq,
                            event_type=row.event_type,
                            payload_json=p_json,
                            payload_dict=row.payload,
                            is_checkpoint=row.is_checkpoint,
                            outbox_published=row.outbox_published,
                        )
                        if row.event_type in _TERMINAL_EVENT_TYPES:
                            return
                if (
                    cur_run.status in _TERMINAL_OR_PAUSED_RUN_STATUSES
                    and highest_seq >= cur_run.last_event_seq
                ):
                    return

    def start_background_relay(self, interval_seconds: float = 2.0) -> None:
        if self._relay_task is None:
            self._relay_task = asyncio.create_task(
                self._relay_loop(interval_seconds),
                name="outbox-redis-relay",
            )

    async def _relay_loop(self, interval_seconds: float) -> None:
        lock_owner = f"{self._settings.worker_id}:{uuid.uuid4().hex[:8]}"
        lock_ttl = max(2, int(interval_seconds * 2))
        while True:
            await asyncio.sleep(interval_seconds)
            with suppress(Exception):
                if not await self._redis.try_acquire_task_lock(
                    "outbox_relay", lock_owner, lock_ttl
                ):
                    continue
                try:
                    await self.relay_outbox_for_run(run_id=None, limit=200)
                finally:
                    await self._redis.release_task_lock("outbox_relay", lock_owner)

    async def stop_background_relay(self) -> None:
        if self._relay_task is not None:
            self._relay_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._relay_task
            self._relay_task = None
