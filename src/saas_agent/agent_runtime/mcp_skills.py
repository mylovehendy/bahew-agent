"""Native Google ADK SkillToolset, McpToolset, OpenAPIToolset, EnvironmentToolset & Registry Resolvers.

Implements official Google ADK integrations:
- Skills (`google.adk.skills` + `google.adk.tools.skill_toolset.SkillToolset`):
  Supports both inline skill definitions (from `AgentModel.skills` JSONB) and
  filesystem-based `SKILL.md` directories (`load_skill_from_dir` / `load_skills_from_dir`)
  with path-traversal protection inside `Settings.skills_dir`.
- MCP (`google.adk.tools.mcp_tool.McpToolset`):
  Supports Streamable HTTP (`StreamableHTTPConnectionParams`), SSE (`SseConnectionParams`),
  and gated Stdio (`StdioConnectionParams`, disabled by default in multi-app mode
  unless `Settings.allow_stdio_mcp_servers=True`).
- OpenAPI (`google.adk.tools.openapi_tool.OpenAPIToolset`):
  Parses JSON/YAML OpenAPI specs into ADK `RestApiTool` instances with optional
  `auth_scheme`, `auth_credential`, `credential_key`, and SSRF protection
  (`allow_private_network_access=False` by default).
- Environment (`google.adk.tools.environment.EnvironmentToolset`):
  Supports gated `LocalEnvironment` and remote sandboxes (`E2BEnvironment`,
  `DaytonaEnvironment`, `OpenSandboxEnvironment`).
- Toolbox (`ToolboxToolset`) & AgentRegistry (`AgentRegistry`):
  Lazy-loaded optional integrations with clear diagnostics when extras are absent.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import inspect
import io
import ipaddress
import json
import logging
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import socket
import time
from typing import Any, Callable, Mapping, Optional, Sequence
from urllib.parse import urlparse
import uuid
import zipfile

from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.auth.auth_credential import AuthCredential
from google.adk.auth.auth_schemes import AuthScheme
from google.adk.code_executors import BaseCodeExecutor, BuiltInCodeExecutor, UnsafeLocalCodeExecutor
from google.adk.dependencies._mcp import SamplingCapability
from google.adk.models.llm_request import LlmRequest
from google.adk.skills import (
    SkillRegistry,
    list_skills_in_dir,
    load_skill_from_dir,
    load_skill_from_markdown,
    load_skills_from_dir,
    models as skill_models,
)
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.base_toolset import BaseToolset
from google.adk.tools.environment._environment_toolset import EnvironmentToolset
from google.adk.tools.load_artifacts_tool import as_safe_part_for_llm
from google.adk.tools.load_mcp_resource_tool import LoadMcpResourceTool
from google.adk.tools.mcp_tool import McpToolset
from google.adk.tools.mcp_tool.mcp_session_manager import (
    SseConnectionParams,
    StdioConnectionParams,
    StreamableHTTPConnectionParams,
)
from google.adk.tools.openapi_tool.openapi_spec_parser.openapi_toolset import OpenAPIToolset
from google.adk.tools.skill_toolset import (
    SkillDiscoveryMode,
    SkillLifecycleConfig,
    SkillLifecycleMode,
    SkillToolset,
)
from google.adk.tools._remote_mcp_server import RemoteMcpServer
from google.adk.tools.tool_context import ToolContext
from google.genai import types
from mcp import StdioServerParameters
from pydantic import TypeAdapter, ValidationError
from typing_extensions import override
import yaml

from saas_agent.agent_runtime.builtin_tools import (
    find_current_turn_function_response_parts,
    rewrite_request_function_response_status,
)
from saas_agent.agent_runtime.provider_tools import (
    is_openai_responses_provider,
    normalize_provider_tool_spec,
)
from saas_agent.config import Settings, get_settings
from saas_agent.domain.exceptions import DomainError, PermissionDeniedError

logger = logging.getLogger(__name__)
_AUTH_SCHEME_ADAPTER = TypeAdapter(AuthScheme)

_MCP_HEADER_PROVIDER_REGISTRY: dict[str, Callable[..., Any]] = {}
_MCP_PROGRESS_CALLBACK_REGISTRY: dict[str, Callable[..., Any]] = {}
_MCP_ELICITATION_CALLBACK_REGISTRY: dict[str, Callable[..., Any]] = {}
_MCP_SAMPLING_CALLBACK_REGISTRY: dict[str, Callable[..., Any]] = {}
_MCP_MESSAGE_HANDLER_REGISTRY: dict[str, Callable[..., Any]] = {}
_MCP_CONFIRMATION_PREDICATE_REGISTRY: dict[str, Callable[..., Any]] = {}


def register_mcp_header_provider(name: str, provider: Callable[..., Any]) -> None:
    """Register a named `McpToolset(header_provider=...)` callable."""
    _MCP_HEADER_PROVIDER_REGISTRY[str(name).strip().lower()] = provider


def register_mcp_progress_callback(name: str, callback: Callable[..., Any]) -> None:
    """Register a named `McpToolset(progress_callback=...)` callback or factory."""
    _MCP_PROGRESS_CALLBACK_REGISTRY[str(name).strip().lower()] = callback


def register_mcp_elicitation_callback(name: str, callback: Callable[..., Any]) -> None:
    """Register a named `McpToolset(elicitation_callback=...)` callback."""
    _MCP_ELICITATION_CALLBACK_REGISTRY[str(name).strip().lower()] = callback


def register_mcp_sampling_callback(name: str, callback: Callable[..., Any]) -> None:
    """Register a named `McpToolset(sampling_callback=...)` callback."""
    _MCP_SAMPLING_CALLBACK_REGISTRY[str(name).strip().lower()] = callback


def register_mcp_message_handler(name: str, handler: Callable[..., Any]) -> None:
    """Register a named `McpToolset(message_handler=...)` async handler."""
    _MCP_MESSAGE_HANDLER_REGISTRY[str(name).strip().lower()] = handler


def register_mcp_confirmation_predicate(name: str, predicate: Callable[..., Any]) -> None:
    """Register a named `McpToolset(require_confirmation=...)` callable predicate."""
    _MCP_CONFIRMATION_PREDICATE_REGISTRY[str(name).strip().lower()] = predicate


class SaasLoadMcpResourceTool(LoadMcpResourceTool):
    """Minimal compatibility subclass of ADK `LoadMcpResourceTool` using public APIs only.

    Prevents OpenAI / compatible models from entering a post-load re-invocation loop
    under ADK 2.15+ ``DYNAMIC_INSTRUCTION_ROUTING`` while preserving upstream
    ``run_async`` session history for subsequent conversation turns.
    """

    def __init__(
        self,
        mcp_toolset: McpToolset,
        *,
        name: Optional[str] = None,
    ) -> None:
        super().__init__(mcp_toolset=mcp_toolset)
        self.mcp_toolset = mcp_toolset
        if name and str(name).strip():
            self.name = str(name).strip()
        else:
            prefix = getattr(mcp_toolset, "tool_name_prefix", None)
            if prefix:
                self.name = f"{prefix}_load_mcp_resource" if not str(prefix).endswith("_") else f"{prefix}load_mcp_resource"

    @staticmethod
    def _convert_mcp_content(content: Any, resource_name: str) -> types.Part:
        text_val = getattr(content, "text", None)
        if text_val is not None:
            return types.Part.from_text(text=str(text_val))
        blob_val = getattr(content, "blob", None)
        if blob_val is not None:
            try:
                data = (
                    base64.b64decode(blob_val)
                    if isinstance(blob_val, (str, bytes))
                    else bytes(blob_val)
                )
                mime_type = (
                    getattr(content, "mimeType", None)
                    or getattr(content, "mime_type", None)
                    or "application/octet-stream"
                )
                return as_safe_part_for_llm(
                    types.Part.from_bytes(data=data, mime_type=str(mime_type)),
                    resource_name,
                )
            except Exception:
                return types.Part.from_text(
                    text=f"[Binary content for {resource_name} could not be decoded]"
                )
        return types.Part.from_text(
            text=f"[Unknown content type for {resource_name}]"
        )

    @override
    async def process_llm_request(
        self, *, tool_context: ToolContext, llm_request: LlmRequest
    ) -> None:
        await BaseTool.process_llm_request(
            self, tool_context=tool_context, llm_request=llm_request
        )

        resource_names: list[str] = []
        try:
            listed = await self.mcp_toolset.list_resources(
                readonly_context=tool_context
            )
            if listed:
                resource_names = list(listed)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning("Failed to list MCP resources: %s", exc)

        current_fr_parts = find_current_turn_function_response_parts(
            llm_request, self.name
        )

        if not current_fr_parts:
            if resource_names:
                inst_texts = [
                    f"""You have a list of MCP resources:
{json.dumps(resource_names)}

When the user asks questions about any of the resources, you should call the
`{self.name}` function to load the resource. Always call {self.name}
before answering questions related to the resources.
"""
                ]
                append_dyn = getattr(llm_request, "_append_dynamic_instructions", None)
                if callable(append_dyn):
                    append_dyn(inst_texts)
                else:
                    llm_request.append_instructions(inst_texts)
            return

        loaded_count = 0
        for part in current_fr_parts:
            fr = part.function_response
            if fr is None:
                continue
            response = fr.response or {}
            raw_requested = response.get("resource_names", [])
            if (
                isinstance(raw_requested, (str, bytes))
                or not isinstance(raw_requested, Sequence)
                or not all(isinstance(name, str) for name in raw_requested)
            ):
                logger.warning(
                    "Ignoring invalid resource_names in load_mcp_resource response."
                )
                continue

            for resource_name in raw_requested:
                try:
                    contents = await self.mcp_toolset.read_resource(
                        resource_name, readonly_context=tool_context
                    )
                    for content in contents:
                        part_item = self._convert_mcp_content(content, resource_name)
                        resource_msg = types.Content(
                            role="user",
                            parts=[
                                types.Part.from_text(
                                    text=f"Resource {resource_name} is:"
                                ),
                                part_item,
                            ],
                        )
                        insert_transient = getattr(
                            llm_request, "_insert_transient_user_content", None
                        )
                        if callable(insert_transient):
                            insert_transient([resource_msg])
                        else:
                            llm_request.contents.append(resource_msg)
                        loaded_count += 1
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    logger.warning(
                        "Failed to read MCP resource '%s': %s", resource_name, exc
                    )
                    continue

        if loaded_count > 0:
            status_text = (
                "resource contents are attached in the user message below for this "
                f"request. read them directly and answer the user without calling "
                f"{self.name} again in this turn."
            )
        elif resource_names:
            status_text = (
                "none of the requested resources were loaded. "
                f"available resources: {json.dumps(resource_names)}."
            )
        else:
            status_text = "no MCP resources are available from this server."

        rewrite_request_function_response_status(current_fr_parts, status_text)


class SaasMcpToolset(McpToolset):
    """`McpToolset` adapter replacing `LoadMcpResourceTool` with `SaasLoadMcpResourceTool` and per-tool confirmation."""

    def __init__(
        self,
        *args: Any,
        confirm_tool_names: Optional[frozenset[str]] = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._confirm_tool_names: frozenset[str] = confirm_tool_names or frozenset()

    @override
    async def get_tools(
        self, readonly_context: Optional[ReadonlyContext] = None
    ) -> list[BaseTool]:
        tools = await super().get_tools(readonly_context=readonly_context)
        prefix = getattr(self, "tool_name_prefix", None)
        prefix_str = f"{prefix}_" if prefix and not str(prefix).endswith("_") else (str(prefix) if prefix else "")
        out: list[BaseTool] = []
        for tool in tools:
            if isinstance(tool, LoadMcpResourceTool):
                out.append(SaasLoadMcpResourceTool(mcp_toolset=self, name=getattr(tool, "name", None)))
                continue
            if self._confirm_tool_names:
                t_name = str(getattr(tool, "name", "") or "")
                unprefixed = t_name[len(prefix_str) :] if prefix_str and t_name.startswith(prefix_str) else t_name
                if t_name in self._confirm_tool_names or unprefixed in self._confirm_tool_names:
                    cloned = copy.copy(tool)
                    cloned._require_confirmation = True  # type: ignore[attr-defined]
                    out.append(cloned)
                    continue
            out.append(tool)
        return out


class _PooledMcpToolset(SaasMcpToolset):
    """Cached `SaasMcpToolset` whose MCP sessions/caches survive per-run `Runner.close()`.

    Explicitly calling `await toolset.force_close()` closes the underlying
    `MCPSessionManager` and tool-list cache on cache eviction or app shutdown.
    """

    async def close(self) -> None:
        return None

    async def force_close(self) -> None:
        await super().close()


def normalize_skill_name(raw_name: str) -> str:
    """Normalize a skill name to ADK-compliant lowercase kebab-case (`^[a-z0-9]+(-[a-z0-9]+)*$`)."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", raw_name.strip().lower()).strip("-")
    if not cleaned:
        return "custom-skill"
    return cleaned[:64].strip("-") or "custom-skill"


def _resolve_safe_skill_dir(raw_path: str, base_skills_dir: Optional[Path]) -> Path:
    """Resolve a skill directory path strictly inside `base_skills_dir`."""
    if base_skills_dir is None:
        raise PermissionDeniedError(
            "Directory-based skills require SAAS_AGENT_SKILLS_DIR to be configured"
        )
    base_resolved = base_skills_dir.resolve()
    candidate_input = Path(raw_path)
    target = (
        candidate_input.resolve()
        if candidate_input.is_absolute()
        else (base_resolved / candidate_input).resolve()
    )
    if not target.is_relative_to(base_resolved):
        raise PermissionDeniedError(
            f"Skill directory '{raw_path}' escapes configured skills_dir"
        )
    if not target.is_dir():
        raise DomainError(f"Skill directory does not exist: '{raw_path}'")
    return target


def _parse_auth_scheme_and_credential(
    spec: dict[str, Any],
) -> tuple[Optional[AuthScheme], Optional[AuthCredential]]:
    raw_scheme = spec.get("auth_scheme")
    auth_scheme = (
        _AUTH_SCHEME_ADAPTER.validate_python(raw_scheme)
        if isinstance(raw_scheme, dict)
        else raw_scheme
    )
    raw_cred = spec.get("auth_credential")
    auth_credential = (
        AuthCredential.model_validate(raw_cred)
        if isinstance(raw_cred, dict)
        else raw_cred
    )
    return auth_scheme, auth_credential


def _build_skill_resources(skill_spec: dict[str, Any]) -> skill_models.Resources:
    raw_resources = skill_spec.get("resources") or {}
    raw_scripts = raw_resources.get("scripts") or {}
    scripts = {
        str(k): v if isinstance(v, skill_models.Script) else skill_models.Script(src=str(v))
        for k, v in raw_scripts.items()
    }
    return skill_models.Resources(
        references=dict(raw_resources.get("references") or {}),
        assets=dict(raw_resources.get("assets") or {}),
        scripts=scripts,
    )


_BUILTIN_SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:[-_][a-z0-9]+)*$")


def list_builtin_skills(skills_dir: Optional[Path]) -> list[dict[str, Any]]:
    """List valid platform-hosted builtin skills without exposing any filesystem paths."""
    if skills_dir is None:
        return []
    base = skills_dir.resolve()
    if not base.is_dir():
        return []

    catalog = list_skills_in_dir(base)
    results: list[dict[str, Any]] = []
    for skill_id in sorted(catalog.keys()):
        if not _BUILTIN_SKILL_NAME_RE.match(skill_id):
            continue
        target = (base / skill_id).resolve()
        if not target.is_relative_to(base) or not target.is_dir():
            continue
        try:
            skill_obj = load_skill_from_dir(target)
        except Exception as exc:
            logger.warning("Skipping unreadable builtin skill '%s': %s", skill_id, exc)
            continue
        fm = skill_obj.frontmatter
        res = skill_obj.resources
        scripts = sorted(res.list_scripts())
        results.append(
            {
                "name": skill_obj.name,
                "description": skill_obj.description,
                "license": fm.license,
                "compatibility": fm.compatibility,
                "allowed_tools": fm.allowed_tools,
                "references": sorted(res.list_references()),
                "assets": sorted(res.list_assets()),
                "scripts": scripts,
                "has_scripts": bool(scripts),
            }
        )
    return results


def load_builtin_skill_by_name(
    builtin_name: str,
    skills_dir: Optional[Path],
) -> skill_models.Skill:
    """Safely load a whitelisted platform builtin skill by name."""
    clean_name = (builtin_name or "").strip()
    if not clean_name or not _BUILTIN_SKILL_NAME_RE.match(clean_name):
        raise PermissionDeniedError(
            f"Invalid platform builtin skill name: '{builtin_name}'"
        )
    if skills_dir is None:
        raise DomainError(
            "Platform builtin skills require SAAS_AGENT_SKILLS_DIR to be configured"
        )
    base = skills_dir.resolve()
    if not base.is_dir():
        raise DomainError("Configured platform skills_dir does not exist")

    catalog = list_skills_in_dir(base)
    if clean_name not in catalog:
        raise DomainError(f"Unknown platform builtin skill '{clean_name}'")

    target = (base / clean_name).resolve()
    if not target.is_relative_to(base) or not target.is_dir():
        raise PermissionDeniedError(
            f"Platform builtin skill '{clean_name}' escapes configured skills_dir"
        )
    return load_skill_from_dir(target)


def export_builtin_skill_for_copy(
    builtin_name: str,
    skills_dir: Optional[Path],
) -> dict[str, Any]:
    """Export a platform builtin skill into a `SkillParseResponse`-compatible editable payload."""
    skill_obj = load_builtin_skill_by_name(builtin_name, skills_dir)
    base = skills_dir.resolve()  # type: ignore[union-attr]
    target = (base / builtin_name.strip()).resolve()

    skill_md_text = ""
    for manifest_name in _SKILL_MANIFEST_NAMES:
        manifest_path = target / manifest_name
        if manifest_path.is_file():
            skill_md_text = manifest_path.read_text(encoding="utf-8")
            break
    if not skill_md_text:
        raise DomainError(f"SKILL.md not found for builtin skill '{builtin_name}'")

    skipped_binary_assets: list[str] = []
    warnings: list[str] = []

    def _extract_text_map(
        raw_map: Mapping[str, str | bytes],
        prefix: str,
    ) -> dict[str, str]:
        out: dict[str, str] = {}
        for rel_path, content in raw_map.items():
            if isinstance(content, bytes):
                try:
                    out[rel_path] = content.decode("utf-8")
                except UnicodeDecodeError:
                    skipped_binary_assets.append(f"{prefix}/{rel_path}")
            else:
                out[rel_path] = str(content)
        return out

    references = _extract_text_map(skill_obj.resources.references, "references")
    assets = _extract_text_map(skill_obj.resources.assets, "assets")
    scripts = {k: str(v.src) for k, v in skill_obj.resources.scripts.items()}

    if skipped_binary_assets:
        warnings.append(
            f"已跳过 {len(skipped_binary_assets)} 个非 UTF-8 二进制资源文件"
            "（当前版本暂仅内联保存文本资源）。"
        )
    if scripts:
        warnings.append(
            f"检测到 {len(scripts)} 个脚本文件（scripts/）：脚本仅在 Agent 开启隔离沙箱"
            "（skill_environment）时才会执行，否则仅作为只读内容展示。"
        )

    config: dict[str, Any] = {
        "source": "markdown",
        "markdown": skill_md_text,
    }
    resources_dict: dict[str, Any] = {}
    if references:
        resources_dict["references"] = references
    if assets:
        resources_dict["assets"] = assets
    if scripts:
        resources_dict["scripts"] = scripts
    if resources_dict:
        config["resources"] = resources_dict

    fm = skill_obj.frontmatter
    return {
        "name": skill_obj.name,
        "suggested_slug": normalize_skill_name(skill_obj.name),
        "description": skill_obj.description,
        "instructions": skill_obj.instructions,
        "license": fm.license,
        "compatibility": fm.compatibility,
        "allowed_tools": fm.allowed_tools,
        "metadata": dict(fm.metadata or {}),
        "references": sorted(references.keys()),
        "assets": sorted(assets.keys()),
        "scripts": sorted(scripts.keys()),
        "has_scripts": bool(scripts),
        "skipped_binary_assets": skipped_binary_assets,
        "warnings": warnings,
        "config": config,
    }


def build_adk_skill_from_spec(
    skill_spec: dict[str, Any],
    *,
    skills_dir: Optional[Path] = None,
) -> list[skill_models.Skill]:
    """Convert an app skill specification dict into one or more native ADK `Skill` objects."""
    source = str(skill_spec.get("source", "")).strip().lower()
    if source == "builtin_skill":
        builtin_name = str(skill_spec.get("builtin_name") or "").strip()
        return [load_builtin_skill_by_name(builtin_name, skills_dir)]
    dir_ref = skill_spec.get("path") or skill_spec.get("dir") or skill_spec.get("skill_dir")

    if source == "skills_dir" and not dir_ref:
        if skills_dir is None:
            raise PermissionDeniedError(
                "Directory-based skills require SAAS_AGENT_SKILLS_DIR to be configured"
            )
        base_resolved = skills_dir.resolve()
        if not base_resolved.is_dir():
            raise DomainError(f"Configured skills_dir does not exist: '{skills_dir}'")
        loaded = load_skills_from_dir(base_resolved)
        return list(loaded.values()) if isinstance(loaded, dict) else list(loaded)

    if dir_ref or source == "directory":
        if not dir_ref:
            dir_ref = str(skill_spec.get("name", "")).strip()
        target_dir = _resolve_safe_skill_dir(str(dir_ref), skills_dir)
        return [load_skill_from_dir(target_dir)]

    raw_markdown = skill_spec.get("markdown") or skill_spec.get("skill_markdown")
    if raw_markdown is not None or source == "markdown":
        if not isinstance(raw_markdown, str) or not raw_markdown.strip():
            raise DomainError(
                "Markdown skill requires non-empty 'markdown' (or 'skill_markdown') text"
            )
        resources = _build_skill_resources(skill_spec) if skill_spec.get("resources") else None
        try:
            skill_obj = load_skill_from_markdown(raw_markdown, resources=resources)
        except ValueError as exc:
            raise DomainError(f"Invalid SKILL.md markdown: {exc}") from exc
        meta = dict(skill_obj.frontmatter.metadata or {})
        if "adk_inject_state" in meta:
            meta.pop("adk_inject_state", None)
            skill_obj = skill_obj.model_copy(
                update={
                    "frontmatter": skill_obj.frontmatter.model_copy(
                        update={"metadata": meta}
                    )
                }
            )
        return [skill_obj]

    raw_name = str(skill_spec.get("name", "custom-skill")).strip()
    norm_name = normalize_skill_name(raw_name)
    description = str(
        skill_spec.get("description") or f"Specialized skill {raw_name}"
    ).strip()[:1024]
    instructions = str(skill_spec.get("instructions") or "").strip()
    if not instructions:
        instructions = f"Follow the instructions for skill '{norm_name}': {description}"

    metadata = dict(skill_spec.get("metadata") or {})
    metadata.pop("adk_inject_state", None)
    if raw_name and raw_name != norm_name:
        metadata.setdefault("display_name", raw_name)

    frontmatter = skill_models.Frontmatter(
        name=norm_name,
        description=description,
        license=skill_spec.get("license"),
        compatibility=skill_spec.get("compatibility"),
        allowed_tools=skill_spec.get("allowed_tools") or skill_spec.get("allowed-tools"),
        metadata=metadata,
    )

    resources = _build_skill_resources(skill_spec)

    return [
        skill_models.Skill(
            frontmatter=frontmatter,
            instructions=instructions,
            resources=resources,
        )
    ]


SKILL_ARCHIVE_MAX_ENTRIES = 200
SKILL_ARCHIVE_MAX_UNCOMPRESSED_BYTES = 10 * 1024 * 1024  # 10 MiB
_ZIP_READ_CHUNK_BYTES = 64 * 1024
_SKILL_MANIFEST_NAMES = ("SKILL.md", "skill.md")


def _validate_skill_archive_rel_path(path: str) -> str:
    """Validate and normalize a relative POSIX path inside a skill archive."""
    if "\x00" in path:
        raise DomainError(f"压缩包内包含非法空字节路径: {path!r}")
    posix_str = path.replace("\\", "/")
    p = PurePosixPath(posix_str)
    wp = PureWindowsPath(path)
    normalized = p.as_posix()
    if (
        not normalized
        or normalized == "."
        or p.is_absolute()
        or ".." in p.parts
        or wp.is_absolute()
        or bool(wp.drive)
        or PureWindowsPath(normalized).is_absolute()
        or bool(PureWindowsPath(normalized).drive)
    ):
        raise DomainError(f"压缩包内包含不安全路径: {path!r}")
    return normalized


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    """Return True if a ZipInfo entry represents a POSIX symbolic link."""
    return ((info.external_attr >> 16) & 0o170000) == 0o120000


def _read_zip_member_bounded(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    remaining_budget: int,
) -> tuple[bytes, int]:
    """Read a zip entry in fixed chunks while enforcing an uncompressed byte budget."""
    chunks: list[bytes] = []
    try:
        with zf.open(info) as f:
            while True:
                chunk = f.read(_ZIP_READ_CHUNK_BYTES)
                if not chunk:
                    break
                remaining_budget -= len(chunk)
                if remaining_budget < 0:
                    raise DomainError(
                        "技能压缩包解压后超过大小限制 "
                        f"({SKILL_ARCHIVE_MAX_UNCOMPRESSED_BYTES} bytes)"
                    )
                chunks.append(chunk)
    except zipfile.BadZipFile as exc:
        raise DomainError(f"技能压缩包格式损坏: {exc}") from exc
    return b"".join(chunks), remaining_budget


def parse_skill_archive_bytes(
    raw_bytes: bytes,
    *,
    filename: str = "SKILL.md",
    max_entries: int = SKILL_ARCHIVE_MAX_ENTRIES,
    max_uncompressed_bytes: int = SKILL_ARCHIVE_MAX_UNCOMPRESSED_BYTES,
) -> dict[str, Any]:
    """Parse and validate a developer-uploaded `SKILL.md` or `.zip` Agent Skill package.

    Uses stdlib `zipfile` + public Google ADK `load_skill_from_markdown` and
    `google.adk.skills.models` APIs without touching host filesystem paths.
    """
    if not raw_bytes:
        raise DomainError("上传的 Skill 文件不能为空")

    warnings: list[str] = []
    skipped_binary_assets: list[str] = []
    lower_name = (filename or "SKILL.md").lower()
    is_zip = lower_name.endswith(".zip") or zipfile.is_zipfile(io.BytesIO(raw_bytes))

    if is_zip:
        try:
            archive = zipfile.ZipFile(io.BytesIO(raw_bytes))
        except zipfile.BadZipFile as exc:
            raise DomainError(f"无效的 .zip 技能压缩包: {exc}") from exc

        with archive as zf:
            infos = zf.infolist()
            if len(infos) > max_entries:
                raise DomainError(
                    f"压缩包内文件数量过多 ({len(infos)} > {max_entries})"
                )
            declared_size = sum(max(0, info.file_size) for info in infos)
            if declared_size > max_uncompressed_bytes:
                raise DomainError(
                    f"压缩包解压后大小超过限制 ({declared_size} > {max_uncompressed_bytes} bytes)"
                )

            valid_files: list[tuple[str, zipfile.ZipInfo]] = []
            seen_paths: set[str] = set()
            for info in infos:
                raw_member = info.filename
                if "\x00" in raw_member:
                    raise DomainError(f"压缩包内包含非法空字节路径: {raw_member!r}")
                posix_raw = raw_member.replace("\\", "/")
                parts = PurePosixPath(posix_raw).parts
                if (
                    "__MACOSX" in parts
                    or "__pycache__" in parts
                    or (parts and parts[-1] == ".DS_Store")
                ):
                    continue
                if info.is_dir():
                    if PurePosixPath(posix_raw).as_posix() != ".":
                        _validate_skill_archive_rel_path(raw_member)
                    continue
                if _is_zip_symlink(info):
                    raise DomainError(f"压缩包不允许包含符号链接: {raw_member!r}")
                norm_path = _validate_skill_archive_rel_path(raw_member)
                if norm_path in seen_paths:
                    raise DomainError(f"压缩包内存在重复路径: {norm_path!r}")
                seen_paths.add(norm_path)
                valid_files.append((norm_path, info))

            # Locate SKILL.md at root or inside a single top-level directory.
            manifest_candidates: list[tuple[str, str, zipfile.ZipInfo]] = []
            for norm_path, info in valid_files:
                parts = PurePosixPath(norm_path).parts
                if len(parts) == 1 and parts[0] in _SKILL_MANIFEST_NAMES:
                    manifest_candidates.append(("", norm_path, info))
                elif len(parts) == 2 and parts[1] in _SKILL_MANIFEST_NAMES:
                    manifest_candidates.append((f"{parts[0]}/", norm_path, info))

            if not manifest_candidates:
                raise DomainError(
                    "压缩包中未找到 SKILL.md（请放在根目录或单层技能文件夹下）"
                )
            if len(manifest_candidates) > 1:
                raise DomainError(
                    "单个压缩包仅支持包含一个 Skill（检测到多个 SKILL.md）"
                )

            root_prefix, _manifest_path, manifest_info = manifest_candidates[0]
            remaining_budget = max_uncompressed_bytes
            manifest_bytes, remaining_budget = _read_zip_member_bounded(
                zf, manifest_info, remaining_budget
            )
            try:
                skill_md_text = manifest_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise DomainError("SKILL.md 必须是 UTF-8 编码文本") from exc

            references: dict[str, str] = {}
            assets: dict[str, str] = {}
            scripts: dict[str, str] = {}

            for norm_path, info in valid_files:
                if root_prefix:
                    if not norm_path.startswith(root_prefix):
                        continue
                    rel_to_root = norm_path[len(root_prefix):]
                else:
                    rel_to_root = norm_path

                target_bucket: Optional[dict[str, str]] = None
                inner_path: Optional[str] = None
                if rel_to_root.startswith("references/"):
                    target_bucket = references
                    inner_path = rel_to_root[len("references/"):]
                elif rel_to_root.startswith("assets/"):
                    target_bucket = assets
                    inner_path = rel_to_root[len("assets/"):]
                elif rel_to_root.startswith("scripts/"):
                    target_bucket = scripts
                    inner_path = rel_to_root[len("scripts/"):]

                if target_bucket is None or not inner_path:
                    continue

                data, remaining_budget = _read_zip_member_bounded(
                    zf, info, remaining_budget
                )
                try:
                    target_bucket[inner_path] = data.decode("utf-8")
                except UnicodeDecodeError:
                    skipped_binary_assets.append(rel_to_root)

        if skipped_binary_assets:
            warnings.append(
                f"已跳过 {len(skipped_binary_assets)} 个非 UTF-8 二进制资源文件"
                "（当前版本暂仅内联保存文本资源）。"
            )

        resources_obj = skill_models.Resources(
            references=references,
            assets=assets,
            scripts={k: skill_models.Script(src=v) for k, v in scripts.items()},
        )
        try:
            skill_obj = load_skill_from_markdown(skill_md_text, resources=resources_obj)
        except (ValueError, ValidationError) as exc:
            raise DomainError(f"Invalid SKILL.md markdown: {exc}") from exc

        if scripts:
            warnings.append(
                f"检测到 {len(scripts)} 个脚本文件（scripts/）：脚本仅在 Agent 开启隔离沙箱"
                "（skill_environment）时才会执行，否则仅作为只读内容展示。"
            )

        config: dict[str, Any] = {
            "source": "markdown",
            "markdown": skill_md_text,
        }
        resources_dict: dict[str, Any] = {}
        if references:
            resources_dict["references"] = references
        if assets:
            resources_dict["assets"] = assets
        if scripts:
            resources_dict["scripts"] = scripts
        if resources_dict:
            config["resources"] = resources_dict
    else:
        if len(raw_bytes) > max_uncompressed_bytes:
            raise DomainError(
                f"SKILL.md 文件超过大小限制 ({len(raw_bytes)} > {max_uncompressed_bytes} bytes)"
            )
        try:
            skill_md_text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DomainError("请上传 UTF-8 编码的 SKILL.md 或 .zip 技能压缩包") from exc

        try:
            skill_obj = load_skill_from_markdown(skill_md_text)
        except (ValueError, ValidationError) as exc:
            raise DomainError(f"Invalid SKILL.md markdown: {exc}") from exc

        references = {}
        assets = {}
        scripts = {}
        config = {
            "source": "markdown",
            "markdown": skill_md_text,
        }

    fm = skill_obj.frontmatter
    return {
        "name": skill_obj.name,
        "suggested_slug": normalize_skill_name(skill_obj.name),
        "description": skill_obj.description,
        "instructions": skill_obj.instructions,
        "license": fm.license,
        "compatibility": fm.compatibility,
        "allowed_tools": fm.allowed_tools,
        "metadata": dict(fm.metadata or {}),
        "references": sorted(references.keys()),
        "assets": sorted(assets.keys()),
        "scripts": sorted(scripts.keys()),
        "has_scripts": bool(scripts),
        "skipped_binary_assets": skipped_binary_assets,
        "warnings": warnings,
        "config": config,
    }


def validate_tenant_skill_spec(
    skill_spec: dict[str, Any],
    *,
    skills_dir: Optional[Path] = None,
) -> skill_models.Skill:
    """Validate a tenant-supplied skill config and block host-filesystem escapes."""
    if not isinstance(skill_spec, dict):
        raise DomainError("Skill config must be a JSON object")

    source = str(skill_spec.get("source") or "").strip().lower()
    if source in ("directory", "skills_dir") or any(
        bool(skill_spec.get(k)) for k in ("path", "dir", "skill_dir")
    ):
        raise PermissionDeniedError(
            "Directory-based skills are not permitted in multi-tenant tool registry; "
            "upload SKILL.md/.zip, pick a platform builtin skill, or provide inline markdown instead."
        )

    if source == "builtin_skill":
        builtin_name = str(skill_spec.get("builtin_name") or "").strip()
        if not builtin_name:
            raise DomainError("Builtin skill reference requires non-empty 'builtin_name'")
        return load_builtin_skill_by_name(builtin_name, skills_dir)

    has_markdown = bool(skill_spec.get("markdown") or skill_spec.get("skill_markdown"))
    if not has_markdown and source != "markdown":
        raw_name = str(skill_spec.get("name") or "").strip()
        raw_desc = str(skill_spec.get("description") or "").strip()
        raw_inst = str(skill_spec.get("instructions") or "").strip()
        if not raw_name:
            raise DomainError("Inline skill requires non-empty 'name' or 'markdown'")
        if not raw_desc and not raw_inst:
            raise DomainError(
                "Inline skill requires non-empty 'instructions' or 'description'"
            )

    try:
        built = build_adk_skill_from_spec(skill_spec, skills_dir=None)
    except (ValueError, ValidationError) as exc:
        raise DomainError(f"Invalid skill specification: {exc}") from exc

    if not built:
        raise DomainError("Skill specification produced no valid ADK Skill")
    # Check raw frontmatter metadata before defense-in-depth stripping in build_adk_skill_from_spec.
    raw_meta = skill_spec.get("metadata")
    if isinstance(raw_meta, dict) and raw_meta.get("adk_inject_state"):
        raise PermissionDeniedError(
            "Skill frontmatter metadata 'adk_inject_state' is not permitted in multi-tenant skills"
        )
    raw_md = skill_spec.get("markdown") or skill_spec.get("skill_markdown")
    if isinstance(raw_md, str) and raw_md.strip():
        try:
            parsed_raw = load_skill_from_markdown(raw_md)
        except (ValueError, ValidationError):
            parsed_raw = None
        if parsed_raw is not None and (parsed_raw.frontmatter.metadata or {}).get(
            "adk_inject_state"
        ):
            raise PermissionDeniedError(
                "Skill frontmatter metadata 'adk_inject_state' is not permitted in multi-tenant skills"
            )
    return built[0]


async def validate_and_parse_openapi_spec(
    config: dict[str, Any],
    *,
    allow_private: bool,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Parse an OpenAPI config, enforce SSRF on server URLs, and return `(parsed_dict, tools)`."""
    if not isinstance(config, dict):
        raise DomainError("OpenAPI config must be a JSON object")

    spec_dict = config.get("spec_dict")
    spec_str = config.get("spec_str")
    spec_str_type = str(config.get("spec_str_type") or "json").strip().lower()
    if spec_str_type not in ("json", "yaml"):
        raise DomainError(f"Unsupported OpenAPI spec_str_type: '{spec_str_type}'")

    parsed_dict: Optional[dict[str, Any]] = None
    if isinstance(spec_dict, dict):
        parsed_dict = spec_dict
    elif isinstance(spec_str, str) and spec_str.strip():
        try:
            loaded = (
                yaml.safe_load(spec_str)
                if spec_str_type == "yaml"
                else json.loads(spec_str)
            )
        except Exception as exc:
            raise DomainError(f"OpenAPI 规格解析失败 ({spec_str_type}): {exc}") from exc
        if not isinstance(loaded, dict):
            raise DomainError("OpenAPI 规格必须是 JSON/YAML 对象")
        parsed_dict = loaded
    else:
        raise DomainError("OpenAPI config requires 'spec_dict' or non-empty 'spec_str'")

    servers = parsed_dict.get("servers") or []
    if isinstance(servers, list):
        for srv in servers:
            if isinstance(srv, dict) and srv.get("url"):
                await async_validate_remote_url(
                    str(srv["url"]), allow_private=allow_private
                )

    try:
        toolset = build_openapi_toolset(config, allow_private_urls=allow_private)
        tools = await toolset.get_tools()
    except (PermissionDeniedError, DomainError):
        raise
    except Exception as exc:
        raise DomainError(f"OpenAPI 规格校验失败: {exc}") from exc

    if not tools:
        raise DomainError("OpenAPI 规格中未解析到任何可用接口（paths 为空或无效）")

    return parsed_dict, [
        {
            "name": str(getattr(t, "name", "")),
            "description": str(getattr(t, "description", "") or ""),
        }
        for t in tools
    ]


def resolve_code_executor(
    settings: Optional[Settings] = None,
    requested_executor: Optional[str | dict[str, Any]] = None,
    *,
    require_skill_flag: bool = True,
) -> Optional[BaseCodeExecutor]:
    """Resolve an ADK `BaseCodeExecutor` (`built_in`, `unsafe_local`, `container`)."""
    cfg = settings or get_settings()
    if isinstance(requested_executor, dict):
        mode = str(requested_executor.get("type") or requested_executor.get("mode") or "none").strip().lower()
        exec_cfg = requested_executor
    else:
        mode = str(requested_executor or (cfg.skill_code_executor if require_skill_flag else "none")).strip().lower()
        exec_cfg = {}

    if mode in ("none", "", "disabled", "provider_built_in"):
        return None
    if mode == "built_in":
        return BuiltInCodeExecutor()
    if mode == "unsafe_local":
        if not cfg.allow_skill_script_execution:
            if require_skill_flag:
                return None
            raise PermissionDeniedError(
                "UnsafeLocalCodeExecutor requires SAAS_AGENT_ALLOW_SKILL_SCRIPT_EXECUTION=true"
            )
        return UnsafeLocalCodeExecutor()
    if mode == "container":
        if not cfg.allow_container_code_executor:
            raise PermissionDeniedError(
                "ContainerCodeExecutor requires SAAS_AGENT_ALLOW_CONTAINER_CODE_EXECUTOR=true"
            )
        try:
            from google.adk.code_executors import ContainerCodeExecutor
        except ImportError as exc:
            raise DomainError(
                "ContainerCodeExecutor requires optional dependency 'docker'."
            ) from exc
        kwargs: dict[str, Any] = {}
        if exec_cfg.get("image"):
            kwargs["image"] = str(exec_cfg["image"])
        if exec_cfg.get("base_url"):
            kwargs["base_url"] = str(exec_cfg["base_url"])
        return ContainerCodeExecutor(**kwargs)
    raise DomainError(f"Unsupported code_executor mode: '{mode}'")


def resolve_skill_code_executor(
    settings: Optional[Settings] = None,
    requested_executor: Optional[str] = None,
) -> Optional[BaseCodeExecutor]:
    """Resolve an ADK `BaseCodeExecutor` for `SkillToolset` when script execution is permitted."""
    cfg = settings or get_settings()
    if not cfg.allow_skill_script_execution:
        return None
    return resolve_code_executor(
        cfg,
        requested_executor=requested_executor,
        require_skill_flag=True,
    )


def _resolve_skill_discovery_mode(
    mode: SkillDiscoveryMode | str | None,
) -> SkillDiscoveryMode:
    if isinstance(mode, SkillDiscoveryMode):
        return mode
    if isinstance(mode, str) and mode.strip().lower() == "eager":
        return SkillDiscoveryMode.EAGER
    return SkillDiscoveryMode.LAZY


def _resolve_skill_lifecycle_config(raw: Any) -> Optional[SkillLifecycleConfig]:
    if raw is None:
        return None
    if isinstance(raw, SkillLifecycleConfig):
        return raw
    if not isinstance(raw, dict):
        return None
    mode_map = {
        "persistent": SkillLifecycleMode.PERSISTENT,
        "bounded": SkillLifecycleMode.BOUNDED,
        "ephemeral": SkillLifecycleMode.EPHEMERAL,
    }
    raw_default = str(raw.get("default_mode") or "persistent").strip().lower()
    default_mode = mode_map.get(raw_default, SkillLifecycleMode.PERSISTENT)
    raw_overrides = raw.get("skill_overrides") or {}
    overrides = (
        {
            str(k): mode_map.get(str(v).strip().lower(), SkillLifecycleMode.PERSISTENT)
            for k, v in raw_overrides.items()
        }
        if isinstance(raw_overrides, dict)
        else {}
    )
    kwargs: dict[str, Any] = {
        "enabled": bool(raw.get("enabled", True)),
        "default_mode": default_mode,
        "skill_overrides": overrides,
        "revalidate_skills": bool(raw.get("revalidate_skills", False)),
    }
    if raw.get("max_active_skills") is not None:
        kwargs["max_active_skills"] = int(raw["max_active_skills"])
    return SkillLifecycleConfig(**kwargs)


_ASCII_TOKEN_RE = re.compile(r"[a-z0-9_-]+")
_CJK_BLOCK_RE = re.compile(r"[\u4e00-\u9fff]+")


def _tokenize_skill_query(text: str) -> list[str]:
    """Tokenize mixed English/Chinese skill search queries without external embeddings."""
    lowered = (text or "").lower().strip()
    if not lowered:
        return []
    tokens: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        if tok and tok not in seen:
            seen.add(tok)
            tokens.append(tok)

    for m in _ASCII_TOKEN_RE.finditer(lowered):
        word = m.group(0)
        _add(word)
        for sub in re.split(r"[-_]+", word):
            if len(sub) >= 2:
                _add(sub)

    for m in _CJK_BLOCK_RE.finditer(lowered):
        block = m.group(0)
        _add(block)
        if len(block) >= 2:
            for i in range(len(block) - 1):
                _add(block[i : i + 2])
    return tokens


class AppPostgresSkillRegistry(SkillRegistry):
    """Per-app RLS-isolated ADK `SkillRegistry` backed by PostgreSQL `tool_registrations`.

    Allows agents in skill-heavy apps to dynamically discover and load skills on demand
    via ADK's native `search_skills` and `load_skill` tools without manually binding every
    skill to the agent.
    """

    def __init__(
        self,
        *,
        app_id: uuid.UUID,
        db_manager: Any,
        settings: Optional[Settings] = None,
        max_results: int = 8,
        include_builtin_skills: bool = False,
        cache_ttl_seconds: float = 30.0,
    ) -> None:
        self._app_id = app_id
        self._db_manager = db_manager
        self._settings = settings or get_settings()
        self._max_results = max(1, min(int(max_results), 50))
        self._include_builtin_skills = bool(include_builtin_skills)
        self._cache_ttl_seconds = max(0.0, float(cache_ttl_seconds))
        self._cached_entries: Optional[list[tuple[str, skill_models.Skill]]] = None
        self._cache_expires_at: float = 0.0

    def invalidate(self) -> None:
        """Clear cached app skill entries so the next query reloads from PostgreSQL."""
        self._cached_entries = None
        self._cache_expires_at = 0.0

    @override
    def search_tool_description(self) -> str:
        scope = (
            "this application's registered Skill library and platform built-in skills"
            if self._include_builtin_skills
            else "this application's registered Skill library"
        )
        return (
            f"Search {scope} by keyword or task description. "
            "Returns matching skill names and descriptions so you can activate the best "
            "candidate using `load_skill`."
        )

    async def _load_app_skill_entries(self) -> list[tuple[str, skill_models.Skill]]:
        if (
            self._cache_ttl_seconds > 0.0
            and self._cached_entries is not None
            and time.monotonic() < self._cache_expires_at
        ):
            return list(self._cached_entries)

        from saas_agent.domain.repositories import ToolRepository

        base_skills_dir = (
            Path(self._settings.skills_dir) if self._settings.skills_dir else None
        )
        entries: list[tuple[str, skill_models.Skill]] = []
        seen_names: set[str] = set()

        async with self._db_manager.session(app_id=self._app_id) as db_session:
            rows = await ToolRepository(db_session).list_tools(
                self._app_id,
                kind="skill",
                is_enabled=True,
            )
            for row in rows:
                spec = {"name": row.slug, **(row.config or {})}
                try:
                    built = build_adk_skill_from_spec(spec, skills_dir=base_skills_dir)
                except Exception as exc:
                    logger.warning(
                        "Skipping invalid skill '%s' (app=%s) in AppPostgresSkillRegistry: %s",
                        row.slug,
                        self._app_id,
                        exc,
                    )
                    continue
                for skill_obj in built:
                    entries.append((row.slug, skill_obj))
                    seen_names.add(skill_obj.name)

        if self._include_builtin_skills and base_skills_dir is not None:
            base = base_skills_dir.resolve()
            if base.is_dir():
                for skill_id in sorted(list_skills_in_dir(base).keys()):
                    if skill_id in seen_names or not _BUILTIN_SKILL_NAME_RE.match(skill_id):
                        continue
                    try:
                        skill_obj = load_builtin_skill_by_name(skill_id, base_skills_dir)
                    except Exception as exc:
                        logger.warning(
                            "Skipping unreadable builtin skill '%s' in AppPostgresSkillRegistry: %s",
                            skill_id,
                            exc,
                        )
                        continue
                    if skill_obj.name not in seen_names:
                        entries.append((skill_obj.name, skill_obj))
                        seen_names.add(skill_obj.name)

        if self._cache_ttl_seconds > 0.0:
            self._cached_entries = list(entries)
            self._cache_expires_at = time.monotonic() + self._cache_ttl_seconds
        return entries

    @override
    async def search_skills(self, *, query: str) -> list[skill_models.Frontmatter]:
        entries = await self._load_app_skill_entries()
        if not entries:
            return []

        raw_q = (query or "").strip().lower()
        if not raw_q or raw_q in ("*", "all"):
            entries.sort(key=lambda item: item[1].name)
            return [skill.frontmatter for _slug, skill in entries[: self._max_results]]

        tokens = _tokenize_skill_query(raw_q)
        scored: list[tuple[int, str, skill_models.Skill]] = []
        for slug, skill in entries:
            name_hay = f"{slug} {skill.name}".lower()
            desc_hay = (skill.description or "").lower()
            inst_hay = (skill.instructions or "").lower()
            score = 0
            if raw_q == slug.lower() or raw_q == skill.name.lower():
                score += 10
            if raw_q in name_hay:
                score += 8
            if raw_q in desc_hay:
                score += 6
            if raw_q in inst_hay:
                score += 3
            for tok in tokens:
                if tok in name_hay:
                    score += 4
                if tok in desc_hay:
                    score += 3
                if tok in inst_hay:
                    score += 1
            if score > 0:
                scored.append((score, skill.name, skill))

        scored.sort(key=lambda item: (-item[0], item[1]))
        return [item[2].frontmatter for item in scored[: self._max_results]]

    @override
    async def get_skill(self, *, name: str) -> skill_models.Skill:
        target = (name or "").strip()
        if not target:
            raise KeyError("Skill name must not be empty")
        entries = await self._load_app_skill_entries()
        for slug, skill in entries:
            if skill.name == target or slug == target:
                return skill
        norm_target = normalize_skill_name(target)
        for slug, skill in entries:
            if (
                normalize_skill_name(skill.name) == norm_target
                or normalize_skill_name(slug) == norm_target
            ):
                return skill
        raise KeyError(f"Skill '{name}' not found in app registry")


def _resolve_skill_registry(
    raw: Any,
    *,
    app_id: Optional[uuid.UUID] = None,
    db_manager: Optional[Any] = None,
    settings: Optional[Settings] = None,
) -> Optional[Any]:
    """Resolve an ADK `SkillRegistry` instance from config or pass through an existing instance."""
    if raw is None or raw is False:
        return None

    if isinstance(raw, SkillRegistry):
        return raw
    if raw is True:
        raw = {"type": "app_postgres"}
    if isinstance(raw, dict):
        if raw.get("enabled") is False:
            return None
        reg_type = str(raw.get("type") or raw.get("provider") or "gcp").strip().lower()
        if reg_type in ("app", "app_postgres", "postgres", "saas", "saas_app"):
            if app_id is None or db_manager is None:
                raise DomainError(
                    "AppPostgresSkillRegistry requires both 'app_id' and 'db_manager'"
                )
            return AppPostgresSkillRegistry(
                app_id=app_id,
                db_manager=db_manager,
                settings=settings,
                max_results=int(raw.get("max_results", 8)),
                include_builtin_skills=bool(raw.get("include_builtin_skills", False)),
            )
        if reg_type in ("gcp", "gcp_skill_registry"):
            from google.adk.integrations.skill_registry import GCPSkillRegistry

            return GCPSkillRegistry(
                project_id=str(raw["project_id"]) if raw.get("project_id") else None,
                location=str(raw["location"]) if raw.get("location") else None,
            )
        raise DomainError(f"Unsupported skill_registry type: '{reg_type}'")
    raise DomainError(f"Unsupported skill_registry value: {type(raw).__name__}")


def build_skill_toolset(
    skills: Sequence[dict[str, Any]],
    *,
    settings: Optional[Settings] = None,
    additional_tools: Optional[Sequence[Any]] = None,
    discovery_mode: SkillDiscoveryMode | str = SkillDiscoveryMode.LAZY,
    code_executor: Optional[BaseCodeExecutor] = None,
    environment: Optional[Any] = None,
    script_timeout: Optional[int] = None,
    save_output_artifacts: bool = False,
    lifecycle_config: Optional[Any] = None,
    registry: Optional[Any] = None,
    skills_folder: Optional[str] = None,
    app_id: Optional[uuid.UUID] = None,
    db_manager: Optional[Any] = None,
) -> Optional[SkillToolset]:
    """Build a native ADK `SkillToolset` from inline specs, `skills_dir`, and/or `SkillRegistry`."""
    cfg = settings or get_settings()
    resolved_registry = _resolve_skill_registry(
        registry,
        app_id=app_id,
        db_manager=db_manager,
        settings=cfg,
    )
    if not skills and resolved_registry is None:
        return None

    base_skills_dir = Path(cfg.skills_dir) if cfg.skills_dir else None

    resolved_by_name: dict[str, skill_models.Skill] = {}
    for spec in skills or ():
        if not isinstance(spec, dict):
            continue
        has_dir_source = bool(
            spec.get("path")
            or spec.get("dir")
            or spec.get("skill_dir")
            or spec.get("source") in ("directory", "skills_dir")
        )
        has_markdown_source = bool(
            spec.get("markdown")
            or spec.get("skill_markdown")
            or spec.get("source") == "markdown"
        )
        has_builtin_source = (
            str(spec.get("source") or "").strip().lower() == "builtin_skill"
            and bool(spec.get("builtin_name"))
        )
        if (
            not spec.get("name")
            and not has_dir_source
            and not has_markdown_source
            and not has_builtin_source
        ):
            continue
        for skill_obj in build_adk_skill_from_spec(spec, skills_dir=base_skills_dir):
            resolved_by_name[skill_obj.name] = skill_obj

    if not resolved_by_name and resolved_registry is None:
        return None

    effective_executor = None if environment is not None else (code_executor or resolve_skill_code_executor(cfg))
    resolved_lifecycle = _resolve_skill_lifecycle_config(lifecycle_config)
    if resolved_lifecycle is not None:
        from google.adk.features import FeatureName, override_feature_enabled

        override_feature_enabled(FeatureName.SKILL_LIFECYCLE, True)
    ts_kwargs: dict[str, Any] = {
        "skills": list(resolved_by_name.values()) or None,
        "registry": resolved_registry,
        "code_executor": effective_executor,
        "environment": environment,
        "save_output_artifacts": bool(save_output_artifacts and effective_executor is not None),
        "additional_tools": list(additional_tools) if additional_tools else None,
        "discovery_mode": _resolve_skill_discovery_mode(discovery_mode),
        "lifecycle_config": resolved_lifecycle,
    }
    if skills_folder is not None:
        ts_kwargs["skills_folder"] = str(skills_folder)
    if script_timeout is not None:
        ts_kwargs["script_timeout"] = int(script_timeout)
    return SkillToolset(**ts_kwargs)


_METADATA_HOSTS = frozenset(
    {
        "metadata",
        "metadata.goog",
        "metadata.google.internal",
        "169.254.169.254",
        "100.100.100.200",
    }
)


def extract_auth_scheme_urls(raw_scheme: Any) -> list[str]:
    """Collect outbound OAuth2/OIDC URLs from an auth scheme dict or model for SSRF validation."""
    if raw_scheme is None:
        return []
    if hasattr(raw_scheme, "model_dump"):
        raw_scheme = raw_scheme.model_dump(exclude_none=True)
    if not isinstance(raw_scheme, Mapping):
        return []
    urls: list[str] = []
    for key in ("openIdConnectUrl", "open_id_connect_url", "issuer_url", "token_endpoint"):
        val = raw_scheme.get(key)
        if isinstance(val, str) and val.strip():
            urls.append(val.strip())
    flows = raw_scheme.get("flows")
    if isinstance(flows, Mapping):
        for flow_name in ("authorizationCode", "authorization_code", "implicit", "password", "clientCredentials", "client_credentials"):
            flow = flows.get(flow_name)
            if isinstance(flow, Mapping):
                for url_key in ("authorizationUrl", "authorization_url", "tokenUrl", "token_url", "refreshUrl", "refresh_url"):
                    val = flow.get(url_key)
                    if isinstance(val, str) and val.strip():
                        urls.append(val.strip())
    return urls


def resolve_effective_allow_private(
    spec: Optional[Mapping[str, Any]],
    *,
    server_allow_private: bool,
    default_when_allowed: bool = True,
) -> bool:
    """Resolve private-network access without letting tenant specs override server denial."""
    if not server_allow_private:
        return False
    if spec is None:
        return bool(default_when_allowed)
    return bool(spec.get("allow_private_network_access", default_when_allowed))


def _check_resolved_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address, *, target: str, allow_private: bool) -> None:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    if str(ip_obj) in ("169.254.169.254", "100.100.100.200") or ip_obj.is_link_local:
        raise PermissionDeniedError(
            f"Access to link-local/metadata IP '{target}' is blocked"
        )
    if not allow_private and (
        not ip_obj.is_global
        or ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or ip_obj.is_multicast
    ):
        raise PermissionDeniedError(
            f"Access to private/loopback IP '{target}' is blocked"
        )


def _precheck_remote_url_host(
    url: str, *, allow_private: bool = False
) -> tuple[str, Optional[str]]:
    """Validate URL scheme/host/literal-IP; returns `(clean_url, hostname_for_dns_or_none)`."""
    clean_url = (url or "").strip()
    if not clean_url:
        raise DomainError("Remote URL must not be empty")
    parsed = urlparse(clean_url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise PermissionDeniedError(
            f"Unsupported remote URL scheme '{scheme}': only http/https are permitted"
        )
    if "\\" in (parsed.netloc or ""):
        raise PermissionDeniedError("Remote URL netloc must not contain backslashes")
    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise DomainError("Remote URL is missing a valid hostname")
    if hostname in _METADATA_HOSTS or hostname.endswith(".metadata.goog"):
        raise PermissionDeniedError(
            f"Access to cloud metadata host '{hostname}' is blocked"
        )
    try:
        ip_obj = ipaddress.ip_address(hostname)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        _check_resolved_ip(ip_obj, target=hostname, allow_private=allow_private)
        return clean_url, None
    if not allow_private and (
        hostname == "localhost"
        or hostname.endswith(".local")
        or hostname.endswith(".internal")
        or hostname.endswith(".localhost")
    ):
        raise PermissionDeniedError(
            f"Access to local/internal hostname '{hostname}' is blocked"
        )
    return clean_url, hostname


def _validate_addr_infos(
    hostname: str, addr_infos: Sequence[Any], *, allow_private: bool
) -> None:
    for _fam, _kind, _proto, _canon, sockaddr in addr_infos:
        resolved_host = str(sockaddr[0]).split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(resolved_host)
        except ValueError:
            continue
        _check_resolved_ip(
            resolved_ip,
            target=f"{hostname} -> {resolved_host}",
            allow_private=allow_private,
        )


def validate_remote_url(url: str, *, allow_private: bool = False) -> str:
    """Validate an external HTTP(S) URL and block SSRF targets (metadata, private/loopback IPs, DNS rebinding)."""
    clean_url, hostname = _precheck_remote_url_host(url, allow_private=allow_private)
    if hostname is not None:
        try:
            addr_infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
        except OSError:
            addr_infos = []
        _validate_addr_infos(hostname, addr_infos, allow_private=allow_private)
    return clean_url


async def async_validate_remote_url(url: str, *, allow_private: bool = False) -> str:
    """Non-blocking async SSRF validation using the running event loop's DNS resolver."""
    clean_url, hostname = _precheck_remote_url_host(url, allow_private=allow_private)
    if hostname is not None:
        loop = asyncio.get_running_loop()
        try:
            addr_infos = await loop.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
        except OSError:
            addr_infos = []
        _validate_addr_infos(hostname, addr_infos, allow_private=allow_private)
    return clean_url


def build_mcp_connection_params(
    mcp_spec: dict[str, Any],
    *,
    allow_stdio: bool = False,
    allow_private_urls: bool = True,
) -> StdioConnectionParams | SseConnectionParams | StreamableHTTPConnectionParams:
    """Build native ADK MCP connection params (`Stdio`, `Sse`, `StreamableHTTP`) with multi-app Stdio guard."""
    transport = str(mcp_spec.get("transport", "")).strip().lower()
    url = str(mcp_spec.get("url", "")).strip()
    command = str(mcp_spec.get("command", "")).strip()
    headers = dict(mcp_spec.get("headers") or {}) or None
    timeout = float(mcp_spec.get("timeout", 5.0))
    sse_read_timeout = float(mcp_spec.get("sse_read_timeout", 300.0))

    if transport == "stdio" or (not url and command):
        if not allow_stdio:
            raise PermissionDeniedError(
                "Stdio MCP servers are disabled for multi-app safety "
                "(set SAAS_AGENT_ALLOW_STDIO_MCP_SERVERS=true to allow)."
            )
        if not command:
            raise DomainError("Stdio MCP server spec requires 'command'")
        args = [str(a) for a in (mcp_spec.get("args") or [])]
        env = {str(k): str(v) for k, v in (mcp_spec.get("env") or {}).items()} or None
        return StdioConnectionParams(
            server_params=StdioServerParameters(
                command=command,
                args=args,
                env=env,
            ),
            timeout=timeout,
        )

    if not url:
        raise DomainError(
            f"MCP server '{mcp_spec.get('name', 'unnamed')}' requires 'url'"
        )
    url = validate_remote_url(
        url,
        allow_private=resolve_effective_allow_private(
            mcp_spec,
            server_allow_private=allow_private_urls,
            default_when_allowed=True,
        ),
    )
    if transport == "sse" or (not transport and url.rstrip("/").endswith("/sse")):
        return SseConnectionParams(
            url=url,
            headers=headers or {},
            timeout=timeout,
            sse_read_timeout=sse_read_timeout,
        )
    http_kwargs: dict[str, Any] = {
        "url": url,
        "headers": headers,
        "timeout": timeout,
        "sse_read_timeout": sse_read_timeout,
    }
    if mcp_spec.get("terminate_on_close") is not None:
        http_kwargs["terminate_on_close"] = bool(mcp_spec["terminate_on_close"])
    return StreamableHTTPConnectionParams(**http_kwargs)


def _resolve_mcp_callable(
    raw: Any,
    registry: dict[str, Callable[..., Any]],
    *,
    kind: str,
) -> Optional[Callable[..., Any]]:
    if raw is None:
        return None
    if callable(raw):
        return raw
    if isinstance(raw, str) and raw.strip():
        key = raw.strip().lower()
        found = registry.get(key)
        if found is None:
            raise DomainError(
                f"Unknown MCP {kind} '{raw}'. Register it first via register_mcp_{kind}."
            )
        return found
    raise DomainError(f"Invalid MCP {kind} configuration: expected callable or registered name")


async def _default_log_progress_callback(
    progress: float,
    total: Optional[float],
    message: Optional[str],
) -> None:
    logger.info("MCP progress=%s total=%s message=%s", progress, total, message)


def _build_mcp_header_provider(
    mcp_spec: dict[str, Any],
    *,
    allow_private_urls: bool = False,
) -> Optional[Callable[..., Any]]:
    raw_provider = mcp_spec.get("header_provider")
    base_provider = _resolve_mcp_callable(
        raw_provider,
        _MCP_HEADER_PROVIDER_REGISTRY,
        kind="header_provider",
    )
    state_mapping = mcp_spec.get("header_state_mapping")
    forward_app = bool(mcp_spec.get("forward_app_headers", False))
    inject_cred_bearer = bool(mcp_spec.get("inject_credential_bearer", False))
    credential_key = mcp_spec.get("credential_key")
    cred_header_name = str(mcp_spec.get("credential_header_name") or "Authorization").strip()
    cred_header_prefix = (
        str(mcp_spec["credential_header_prefix"])
        if mcp_spec.get("credential_header_prefix") is not None
        else "Bearer "
    )
    auth_scheme, auth_credential = _parse_auth_scheme_and_credential(mcp_spec)
    if (
        not isinstance(state_mapping, dict)
        and not forward_app
        and not (inject_cred_bearer and credential_key)
    ):
        return base_provider

    clean_mapping = (
        {str(k): str(v) for k, v in state_mapping.items() if k and v}
        if isinstance(state_mapping, dict)
        else {}
    )

    async def _provider(readonly_context: Any) -> dict[str, str]:
        result: dict[str, str] = {}
        if base_provider is not None:
            out = base_provider(readonly_context)
            if hasattr(out, "__await__"):
                out = await out
            if isinstance(out, dict):
                result.update({str(k): str(v) for k, v in out.items() if v is not None})
        state = getattr(readonly_context, "state", None)
        if state is not None:
            if forward_app:
                for key_candidates, header_name in (
                    (("system:app_id", "app_id"), "X-App-Id"),
                    (("system:user_id", "user_id"), "X-User-Id"),
                    (("system:external_sub", "external_sub"), "X-External-Sub"),
                ):
                    val = None
                    for skey in key_candidates:
                        val = state.get(skey)
                        if val is not None:
                            break
                    if val is not None:
                        result[header_name] = str(val)
            for header_name, state_key in clean_mapping.items():
                val = state.get(state_key)
                if val is not None:
                    result[header_name] = str(val)
        if inject_cred_bearer and credential_key and cred_header_name:
            inv_ctx = getattr(readonly_context, "_invocation_context", None)
            cred_svc = getattr(inv_ctx, "credential_service", None)
            if cred_svc is not None:
                from saas_agent.agent_runtime.oauth_negotiation import (
                    build_lookup_auth_config,
                    resolve_bearer_token_from_credential_service,
                )

                auth_cfg = build_lookup_auth_config(
                    str(credential_key),
                    auth_scheme=auth_scheme,
                    raw_auth_credential=auth_credential,
                )
                token = await resolve_bearer_token_from_credential_service(
                    cred_svc,
                    auth_cfg,
                    readonly_context,
                    allow_private_urls=allow_private_urls,
                )
                if token:
                    result[cred_header_name] = f"{cred_header_prefix}{token}"
        return result

    return _provider


def build_mcp_toolset(
    mcp_spec: dict[str, Any],
    *,
    allow_stdio: bool = False,
    allow_private_urls: bool = True,
    pooled: bool = False,
) -> McpToolset:
    """Create a native ADK `McpToolset` (or pooled subclass) from an app-configured MCP server spec."""
    connection_params = build_mcp_connection_params(
        mcp_spec,
        allow_stdio=allow_stdio,
        allow_private_urls=allow_private_urls,
    )

    tool_filter = mcp_spec.get("tool_filter")
    tool_name_prefix = mcp_spec.get("tool_name_prefix")
    raw_confirm = mcp_spec.get("require_confirmation", False)
    confirm_tool_names: Optional[frozenset[str]] = None
    if raw_confirm is None or isinstance(raw_confirm, bool):
        require_confirmation: bool | Callable[..., Any] = bool(raw_confirm)
    elif callable(raw_confirm):
        require_confirmation = raw_confirm
    elif isinstance(raw_confirm, str):
        resolved_pred = _resolve_mcp_callable(
            raw_confirm,
            _MCP_CONFIRMATION_PREDICATE_REGISTRY,
            kind="require_confirmation",
        )
        require_confirmation = resolved_pred if resolved_pred is not None else False
    elif isinstance(raw_confirm, (list, tuple, set)):
        require_confirmation = False
        confirm_tool_names = frozenset(
            str(n).strip() for n in raw_confirm if str(n).strip()
        )
    else:
        raise DomainError(
            "Invalid MCP require_confirmation configuration: expected bool, callable, "
            "registered predicate name, or list of tool names"
        )
    use_mcp_resources = bool(mcp_spec.get("use_mcp_resources", False))
    cache_ttl = mcp_spec.get("tool_list_cache_ttl_seconds")
    credential_key = mcp_spec.get("credential_key")
    effective_allow_private = resolve_effective_allow_private(
        mcp_spec,
        server_allow_private=allow_private_urls,
        default_when_allowed=True,
    )
    for auth_url in extract_auth_scheme_urls(mcp_spec.get("auth_scheme")):
        validate_remote_url(auth_url, allow_private=effective_allow_private)
    auth_scheme, auth_credential = _parse_auth_scheme_and_credential(mcp_spec)

    header_provider = _build_mcp_header_provider(
        mcp_spec,
        allow_private_urls=allow_private_urls,
    )

    raw_progress = mcp_spec.get("progress_callback")
    if isinstance(raw_progress, str) and raw_progress.strip().lower() == "log":
        progress_callback: Optional[Callable[..., Any]] = _default_log_progress_callback
    else:
        progress_callback = _resolve_mcp_callable(
            raw_progress, _MCP_PROGRESS_CALLBACK_REGISTRY, kind="progress_callback"
        )

    elicitation_callback = _resolve_mcp_callable(
        mcp_spec.get("elicitation_callback"),
        _MCP_ELICITATION_CALLBACK_REGISTRY,
        kind="elicitation_callback",
    )
    sampling_callback = _resolve_mcp_callable(
        mcp_spec.get("sampling_callback"),
        _MCP_SAMPLING_CALLBACK_REGISTRY,
        kind="sampling_callback",
    )
    message_handler = _resolve_mcp_callable(
        mcp_spec.get("message_handler"),
        _MCP_MESSAGE_HANDLER_REGISTRY,
        kind="message_handler",
    )

    raw_sampling_caps = mcp_spec.get("sampling_capabilities")
    sampling_capabilities: Optional[SamplingCapability] = None
    if isinstance(raw_sampling_caps, SamplingCapability):
        sampling_capabilities = raw_sampling_caps
    elif isinstance(raw_sampling_caps, dict):
        sampling_capabilities = SamplingCapability.model_validate(raw_sampling_caps)

    propagate_grounding_metadata = bool(mcp_spec.get("propagate_grounding_metadata", False))

    toolset_kwargs: dict[str, Any] = {
        "connection_params": connection_params,
        "tool_filter": tool_filter,
        "tool_name_prefix": tool_name_prefix,
        "tool_list_cache_ttl_seconds": float(cache_ttl) if cache_ttl is not None else None,
        "auth_scheme": auth_scheme,
        "auth_credential": auth_credential,
        "credential_key": str(credential_key) if credential_key else None,
        "require_confirmation": require_confirmation,
        "header_provider": header_provider,
        "progress_callback": progress_callback,
        "use_mcp_resources": use_mcp_resources,
        "sampling_callback": sampling_callback,
        "sampling_capabilities": sampling_capabilities,
        "elicitation_callback": elicitation_callback,
        "propagate_grounding_metadata": propagate_grounding_metadata,
        "message_handler": message_handler,
    }
    if "include_output_schema" in mcp_spec and mcp_spec["include_output_schema"] is not None:
        if "include_output_schema" not in inspect.signature(McpToolset.__init__).parameters:
            raise DomainError(
                "McpToolset.include_output_schema requires a newer google-adk version."
            )
        toolset_kwargs["include_output_schema"] = bool(mcp_spec["include_output_schema"])

    if confirm_tool_names is not None:
        toolset_kwargs["confirm_tool_names"] = confirm_tool_names
    toolset_cls = _PooledMcpToolset if pooled else SaasMcpToolset
    return toolset_cls(**toolset_kwargs)


def _build_openapi_header_provider(openapi_spec: dict[str, Any]) -> Optional[Callable[[Any], dict[str, str]]]:
    """Build a synchronous `header_provider` for ADK `OpenAPIToolset` merging static and state-mapped headers."""
    static_headers = openapi_spec.get("headers")
    clean_static = (
        {str(k): str(v) for k, v in static_headers.items() if k and v is not None}
        if isinstance(static_headers, dict)
        else {}
    )
    state_mapping = openapi_spec.get("header_state_mapping")
    clean_mapping = (
        {str(k): str(v) for k, v in state_mapping.items() if k and v}
        if isinstance(state_mapping, dict)
        else {}
    )
    forward_app = bool(openapi_spec.get("forward_app_headers", False))
    if not clean_static and not clean_mapping and not forward_app:
        return None

    def _provider(readonly_context: Any) -> dict[str, str]:
        result: dict[str, str] = dict(clean_static)
        state = getattr(readonly_context, "state", None)
        if state is not None:
            if forward_app:
                for keys, header_name in (
                    (("system:app_id", "app_id"), "X-App-Id"),
                    (("system:user_id", "user_id"), "X-User-Id"),
                    (("system:external_sub", "external_sub"), "X-User-Sub"),
                ):
                    for sk in keys:
                        val = state.get(sk)
                        if val is not None and str(val).strip():
                            result[header_name] = str(val)
                            break
            for header_name, state_key in clean_mapping.items():
                val = state.get(state_key)
                if val is not None and str(val).strip():
                    result[header_name] = str(val)
        return result

    return _provider


def build_openapi_toolset(
    openapi_spec: dict[str, Any],
    *,
    allow_private_urls: Optional[bool] = None,
) -> OpenAPIToolset:
    """Create a native ADK `OpenAPIToolset` from a JSON/YAML spec dictionary or string."""
    spec_dict = openapi_spec.get("spec_dict")
    spec_str = openapi_spec.get("spec_str")
    if spec_dict is None and not spec_str:
        raise DomainError("OpenAPIToolset requires 'spec_dict' or 'spec_str'")

    spec_str_type = str(openapi_spec.get("spec_str_type") or "json").lower()
    if spec_str_type not in ("json", "yaml"):
        raise DomainError(f"Unsupported OpenAPI spec_str_type: '{spec_str_type}'")

    auth_scheme, auth_credential = _parse_auth_scheme_and_credential(openapi_spec)
    credential_key = openapi_spec.get("credential_key")
    ssl_verify = openapi_spec.get("ssl_verify")
    header_provider = _build_openapi_header_provider(openapi_spec)
    if allow_private_urls is None:
        cfg = get_settings()
        server_allow_private = bool(cfg.allow_private_mcp_urls or not cfg.is_production)
    else:
        server_allow_private = bool(allow_private_urls)
    effective_allow_private = resolve_effective_allow_private(
        openapi_spec,
        server_allow_private=server_allow_private,
        default_when_allowed=False,
    )
    for auth_url in extract_auth_scheme_urls(openapi_spec.get("auth_scheme")):
        validate_remote_url(auth_url, allow_private=effective_allow_private)

    return OpenAPIToolset(
        spec_dict=spec_dict if isinstance(spec_dict, dict) else None,
        spec_str=str(spec_str) if spec_str is not None else None,
        spec_str_type=spec_str_type,  # type: ignore[arg-type]
        auth_scheme=auth_scheme,
        auth_credential=auth_credential,
        credential_key=str(credential_key) if credential_key else None,
        tool_filter=openapi_spec.get("tool_filter"),
        tool_name_prefix=openapi_spec.get("tool_name_prefix"),
        ssl_verify=ssl_verify if isinstance(ssl_verify, bool) else None,
        header_provider=header_provider,
        preserve_property_names=bool(openapi_spec.get("preserve_property_names", False)),
        allow_private_network_access=effective_allow_private,
    )


def _create_environment(
    env_spec: dict[str, Any],
    *,
    settings: Optional[Settings] = None,
) -> Any:
    """Create a native ADK `BaseEnvironment`, delegating to `SandboxManager` when inside a SaaS Run."""
    cfg = settings or get_settings()
    env_type = str(env_spec.get("type") or cfg.sandbox_default_backend or "local").strip().lower()
    if env_type == "local" and not cfg.allow_local_environment:
        raise PermissionDeniedError(
            "LocalEnvironment is disabled for multi-app safety "
            "(set SAAS_AGENT_ALLOW_LOCAL_ENVIRONMENT=true to allow)."
        )
    if env_type == "e2b":
        try:
            from google.adk.integrations.e2b._e2b_environment import E2BEnvironment  # noqa: F401
        except ImportError as exc:
            raise DomainError("E2BEnvironment requires optional dependency 'e2b'.") from exc
    elif env_type == "daytona":
        try:
            from google.adk.integrations.daytona._daytona_environment import DaytonaEnvironment  # noqa: F401
        except ImportError as exc:
            raise DomainError("DaytonaEnvironment requires optional dependency 'daytona'.") from exc
    elif env_type == "opensandbox":
        try:
            from google.adk.integrations.opensandbox._opensandbox_environment import (  # noqa: F401
                OpenSandboxEnvironment,
            )
        except ImportError as exc:
            raise DomainError(
                "OpenSandboxEnvironment requires optional dependency 'opensandbox'."
            ) from exc
    elif env_type not in ("local", "agent_engine", "vmaas"):
        raise DomainError(f"Unsupported environment type: '{env_type}'")

    from saas_agent.sandbox.environment import SaasManagedEnvironment
    from saas_agent.sandbox.manager import get_current_sandbox_runtime

    runtime_binding = get_current_sandbox_runtime()
    if runtime_binding is not None and runtime_binding.sandbox_manager is not None:
        return SaasManagedEnvironment(
            env_spec={**env_spec, "type": env_type},
            sandbox_manager=runtime_binding.sandbox_manager,
            runtime_binding=runtime_binding,
            settings=cfg,
        )

    # Standalone / unit-test fallback outside an active RunExecutionCoordinator context.
    if env_type == "local":
        from google.adk.environment import LocalEnvironment

        base_dir = Path(cfg.skills_dir).resolve() if cfg.skills_dir else None
        raw_dir = env_spec.get("working_dir")
        if raw_dir:
            target_dir = Path(str(raw_dir)).resolve()
            if base_dir is not None and not target_dir.is_relative_to(base_dir):
                raise PermissionDeniedError(
                    f"Environment working_dir '{raw_dir}' escapes configured skills_dir"
                )
        else:
            target_dir = base_dir
        return LocalEnvironment(working_dir=target_dir)
    if env_type == "e2b":
        from google.adk.integrations.e2b._e2b_environment import E2BEnvironment

        api_key = env_spec.get("api_key") or cfg.e2b_api_key
        return E2BEnvironment(
            image=str(env_spec.get("image") or cfg.sandbox_default_image or "base"),
            timeout=int(env_spec.get("timeout", cfg.sandbox_default_ttl_seconds)),
            api_key=api_key,
            env_vars=dict(env_spec.get("env_vars") or {}) or None,
        )
    if env_type == "daytona":
        from google.adk.integrations.daytona._daytona_environment import DaytonaEnvironment

        return DaytonaEnvironment()
    if env_type == "opensandbox":
        from google.adk.integrations.opensandbox._opensandbox_environment import (
            OpenSandboxEnvironment,
        )

        return OpenSandboxEnvironment()
    from google.adk.integrations.vmaas._agent_engine_environment import AgentEngineEnvironment
    from saas_agent.sandbox.backends import build_agent_engine_environment_kwargs

    raw_ttl = env_spec.get("timeout", cfg.sandbox_default_ttl_seconds)
    ttl_seconds = int(raw_ttl) if raw_ttl is not None else None
    return AgentEngineEnvironment(
        **build_agent_engine_environment_kwargs(
            env_spec,
            ttl_seconds=ttl_seconds,
            init_cls=AgentEngineEnvironment,
        )
    )


def build_environment_toolset(
    env_spec: dict[str, Any],
    *,
    settings: Optional[Settings] = None,
) -> EnvironmentToolset:
    """Build a native ADK `EnvironmentToolset` backed by `SaasManagedEnvironment` or direct `BaseEnvironment`."""
    cfg = settings or get_settings()
    environment = _create_environment(env_spec, settings=cfg)
    raw_max_out = env_spec.get("max_output_chars")
    max_output_chars = (
        min(int(raw_max_out), int(cfg.sandbox_max_output_chars))
        if raw_max_out is not None
        else int(cfg.sandbox_max_output_chars)
    )
    tool_filter = env_spec.get("tool_filter")
    tool_name_prefix = env_spec.get("tool_name_prefix")

    kwargs: dict[str, Any] = {
        "environment": environment,
        "max_output_chars": max_output_chars,
    }
    if tool_filter is not None:
        kwargs["tool_filter"] = tool_filter
    if tool_name_prefix is not None:
        kwargs["tool_name_prefix"] = tool_name_prefix
    return EnvironmentToolset(**kwargs)


def build_remote_mcp_server(
    spec: Mapping[str, Any],
    *,
    settings: Optional[Settings] = None,
) -> RemoteMcpServer:
    """Build an ADK server-side `RemoteMcpServer` for `ManagedAgent` with SSRF checks."""
    cfg = settings or get_settings()
    raw_url = str(spec.get("url") or spec.get("server_url") or "").strip()
    if not raw_url:
        raise DomainError("RemoteMcpServer requires non-empty 'url'")
    server_allow_private = bool(cfg.allow_private_mcp_urls or not cfg.is_production)
    safe_url = validate_remote_url(
        raw_url,
        allow_private=resolve_effective_allow_private(
            spec,
            server_allow_private=server_allow_private,
            default_when_allowed=False,
        ),
    )
    raw_headers = spec.get("headers")
    headers = {str(k): str(v) for k, v in raw_headers.items()} if isinstance(raw_headers, Mapping) else None
    raw_allowed = spec.get("allowed_tools") or spec.get("tool_filter")
    allowed_tools = [str(t) for t in raw_allowed] if isinstance(raw_allowed, list) else None
    header_provider = spec.get("header_provider") if callable(spec.get("header_provider")) else None
    return RemoteMcpServer(
        url=safe_url,
        name=str(spec["name"]).strip() if spec.get("name") else None,
        headers=headers,
        allowed_tools=allowed_tools,
        header_provider=header_provider,
    )


def build_toolbox_toolset(
    spec: dict[str, Any],
    *,
    allow_private_urls: Optional[bool] = None,
) -> BaseToolset:
    """Create a native ADK `ToolboxToolset` (requires `toolbox-adk`) with SSRF validation."""
    raw_url = str(spec.get("server_url") or spec.get("url") or "").strip()
    if not raw_url:
        raise DomainError("ToolboxToolset requires 'server_url'")
    if allow_private_urls is None:
        cfg = get_settings()
        server_allow_private = bool(cfg.allow_private_mcp_urls or not cfg.is_production)
    else:
        server_allow_private = bool(allow_private_urls)
    server_url = validate_remote_url(
        raw_url,
        allow_private=resolve_effective_allow_private(
            spec,
            server_allow_private=server_allow_private,
            default_when_allowed=True,
        ),
    )
    try:
        from google.adk.tools.toolbox_toolset import ToolboxToolset

        return ToolboxToolset(
            server_url=server_url,
            toolset_name=spec.get("toolset_name"),
            tool_names=spec.get("tool_names"),
            bound_params=spec.get("bound_params"),
            additional_headers=spec.get("headers"),
        )
    except ImportError as exc:
        raise DomainError(
            "ToolboxToolset requires optional dependency 'toolbox-adk'."
        ) from exc


def resolve_skills_and_mcp_tools(
    skills: Sequence[dict[str, Any]],
    mcp_servers: Sequence[dict[str, Any]],
    *,
    settings: Optional[Settings] = None,
    additional_tools: Optional[Sequence[Any]] = None,
    discovery_mode: SkillDiscoveryMode | str = SkillDiscoveryMode.LAZY,
    code_executor: Optional[BaseCodeExecutor] = None,
    agent_config: Optional[dict[str, Any]] = None,
    pooled_mcp: bool = False,
    model_provider: Optional[str] = None,
    app_id: Optional[uuid.UUID] = None,
    db_manager: Optional[Any] = None,
) -> list[Any]:
    """Build native ADK `SkillToolset`, `McpToolset`, provider remote MCP tools, `OpenAPIToolset`, `EnvironmentToolset`, and `ToolboxToolset`."""
    cfg = settings or get_settings()
    extra_cfg = agent_config or {}
    toolsets: list[Any] = []

    skill_env = (
        _create_environment(extra_cfg["skill_environment"], settings=cfg)
        if isinstance(extra_cfg.get("skill_environment"), dict)
        else None
    )
    skill_ts = build_skill_toolset(
        skills or [],
        settings=cfg,
        additional_tools=additional_tools,
        discovery_mode=discovery_mode,
        code_executor=code_executor,
        environment=skill_env,
        script_timeout=extra_cfg.get("skill_script_timeout"),
        save_output_artifacts=bool(extra_cfg.get("skill_save_output_artifacts", False)),
        lifecycle_config=extra_cfg.get("skill_lifecycle"),
        registry=extra_cfg.get("skill_registry"),
        skills_folder=extra_cfg.get("skills_folder"),
        app_id=app_id,
        db_manager=db_manager,
    )
    if skill_ts is not None:
        toolsets.append(skill_ts)

    for mcp_spec in mcp_servers or []:
        if not isinstance(mcp_spec, dict):
            continue
        transport = str(mcp_spec.get("transport", "")).strip().lower()
        is_provider_remote = bool(mcp_spec.get("server_hosted")) or transport in (
            "provider_remote",
            "openai_mcp",
            "remote_mcp",
        )
        if is_provider_remote:
            if not is_openai_responses_provider(model_provider):
                raise DomainError(
                    f"Server-hosted remote MCP '{mcp_spec.get('server_label') or mcp_spec.get('name') or 'mcp'}' "
                    f"requires model_provider='openai_responses' (got '{model_provider}')"
                )
            toolsets.append(
                normalize_provider_tool_spec(
                    {**mcp_spec, "type": "remote_mcp"},
                    model_provider=model_provider,
                )
            )
            continue
        if not (mcp_spec.get("name") or mcp_spec.get("url") or mcp_spec.get("command")):
            continue
        toolsets.append(
            build_mcp_toolset(
                mcp_spec,
                allow_stdio=cfg.allow_stdio_mcp_servers,
                allow_private_urls=(
                    cfg.allow_private_mcp_urls or not cfg.is_production
                ),
                pooled=pooled_mcp,
            )
        )

    server_allow_private = bool(cfg.allow_private_mcp_urls or not cfg.is_production)

    for oa_spec in extra_cfg.get("openapi_tools") or []:
        if isinstance(oa_spec, dict):
            toolsets.append(
                build_openapi_toolset(oa_spec, allow_private_urls=server_allow_private)
            )

    for env_spec in extra_cfg.get("environments") or []:
        if isinstance(env_spec, dict):
            toolsets.append(build_environment_toolset(env_spec, settings=cfg))

    for tb_spec in extra_cfg.get("toolbox_servers") or []:
        if isinstance(tb_spec, dict):
            toolsets.append(
                build_toolbox_toolset(tb_spec, allow_private_urls=server_allow_private)
            )

    return toolsets
