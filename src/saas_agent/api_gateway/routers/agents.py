"""Agent management, A2A Card/Server, Capabilities, Evaluation & Optimization endpoints."""

from __future__ import annotations

from datetime import datetime
import json
from typing import Any, Literal, Optional
import uuid

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator, model_validator
from sse_starlette.sse import EventSourceResponse, ServerSentEvent

from saas_agent.agent_runtime.agent_spec import (
    _walk_spec_dicts,
    validate_agent_config_payload,
)
from saas_agent.agent_runtime.catalog import (
    REMOVED_ADK1_TEMPLATES,
    SUPPORTED_ADK2_TEMPLATES,
    build_agent_capability_catalog,
)
from saas_agent.agent_runtime.a2a_server import (
    build_agent_card,
    execute_a2a_message_send,
    execute_a2a_task_query,
    stream_a2a_message,
)
from saas_agent.agent_runtime.model_router import resolve_app_default_model
from saas_agent.agent_runtime.presets import list_agent_presets, resolve_agent_preset
from saas_agent.agent_runtime.provider_tools import (
    SUPPORTED_OPENAI_RESPONSES_CAPABILITIES,
    is_openai_responses_provider,
)
from saas_agent.agent_runtime.eval_optimizer import (
    evaluate_agent_with_local_eval_service,
    optimize_agent_with_adk,
)
from saas_agent.api_gateway.auth import (
    PrincipalContext,
    require_scopes,
)
from saas_agent.domain.exceptions import DomainError, ResourceNotFoundError
from saas_agent.domain.models import AgentModel, AgentVersionModel, KnowledgeBaseModel
from saas_agent.domain.repositories import AgentRepository, AuditLogRepository

router = APIRouter(prefix="/v1/agents", tags=["agents"])


_REMOVED_ADK1_TEMPLATES = REMOVED_ADK1_TEMPLATES
_SUPPORTED_ADK2_TEMPLATES = SUPPORTED_ADK2_TEMPLATES


class CreateAgentRequest(BaseModel):
    slug: str = Field(..., min_length=2, max_length=128)
    name: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = None
    template_type: str = Field(default="llm_assistant")
    system_instruction: str = Field(default="You are a helpful AI assistant.")
    model_provider: Optional[str] = None
    model_name: Optional[str] = None
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    enabled_tools: list[str] = Field(
        default_factory=lambda: ["get_current_time", "calculate_math"]
    )
    mcp_servers: list[dict[str, Any]] = Field(default_factory=list)
    skills: list[dict[str, Any]] = Field(default_factory=list)
    plugins: list[Any] = Field(default_factory=list)
    memory_enabled: Optional[bool] = None
    publish_status: str = Field(default="published", pattern="^(draft|published)$")
    config: dict[str, Any] = Field(default_factory=dict)
    preset: Optional[str] = Field(default=None, max_length=64)
    preset_params: dict[str, Any] = Field(default_factory=dict)

    @field_validator("template_type")
    @classmethod
    def _validate_adk2_template_type(cls, value: str) -> str:
        normalized = (value or "llm_assistant").strip().lower()
        if normalized in _REMOVED_ADK1_TEMPLATES:
            raise ValueError(
                f"ADK 1.x template_type '{normalized}' has been removed; "
                f"use ADK 2.0 '{_REMOVED_ADK1_TEMPLATES[normalized]}' instead."
            )
        if normalized not in _SUPPORTED_ADK2_TEMPLATES:
            raise ValueError(
                f"Unsupported template_type '{normalized}'. Supported ADK 2.0 templates: "
                + ", ".join(sorted(_SUPPORTED_ADK2_TEMPLATES))
            )
        return normalized

    @model_validator(mode="after")
    def _validate_nested_agent_specs(self) -> "CreateAgentRequest":
        if self.preset is not None and self.preset.strip():
            try:
                bp = resolve_agent_preset(self.preset, self.preset_params)
            except DomainError as exc:
                raise ValueError(exc.message) from exc
            if "template_type" not in self.model_fields_set:
                self.template_type = self._validate_adk2_template_type(bp.template_type)
            if "description" not in self.model_fields_set:
                self.description = bp.description
            if "system_instruction" not in self.model_fields_set:
                self.system_instruction = bp.system_instruction
            if "enabled_tools" not in self.model_fields_set:
                self.enabled_tools = list(bp.enabled_tools)
            if "plugins" not in self.model_fields_set:
                self.plugins = list(bp.plugins)
            self.config = {**bp.config, **(self.config or {})}
        try:
            validate_agent_config_payload(
                config=self.config,
                enabled_tools=self.enabled_tools,
                mcp_servers=self.mcp_servers,
                skills=self.skills,
                plugins=self.plugins,
                slug=self.slug,
                template_type=self.template_type,
                model_provider=self.model_provider,
                model_name=self.model_name,
            )
        except DomainError as exc:
            raise ValueError(exc.message) from exc
        return self


class UpdateAgentRequest(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    system_instruction: Optional[str] = None
    model_provider: Optional[str] = None
    model_name: Optional[str] = None
    temperature: Optional[float] = None
    enabled_tools: Optional[list[str]] = None
    mcp_servers: Optional[list[dict[str, Any]]] = None
    skills: Optional[list[dict[str, Any]]] = None
    plugins: Optional[list[Any]] = None
    memory_enabled: Optional[bool] = None
    config: Optional[dict[str, Any]] = None

    @model_validator(mode="after")
    def _validate_nested_agent_specs(self) -> "UpdateAgentRequest":
        if (
            self.config is not None
            or self.enabled_tools is not None
            or self.mcp_servers is not None
            or self.skills is not None
            or self.plugins is not None
        ):
            try:
                validate_agent_config_payload(
                    config=self.config or {},
                    enabled_tools=self.enabled_tools,
                    mcp_servers=self.mcp_servers or [],
                    skills=self.skills or [],
                    plugins=self.plugins,
                    model_provider=self.model_provider,
                    model_name=self.model_name,
                )
            except DomainError as exc:
                raise ValueError(exc.message) from exc
        return self


class AgentResponse(BaseModel):
    id: uuid.UUID
    app_id: uuid.UUID
    slug: str
    name: str
    description: Optional[str]
    template_type: str
    system_instruction: str
    model_provider: str
    model_name: str
    temperature: float
    enabled_tools: list[str]
    mcp_servers: list[dict[str, Any]]
    skills: list[dict[str, Any]]
    plugins: list[Any]
    memory_enabled: bool
    config: dict[str, Any] = Field(default_factory=dict)
    version: int
    publish_status: str = "published"
    published_version: Optional[int] = None
    is_active: bool
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_orm_model(cls, m: AgentModel) -> AgentResponse:
        return cls(
            id=m.id,
            app_id=m.app_id,
            slug=m.slug,
            name=m.name,
            description=m.description,
            template_type=m.template_type,
            system_instruction=m.system_instruction,
            model_provider=m.model_provider,
            model_name=m.model_name,
            temperature=m.temperature,
            enabled_tools=m.enabled_tools,
            mcp_servers=m.mcp_servers,
            skills=m.skills,
            plugins=m.plugins,
            memory_enabled=m.memory_enabled,
            config=dict(m.config or {}),
            version=m.version,
            publish_status=m.publish_status,
            published_version=m.published_version,
            is_active=m.is_active,
            created_at=m.created_at,
            updated_at=m.updated_at,
        )


class AgentVersionResponse(BaseModel):
    id: uuid.UUID
    app_id: uuid.UUID
    agent_id: uuid.UUID
    version: int
    snapshot: dict[str, Any]
    published_by_user_id: Optional[uuid.UUID] = None
    created_at: datetime

    @classmethod
    def from_orm_model(cls, v: AgentVersionModel) -> AgentVersionResponse:
        return cls(
            id=v.id,
            app_id=v.app_id,
            agent_id=v.agent_id,
            version=v.version,
            snapshot=dict(v.snapshot or {}),
            published_by_user_id=v.published_by_user_id,
            created_at=v.created_at,
        )


async def _validate_tree_knowledge_base_ids(
    db_session: Any,
    *,
    app_id: uuid.UUID,
    config: Optional[dict[str, Any]],
) -> None:
    if not isinstance(config, dict) or not config:
        return
    from sqlalchemy import select

    kb_uuids: list[uuid.UUID] = []
    for node_cfg in _walk_spec_dicts(config):
        raw_kbs = node_cfg.get("knowledge_base_ids")
        if raw_kbs is None:
            continue
        if not isinstance(raw_kbs, list):
            raise DomainError("Agent config 'knowledge_base_ids' must be a list")
        for raw_id in raw_kbs:
            token = str(raw_id).strip()
            if token == "*":
                continue
            try:
                parsed = uuid.UUID(token)
            except (TypeError, ValueError) as exc:
                raise DomainError(f"Invalid knowledge_base_id UUID: '{raw_id}'") from exc
            if parsed not in kb_uuids:
                kb_uuids.append(parsed)
    if not kb_uuids:
        return
    found = set(
        (
            await db_session.scalars(
                select(KnowledgeBaseModel.id).where(
                    KnowledgeBaseModel.app_id == app_id,
                    KnowledgeBaseModel.id.in_(kb_uuids),
                    KnowledgeBaseModel.is_active.is_(True),
                )
            )
        ).all()
    )
    for kb_id in kb_uuids:
        if kb_id not in found:
            raise ResourceNotFoundError("KnowledgeBase", str(kb_id))


@router.post("", response_model=AgentResponse, status_code=status.HTTP_201_CREATED)
async def create_agent(
    payload: CreateAgentRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:write")),
) -> AgentResponse:
    db_manager = request.app.state.db_manager
    settings = request.app.state.settings
    effective_memory_enabled = (
        (False if payload.template_type == "managed_agent" else True)
        if payload.memory_enabled is None
        else payload.memory_enabled
    )
    async with db_manager.session(app_id=principal.app_id) as db_session:
        model_provider, model_name = await resolve_app_default_model(
            db_session,
            app_id=principal.app_id,
            settings=settings,
            requested_provider=payload.model_provider,
            requested_model=payload.model_name,
        )
        await _validate_tree_knowledge_base_ids(
            db_session,
            app_id=principal.app_id,
            config=payload.config,
        )
        repo = AgentRepository(db_session)
        agent = await repo.create_agent(
            app_id=principal.app_id,
            slug=payload.slug,
            name=payload.name,
            description=payload.description,
            template_type=payload.template_type,
            system_instruction=payload.system_instruction,
            model_provider=model_provider,
            model_name=model_name,
            temperature=payload.temperature,
            enabled_tools=payload.enabled_tools,
            mcp_servers=payload.mcp_servers,
            skills=payload.skills,
            plugins=payload.plugins,
            memory_enabled=effective_memory_enabled,
            publish_status=payload.publish_status,
            config=payload.config,
        )
        audit_details: dict[str, Any] = {
            "slug": agent.slug,
            "template_type": agent.template_type,
        }
        if payload.preset:
            audit_details["preset"] = payload.preset.strip().lower()
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="agent.create",
            resource_type="agent",
            resource_id=str(agent.id),
            details=audit_details,
            ip_address=request.client.host if request.client else None,
        )
        return AgentResponse.from_orm_model(agent)


class AgentPresetSummaryResponse(BaseModel):
    id: str
    name: str
    category: str
    description: str
    template_type: str
    parameters_schema: dict[str, Any]


@router.get("/presets", response_model=list[AgentPresetSummaryResponse])
async def list_presets(
    principal: PrincipalContext = Depends(require_scopes("agents:read")),
) -> list[AgentPresetSummaryResponse]:
    del principal
    return [AgentPresetSummaryResponse(**entry) for entry in list_agent_presets()]


@router.get("/catalog")
async def get_agent_catalog(
    principal: PrincipalContext = Depends(require_scopes("agents:read")),
) -> dict[str, Any]:
    """Return the live Agent capability catalog (templates, tools, plugins, callbacks, orchestration, schema)."""
    del principal
    return build_agent_capability_catalog()


@router.get("", response_model=list[AgentResponse])
async def list_agents(
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:read")),
) -> list[AgentResponse]:
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        repo = AgentRepository(db_session)
        agents = await repo.list_agents(principal.app_id)
        return [AgentResponse.from_orm_model(a) for a in agents]


@router.get("/{agent_id}", response_model=AgentResponse)
async def get_agent(
    agent_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:read")),
) -> AgentResponse:
    db_manager = request.app.state.db_manager
    agent = await AgentRepository.resolve_effective_agent(
        db_manager, app_id=principal.app_id, agent_id=agent_id
    )
    return AgentResponse.from_orm_model(agent)


@router.patch("/{agent_id}", response_model=AgentResponse)
async def update_agent(
    agent_id: uuid.UUID,
    payload: UpdateAgentRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:write")),
) -> AgentResponse:
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        await _validate_tree_knowledge_base_ids(
            db_session,
            app_id=principal.app_id,
            config=payload.config,
        )
        repo = AgentRepository(db_session)
        updates = payload.model_dump(exclude_unset=True)
        agent = await repo.update_agent(principal.app_id, agent_id, **updates)
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="agent.update",
            resource_type="agent",
            resource_id=str(agent.id),
            details={"updated_fields": sorted(updates.keys()), "version": agent.version},
            ip_address=request.client.host if request.client else None,
        )
    runner_adapter = getattr(request.app.state, "runner_adapter", None)
    redis_manager = getattr(request.app.state, "redis_manager", None)
    if runner_adapter is not None:
        await runner_adapter.invalidate_and_broadcast(
            principal.app_id, agent_id, redis_manager
        )
    return AgentResponse.from_orm_model(agent)


@router.delete("/{agent_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_agent(
    agent_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:write")),
) -> Response:
    """Soft-archive an Agent owned by the caller's App."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        await AgentRepository(db_session).delete_agent(principal.app_id, agent_id)
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="agent.delete",
            resource_type="agent",
            resource_id=str(agent_id),
            details={},
            ip_address=request.client.host if request.client else None,
        )
    runner_adapter = getattr(request.app.state, "runner_adapter", None)
    redis_manager = getattr(request.app.state, "redis_manager", None)
    if runner_adapter is not None:
        await runner_adapter.invalidate_and_broadcast(
            principal.app_id, agent_id, redis_manager
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{agent_id}/publish", response_model=AgentVersionResponse)
async def publish_agent(
    agent_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:write")),
) -> AgentVersionResponse:
    """Publish an immutable snapshot of the Agent's current version."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        ver = await AgentRepository(db_session).publish_agent(
            principal.app_id,
            agent_id,
            actor_user_id=principal.user_id,
        )
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="agent.publish",
            resource_type="agent",
            resource_id=str(agent_id),
            details={"version": ver.version},
            ip_address=request.client.host if request.client else None,
        )
        resp_model = AgentVersionResponse.from_orm_model(ver)
    runner_adapter = getattr(request.app.state, "runner_adapter", None)
    redis_manager = getattr(request.app.state, "redis_manager", None)
    if runner_adapter is not None:
        await runner_adapter.invalidate_and_broadcast(
            principal.app_id, agent_id, redis_manager
        )
    return resp_model


@router.get("/{agent_id}/versions", response_model=list[AgentVersionResponse])
async def list_agent_versions(
    agent_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:read")),
) -> list[AgentVersionResponse]:
    """List immutable published version snapshots for an Agent."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        versions = await AgentRepository(db_session).list_agent_versions(
            principal.app_id, agent_id
        )
        return [AgentVersionResponse.from_orm_model(v) for v in versions]


@router.get("/{agent_id}/capabilities")
async def get_agent_capabilities(
    agent_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:read")),
) -> dict[str, Any]:
    """Return AG-UI and ADK native runtime capabilities for an App Agent."""
    db_manager = request.app.state.db_manager
    agent = await AgentRepository.resolve_effective_agent(
        db_manager, app_id=principal.app_id, agent_id=agent_id
    )

    cfg = agent.config or {}
    custom_caps = cfg.get("capabilities") if isinstance(cfg.get("capabilities"), dict) else {}
    return {
        "agent_id": str(agent.id),
        "slug": agent.slug,
        "name": agent.name,
        "template_type": agent.template_type,
        "adk_version": "2.0",
        "model_provider": agent.model_provider,
        "model_name": agent.model_name,
        "fallback_models": cfg.get("fallback_models") or [],
        "resumable": True,
        "streaming": True,
        "live_bidi_streaming": True,
        "a2a_server": True,
        "mcp_server_export": True,
        "graph_workflow": True,
        "memory_enabled": agent.memory_enabled,
        "artifacts_enabled": bool(
            cfg.get("artifacts_enabled")
            or "load_artifacts" in (agent.enabled_tools or [])
            or "load_artifacts_tool" in (agent.enabled_tools or [])
        ),
        "agui_frontend_tools_enabled": bool(cfg.get("enable_agui_frontend_tools", True)),
        "enabled_tools": list(agent.enabled_tools or []),
        "provider_tools": list(cfg.get("provider_tools") or []),
        "provider_native_capabilities": (
            sorted(SUPPORTED_OPENAI_RESPONSES_CAPABILITIES)
            if is_openai_responses_provider(agent.model_provider)
            else []
        ),
        "annotations_grounding": is_openai_responses_provider(agent.model_provider),
        "openapi_tools_count": len(cfg.get("openapi_tools") or []),
        "environments_count": len(cfg.get("environments") or []),
        "skills_count": len(agent.skills or []),
        "mcp_servers_count": len(agent.mcp_servers or []),
        "plugins": list(agent.plugins or []),
        "planner": cfg.get("planner"),
        "has_output_schema": cfg.get("output_schema") is not None,
        "predict_state": cfg.get("predict_state") or [],
        "custom_capabilities": custom_caps,
    }


@router.get("/{agent_id}/agent-card")
@router.get("/{agent_id}/.well-known/agent-card.json")
async def get_agent_a2a_card(
    agent_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:read")),
) -> dict[str, Any]:
    """Build an A2A-compliant Agent Card from the ADK Agent tree."""
    db_manager = request.app.state.db_manager
    runner_adapter = request.app.state.runner_adapter
    coordinator = getattr(request.app.state, "coordinator", None)

    agent = await AgentRepository.resolve_effective_agent(
        db_manager, app_id=principal.app_id, agent_id=agent_id
    )
    api_key: Optional[str] = None
    api_base: Optional[str] = None
    tree_creds: dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]] = {}
    if coordinator is not None:
        async with db_manager.session(app_id=principal.app_id) as db_session:
            agent, api_key, api_base, tree_creds = (
                await coordinator.prepare_agent_runtime_context(
                    db_session, app_id=principal.app_id, agent_model=agent
                )
            )

    rpc_url = str(request.base_url).rstrip("/") + f"/v1/agents/{agent.id}/a2a"
    return await build_agent_card(
        agent=agent,
        runner_adapter=runner_adapter,
        rpc_url=rpc_url,
        api_key=api_key,
        api_base=api_base,
        provider_credentials=tree_creds or None,
    )


@router.get("/{agent_id}/mcp-server")
async def inspect_agent_mcp_server(
    agent_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:read")),
) -> dict[str, Any]:
    """Expose App Agent metadata & exported FastMCP tool schema via ADK `to_mcp_server`."""
    db_manager = request.app.state.db_manager
    runner_adapter = request.app.state.runner_adapter
    coordinator = getattr(request.app.state, "coordinator", None)

    agent = await AgentRepository.resolve_effective_agent(
        db_manager, app_id=principal.app_id, agent_id=agent_id
    )
    api_key: Optional[str] = None
    api_base: Optional[str] = None
    tree_creds: dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]] = {}
    if coordinator is not None:
        async with db_manager.session(app_id=principal.app_id) as db_session:
            agent, api_key, api_base, tree_creds = (
                await coordinator.prepare_agent_runtime_context(
                    db_session,
                    app_id=principal.app_id,
                    agent_model=agent,
                )
            )

    server, runner, adk_app = runner_adapter.build_mcp_server(
        agent_model=agent,
        app_id=principal.app_id,
        user_id=principal.user_id,
        api_key=api_key,
        api_base=api_base,
        provider_credentials=tree_creds or None,
    )
    try:
        with runner_adapter.acquire_blueprint_lease(adk_app.root_agent):
            mcp_tools = await server.list_tools()
            return {
                "agent_id": str(agent.id),
                "server_name": server.name,
                "instructions": getattr(server, "instructions", None),
                "transports": ["stdio", "streamable-http"],
                "tools": [
                    {
                        "name": t.name,
                        "description": t.description,
                        "inputSchema": (
                            t.inputSchema
                            if hasattr(t, "inputSchema")
                            else getattr(t, "input_schema", None)
                        ),
                    }
                    for t in mcp_tools
                ],
            }
    finally:
        await runner_adapter.close_runner(runner, adk_app)


class A2AJsonRpcRequest(BaseModel):
    jsonrpc: str = "2.0"
    id: Any = None
    method: str
    params: dict[str, Any] = Field(default_factory=dict)


@router.post("/{agent_id}/a2a")
async def a2a_jsonrpc_endpoint(
    agent_id: uuid.UUID,
    rpc_req: A2AJsonRpcRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:read")),
):
    """App-isolated A2A JSON-RPC 2.0 server endpoint (`message/send`, `message/stream`, `tasks/get`, `tasks/cancel`)."""
    db_manager = request.app.state.db_manager
    session_adapter = request.app.state.session_adapter
    runner_adapter = request.app.state.runner_adapter
    coordinator = request.app.state.coordinator

    agent = await AgentRepository.resolve_effective_agent(
        db_manager, app_id=principal.app_id, agent_id=agent_id
    )

    method = rpc_req.method.strip()
    if method == "message/send":
        body = await execute_a2a_message_send(
            rpc_id=rpc_req.id,
            params=rpc_req.params,
            agent=agent,
            app_id=principal.app_id,
            user_id=principal.user_id,
            db_manager=db_manager,
            session_adapter=session_adapter,
            runner_adapter=runner_adapter,
            coordinator=coordinator,
        )
        return JSONResponse(content=body)

    if method == "message/stream":
        async def _sse_gen():
            async for chunk in stream_a2a_message(
                rpc_id=rpc_req.id,
                params=rpc_req.params,
                agent=agent,
                app_id=principal.app_id,
                user_id=principal.user_id,
                db_manager=db_manager,
                session_adapter=session_adapter,
                runner_adapter=runner_adapter,
                coordinator=coordinator,
            ):
                yield ServerSentEvent(data=json.dumps(chunk, ensure_ascii=False), sep="\n")

        return EventSourceResponse(_sse_gen())

    if method in ("tasks/get", "tasks/cancel"):
        body = await execute_a2a_task_query(
            rpc_id=rpc_req.id,
            method=method,
            params=rpc_req.params,
            app_id=principal.app_id,
            user_id=principal.user_id,
            db_manager=db_manager,
            coordinator=coordinator,
        )
        return JSONResponse(content=body)

    return JSONResponse(
        status_code=status.HTTP_400_BAD_REQUEST,
        content={
            "jsonrpc": "2.0",
            "id": rpc_req.id,
            "error": {"code": -32601, "message": f"Method '{method}' not found"},
        },
    )


class ExpectedToolCallSpec(BaseModel):
    name: str
    args: dict[str, Any] = Field(default_factory=dict)


class EvalCaseInputSpec(BaseModel):
    eval_id: str = Field(default="case_1")
    user_query: Optional[str] = None
    expected_response: Optional[str] = None
    expected_tool_calls: list[ExpectedToolCallSpec] = Field(default_factory=list)
    initial_state: dict[str, Any] = Field(default_factory=dict)
    initial_events: Optional[list[dict[str, Any]]] = None
    rubrics: list[dict[str, Any]] = Field(default_factory=list)
    conversation_scenario: Optional[dict[str, Any]] = None


class EvalMetricInputSpec(BaseModel):
    metric_name: str
    threshold: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    criterion: Optional[dict[str, Any]] = None


class EvaluateAgentRequest(BaseModel):
    eval_set_id: str = Field(default="inline_eval_set")
    cases: list[EvalCaseInputSpec] = Field(..., min_length=1)
    metrics: Optional[list[EvalMetricInputSpec]] = None
    tool_trajectory_threshold: float = Field(default=1.0, ge=0.0, le=1.0)
    num_runs: int = Field(default=1, ge=1, le=10)
    parallelism: int = Field(default=4, ge=1, le=16)
    live_model_config: Optional[dict[str, Any]] = None
    user_simulator_config: Optional[dict[str, Any]] = None
    multi_run_config: Optional[dict[str, Any]] = None


@router.post("/{agent_id}/evaluate")
async def evaluate_agent_with_adk_local_eval_service(
    agent_id: uuid.UUID,
    payload: EvaluateAgentRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:write")),
) -> dict[str, Any]:
    """Run ADK's native `LocalEvalService` (`perform_inference` + `evaluate`) against an Agent."""
    db_manager = request.app.state.db_manager
    runner_adapter = request.app.state.runner_adapter
    coordinator = getattr(request.app.state, "coordinator", None)

    api_key: Optional[str] = None
    api_base: Optional[str] = None
    tree_creds: dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]] = {}
    async with db_manager.session(app_id=principal.app_id) as db_session:
        repo = AgentRepository(db_session)
        agent = await repo.get_agent(principal.app_id, agent_id)
        if coordinator is not None:
            agent, api_key, api_base, tree_creds = (
                await coordinator.prepare_agent_runtime_context(
                    db_session,
                    app_id=principal.app_id,
                    agent_model=agent,
                )
            )

    extra_tools = (
        coordinator._build_extra_tools_for_agent(app_id=principal.app_id, agent_model=agent)
        if coordinator is not None
        and getattr(runner_adapter, "_knowledge_service", None) is None
        else None
    )

    return await evaluate_agent_with_local_eval_service(
        runner_adapter=runner_adapter,
        agent=agent,
        app_id=principal.app_id,
        user_id=principal.user_id,
        eval_set_id=payload.eval_set_id,
        cases=[c.model_dump(exclude_none=True) for c in payload.cases],
        metrics=(
            [m.model_dump(exclude_none=True) for m in payload.metrics]
            if payload.metrics
            else None
        ),
        tool_trajectory_threshold=payload.tool_trajectory_threshold,
        num_runs=payload.num_runs,
        parallelism=payload.parallelism,
        live_model_config=payload.live_model_config,
        user_simulator_config=payload.user_simulator_config,
        multi_run_config=payload.multi_run_config,
        api_key=api_key,
        api_base=api_base,
        provider_credentials=tree_creds or None,
        extra_tools=extra_tools or None,
    )


class OptimizeAgentRequest(BaseModel):
    optimizer_type: str = Field(default="grid_search")  # grid_search | simple_prompt | gepa
    eval_set_id: str = Field(default="opt_eval_set")
    cases: list[EvalCaseInputSpec] = Field(..., min_length=1)
    metrics: Optional[list[EvalMetricInputSpec]] = None
    param_grid: Optional[dict[str, list[Any]]] = None
    optimizer_model: Optional[str] = None
    optimizer_model_provider: Optional[str] = None
    num_iterations: int = Field(default=3, ge=1, le=20)
    batch_size: int = Field(default=5, ge=1, le=50)
    max_concurrent_candidates: int = Field(default=4, ge=1, le=16)
    scheduler: Optional[Literal["exhaustive", "successive_halving"]] = None
    seed: Optional[int] = None
    min_quality_score: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    max_latency_sec: Optional[float] = Field(default=None, ge=0.0)
    max_total_tokens: Optional[int] = Field(default=None, ge=0)
    quality_metric: Optional[str | dict[str, float]] = None
    max_metric_calls: int = Field(default=50, ge=1, le=500)
    reflection_minibatch_size: int = Field(default=3, ge=1, le=20)


@router.post("/{agent_id}/optimize")
async def optimize_agent_endpoint(
    agent_id: uuid.UUID,
    payload: OptimizeAgentRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:write")),
) -> dict[str, Any]:
    """Run ADK's `GridSearchAgentOptimizer`, `SimplePromptOptimizer`, or `GEPARootAgentOptimizer` against an Agent."""
    db_manager = request.app.state.db_manager
    runner_adapter = request.app.state.runner_adapter
    coordinator = getattr(request.app.state, "coordinator", None)

    api_key: Optional[str] = None
    api_base: Optional[str] = None
    tree_creds: dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]] = {}
    async with db_manager.session(app_id=principal.app_id) as db_session:
        agent = await AgentRepository(db_session).get_agent(principal.app_id, agent_id)
        if coordinator is not None:
            agent, api_key, api_base, tree_creds = (
                await coordinator.prepare_agent_runtime_context(
                    db_session,
                    app_id=principal.app_id,
                    agent_model=agent,
                )
            )

    extra_tools = (
        coordinator._build_extra_tools_for_agent(app_id=principal.app_id, agent_model=agent)
        if coordinator is not None
        and getattr(runner_adapter, "_knowledge_service", None) is None
        else None
    )

    return await optimize_agent_with_adk(
        runner_adapter=runner_adapter,
        agent=agent,
        app_id=principal.app_id,
        user_id=principal.user_id,
        optimizer_type=payload.optimizer_type,
        eval_set_id=payload.eval_set_id,
        cases=[c.model_dump(exclude_none=True) for c in payload.cases],
        metrics=(
            [m.model_dump(exclude_none=True) for m in payload.metrics]
            if payload.metrics
            else None
        ),
        param_grid=payload.param_grid,
        optimizer_model=payload.optimizer_model,
        optimizer_model_provider=payload.optimizer_model_provider,
        num_iterations=payload.num_iterations,
        batch_size=payload.batch_size,
        max_concurrent_candidates=payload.max_concurrent_candidates,
        scheduler=payload.scheduler,
        seed=payload.seed,
        min_quality_score=payload.min_quality_score,
        max_latency_sec=payload.max_latency_sec,
        max_total_tokens=payload.max_total_tokens,
        quality_metric=payload.quality_metric,
        max_metric_calls=payload.max_metric_calls,
        reflection_minibatch_size=payload.reflection_minibatch_size,
        api_key=api_key,
        api_base=api_base,
        provider_credentials=tree_creds or None,
        extra_tools=extra_tools or None,
    )
