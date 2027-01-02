"""Declarative App Blueprint Export & Atomic Idempotent Apply API (`/v1/apps/me/blueprint`).

Allows trusted App backend credentials (`sk-app-*` or App management JWT) to inspect
and declaratively provision Knowledge Bases, Tools (OpenAPI/MCP/Skill/Builtin),
Agents (including multi-agent `sub_agents`, `graph_workflow`, presets, prompts,
capabilities, plugins), and Routines in a single validated transaction.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Literal, Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select

from saas_agent.agent_runtime.agent_spec import (
    _walk_spec_dicts,
    validate_agent_config_payload,
)
from saas_agent.agent_runtime.catalog import (
    REMOVED_ADK1_TEMPLATES,
    SUPPORTED_ADK2_TEMPLATES,
    get_canonical_plugin_types,
    get_known_builtin_tool_names,
)
from saas_agent.agent_runtime.model_router import resolve_app_default_model
from saas_agent.agent_runtime.presets import resolve_agent_preset
from saas_agent.api_gateway.auth import PrincipalContext, require_app_client
from saas_agent.api_gateway.routers.tools import ToolKind, _validate_tool_config
from saas_agent.billing.plan_guard import check_plan_feature_enabled, check_routine_quota
from saas_agent.domain.exceptions import (
    DomainError,
    QuotaExceededError,
    ResourceNotFoundError,
)
from saas_agent.domain.models import (
    AgentAppBindingModel,
    AgentModel,
    AgentRoutineModel,
    AppModel,
    KnowledgeBaseModel,
    KnowledgeDocumentModel,
    ToolRegistrationModel,
    utcnow,
)
from saas_agent.domain.repositories import (
    AgentRepository,
    AuditLogRepository,
    ToolRepository,
)
from saas_agent.memory_engine.content_safety import scan_knowledge_content
from saas_agent.worker.routines import next_run_after, parse_cron_expression

router = APIRouter(prefix="/v1/apps/me/blueprint", tags=["apps & auth"])

BlueprintAction = Literal["created", "updated", "unchanged"]


async def _require_blueprint_read(
    principal: PrincipalContext = Depends(require_app_client),
) -> PrincipalContext:
    if "*" not in principal.scopes and "agents:read" not in principal.scopes:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Missing required scope(s): agents:read",
        )
    return principal


async def _require_blueprint_write(
    principal: PrincipalContext = Depends(require_app_client),
) -> PrincipalContext:
    if "*" not in principal.scopes and "agents:write" not in principal.scopes:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Missing required scope(s): agents:write",
        )
    return principal


class BlueprintKnowledgeDocumentSpec(BaseModel):
    title: str = Field(..., min_length=1, max_length=255)
    content: str = Field(..., min_length=1, max_length=1_000_000)
    metadata: dict[str, Any] = Field(default_factory=dict)
    visibility: Literal["app", "user_private"] = "app"
    deduplicate: bool = True
    reject_unsafe: bool = False


class BlueprintKnowledgeBaseSpec(BaseModel):
    ref: Optional[str] = Field(default=None, min_length=1, max_length=128)
    name: str = Field(..., min_length=1, max_length=200)
    description: Optional[str] = None
    chunk_size: int = Field(default=800, ge=100, le=8000)
    chunk_overlap: int = Field(default=120, ge=0, le=2000)
    documents: list[BlueprintKnowledgeDocumentSpec] = Field(default_factory=list)


class BlueprintToolSpec(BaseModel):
    slug: str = Field(..., min_length=2, max_length=128)
    name: str = Field(..., min_length=1, max_length=255)
    kind: ToolKind
    description: Optional[str] = None
    config: dict[str, Any] = Field(default_factory=dict)
    is_enabled: bool = True


class BlueprintAgentSpec(BaseModel):
    slug: str = Field(..., min_length=2, max_length=128)
    name: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = None
    template_type: str = Field(default="llm_assistant")
    system_instruction: str = Field(default="You are a helpful AI assistant.")
    model_provider: Optional[str] = None
    model_name: Optional[str] = None
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    enabled_tools: list[str] = Field(default_factory=list)
    mcp_servers: list[dict[str, Any]] = Field(default_factory=list)
    skills: list[dict[str, Any]] = Field(default_factory=list)
    plugins: list[Any] = Field(default_factory=list)
    memory_enabled: Optional[bool] = None
    publish_status: Literal["draft", "published"] = "published"
    config: dict[str, Any] = Field(default_factory=dict)
    preset: Optional[str] = Field(default=None, max_length=64)
    preset_params: dict[str, Any] = Field(default_factory=dict)
    knowledge_base_refs: list[str] = Field(default_factory=list)

    @field_validator("template_type")
    @classmethod
    def _validate_template_type(cls, value: str) -> str:
        normalized = (value or "llm_assistant").strip().lower()
        if normalized in REMOVED_ADK1_TEMPLATES:
            raise ValueError(
                f"ADK 1.x template_type '{normalized}' has been removed; "
                f"use ADK 2.0 '{REMOVED_ADK1_TEMPLATES[normalized]}' instead."
            )
        if normalized not in SUPPORTED_ADK2_TEMPLATES:
            raise ValueError(
                f"Unsupported template_type '{normalized}'. Supported ADK 2.0 templates: "
                + ", ".join(sorted(SUPPORTED_ADK2_TEMPLATES))
            )
        return normalized


class BlueprintRoutineSpec(BaseModel):
    name: str = Field(..., min_length=1, max_length=160)
    agent_slug: str = Field(..., min_length=2, max_length=128)
    prompt: str = Field(..., min_length=1)
    cron_expression: str = Field(..., min_length=5, max_length=128)
    timezone: str = Field(default="UTC", max_length=64)
    description: Optional[str] = None
    allowed_secret_keys: list[str] = Field(default_factory=list)
    config: dict[str, Any] = Field(default_factory=dict)
    status: Literal["active", "paused", "disabled"] = "active"


class AppBlueprintApplyRequest(BaseModel):
    schema_version: Literal["1.0"] = "1.0"
    dry_run: bool = False
    publish_agents: bool = True
    knowledge_bases: list[BlueprintKnowledgeBaseSpec] = Field(default_factory=list)
    tools: list[BlueprintToolSpec] = Field(default_factory=list)
    agents: list[BlueprintAgentSpec] = Field(default_factory=list)
    routines: list[BlueprintRoutineSpec] = Field(default_factory=list)


class AppBlueprintExportResponse(BaseModel):
    schema_version: str = "1.0"
    app_id: uuid.UUID
    app_slug: str
    app_name: str
    knowledge_bases: list[dict[str, Any]]
    tools: list[dict[str, Any]]
    agents: list[dict[str, Any]]
    routines: list[dict[str, Any]]


class BlueprintApplySummary(BaseModel):
    knowledge_bases_created: int = 0
    knowledge_bases_updated: int = 0
    knowledge_bases_unchanged: int = 0
    tools_created: int = 0
    tools_updated: int = 0
    tools_unchanged: int = 0
    agents_created: int = 0
    agents_updated: int = 0
    agents_unchanged: int = 0
    routines_created: int = 0
    routines_updated: int = 0
    routines_unchanged: int = 0
    documents_ingested: int = 0


class BlueprintItemResult(BaseModel):
    id: Optional[str] = None
    key: str
    action: BlueprintAction
    version: Optional[int] = None
    published_version: Optional[int] = None


class AppBlueprintApplyResponse(BaseModel):
    schema_version: str = "1.0"
    dry_run: bool
    valid: bool = True
    summary: BlueprintApplySummary
    knowledge_bases: list[BlueprintItemResult] = Field(default_factory=list)
    tools: list[BlueprintItemResult] = Field(default_factory=list)
    agents: list[BlueprintItemResult] = Field(default_factory=list)
    routines: list[BlueprintItemResult] = Field(default_factory=list)
    agent_ids_by_slug: dict[str, str] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


def _check_unique(values: list[str], *, label: str) -> None:
    seen: set[str] = set()
    for v in values:
        key = v.strip()
        if key in seen:
            raise DomainError(f"Duplicate {label} in blueprint: '{key}'")
        seen.add(key)


def _validate_plugins_list(plugins: list[Any], *, location: str) -> None:
    known_plugins = get_canonical_plugin_types()
    for idx, entry in enumerate(plugins):
        if isinstance(entry, str):
            p_type = entry.strip().lower()
            if not p_type or p_type not in known_plugins:
                raise DomainError(
                    f"Unknown ADK plugin '{entry}' in {location}[{idx}]. "
                    "Inspect GET /v1/agents/catalog for valid plugin types."
                )
        elif isinstance(entry, dict):
            if entry.get("enabled") is False:
                continue
            raw_type = entry.get("type") or entry.get("plugin") or entry.get("name")
            if not isinstance(raw_type, str) or not raw_type.strip():
                raise DomainError(
                    f"Plugin entry {location}[{idx}] requires 'type' or 'name'"
                )
            p_type = raw_type.strip().lower()
            if p_type not in known_plugins:
                raise DomainError(
                    f"Unknown ADK plugin '{raw_type}' in {location}[{idx}]. "
                    "Inspect GET /v1/agents/catalog for valid plugin types."
                )
        else:
            raise DomainError(
                f"Unsupported plugin spec type in {location}[{idx}]: {type(entry).__name__}"
            )


def _resolve_kb_token(
    raw_token: str,
    *,
    kb_alias_map: dict[str, uuid.UUID],
    active_db_kb_ids: set[uuid.UUID],
    manifest_kb_ids: set[uuid.UUID],
    agent_slug: str,
    allow_wildcard: bool = True,
) -> str:
    token = str(raw_token).strip()
    if not token:
        raise DomainError(f"Empty knowledge base reference in agent '{agent_slug}'")
    if allow_wildcard and token == "*":
        return "*"
    if token.startswith("ref:"):
        alias = token[4:].strip()
        if alias not in kb_alias_map:
            raise DomainError(
                f"Unknown knowledge base reference '{token}' in agent '{agent_slug}'"
            )
        return str(kb_alias_map[alias])
    if token in kb_alias_map:
        return str(kb_alias_map[token])
    try:
        parsed = uuid.UUID(token)
    except (TypeError, ValueError) as exc:
        raise DomainError(
            f"Unknown knowledge base reference or invalid UUID '{token}' in agent '{agent_slug}'"
        ) from exc
    if parsed not in active_db_kb_ids and parsed not in manifest_kb_ids:
        raise ResourceNotFoundError("KnowledgeBase", str(parsed))
    return str(parsed)


def _resolve_agent_tree_kb_and_tools(
    *,
    agent_slug: str,
    enabled_tools: list[str],
    config: dict[str, Any],
    kb_alias_map: dict[str, uuid.UUID],
    active_db_kb_ids: set[uuid.UUID],
    manifest_kb_ids: set[uuid.UUID],
    all_tool_enabled_map: dict[str, bool],
    known_builtin_tools: frozenset[str],
    warnings: list[str],
) -> None:
    def _check_enabled_tools(tools_list: Any, *, loc: str) -> None:
        if tools_list is None:
            return
        if not isinstance(tools_list, list):
            raise DomainError(f"{loc} must be a list of builtin tool names")
        for t_name in tools_list:
            if not isinstance(t_name, str) or not t_name.strip():
                raise DomainError(f"Invalid tool name '{t_name}' in {loc}")
            cleaned = t_name.strip()
            if cleaned not in known_builtin_tools:
                raise DomainError(
                    f"Unknown builtin tool '{cleaned}' in {loc}. "
                    "Inspect GET /v1/agents/catalog for valid builtin tool names."
                )

    def _check_registered_slugs(slugs_list: Any, *, loc: str) -> None:
        if slugs_list is None:
            return
        if not isinstance(slugs_list, list):
            raise DomainError(f"{loc} must be a list of registered tool slugs")
        for raw_slug in slugs_list:
            t_slug = str(raw_slug).strip()
            if not t_slug or t_slug not in all_tool_enabled_map:
                raise DomainError(
                    f"Unknown registered tool slug '{raw_slug}' referenced in {loc}. "
                    "Register it under blueprint 'tools' or via POST /v1/tools first."
                )
            if not all_tool_enabled_map[t_slug]:
                warnings.append(
                    f"Agent '{agent_slug}' references disabled tool '{t_slug}' in {loc}."
                )

    _check_enabled_tools(enabled_tools, loc=f"agent '{agent_slug}'.enabled_tools")

    for node_cfg in _walk_spec_dicts(config):
        node_label = str(node_cfg.get("name") or agent_slug)
        if node_cfg is not config and "enabled_tools" in node_cfg:
            _check_enabled_tools(
                node_cfg.get("enabled_tools"),
                loc=f"agent '{agent_slug}'.{node_label}.enabled_tools",
            )
        if "registered_tool_slugs" in node_cfg:
            _check_registered_slugs(
                node_cfg.get("registered_tool_slugs"),
                loc=f"agent '{agent_slug}'.{node_label}.registered_tool_slugs",
            )
        raw_kbs = node_cfg.get("knowledge_base_ids")
        if raw_kbs is not None:
            if not isinstance(raw_kbs, list):
                raise DomainError(
                    f"Agent '{agent_slug}' config 'knowledge_base_ids' must be a list"
                )
            resolved_kbs: list[str] = []
            seen_kbs: set[str] = set()
            for item in raw_kbs:
                rid = _resolve_kb_token(
                    str(item),
                    kb_alias_map=kb_alias_map,
                    active_db_kb_ids=active_db_kb_ids,
                    manifest_kb_ids=manifest_kb_ids,
                    agent_slug=agent_slug,
                )
                if rid not in seen_kbs:
                    seen_kbs.add(rid)
                    resolved_kbs.append(rid)
            node_cfg["knowledge_base_ids"] = resolved_kbs
        if isinstance(node_cfg.get("plugins"), list):
            _validate_plugins_list(
                node_cfg["plugins"],
                location=f"agent '{agent_slug}'.{node_label}.plugins",
            )


def _agent_spec_matches_existing(
    existing: AgentModel,
    *,
    name: str,
    description: Optional[str],
    template_type: str,
    system_instruction: str,
    model_provider: str,
    model_name: str,
    temperature: float,
    enabled_tools: list[str],
    mcp_servers: list[dict[str, Any]],
    skills: list[dict[str, Any]],
    plugins: list[Any],
    memory_enabled: bool,
    publish_status: str,
    config: dict[str, Any],
) -> bool:
    return (
        bool(existing.is_active)
        and existing.name == name
        and existing.description == description
        and existing.template_type == template_type
        and existing.system_instruction == system_instruction
        and existing.model_provider == model_provider
        and existing.model_name == model_name
        and abs(float(existing.temperature) - float(temperature)) < 1e-9
        and list(existing.enabled_tools or []) == list(enabled_tools)
        and list(existing.mcp_servers or []) == list(mcp_servers)
        and list(existing.skills or []) == list(skills)
        and list(existing.plugins or []) == list(plugins)
        and bool(existing.memory_enabled) == bool(memory_enabled)
        and existing.publish_status == publish_status
        and dict(existing.config or {}) == dict(config)
    )


def _bump_summary(summary: BlueprintApplySummary, prefix: str, action: BlueprintAction) -> None:
    attr = f"{prefix}_{action}"
    setattr(summary, attr, getattr(summary, attr) + 1)


@router.get("", response_model=AppBlueprintExportResponse)
async def export_app_blueprint(
    request: Request,
    principal: PrincipalContext = Depends(_require_blueprint_read),
) -> AppBlueprintExportResponse:
    """Export the authenticated App's declarative blueprint (without secrets or user PII)."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        app_row = await db_session.scalar(
            select(AppModel).where(AppModel.id == principal.app_id)
        )
        if app_row is None:
            raise ResourceNotFoundError("App", str(principal.app_id))

        kb_rows = list(
            (
                await db_session.scalars(
                    select(KnowledgeBaseModel)
                    .where(
                        KnowledgeBaseModel.app_id == principal.app_id,
                        KnowledgeBaseModel.is_active.is_(True),
                    )
                    .order_by(KnowledgeBaseModel.created_at)
                )
            ).all()
        )
        doc_counts: dict[uuid.UUID, int] = {}
        if kb_rows:
            kb_ids = [kb.id for kb in kb_rows]
            count_rows = await db_session.execute(
                select(
                    KnowledgeDocumentModel.knowledge_base_id,
                    func.count(KnowledgeDocumentModel.id),
                )
                .where(
                    KnowledgeDocumentModel.app_id == principal.app_id,
                    KnowledgeDocumentModel.knowledge_base_id.in_(kb_ids),
                )
                .group_by(KnowledgeDocumentModel.knowledge_base_id)
            )
            doc_counts = {row[0]: int(row[1]) for row in count_rows.all()}

        tool_rows = list(
            (
                await db_session.scalars(
                    select(ToolRegistrationModel)
                    .where(ToolRegistrationModel.app_id == principal.app_id)
                    .order_by(ToolRegistrationModel.slug)
                )
            ).all()
        )
        agent_rows = list(
            (
                await db_session.scalars(
                    select(AgentModel)
                    .where(
                        AgentModel.app_id == principal.app_id,
                        AgentModel.is_active.is_(True),
                    )
                    .order_by(AgentModel.slug)
                )
            ).all()
        )
        agent_slug_by_id = {a.id: a.slug for a in agent_rows}

        routine_rows = list(
            (
                await db_session.scalars(
                    select(AgentRoutineModel)
                    .where(AgentRoutineModel.app_id == principal.app_id)
                    .order_by(AgentRoutineModel.name)
                )
            ).all()
        )

    return AppBlueprintExportResponse(
        schema_version="1.0",
        app_id=app_row.id,
        app_slug=app_row.slug,
        app_name=app_row.name,
        knowledge_bases=[
            {
                "id": str(kb.id),
                "name": kb.name,
                "description": kb.description,
                "chunk_size": kb.chunk_size,
                "chunk_overlap": kb.chunk_overlap,
                "document_count": doc_counts.get(kb.id, 0),
            }
            for kb in kb_rows
        ],
        tools=[
            {
                "slug": t.slug,
                "name": t.name,
                "kind": t.kind,
                "description": t.description,
                "config": dict(t.config or {}),
                "is_enabled": t.is_enabled,
            }
            for t in tool_rows
        ],
        agents=[
            {
                "id": str(a.id),
                "slug": a.slug,
                "name": a.name,
                "description": a.description,
                "template_type": a.template_type,
                "system_instruction": a.system_instruction,
                "model_provider": a.model_provider,
                "model_name": a.model_name,
                "temperature": a.temperature,
                "enabled_tools": list(a.enabled_tools or []),
                "mcp_servers": list(a.mcp_servers or []),
                "skills": list(a.skills or []),
                "plugins": list(a.plugins or []),
                "memory_enabled": a.memory_enabled,
                "publish_status": a.publish_status,
                "version": a.version,
                "published_version": a.published_version,
                "config": dict(a.config or {}),
            }
            for a in agent_rows
        ],
        routines=[
            {
                "id": str(r.id),
                "name": r.name,
                "agent_slug": agent_slug_by_id.get(r.agent_id),
                "prompt": r.prompt,
                "cron_expression": r.cron_expression,
                "timezone": r.timezone,
                "description": r.description,
                "allowed_secret_keys": list(r.allowed_secret_keys or []),
                "config": dict(r.config_json or {}),
                "status": r.status,
            }
            for r in routine_rows
            if r.agent_id in agent_slug_by_id
        ],
    )


@router.post("/apply", response_model=AppBlueprintApplyResponse)
async def apply_app_blueprint(
    payload: AppBlueprintApplyRequest,
    request: Request,
    principal: PrincipalContext = Depends(_require_blueprint_write),
) -> AppBlueprintApplyResponse:
    """Validate and atomically apply a declarative App blueprint (KBs, Tools, Agents, Routines)."""
    settings = request.app.state.settings
    db_manager = request.app.state.db_manager
    allow_private = bool(settings.allow_private_mcp_urls)
    allow_stdio = bool(settings.allow_stdio_mcp_servers)
    skills_dir = Path(settings.skills_dir) if settings.skills_dir else None
    known_builtin_tools = get_known_builtin_tool_names()

    # 1. Pre-validation before any database write.
    _check_unique([kb.name for kb in payload.knowledge_bases], label="knowledge_base name")
    _check_unique(
        [kb.ref for kb in payload.knowledge_bases if kb.ref is not None],
        label="knowledge_base ref",
    )
    _check_unique([t.slug for t in payload.tools], label="tool slug")
    _check_unique([a.slug for a in payload.agents], label="agent slug")
    _check_unique([r.name for r in payload.routines], label="routine name")

    for kb in payload.knowledge_bases:
        for doc in kb.documents:
            if not doc.title.strip():
                raise DomainError(f"Empty document title in knowledge_base '{kb.name}'")
            if not doc.content.strip():
                raise DomainError(
                    f"Empty document content for '{doc.title}' in knowledge_base '{kb.name}'"
                )
            if doc.reject_unsafe:
                safety = scan_knowledge_content(doc.content)
                if not safety.is_safe:
                    raise DomainError(
                        f"Knowledge document '{doc.title}' rejected by content safety scan"
                    )

    for tool_spec in payload.tools:
        await _validate_tool_config(
            tool_spec.kind,
            tool_spec.config,
            slug=tool_spec.slug,
            allow_private=allow_private,
            allow_stdio=allow_stdio,
            skills_dir=skills_dir,
        )

    parsed_crons: dict[str, str] = {}
    for routine_spec in payload.routines:
        if not routine_spec.prompt.strip():
            raise DomainError(f"Routine '{routine_spec.name}' prompt must not be empty")
        parsed_crons[routine_spec.name] = parse_cron_expression(
            routine_spec.cron_expression
        ).expression

    summary = BlueprintApplySummary()
    kb_results: list[BlueprintItemResult] = []
    tool_results: list[BlueprintItemResult] = []
    agent_results: list[BlueprintItemResult] = []
    routine_results: list[BlueprintItemResult] = []
    agent_ids_by_slug: dict[str, str] = {}
    warnings: list[str] = []
    invalidated_agent_ids: list[uuid.UUID] = []
    kb_docs_to_ingest: list[tuple[uuid.UUID, list[BlueprintKnowledgeDocumentSpec]]] = []

    # 2. Single transactional resolution, cross-reference validation, and upsert.
    async with db_manager.session(app_id=principal.app_id) as db_session:
        existing_kbs = list(
            (
                await db_session.scalars(
                    select(KnowledgeBaseModel).where(
                        KnowledgeBaseModel.app_id == principal.app_id,
                        KnowledgeBaseModel.is_active.is_(True),
                    )
                )
            ).all()
        )
        kb_by_name = {kb.name: kb for kb in existing_kbs}
        active_db_kb_ids = {kb.id for kb in existing_kbs}

        existing_tools = list(
            (
                await db_session.scalars(
                    select(ToolRegistrationModel).where(
                        ToolRegistrationModel.app_id == principal.app_id
                    )
                )
            ).all()
        )
        tool_by_slug = {t.slug: t for t in existing_tools}

        # Include inactive/archived agents so soft-deleted slugs reactivate cleanly.
        existing_agents = list(
            (
                await db_session.scalars(
                    select(AgentModel).where(AgentModel.app_id == principal.app_id)
                )
            ).all()
        )
        agent_by_slug = {a.slug: a for a in existing_agents}

        existing_routines = list(
            (
                await db_session.scalars(
                    select(AgentRoutineModel).where(
                        AgentRoutineModel.app_id == principal.app_id,
                        AgentRoutineModel.user_id == principal.user_id,
                    )
                )
            ).all()
        )
        routine_by_name = {r.name: r for r in existing_routines}

        # 2a. Knowledge Bases
        kb_alias_map: dict[str, uuid.UUID] = {kb.name: kb.id for kb in existing_kbs}
        manifest_kb_ids: set[uuid.UUID] = set()

        for kb_spec in payload.knowledge_bases:
            kb_name = kb_spec.name.strip()
            eff_overlap = min(kb_spec.chunk_overlap, max(0, kb_spec.chunk_size // 2))
            existing_kb = kb_by_name.get(kb_name)
            if existing_kb is None:
                action: BlueprintAction = "created"
                if payload.dry_run:
                    kb_id = uuid.uuid5(principal.app_id, f"blueprint:kb:{kb_name}")
                    res_id: Optional[str] = None
                else:
                    new_kb = KnowledgeBaseModel(
                        app_id=principal.app_id,
                        name=kb_name,
                        description=kb_spec.description,
                        chunk_size=kb_spec.chunk_size,
                        chunk_overlap=eff_overlap,
                        is_active=True,
                    )
                    db_session.add(new_kb)
                    await db_session.flush()
                    kb_id = new_kb.id
                    res_id = str(kb_id)
            else:
                kb_id = existing_kb.id
                res_id = str(kb_id)
                if (
                    existing_kb.description == kb_spec.description
                    and int(existing_kb.chunk_size) == int(kb_spec.chunk_size)
                    and int(existing_kb.chunk_overlap) == int(eff_overlap)
                ):
                    action = "unchanged"
                else:
                    action = "updated"
                    if not payload.dry_run:
                        existing_kb.description = kb_spec.description
                        existing_kb.chunk_size = kb_spec.chunk_size
                        existing_kb.chunk_overlap = eff_overlap
                        existing_kb.updated_at = utcnow()
                        await db_session.flush()

            manifest_kb_ids.add(kb_id)
            kb_alias_map[kb_name] = kb_id
            if kb_spec.ref:
                kb_alias_map[kb_spec.ref.strip()] = kb_id
            if kb_spec.documents and not payload.dry_run:
                kb_docs_to_ingest.append((kb_id, list(kb_spec.documents)))

            _bump_summary(summary, "knowledge_bases", action)
            kb_results.append(BlueprintItemResult(id=res_id, key=kb_name, action=action))

        # 2b. Tools
        all_tool_enabled_map: dict[str, bool] = {
            t.slug: bool(t.is_enabled) for t in existing_tools
        }
        tool_repo = ToolRepository(db_session)
        for tool_spec in payload.tools:
            t_slug = tool_spec.slug.strip()
            existing_tool = tool_by_slug.get(t_slug)
            if existing_tool is None:
                action = "created"
                if payload.dry_run:
                    t_res_id: Optional[str] = None
                else:
                    created_tool = await tool_repo.create_tool(
                        app_id=principal.app_id,
                        slug=t_slug,
                        name=tool_spec.name,
                        kind=tool_spec.kind,
                        description=tool_spec.description,
                        config=copy.deepcopy(tool_spec.config),
                        is_enabled=tool_spec.is_enabled,
                    )
                    t_res_id = str(created_tool.id)
                    tool_by_slug[t_slug] = created_tool
            else:
                t_res_id = str(existing_tool.id)
                if existing_tool.kind != tool_spec.kind:
                    raise DomainError(
                        f"Tool '{t_slug}' already exists with kind '{existing_tool.kind}'; "
                        f"cannot change kind to '{tool_spec.kind}' in place."
                    )
                if (
                    existing_tool.name == tool_spec.name
                    and existing_tool.description == tool_spec.description
                    and dict(existing_tool.config or {}) == dict(tool_spec.config or {})
                    and bool(existing_tool.is_enabled) == bool(tool_spec.is_enabled)
                ):
                    action = "unchanged"
                else:
                    action = "updated"
                    if not payload.dry_run:
                        existing_tool.name = tool_spec.name
                        existing_tool.description = tool_spec.description
                        existing_tool.config = copy.deepcopy(tool_spec.config)
                        existing_tool.is_enabled = tool_spec.is_enabled
                        existing_tool.updated_at = utcnow()
                        await db_session.flush()

            all_tool_enabled_map[t_slug] = bool(tool_spec.is_enabled)
            _bump_summary(summary, "tools", action)
            tool_results.append(BlueprintItemResult(id=t_res_id, key=t_slug, action=action))

        # 2c. Agents
        effective_published_slugs: set[str] = {
            a.slug
            for a in existing_agents
            if a.is_active and a.publish_status == "published"
        }
        for a_spec in payload.agents:
            if a_spec.publish_status == "published":
                effective_published_slugs.add(a_spec.slug.strip())
            else:
                effective_published_slugs.discard(a_spec.slug.strip())

        agent_repo = AgentRepository(db_session)
        known_active_agent_slugs: set[str] = {
            a.slug for a in existing_agents if a.is_active
        }
        for agent_spec in payload.agents:
            slug = agent_spec.slug.strip()
            fields_set = agent_spec.model_fields_set
            eff_template = agent_spec.template_type
            eff_description = agent_spec.description
            eff_instruction = agent_spec.system_instruction
            eff_enabled_tools = list(agent_spec.enabled_tools)
            eff_plugins = copy.deepcopy(agent_spec.plugins)
            eff_config = copy.deepcopy(agent_spec.config)
            eff_mcp_servers = copy.deepcopy(agent_spec.mcp_servers)
            eff_skills = copy.deepcopy(agent_spec.skills)

            if agent_spec.preset is not None and agent_spec.preset.strip():
                preset_params = copy.deepcopy(agent_spec.preset_params)
                if isinstance(preset_params.get("knowledge_base_ids"), list):
                    preset_params["knowledge_base_ids"] = [
                        _resolve_kb_token(
                            str(item),
                            kb_alias_map=kb_alias_map,
                            active_db_kb_ids=active_db_kb_ids,
                            manifest_kb_ids=manifest_kb_ids,
                            agent_slug=slug,
                        )
                        for item in preset_params["knowledge_base_ids"]
                    ]
                bp = resolve_agent_preset(agent_spec.preset, preset_params)
                if "template_type" not in fields_set:
                    eff_template = bp.template_type
                if "description" not in fields_set:
                    eff_description = bp.description
                if "system_instruction" not in fields_set:
                    eff_instruction = bp.system_instruction
                if "enabled_tools" not in fields_set:
                    eff_enabled_tools = list(bp.enabled_tools)
                if "plugins" not in fields_set:
                    eff_plugins = copy.deepcopy(bp.plugins)
                eff_config = {**copy.deepcopy(bp.config), **eff_config}

            # Merge knowledge_base_refs into config.knowledge_base_ids (preserving order).
            if agent_spec.knowledge_base_refs:
                existing_kb_ids = eff_config.get("knowledge_base_ids")
                if existing_kb_ids is None:
                    merged_kb_ids: list[str] = []
                elif isinstance(existing_kb_ids, list):
                    merged_kb_ids = [str(x) for x in existing_kb_ids]
                else:
                    raise DomainError(
                        f"Agent '{slug}' config 'knowledge_base_ids' must be a list"
                    )
                for ref in agent_spec.knowledge_base_refs:
                    resolved = _resolve_kb_token(
                        ref,
                        kb_alias_map=kb_alias_map,
                        active_db_kb_ids=active_db_kb_ids,
                        manifest_kb_ids=manifest_kb_ids,
                        agent_slug=slug,
                    )
                    if resolved not in merged_kb_ids:
                        merged_kb_ids.append(resolved)
                eff_config["knowledge_base_ids"] = merged_kb_ids

            _validate_plugins_list(eff_plugins, location=f"agent '{slug}'.plugins")
            _resolve_agent_tree_kb_and_tools(
                agent_slug=slug,
                enabled_tools=eff_enabled_tools,
                config=eff_config,
                kb_alias_map=kb_alias_map,
                active_db_kb_ids=active_db_kb_ids,
                manifest_kb_ids=manifest_kb_ids,
                all_tool_enabled_map=all_tool_enabled_map,
                known_builtin_tools=known_builtin_tools,
                warnings=warnings,
            )

            validate_agent_config_payload(
                config=eff_config,
                enabled_tools=eff_enabled_tools,
                mcp_servers=eff_mcp_servers,
                skills=eff_skills,
                plugins=eff_plugins,
                slug=slug,
                template_type=eff_template,
                model_provider=agent_spec.model_provider,
                model_name=agent_spec.model_name,
            )

            model_provider, model_name = await resolve_app_default_model(
                db_session,
                app_id=principal.app_id,
                settings=settings,
                requested_provider=agent_spec.model_provider,
                requested_model=agent_spec.model_name,
            )

            eff_memory_enabled = (
                (False if eff_template == "managed_agent" else True)
                if agent_spec.memory_enabled is None
                else bool(agent_spec.memory_enabled)
            )

            if eff_config.get("sub_agents") and "transfer_to_agent" in eff_enabled_tools:
                warnings.append(
                    f"Agent '{slug}' configures sub_agents and also includes 'transfer_to_agent' "
                    "in enabled_tools; ADK auto-injects transfer_to_agent for sub_agents."
                )
            if (
                "call_registered_agent" in eff_enabled_tools
                and len(effective_published_slugs) <= 1
            ):
                warnings.append(
                    f"Agent '{slug}' enables 'call_registered_agent' but no other published "
                    "Agent exists in this App yet."
                )

            existing_agent = agent_by_slug.get(slug)
            if existing_agent is None:
                action = "created"
                if payload.dry_run:
                    a_res_id: Optional[str] = None
                    a_ver: Optional[int] = 1
                    a_pub_ver: Optional[int] = (
                        1 if (payload.publish_agents and agent_spec.publish_status == "published") else None
                    )
                else:
                    created_agent = await agent_repo.create_agent(
                        app_id=principal.app_id,
                        slug=slug,
                        name=agent_spec.name,
                        description=eff_description,
                        template_type=eff_template,
                        system_instruction=eff_instruction,
                        model_provider=model_provider,
                        model_name=model_name,
                        temperature=agent_spec.temperature,
                        enabled_tools=eff_enabled_tools,
                        mcp_servers=eff_mcp_servers,
                        skills=eff_skills,
                        plugins=eff_plugins,
                        memory_enabled=eff_memory_enabled,
                        publish_status=agent_spec.publish_status if payload.publish_agents else "draft",
                        config=eff_config,
                    )
                    a_res_id = str(created_agent.id)
                    a_ver = created_agent.version
                    a_pub_ver = created_agent.published_version
                    agent_ids_by_slug[slug] = a_res_id
                    agent_by_slug[slug] = created_agent
                    invalidated_agent_ids.append(created_agent.id)
            else:
                a_res_id = str(existing_agent.id)
                agent_ids_by_slug[slug] = a_res_id
                unchanged = _agent_spec_matches_existing(
                    existing_agent,
                    name=agent_spec.name,
                    description=eff_description,
                    template_type=eff_template,
                    system_instruction=eff_instruction,
                    model_provider=model_provider,
                    model_name=model_name,
                    temperature=agent_spec.temperature,
                    enabled_tools=eff_enabled_tools,
                    mcp_servers=eff_mcp_servers,
                    skills=eff_skills,
                    plugins=eff_plugins,
                    memory_enabled=eff_memory_enabled,
                    publish_status=agent_spec.publish_status,
                    config=eff_config,
                )
                if unchanged:
                    action = "unchanged"
                    if (
                        not payload.dry_run
                        and payload.publish_agents
                        and existing_agent.publish_status == "published"
                        and existing_agent.published_version != existing_agent.version
                    ):
                        await agent_repo.publish_agent(
                            principal.app_id,
                            existing_agent.id,
                            actor_user_id=principal.user_id,
                        )
                        invalidated_agent_ids.append(existing_agent.id)
                    a_ver = existing_agent.version
                    a_pub_ver = existing_agent.published_version
                else:
                    action = "updated"
                    if payload.dry_run:
                        a_ver = existing_agent.version + 1
                        a_pub_ver = (
                            a_ver
                            if (payload.publish_agents and agent_spec.publish_status == "published")
                            else existing_agent.published_version
                        )
                    else:
                        existing_agent.is_active = True
                        existing_agent.name = agent_spec.name
                        existing_agent.description = eff_description
                        existing_agent.template_type = eff_template
                        existing_agent.system_instruction = eff_instruction
                        existing_agent.model_provider = model_provider
                        existing_agent.model_name = model_name
                        existing_agent.temperature = agent_spec.temperature
                        existing_agent.enabled_tools = eff_enabled_tools
                        existing_agent.mcp_servers = eff_mcp_servers
                        existing_agent.skills = eff_skills
                        existing_agent.plugins = eff_plugins
                        existing_agent.memory_enabled = eff_memory_enabled
                        existing_agent.publish_status = agent_spec.publish_status
                        existing_agent.config = eff_config
                        existing_agent.version += 1
                        existing_agent.updated_at = utcnow()
                        await db_session.flush()

                        # Re-enable self-app binding if agent was previously soft-deleted.
                        binding = await db_session.scalar(
                            select(AgentAppBindingModel).where(
                                AgentAppBindingModel.app_id == principal.app_id,
                                AgentAppBindingModel.agent_id == existing_agent.id,
                            )
                        )
                        if binding is None:
                            db_session.add(
                                AgentAppBindingModel(
                                    app_id=principal.app_id,
                                    agent_id=existing_agent.id,
                                    is_enabled=True,
                                )
                            )
                        elif not binding.is_enabled:
                            binding.is_enabled = True
                            binding.updated_at = utcnow()
                        await db_session.flush()

                        if payload.publish_agents and agent_spec.publish_status == "published":
                            await agent_repo.publish_agent(
                                principal.app_id,
                                existing_agent.id,
                                actor_user_id=principal.user_id,
                            )
                        a_ver = existing_agent.version
                        a_pub_ver = existing_agent.published_version
                        invalidated_agent_ids.append(existing_agent.id)

            known_active_agent_slugs.add(slug)
            _bump_summary(summary, "agents", action)
            agent_results.append(
                BlueprintItemResult(
                    id=a_res_id,
                    key=slug,
                    action=action,
                    version=a_ver,
                    published_version=a_pub_ver,
                )
            )

        # 2d. Routines
        dry_run_new_active_routines = 0
        for r_spec in payload.routines:
            r_name = r_spec.name.strip()
            r_agent_slug = r_spec.agent_slug.strip()
            if r_agent_slug not in known_active_agent_slugs:
                raise DomainError(
                    f"Routine '{r_name}' references unknown agent_slug '{r_agent_slug}'"
                )
            target_agent_id = (
                agent_by_slug[r_agent_slug].id
                if r_agent_slug in agent_by_slug and agent_by_slug[r_agent_slug].is_active
                else uuid.uuid5(principal.app_id, f"blueprint:agent:{r_agent_slug}")
            )
            norm_cron = parsed_crons[r_spec.name]
            norm_tz = (r_spec.timezone or "UTC").strip()[:64] or "UTC"
            norm_prompt = r_spec.prompt.strip()
            norm_desc = r_spec.description.strip() if r_spec.description else None
            norm_secrets = [
                str(k).strip() for k in r_spec.allowed_secret_keys if str(k).strip()
            ]
            norm_cfg = copy.deepcopy(r_spec.config)

            existing_routine = routine_by_name.get(r_name)
            if existing_routine is None:
                action = "created"
                if payload.dry_run:
                    if r_spec.status != "disabled":
                        dry_run_new_active_routines += 1
                    r_res_id: Optional[str] = None
                else:
                    await check_routine_quota(db_session, app_id=principal.app_id)
                    next_at = (
                        next_run_after(norm_cron, utcnow(), tz_name=norm_tz)
                        if r_spec.status == "active"
                        else None
                    )
                    new_routine = AgentRoutineModel(
                        app_id=principal.app_id,
                        user_id=principal.user_id,
                        agent_id=target_agent_id,
                        name=r_name,
                        description=norm_desc,
                        prompt=norm_prompt,
                        cron_expression=norm_cron,
                        timezone=norm_tz,
                        status=r_spec.status,
                        allowed_secret_keys=norm_secrets,
                        config_json=norm_cfg,
                        next_run_at=next_at,
                    )
                    db_session.add(new_routine)
                    await db_session.flush()
                    r_res_id = str(new_routine.id)
                    routine_by_name[r_name] = new_routine
            else:
                r_res_id = str(existing_routine.id)
                if (
                    existing_routine.agent_id == target_agent_id
                    and existing_routine.description == norm_desc
                    and existing_routine.prompt == norm_prompt
                    and existing_routine.cron_expression == norm_cron
                    and existing_routine.timezone == norm_tz
                    and existing_routine.status == r_spec.status
                    and list(existing_routine.allowed_secret_keys or []) == norm_secrets
                    and dict(existing_routine.config_json or {}) == norm_cfg
                ):
                    action = "unchanged"
                else:
                    action = "updated"
                    if not payload.dry_run:
                        existing_routine.agent_id = target_agent_id
                        existing_routine.description = norm_desc
                        existing_routine.prompt = norm_prompt
                        existing_routine.cron_expression = norm_cron
                        existing_routine.timezone = norm_tz
                        existing_routine.status = r_spec.status
                        existing_routine.allowed_secret_keys = norm_secrets
                        existing_routine.config_json = norm_cfg
                        existing_routine.next_run_at = (
                            next_run_after(norm_cron, utcnow(), tz_name=norm_tz)
                            if r_spec.status == "active"
                            else None
                        )
                        existing_routine.updated_at = utcnow()
                        await db_session.flush()

            _bump_summary(summary, "routines", action)
            routine_results.append(BlueprintItemResult(id=r_res_id, key=r_name, action=action))

        if payload.dry_run and dry_run_new_active_routines > 0:
            plan = await check_plan_feature_enabled(
                db_session, app_id=principal.app_id, feature_key="routines"
            )
            if plan is not None:
                raw_max = (plan.features or {}).get("max_routines")
                if raw_max is not None:
                    try:
                        max_routines = int(raw_max)
                    except (TypeError, ValueError):
                        max_routines = 0
                    if max_routines > 0:
                        active_count = int(
                            await db_session.scalar(
                                select(func.count(AgentRoutineModel.id)).where(
                                    AgentRoutineModel.app_id == principal.app_id,
                                    AgentRoutineModel.status != "disabled",
                                )
                            )
                            or 0
                        )
                        if active_count + dry_run_new_active_routines > max_routines:
                            raise QuotaExceededError(
                                f"Routine quota exceeded: {active_count} existing + "
                                f"{dry_run_new_active_routines} planned > max {max_routines}"
                            )

        if not payload.dry_run:
            await AuditLogRepository(db_session).record_event(
                app_id=principal.app_id,
                actor_user_id=principal.user_id,
                action="blueprint.apply",
                resource_type="app_blueprint",
                resource_id=str(principal.app_id),
                details=summary.model_dump(),
                ip_address=request.client.host if request.client else None,
            )

    # 3. Post-commit side effects (skipped on dry_run).
    if not payload.dry_run:
        runner_adapter = getattr(request.app.state, "runner_adapter", None)
        redis_manager = getattr(request.app.state, "redis_manager", None)
        if runner_adapter is not None:
            for agent_id in dict.fromkeys(invalidated_agent_ids):
                await runner_adapter.invalidate_and_broadcast(
                    principal.app_id, agent_id, redis_manager
                )

        knowledge_service = getattr(request.app.state, "knowledge_service", None)
        if knowledge_service is not None:
            for kb_id, docs in kb_docs_to_ingest:
                for doc in docs:
                    await knowledge_service.ingest_document(
                        app_id=principal.app_id,
                        kb_id=kb_id,
                        title=doc.title,
                        content=doc.content,
                        source_type="text",
                        metadata=copy.deepcopy(doc.metadata),
                        deduplicate=doc.deduplicate,
                        visibility=doc.visibility,
                        reject_unsafe=doc.reject_unsafe,
                        owner_user_id=principal.user_id,
                    )
                    summary.documents_ingested += 1

    return AppBlueprintApplyResponse(
        schema_version=payload.schema_version,
        dry_run=payload.dry_run,
        valid=True,
        summary=summary,
        knowledge_bases=kb_results,
        tools=tool_results,
        agents=agent_results,
        routines=routine_results,
        agent_ids_by_slug=agent_ids_by_slug,
        warnings=warnings,
    )
