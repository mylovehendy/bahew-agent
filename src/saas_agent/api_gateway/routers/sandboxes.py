"""App-, User-, and Session-isolated Sandbox Management API endpoints (`/v1/sandboxes`)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional
import uuid

from fastapi import APIRouter, Depends, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import desc, select

from saas_agent.api_gateway.auth import PrincipalContext, get_current_principal
from saas_agent.domain.exceptions import PermissionDeniedError
from saas_agent.domain.models import AuditLogModel, SandboxModel

router = APIRouter(prefix="/v1/sandboxes", tags=["sandboxes"])


class SandboxResponse(BaseModel):
    id: uuid.UUID
    app_id: uuid.UUID
    user_id: uuid.UUID
    conversation_id: Optional[uuid.UUID]
    agent_id: Optional[uuid.UUID]
    adk_session_id: str
    scope: str
    env_key: str
    backend_type: str
    external_sandbox_id: Optional[str]
    image: Optional[str]
    working_dir: str
    status: str
    ttl_seconds: int
    expires_at: datetime
    last_active_at: datetime
    resource_limits: dict[str, Any]
    policy_snapshot: dict[str, Any]
    recovery_count: int
    last_error: Optional[str]
    closed_at: Optional[datetime]
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_model(cls, m: SandboxModel) -> "SandboxResponse":
        return cls(
            id=m.id,
            app_id=m.app_id,
            user_id=m.user_id,
            conversation_id=m.conversation_id,
            agent_id=m.agent_id,
            adk_session_id=m.adk_session_id,
            scope=m.scope,
            env_key=m.env_key,
            backend_type=m.backend_type,
            external_sandbox_id=m.external_sandbox_id,
            image=m.image,
            working_dir=m.working_dir,
            status=m.status,
            ttl_seconds=m.ttl_seconds,
            expires_at=m.expires_at,
            last_active_at=m.last_active_at,
            resource_limits=dict(m.resource_limits or {}),
            policy_snapshot=dict(m.policy_snapshot or {}),
            recovery_count=m.recovery_count,
            last_error=m.last_error,
            closed_at=m.closed_at,
            created_at=m.created_at,
            updated_at=m.updated_at,
        )


class RenewSandboxRequest(BaseModel):
    ttl_seconds: Optional[int] = Field(default=None, ge=30, le=86400)


class SandboxAuditLogResponse(BaseModel):
    id: uuid.UUID
    app_id: uuid.UUID
    actor_user_id: Optional[uuid.UUID]
    action: str
    resource_type: str
    resource_id: str
    details: dict[str, Any]
    created_at: datetime


@router.get("", response_model=list[SandboxResponse])
async def list_sandboxes(
    request: Request,
    user_id: Optional[uuid.UUID] = Query(default=None),
    conversation_id: Optional[uuid.UUID] = Query(default=None),
    status_filter: Optional[str] = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    principal: PrincipalContext = Depends(get_current_principal),
) -> list[SandboxResponse]:
    effective_user_id: Optional[uuid.UUID]
    if principal.is_app_client:
        effective_user_id = user_id
    else:
        if user_id is not None and user_id != principal.user_id:
            raise PermissionDeniedError("Cannot list sandboxes belonging to another user")
        effective_user_id = principal.user_id

    sandbox_manager = request.app.state.sandbox_manager
    rows = await sandbox_manager.list_sandboxes(
        app_id=principal.app_id,
        user_id=effective_user_id,
        conversation_id=conversation_id,
        status=status_filter,
        limit=limit,
        offset=offset,
    )
    return [SandboxResponse.from_model(r) for r in rows]


@router.get("/{sandbox_id}", response_model=SandboxResponse)
async def get_sandbox(
    sandbox_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> SandboxResponse:
    sandbox_manager = request.app.state.sandbox_manager
    row = await sandbox_manager.get_sandbox(
        app_id=principal.app_id,
        sandbox_id=sandbox_id,
        user_id=None if principal.is_app_client else principal.user_id,
    )
    return SandboxResponse.from_model(row)


@router.post("/{sandbox_id}/renew", response_model=SandboxResponse)
async def renew_sandbox(
    sandbox_id: uuid.UUID,
    payload: RenewSandboxRequest,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> SandboxResponse:
    sandbox_manager = request.app.state.sandbox_manager
    row = await sandbox_manager.renew_sandbox(
        app_id=principal.app_id,
        sandbox_id=sandbox_id,
        actor_user_id=principal.user_id,
        user_id=None if principal.is_app_client else principal.user_id,
        ttl_seconds=payload.ttl_seconds,
    )
    return SandboxResponse.from_model(row)


@router.delete("/{sandbox_id}", status_code=status.HTTP_204_NO_CONTENT)
async def close_sandbox(
    sandbox_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> Response:
    sandbox_manager = request.app.state.sandbox_manager
    await sandbox_manager.close_sandbox(
        app_id=principal.app_id,
        sandbox_id=sandbox_id,
        actor_user_id=principal.user_id,
        user_id=None if principal.is_app_client else principal.user_id,
        reason="api_delete",
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{sandbox_id}/audit-logs", response_model=list[SandboxAuditLogResponse])
async def list_sandbox_audit_logs(
    sandbox_id: uuid.UUID,
    request: Request,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    principal: PrincipalContext = Depends(get_current_principal),
) -> list[SandboxAuditLogResponse]:
    sandbox_manager = request.app.state.sandbox_manager
    # Enforce app/user ownership first
    await sandbox_manager.get_sandbox(
        app_id=principal.app_id,
        sandbox_id=sandbox_id,
        user_id=None if principal.is_app_client else principal.user_id,
    )
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        stmt = (
            select(AuditLogModel)
            .where(
                AuditLogModel.app_id == principal.app_id,
                AuditLogModel.resource_type == "sandbox",
                AuditLogModel.resource_id == str(sandbox_id),
            )
            .order_by(desc(AuditLogModel.created_at))
            .limit(limit)
            .offset(offset)
        )
        rows = (await db_session.scalars(stmt)).all()
        return [
            SandboxAuditLogResponse(
                id=r.id,
                app_id=r.app_id,
                actor_user_id=r.actor_user_id,
                action=r.action,
                resource_type=r.resource_type,
                resource_id=r.resource_id,
                details=dict(r.details or {}),
                created_at=r.created_at,
            )
            for r in rows
        ]
