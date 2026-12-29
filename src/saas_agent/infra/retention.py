"""PostgreSQL data retention and bounded batch pruning service."""

from __future__ import annotations

from datetime import timedelta
import logging
from typing import Optional

from sqlalchemy import delete, or_, select

from saas_agent.domain.models import (
    AppModel,
    DeveloperSubscriptionModel,
    PlanModel,
    RefreshTokenModel,
    RunEventModel,
    RunModel,
    RunStatus,
    SubscriptionModel,
    WebhookDeliveryModel,
    utcnow,
)
from saas_agent.infra.database import DatabaseManager

logger = logging.getLogger(__name__)

_TERMINAL_RUN_STATUSES: tuple[str, ...] = (
    RunStatus.COMPLETED.value,
    RunStatus.FAILED.value,
    RunStatus.CANCELLED.value,
)
_TERMINAL_WEBHOOK_STATUSES: tuple[str, ...] = ("delivered", "failed")


class DataRetentionService:
    """Prunes expired/terminal operational records in bounded batches.

    Never deletes active/paused Run events, `audit_logs`, `usage_records`, or `credit_ledger`.
    """

    def __init__(
        self,
        db_manager: DatabaseManager,
        *,
        refresh_token_retention_days: int = 7,
        webhook_delivery_retention_days: int = 30,
        run_event_retention_days: int = 90,
        batch_size: int = 1000,
    ) -> None:
        self._db = db_manager
        self._refresh_token_retention_days = max(1, int(refresh_token_retention_days))
        self._webhook_delivery_retention_days = max(1, int(webhook_delivery_retention_days))
        self._run_event_retention_days = max(1, int(run_event_retention_days))
        self._batch_size = max(1, int(batch_size))

    async def prune_expired_records(
        self,
        *,
        batch_size: Optional[int] = None,
    ) -> dict[str, int]:
        """Delete one bounded batch of expired/terminal operational rows per table."""
        limit = max(1, int(batch_size)) if batch_size is not None else self._batch_size
        now = utcnow()
        rt_cutoff = now - timedelta(days=self._refresh_token_retention_days)
        wh_cutoff = now - timedelta(days=self._webhook_delivery_retention_days)
        ev_cutoff = now - timedelta(days=self._run_event_retention_days)

        async with self._db.session(system=True) as db_session:
            expired_rt_ids = (
                await db_session.scalars(
                    select(RefreshTokenModel.id)
                    .where(
                        or_(
                            RefreshTokenModel.expires_at < rt_cutoff,
                            RefreshTokenModel.revoked_at < rt_cutoff,
                        )
                    )
                    .order_by(RefreshTokenModel.created_at.asc())
                    .limit(limit)
                )
            ).all()
            rt_deleted = 0
            if expired_rt_ids:
                res = await db_session.execute(
                    delete(RefreshTokenModel).where(RefreshTokenModel.id.in_(expired_rt_ids))
                )
                rt_deleted = int(res.rowcount or 0)

            old_wh_ids = (
                await db_session.scalars(
                    select(WebhookDeliveryModel.id)
                    .where(
                        WebhookDeliveryModel.status.in_(_TERMINAL_WEBHOOK_STATUSES),
                        WebhookDeliveryModel.created_at < wh_cutoff,
                    )
                    .order_by(WebhookDeliveryModel.created_at.asc())
                    .limit(limit)
                )
            ).all()
            wh_deleted = 0
            if old_wh_ids:
                res = await db_session.execute(
                    delete(WebhookDeliveryModel).where(WebhookDeliveryModel.id.in_(old_wh_ids))
                )
                wh_deleted = int(res.rowcount or 0)

            # Resolve per-app run_event retention overrides (developer plan -> app plan -> app.settings)
            custom_retention_by_days: dict[int, list] = {}
            custom_app_ids: set = set()
            app_rows = (
                await db_session.scalars(
                    select(AppModel).where(AppModel.status != "deleted")
                )
            ).all()
            dev_plan_days: dict = {}
            dev_subs = (
                await db_session.execute(
                    select(DeveloperSubscriptionModel.platform_user_id, PlanModel.retention_days)
                    .join(PlanModel, DeveloperSubscriptionModel.plan_id == PlanModel.id)
                    .where(DeveloperSubscriptionModel.status == "active")
                )
            ).all()
            for uid, rdays in dev_subs:
                if rdays and int(rdays) > 0:
                    dev_plan_days[uid] = int(rdays)

            app_plan_days: dict = {}
            app_subs = (
                await db_session.execute(
                    select(SubscriptionModel.app_id, PlanModel.retention_days)
                    .join(PlanModel, SubscriptionModel.plan_id == PlanModel.id)
                    .where(SubscriptionModel.status == "active")
                )
            ).all()
            for aid, rdays in app_subs:
                if rdays and int(rdays) > 0:
                    app_plan_days[aid] = int(rdays)

            for app_row in app_rows:
                rd = 0
                if app_row.owner_user_id is not None and app_row.owner_user_id in dev_plan_days:
                    rd = dev_plan_days[app_row.owner_user_id]
                elif app_row.id in app_plan_days:
                    rd = app_plan_days[app_row.id]
                else:
                    raw_rd = (app_row.settings or {}).get("retention_days")
                    try:
                        rd = max(0, int(raw_rd)) if raw_rd is not None else 0
                    except (TypeError, ValueError):
                        rd = 0
                if rd > 0:
                    custom_app_ids.add(app_row.id)
                    custom_retention_by_days.setdefault(rd, []).append(app_row.id)

            ev_deleted = 0
            remaining = limit
            for rdays, app_id_list in sorted(custom_retention_by_days.items()):
                if remaining <= 0:
                    break
                custom_cutoff = now - timedelta(days=rdays)
                custom_ev_ids = (
                    await db_session.scalars(
                        select(RunEventModel.id)
                        .join(RunModel, RunEventModel.run_id == RunModel.id)
                        .where(
                            RunEventModel.app_id.in_(app_id_list),
                            RunEventModel.created_at < custom_cutoff,
                            RunModel.status.in_(_TERMINAL_RUN_STATUSES),
                            RunModel.finished_at.is_not(None),
                            RunModel.finished_at < custom_cutoff,
                        )
                        .order_by(RunEventModel.created_at.asc())
                        .limit(remaining)
                    )
                ).all()
                if custom_ev_ids:
                    res = await db_session.execute(
                        delete(RunEventModel).where(RunEventModel.id.in_(custom_ev_ids))
                    )
                    deleted_batch = int(res.rowcount or 0)
                    ev_deleted += deleted_batch
                    remaining -= deleted_batch

            if remaining > 0:
                default_filters = [
                    RunEventModel.created_at < ev_cutoff,
                    RunModel.status.in_(_TERMINAL_RUN_STATUSES),
                    RunModel.finished_at.is_not(None),
                    RunModel.finished_at < ev_cutoff,
                ]
                if custom_app_ids:
                    default_filters.append(RunEventModel.app_id.notin_(list(custom_app_ids)))
                old_ev_ids = (
                    await db_session.scalars(
                        select(RunEventModel.id)
                        .join(RunModel, RunEventModel.run_id == RunModel.id)
                        .where(*default_filters)
                        .order_by(RunEventModel.created_at.asc())
                        .limit(remaining)
                    )
                ).all()
                if old_ev_ids:
                    res = await db_session.execute(
                        delete(RunEventModel).where(RunEventModel.id.in_(old_ev_ids))
                    )
                    ev_deleted += int(res.rowcount or 0)

        counts = {
            "refresh_tokens": rt_deleted,
            "webhook_deliveries": wh_deleted,
            "run_events": ev_deleted,
        }
        if any(counts.values()):
            logger.info("DataRetentionService pruned records: %s", counts)
        return counts
