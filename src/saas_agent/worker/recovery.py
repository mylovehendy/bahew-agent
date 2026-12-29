"""Worker Crash & Stale Lease Recovery Manager.

Implements Requirement #1, #2, #5:
- When an orphan Run in `cancelling` state has an expired lease: emits official AG-UI 1.0
  `RunFinishedEvent(outcome=RunFinishedCancelledOutcome(type="cancelled"))` and marks `cancelled`.
- When an orphan Run in `running` state has `auto_resume_on_crash=True`:
  - If `adk_invocation_id` is available in PostgreSQL or in ADK `DatabaseSessionService` events,
    resumes the interrupted ADK invocation directly via `Runner.run_async(..., invocation_id=...)`
    (`App` with `ResumabilityConfig(is_resumable=True)`), preserving completed sub-agent/tool steps!
  - Otherwise re-spawns the Run from its persisted input.
- When `auto_resume_on_crash=False`: emits official `RunErrorEvent(code="WORKER_CRASHED")`
  and converges the Run to `failed`.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import timedelta
import logging
import time
from typing import Any, Optional
import uuid

from ag_ui.core import (
    EventType,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedCancelledOutcome,
    RunFinishedEvent,
)
from sqlalchemy import select

from saas_agent.config import Settings, get_settings
from saas_agent.domain.models import RunModel, RunStatus, utcnow
from saas_agent.domain.repositories import ConversationRepository, RunRepository
from saas_agent.event_engine.event_store import EventEngine
from saas_agent.infra.database import DatabaseManager
from saas_agent.infra.redis_client import RedisManager
from saas_agent.worker.executor import RunExecutionCoordinator

logger = logging.getLogger(__name__)


class WorkerRecoveryManager:
    """Recovers or safely converges orphan Runs after abnormal worker process exit."""

    def __init__(
        self,
        *,
        db_manager: DatabaseManager,
        redis_manager: RedisManager,
        event_engine: EventEngine,
        coordinator: RunExecutionCoordinator,
        knowledge_service: Optional[Any] = None,
        media_service: Optional[Any] = None,
        routine_scheduler: Optional[Any] = None,
        webhook_dispatcher: Optional[Any] = None,
        memory_service: Optional[Any] = None,
        retention_service: Optional[Any] = None,
        dream_review_interval_seconds: float = 3600.0,
        retention_interval_seconds: float = 21600.0,
        settings: Optional[Settings] = None,
    ) -> None:
        self._db = db_manager
        self._redis = redis_manager
        self._event_engine = event_engine
        self._coordinator = coordinator
        self._knowledge_service = knowledge_service
        self._media_service = media_service
        self._routine_scheduler = routine_scheduler
        self._webhook_dispatcher = webhook_dispatcher
        self._memory_service = memory_service
        self._retention_service = retention_service
        self._dream_review_interval = max(60.0, float(dream_review_interval_seconds))
        self._retention_interval = max(60.0, float(retention_interval_seconds))
        self._last_dream_review_at = 0.0
        self._last_retention_at = 0.0
        self._settings = settings or get_settings()
        self._sweep_task: Optional[asyncio.Task[None]] = None
        self._media_poll_task: Optional[asyncio.Task[None]] = None

    async def sweep_expired_runs(self) -> list[uuid.UUID]:
        """Scan PostgreSQL for Runs with expired worker leases and recover/converge them."""
        now = utcnow()
        recovered_ids: list[uuid.UUID] = []

        async with self._db.session(system=True) as db_session:
            stmt = select(RunModel).where(
                RunModel.status.in_(
                    [RunStatus.RUNNING.value, RunStatus.CANCELLING.value]
                ),
                RunModel.lease_expires_at.is_not(None),
                RunModel.lease_expires_at < now,
            )
            expired_runs = (await db_session.scalars(stmt)).all()

        for orphan in expired_runs:
            run_id = orphan.id
            app_id = orphan.app_id
            conv_id = orphan.conversation_id

            if orphan.status == RunStatus.CANCELLING.value or orphan.cancel_requested_at is not None:
                cancel_evt = RunFinishedEvent(
                    type=EventType.RUN_FINISHED,
                    thread_id=str(conv_id),
                    run_id=str(run_id),
                    outcome=RunFinishedCancelledOutcome(type="cancelled"),
                )

                async def _mark_recovered_cancelled(db_sess, seq: int) -> None:
                    await RunRepository(db_sess).mark_cancelled(
                        app_id=app_id,
                        run_id=run_id,
                        last_seq=seq,
                        message="Run cancelled (recovered after worker lease expiry)",
                    )

                await self._event_engine.publish_event(
                    app_id=app_id,
                    conversation_id=conv_id,
                    run_id=run_id,
                    event=cancel_evt,
                    after_append=_mark_recovered_cancelled,
                )
                recovered_ids.append(run_id)
                continue

            if orphan.auto_resume_on_crash:
                await self._redis.client.delete(self._redis.lease_key(str(run_id)))
                inv_id = orphan.adk_invocation_id
                if not inv_id:
                    async with self._db.session(app_id=app_id) as db_session:
                        binding = await ConversationRepository(
                            db_session
                        ).get_verified_session_binding(
                            app_id=app_id,
                            adk_session_id=orphan.adk_session_id,
                            user_id=orphan.user_id,
                        )
                    candidate_inv_id = await self._coordinator._runner_adapter.extract_latest_invocation_id(
                        binding
                    )
                    if candidate_inv_id:
                        async with self._db.session(app_id=app_id) as db_session:
                            prior_run_id = await db_session.scalar(
                                select(RunModel.id).where(
                                    RunModel.app_id == app_id,
                                    RunModel.conversation_id == conv_id,
                                    RunModel.id != run_id,
                                    RunModel.adk_invocation_id == candidate_inv_id,
                                ).limit(1)
                            )
                        if prior_run_id is None:
                            inv_id = candidate_inv_id
                        else:
                            logger.info(
                                "Skipping stale ADK invocation_id %s (owned by prior run %s) during recovery of run %s",
                                candidate_inv_id,
                                prior_run_id,
                                run_id,
                            )
                if inv_id:
                    self._coordinator.spawn_invocation_resume_task(
                        app_id=app_id,
                        run_id=run_id,
                        adk_invocation_id=inv_id,
                    )
                else:
                    resumed_input = RunAgentInput.model_validate(orphan.input_payload)
                    self._coordinator.spawn_worker_task(
                        app_id=app_id,
                        run_id=run_id,
                        run_input=resumed_input,
                    )
                recovered_ids.append(run_id)
                continue

            # Genuine unrecoverable worker crash -> emit official RUN_ERROR(WORKER_CRASHED)
            crash_msg = (
                f"Worker process lease expired unexpectedly at checkpoint_seq={orphan.checkpoint_seq}"
            )
            crash_evt = RunErrorEvent(
                type=EventType.RUN_ERROR,
                message=crash_msg,
                code="WORKER_CRASHED",
            )

            async def _mark_recovered_failed(db_sess, seq: int) -> None:
                await RunRepository(db_sess).mark_failed(
                    app_id=app_id,
                    run_id=run_id,
                    error_code="WORKER_CRASHED",
                    error_message=crash_msg,
                    last_seq=seq,
                )

            await self._event_engine.publish_event(
                app_id=app_id,
                conversation_id=conv_id,
                run_id=run_id,
                event=crash_evt,
                after_append=_mark_recovered_failed,
            )
            recovered_ids.append(run_id)

        # Fallback recovery for queued Runs whose Redis dispatch entry was lost
        stale_queued_cutoff = now - timedelta(seconds=5)
        async with self._db.session(system=True) as db_session:
            stale_queued_runs = (
                await db_session.scalars(
                    select(RunModel)
                    .where(
                        RunModel.status == RunStatus.QUEUED.value,
                        RunModel.cancel_requested_at.is_(None),
                        RunModel.worker_id.is_(None),
                        RunModel.created_at < stale_queued_cutoff,
                    )
                    .order_by(RunModel.created_at.asc())
                    .limit(50)
                )
            ).all()

        for queued_run in stale_queued_runs:
            payload = queued_run.input_payload if isinstance(queued_run.input_payload, dict) else {}
            if payload.get("mode") == "live_bidi":
                continue
            dispatched = await self._coordinator._dispatch_claimed_queued_run(
                {
                    "kind": "invocation_resume" if queued_run.adk_invocation_id else "run",
                    "app_id": str(queued_run.app_id),
                    "run_id": str(queued_run.id),
                    "adk_invocation_id": queued_run.adk_invocation_id,
                    "parent_run_id": (
                        str(queued_run.parent_run_id) if queued_run.parent_run_id else None
                    ),
                }
            )
            if dispatched:
                recovered_ids.append(queued_run.id)

        if self._knowledge_service is not None:
            try:
                await self._knowledge_service.recover_stuck_documents()
            except Exception as exc:
                logger.warning("Failed recovering stuck KB documents during sweep: %s", exc)

        return recovered_ids

    def start_periodic_sweep(self) -> None:
        if self._sweep_task is None:
            self._sweep_task = asyncio.create_task(
                self._periodic_loop(), name="worker-recovery-sweeper"
            )
        if self._media_service is not None and self._media_poll_task is None:
            self._media_poll_task = asyncio.create_task(
                self._media_poll_loop(), name="media-task-poller"
            )

    async def sweep_media_tasks(self) -> list[uuid.UUID]:
        """Poll active async media generation tasks and finalize completed/failed/timed-out jobs."""
        if self._media_service is None:
            return []
        from saas_agent.domain.models import MediaGenerationTaskModel, MediaTaskStatus

        async with self._db.session(system=True) as db_session:
            active_ids = (
                await db_session.scalars(
                    select(MediaGenerationTaskModel.id).where(
                        MediaGenerationTaskModel.modality == "video",
                        MediaGenerationTaskModel.status.in_(
                            [MediaTaskStatus.SUBMITTED.value, MediaTaskStatus.PROCESSING.value]
                        ),
                    )
                )
            ).all()
        processed: list[uuid.UUID] = []
        for tid in active_ids:
            try:
                await self._media_service.sync_and_finalize_video_task(task_id=tid)
                processed.append(tid)
            except Exception as exc:
                logger.warning("Failed polling media task '%s': %s", tid, exc)
        return processed

    async def _media_poll_loop(self) -> None:
        interval = max(2.0, float(self._settings.media_task_poll_interval_seconds))
        lock_owner = f"{self._settings.worker_id}:{uuid.uuid4().hex[:8]}"
        lock_ttl = max(5, int(interval))
        while True:
            await asyncio.sleep(interval)
            try:
                acquired = await self._redis.try_acquire_task_lock(
                    "media_task_poller", lock_owner, lock_ttl
                )
                if not acquired:
                    continue
                try:
                    await self.sweep_media_tasks()
                finally:
                    await self._redis.release_task_lock("media_task_poller", lock_owner)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("Error in media task poller: %s", exc, exc_info=True)

    async def sweep_due_routines(self) -> list[dict[str, Any]]:
        """Trigger any active scheduled `agent_routines` whose `next_run_at` has elapsed."""
        if self._routine_scheduler is None:
            return []
        try:
            return await self._routine_scheduler.tick()
        except Exception as exc:
            logger.warning("Failed sweeping due routines: %s", exc, exc_info=True)
            return []

    async def sweep_pending_webhooks(self) -> list[uuid.UUID]:
        """Re-dispatch `pending` webhook deliveries left behind by crashes or restarts."""
        if self._webhook_dispatcher is None:
            return []
        try:
            return await self._webhook_dispatcher.recover_pending_deliveries()
        except Exception as exc:
            logger.warning("Failed recovering pending webhooks: %s", exc, exc_info=True)
            return []

    async def sweep_dream_review(
        self,
        *,
        lookback_hours: int = 24,
        limit: int = 200,
    ) -> dict[str, Any]:
        """Run cross-session Dream Review consolidation across active users."""
        if self._memory_service is None or not hasattr(self._memory_service, "run_dream_review_sweep"):
            return {
                "users_reviewed": 0,
                "profiles_updated": 0,
                "total_merged": 0,
                "total_deleted": 0,
            }
        try:
            return await self._memory_service.run_dream_review_sweep(
                lookback_hours=lookback_hours,
                limit=limit,
            )
        except Exception as exc:
            logger.warning("Failed running Dream Review sweep: %s", exc, exc_info=True)
            return {
                "users_reviewed": 0,
                "profiles_updated": 0,
                "total_merged": 0,
                "total_deleted": 0,
            }

    async def sweep_data_retention(self) -> dict[str, int]:
        """Prune expired operational records in bounded batches."""
        if self._retention_service is None or not hasattr(
            self._retention_service, "prune_expired_records"
        ):
            return {}
        try:
            return await self._retention_service.prune_expired_records()
        except Exception as exc:
            logger.warning("Failed running data retention sweep: %s", exc, exc_info=True)
            return {}

    async def _periodic_loop(self) -> None:
        interval = self._settings.recovery_sweep_interval_seconds
        lock_owner = f"{self._settings.worker_id}:{uuid.uuid4().hex[:8]}"
        lock_ttl = max(5, int(interval))
        while True:
            await asyncio.sleep(interval)
            try:
                acquired = await self._redis.try_acquire_task_lock(
                    "recovery_sweep", lock_owner, lock_ttl
                )
                if acquired:
                    try:
                        await self.sweep_expired_runs()
                    finally:
                        await self._redis.release_task_lock("recovery_sweep", lock_owner)
            except Exception as exc:
                logger.error("Error in WorkerRecoveryManager sweep: %s", exc, exc_info=True)

            if self._webhook_dispatcher is not None:
                try:
                    w_acquired = await self._redis.try_acquire_task_lock(
                        "webhook_recovery", lock_owner, lock_ttl
                    )
                    if w_acquired:
                        try:
                            await self.sweep_pending_webhooks()
                        finally:
                            await self._redis.release_task_lock("webhook_recovery", lock_owner)
                except Exception as exc:
                    logger.error("Error in webhook recovery sweep: %s", exc, exc_info=True)

            if self._routine_scheduler is not None:
                try:
                    r_acquired = await self._redis.try_acquire_task_lock(
                        "routine_tick", lock_owner, lock_ttl
                    )
                    if r_acquired:
                        try:
                            await self.sweep_due_routines()
                        finally:
                            await self._redis.release_task_lock("routine_tick", lock_owner)
                except Exception as exc:
                    logger.error("Error in routine scheduler tick: %s", exc, exc_info=True)

            now_mono = time.monotonic()
            if (
                self._memory_service is not None
                and hasattr(self._memory_service, "run_dream_review_sweep")
                and (now_mono - self._last_dream_review_at) >= self._dream_review_interval
            ):
                dr_lock_ttl = max(60, int(self._dream_review_interval))
                try:
                    dr_acquired = await self._redis.try_acquire_task_lock(
                        "dream_review_sweep", lock_owner, dr_lock_ttl
                    )
                    if dr_acquired:
                        try:
                            await self.sweep_dream_review()
                            self._last_dream_review_at = now_mono
                        finally:
                            await self._redis.release_task_lock("dream_review_sweep", lock_owner)
                except Exception as exc:
                    logger.error("Error in Dream Review sweep: %s", exc, exc_info=True)

            if (
                self._retention_service is not None
                and (now_mono - self._last_retention_at) >= self._retention_interval
            ):
                ret_lock_ttl = max(60, int(self._retention_interval))
                try:
                    ret_acquired = await self._redis.try_acquire_task_lock(
                        "data_retention_sweep", lock_owner, ret_lock_ttl
                    )
                    if ret_acquired:
                        try:
                            await self.sweep_data_retention()
                            self._last_retention_at = now_mono
                        finally:
                            await self._redis.release_task_lock("data_retention_sweep", lock_owner)
                except Exception as exc:
                    logger.error("Error in data retention sweep: %s", exc, exc_info=True)

    async def stop(self) -> None:
        for task in (self._sweep_task, self._media_poll_task):
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
        self._sweep_task = None
        self._media_poll_task = None
