"""App-isolated Tool, Skill, OpenAPI, and MCP Server Registry endpoints (`/v1/tools`)."""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
from pathlib import Path
import time
from typing import Any, Literal, Optional
from urllib.parse import urljoin
import uuid

from fastapi import APIRouter, Depends, File, Form, Query, Request, Response, UploadFile, status
import httpx
from pydantic import BaseModel, Field
import yaml

from saas_agent.agent_runtime.builtin_tools import BUILTIN_TOOL_REGISTRY
from saas_agent.agent_runtime.mcp_skills import (
    SKILL_ARCHIVE_MAX_UNCOMPRESSED_BYTES,
    async_validate_remote_url,
    build_mcp_toolset,
    export_builtin_skill_for_copy,
    extract_auth_scheme_urls,
    list_builtin_skills,
    parse_skill_archive_bytes,
    resolve_effective_allow_private,
    validate_and_parse_openapi_spec,
    validate_tenant_skill_spec,
)
from saas_agent.api_gateway.auth import PrincipalContext, require_scopes
from saas_agent.domain.exceptions import DomainError, PermissionDeniedError
from saas_agent.domain.models import ToolRegistrationModel
from saas_agent.domain.repositories import AuditLogRepository, ToolRepository

router = APIRouter(prefix="/v1/tools", tags=["tools & mcp registry"])

ToolKind = Literal["builtin", "mcp_server", "openapi", "skill"]

_ALLOWED_MCP_TRANSPORTS = frozenset(
    {"", "streamable_http", "sse", "provider_remote", "openai_mcp", "remote_mcp"}
)
_ALLOWED_EXTRA_BUILTIN_NAMES = frozenset(
    {"web_search", "code_interpreter", "model_consult"}
)
_OPENAPI_URL_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB
_OPENAPI_URL_MAX_REDIRECTS = 2


async def _validate_tool_config(
    kind: str,
    config: dict[str, Any],
    *,
    slug: str = "",
    allow_private: bool,
    allow_stdio: bool = False,
    skills_dir: Optional[Path] = None,
) -> None:
    if kind == "mcp_server":
        transport = str(config.get("transport") or "").strip().lower()
        raw_url = str(config.get("url") or "").strip()
        raw_cmd = str(config.get("command") or "").strip()
        if transport == "stdio" or (raw_cmd and not raw_url):
            if not allow_stdio:
                raise PermissionDeniedError(
                    "Stdio MCP servers are disabled for multi-app safety "
                    "(set SAAS_AGENT_ALLOW_STDIO_MCP_SERVERS=true to allow)."
                )
            if not raw_cmd:
                raise DomainError("Stdio MCP server config requires non-empty 'command'")
            return
        if transport not in _ALLOWED_MCP_TRANSPORTS:
            raise DomainError(f"Unsupported MCP transport: '{transport}'")
        if not raw_url:
            raise DomainError("MCP server config requires non-empty 'url'")
        await async_validate_remote_url(raw_url, allow_private=allow_private)
        for auth_url in extract_auth_scheme_urls(config.get("auth_scheme")):
            await async_validate_remote_url(auth_url, allow_private=allow_private)
    elif kind == "openapi":
        for auth_url in extract_auth_scheme_urls(config.get("auth_scheme")):
            await async_validate_remote_url(auth_url, allow_private=allow_private)
        await validate_and_parse_openapi_spec(config, allow_private=allow_private)
    elif kind == "skill":
        validate_tenant_skill_spec(config, skills_dir=skills_dir)
    elif kind == "builtin":
        tool_name = str(config.get("tool_name") or slug or "").strip()
        if not tool_name or (
            tool_name not in BUILTIN_TOOL_REGISTRY
            and tool_name not in _ALLOWED_EXTRA_BUILTIN_NAMES
        ):
            raise DomainError(f"Unknown builtin tool '{tool_name}'")


async def _fetch_openapi_spec_from_url(
    raw_url: str,
    *,
    allow_private: bool,
    headers: Optional[dict[str, str]] = None,
) -> tuple[dict[str, Any], str]:
    """Fetch an OpenAPI JSON/YAML document safely with SSRF checks and redirect validation."""
    current_url = await async_validate_remote_url(raw_url, allow_private=allow_private)
    req_headers = {str(k): str(v) for k, v in (headers or {}).items() if k and v is not None}

    async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
        for _hop in range(_OPENAPI_URL_MAX_REDIRECTS + 1):
            async with client.stream("GET", current_url, headers=req_headers) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    if not location:
                        raise DomainError(f"OpenAPI URL 返回了无效重定向 ({resp.status_code})")
                    if _hop >= _OPENAPI_URL_MAX_REDIRECTS:
                        raise DomainError("OpenAPI URL 重定向次数过多")
                    next_url = urljoin(current_url, location)
                    current_url = await async_validate_remote_url(
                        next_url, allow_private=allow_private
                    )
                    continue
                if resp.status_code >= 400:
                    raise DomainError(
                        f"拉取 OpenAPI URL 失败 (HTTP {resp.status_code})"
                    )
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > _OPENAPI_URL_MAX_BYTES:
                        raise DomainError(
                            f"OpenAPI 文档超过大小限制 ({_OPENAPI_URL_MAX_BYTES} bytes)"
                        )
                    chunks.append(chunk)
                body_bytes = b"".join(chunks)
                content_type = (resp.headers.get("content-type") or "").lower()
                break
        else:
            raise DomainError("OpenAPI URL 重定向次数过多")

    try:
        text = body_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DomainError("OpenAPI URL 返回内容不是有效的 UTF-8 文本") from exc

    stripped = text.lstrip()
    looks_yaml = (
        "yaml" in content_type
        or current_url.lower().endswith((".yaml", ".yml"))
        or (not stripped.startswith("{") and not stripped.startswith("["))
    )
    if not looks_yaml:
        try:
            loaded = json.loads(text)
            if isinstance(loaded, dict):
                return loaded, "json"
        except json.JSONDecodeError:
            pass
    try:
        loaded_yaml = yaml.safe_load(text)
    except Exception as exc:
        raise DomainError(f"无法解析 OpenAPI URL 返回的 JSON/YAML: {exc}") from exc
    if not isinstance(loaded_yaml, dict):
        raise DomainError("OpenAPI 规格必须是 JSON/YAML 对象")
    return loaded_yaml, ("yaml" if looks_yaml else "json")


class CreateToolRequest(BaseModel):
    slug: str = Field(..., min_length=2, max_length=128)
    name: str = Field(..., min_length=1, max_length=255)
    kind: ToolKind
    description: Optional[str] = None
    config: dict[str, Any] = Field(default_factory=dict)
    is_enabled: bool = True


class UpdateToolRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    description: Optional[str] = None
    config: Optional[dict[str, Any]] = None
    is_enabled: Optional[bool] = None


class ToolResponse(BaseModel):
    id: uuid.UUID
    app_id: uuid.UUID
    slug: str
    name: str
    kind: str
    description: Optional[str]
    config: dict[str, Any]
    is_enabled: bool
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_model(cls, m: ToolRegistrationModel) -> ToolResponse:
        return cls(
            id=m.id,
            app_id=m.app_id,
            slug=m.slug,
            name=m.name,
            kind=m.kind,
            description=m.description,
            config=dict(m.config or {}),
            is_enabled=m.is_enabled,
            created_at=m.created_at,
            updated_at=m.updated_at,
        )


class SkillParseResponse(BaseModel):
    name: str
    suggested_slug: str
    description: str
    instructions: str
    license: Optional[str] = None
    compatibility: Optional[str] = None
    allowed_tools: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    references: list[str] = Field(default_factory=list)
    assets: list[str] = Field(default_factory=list)
    scripts: list[str] = Field(default_factory=list)
    has_scripts: bool = False
    skipped_binary_assets: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    config: dict[str, Any] = Field(default_factory=dict)


class BuiltinSkillSummary(BaseModel):
    name: str
    description: str
    license: Optional[str] = None
    compatibility: Optional[str] = None
    allowed_tools: Optional[str] = None
    references: list[str] = Field(default_factory=list)
    assets: list[str] = Field(default_factory=list)
    scripts: list[str] = Field(default_factory=list)
    has_scripts: bool = False


class DiscoveredToolItem(BaseModel):
    name: str
    description: str = ""


class McpDiscoverRequest(BaseModel):
    url: str = Field(..., min_length=1)
    transport: Optional[str] = None
    headers: Optional[dict[str, str]] = None
    timeout: float = Field(default=10.0, ge=1.0, le=30.0)
    use_mcp_resources: bool = False
    tool_name_prefix: Optional[str] = None
    allow_private_network_access: bool = False


class McpDiscoverResponse(BaseModel):
    ok: bool
    transport: str
    latency_ms: int
    tools: list[DiscoveredToolItem] = Field(default_factory=list)
    error: Optional[str] = None


class OpenApiPreviewRequest(BaseModel):
    spec_dict: Optional[dict[str, Any]] = None
    spec_str: Optional[str] = None
    spec_str_type: Literal["json", "yaml"] = "json"
    spec_url: Optional[str] = None
    tool_name_prefix: Optional[str] = None
    headers: Optional[dict[str, str]] = None


class OpenApiPreviewResponse(BaseModel):
    title: Optional[str] = None
    version: Optional[str] = None
    servers: list[str] = Field(default_factory=list)
    tools: list[DiscoveredToolItem] = Field(default_factory=list)
    spec_dict: dict[str, Any] = Field(default_factory=dict)


@router.get("/skills/builtin", response_model=list[BuiltinSkillSummary])
async def list_platform_builtin_skills(
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:read")),
) -> list[BuiltinSkillSummary]:
    """List whitelisted platform-hosted builtin skills (without exposing host paths)."""
    _ = principal
    settings = request.app.state.settings
    skills_dir = Path(settings.skills_dir) if settings.skills_dir else None
    return [BuiltinSkillSummary(**item) for item in list_builtin_skills(skills_dir)]


@router.get("/skills/builtin/{builtin_name}", response_model=SkillParseResponse)
async def get_platform_builtin_skill_for_copy(
    builtin_name: str,
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:read")),
) -> SkillParseResponse:
    """Export a whitelisted platform builtin skill so developers can copy and customize it."""
    _ = principal
    settings = request.app.state.settings
    skills_dir = Path(settings.skills_dir) if settings.skills_dir else None
    payload = export_builtin_skill_for_copy(builtin_name, skills_dir)
    return SkillParseResponse(**payload)


@router.post("/skills/parse", response_model=SkillParseResponse)
async def parse_skill_upload(
    request: Request,
    file: UploadFile = File(...),
    principal: PrincipalContext = Depends(require_scopes("agents:write")),
) -> SkillParseResponse:
    """Parse and validate a `SKILL.md` or `.zip` Agent Skill archive without persisting it."""
    _ = principal
    settings = request.app.state.settings
    max_bytes = min(int(settings.max_upload_bytes), SKILL_ARCHIVE_MAX_UNCOMPRESSED_BYTES)
    data = await file.read()
    if not data:
        raise DomainError("上传的 Skill 文件不能为空")
    if len(data) > max_bytes:
        raise DomainError(f"Skill 文件超过大小限制 ({len(data)} > {max_bytes} bytes)")
    parsed = parse_skill_archive_bytes(data, filename=file.filename or "SKILL.md")
    return SkillParseResponse(**parsed)


@router.post("/skills/upload", response_model=ToolResponse, status_code=status.HTTP_201_CREATED)
async def upload_skill_tool(
    request: Request,
    file: UploadFile = File(...),
    slug: Optional[str] = Form(default=None),
    name: Optional[str] = Form(default=None),
    description: Optional[str] = Form(default=None),
    is_enabled: bool = Form(default=True),
    principal: PrincipalContext = Depends(require_scopes("agents:write")),
) -> ToolResponse:
    """Upload, validate, and register a `SKILL.md` or `.zip` Agent Skill in one step."""
    settings = request.app.state.settings
    max_bytes = min(int(settings.max_upload_bytes), SKILL_ARCHIVE_MAX_UNCOMPRESSED_BYTES)
    data = await file.read()
    if not data:
        raise DomainError("上传的 Skill 文件不能为空")
    if len(data) > max_bytes:
        raise DomainError(f"Skill 文件超过大小限制 ({len(data)} > {max_bytes} bytes)")
    parsed = parse_skill_archive_bytes(data, filename=file.filename or "SKILL.md")

    final_slug = (slug or parsed["suggested_slug"]).strip()
    final_name = (name or parsed["name"]).strip()
    final_description = description if description is not None else parsed["description"]
    if len(final_slug) < 2:
        raise DomainError("Skill slug 长度至少为 2 个字符")

    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        tool = await ToolRepository(db_session).create_tool(
            app_id=principal.app_id,
            slug=final_slug,
            name=final_name,
            kind="skill",
            description=final_description,
            config=parsed["config"],
            is_enabled=is_enabled,
        )
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="tool.create",
            resource_type="tool_registration",
            resource_id=str(tool.id),
            details={"slug": tool.slug, "kind": tool.kind, "via": "skills/upload"},
            ip_address=request.client.host if request.client else None,
        )
        return ToolResponse.from_model(tool)


@router.post("/mcp/discover", response_model=McpDiscoverResponse)
async def discover_mcp_tools(
    payload: McpDiscoverRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:write")),
) -> McpDiscoverResponse:
    """Test connectivity to a remote MCP Server and list the tools it exposes."""
    _ = principal
    settings = request.app.state.settings
    raw_transport = str(payload.transport or "").strip().lower()
    if raw_transport == "stdio":
        raise PermissionDeniedError(
            "Stdio MCP servers are disabled for multi-app safety"
        )
    if raw_transport not in _ALLOWED_MCP_TRANSPORTS:
        raise DomainError(f"Unsupported MCP transport: '{raw_transport}'")

    mcp_spec: dict[str, Any] = {
        "name": "mcp-discover",
        "url": payload.url.strip(),
        "headers": payload.headers or {},
        "timeout": min(float(payload.timeout), 15.0),
        "use_mcp_resources": bool(payload.use_mcp_resources),
        "allow_private_network_access": bool(payload.allow_private_network_access),
    }
    if raw_transport:
        mcp_spec["transport"] = raw_transport
    if payload.tool_name_prefix:
        mcp_spec["tool_name_prefix"] = payload.tool_name_prefix.strip()

    server_allow_private = bool(settings.allow_private_mcp_urls)
    effective_allow_private = resolve_effective_allow_private(
        mcp_spec,
        server_allow_private=server_allow_private,
        default_when_allowed=False,
    )
    await async_validate_remote_url(mcp_spec["url"], allow_private=effective_allow_private)

    effective_transport = raw_transport or (
        "sse" if mcp_spec["url"].rstrip("/").endswith("/sse") else "streamable_http"
    )
    start = time.monotonic()
    toolset = build_mcp_toolset(
        mcp_spec,
        allow_stdio=False,
        allow_private_urls=server_allow_private,
        pooled=False,
    )
    try:
        tools = await asyncio.wait_for(
            toolset.get_tools(),
            timeout=min(float(payload.timeout), 15.0),
        )
        latency_ms = int((time.monotonic() - start) * 1000)
        items = [
            DiscoveredToolItem(
                name=str(getattr(t, "name", "")),
                description=str(getattr(t, "description", "") or ""),
            )
            for t in tools
        ]
        return McpDiscoverResponse(
            ok=True,
            transport=effective_transport,
            latency_ms=latency_ms,
            tools=items,
            error=None,
        )
    except Exception as exc:
        latency_ms = int((time.monotonic() - start) * 1000)
        return McpDiscoverResponse(
            ok=False,
            transport=effective_transport,
            latency_ms=latency_ms,
            tools=[],
            error=str(exc)[:500] or type(exc).__name__,
        )
    finally:
        try:
            await toolset.close()
        except Exception:
            pass


@router.post("/openapi/preview", response_model=OpenApiPreviewResponse)
async def preview_openapi_tool(
    payload: OpenApiPreviewRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:write")),
) -> OpenApiPreviewResponse:
    """Parse an OpenAPI spec (JSON, YAML, or URL) and preview generated ADK tools."""
    _ = principal
    settings = request.app.state.settings
    allow_private = bool(settings.allow_private_mcp_urls)

    config: dict[str, Any] = {}
    if payload.tool_name_prefix:
        config["tool_name_prefix"] = payload.tool_name_prefix.strip()
    if payload.headers:
        config["headers"] = dict(payload.headers)

    if isinstance(payload.spec_dict, dict):
        config["spec_dict"] = payload.spec_dict
    elif payload.spec_str and payload.spec_str.strip():
        config["spec_str"] = payload.spec_str
        config["spec_str_type"] = payload.spec_str_type
    elif payload.spec_url and payload.spec_url.strip():
        fetched_dict, _fmt = await _fetch_openapi_spec_from_url(
            payload.spec_url.strip(),
            allow_private=allow_private,
            headers=payload.headers,
        )
        config["spec_dict"] = fetched_dict
    else:
        raise DomainError("请提供 OpenAPI spec_dict、spec_str 或 spec_url")

    parsed_dict, tools = await validate_and_parse_openapi_spec(
        config, allow_private=allow_private
    )
    info = parsed_dict.get("info") if isinstance(parsed_dict.get("info"), dict) else {}
    raw_servers = parsed_dict.get("servers") or []
    servers = (
        [
            str(s["url"])
            for s in raw_servers
            if isinstance(s, dict) and s.get("url")
        ]
        if isinstance(raw_servers, list)
        else []
    )
    return OpenApiPreviewResponse(
        title=str(info["title"]) if info.get("title") else None,
        version=str(info["version"]) if info.get("version") else None,
        servers=servers,
        tools=[DiscoveredToolItem(**item) for item in tools],
        spec_dict=parsed_dict,
    )


@router.post("", response_model=ToolResponse, status_code=status.HTTP_201_CREATED)
async def register_tool(
    payload: CreateToolRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:write")),
) -> ToolResponse:
    settings = request.app.state.settings
    await _validate_tool_config(
        payload.kind,
        payload.config,
        slug=payload.slug,
        allow_private=bool(settings.allow_private_mcp_urls),
        allow_stdio=bool(settings.allow_stdio_mcp_servers),
        skills_dir=Path(settings.skills_dir) if settings.skills_dir else None,
    )
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        tool = await ToolRepository(db_session).create_tool(
            app_id=principal.app_id,
            slug=payload.slug,
            name=payload.name,
            kind=payload.kind,
            description=payload.description,
            config=payload.config,
            is_enabled=payload.is_enabled,
        )
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="tool.create",
            resource_type="tool_registration",
            resource_id=str(tool.id),
            details={"slug": tool.slug, "kind": tool.kind},
            ip_address=request.client.host if request.client else None,
        )
        return ToolResponse.from_model(tool)


@router.get("", response_model=list[ToolResponse])
async def list_tools(
    request: Request,
    kind: Optional[ToolKind] = Query(default=None),
    is_enabled: Optional[bool] = Query(default=None),
    principal: PrincipalContext = Depends(require_scopes("agents:read")),
) -> list[ToolResponse]:
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        rows = await ToolRepository(db_session).list_tools(
            principal.app_id,
            kind=kind,
            is_enabled=is_enabled,
        )
        return [ToolResponse.from_model(r) for r in rows]


@router.get("/{tool_id}", response_model=ToolResponse)
async def get_tool(
    tool_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:read")),
) -> ToolResponse:
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        tool = await ToolRepository(db_session).get_tool(principal.app_id, tool_id)
        return ToolResponse.from_model(tool)


@router.patch("/{tool_id}", response_model=ToolResponse)
async def update_tool(
    tool_id: uuid.UUID,
    payload: UpdateToolRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:write")),
) -> ToolResponse:
    settings = request.app.state.settings
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        repo = ToolRepository(db_session)
        existing = await repo.get_tool(principal.app_id, tool_id)
        if payload.config is not None:
            if not isinstance(payload.config, dict):
                raise DomainError("config must be a JSON object")
            await _validate_tool_config(
                existing.kind,
                payload.config,
                slug=existing.slug,
                allow_private=bool(settings.allow_private_mcp_urls),
                allow_stdio=bool(settings.allow_stdio_mcp_servers),
                skills_dir=Path(settings.skills_dir) if settings.skills_dir else None,
            )
        tool = await repo.update_tool(
            principal.app_id,
            tool_id,
            name=payload.name,
            description=payload.description,
            config=payload.config,
            is_enabled=payload.is_enabled,
        )
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="tool.update",
            resource_type="tool_registration",
            resource_id=str(tool.id),
            details={"is_enabled": tool.is_enabled},
            ip_address=request.client.host if request.client else None,
        )
        return ToolResponse.from_model(tool)


@router.delete("/{tool_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_tool(
    tool_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:write")),
) -> Response:
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        await ToolRepository(db_session).delete_tool(principal.app_id, tool_id)
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="tool.delete",
            resource_type="tool_registration",
            resource_id=str(tool_id),
            details={},
            ip_address=request.client.host if request.client else None,
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
