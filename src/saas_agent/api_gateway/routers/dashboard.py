"""Platform Developer Multi-App Dashboard & Monitoring REST API."""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Optional
import uuid

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import desc, func, select

from saas_agent.api_gateway.auth import (
    PlatformPrincipalContext,
    get_current_platform_user,
)
from saas_agent.domain.exceptions import ResourceNotFoundError
from saas_agent.domain.models import (
    AgentModel,
    AppModel,
    AppStatus,
    ConversationModel,
    FileObjectModel,
    PlatformUserModel,
    RunModel,
    RunStatus,
    UsageRecordModel,
    UserModel,
    utcnow,
)

router = APIRouter(prefix="/v1/platform/dashboard", tags=["developer dashboard"])


def _accessible_apps_stmt(platform_user: PlatformPrincipalContext):
    stmt = select(AppModel).where(AppModel.status != AppStatus.DELETED.value)
    if not platform_user.is_superadmin:
        stmt = stmt.where(AppModel.owner_user_id == platform_user.platform_user_id)
    return stmt


@router.get("/overview")
async def get_developer_dashboard_overview(
    request: Request,
    days: int = Query(default=30, ge=1, le=365),
    platform_user: PlatformPrincipalContext = Depends(get_current_platform_user),
) -> dict[str, Any]:
    """Aggregate usage, active runs, error rate, and storage across accessible Apps (all Apps for superadmin)."""
    db_manager = request.app.state.db_manager
    since = utcnow() - timedelta(days=days)

    async with db_manager.session(system=True) as db_session:
        apps = (
            await db_session.scalars(
                _accessible_apps_stmt(platform_user).order_by(desc(AppModel.created_at))
            )
        ).all()
        platform_users_count = (
            int(
                await db_session.scalar(select(func.count(PlatformUserModel.id))) or 0
            )
            if platform_user.is_superadmin
            else 1
        )
        app_ids = [a.id for a in apps]
        if not app_ids:
            return {
                "platform_user_id": str(platform_user.platform_user_id),
                "is_superadmin": platform_user.is_superadmin,
                "platform_users_count": platform_users_count,
                "window_days": days,
                "apps_count": 0,
                "users_count": 0,
                "agents_count": 0,
                "conversations_count": 0,
                "storage_bytes": 0,
                "runs": {"total": 0, "active": 0, "failed": 0, "error_rate": 0.0},
                "usage": {"total_tokens": 0, "cost_usd_micros": 0},
                "apps": [],
            }

        users_count = int(
            await db_session.scalar(
                select(func.count(UserModel.id)).where(UserModel.app_id.in_(app_ids))
            )
            or 0
        )
        agents_count = int(
            await db_session.scalar(
                select(func.count(AgentModel.id)).where(
                    AgentModel.app_id.in_(app_ids), AgentModel.is_active.is_(True)
                )
            )
            or 0
        )
        conversations_count = int(
            await db_session.scalar(
                select(func.count(ConversationModel.id)).where(
                    ConversationModel.app_id.in_(app_ids),
                    ConversationModel.status != "deleted",
                )
            )
            or 0
        )
        storage_bytes = int(
            await db_session.scalar(
                select(func.coalesce(func.sum(FileObjectModel.size_bytes), 0)).where(
                    FileObjectModel.app_id.in_(app_ids)
                )
            )
            or 0
        )
        run_agg_rows = (
            await db_session.execute(
                select(
                    RunModel.app_id,
                    func.count(RunModel.id),
                    func.count(RunModel.id).filter(
                        RunModel.status.in_((RunStatus.QUEUED.value, RunStatus.RUNNING.value))
                    ),
                    func.count(RunModel.id).filter(RunModel.status == RunStatus.FAILED.value),
                )
                .where(
                    RunModel.app_id.in_(app_ids),
                    RunModel.created_at >= since,
                )
                .group_by(RunModel.app_id)
            )
        ).all()
        usage_row = (
            await db_session.execute(
                select(
                    func.coalesce(func.sum(UsageRecordModel.total_tokens), 0),
                    func.coalesce(func.sum(UsageRecordModel.cost_usd_micros), 0),
                ).where(
                    UsageRecordModel.app_id.in_(app_ids),
                    UsageRecordModel.created_at >= since,
                )
            )
        ).one()

    total_runs = 0
    active_runs = 0
    failed_runs = 0
    per_app_runs: dict[uuid.UUID, int] = {}
    for row_app_id, row_total, row_active, row_failed in run_agg_rows:
        t_val = int(row_total or 0)
        total_runs += t_val
        active_runs += int(row_active or 0)
        failed_runs += int(row_failed or 0)
        per_app_runs[row_app_id] = t_val

    return {
        "platform_user_id": str(platform_user.platform_user_id),
        "is_superadmin": platform_user.is_superadmin,
        "platform_users_count": platform_users_count,
        "window_days": days,
        "apps_count": len(apps),
        "users_count": users_count,
        "agents_count": agents_count,
        "conversations_count": conversations_count,
        "storage_bytes": storage_bytes,
        "runs": {
            "total": total_runs,
            "active": active_runs,
            "failed": failed_runs,
            "error_rate": round(failed_runs / total_runs, 4) if total_runs else 0.0,
        },
        "usage": {
            "total_tokens": int(usage_row[0]),
            "cost_usd_micros": int(usage_row[1]),
        },
        "apps": [
            {
                "id": str(a.id),
                "slug": a.slug,
                "name": a.name,
                "status": a.status,
                "runs_in_window": per_app_runs.get(a.id, 0),
            }
            for a in apps
        ],
    }


@router.get("/apps/{app_id}/analytics")
async def get_owned_app_analytics(
    app_id: uuid.UUID,
    request: Request,
    days: int = Query(default=30, ge=1, le=365),
    platform_user: PlatformPrincipalContext = Depends(get_current_platform_user),
) -> dict[str, Any]:
    """Detailed per-app run latency, error rate, and token usage analytics for the owning developer."""
    db_manager = request.app.state.db_manager
    since = utcnow() - timedelta(days=days)
    async with db_manager.session(system=True) as db_session:
        app_stmt = _accessible_apps_stmt(platform_user).where(AppModel.id == app_id)
        app_row = await db_session.scalar(app_stmt)
        if app_row is None:
            raise ResourceNotFoundError("App", str(app_id))

    async with db_manager.session(app_id=app_id) as db_session:
        status_rows = (
            await db_session.execute(
                select(RunModel.status, func.count(RunModel.id))
                .where(
                    RunModel.app_id == app_id,
                    RunModel.created_at >= since,
                )
                .group_by(RunModel.status)
            )
        ).all()
        avg_latency_raw = await db_session.scalar(
            select(
                func.avg(
                    func.extract("epoch", RunModel.finished_at - RunModel.started_at) * 1000.0
                )
            ).where(
                RunModel.app_id == app_id,
                RunModel.created_at >= since,
                RunModel.started_at.is_not(None),
                RunModel.finished_at.is_not(None),
            )
        )
        day_expr = func.to_char(func.timezone("UTC", UsageRecordModel.created_at), "YYYY-MM-DD")
        daily_rows = (
            await db_session.execute(
                select(
                    day_expr.label("day"),
                    func.count(UsageRecordModel.id),
                    func.coalesce(func.sum(UsageRecordModel.total_tokens), 0),
                    func.coalesce(func.sum(UsageRecordModel.cost_usd_micros), 0),
                )
                .where(
                    UsageRecordModel.app_id == app_id,
                    UsageRecordModel.created_at >= since,
                )
                .group_by(day_expr)
                .order_by(day_expr.asc())
            )
        ).all()

    status_counts: dict[str, int] = {str(st): int(cnt) for st, cnt in status_rows}
    total_runs = sum(status_counts.values())
    failed = status_counts.get(RunStatus.FAILED.value, 0)
    avg_latency_ms = round(float(avg_latency_raw), 2) if avg_latency_raw is not None else 0.0
    daily_usage = [
        {
            "date": str(day_str),
            "runs": int(cnt or 0),
            "total_tokens": int(toks or 0),
            "cost_usd_micros": int(cost or 0),
        }
        for day_str, cnt, toks, cost in daily_rows
    ]
    total_tokens = sum(item["total_tokens"] for item in daily_usage)
    total_cost = sum(item["cost_usd_micros"] for item in daily_usage)

    return {
        "app_id": str(app_id),
        "slug": app_row.slug,
        "window_days": days,
        "total_runs": total_runs,
        "status_counts": status_counts,
        "error_rate": round(failed / total_runs, 4) if total_runs else 0.0,
        "avg_latency_ms": avg_latency_ms,
        "total_tokens": total_tokens,
        "total_cost_usd_micros": total_cost,
        "daily_usage": daily_usage,
    }


@router.get("/runs")
async def list_developer_runs(
    request: Request,
    app_id: Optional[uuid.UUID] = Query(default=None),
    status_filter: Optional[RunStatus] = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    platform_user: PlatformPrincipalContext = Depends(get_current_platform_user),
) -> list[dict[str, Any]]:
    """List recent/active Runs across all Apps owned by the authenticated developer."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(system=True) as db_session:
        apps_stmt = select(AppModel.id).where(AppModel.status != AppStatus.DELETED.value)
        if not platform_user.is_superadmin:
            apps_stmt = apps_stmt.where(
                AppModel.owner_user_id == platform_user.platform_user_id
            )
        owned_apps = (await db_session.scalars(apps_stmt)).all()
        if not owned_apps:
            return []
        if app_id is not None:
            if app_id not in owned_apps:
                raise ResourceNotFoundError("App", str(app_id))
            target_apps = [app_id]
        else:
            target_apps = list(owned_apps)

        stmt = (
            select(RunModel)
            .where(RunModel.app_id.in_(target_apps))
            .order_by(desc(RunModel.created_at))
            .limit(limit)
        )
        if status_filter is not None:
            stmt = stmt.where(RunModel.status == status_filter.value)
        runs = (await db_session.scalars(stmt)).all()
        return [
            {
                "id": str(r.id),
                "app_id": str(r.app_id),
                "conversation_id": str(r.conversation_id),
                "agent_id": str(r.agent_id),
                "user_id": str(r.user_id),
                "status": r.status,
                "prompt_tokens": r.prompt_tokens,
                "completion_tokens": r.completion_tokens,
                "error_code": r.error_code,
                "created_at": r.created_at.isoformat(),
                "started_at": r.started_at.isoformat() if r.started_at else None,
                "finished_at": r.finished_at.isoformat() if r.finished_at else None,
            }
            for r in runs
        ]
