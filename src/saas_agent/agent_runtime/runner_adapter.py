"""ADK Runner Adapter facade bridging App Agent configurations with Google ADK & AG-UI Protocol.

Implementation lives in cohesive sub-modules under `saas_agent.agent_runtime.runner/`:
- `tree_utils`: LangGraph registry, shallow cloning, tool sanitization, AGUIToolset binding
- `blueprint_cache`: LRU blueprint cache, pooled MCP leases, Redis Pub/Sub invalidation
- `node_builder`: per-node instructions, tools, skills, KB, RemoteA2aAgent, ManagedAgent tools
- `tree_builder`: `build_adk_agent_tree` and ADK 2.0 template dispatch
- `app_assembly`: ADK `App`, `Runner`, `RunConfig`, compaction, context cache, plugins, MCP server
- `event_helpers`: whitespace guard, interrupt construction, supplemental events, state filtering
- `a2ui_bridge`: A2UI setup, resume snapshot collection, and per-stream tag/snapshot bridge
- `stream_executor`: single-track direct `Runner.run_async` streaming loop & `run_agui_stream`
- `recovery`: HITL/credential resume gating, invocation recovery, and session rewind
- `live_runner`: Live BIDI architecture detection, validation, and `run_live_stream`

All historical symbols remain re-exported here for 100% backward compatibility.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from typing import Any, Optional

from google.adk.artifacts import BaseArtifactService, InMemoryArtifactService
from google.adk.auth.credential_service.base_credential_service import (
    BaseCredentialService,
)
from google.adk.auth.credential_service.in_memory_credential_service import (
    InMemoryCredentialService,
)
from google.adk.memory.base_memory_service import BaseMemoryService

from saas_agent.agent_runtime.mcp_skills import _PooledMcpToolset
from saas_agent.agent_runtime.model_router import resolve_adk_model
from saas_agent.agent_runtime.runner.app_assembly import _AppAssemblyMixin
from saas_agent.agent_runtime.runner.blueprint_cache import (
    _BlueprintCacheEntry,
    _BlueprintCacheMixin,
)
from saas_agent.agent_runtime.runner.event_helpers import (
    _WhitespaceMessageGuard,
    _build_interrupt_for_tool_call,
    _extract_adk_supplemental_agui_events,
)
from saas_agent.agent_runtime.runner.live_runner import _LiveRunnerMixin
from saas_agent.agent_runtime.runner.node_builder import (
    _NodeBuilderMixin,
    _OPENAI_REASONING_PROVIDERS,
    _resolve_planner,
)
from saas_agent.agent_runtime.runner.recovery import (
    _AGUIProtocolGateError,
    _RecoveryMixin,
    _format_resume_entry_payload,
    _parse_tool_result_dict,
)
from saas_agent.agent_runtime.runner.stream_executor import _StreamExecutorMixin
from saas_agent.agent_runtime.runner.tree_builder import _AgentTreeBuilderMixin
from saas_agent.agent_runtime.runner.tree_utils import (
    _LANGGRAPH_REGISTRY,
    _collect_output_schema_agent_names,
    _ensure_default_langgraph_registered,
    _replace_agui_toolsets_in_tree,
    _resolve_registered_langgraph,
    _sanitize_adk_agent_name,
    _sanitize_agent_tree_tools,
    _shallow_copy_agent_tree,
    _shallow_copy_workflow_graph,
    _tool_declaration_name,
    _tree_contains_agui_toolset,
    get_transfer_targets,
    register_langgraph,
)
from saas_agent.agent_runtime.session_adapter import AppScopedSessionAdapter
from saas_agent.config import Settings, get_settings
from saas_agent.domain.exceptions import DomainError


class ADKRunnerAdapter(
    _BlueprintCacheMixin,
    _NodeBuilderMixin,
    _AgentTreeBuilderMixin,
    _AppAssemblyMixin,
    _StreamExecutorMixin,
    _RecoveryMixin,
    _LiveRunnerMixin,
):
    """Builds and runs app-scoped ADK Apps with `ResumabilityConfig(is_resumable=True)`."""

    def __init__(
        self,
        session_adapter: AppScopedSessionAdapter,
        memory_service: Optional[BaseMemoryService] = None,
        artifact_service: Optional[BaseArtifactService] = None,
        credential_service: Optional[BaseCredentialService] = None,
        knowledge_service: Optional[Any] = None,
        media_service: Optional[Any] = None,
        db_manager: Optional[Any] = None,
        settings: Optional[Settings] = None,
    ) -> None:
        self._session_adapter = session_adapter
        self._memory_service = memory_service
        self._knowledge_service = knowledge_service
        self._media_service = media_service
        self._db_manager = (
            db_manager
            or getattr(knowledge_service, "_db", None)
            or getattr(memory_service, "_db", None)
        )
        self._settings = settings or get_settings()
        if self._settings.is_production:
            if isinstance(artifact_service, InMemoryArtifactService):
                raise DomainError(
                    "Production mode requires a persistent BaseArtifactService "
                    "(InMemoryArtifactService is prohibited)."
                )
            if isinstance(credential_service, InMemoryCredentialService):
                raise DomainError(
                    "Production mode requires a persistent BaseCredentialService "
                    "(InMemoryCredentialService is prohibited)."
                )
        self._artifact_service: BaseArtifactService = (
            artifact_service or InMemoryArtifactService()
        )
        self._credential_service: BaseCredentialService = (
            credential_service or InMemoryCredentialService()
        )
        self._blueprint_cache: OrderedDict[tuple[Any, ...], _BlueprintCacheEntry] = OrderedDict()
        self._entry_by_node_id: dict[int, _BlueprintCacheEntry] = {}
        self._retired_entries: set[_BlueprintCacheEntry] = set()
        self._evicted_toolsets: list[_PooledMcpToolset] = []
        self._pending_eviction_tasks: set[asyncio.Task[Any]] = set()
        self._invalidation_task: Optional[asyncio.Task[None]] = None


__all__ = [
    "ADKRunnerAdapter",
    "resolve_adk_model",
    "_LANGGRAPH_REGISTRY",
    "register_langgraph",
    "_ensure_default_langgraph_registered",
    "_resolve_registered_langgraph",
    "_OPENAI_REASONING_PROVIDERS",
    "_resolve_planner",
    "_WhitespaceMessageGuard",
    "_build_interrupt_for_tool_call",
    "_extract_adk_supplemental_agui_events",
    "_AGUIProtocolGateError",
    "_parse_tool_result_dict",
    "_format_resume_entry_payload",
    "_shallow_copy_workflow_graph",
    "_shallow_copy_agent_tree",
    "_tool_declaration_name",
    "_sanitize_agent_tree_tools",
    "_sanitize_adk_agent_name",
    "_collect_output_schema_agent_names",
    "_tree_contains_agui_toolset",
    "_replace_agui_toolsets_in_tree",
    "get_transfer_targets",
    "_BlueprintCacheEntry",
]
