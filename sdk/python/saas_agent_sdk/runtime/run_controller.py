"""Resilient decoupled Run controller with idempotency, `after_seq` reconnect, and SQLite checkpoints."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterable, AsyncIterator, Awaitable
from dataclasses import dataclass, replace
import inspect
from pathlib import Path
import random
import sqlite3
import time
from typing import Any, Optional, Protocol
import uuid

from saas_agent_sdk.errors import SaasAgentApiError, SaasAgentNetworkError
from saas_agent_sdk.protocol.agui import AguiSseFrame, RunErrorEvent, RunFinishedEvent
from saas_agent_sdk.protocol.models import RunStatus, is_run_status_terminal, normalize_run_status
from saas_agent_sdk.runtime.reducer import AguiEventReducer, RunUiState, create_initial_run_ui_state
from saas_agent_sdk.transport.http_client import SaasAgentHttpClient

_TERMINAL_STATUS_SET = frozenset({"completed", "failed", "cancelled"})


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


@dataclass(frozen=True)
class RunCheckpoint:
    local_turn_id: str
    conversation_id: str
    idempotency_key: str
    run_id: Optional[str]
    last_seq: int
    status: str
    updated_at_epoch_ms: int


class RunCheckpointStore(Protocol):
    def upsert(self, checkpoint: RunCheckpoint) -> None | Awaitable[None]: ...
    def get_by_local_turn_id(
        self, local_turn_id: str
    ) -> Optional[RunCheckpoint] | Awaitable[Optional[RunCheckpoint]]: ...
    def get_by_run_id(
        self, run_id: str
    ) -> Optional[RunCheckpoint] | Awaitable[Optional[RunCheckpoint]]: ...
    def list_pending(
        self, conversation_id: Optional[str] = None
    ) -> list[RunCheckpoint] | Awaitable[list[RunCheckpoint]]: ...
    def update_progress(
        self, run_id: str, last_seq: int, status: str
    ) -> None | Awaitable[None]: ...
    def delete(self, local_turn_id: str) -> None | Awaitable[None]: ...


class InMemoryRunCheckpointStore:
    def __init__(self) -> None:
        self._items: dict[str, RunCheckpoint] = {}

    def upsert(self, checkpoint: RunCheckpoint) -> None:
        self._items[checkpoint.local_turn_id] = checkpoint

    def get_by_local_turn_id(self, local_turn_id: str) -> Optional[RunCheckpoint]:
        return self._items.get(local_turn_id)

    def get_by_run_id(self, run_id: str) -> Optional[RunCheckpoint]:
        for cp in self._items.values():
            if cp.run_id == run_id:
                return cp
        return None

    def list_pending(self, conversation_id: Optional[str] = None) -> list[RunCheckpoint]:
        return [
            cp
            for cp in self._items.values()
            if (conversation_id is None or cp.conversation_id == conversation_id)
            and cp.status not in _TERMINAL_STATUS_SET
        ]

    def update_progress(self, run_id: str, last_seq: int, status: str) -> None:
        match = self.get_by_run_id(run_id)
        if match is None:
            return
        self._items[match.local_turn_id] = replace(
            match,
            last_seq=max(match.last_seq, last_seq),
            status=status,
            updated_at_epoch_ms=int(time.time() * 1000),
        )

    def delete(self, local_turn_id: str) -> None:
        self._items.pop(local_turn_id, None)


class SQLiteRunCheckpointStore:
    """Crash-safe SQLite checkpoint store (WAL mode) for CLI/desktop/worker Python clients."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS run_checkpoints (
                local_turn_id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                run_id TEXT,
                last_seq INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                updated_at_epoch_ms INTEGER NOT NULL
            )
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_run_cp_run_id ON run_checkpoints(run_id)"
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    @staticmethod
    def _row_to_cp(row: tuple[Any, ...]) -> RunCheckpoint:
        return RunCheckpoint(
            local_turn_id=str(row[0]),
            conversation_id=str(row[1]),
            idempotency_key=str(row[2]),
            run_id=str(row[3]) if row[3] is not None else None,
            last_seq=int(row[4]),
            status=str(row[5]),
            updated_at_epoch_ms=int(row[6]),
        )

    def upsert(self, checkpoint: RunCheckpoint) -> None:
        self._conn.execute(
            """
            INSERT INTO run_checkpoints (
                local_turn_id, conversation_id, idempotency_key, run_id, last_seq, status, updated_at_epoch_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(local_turn_id) DO UPDATE SET
                conversation_id=excluded.conversation_id,
                idempotency_key=excluded.idempotency_key,
                run_id=excluded.run_id,
                last_seq=excluded.last_seq,
                status=excluded.status,
                updated_at_epoch_ms=excluded.updated_at_epoch_ms
            """,
            (
                checkpoint.local_turn_id,
                checkpoint.conversation_id,
                checkpoint.idempotency_key,
                checkpoint.run_id,
                checkpoint.last_seq,
                checkpoint.status,
                checkpoint.updated_at_epoch_ms,
            ),
        )
        self._conn.commit()

    def get_by_local_turn_id(self, local_turn_id: str) -> Optional[RunCheckpoint]:
        row = self._conn.execute(
            "SELECT local_turn_id, conversation_id, idempotency_key, run_id, last_seq, status, updated_at_epoch_ms "
            "FROM run_checkpoints WHERE local_turn_id = ?",
            (local_turn_id,),
        ).fetchone()
        return self._row_to_cp(row) if row else None

    def get_by_run_id(self, run_id: str) -> Optional[RunCheckpoint]:
        row = self._conn.execute(
            "SELECT local_turn_id, conversation_id, idempotency_key, run_id, last_seq, status, updated_at_epoch_ms "
            "FROM run_checkpoints WHERE run_id = ? LIMIT 1",
            (run_id,),
        ).fetchone()
        return self._row_to_cp(row) if row else None

    def list_pending(self, conversation_id: Optional[str] = None) -> list[RunCheckpoint]:
        if conversation_id is None:
            rows = self._conn.execute(
                "SELECT local_turn_id, conversation_id, idempotency_key, run_id, last_seq, status, updated_at_epoch_ms "
                "FROM run_checkpoints WHERE status NOT IN ('completed', 'failed', 'cancelled')"
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT local_turn_id, conversation_id, idempotency_key, run_id, last_seq, status, updated_at_epoch_ms "
                "FROM run_checkpoints WHERE conversation_id = ? AND status NOT IN ('completed', 'failed', 'cancelled')",
                (conversation_id,),
            ).fetchall()
        return [self._row_to_cp(r) for r in rows]

    def update_progress(self, run_id: str, last_seq: int, status: str) -> None:
        self._conn.execute(
            """
            UPDATE run_checkpoints
            SET last_seq = MAX(last_seq, ?),
                status = ?,
                updated_at_epoch_ms = ?
            WHERE run_id = ?
            """,
            (last_seq, status, int(time.time() * 1000), run_id),
        )
        self._conn.commit()

    def delete(self, local_turn_id: str) -> None:
        self._conn.execute(
            "DELETE FROM run_checkpoints WHERE local_turn_id = ?", (local_turn_id,)
        )
        self._conn.commit()


@dataclass(frozen=True)
class ResiliencePolicy:
    max_stream_reconnect_attempts: int = 12
    initial_backoff_seconds: float = 0.5
    max_backoff_seconds: float = 15.0
    create_run_retries_on_network_error: int = 3


class ResilientRunController:
    """Executes decoupled Runs with local checkpoints, idempotency, and `after_seq` reconnect."""

    def __init__(
        self,
        *,
        http_client: SaasAgentHttpClient,
        checkpoint_store: Optional[RunCheckpointStore] = None,
        policy: Optional[ResiliencePolicy] = None,
    ) -> None:
        self._http = http_client
        self._store: RunCheckpointStore = checkpoint_store or InMemoryRunCheckpointStore()
        self._policy = policy or ResiliencePolicy()

    async def send_message_and_stream(
        self,
        conversation_id: str,
        request_body: dict[str, Any],
        *,
        local_turn_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> AsyncIterator[AguiSseFrame]:
        turn_id = local_turn_id or str(uuid.uuid4())
        idem_key = idempotency_key or str(uuid.uuid4())
        initial_cp = RunCheckpoint(
            local_turn_id=turn_id,
            conversation_id=conversation_id,
            idempotency_key=idem_key,
            run_id=None,
            last_seq=0,
            status="queued_local",
            updated_at_epoch_ms=int(time.time() * 1000),
        )
        await _maybe_await(self._store.upsert(initial_cp))

        run_info = await self._create_run_idempotent(conversation_id, request_body, idem_key)
        run_id = str(run_info["id"])
        await _maybe_await(
            self._store.upsert(
                replace(
                    initial_cp,
                    run_id=run_id,
                    status=str(run_info["status"]),
                    updated_at_epoch_ms=int(time.time() * 1000),
                )
            )
        )
        async for frame in self._stream_and_persist(run_id, 0):
            yield frame

    async def stream_run_with_reconnect(
        self, run_id: str, after_seq: int = 0
    ) -> AsyncIterator[AguiSseFrame]:
        async for frame in self._stream_and_persist(run_id, after_seq):
            yield frame

    async def follow_run_chain(
        self, run_id: str, after_seq: int = 0
    ) -> AsyncIterator[AguiSseFrame]:
        visited: set[str] = set()
        current_run_id: Optional[str] = run_id
        current_after_seq = after_seq

        while current_run_id is not None and current_run_id not in visited:
            visited.add(current_run_id)
            async for frame in self._stream_and_persist(current_run_id, current_after_seq):
                yield frame

            try:
                latest = await self._http.get_json(f"/v1/runs/{current_run_id}")
            except Exception:
                break

            next_run_id = latest.get("resumed_by_run_id") if isinstance(latest, dict) else None
            if isinstance(next_run_id, str) and next_run_id.strip() and next_run_id not in visited:
                last_seq = int(latest.get("last_event_seq") or 0)
                await _maybe_await(
                    self._store.update_progress(current_run_id, last_seq, RunStatus.COMPLETED.value)
                )
                existing_child = await _maybe_await(self._store.get_by_run_id(next_run_id))
                if existing_child is None:
                    await _maybe_await(
                        self._store.upsert(
                            RunCheckpoint(
                                local_turn_id=str(uuid.uuid4()),
                                conversation_id=str(latest.get("conversation_id") or ""),
                                idempotency_key=f"resume-chain-{next_run_id}",
                                run_id=next_run_id,
                                last_seq=0,
                                status=RunStatus.RUNNING.value,
                                updated_at_epoch_ms=int(time.time() * 1000),
                            )
                        )
                    )
                current_run_id = next_run_id
                current_after_seq = 0
            else:
                current_run_id = None

    async def resume_run_and_stream(
        self,
        paused_run_id: str,
        request_body: dict[str, Any],
        *,
        idempotency_key: Optional[str] = None,
    ) -> AsyncIterator[AguiSseFrame]:
        idem_key = idempotency_key or str(uuid.uuid4())
        resumed = await self._http.post_json(
            f"/v1/runs/{paused_run_id}/resume",
            request_body,
            headers={"Idempotency-Key": idem_key},
        )
        new_run_id = str(resumed["id"])
        existing = await _maybe_await(self._store.get_by_run_id(paused_run_id))
        await _maybe_await(
            self._store.upsert(
                RunCheckpoint(
                    local_turn_id=str(uuid.uuid4()),
                    conversation_id=str(resumed.get("conversation_id") or ""),
                    idempotency_key=idem_key,
                    run_id=new_run_id,
                    last_seq=0,
                    status=str(resumed.get("status") or RunStatus.RUNNING.value),
                    updated_at_epoch_ms=int(time.time() * 1000),
                )
            )
        )
        if existing is not None:
            await _maybe_await(
                self._store.update_progress(
                    paused_run_id, existing.last_seq, RunStatus.COMPLETED.value
                )
            )
        async for frame in self._stream_and_persist(new_run_id, 0):
            yield frame

    async def reconcile_pending_runs(
        self, conversation_id: Optional[str] = None
    ) -> list[dict[str, Any]]:
        pending: list[RunCheckpoint] = await _maybe_await(self._store.list_pending(conversation_id))
        active_or_paused: list[dict[str, Any]] = []
        seen: set[str] = set()

        for cp in pending:
            current_id = cp.run_id
            current_seq = cp.last_seq
            visited: set[str] = set()

            while current_id is not None and current_id not in visited:
                visited.add(current_id)
                try:
                    latest = await self._http.get_json(f"/v1/runs/{current_id}")
                except Exception:
                    break
                if not isinstance(latest, dict):
                    break

                next_id = latest.get("resumed_by_run_id")
                if isinstance(next_id, str) and next_id.strip() and next_id not in visited:
                    await _maybe_await(
                        self._store.update_progress(
                            current_id,
                            max(current_seq, int(latest.get("last_event_seq") or 0)),
                            RunStatus.COMPLETED.value,
                        )
                    )
                    child = await _maybe_await(self._store.get_by_run_id(next_id))
                    if child is None:
                        await _maybe_await(
                            self._store.upsert(
                                RunCheckpoint(
                                    local_turn_id=str(uuid.uuid4()),
                                    conversation_id=str(latest.get("conversation_id") or ""),
                                    idempotency_key=f"reconcile-child-{next_id}",
                                    run_id=next_id,
                                    last_seq=0,
                                    status=RunStatus.RUNNING.value,
                                    updated_at_epoch_ms=int(time.time() * 1000),
                                )
                            )
                        )
                        current_seq = 0
                    else:
                        current_seq = child.last_seq
                    current_id = next_id
                else:
                    status_str = str(latest.get("status") or RunStatus.FAILED.value)
                    await _maybe_await(
                        self._store.update_progress(current_id, current_seq, status_str)
                    )
                    last_evt_seq = int(latest.get("last_event_seq") or 0)
                    run_id_str = str(latest["id"])
                    if (
                        not is_run_status_terminal(status_str) or last_evt_seq > current_seq
                    ) and run_id_str not in seen:
                        seen.add(run_id_str)
                        active_or_paused.append(latest)
                    current_id = None

        return active_or_paused

    async def observe_reduced_state(
        self,
        frames: AsyncIterable[AguiSseFrame],
        *,
        initial_state: Optional[RunUiState] = None,
    ) -> AsyncIterator[RunUiState]:
        reducer = AguiEventReducer(initial_state or create_initial_run_ui_state())
        async for frame in frames:
            yield reducer.apply(frame.seq, frame.event)

    async def _create_run_idempotent(
        self,
        conversation_id: str,
        request_body: dict[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]:
        attempt = 0
        while True:
            try:
                return await self._http.post_json(
                    f"/v1/conversations/{conversation_id}/runs",
                    request_body,
                    params={"stream": "false"},
                    headers={"Idempotency-Key": idempotency_key},
                )
            except SaasAgentNetworkError:
                attempt += 1
                if attempt > self._policy.create_run_retries_on_network_error:
                    raise
                await self._backoff(attempt)
            except SaasAgentApiError as exc:
                if not exc.is_retryable or attempt >= self._policy.create_run_retries_on_network_error:
                    raise
                attempt += 1
                await self._backoff(attempt)

    async def _stream_and_persist(
        self, run_id: str, start_after_seq: int
    ) -> AsyncIterator[AguiSseFrame]:
        watermark = start_after_seq
        attempts = 0
        saw_terminal = False

        while not saw_terminal:
            try:
                async for frame in self._http.stream_sse(
                    f"/v1/runs/{run_id}/events",
                    method="GET",
                    params={"after_seq": watermark},
                    headers={"Last-Event-ID": str(watermark)},
                ):
                    attempts = 0
                    if frame.seq is not None and frame.seq <= watermark and watermark > 0:
                        continue
                    if frame.seq is not None and frame.seq > watermark:
                        watermark = frame.seq

                    if isinstance(frame.event, RunFinishedEvent):
                        saw_terminal = True
                        outcome_type = frame.event.outcome.type if frame.event.outcome else None
                        if outcome_type == "interrupt":
                            st = RunStatus.PAUSED.value
                        elif outcome_type == "cancelled":
                            st = RunStatus.CANCELLED.value
                        else:
                            st = RunStatus.COMPLETED.value
                        await _maybe_await(self._store.update_progress(run_id, watermark, st))
                    elif isinstance(frame.event, RunErrorEvent):
                        saw_terminal = True
                        await _maybe_await(
                            self._store.update_progress(run_id, watermark, RunStatus.FAILED.value)
                        )
                    else:
                        await _maybe_await(
                            self._store.update_progress(run_id, watermark, RunStatus.RUNNING.value)
                        )
                    yield frame

                if not saw_terminal:
                    info = await self._http.get_json(f"/v1/runs/{run_id}")
                    status_str = str(info.get("status") or RunStatus.FAILED.value)
                    await _maybe_await(self._store.update_progress(run_id, watermark, status_str))
                    norm = normalize_run_status(status_str)
                    if is_run_status_terminal(norm.value) or norm == RunStatus.PAUSED:
                        saw_terminal = True
                    else:
                        attempts += 1
                        if attempts > self._policy.max_stream_reconnect_attempts:
                            raise SaasAgentNetworkError(
                                f"SSE stream ended before terminal state for run {run_id}"
                            )
                        await self._backoff(attempts)
            except SaasAgentNetworkError:
                attempts += 1
                if attempts > self._policy.max_stream_reconnect_attempts:
                    raise
                await self._backoff(attempts)
            except SaasAgentApiError as exc:
                if not exc.is_retryable or attempts >= self._policy.max_stream_reconnect_attempts:
                    raise
                attempts += 1
                await self._backoff(attempts)

    async def _backoff(self, attempt: int) -> None:
        exp = self._policy.initial_backoff_seconds * (1 << min(attempt - 1, 6))
        capped = min(exp, self._policy.max_backoff_seconds)
        jitter = random.uniform(0.0, max(0.05, capped / 4.0))
        await asyncio.sleep(capped + jitter)
