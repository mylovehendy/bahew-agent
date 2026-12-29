"""Standard AG-UI Official Protocol Compatible Endpoints.

Provides direct `RunAgentInput` ingestion and standard AG-UI SSE framing
compatible with official `@ag-ui/client` `HttpAgent` and CopilotKit `HttpAgent`
without requiring custom `agui_input` wrappers or client-side adaptation.

Reuses `RunExecutionCoordinator` directly without modifying background execution.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import aclosing
import json
import logging
from typing import Any, Optional
import uuid

from ag_ui.core import EventType, RunAgentInput, RunErrorEvent
from ag_ui.core.capabilities import (
    AgentCapabilities,
    HumanInTheLoopCapabilities,
    IdentityCapabilities,
    MultiAgentCapabilities,
    MultimodalCapabilities,
    MultimodalInputCapabilities,
    ReasoningCapabilities,
    StateCapabilities,
    SubagentInfo,
    ToolsCapabilities,
    TransportCapabilities,
)
from ag_ui.encoder import EventEncoder
from anyio import CancelScope
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sse_starlette.sse import EventSourceResponse, ServerSentEvent

from saas_agent.api_gateway.auth import PrincipalContext, get_current_principal
from saas_agent.domain.repositories import AgentRepository, ConversationRepository
from saas_agent.event_engine.event_store import EventEngine
from saas_agent.worker.executor import RunExecutionCoordinator

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["ag-ui protocol"])


class _ClosingEventSourceResponse(EventSourceResponse):
    """Ensure generator cleanup runs deterministically on stream end or client abort."""

    async def stream_response(self, send):  # type: ignore[override]
        try:
            await super().stream_response(send)
        finally:
            with CancelScope(shield=True):
                await self.body_iterator.aclose()

    async def _stream_response(self, send):  # type: ignore[override]
        try:
            await super()._stream_response(send)
        finally:
            with CancelScope(shield=True):
                await self.body_iterator.aclose()


def project_client_identifiers(
    payload_dict: dict[str, Any],
    *,
    client_thread_id: Optional[str] = None,
    client_run_id: Optional[str] = None,
    client_parent_run_id: Optional[str] = None,
    raw_json: Optional[str] = None,
) -> str:
    """Restore caller-supplied `threadId`/`runId`/`parentRunId` on outgoing events.

    `RunExecutionCoordinator` internally normalizes `thread_id` to `conversation_id`
    and assigns a server `run_id` UUID for durable persistence. Standard AG-UI
    clients (such as `@ag-ui/client` and CopilotKit `HttpAgent`) correlate
    `RUN_STARTED` / `RUN_FINISHED` / `RUN_ERROR` against the identifiers
    they sent in `RunAgentInput`.
    """
    updated = False
    if client_thread_id and "threadId" in payload_dict and payload_dict["threadId"] != client_thread_id:
        payload_dict = {**payload_dict, "threadId": client_thread_id}
        updated = True
    if client_run_id and "runId" in payload_dict and payload_dict["runId"] != client_run_id:
        payload_dict = {**payload_dict, "runId": client_run_id}
        updated = True
    if (
        client_parent_run_id
        and "parentRunId" in payload_dict
        and payload_dict["parentRunId"] != client_parent_run_id
    ):
        payload_dict = {**payload_dict, "parentRunId": client_parent_run_id}
        updated = True
    if not updated and raw_json is not None:
        return raw_json
    return json.dumps(payload_dict, ensure_ascii=False)


def _validate_agui_run_input(input_data: RunAgentInput) -> Optional[JSONResponse]:
    """Validate pre-run AG-UI 1.0 constraints (`state` object/null and `protocolVersion`)."""
    if input_data.state is not None and not isinstance(input_data.state, dict):
        return JSONResponse(
            status_code=422,
            content={"detail": "state must be a JSON object or null."},
        )
    proto = getattr(input_data, "protocol_version", None)
    if proto is not None:
        proto_str = str(proto).strip()
        if proto_str:
            parts = proto_str.split(".")
            try:
                major = int(parts[0])
                minor = int(parts[1]) if len(parts) > 1 else 0
                if major != 1:
                    return JSONResponse(
                        status_code=400,
                        content={
                            "detail": (
                                f"Unsupported protocolVersion '{proto_str}'. "
                                "This server supports AG-UI major version 1."
                            )
                        },
                    )
                if minor > 0:
                    logger.warning(
                        "Client requested newer AG-UI minor protocolVersion '%s'; "
                        "serving with server version 1.0",
                        proto_str,
                    )
            except ValueError:
                logger.warning(
                    "Unrecognized protocolVersion '%s'; proceeding with server version 1.0",
                    proto_str,
                )
    return None


async def _agui_sse_stream(
    event_engine: EventEngine,
    *,
    app_id: uuid.UUID,
    user_id: uuid.UUID,
    run_id: uuid.UUID,
    client_thread_id: str,
    client_run_id: str,
    client_parent_run_id: Optional[str] = None,
) -> AsyncIterator[ServerSentEvent]:
    """Stream official AG-UI SSE events from `EventEngine` with `\n\n` framing."""
    try:
        async with aclosing(
            event_engine.subscribe_events(
                app_id=app_id,
                run_id=run_id,
                after_seq=0,
                user_id=user_id,
            )
        ) as events:
            async for seq_evt in events:
                raw_json = project_client_identifiers(
                    seq_evt.payload_dict,
                    client_thread_id=client_thread_id,
                    client_run_id=client_run_id,
                    client_parent_run_id=client_parent_run_id,
                    raw_json=seq_evt.payload_json,
                )
                yield ServerSentEvent(
                    id=str(seq_evt.seq),
                    data=raw_json,
                    sep="\n",
                )
    except Exception as exc:
        logger.error("AG-UI compatible stream error for run %s: %s", run_id, exc, exc_info=True)
        err_evt = RunErrorEvent(
            type=EventType.RUN_ERROR,
            message=f"Stream execution failed: {exc}",
            code="AGUI_STREAM_ERROR",
        )
        yield ServerSentEvent(
            data=err_evt.model_dump_json(by_alias=True, exclude_none=True),
            sep="\n",
        )


async def _start_and_stream_agui_run(
    *,
    request: Request,
    principal: PrincipalContext,
    conversation_id: uuid.UUID,
    input_data: RunAgentInput,
) -> _ClosingEventSourceResponse | JSONResponse:
    """Start execution via `RunExecutionCoordinator` and return an AG-UI SSE response."""
    validation_error = _validate_agui_run_input(input_data)
    if validation_error is not None:
        return validation_error

    coordinator: RunExecutionCoordinator = request.app.state.coordinator
    event_engine: EventEngine = request.app.state.event_engine

    run_record = await coordinator.start_run(
        app_id=principal.app_id,
        user_id=principal.user_id,
        conversation_id=conversation_id,
        agui_input=input_data,
        idempotency_key=request.headers.get("Idempotency-Key"),
    )

    accept_header = request.headers.get("accept", "")
    encoder = EventEncoder(accept=accept_header)
    content_type = encoder.get_content_type()

    return _ClosingEventSourceResponse(
        _agui_sse_stream(
            event_engine,
            app_id=principal.app_id,
            user_id=principal.user_id,
            run_id=run_record.id,
            client_thread_id=input_data.thread_id,
            client_run_id=input_data.run_id,
            client_parent_run_id=run_record.client_parent_run_id or input_data.parent_run_id,
        ),
        media_type=content_type,
        sep="\n",
        headers={
            "X-Run-Id": str(run_record.id),
            "X-Conversation-Id": str(conversation_id),
        },
    )


@router.post("/agents/{agent_id}/agui", response_model=None)
async def run_agent_agui(
    agent_id: uuid.UUID,
    input_data: RunAgentInput,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> _ClosingEventSourceResponse | JSONResponse:
    """Official AG-UI protocol endpoint for an Agent (CopilotKit / `@ag-ui/client` compatible).

    Directly accepts a standard `RunAgentInput` payload, resolves or creates the
    app- and user-isolated conversation for `input_data.thread_id`, executes
    through `RunExecutionCoordinator`, and streams official AG-UI SSE events.
    """
    validation_error = _validate_agui_run_input(input_data)
    if validation_error is not None:
        return validation_error

    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        conv_repo = ConversationRepository(db_session)
        conv = await conv_repo.get_or_create_agui_conversation(
            app_id=principal.app_id,
            user_id=principal.user_id,
            agent_id=agent_id,
            thread_id=input_data.thread_id,
        )

    return await _start_and_stream_agui_run(
        request=request,
        principal=principal,
        conversation_id=conv.id,
        input_data=input_data,
    )


@router.get("/agents/{agent_id}/agui/capabilities")
async def get_agent_agui_capabilities(
    agent_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> JSONResponse:
    """Return official `ag_ui.core.capabilities.AgentCapabilities` JSON for an Agent."""
    db_manager = request.app.state.db_manager
    agent = await AgentRepository.resolve_effective_agent(
        db_manager, app_id=principal.app_id, agent_id=agent_id
    )

    cfg = agent.config or {}
    raw_caps = cfg.get("capabilities") if isinstance(cfg.get("capabilities"), dict) else {}
    custom_caps = dict(raw_caps)
    custom_caps.setdefault(
        "extensions",
        {
            "decoupledRuns": "/v1/conversations/{conversationId}/runs",
            "sseReconnect": "/v1/runs/{runId}/events",
            "websocketControlChannel": "/v1/ws/conversations/{conversationId}",
        },
    )

    sub_infos: list[SubagentInfo] = []
    for sub in cfg.get("sub_agents") or []:
        if isinstance(sub, dict) and sub.get("name"):
            sub_infos.append(
                SubagentInfo(
                    name=str(sub["name"]),
                    description=str(sub.get("description") or "") or None,
                )
            )
    enabled_tool_set = {str(t) for t in (agent.enabled_tools or ())}
    is_multi = bool(
        sub_infos
        or cfg.get("a2a_agents")
        or (enabled_tool_set & {"spawn_subagent", "call_registered_agent"})
        or agent.template_type
        in (
            "sequential_workflow",
            "parallel_workflow",
            "loop_workflow",
            "graph_workflow",
        )
    )
    multi_caps = (
        MultiAgentCapabilities(
            supported=True,
            delegation=True,
            subagents=sub_infos or None,
        )
        if is_multi
        else None
    )

    reasoning_caps = None
    if isinstance(raw_caps.get("reasoning"), dict):
        reasoning_caps = ReasoningCapabilities.model_validate(raw_caps["reasoning"])

    capabilities = AgentCapabilities(
        identity=IdentityCapabilities(
            name=agent.name,
            type=agent.template_type,
            description=agent.description,
        ),
        transport=TransportCapabilities(
            streaming=True,
            websocket=False,
            resumable=False,
        ),
        tools=ToolsCapabilities(
            supported=True,
            parallel_calls=True,
            client_provided=bool(cfg.get("enable_agui_frontend_tools", True)),
        ),
        state=StateCapabilities(
            snapshots=True,
            deltas=True,
            persistent_state=True,
        ),
        multi_agent=multi_caps,
        reasoning=reasoning_caps,
        multimodal=MultimodalCapabilities(
            input=MultimodalInputCapabilities(
                image=True,
                audio=True,
                video=True,
                pdf=True,
                file=True,
            )
        ),
        human_in_the_loop=HumanInTheLoopCapabilities(
            supported=True,
            approvals=True,
            interrupts=True,
        ),
        custom=custom_caps,
    )
    from saas_agent.agent_runtime.a2ui_service import (
        A2UI_MIME_TYPE,
        build_a2ui_schema_manager_from_cfg,
        get_builtin_catalog,
    )

    a2ui_cfg = cfg.get("a2ui") if isinstance(cfg.get("a2ui"), dict) else None
    schema_mgr = build_a2ui_schema_manager_from_cfg(a2ui_cfg)
    if schema_mgr is not None:
        selected_cat = schema_mgr.get_selected_catalog()
        custom_caps["a2ui"] = {
            "enabled": True,
            "mode": str((a2ui_cfg or {}).get("mode") or "tool"),
            "protocolVersion": schema_mgr.protocol_version.value,
            "inferenceFormat": schema_mgr.inference_format,
            "supportedCatalogIds": schema_mgr.supported_catalog_ids,
            "supportedComponents": sorted(selected_cat.components.keys()),
            "mimeType": A2UI_MIME_TYPE,
        }
    else:
        from saas_agent.config import get_settings

        default_cat = get_builtin_catalog(
            "universal", get_settings().a2ui_default_protocol_version
        )
        custom_caps["a2ui"] = {
            "enabled": False,
            "availableCatalogIds": [default_cat.catalog_id],
            "availableComponents": sorted(default_cat.components.keys()),
            "mimeType": A2UI_MIME_TYPE,
        }
    capabilities = capabilities.model_copy(update={"custom": custom_caps})
    return JSONResponse(content=capabilities.model_dump(by_alias=True, exclude_none=True))


@router.get("/a2ui/catalogs")
async def list_a2ui_catalogs(
    principal: PrincipalContext = Depends(get_current_principal),
) -> JSONResponse:
    """Return all built-in A2UI catalog JSON schemas for Web / Android / iOS renderers."""
    del principal
    from saas_agent.agent_runtime.a2ui_service import list_builtin_catalog_documents

    catalogs = list_builtin_catalog_documents()
    return JSONResponse(
        content={
            "catalogs": catalogs,
            "count": len(catalogs),
        }
    )


@router.get("/a2ui/catalogs/{catalog_kind}")
async def get_a2ui_catalog(
    catalog_kind: str,
    version: str = "1.0",
    principal: PrincipalContext = Depends(get_current_principal),
) -> JSONResponse:
    """Return a specific built-in A2UI catalog schema (`universal` or `basic`) for `v0.9` or `1.0`."""
    del principal
    from saas_agent.agent_runtime.a2ui_service import (
        get_builtin_catalog,
        normalize_a2ui_protocol_version,
    )

    pv = normalize_a2ui_protocol_version(version)
    cat = get_builtin_catalog(catalog_kind, pv.value)
    doc = cat.to_json()
    doc["protocolVersion"] = pv.value
    return JSONResponse(content=doc)


@router.post("/conversations/{conversation_id}/agui", response_model=None)
async def run_conversation_agui(
    conversation_id: uuid.UUID,
    input_data: RunAgentInput,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> _ClosingEventSourceResponse | JSONResponse:
    """Official AG-UI protocol endpoint scoped directly to an existing Conversation."""
    return await _start_and_stream_agui_run(
        request=request,
        principal=principal,
        conversation_id=conversation_id,
        input_data=input_data,
    )
