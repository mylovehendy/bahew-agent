"""Ambient Agent thin HTTP APIs: `/v1/routines` CRUD + `/v1/agents/{agent_id}/trigger`."""

from __future__ import annotations

from datetime import datetime
import hashlib
import json
from typing import Any, Literal, Optional
import uuid

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from saas_agent.api_gateway.auth import PrincipalContext, get_current_principal
from saas_agent.billing.plan_guard import check_routine_quota
from saas_agent.domain.exceptions import (
    ConflictError,
    DomainError,
    PermissionDeniedError,
    ResourceNotFoundError,
)
from saas_agent.domain.models import AgentRoutineModel, UserModel
from saas_agent.domain.repositories import (
    AgentRepository,
    AuditLogRepository,
    ConversationRepository,
    RunRepository,
)
from saas_agent.worker.executor import RunExecutionCoordinator
from saas_agent.worker.routines import RoutineRepository, RoutineScheduler

router = APIRouter(prefix="/v1/routines", tags=["routines"])
trigger_router = APIRouter(prefix="/v1/agents", tags=["ambient triggers"])


class CreateRoutineRequest(BaseModel):
    agent_id: uuid.UUID
    name: str = Field(..., min_length=1, max_length=160)
    prompt: str = Field(..., min_length=1)
    cron_expression: str = Field(..., min_length=5, max_length=128)
    timezone: str = Field(default="UTC", max_length=64)
    description: Optional[str] = None
    conversation_id: Optional[uuid.UUID] = None
    allowed_secret_keys: list[str] = Field(default_factory=list)
    config: dict[str, Any] = Field(default_factory=dict)
    status: Literal["active", "paused", "disabled"] = "active"
    user_id: Optional[uuid.UUID] = None


class UpdateRoutineRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=160)
    prompt: Optional[str] = Field(default=None, min_length=1)
    cron_expression: Optional[str] = Field(default=None, min_length=5, max_length=128)
    timezone: Optional[str] = Field(default=None, max_length=64)
    status: Optional[Literal["active", "paused", "disabled"]] = None
    allowed_secret_keys: Optional[list[str]] = None
    config: Optional[dict[str, Any]] = None


class RoutineResponse(BaseModel):
    id: uuid.UUID
    app_id: uuid.UUID
    user_id: uuid.UUID
    agent_id: uuid.UUID
    conversation_id: Optional[uuid.UUID]
    name: str
    description: Optional[str]
    prompt: str
    cron_expression: str
    timezone: str
    status: str
    allowed_secret_keys: list[str]
    config: dict[str, Any]
    next_run_at: Optional[datetime]
    last_run_at: Optional[datetime]
    last_run_id: Optional[uuid.UUID]
    last_status: Optional[str]
    last_error: Optional[str]
    run_count: int
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_orm_model(cls, m: AgentRoutineModel) -> "RoutineResponse":
        return cls(
            id=m.id,
            app_id=m.app_id,
            user_id=m.user_id,
            agent_id=m.agent_id,
            conversation_id=m.conversation_id,
            name=m.name,
            description=m.description,
            prompt=m.prompt,
            cron_expression=m.cron_expression,
            timezone=m.timezone,
            status=m.status,
            allowed_secret_keys=list(m.allowed_secret_keys or ()),
            config=dict(m.config_json or {}),
            next_run_at=m.next_run_at,
            last_run_at=m.last_run_at,
            last_run_id=m.last_run_id,
            last_status=m.last_status,
            last_error=m.last_error,
            run_count=int(m.run_count or 0),
            created_at=m.created_at,
            updated_at=m.updated_at,
        )


class TriggerRoutineResponse(BaseModel):
    routine_id: uuid.UUID
    run_id: uuid.UUID
    conversation_id: uuid.UUID
    status: str
    created_at: datetime


class TriggerAgentRequest(BaseModel):
    event_type: str = Field(default="event", min_length=1, max_length=128)
    event_id: Optional[str] = Field(default=None, max_length=200)
    source: Optional[str] = Field(default=None, max_length=128)
    message: Optional[str] = None
    payload: dict[str, Any] = Field(default_factory=dict)
    conversation_id: Optional[uuid.UUID] = None
    title: Optional[str] = Field(default=None, max_length=500)
    state: Optional[dict[str, Any]] = None
    file_ids: Optional[list[uuid.UUID]] = None
    headless: bool = True
    allowed_secret_keys: list[str] = Field(default_factory=list)
    auto_resume_on_crash: bool = True


class TriggerAgentResponse(BaseModel):
    run_id: uuid.UUID
    conversation_id: uuid.UUID
    agent_id: uuid.UUID
    status: str
    event_type: str
    event_id: Optional[str]
    deduplicated: bool = False
    created_at: datetime


def _enforce_routine_ownership(
    principal: PrincipalContext,
    routine: AgentRoutineModel,
) -> None:
    if not principal.is_app_client and routine.user_id != principal.user_id:
        raise PermissionDeniedError("Cannot access another user's routine")


def _compute_trigger_fingerprint(data: dict[str, Any]) -> str:
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _normalize_trigger_idempotency_key(
    *,
    header_key: Optional[str],
    agent_id: uuid.UUID,
    event_id: Optional[str],
) -> Optional[str]:
    if header_key is not None:
        cleaned = header_key.strip()
        if not cleaned:
            raise DomainError("Idempotency-Key header must not be empty")
        if len(cleaned) > 255:
            raise DomainError("Idempotency-Key header must not exceed 255 characters")
        return cleaned
    if event_id is not None and event_id.strip():
        derived = f"trigger:{agent_id.hex}:{event_id.strip()}"
        if len(derived) > 255:
            raise DomainError("Derived idempotency key from event_id exceeds 255 characters")
        return derived
    return None


@router.post("", response_model=RoutineResponse, status_code=status.HTTP_201_CREATED)
async def create_routine(
    payload: CreateRoutineRequest,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> RoutineResponse:
    """Create a scheduled cron routine for an Agent within the authenticated App."""
    db_manager = request.app.state.db_manager
    owner_user_id = principal.user_id

    if payload.user_id is not None and payload.user_id != principal.user_id:
        if not principal.is_app_client:
            raise PermissionDeniedError("Only app service credentials may create routines for another user")
        owner_user_id = payload.user_id

    async with db_manager.session(app_id=principal.app_id) as db_session:
        await check_routine_quota(db_session, app_id=principal.app_id)
        if owner_user_id != principal.user_id:
            target_user = await db_session.scalar(
                select(UserModel.id).where(
                    UserModel.id == owner_user_id,
                    UserModel.app_id == principal.app_id,
                )
            )
            if target_user is None:
                raise ResourceNotFoundError("User", str(owner_user_id))
        if payload.conversation_id is not None:
            await ConversationRepository(db_session).get_conversation(
                app_id=principal.app_id,
                conversation_id=payload.conversation_id,
                user_id=owner_user_id,
            )

    repo = RoutineRepository(db_manager)
    routine = await repo.create_routine(
        app_id=principal.app_id,
        user_id=owner_user_id,
        agent_id=payload.agent_id,
        name=payload.name,
        prompt=payload.prompt,
        cron_expression=payload.cron_expression,
        timezone_name=payload.timezone,
        description=payload.description,
        conversation_id=payload.conversation_id,
        allowed_secret_keys=payload.allowed_secret_keys,
        config=payload.config,
        status=payload.status,
    )

    async with db_manager.session(app_id=principal.app_id) as db_session:
        await AuditLogRepository(db_session).log(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="routine.create",
            resource_type="routine",
            resource_id=str(routine.id),
            details={"agent_id": str(routine.agent_id), "cron_expression": routine.cron_expression},
        )
    return RoutineResponse.from_orm_model(routine)


@router.get("", response_model=list[RoutineResponse])
async def list_routines(
    request: Request,
    user_id: Optional[uuid.UUID] = Query(default=None),
    status_filter: Optional[Literal["active", "paused", "disabled"]] = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    principal: PrincipalContext = Depends(get_current_principal),
) -> list[RoutineResponse]:
    """List scheduled routines visible to the authenticated principal."""
    if principal.is_app_client:
        effective_user_id = user_id
    else:
        if user_id is not None and user_id != principal.user_id:
            raise PermissionDeniedError("Cannot list another user's routines")
        effective_user_id = principal.user_id

    repo = RoutineRepository(request.app.state.db_manager)
    rows = await repo.list_routines(
        app_id=principal.app_id,
        user_id=effective_user_id,
        status=status_filter,
        limit=limit,
    )
    return [RoutineResponse.from_orm_model(r) for r in rows]


@router.get("/{routine_id}", response_model=RoutineResponse)
async def get_routine(
    routine_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> RoutineResponse:
    repo = RoutineRepository(request.app.state.db_manager)
    routine = await repo.get_routine(app_id=principal.app_id, routine_id=routine_id)
    _enforce_routine_ownership(principal, routine)
    return RoutineResponse.from_orm_model(routine)


@router.patch("/{routine_id}", response_model=RoutineResponse)
async def update_routine(
    routine_id: uuid.UUID,
    payload: UpdateRoutineRequest,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> RoutineResponse:
    db_manager = request.app.state.db_manager
    repo = RoutineRepository(db_manager)
    existing = await repo.get_routine(app_id=principal.app_id, routine_id=routine_id)
    _enforce_routine_ownership(principal, existing)

    updated = await repo.update_routine(
        app_id=principal.app_id,
        routine_id=routine_id,
        name=payload.name,
        prompt=payload.prompt,
        cron_expression=payload.cron_expression,
        timezone_name=payload.timezone,
        status=payload.status,
        allowed_secret_keys=payload.allowed_secret_keys,
        config=payload.config,
    )
    async with db_manager.session(app_id=principal.app_id) as db_session:
        await AuditLogRepository(db_session).log(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="routine.update",
            resource_type="routine",
            resource_id=str(updated.id),
            details={"status": updated.status, "cron_expression": updated.cron_expression},
        )
    return RoutineResponse.from_orm_model(updated)


@router.delete("/{routine_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_routine(
    routine_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> Response:
    db_manager = request.app.state.db_manager
    repo = RoutineRepository(db_manager)
    existing = await repo.get_routine(app_id=principal.app_id, routine_id=routine_id)
    _enforce_routine_ownership(principal, existing)

    await repo.delete_routine(app_id=principal.app_id, routine_id=routine_id)
    async with db_manager.session(app_id=principal.app_id) as db_session:
        await AuditLogRepository(db_session).log(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="routine.delete",
            resource_type="routine",
            resource_id=str(routine_id),
            details={},
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{routine_id}/trigger", status_code=status.HTTP_202_ACCEPTED)
async def trigger_routine(
    routine_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> JSONResponse:
    """Manually trigger an existing routine immediately without altering its schedule."""
    db_manager = request.app.state.db_manager
    repo = RoutineRepository(db_manager)
    existing = await repo.get_routine(app_id=principal.app_id, routine_id=routine_id)
    _enforce_routine_ownership(principal, existing)

    scheduler: RoutineScheduler = request.app.state.routine_scheduler
    _, run = await scheduler.trigger_routine_now(
        app_id=principal.app_id,
        routine_id=routine_id,
    )
    resp = TriggerRoutineResponse(
        routine_id=routine_id,
        run_id=run.id,
        conversation_id=run.conversation_id,
        status=run.status,
        created_at=run.created_at,
    )
    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content=resp.model_dump(mode="json"),
        headers={"X-Run-Id": str(run.id)},
    )


def _replay_response_if_matching(
    *,
    existing_run: Any,
    agent_id: uuid.UUID,
    trigger_fingerprint: str,
    event_type: str,
    event_id: Optional[str],
) -> JSONResponse:
    stored_fp = (
        ((existing_run.input_payload or {}).get("forwarded_props") or {}).get(
            "_trigger_fingerprint"
        )
    )
    if existing_run.agent_id != agent_id or stored_fp != trigger_fingerprint:
        raise ConflictError(
            "Idempotency key / event_id already used with a different trigger payload"
        )
    resp = TriggerAgentResponse(
        run_id=existing_run.id,
        conversation_id=existing_run.conversation_id,
        agent_id=existing_run.agent_id,
        status=existing_run.status,
        event_type=event_type,
        event_id=event_id,
        deduplicated=True,
        created_at=existing_run.created_at,
    )
    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content=resp.model_dump(mode="json"),
        headers={
            "X-Run-Id": str(existing_run.id),
            "X-Conversation-Id": str(existing_run.conversation_id),
            "X-Idempotent-Replay": "true",
        },
    )


@trigger_router.post("/{agent_id}/trigger", status_code=status.HTTP_202_ACCEPTED)
async def trigger_agent_event(
    agent_id: uuid.UUID,
    payload: TriggerAgentRequest,
    request: Request,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    principal: PrincipalContext = Depends(get_current_principal),
) -> JSONResponse:
    """Inbound Ambient Event Trigger: deduplicate, ensure conversation, and launch decoupled Run."""
    clean_message = (payload.message or "").strip()
    if not clean_message and not payload.payload:
        raise DomainError("Trigger request requires non-empty 'message' or 'payload'")

    effective_message = (
        clean_message
        if clean_message
        else (
            f"Event '{payload.event_type}'"
            + (f" from '{payload.source}'" if payload.source else "")
            + ":\n"
            + json.dumps(payload.payload, ensure_ascii=False, sort_keys=True)
        )
    )
    effective_idem_key = _normalize_trigger_idempotency_key(
        header_key=idempotency_key,
        agent_id=agent_id,
        event_id=payload.event_id,
    )
    clean_secret_keys = [
        str(k).strip() for k in payload.allowed_secret_keys if str(k).strip()
    ]
    trigger_fingerprint = _compute_trigger_fingerprint(
        {
            "agent_id": str(agent_id),
            "event_type": payload.event_type,
            "source": payload.source,
            "message": payload.message,
            "payload": payload.payload,
            "conversation_id": str(payload.conversation_id) if payload.conversation_id else None,
            "state": payload.state,
            "file_ids": [str(f) for f in (payload.file_ids or ())],
            "headless": bool(payload.headless),
            "allowed_secret_keys": clean_secret_keys,
        }
    )

    db_manager = request.app.state.db_manager
    coordinator: RunExecutionCoordinator = request.app.state.coordinator

    async with db_manager.session(app_id=principal.app_id) as db_session:
        await AgentRepository(db_session).get_agent(principal.app_id, agent_id)

        # Pre-check idempotency BEFORE creating any conversation to prevent orphan threads.
        if effective_idem_key is not None:
            existing_run = await RunRepository(db_session).find_by_idempotency_key(
                app_id=principal.app_id,
                user_id=principal.user_id,
                idempotency_key=effective_idem_key,
            )
            if existing_run is not None:
                return _replay_response_if_matching(
                    existing_run=existing_run,
                    agent_id=agent_id,
                    trigger_fingerprint=trigger_fingerprint,
                    event_type=payload.event_type,
                    event_id=payload.event_id,
                )

        conv_repo = ConversationRepository(db_session)
        if payload.conversation_id is not None:
            conv = await conv_repo.get_conversation(
                app_id=principal.app_id,
                conversation_id=payload.conversation_id,
                user_id=principal.user_id,
            )
            if conv.agent_id != agent_id:
                raise DomainError(
                    f"Conversation '{payload.conversation_id}' belongs to a different agent"
                )
            conv_id = conv.id
        else:
            conv = await conv_repo.create_conversation(
                app_id=principal.app_id,
                user_id=principal.user_id,
                agent_id=agent_id,
                title=(payload.title or f"[Event] {payload.event_type}")[:120],
                metadata_json={
                    "trigger": "inbound_event",
                    "event_type": payload.event_type,
                    "source": payload.source,
                    "event_id": payload.event_id,
                    "headless": bool(payload.headless),
                },
            )
            conv_id = conv.id

    headless_meta: Optional[dict[str, Any]] = (
        {
            "headless": True,
            "trigger": "inbound_event",
            "event_type": payload.event_type,
            "block_ask_verdicts": True,
            "allowed_secret_keys": clean_secret_keys,
        }
        if payload.headless
        else None
    )

    try:
        run = await coordinator.start_run(
            app_id=principal.app_id,
            user_id=principal.user_id,
            conversation_id=conv_id,
            user_message=effective_message,
            state=payload.state,
            forwarded_props={
                "trigger": "inbound_event",
                "event_type": payload.event_type,
                "event_id": payload.event_id,
                "source": payload.source,
                "event_payload": payload.payload,
                "_trigger_fingerprint": trigger_fingerprint,
            },
            file_ids=payload.file_ids,
            auto_resume_on_crash=payload.auto_resume_on_crash,
            idempotency_key=effective_idem_key,
            headless_isolation=headless_meta,
        )
    except ConflictError:
        if effective_idem_key is None:
            raise
        async with db_manager.session(app_id=principal.app_id) as db_session:
            existing_run = await RunRepository(db_session).find_by_idempotency_key(
                app_id=principal.app_id,
                user_id=principal.user_id,
                idempotency_key=effective_idem_key,
            )
            if existing_run is not None:
                return _replay_response_if_matching(
                    existing_run=existing_run,
                    agent_id=agent_id,
                    trigger_fingerprint=trigger_fingerprint,
                    event_type=payload.event_type,
                    event_id=payload.event_id,
                )
        raise

    resp = TriggerAgentResponse(
        run_id=run.id,
        conversation_id=run.conversation_id,
        agent_id=agent_id,
        status=run.status,
        event_type=payload.event_type,
        event_id=payload.event_id,
        deduplicated=False,
        created_at=run.created_at,
    )
    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content=resp.model_dump(mode="json"),
        headers={
            "X-Run-Id": str(run.id),
            "X-Conversation-Id": str(run.conversation_id),
        },
    )
