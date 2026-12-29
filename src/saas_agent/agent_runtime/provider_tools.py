"""Unified Provider Native Tools abstraction and conversion registry.

Provides a provider-agnostic ``ProviderNativeTool(BaseTool)`` contract so
server-executed model capabilities (``web_search``, ``code_interpreter``,
``file_search``, ``remote_mcp``, ``image_generation``, ``custom``) can flow
through ADK's ``LlmAgent.tools`` and ``LlmRequest`` pipeline alongside client
``FunctionTool`` / ``McpToolset`` / ``AGUIToolset`` tools without being
dropped or hard-coded per agent.
"""

from __future__ import annotations

import copy
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from google.adk.models.llm_request import LlmRequest
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext

from saas_agent.domain.exceptions import DomainError

PROVIDER_TOOLS_REQUEST_ATTR = "_saas_provider_tools"

OPENAI_RESPONSES_PROVIDERS: frozenset[str] = frozenset(
    {
        "openai_responses",
        "openai-responses",
        "azure_openai_responses",
        "azure-openai-responses",
    }
)

SUPPORTED_OPENAI_RESPONSES_CAPABILITIES: frozenset[str] = frozenset(
    {
        "web_search",
        "code_interpreter",
        "file_search",
        "remote_mcp",
        "image_generation",
        "custom",
    }
)

_CAPABILITY_ALIASES: dict[str, str] = {
    "web_search": "web_search",
    "web_search_preview": "web_search",
    "code_interpreter": "code_interpreter",
    "file_search": "file_search",
    "remote_mcp": "remote_mcp",
    "mcp": "remote_mcp",
    "image_generation": "image_generation",
    "custom": "custom",
}


def is_openai_responses_provider(model_provider: Optional[str]) -> bool:
    """Return True when ``model_provider`` selects OpenAI Responses API."""
    if not model_provider:
        return False
    return model_provider.strip().lower() in OPENAI_RESPONSES_PROVIDERS


def is_gemini_provider(model_provider: Optional[str]) -> bool:
    """Return True when ``model_provider`` selects Google Gemini/Gemma."""
    if not model_provider:
        return False
    return model_provider.strip().lower() in ("gemini", "gemma")


def get_request_provider_tools(llm_request: LlmRequest) -> list[ProviderNativeTool]:
    """Return all ``ProviderNativeTool`` entries attached to ``llm_request``."""
    raw = getattr(llm_request, PROVIDER_TOOLS_REQUEST_ATTR, None)
    if not isinstance(raw, list):
        return []
    return [t for t in raw if isinstance(t, ProviderNativeTool)]


def set_request_provider_tools(
    llm_request: LlmRequest,
    tools: list[ProviderNativeTool],
) -> None:
    """Replace the ``ProviderNativeTool`` list attached to ``llm_request``."""
    setattr(llm_request, PROVIDER_TOOLS_REQUEST_ATTR, list(tools))


def append_request_provider_tool(
    llm_request: LlmRequest,
    tool: ProviderNativeTool,
) -> None:
    """Attach a ``ProviderNativeTool`` to ``llm_request``, deduplicating by tool key."""
    existing = get_request_provider_tools(llm_request)
    dedup_key = tool.dedup_key()
    updated = [item for item in existing if item.dedup_key() != dedup_key]
    updated.append(tool)
    set_request_provider_tools(llm_request, updated)


class ProviderNativeTool(BaseTool):
    """Declarative ADK ``BaseTool`` representing a provider server-side native tool.

    Unlike ``FunctionTool``, this tool returns ``None`` from ``_get_declaration``
    so ADK does not advertise it as a client-callable JSON function, and instead
    attaches itself to ``LlmRequest`` via ``process_llm_request`` for the target
    model adapter to serialize into provider-native ``tools``.
    """

    def __init__(
        self,
        *,
        name: str,
        capability: str,
        spec: Optional[dict[str, Any]] = None,
        provider_scope: Optional[str] = None,
        description: Optional[str] = None,
    ) -> None:
        norm_cap = _CAPABILITY_ALIASES.get(capability.strip().lower())
        if not norm_cap:
            raise DomainError(f"Unsupported provider native tool capability: '{capability}'")
        super().__init__(
            name=name,
            description=description or f"Provider native capability: {norm_cap}",
        )
        self.capability: str = norm_cap
        self.provider_scope: Optional[str] = (
            provider_scope.strip().lower() if provider_scope else None
        )
        self.spec: dict[str, Any] = copy.deepcopy(spec or {})

    def dedup_key(self) -> tuple[str, str]:
        """Return a stable key used to avoid duplicate tool declarations."""
        if self.capability == "remote_mcp":
            label = str(self.spec.get("server_label") or self.name)
            return (self.capability, label)
        return (self.capability, self.name)

    def _get_declaration(self) -> None:
        return None

    async def process_llm_request(
        self,
        *,
        tool_context: ToolContext,
        llm_request: LlmRequest,
    ) -> None:
        del tool_context
        append_request_provider_tool(llm_request, self)

    async def run_async(
        self,
        *,
        args: dict[str, Any],
        tool_context: ToolContext,
    ) -> Any:
        del args, tool_context
        raise NotImplementedError(
            f"ProviderNativeTool '{self.name}' ({self.capability}) executes server-side "
            "on the model provider and cannot be invoked locally."
        )


def _validate_remote_mcp_spec(spec: dict[str, Any]) -> dict[str, Any]:
    cleaned = copy.deepcopy(spec)
    server_label = str(cleaned.get("server_label") or cleaned.get("name") or "").strip()
    if not server_label:
        raise DomainError("Remote MCP provider tool requires 'server_label' (or 'name')")
    cleaned["server_label"] = server_label
    cleaned.pop("name", None)

    server_url = cleaned.get("server_url") or cleaned.get("url")
    connector_id = cleaned.get("connector_id")
    if not server_url and not connector_id:
        raise DomainError(
            f"Remote MCP tool '{server_label}' requires 'server_url' or 'connector_id'"
        )
    if server_url is not None:
        url_str = str(server_url).strip()
        parsed = urlparse(url_str)
        if parsed.scheme not in ("https", "http") or not parsed.netloc:
            raise DomainError(
                f"Remote MCP tool '{server_label}' has invalid server_url: '{url_str}'"
            )
        cleaned["server_url"] = url_str
    cleaned.pop("url", None)
    return cleaned


def _validate_file_search_spec(spec: dict[str, Any]) -> dict[str, Any]:
    cleaned = copy.deepcopy(spec)
    vs_ids = cleaned.get("vector_store_ids")
    if not isinstance(vs_ids, list) or not [str(v).strip() for v in vs_ids if str(v).strip()]:
        raise DomainError("OpenAI file_search tool requires non-empty 'vector_store_ids'")
    cleaned["vector_store_ids"] = [str(v).strip() for v in vs_ids if str(v).strip()]
    return cleaned


def normalize_provider_tool_spec(
    raw_spec: str | dict[str, Any] | ProviderNativeTool,
    *,
    model_provider: Optional[str] = None,
) -> ProviderNativeTool:
    """Normalize a declarative provider native tool config into ``ProviderNativeTool``."""
    if isinstance(raw_spec, ProviderNativeTool):
        return raw_spec

    if isinstance(raw_spec, str):
        cap_raw = raw_spec.strip().lower()
        spec: dict[str, Any] = {}
        explicit_name: Optional[str] = None
        provider_scope: Optional[str] = None
    elif isinstance(raw_spec, dict):
        if raw_spec.get("enabled") is False:
            raise DomainError("Disabled provider tool should be filtered before building")
        cap_raw = str(
            raw_spec.get("type")
            or raw_spec.get("capability")
            or raw_spec.get("name")
            or ""
        ).strip().lower()
        explicit_name = (
            str(raw_spec["name"]).strip()
            if raw_spec.get("name")
            else None
        )
        provider_scope = (
            str(raw_spec["provider"]).strip().lower()
            if raw_spec.get("provider")
            else None
        )
        nested = raw_spec.get("config")
        spec = copy.deepcopy(nested) if isinstance(nested, dict) else {}
        for key, val in raw_spec.items():
            if key not in ("type", "capability", "provider", "config", "enabled"):
                spec.setdefault(key, copy.deepcopy(val))
    else:
        raise DomainError(
            f"Unsupported provider tool spec type: {type(raw_spec).__name__}"
        )

    capability = _CAPABILITY_ALIASES.get(cap_raw)
    if not capability:
        raise DomainError(f"Unsupported provider native tool type: '{cap_raw}'")

    effective_scope = provider_scope or (
        "openai_responses" if is_openai_responses_provider(model_provider) else None
    )

    if effective_scope and effective_scope not in OPENAI_RESPONSES_PROVIDERS:
        raise DomainError(
            f"Provider native tool '{capability}' is not supported for provider '{effective_scope}'"
        )

    if model_provider and not is_openai_responses_provider(model_provider):
        raise DomainError(
            f"Provider native tool '{capability}' requires model_provider='openai_responses' "
            f"(got '{model_provider}')"
        )

    if capability == "file_search":
        spec = _validate_file_search_spec(spec)
    elif capability == "remote_mcp":
        spec = _validate_remote_mcp_spec(spec)
    elif capability == "code_interpreter":
        spec.setdefault("container", {"type": "auto"})
    elif capability == "web_search" and cap_raw == "web_search_preview":
        spec.setdefault("openai_type", "web_search_preview")

    tool_name = explicit_name or (
        f"remote_mcp_{spec['server_label']}"
        if capability == "remote_mcp"
        else capability
    )
    return ProviderNativeTool(
        name=tool_name,
        capability=capability,
        spec=spec,
        provider_scope=effective_scope,
    )


def _convert_web_search(tool: ProviderNativeTool) -> dict[str, Any]:
    tool_type = str(tool.spec.get("openai_type") or "web_search")
    payload: dict[str, Any] = {"type": tool_type}
    for key in ("filters", "search_context_size", "user_location"):
        if tool.spec.get(key) is not None:
            payload[key] = copy.deepcopy(tool.spec[key])
    return payload


def _convert_code_interpreter(tool: ProviderNativeTool) -> dict[str, Any]:
    container = tool.spec.get("container")
    if container is None:
        container = {"type": "auto"}
    return {
        "type": "code_interpreter",
        "container": copy.deepcopy(container),
    }


def _convert_file_search(tool: ProviderNativeTool) -> dict[str, Any]:
    validated = _validate_file_search_spec(tool.spec)
    payload: dict[str, Any] = {
        "type": "file_search",
        "vector_store_ids": validated["vector_store_ids"],
    }
    for key in ("filters", "max_num_results", "ranking_options"):
        if validated.get(key) is not None:
            payload[key] = copy.deepcopy(validated[key])
    return payload


def _convert_remote_mcp(tool: ProviderNativeTool) -> dict[str, Any]:
    validated = _validate_remote_mcp_spec(tool.spec)
    payload: dict[str, Any] = {
        "type": "mcp",
        "server_label": validated["server_label"],
    }
    for key in (
        "server_url",
        "connector_id",
        "authorization",
        "headers",
        "allowed_tools",
        "require_approval",
        "defer_loading",
        "server_description",
    ):
        if validated.get(key) is not None:
            payload[key] = copy.deepcopy(validated[key])
    return payload


def _convert_image_generation(tool: ProviderNativeTool) -> dict[str, Any]:
    payload: dict[str, Any] = {"type": "image_generation"}
    for key in (
        "background",
        "input_fidelity",
        "input_image_mask",
        "model",
        "moderation",
        "output_compression",
        "output_format",
        "partial_images",
        "quality",
        "size",
    ):
        if tool.spec.get(key) is not None:
            payload[key] = copy.deepcopy(tool.spec[key])
    return payload


def _convert_custom(tool: ProviderNativeTool) -> dict[str, Any]:
    raw_tool = tool.spec.get("tool") if isinstance(tool.spec.get("tool"), dict) else tool.spec
    if not isinstance(raw_tool, dict) or not raw_tool.get("type"):
        raise DomainError("Custom provider tool requires a dict with a 'type' field")
    return copy.deepcopy(raw_tool)


_OPENAI_RESPONSES_TOOL_CONVERTERS: dict[
    str, Callable[[ProviderNativeTool], dict[str, Any]]
] = {
    "web_search": _convert_web_search,
    "code_interpreter": _convert_code_interpreter,
    "file_search": _convert_file_search,
    "remote_mcp": _convert_remote_mcp,
    "image_generation": _convert_image_generation,
    "custom": _convert_custom,
}


def to_openai_responses_tool_param(tool: ProviderNativeTool) -> dict[str, Any]:
    """Convert a ``ProviderNativeTool`` to an OpenAI Responses API ``ToolParam`` dict."""
    converter = _OPENAI_RESPONSES_TOOL_CONVERTERS.get(tool.capability)
    if converter is None:
        raise DomainError(
            f"OpenAI Responses adapter has no converter for capability '{tool.capability}'"
        )
    return converter(tool)
