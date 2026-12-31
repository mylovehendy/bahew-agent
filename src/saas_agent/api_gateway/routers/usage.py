"""App Token Metering, Billing Usage Ledger, and Prometheus Metrics endpoints."""

from __future__ import annotations

from datetime import timedelta
import hmac
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from sqlalchemy import String, cast, desc, func, select

from saas_agent.api_gateway.auth import PrincipalContext, require_app_client
from saas_agent.domain.exceptions import AuthenticationError
from saas_agent.domain.models import (
    FileObjectModel,
    RunEventModel,
    UsageRecordModel,
    utcnow,
)
from saas_agent.domain.repositories import AuditLogRepository

router = APIRouter(tags=["metering & observability"])

RUNS_COUNTER = Counter(
    "saas_agent_runs_completed_total",
    "Total number of completed Agent Runs",
    ["app_id", "model_provider", "status"],
)
TOKENS_COUNTER = Counter(
    "saas_agent_tokens_consumed_total",
    "Total LLM tokens consumed by app agents",
    ["app_id", "model_provider", "token_type"],
)
COMPACTIONS_COUNTER = Counter(
    "saas_agent_compactions_total",
    "Total ADK context compactions executed",
    ["app_id", "model_provider", "status"],
)
LIVE_SESSIONS_ACTIVE = Gauge(
    "saas_agent_live_sessions_active",
    "Currently active WebSocket Live BIDI sessions",
    ["app_id", "architecture"],
)
LIVE_SESSIONS_TOTAL = Counter(
    "saas_agent_live_sessions_total",
    "Total completed/terminated WebSocket Live BIDI sessions",
    ["app_id", "architecture", "status"],
)
LIVE_AUDIO_BYTES_TOTAL = Counter(
    "saas_agent_live_audio_bytes_total",
    "Total audio bytes streamed over WebSocket Live BIDI sessions",
    ["app_id", "direction"],
)
HTTP_REQUESTS_TOTAL = Counter(
    "saas_agent_http_requests_total",
    "Total HTTP requests handled",
    ["method", "route", "status_code"],
)
HTTP_REQUEST_DURATION_SECONDS = Histogram(
    "saas_agent_http_request_duration_seconds",
    "HTTP request latency in seconds",
    ["method", "route"],
)
RUN_DURATION_SECONDS = Histogram(
    "saas_agent_run_duration_seconds",
    "Agent Run total execution duration in seconds",
    ["model_provider", "status"],
)
RUN_TTFT_SECONDS = Histogram(
    "saas_agent_run_ttft_seconds",
    "Time to first visible token or reasoning chunk for Agent Runs in seconds",
    ["model_provider"],
)
STREAM_INVARIANT_VIOLATIONS_TOTAL = Counter(
    "saas_agent_stream_invariant_violations_total",
    "Total runtime streaming invariant anomalies detected during Agent Runs",
    ["model_provider", "invariant"],
)


@router.get("/v1/usage/summary")
async def get_app_usage_summary(
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> dict[str, Any]:
    """Return aggregated token usage and billing summary for the authenticated app."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        row = (
            await db_session.execute(
                select(
                    func.count(UsageRecordModel.id),
                    func.coalesce(func.sum(UsageRecordModel.prompt_tokens), 0),
                    func.coalesce(func.sum(UsageRecordModel.completion_tokens), 0),
                    func.coalesce(func.sum(UsageRecordModel.total_tokens), 0),
                    func.coalesce(func.sum(UsageRecordModel.cost_usd_micros), 0),
                ).where(UsageRecordModel.app_id == principal.app_id)
            )
        ).one()
        return {
            "app_id": str(principal.app_id),
            "total_billed_runs": int(row[0]),
            "prompt_tokens": int(row[1]),
            "completion_tokens": int(row[2]),
            "total_tokens": int(row[3]),
            "cost_usd_micros": int(row[4]),
        }


@router.get("/v1/usage/records")
async def list_app_usage_records(
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> list[dict[str, Any]]:
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        records = (
            await db_session.scalars(
                select(UsageRecordModel)
                .where(UsageRecordModel.app_id == principal.app_id)
                .order_by(desc(UsageRecordModel.created_at))
                .limit(100)
            )
        ).all()
        return [
            {
                "id": str(r.id),
                "run_id": str(r.run_id),
                "conversation_id": str(r.conversation_id),
                "agent_id": str(r.agent_id),
                "model_provider": r.model_provider,
                "model_name": r.model_name,
                "prompt_tokens": r.prompt_tokens,
                "completion_tokens": r.completion_tokens,
                "total_tokens": r.total_tokens,
                "cost_usd_micros": r.cost_usd_micros,
                "created_at": r.created_at.isoformat(),
            }
            for r in records
        ]


@router.get("/v1/usage/analytics")
async def get_app_usage_analytics(
    request: Request,
    days: int = Query(default=30, ge=1, le=365),
    group_by: Literal["day", "agent", "model"] = Query(default="day"),
    principal: PrincipalContext = Depends(require_app_client),
) -> dict[str, Any]:
    """Return multi-dimensional usage analytics (tokens, cost, tool calls, storage) over a time window."""
    db_manager = request.app.state.db_manager
    since = utcnow() - timedelta(days=days)
    if group_by == "agent":
        key_expr = cast(UsageRecordModel.agent_id, String)
    elif group_by == "model":
        key_expr = UsageRecordModel.model_provider + ":" + UsageRecordModel.model_name
    else:
        key_expr = func.to_char(func.timezone("UTC", UsageRecordModel.created_at), "YYYY-MM-DD")

    async with db_manager.session(app_id=principal.app_id) as db_session:
        agg_rows = (
            await db_session.execute(
                select(
                    key_expr.label("bucket_key"),
                    func.count(UsageRecordModel.id),
                    func.coalesce(func.sum(UsageRecordModel.prompt_tokens), 0),
                    func.coalesce(func.sum(UsageRecordModel.completion_tokens), 0),
                    func.coalesce(func.sum(UsageRecordModel.total_tokens), 0),
                    func.coalesce(func.sum(UsageRecordModel.cost_usd_micros), 0),
                )
                .where(
                    UsageRecordModel.app_id == principal.app_id,
                    UsageRecordModel.created_at >= since,
                )
                .group_by(key_expr)
                .order_by(key_expr.asc())
            )
        ).all()
        storage_bytes = int(
            await db_session.scalar(
                select(func.coalesce(func.sum(FileObjectModel.size_bytes), 0)).where(
                    FileObjectModel.app_id == principal.app_id
                )
            )
            or 0
        )
        tool_calls_count = int(
            await db_session.scalar(
                select(func.count(RunEventModel.id)).where(
                    RunEventModel.app_id == principal.app_id,
                    RunEventModel.created_at >= since,
                    RunEventModel.event_type.in_(("TOOL_CALL_START", "tool_call_start")),
                )
            )
            or 0
        )

    breakdown: list[dict[str, Any]] = []
    total_runs = 0
    total_prompt = 0
    total_completion = 0
    total_tokens = 0
    total_cost = 0

    for b_key, b_runs, b_prompt, b_completion, b_total, b_cost in agg_rows:
        r_val = int(b_runs or 0)
        p_val = int(b_prompt or 0)
        c_val = int(b_completion or 0)
        t_val = int(b_total or 0)
        cost_val = int(b_cost or 0)
        total_runs += r_val
        total_prompt += p_val
        total_completion += c_val
        total_tokens += t_val
        total_cost += cost_val
        breakdown.append(
            {
                "key": str(b_key),
                "runs": r_val,
                "prompt_tokens": p_val,
                "completion_tokens": c_val,
                "total_tokens": t_val,
                "cost_usd_micros": cost_val,
            }
        )

    return {
        "app_id": str(principal.app_id),
        "window_days": days,
        "group_by": group_by,
        "totals": {
            "runs": total_runs,
            "prompt_tokens": total_prompt,
            "completion_tokens": total_completion,
            "total_tokens": total_tokens,
            "cost_usd_micros": total_cost,
            "tool_calls": tool_calls_count,
            "storage_bytes": storage_bytes,
        },
        "breakdown": breakdown,
    }


@router.get("/v1/audit-logs")
async def list_app_audit_logs(
    request: Request,
    action: Optional[str] = Query(default=None),
    resource_type: Optional[str] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    principal: PrincipalContext = Depends(require_app_client),
) -> list[dict[str, Any]]:
    """Return security and configuration audit log entries for the authenticated app."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        rows = await AuditLogRepository(db_session).list_audit_logs(
            principal.app_id,
            action=action,
            resource_type=resource_type,
            limit=limit,
            offset=offset,
        )
        return [
            {
                "id": str(row.id),
                "app_id": str(row.app_id),
                "actor_user_id": str(row.actor_user_id) if row.actor_user_id else None,
                "action": row.action,
                "resource_type": row.resource_type,
                "resource_id": row.resource_id,
                "details": row.details or {},
                "ip_address": row.ip_address,
                "created_at": row.created_at.isoformat(),
            }
            for row in rows
        ]


@router.get("/metrics")
async def prometheus_metrics(
    request: Request,
    authorization: Optional[str] = Header(default=None),
) -> Response:
    """Expose Prometheus metrics for scraping (protected by Bearer token if configured)."""
    settings = request.app.state.settings
    expected = getattr(settings, "metrics_auth_token", None)
    if expected:
        provided = ""
        if authorization and authorization.lower().startswith("bearer "):
            provided = authorization[7:].strip()
        if not provided or not hmac.compare_digest(provided, expected):
            raise AuthenticationError("Invalid or missing metrics bearer token")
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)
