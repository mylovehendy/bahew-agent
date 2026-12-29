"""Run Lifecycle, Decoupled AG-UI SSE Streaming, Reconnection, Cancel, and HITL Resume Routers."""

from __future__ import annotations

from contextlib import aclosing
from datetime import datetime
from typing import Any, Optional
import uuid

from ag_ui.core import RunAgentInput
from fastapi import APIRouter, Depends, Header, Query, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse, ServerSentEvent

from saas_agent.api_gateway.auth import PrincipalContext, get_current_principal
from saas_agent.api_gateway.routers.agui import project_client_identifiers
from saas_agent.domain.models import RunModel, RunStatus
from saas_agent.domain.repositories import ConversationRepository, RunRepository
from saas_agent.event_engine.event_store import EventEngine
from saas_agent.worker.executor import RunExecutionCoordinator

router = APIRouter(prefix="/v1", tags=["runs & ag-ui streaming"])


class CreateRunRequest(BaseModel):
    """Flexible Run input supporting either simple `message` or full AG-UI `agui_input`."""

    message: Optional[str] = None
    state: Optional[dict[str, Any]] = None
    agui_input: Optional[RunAgentInput] = None
    forwarded_props: Optional[dict[str, Any]] = None
    file_ids: list[uuid.UUID] = Field(default_factory=list, max_length=20)
    auto_resume_on_crash: bool = False


class ResumeRunRequest(BaseModel):
    confirmed: bool = True
    payload: dict[str, Any] = Field(default_factory=dict)
    interrupt_id: Optional[str] = None
    tool_call_id: Optional[str] = None
    status: Optional[str] = None


class RunResponse(BaseModel):
    id: uuid.UUID
    parent_run_id: Optional[uuid.UUID] = None
    resumed_by_run_id: Optional[uuid.UUID] = None
    app_id: uuid.UUID
    user_id: uuid.UUID
    conversation_id: uuid.UUID
    agent_id: uuid.UUID
    adk_session_id: str
    adk_invocation_id: Optional[str] = None
    idempotency_key: Optional[str] = None
    status: str
    worker_id: Optional[str]
    checkpoint_seq: int
    last_event_seq: int
    interrupt_payload: Optional[dict[str, Any]]
    auto_resume_on_crash: bool
    error_code: Optional[str]
    error_message: Optional[str]
    created_at: datetime
    started_at: Optional[datetime]
    finished_at: Optional[datetime]

    @classmethod
    def from_orm_model(cls, r: RunModel) -> RunResponse:
        return cls(
            id=r.id,
            parent_run_id=r.parent_run_id,
            resumed_by_run_id=r.resumed_by_run_id,
            app_id=r.app_id,
            user_id=r.user_id,
            conversation_id=r.conversation_id,
            agent_id=r.agent_id,
            adk_session_id=r.adk_session_id,
            adk_invocation_id=r.adk_invocation_id,
            idempotency_key=r.idempotency_key,
            status=r.status,
            worker_id=r.worker_id,
            checkpoint_seq=r.checkpoint_seq,
            last_event_seq=r.last_event_seq,
            interrupt_payload=r.interrupt_payload,
            auto_resume_on_crash=r.auto_resume_on_crash,
            error_code=r.error_code,
            error_message=r.error_message,
            created_at=r.created_at,
            started_at=r.started_at,
            finished_at=r.finished_at,
        )


async def _sse_generator_for_run(
    event_engine: EventEngine,
    *,
    app_id: uuid.UUID,
    user_id: uuid.UUID,
    run_id: uuid.UUID,
    after_seq: int = 0,
    client_thread_id: Optional[str] = None,
    client_run_id: Optional[str] = None,
    client_parent_run_id: Optional[str] = None,
):
    """Yield official AG-UI SSE events with monotonic `id: <seq>` without killing the Run on client disconnect."""
    async with aclosing(
        event_engine.subscribe_events(
            app_id=app_id,
            run_id=run_id,
            after_seq=after_seq,
            user_id=user_id,
        )
    ) as events:
        async for seq_evt in events:
            data_json = (
                project_client_identifiers(
                    seq_evt.payload_dict,
                    client_thread_id=client_thread_id,
                    client_run_id=client_run_id,
                    client_parent_run_id=client_parent_run_id,
                    raw_json=seq_evt.payload_json,
                )
                if (client_thread_id or client_run_id or client_parent_run_id)
                else seq_evt.payload_json
            )
            yield ServerSentEvent(
                id=str(seq_evt.seq),
                data=data_json,
                sep="\n",
            )


@router.post("/conversations/{conversation_id}/runs")
async def create_and_start_run(
    conversation_id: uuid.UUID,
    payload: CreateRunRequest,
    request: Request,
    stream: bool = Query(default=False),
    accept: Optional[str] = Header(default=None),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    principal: PrincipalContext = Depends(get_current_principal),
):
    """Create a decoupled Run in PostgreSQL and start execution in the background Worker.

    If `stream=true` or `Accept: text/event-stream`, immediately streams official
    AG-UI SSE events (`id: <seq>\\ndata: <ag_ui_json>\\n\\n`). Disconnecting from
    this SSE response does NOT cancel the background Run.
    """
    coordinator: RunExecutionCoordinator = request.app.state.coordinator
    event_engine: EventEngine = request.app.state.event_engine

    run_record = await coordinator.start_run(
        app_id=principal.app_id,
        user_id=principal.user_id,
        conversation_id=conversation_id,
        user_message=payload.message,
        state=payload.state,
        agui_input=payload.agui_input,
        forwarded_props=payload.forwarded_props,
        file_ids=payload.file_ids,
        auto_resume_on_crash=payload.auto_resume_on_crash,
        idempotency_key=idempotency_key,
    )

    wants_sse = stream or (
        accept is not None and "text/event-stream" in accept.lower()
    )
    if wants_sse:
        return EventSourceResponse(
            _sse_generator_for_run(
                event_engine,
                app_id=principal.app_id,
                user_id=principal.user_id,
                run_id=run_record.id,
                after_seq=0,
                client_thread_id=run_record.client_thread_id,
                client_run_id=run_record.client_run_id,
                client_parent_run_id=run_record.client_parent_run_id,
            ),
            sep="\n",
            headers={"X-Run-Id": str(run_record.id)},
        )

    resp_model = RunResponse.from_orm_model(run_record)
    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content=resp_model.model_dump(mode="json"),
        headers={"X-Run-Id": str(run_record.id)},
    )


@router.get("/conversations/{conversation_id}/runs", response_model=list[RunResponse])
async def list_conversation_runs(
    conversation_id: uuid.UUID,
    request: Request,
    status_filter: Optional[RunStatus] = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    principal: PrincipalContext = Depends(get_current_principal),
) -> list[RunResponse]:
    """List Runs belonging to a Conversation owned by the caller."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        await ConversationRepository(db_session).get_conversation(
            app_id=principal.app_id,
            conversation_id=conversation_id,
            user_id=principal.user_id,
        )
        rows = await RunRepository(db_session).list_runs(
            principal.app_id,
            user_id=principal.user_id,
            conversation_id=conversation_id,
            status=status_filter.value if status_filter is not None else None,
            limit=limit,
            offset=offset,
        )
        return [RunResponse.from_orm_model(r) for r in rows]


@router.get("/runs", response_model=list[RunResponse])
async def list_my_runs(
    request: Request,
    status_filter: Optional[RunStatus] = Query(default=None, alias="status"),
    conversation_id: Optional[uuid.UUID] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    principal: PrincipalContext = Depends(get_current_principal),
) -> list[RunResponse]:
    """List Runs for the authenticated user within the current App (supports `?status=paused` for pending approvals)."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        rows = await RunRepository(db_session).list_runs(
            principal.app_id,
            user_id=principal.user_id,
            conversation_id=conversation_id,
            status=status_filter.value if status_filter is not None else None,
            limit=limit,
            offset=offset,
        )
        return [RunResponse.from_orm_model(r) for r in rows]


@router.get("/runs/{run_id}", response_model=RunResponse)
async def get_run_status(
    run_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> RunResponse:
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        repo = RunRepository(db_session)
        run = await repo.get_run(
            app_id=principal.app_id,
            run_id=run_id,
            user_id=principal.user_id,
        )
        return RunResponse.from_orm_model(run)


@router.get("/runs/{run_id}/events")
async def stream_or_reconnect_run_events(
    run_id: uuid.UUID,
    request: Request,
    after_seq: Optional[int] = Query(default=None, ge=0),
    last_event_id: Optional[str] = Header(default=None, alias="Last-Event-ID"),
    principal: PrincipalContext = Depends(get_current_principal),
) -> EventSourceResponse:
    """Subscribe or reconnect to a Run's official AG-UI SSE event stream.

    Supports both `Last-Event-ID: <seq>` header and `?after_seq=<seq>` query parameter.
    Replays all missed events (`seq > after_seq`) from PostgreSQL / Redis Stream
    and seamlessly tails live events if the Run is still active.
    """
    event_engine: EventEngine = request.app.state.event_engine
    db_manager = request.app.state.db_manager

    # Pre-verify app/user ownership before opening SSE response so 404/403 is returned synchronously
    async with db_manager.session(app_id=principal.app_id) as db_session:
        repo = RunRepository(db_session)
        run_rec = await repo.get_run(
            app_id=principal.app_id,
            run_id=run_id,
            user_id=principal.user_id,
        )

    effective_after_seq = 0
    if after_seq is not None:
        effective_after_seq = after_seq
    elif last_event_id is not None and last_event_id.strip().isdigit():
        effective_after_seq = int(last_event_id.strip())

    return EventSourceResponse(
        _sse_generator_for_run(
            event_engine,
            app_id=principal.app_id,
            user_id=principal.user_id,
            run_id=run_id,
            after_seq=effective_after_seq,
            client_thread_id=run_rec.client_thread_id,
            client_run_id=run_rec.client_run_id,
            client_parent_run_id=run_rec.client_parent_run_id,
        ),
        sep="\n",
        headers={"X-Run-Id": str(run_id)},
    )


@router.get("/runs/{run_id}/events/history")
async def get_run_event_history(
    run_id: uuid.UUID,
    request: Request,
    after_seq: int = Query(default=0, ge=0),
    principal: PrincipalContext = Depends(get_current_principal),
) -> list[dict[str, Any]]:
    """Return persisted official AG-UI events from PostgreSQL `run_events` after `after_seq`."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        repo = RunRepository(db_session)
        _ = await repo.get_run(
            app_id=principal.app_id,
            run_id=run_id,
            user_id=principal.user_id,
        )
        rows = await repo.list_events_after_seq(
            app_id=principal.app_id,
            run_id=run_id,
            after_seq=after_seq,
        )
        return [
            {
                "seq": r.seq,
                "event_type": r.event_type,
                "payload": r.payload,
                "is_checkpoint": r.is_checkpoint,
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ]


@router.get("/runs/{run_id}/steps")
async def get_run_execution_steps(
    run_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> dict[str, Any]:
    """Return structured execution steps and tool-call trace summary for a Run."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        repo = RunRepository(db_session)
        run_rec = await repo.get_run(
            app_id=principal.app_id,
            run_id=run_id,
            user_id=principal.user_id,
        )
        rows = await repo.list_events_after_seq(
            app_id=principal.app_id,
            run_id=run_id,
            after_seq=0,
        )

    steps: list[dict[str, Any]] = []
    tool_calls: dict[str, dict[str, Any]] = {}
    open_steps: dict[str, dict[str, Any]] = {}
    event_counts: dict[str, int] = {}

    for row in rows:
        etype = row.event_type
        event_counts[etype] = event_counts.get(etype, 0) + 1
        payload = dict(row.payload or {})

        if etype in ("STEP_STARTED", "step_started"):
            step_name = str(payload.get("stepName") or payload.get("step_name") or f"step_{row.seq}")
            entry = {
                "kind": "step",
                "name": step_name,
                "status": "started",
                "start_seq": row.seq,
                "end_seq": None,
                "started_at": row.created_at.isoformat(),
                "finished_at": None,
            }
            open_steps[step_name] = entry
            steps.append(entry)
        elif etype in ("STEP_FINISHED", "step_finished"):
            step_name = str(payload.get("stepName") or payload.get("step_name") or "")
            entry = open_steps.pop(step_name, None)
            if entry is not None:
                entry["status"] = "finished"
                entry["end_seq"] = row.seq
                entry["finished_at"] = row.created_at.isoformat()
        elif etype in ("TOOL_CALL_START", "tool_call_start"):
            tc_id = str(payload.get("toolCallId") or payload.get("tool_call_id") or f"tc_{row.seq}")
            tc_entry = {
                "kind": "tool_call",
                "tool_call_id": tc_id,
                "tool_name": payload.get("toolCallName") or payload.get("tool_call_name"),
                "status": "started",
                "start_seq": row.seq,
                "end_seq": None,
                "started_at": row.created_at.isoformat(),
                "finished_at": None,
                "has_result": False,
            }
            tool_calls[tc_id] = tc_entry
            steps.append(tc_entry)
        elif etype in ("TOOL_CALL_END", "tool_call_end"):
            tc_id = str(payload.get("toolCallId") or payload.get("tool_call_id") or "")
            if tc_id in tool_calls:
                tool_calls[tc_id]["end_seq"] = row.seq
                tool_calls[tc_id]["finished_at"] = row.created_at.isoformat()
                if tool_calls[tc_id]["status"] == "started":
                    tool_calls[tc_id]["status"] = "completed"
        elif etype in ("TOOL_CALL_RESULT", "tool_call_result"):
            tc_id = str(payload.get("toolCallId") or payload.get("tool_call_id") or "")
            if tc_id in tool_calls:
                tool_calls[tc_id]["has_result"] = True
                tool_calls[tc_id]["status"] = "completed"
                tool_calls[tc_id]["end_seq"] = row.seq
                tool_calls[tc_id]["finished_at"] = row.created_at.isoformat()
        elif etype in ("RUN_ERROR", "run_error"):
            steps.append(
                {
                    "kind": "error",
                    "seq": row.seq,
                    "code": payload.get("code"),
                    "message": payload.get("message"),
                    "timestamp": row.created_at.isoformat(),
                }
            )

    return {
        "run_id": str(run_rec.id),
        "conversation_id": str(run_rec.conversation_id),
        "agent_id": str(run_rec.agent_id),
        "status": run_rec.status,
        "total_events": len(rows),
        "event_counts": event_counts,
        "steps": steps,
        "usage": {
            "prompt_tokens": run_rec.prompt_tokens,
            "completion_tokens": run_rec.completion_tokens,
            "total_tokens": (run_rec.prompt_tokens or 0) + (run_rec.completion_tokens or 0),
        },
        "started_at": run_rec.started_at.isoformat() if run_rec.started_at else None,
        "finished_at": run_rec.finished_at.isoformat() if run_rec.finished_at else None,
        "error_code": run_rec.error_code,
        "error_message": run_rec.error_message,
    }


@router.post("/runs/{run_id}/cancel", response_model=RunResponse)
async def cancel_run(
    run_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> RunResponse:
    """Explicitly cancel an active, queued, or paused Run."""
    coordinator: RunExecutionCoordinator = request.app.state.coordinator
    updated_run = await coordinator.request_cancel(
        app_id=principal.app_id,
        user_id=principal.user_id,
        run_id=run_id,
    )
    return RunResponse.from_orm_model(updated_run)


@router.post("/runs/{run_id}/resume", response_model=RunResponse)
async def resume_paused_run(
    run_id: uuid.UUID,
    payload: ResumeRunRequest,
    request: Request,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    principal: PrincipalContext = Depends(get_current_principal),
) -> RunResponse:
    """Create a new resumption Run linked via `parent_run_id` and AG-UI 1.0 `RunAgentInput.resume`."""
    coordinator: RunExecutionCoordinator = request.app.state.coordinator
    resumed_run = await coordinator.resume_paused_run(
        app_id=principal.app_id,
        user_id=principal.user_id,
        run_id=run_id,
        confirmed=payload.confirmed,
        payload=payload.payload,
        interrupt_id=payload.interrupt_id,
        tool_call_id=payload.tool_call_id,
        resume_status=payload.status,
        idempotency_key=idempotency_key,
    )
    return RunResponse.from_orm_model(resumed_run)
