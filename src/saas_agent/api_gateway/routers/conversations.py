"""Business Conversation endpoints and decoupled ADK Session management."""

from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
from datetime import datetime
import json
import re
from typing import Any, Literal, Optional
import uuid

from ag_ui_adk.event_translator import adk_events_to_messages
from fastapi import APIRouter, Depends, Query, Request, Response, status
from google.adk.events import get_active_events
from google.genai import types
from pydantic import BaseModel, Field
from sqlalchemy import select

from saas_agent.api_gateway.auth import PrincipalContext, get_current_principal
from saas_agent.domain.exceptions import ConflictError, DomainError, ResourceNotFoundError
from saas_agent.domain.models import (
    AdkSessionBindingModel,
    ConversationModel,
    RunEventModel,
    RunModel,
    RunStatus,
)
from saas_agent.domain.repositories import (
    AgentRepository,
    AuditLogRepository,
    ConversationRepository,
)
from saas_agent.event_engine.sanitizer import filter_public_state, is_internal_state_key

router = APIRouter(prefix="/v1/conversations", tags=["conversations"])


class CreateConversationRequest(BaseModel):
    agent_id: uuid.UUID
    title: str = Field(default="New Conversation", max_length=500)
    metadata: dict[str, Any] = Field(default_factory=dict)


class UpdateConversationRequest(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=500)
    status: Optional[Literal["active", "archived"]] = None
    metadata: Optional[dict[str, Any]] = None


class AdkSessionBindingResponse(BaseModel):
    id: uuid.UUID
    app_id: uuid.UUID
    user_id: uuid.UUID
    conversation_id: uuid.UUID
    agent_id: uuid.UUID
    adk_app_name: str
    adk_user_id: str
    adk_session_id: str
    generation: int
    status: str
    created_at: datetime

    @classmethod
    def from_orm_model(cls, b: AdkSessionBindingModel) -> AdkSessionBindingResponse:
        return cls(
            id=b.id,
            app_id=b.app_id,
            user_id=b.user_id,
            conversation_id=b.conversation_id,
            agent_id=b.agent_id,
            adk_app_name=b.adk_app_name,
            adk_user_id=b.adk_user_id,
            adk_session_id=b.adk_session_id,
            generation=b.generation,
            status=b.status,
            created_at=b.created_at,
        )


class ConversationResponse(BaseModel):
    id: uuid.UUID
    app_id: uuid.UUID
    user_id: uuid.UUID
    agent_id: uuid.UUID
    title: str
    status: str
    active_adk_session_id: Optional[str]
    session_generation: int
    metadata: dict[str, Any]
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_orm_model(cls, c: ConversationModel) -> ConversationResponse:
        return cls(
            id=c.id,
            app_id=c.app_id,
            user_id=c.user_id,
            agent_id=c.agent_id,
            title=c.title,
            status=c.status,
            active_adk_session_id=c.active_adk_session_id,
            session_generation=c.session_generation,
            metadata=c.metadata_json,
            created_at=c.created_at,
            updated_at=c.updated_at,
        )


@router.post(
    "",
    response_model=ConversationResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_conversation(
    payload: CreateConversationRequest,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> ConversationResponse:
    """Create a business Conversation and bind its initial app-isolated ADK Session."""
    db_manager = request.app.state.db_manager
    session_adapter = request.app.state.session_adapter

    async with db_manager.session(app_id=principal.app_id) as db_session:
        repo = ConversationRepository(db_session)
        conv = await repo.create_conversation(
            app_id=principal.app_id,
            user_id=principal.user_id,
            agent_id=payload.agent_id,
            title=payload.title,
            metadata_json=payload.metadata,
        )
        await session_adapter.ensure_session_for_conversation(
            db_session,
            app_id=principal.app_id,
            user_id=principal.user_id,
            conversation_id=conv.id,
            agent_id=conv.agent_id,
            force_rotate=False,
        )
        return ConversationResponse.from_orm_model(conv)


@router.get("", response_model=list[ConversationResponse])
async def list_conversations(
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> list[ConversationResponse]:
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        repo = ConversationRepository(db_session)
        convs = await repo.list_conversations(
            app_id=principal.app_id,
            user_id=principal.user_id,
        )
        return [ConversationResponse.from_orm_model(c) for c in convs]


@router.get("/{conversation_id}", response_model=ConversationResponse)
async def get_conversation(
    conversation_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> ConversationResponse:
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        repo = ConversationRepository(db_session)
        conv = await repo.get_conversation(
            app_id=principal.app_id,
            conversation_id=conversation_id,
            user_id=principal.user_id,
        )
        return ConversationResponse.from_orm_model(conv)


@router.patch("/{conversation_id}", response_model=ConversationResponse)
async def update_conversation(
    conversation_id: uuid.UUID,
    payload: UpdateConversationRequest,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> ConversationResponse:
    """Update a conversation's title, archive status, or metadata."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        conv = await ConversationRepository(db_session).update_conversation(
            principal.app_id,
            conversation_id,
            user_id=principal.user_id,
            title=payload.title,
            status=payload.status,
            metadata_json=payload.metadata,
        )
        resp = ConversationResponse.from_orm_model(conv)
    if payload.status == "archived":
        sbx_mgr = getattr(request.app.state, "sandbox_manager", None)
        if sbx_mgr is not None:
            await sbx_mgr.close_conversation_sandboxes(
                app_id=principal.app_id,
                conversation_id=conversation_id,
                user_id=principal.user_id,
                reason="conversation_archived",
            )
    return resp


@router.delete("/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_conversation(
    conversation_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> Response:
    """Soft-delete a conversation owned by the caller."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        await ConversationRepository(db_session).soft_delete_conversation(
            principal.app_id,
            conversation_id,
            user_id=principal.user_id,
        )
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="conversation.delete",
            resource_type="conversation",
            resource_id=str(conversation_id),
            details={},
            ip_address=request.client.host if request.client else None,
        )
    sbx_mgr = getattr(request.app.state, "sandbox_manager", None)
    if sbx_mgr is not None:
        await sbx_mgr.close_conversation_sandboxes(
            app_id=principal.app_id,
            conversation_id=conversation_id,
            user_id=principal.user_id,
            reason="conversation_deleted",
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{conversation_id}/rotate-session",
    response_model=ConversationResponse,
)
async def rotate_adk_session(
    conversation_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> ConversationResponse:
    """Rotate the underlying ADK Session while preserving the business Conversation ID."""
    db_manager = request.app.state.db_manager
    session_adapter = request.app.state.session_adapter
    coordinator = getattr(request.app.state, "coordinator", None)

    async with db_manager.session(app_id=principal.app_id) as db_session:
        repo = ConversationRepository(db_session)
        conv = await repo.get_conversation(
            app_id=principal.app_id,
            conversation_id=conversation_id,
            user_id=principal.user_id,
        )
        if coordinator is not None:
            bindings = await repo.list_session_bindings(principal.app_id, conv.id)
            active_binding = next((b for b in bindings if b.status == "active"), None)
            if active_binding is not None:
                try:
                    agent_model = await AgentRepository(db_session).get_agent(
                        principal.app_id, conv.agent_id
                    )
                    await coordinator._maybe_enqueue_memory_ingestion(
                        agent_model=agent_model,
                        session_binding=active_binding,
                    )
                except ResourceNotFoundError:
                    pass
        await session_adapter.ensure_session_for_conversation(
            db_session,
            app_id=principal.app_id,
            user_id=principal.user_id,
            conversation_id=conv.id,
            agent_id=conv.agent_id,
            force_rotate=True,
        )
        return ConversationResponse.from_orm_model(conv)


@router.get(
    "/{conversation_id}/adk-sessions",
    response_model=list[AdkSessionBindingResponse],
)
async def list_conversation_adk_sessions(
    conversation_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> list[AdkSessionBindingResponse]:
    """List all historical and active ADK Sessions bound to a business Conversation."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        repo = ConversationRepository(db_session)
        _ = await repo.get_conversation(
            app_id=principal.app_id,
            conversation_id=conversation_id,
            user_id=principal.user_id,
        )
        bindings = await repo.list_session_bindings(
            app_id=principal.app_id,
            conversation_id=conversation_id,
        )
        return [AdkSessionBindingResponse.from_orm_model(b) for b in bindings]


class CompactionSummaryInfo(BaseModel):
    event_id: Optional[str] = None
    start_timestamp: Optional[float] = None
    end_timestamp: Optional[float] = None
    timestamp: Optional[float] = None


class ConversationStateResponse(BaseModel):
    conversation_id: uuid.UUID
    adk_session_id: str
    state: dict[str, Any]
    user_state: dict[str, Any]
    messages: list[dict[str, Any]]
    event_count: int
    compaction_count: int = 0
    compactions: list[CompactionSummaryInfo] = Field(default_factory=list)


class RewindConversationRequest(BaseModel):
    rewind_before_invocation_id: str = Field(..., min_length=1)


class SaveArtifactRequest(BaseModel):
    filename: str = Field(..., min_length=1, max_length=255)
    mime_type: str = Field(default="text/plain", max_length=128)
    content_text: Optional[str] = None
    content_base64: Optional[str] = None
    scope: str = Field(default="session", pattern="^(session|user)$")
    custom_metadata: Optional[dict[str, Any]] = None


class ArtifactVersionInfoResponse(BaseModel):
    filename: str
    version: int
    mime_type: str
    canonical_uri: str
    custom_metadata: dict[str, Any]


class ArtifactDetailResponse(BaseModel):
    filename: str
    version: int
    mime_type: str
    content_text: Optional[str] = None
    content_base64: str
    canonical_uri: str
    custom_metadata: dict[str, Any]


def _filter_active_session_events(events: list[Any]) -> list[Any]:
    return list(get_active_events(list(events)))


_A2UI_JSON_TAG_RE = re.compile(
    r"<a2ui-json>\s*([\s\S]*?)\s*</a2ui-json>",
    re.IGNORECASE,
)


def _extract_inline_a2ui_operations(raw_text: str) -> list[dict[str, Any]]:
    from saas_agent.agent_runtime.a2ui_service import normalize_a2ui_operations_for_wire

    if not raw_text:
        return []
    ops: list[dict[str, Any]] = []
    for match in _A2UI_JSON_TAG_RE.finditer(raw_text):
        payload = (match.group(1) or "").strip()
        if not payload:
            continue
        try:
            parsed = json.loads(payload)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, list):
            ops.extend(item for item in parsed if isinstance(item, dict))
        elif isinstance(parsed, dict):
            ops.append(parsed)
    if not ops:
        return []
    return normalize_a2ui_operations_for_wire(ops)


async def _load_conversation_reasoning(
    db_session: Any,
    *,
    app_id: uuid.UUID,
    conversation_id: uuid.UUID,
) -> tuple[dict[str, str], list[str]]:
    """Load persisted `REASONING_MESSAGE_CONTENT` grouped by invocation/run for a conversation."""
    rows = (
        await db_session.execute(
            select(
                RunEventModel.run_id,
                RunEventModel.payload,
                RunModel.adk_invocation_id,
            )
            .join(RunModel, RunModel.id == RunEventModel.run_id)
            .where(
                RunEventModel.app_id == app_id,
                RunEventModel.conversation_id == conversation_id,
                RunEventModel.event_type == "REASONING_MESSAGE_CONTENT",
            )
            .order_by(RunModel.created_at.asc(), RunEventModel.seq.asc())
        )
    ).all()
    if not rows:
        return {}, []

    run_order: list[Any] = []
    run_invocation: dict[Any, str] = {}
    run_msg_deltas: dict[Any, dict[str, list[str]]] = {}

    for run_id, payload, inv_id in rows:
        if run_id not in run_msg_deltas:
            run_order.append(run_id)
            run_msg_deltas[run_id] = {}
        if inv_id and run_id not in run_invocation:
            run_invocation[run_id] = str(inv_id)
        data = payload if isinstance(payload, Mapping) else {}
        delta = data.get("delta")
        if not isinstance(delta, str) or not delta:
            continue
        msg_key = str(data.get("messageId") or "_default")
        run_msg_deltas[run_id].setdefault(msg_key, []).append(delta)

    by_invocation: dict[str, str] = {}
    ordered_runs: list[str] = []
    for run_id in run_order:
        blocks = [
            "".join(parts).strip()
            for parts in run_msg_deltas[run_id].values()
            if parts
        ]
        combined = "\n\n".join(b for b in blocks if b)
        if not combined:
            continue
        ordered_runs.append(combined)
        inv = run_invocation.get(run_id)
        if inv:
            if inv in by_invocation:
                by_invocation[inv] = f"{by_invocation[inv]}\n\n{combined}"
            else:
                by_invocation[inv] = combined
    return by_invocation, ordered_runs


def _extract_conversation_messages(
    events: list[Any],
    *,
    reasoning_by_invocation: Optional[Mapping[str, str]] = None,
    ordered_run_reasonings: Optional[Sequence[str]] = None,
) -> list[dict[str, Any]]:
    from saas_agent.agent_runtime.a2ui_service import (
        extract_a2ui_operations_from_payload,
        normalize_a2ui_operations_for_wire,
        strip_a2ui_tags,
    )

    active_events = _filter_active_session_events(events)
    event_id_to_invocation: dict[str, str] = {}
    for ev in active_events:
        ev_id = getattr(ev, "id", None)
        inv_id = getattr(ev, "invocation_id", None)
        if ev_id and inv_id:
            event_id_to_invocation[str(ev_id)] = str(inv_id)

    agui_messages = adk_events_to_messages(active_events)
    serialized: list[dict[str, Any]] = []
    pending_tool_ops: list[dict[str, Any]] = []
    pending_reasoning: list[str] = []
    attached_invocations: set[str] = set()
    assistant_turn_idx = -1
    in_assistant_turn = False

    for m in agui_messages:
        item = json.loads(m.model_dump_json(by_alias=True, exclude_none=True))
        role = item.get("role")
        content = item.get("content")
        if role == "reasoning":
            if isinstance(content, str) and content.strip():
                pending_reasoning.append(content.strip())
            continue
        if role == "user":
            pending_reasoning.clear()
            in_assistant_turn = False
        elif role == "tool":
            if isinstance(content, str):
                tool_ops = extract_a2ui_operations_from_payload(content)
                if tool_ops:
                    pending_tool_ops.extend(normalize_a2ui_operations_for_wire(tool_ops))
        elif role == "assistant":
            if not in_assistant_turn:
                in_assistant_turn = True
                assistant_turn_idx += 1

            if isinstance(content, str):
                a2ui_ops = pending_tool_ops + _extract_inline_a2ui_operations(content)
                pending_tool_ops = []
                cleaned = strip_a2ui_tags(content)
                if not cleaned and not a2ui_ops and not item.get("toolCalls"):
                    continue
                item["content"] = cleaned
                if a2ui_ops:
                    item["a2uiOperations"] = a2ui_ops

            inv_id = event_id_to_invocation.get(str(item.get("id") or ""))
            if pending_reasoning:
                item["reasoning"] = "\n\n".join(pending_reasoning)
                pending_reasoning.clear()
                if inv_id:
                    attached_invocations.add(inv_id)
            elif inv_id and reasoning_by_invocation and inv_id in reasoning_by_invocation:
                if inv_id not in attached_invocations:
                    item["reasoning"] = reasoning_by_invocation[inv_id]
                    attached_invocations.add(inv_id)
            elif (
                not inv_id
                and ordered_run_reasonings
                and 0 <= assistant_turn_idx < len(ordered_run_reasonings)
            ):
                turn_key = f"__turn_{assistant_turn_idx}"
                if turn_key not in attached_invocations:
                    item["reasoning"] = ordered_run_reasonings[assistant_turn_idx]
                    attached_invocations.add(turn_key)
        serialized.append(item)
    return serialized


def _extract_compaction_metadata(events: list[Any]) -> list[CompactionSummaryInfo]:
    compactions: list[CompactionSummaryInfo] = []
    for evt in _filter_active_session_events(events):
        actions = getattr(evt, "actions", None)
        comp = getattr(actions, "compaction", None) if actions else None
        if comp is None:
            continue
        compactions.append(
            CompactionSummaryInfo(
                event_id=getattr(evt, "id", None),
                start_timestamp=getattr(comp, "start_timestamp", None),
                end_timestamp=getattr(comp, "end_timestamp", None),
                timestamp=getattr(evt, "timestamp", None),
            )
        )
    return compactions


@router.get("/{conversation_id}/messages", response_model=list[dict[str, Any]])
async def list_conversation_messages(
    conversation_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> list[dict[str, Any]]:
    """Return user-facing AG-UI message history for a Conversation without exposing ADK session internals."""
    db_manager = request.app.state.db_manager
    session_adapter = request.app.state.session_adapter

    async with db_manager.session(app_id=principal.app_id) as db_session:
        conv = await ConversationRepository(db_session).get_conversation(
            app_id=principal.app_id,
            conversation_id=conversation_id,
            user_id=principal.user_id,
        )
        binding = await session_adapter.ensure_session_for_conversation(
            db_session,
            app_id=principal.app_id,
            user_id=principal.user_id,
            conversation_id=conv.id,
            agent_id=conv.agent_id,
            force_rotate=False,
        )
        _, adk_session = await session_adapter.get_verified_adk_session(
            db_session,
            app_id=principal.app_id,
            adk_session_id=binding.adk_session_id,
            user_id=principal.user_id,
        )
        reasoning_by_inv, ordered_reasonings = await _load_conversation_reasoning(
            db_session,
            app_id=principal.app_id,
            conversation_id=conv.id,
        )
    events = list((adk_session.events if adk_session else None) or [])
    return _extract_conversation_messages(
        events,
        reasoning_by_invocation=reasoning_by_inv,
        ordered_run_reasonings=ordered_reasonings,
    )


@router.get(
    "/{conversation_id}/state",
    response_model=ConversationStateResponse,
)
async def get_conversation_adk_state(
    conversation_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> ConversationStateResponse:
    """Return the conversation's ADK Session state, user state, and AG-UI message history (`adk_events_to_messages`)."""
    db_manager = request.app.state.db_manager
    session_adapter = request.app.state.session_adapter

    async with db_manager.session(app_id=principal.app_id) as db_session:
        conv_repo = ConversationRepository(db_session)
        conv = await conv_repo.get_conversation(
            app_id=principal.app_id,
            conversation_id=conversation_id,
            user_id=principal.user_id,
        )
        binding = await session_adapter.ensure_session_for_conversation(
            db_session,
            app_id=principal.app_id,
            user_id=principal.user_id,
            conversation_id=conv.id,
            agent_id=conv.agent_id,
            force_rotate=False,
        )
        _, adk_session = await session_adapter.get_verified_adk_session(
            db_session,
            app_id=principal.app_id,
            adk_session_id=binding.adk_session_id,
            user_id=principal.user_id,
        )
        guarded_proxy = session_adapter.build_guarded_proxy(binding)
        user_state = await guarded_proxy.get_user_state(
            app_name=binding.adk_app_name,
            user_id=binding.adk_user_id,
        )
        reasoning_by_inv, ordered_reasonings = await _load_conversation_reasoning(
            db_session,
            app_id=principal.app_id,
            conversation_id=conv.id,
        )
    agent_model = await AgentRepository.resolve_effective_agent(
        db_manager, app_id=principal.app_id, agent_id=conv.agent_id
    )
    allowed_user_keys = request.app.state.runner_adapter.resolve_allowed_scoped_state_keys(
        agent_model.config or {}
    )

    events = list((adk_session.events if adk_session else None) or [])
    serialized_messages = _extract_conversation_messages(
        events,
        reasoning_by_invocation=reasoning_by_inv,
        ordered_run_reasonings=ordered_reasonings,
    )
    compactions = _extract_compaction_metadata(events)
    raw_state = dict((adk_session.state if adk_session else None) or {})
    public_state = filter_public_state(raw_state, allowed_user_keys=allowed_user_keys)
    public_user_state = {
        k: v
        for k, v in (user_state or {}).items()
        if not is_internal_state_key(
            f"user:{k}", allowed_user_keys=allowed_user_keys
        )
    }
    return ConversationStateResponse(
        conversation_id=conversation_id,
        adk_session_id=binding.adk_session_id,
        state=public_state,
        user_state=public_user_state,
        messages=serialized_messages,
        event_count=len(events),
        compaction_count=len(compactions),
        compactions=compactions,
    )


@router.post(
    "/{conversation_id}/rewind",
    response_model=ConversationStateResponse,
)
async def rewind_conversation_session(
    conversation_id: uuid.UUID,
    payload: RewindConversationRequest,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> ConversationStateResponse:
    """Rewind a conversation's ADK session state and artifacts before a given `invocation_id` using ADK `Runner.rewind_async`."""
    db_manager = request.app.state.db_manager
    session_adapter = request.app.state.session_adapter
    runner_adapter = request.app.state.runner_adapter

    async with db_manager.session(app_id=principal.app_id) as db_session:
        conv_repo = ConversationRepository(db_session)
        conv = await conv_repo.get_conversation(
            app_id=principal.app_id,
            conversation_id=conversation_id,
            user_id=principal.user_id,
        )
        active_run_id = await db_session.scalar(
            select(RunModel.id).where(
                RunModel.app_id == principal.app_id,
                RunModel.conversation_id == conv.id,
                RunModel.status.in_(
                    [
                        RunStatus.QUEUED.value,
                        RunStatus.RUNNING.value,
                        RunStatus.CANCELLING.value,
                    ]
                ),
            ).limit(1)
        )
        if active_run_id is not None:
            raise ConflictError(
                "Cannot rewind session while a run is active on this conversation."
            )
        binding = await session_adapter.ensure_session_for_conversation(
            db_session,
            app_id=principal.app_id,
            user_id=principal.user_id,
            conversation_id=conv.id,
            agent_id=conv.agent_id,
            force_rotate=False,
        )
    agent_model = await AgentRepository.resolve_effective_agent(
        db_manager, app_id=principal.app_id, agent_id=conv.agent_id
    )

    await runner_adapter.rewind_session_async(
        agent_model=agent_model,
        session_binding=binding,
        rewind_before_invocation_id=payload.rewind_before_invocation_id,
    )
    return await get_conversation_adk_state(
        conversation_id=conversation_id,
        request=request,
        principal=principal,
    )


@router.post(
    "/{conversation_id}/artifacts",
    response_model=ArtifactVersionInfoResponse,
    status_code=status.HTTP_201_CREATED,
)
async def save_conversation_artifact(
    conversation_id: uuid.UUID,
    payload: SaveArtifactRequest,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> ArtifactVersionInfoResponse:
    """Save a versioned artifact into ADK `PostgresArtifactService` (`BaseArtifactService`)."""
    if payload.content_text is None and payload.content_base64 is None:
        raise DomainError("Either 'content_text' or 'content_base64' must be provided")

    db_manager = request.app.state.db_manager
    session_adapter = request.app.state.session_adapter
    artifact_service = request.app.state.artifact_service

    async with db_manager.session(app_id=principal.app_id) as db_session:
        conv_repo = ConversationRepository(db_session)
        conv = await conv_repo.get_conversation(
            app_id=principal.app_id,
            conversation_id=conversation_id,
            user_id=principal.user_id,
        )
        binding = await session_adapter.ensure_session_for_conversation(
            db_session,
            app_id=principal.app_id,
            user_id=principal.user_id,
            conversation_id=conv.id,
            agent_id=conv.agent_id,
            force_rotate=False,
        )

    effective_filename = payload.filename
    if payload.scope == "user" and not effective_filename.startswith("user:"):
        effective_filename = f"user:{effective_filename}"

    if payload.content_base64 is not None:
        raw_bytes = base64.b64decode(payload.content_base64)
        part = types.Part(
            inline_data=types.Blob(
                mime_type=payload.mime_type,
                data=raw_bytes,
            )
        )
    else:
        part = types.Part(
            inline_data=types.Blob(
                mime_type=payload.mime_type,
                data=(payload.content_text or "").encode("utf-8"),
            )
        )

    version = await artifact_service.save_artifact(
        app_name=binding.adk_app_name,
        user_id=binding.adk_user_id,
        session_id=binding.adk_session_id,
        filename=effective_filename,
        artifact=part,
        custom_metadata=payload.custom_metadata,
    )
    ver_meta = await artifact_service.get_artifact_version(
        app_name=binding.adk_app_name,
        user_id=binding.adk_user_id,
        session_id=binding.adk_session_id,
        filename=effective_filename,
        version=version,
    )
    return ArtifactVersionInfoResponse(
        filename=effective_filename,
        version=version,
        mime_type=ver_meta.mime_type if ver_meta and ver_meta.mime_type else payload.mime_type,
        canonical_uri=ver_meta.canonical_uri if ver_meta else "",
        custom_metadata=dict(ver_meta.custom_metadata) if ver_meta else (payload.custom_metadata or {}),
    )


@router.get(
    "/{conversation_id}/artifacts",
    response_model=list[str],
)
async def list_conversation_artifacts(
    conversation_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> list[str]:
    """List artifact keys visible in the conversation's ADK session and user scope."""
    db_manager = request.app.state.db_manager
    session_adapter = request.app.state.session_adapter
    artifact_service = request.app.state.artifact_service

    async with db_manager.session(app_id=principal.app_id) as db_session:
        conv_repo = ConversationRepository(db_session)
        conv = await conv_repo.get_conversation(
            app_id=principal.app_id,
            conversation_id=conversation_id,
            user_id=principal.user_id,
        )
        binding = await session_adapter.ensure_session_for_conversation(
            db_session,
            app_id=principal.app_id,
            user_id=principal.user_id,
            conversation_id=conv.id,
            agent_id=conv.agent_id,
            force_rotate=False,
        )

    return await artifact_service.list_artifact_keys(
        app_name=binding.adk_app_name,
        user_id=binding.adk_user_id,
        session_id=binding.adk_session_id,
    )


@router.get(
    "/{conversation_id}/artifacts/{filename:path}/versions",
    response_model=list[ArtifactVersionInfoResponse],
)
async def list_conversation_artifact_versions(
    conversation_id: uuid.UUID,
    filename: str,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> list[ArtifactVersionInfoResponse]:
    """List all versions of an artifact in the conversation's ADK session."""
    db_manager = request.app.state.db_manager
    session_adapter = request.app.state.session_adapter
    artifact_service = request.app.state.artifact_service

    async with db_manager.session(app_id=principal.app_id) as db_session:
        conv_repo = ConversationRepository(db_session)
        conv = await conv_repo.get_conversation(
            app_id=principal.app_id,
            conversation_id=conversation_id,
            user_id=principal.user_id,
        )
        binding = await session_adapter.ensure_session_for_conversation(
            db_session,
            app_id=principal.app_id,
            user_id=principal.user_id,
            conversation_id=conv.id,
            agent_id=conv.agent_id,
            force_rotate=False,
        )

    versions = await artifact_service.list_artifact_versions(
        app_name=binding.adk_app_name,
        user_id=binding.adk_user_id,
        session_id=binding.adk_session_id,
        filename=filename,
    )
    return [
        ArtifactVersionInfoResponse(
            filename=filename,
            version=v.version,
            mime_type=v.mime_type or "application/octet-stream",
            canonical_uri=v.canonical_uri,
            custom_metadata=dict(v.custom_metadata),
        )
        for v in versions
    ]


@router.get(
    "/{conversation_id}/artifacts/{filename:path}",
    response_model=ArtifactDetailResponse,
)
async def get_conversation_artifact(
    conversation_id: uuid.UUID,
    filename: str,
    request: Request,
    version: Optional[int] = Query(default=None),
    principal: PrincipalContext = Depends(get_current_principal),
) -> ArtifactDetailResponse:
    """Load a specific or latest version of a conversation artifact from `PostgresArtifactService`."""
    db_manager = request.app.state.db_manager
    session_adapter = request.app.state.session_adapter
    artifact_service = request.app.state.artifact_service

    async with db_manager.session(app_id=principal.app_id) as db_session:
        conv_repo = ConversationRepository(db_session)
        conv = await conv_repo.get_conversation(
            app_id=principal.app_id,
            conversation_id=conversation_id,
            user_id=principal.user_id,
        )
        binding = await session_adapter.ensure_session_for_conversation(
            db_session,
            app_id=principal.app_id,
            user_id=principal.user_id,
            conversation_id=conv.id,
            agent_id=conv.agent_id,
            force_rotate=False,
        )

    part = await artifact_service.load_artifact(
        app_name=binding.adk_app_name,
        user_id=binding.adk_user_id,
        session_id=binding.adk_session_id,
        filename=filename,
        version=version,
    )
    if part is None:
        raise ResourceNotFoundError("Artifact", filename)

    ver_meta = await artifact_service.get_artifact_version(
        app_name=binding.adk_app_name,
        user_id=binding.adk_user_id,
        session_id=binding.adk_session_id,
        filename=filename,
        version=version,
    )
    if part.inline_data and part.inline_data.data is not None:
        raw_bytes = bytes(part.inline_data.data)
        mime_type = part.inline_data.mime_type or "application/octet-stream"
    else:
        raw_bytes = (part.text or "").encode("utf-8")
        mime_type = "text/plain"

    text_val: Optional[str] = None
    try:
        text_val = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        text_val = None

    return ArtifactDetailResponse(
        filename=filename,
        version=ver_meta.version if ver_meta else (version or 0),
        mime_type=ver_meta.mime_type if ver_meta and ver_meta.mime_type else mime_type,
        content_text=text_val,
        content_base64=base64.b64encode(raw_bytes).decode("ascii"),
        canonical_uri=ver_meta.canonical_uri if ver_meta else "",
        custom_metadata=dict(ver_meta.custom_metadata) if ver_meta else {},
    )


@router.delete(
    "/{conversation_id}/artifacts/{filename:path}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
async def delete_conversation_artifact(
    conversation_id: uuid.UUID,
    filename: str,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> Response:
    """Delete all versions of an artifact from `PostgresArtifactService`."""
    db_manager = request.app.state.db_manager
    session_adapter = request.app.state.session_adapter
    artifact_service = request.app.state.artifact_service

    async with db_manager.session(app_id=principal.app_id) as db_session:
        conv_repo = ConversationRepository(db_session)
        conv = await conv_repo.get_conversation(
            app_id=principal.app_id,
            conversation_id=conversation_id,
            user_id=principal.user_id,
        )
        binding = await session_adapter.ensure_session_for_conversation(
            db_session,
            app_id=principal.app_id,
            user_id=principal.user_id,
            conversation_id=conv.id,
            agent_id=conv.agent_id,
            force_rotate=False,
        )

    await artifact_service.delete_artifact(
        app_name=binding.adk_app_name,
        user_id=binding.adk_user_id,
        session_id=binding.adk_session_id,
        filename=filename,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
