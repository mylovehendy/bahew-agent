"""Typed Unified Agent Specification Resolver (`AgentNodeSpec`).

Normalizes both root `AgentModel` configurations and nested `sub_agents` /
declarative `workflow.nodes` into a single canonical Pydantic v2 model so
every LLM node shares the exact same ADK capability surface without duplication.
"""

from __future__ import annotations

import re
from typing import Any, Literal, Optional, Sequence

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from saas_agent.agent_runtime.safety_judge import LLM_SAFETY_JUDGE_PLUGIN_TYPES
from saas_agent.domain.exceptions import DomainError, PermissionDeniedError
from saas_agent.domain.models import AgentModel

FORBIDDEN_TENANT_HTTP_OPTIONS_KEYS: frozenset[str] = frozenset(
    {
        "base_url",
        "base_url_resource_scope",
        "headers",
        "client_args",
        "async_client_args",
        "httpx_client",
        "httpx_async_client",
        "aiohttp_client",
    }
)


def validate_tenant_http_options(
    raw_http: Any,
    *,
    field_path: str,
) -> Any:
    """Validate tenant-supplied `HttpOptions`, blocking SSRF/credential-exfiltration fields."""
    if raw_http is None:
        return None
    from google.genai import types

    if isinstance(raw_http, types.HttpOptions):
        for key in FORBIDDEN_TENANT_HTTP_OPTIONS_KEYS:
            if getattr(raw_http, key, None) is not None:
                raise PermissionDeniedError(
                    f"{field_path}.{key} is not permitted in tenant agent config"
                )
        return raw_http
    if isinstance(raw_http, dict):
        for key in FORBIDDEN_TENANT_HTTP_OPTIONS_KEYS:
            if raw_http.get(key) is not None:
                raise PermissionDeniedError(
                    f"{field_path}.{key} is not permitted in tenant agent config"
                )
        try:
            return types.HttpOptions.model_validate(raw_http)
        except ValidationError as exc:
            raise DomainError(f"Invalid {field_path}: {exc}") from exc
    raise DomainError(f"Invalid {field_path}: expected an object/dict")

CALLBACK_SLOT_KEYS: tuple[str, ...] = (
    "before_agent_callback",
    "after_agent_callback",
    "before_model_callback",
    "after_model_callback",
    "before_tool_callback",
    "after_tool_callback",
    "on_model_error_callback",
    "on_tool_error_callback",
)

_TYPO_CONFIG_KEYS: dict[str, str] = {
    "callback": "callbacks",
    "mcp_server": "mcp_servers",
    "skill": "skills",
    "sub_agent": "sub_agents",
    "a2a_agent": "a2a_agents",
    "event_compaction": "events_compaction",
    "knowledge_filter": "knowledge_filters",
    "memory_topic": "memory_topics",
    "a2ui_config": "a2ui",
    "live_config": "live",
}

_ENVIRONMENT_TOOL_MISCONFIG_ALIASES: dict[str, str] = {
    "execute": "Execute",
    "writefile": "WriteFile",
    "write_file": "WriteFile",
    "readfile": "ReadFile",
    "read_file": "ReadFile",
    "editfile": "EditFile",
    "edit_file": "EditFile",
    "e2b": "e2b",
    "environment": "environment",
    "local_environment": "local_environment",
    "environmenttoolset": "EnvironmentToolset",
    "environment_toolset": "EnvironmentToolset",
}


def _validate_enabled_tools_no_environment_aliases(
    enabled_tools: Any,
    *,
    location: str,
) -> None:
    """Reject ADK EnvironmentToolset tool names mistakenly placed in `enabled_tools`."""
    if not enabled_tools or not isinstance(enabled_tools, (list, tuple, set)):
        return
    for item in enabled_tools:
        if not isinstance(item, str):
            continue
        raw = item.strip()
        if not raw:
            continue
        if raw.lower() in _ENVIRONMENT_TOOL_MISCONFIG_ALIASES:
            raise DomainError(
                f"Tool '{raw}' in {location} belongs to ADK EnvironmentToolset and cannot be "
                "enabled via 'enabled_tools'. Configure 'config.environments' instead "
                '(e.g. {"environments": [{"type": "e2b", "scope": "session"}]}).'
            )


def sanitize_adk_agent_name(slug: str) -> str:
    """Ensure an ADK node name is a valid non-reserved Python identifier (`<= 64` chars)."""
    cleaned = re.sub(r"[^a-zA-Z0-9_]", "_", slug.strip())
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"agent_{cleaned}"
    cleaned = cleaned[:64]
    if cleaned == "user":
        return "user_agent"
    return cleaned


def _check_dict_list(items: Any, *, field_name: str) -> list[dict[str, Any]]:
    if items is None:
        return []
    if not isinstance(items, list):
        raise DomainError(f"Agent config '{field_name}' must be a list of objects")
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise DomainError(
                f"Agent config '{field_name}[{idx}]' must be a JSON object/dict, got {type(item).__name__}"
            )
        out.append(dict(item))
    return out


class A2aAgentSpec(BaseModel):
    """Configuration for attaching a remote A2A agent as sub-agent or `AgentTool`."""

    model_config = ConfigDict(extra="allow")

    name: str = "remote_a2a"
    agent_card: Any
    description: Optional[str] = None
    use_as_tool: bool = False
    kind: Optional[str] = None
    mode: Optional[Literal["task"]] = None
    timeout: Optional[float] = Field(default=None, gt=0.0)
    full_history_when_stateless: bool = False
    use_legacy: bool = True
    auth_scheme: Optional[dict[str, Any]] = None
    auth_credential: Optional[dict[str, Any]] = None
    credential_key: Optional[str] = None
    file_uri_policy: Optional[Any] = None

    @model_validator(mode="after")
    def _validate_card(self) -> "A2aAgentSpec":
        if not self.agent_card:
            raise DomainError("RemoteA2aAgent requires 'agent_card'")
        return self


class DelegationConfigSpec(BaseModel):
    """Per-agent dynamic delegation configuration bounded by server Settings ceilings."""

    model_config = ConfigDict(extra="forbid")

    max_depth: Optional[int] = Field(default=None, ge=1, le=16)
    max_concurrency: Optional[int] = Field(default=None, ge=1, le=64)
    max_total_subagents: Optional[int] = Field(default=None, ge=1, le=256)
    default_timeout_seconds: Optional[float] = Field(default=None, gt=0.0, le=3600.0)
    max_subagent_tokens: Optional[int] = Field(default=None, ge=1)
    max_delegation_tokens: Optional[int] = Field(default=None, ge=1)
    max_llm_calls_per_subagent: Optional[int] = Field(default=None, ge=1, le=100)
    allowed_spawn_tools: Optional[list[str]] = None
    allow_model_override: bool = True
    allowed_models: Optional[list[str]] = None
    inherit_memory: bool = False
    inherit_artifacts: bool = False
    inherit_knowledge_bases: bool = False
    allow_background_subagents: bool = True
    max_background_subagents: Optional[int] = Field(default=None, ge=1, le=64)
    allow_hitl_resurface: bool = False


class KnowledgeFilterFieldSpec(BaseModel):
    """Schema declaration for an LLM-selectable metadata filter field on `search_knowledge_base`."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=64)
    type: Literal["string", "integer", "number", "boolean", "array"] = "string"
    description: Optional[str] = None
    enum: Optional[list[Any]] = None


class KnowledgeFilterConfigSpec(BaseModel):
    """Metadata filtering policy for Knowledge Base retrieval (state guardrails + Agentic RAG)."""

    model_config = ConfigDict(extra="forbid")

    fixed_filters: dict[str, Any] = Field(default_factory=dict)
    state_filters: dict[str, str] = Field(default_factory=dict)
    require_state_filters: bool = False
    allow_llm_override_fields: list[str] = Field(default_factory=list)
    llm_filter_fields: list[KnowledgeFilterFieldSpec] = Field(default_factory=list)
    allow_dynamic_filters: bool = False
    fusion_mode: Literal["weighted", "rrf"] = "weighted"
    enable_generative_answer: bool = False
    score_threshold: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    max_context_chars: Optional[int] = Field(default=None, ge=500, le=200_000)

    @model_validator(mode="after")
    def _validate_knowledge_filters(self) -> "KnowledgeFilterConfigSpec":
        from saas_agent.memory_engine.knowledge_service import _normalize_kb_filter_config

        _normalize_kb_filter_config(self)
        return self


class EventsCompactionSpec(BaseModel):
    """Strict specification for ADK `EventsCompactionConfig` + `SaasLlmEventSummarizer`."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    compaction_interval: Optional[int] = Field(default=None, gt=0)
    overlap_size: Optional[int] = Field(default=None, ge=0)
    token_threshold: Optional[int] = Field(default=None, gt=0)
    window_fraction: Optional[float] = Field(default=None, gt=0.0, lt=1.0)
    model_context_window: Optional[int] = Field(default=None, gt=0)
    event_retention_size: Optional[int] = Field(default=None, ge=0)
    summarizer_model_provider: Optional[str] = None
    summarizer_model_name: Optional[str] = None
    summarizer_model_config: Optional[dict[str, Any]] = None
    summarizer_fallback_models: Optional[list[Any]] = None
    prompt_template: Optional[str] = None
    prompt_preset: Optional[Literal["default", "structured_anchored"]] = None
    pre_compaction_memory_flush: bool = False
    api_key: Optional[str] = None
    api_base: Optional[str] = None

    @model_validator(mode="after")
    def _validate_compaction_rules(self) -> "EventsCompactionSpec":
        if self.summarizer_model_provider is not None and not str(self.summarizer_model_provider).strip():
            raise ValueError("summarizer_model_provider must not be empty")
        if self.summarizer_model_name is not None and not str(self.summarizer_model_name).strip():
            raise ValueError("summarizer_model_name must not be empty")
        if self.prompt_template is not None:
            tpl = str(self.prompt_template)
            if not tpl.strip():
                raise ValueError("prompt_template must not be empty")
            if "{conversation_history}" not in tpl:
                raise ValueError(
                    "prompt_template must contain the '{conversation_history}' placeholder"
                )
            try:
                tpl.format(conversation_history="sample")
            except (KeyError, ValueError, IndexError) as exc:
                raise ValueError(f"Invalid prompt_template format string: {exc}") from exc
        if self.prompt_preset == "structured_anchored" and self.prompt_template is not None:
            raise ValueError(
                "prompt_preset='structured_anchored' cannot be combined with custom prompt_template"
            )

        if self.token_threshold is not None and self.window_fraction is not None:
            raise ValueError(
                "events_compaction cannot specify both 'token_threshold' and 'window_fraction'"
            )
        if self.model_context_window is not None and self.window_fraction is None:
            raise ValueError("model_context_window requires window_fraction")

        if not self.enabled:
            return self

        if self.overlap_size is not None and self.compaction_interval is None:
            raise ValueError("overlap_size requires compaction_interval")
        has_token_trigger = (
            self.token_threshold is not None or self.window_fraction is not None
        )
        if self.event_retention_size is not None and not has_token_trigger:
            raise ValueError(
                "event_retention_size requires token_threshold or window_fraction"
            )
        if self.compaction_interval is None and not has_token_trigger:
            raise ValueError(
                "events_compaction requires at least one trigger: "
                "'token_threshold', 'window_fraction', or 'compaction_interval'"
            )
        return self


class A2uiConfigSpec(BaseModel):
    """Strict specification for A2UI (Agent-to-UI) dynamic UI generation and catalog negotiation."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    mode: Literal["tool", "prompt", "hybrid"] = "tool"
    protocol_version: Literal["v0.9", "1.0", "v1.0"] = "1.0"
    catalog: str = "universal"
    inference_format: Literal["direct_json", "express"] = "direct_json"
    allowed_components: Optional[list[str]] = None
    custom_catalogs: list[dict[str, Any]] = Field(default_factory=list)
    accepts_inline_catalogs: bool = False
    default_surface_id: str = Field(default="main", min_length=1, max_length=128)
    include_examples: bool = True
    role_description: Optional[str] = None
    workflow_description: Optional[str] = None
    ui_description: Optional[str] = None
    max_attempts: int = Field(default=3, ge=1, le=6)
    attempt_timeout_seconds: float = Field(default=50.0, ge=5.0, le=180.0)
    total_timeout_seconds: float = Field(default=95.0, ge=10.0, le=240.0)
    max_calls_per_run: int = Field(default=2, ge=1, le=5)
    min_remaining_run_seconds: float = Field(default=60.0, ge=0.0, le=240.0)
    subagent_max_tokens: Optional[int] = Field(default=4096, ge=256, le=16384)
    subagent_reasoning_effort: Optional[str] = Field(default="none")
    guidelines: Optional[dict[str, str]] = None

    @model_validator(mode="after")
    def _validate_a2ui_spec(self) -> "A2uiConfigSpec":
        if not self.enabled:
            return self
        from saas_agent.agent_runtime.a2ui_service import SaasA2uiSchemaManager

        SaasA2uiSchemaManager(
            catalog=self.catalog,
            protocol_version=self.protocol_version,
            inference_format=self.inference_format,
            allowed_components=self.allowed_components,
            custom_catalogs=self.custom_catalogs,
            accepts_inline_catalogs=self.accepts_inline_catalogs,
            default_surface_id=self.default_surface_id,
        )
        return self


class LiveSttConfigSpec(BaseModel):
    """Speech-to-text configuration for ADK `CascadeLive` ingress."""

    model_config = ConfigDict(extra="forbid")

    provider: str = "gemini"
    model: Optional[str] = None
    language_codes: Optional[list[str]] = None
    custom_vocabulary: Optional[list[str]] = None
    prompt: Optional[str] = None
    silence_duration_ms: Optional[int] = Field(default=None, ge=100, le=10000)
    disable_automatic_activity_detection: bool = False
    max_replay_ms: Optional[int] = Field(default=None, ge=0, le=60000)
    vad_silence_threshold_secs: Optional[float] = Field(default=None, ge=0.3, le=3.0)
    vad_threshold: Optional[float] = Field(default=None, ge=0.1, le=0.9)
    vad_energy_threshold: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    max_segment_seconds: Optional[float] = Field(default=None, gt=0.5, le=120.0)
    api_key: Optional[str] = None
    api_base: Optional[str] = None

    @model_validator(mode="after")
    def _validate_provider(self) -> "LiveSttConfigSpec":
        from saas_agent.agent_runtime.model_router import (
            is_supported_live_stt_provider,
            normalize_provider_name,
        )

        self.provider = normalize_provider_name(self.provider or "gemini")
        if not is_supported_live_stt_provider(self.provider):
            raise ValueError(f"Unsupported live.stt.provider: {self.provider!r}")
        return self


class LiveTtsConfigSpec(BaseModel):
    """Text-to-speech configuration for ADK `CascadeLive` egress."""

    model_config = ConfigDict(extra="forbid")

    provider: str = "gemini"
    model: Optional[str] = None
    voice: Optional[str] = None
    speech_config: Optional[dict[str, Any]] = None
    response_format: Optional[str] = None
    speed: Optional[float] = Field(default=None, ge=0.25, le=4.0)
    min_segment_chars: Optional[int] = Field(default=None, ge=0, le=2000)
    max_segment_chars: Optional[int] = Field(default=None, ge=1, le=4000)
    prefetch_segments: Optional[int] = Field(default=None, ge=0, le=8)
    sample_rate: Optional[int] = Field(default=None, ge=8000, le=48000)
    redact_patterns: list[str] = Field(default_factory=list)
    redact_replacement: str = "[REDACTED]"
    api_key: Optional[str] = None
    api_base: Optional[str] = None

    @model_validator(mode="after")
    def _validate_tts_spec(self) -> "LiveTtsConfigSpec":
        from saas_agent.agent_runtime.model_router import (
            is_supported_live_tts_provider,
            normalize_provider_name,
        )

        self.provider = normalize_provider_name(self.provider or "gemini")
        if not is_supported_live_tts_provider(self.provider):
            raise ValueError(f"Unsupported live.tts.provider: {self.provider!r}")
        for idx, pattern in enumerate(self.redact_patterns):
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(
                    f"Invalid regex in live.tts.redact_patterns[{idx}]: {exc}"
                ) from exc
        return self


class LiveConfigSpec(BaseModel):
    """Declarative live voice architecture configuration (`speech_to_speech` or `cascade`)."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["speech_to_speech", "cascade"] = "speech_to_speech"
    stt: Optional[LiveSttConfigSpec] = None
    tts: Optional[LiveTtsConfigSpec] = None
    idle_timeout_seconds: Optional[float] = Field(default=None, gt=0.0, le=3600.0)
    max_session_duration_seconds: Optional[float] = Field(
        default=None, gt=0.0, le=86400.0
    )
    tool_options: dict[str, dict[str, str]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_live_mode(self) -> "LiveConfigSpec":
        if self.mode == "speech_to_speech":
            if self.stt is not None or self.tts is not None:
                raise ValueError(
                    "live.stt and live.tts are only allowed when live.mode == 'cascade'"
                )
        elif self.mode == "cascade":
            if self.stt is None:
                self.stt = LiveSttConfigSpec()
            if self.tts is None:
                self.tts = LiveTtsConfigSpec()
        if self.tool_options:
            from google.genai import types

            valid_behaviors = {b.value for b in types.Behavior}
            valid_schedulings = {s.value for s in types.FunctionResponseScheduling}
            normalized_opts: dict[str, dict[str, str]] = {}
            for tool_name, opt in self.tool_options.items():
                if not isinstance(opt, dict):
                    raise ValueError(
                        f"live.tool_options['{tool_name}'] must be an object/dict"
                    )
                unknown_keys = set(opt.keys()) - {"behavior", "response_scheduling"}
                if unknown_keys:
                    raise ValueError(
                        f"Unsupported keys in live.tool_options['{tool_name}']: "
                        + ", ".join(sorted(unknown_keys))
                    )
                clean_opt: dict[str, str] = {}
                if opt.get("behavior") is not None:
                    b_val = str(opt["behavior"]).strip().upper()
                    if b_val not in valid_behaviors:
                        raise ValueError(
                            f"Invalid behavior {b_val!r} in live.tool_options['{tool_name}']; "
                            f"expected one of {sorted(valid_behaviors)}"
                        )
                    clean_opt["behavior"] = b_val
                if opt.get("response_scheduling") is not None:
                    s_val = str(opt["response_scheduling"]).strip().upper()
                    if s_val not in valid_schedulings:
                        raise ValueError(
                            f"Invalid response_scheduling {s_val!r} in live.tool_options['{tool_name}']; "
                            f"expected one of {sorted(valid_schedulings)}"
                        )
                    clean_opt["response_scheduling"] = s_val
                normalized_opts[str(tool_name)] = clean_opt
            self.tool_options = normalized_opts
        return self


class AgentNodeSpec(BaseModel):
    """Canonical capability spec shared by root Agents, Sub-Agents, and Workflow LLM nodes."""

    model_config = ConfigDict(extra="allow", arbitrary_types_allowed=True)

    name: str
    description: str = ""
    instruction: str = ""
    kind: str = "llm_agent"

    # Model & generation config
    model_provider: Optional[str] = None
    model_name: Optional[str] = None
    fallback_models: Optional[list[Any]] = None
    fallback_retriable_status_codes: Optional[list[int]] = None
    model_config_overrides: Optional[dict[str, Any]] = Field(
        default=None, alias="model_config"
    )
    temperature: Optional[float] = None
    generate_content_config: Optional[dict[str, Any]] = None

    # Tools, MCP, Skills, OpenAPI, Environments & Toolbox
    enabled_tools: list[str] = Field(default_factory=list)
    tools: list[Any] = Field(default_factory=list)
    registered_tool_slugs: list[str] = Field(default_factory=list)
    mcp_servers: list[dict[str, Any]] = Field(default_factory=list)
    remote_mcp_servers: list[dict[str, Any]] = Field(default_factory=list)
    skills: list[dict[str, Any]] = Field(default_factory=list)
    skill_discovery_mode: str = "lazy"
    skill_code_executor: Optional[Any] = None
    skill_additional_tools: Optional[list[str]] = None
    skill_script_timeout: Optional[int] = None
    skill_save_output_artifacts: bool = False
    skill_lifecycle: Optional[dict[str, Any]] = None
    skill_environment: Optional[dict[str, Any]] = None
    skill_registry: Optional[Any] = None
    skills_folder: Optional[str] = None
    openapi_tools: list[dict[str, Any]] = Field(default_factory=list)
    environments: list[dict[str, Any]] = Field(default_factory=list)
    toolbox_servers: list[dict[str, Any]] = Field(default_factory=list)

    # Capabilities & HITL
    artifacts_enabled: bool = False
    memory_enabled: bool = False
    memory_tools: Optional[list[str]] = None
    memory_topics: Optional[list[Any]] = None
    knowledge_base_ids: list[str] = Field(default_factory=list)
    knowledge_filters: Optional[KnowledgeFilterConfigSpec] = None
    enable_agui_frontend_tools: bool = True
    require_confirmation_tools: Optional[list[str]] = None

    # Native LlmAgent behavior fields
    static_instruction: Optional[Any] = None
    mcp_instruction: Optional[dict[str, Any]] = None
    include_contents: Optional[Literal["default", "none"]] = None
    mode: Optional[Literal["chat", "task", "single_turn"]] = None
    parallel_worker: Optional[bool] = None
    max_parallel_workers: Optional[int] = None
    disallow_transfer_to_parent: Optional[bool] = None
    disallow_transfer_to_peers: Optional[bool] = None
    input_schema: Optional[Any] = None
    output_schema: Optional[Any] = None
    output_key: Optional[str] = None
    planner: Optional[Any] = None
    code_executor: Optional[Any] = None

    # Callbacks
    callbacks: Optional[dict[str, Any]] = None
    before_agent_callback: Optional[Any] = None
    after_agent_callback: Optional[Any] = None
    before_model_callback: Optional[Any] = None
    after_model_callback: Optional[Any] = None
    before_tool_callback: Optional[Any] = None
    after_tool_callback: Optional[Any] = None
    on_model_error_callback: Optional[Any] = None
    on_tool_error_callback: Optional[Any] = None

    # Sub-agent / AgentTool / Workflow nesting
    use_as_tool: bool = False
    skip_summarization: bool = False
    include_plugins: bool = True
    propagate_grounding_metadata: bool = False
    sub_agents: list[Any] = Field(default_factory=list)
    a2a_agents: list[Any] = Field(default_factory=list)
    workflow: Optional[dict[str, Any]] = None
    delegation: Optional[DelegationConfigSpec] = None
    events_compaction: Optional[EventsCompactionSpec] = None
    a2ui: Optional[A2uiConfigSpec] = None
    live: Optional[LiveConfigSpec] = None

    @field_validator("memory_topics")
    @classmethod
    def _validate_memory_topics(cls, value: Any) -> Optional[list[Any]]:
        if value is None:
            return None
        from saas_agent.memory_engine.postgres_memory_service import normalize_memory_topics

        normalize_memory_topics(value)
        return list(value)

    @field_validator("fallback_retriable_status_codes", mode="before")
    @classmethod
    def _validate_fallback_retriable_status_codes(
        cls, value: Any
    ) -> Optional[list[int]]:
        if value is None:
            return None
        if isinstance(value, (str, bytes, bytearray)) or not isinstance(
            value, (list, tuple, set, frozenset)
        ):
            raise ValueError(
                "fallback_retriable_status_codes must be a list of integer HTTP status codes."
            )
        validated: list[int] = []
        for item in value:
            if isinstance(item, bool) or not isinstance(item, int):
                raise ValueError(
                    "Each fallback_retriable_status_codes entry must be an integer HTTP status code."
                )
            if item < 100 or item > 599:
                raise ValueError(
                    f"Invalid HTTP status code in fallback_retriable_status_codes: {item}"
                )
            validated.append(item)
        return validated

    @model_validator(mode="after")
    def _validate_parallel_worker_settings(self) -> "AgentNodeSpec":
        if self.max_parallel_workers is not None:
            if not self.parallel_worker:
                raise ValueError(
                    "max_parallel_workers can only be set when parallel_worker is True."
                )
            if self.max_parallel_workers < 1 or self.max_parallel_workers > 32:
                raise ValueError("max_parallel_workers must be between 1 and 32.")
        return self

    @model_validator(mode="before")
    @classmethod
    def _reject_typo_keys_and_validate_containers(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        for wrong_key, right_key in _TYPO_CONFIG_KEYS.items():
            if wrong_key in data and right_key not in data:
                raise DomainError(
                    f"Unknown agent config key '{wrong_key}'; did you mean '{right_key}'?"
                )
        normalized = dict(data)
        for key in (
            "mcp_servers",
            "remote_mcp_servers",
            "openapi_tools",
            "environments",
            "toolbox_servers",
        ):
            if key in normalized and normalized[key] is not None:
                normalized[key] = _check_dict_list(normalized[key], field_name=key)
        if "skills" in normalized and normalized["skills"] is not None:
            if not isinstance(normalized["skills"], list):
                raise DomainError("Agent config 'skills' must be a list")
        if "knowledge_base_ids" in normalized and normalized["knowledge_base_ids"] is not None:
            if not isinstance(normalized["knowledge_base_ids"], list):
                raise DomainError("Agent config 'knowledge_base_ids' must be a list")
        if "memory_tools" in normalized and normalized["memory_tools"] is not None:
            if not isinstance(normalized["memory_tools"], list):
                raise DomainError("Agent config 'memory_tools' must be a list")
        if "callbacks" in normalized and normalized["callbacks"] is not None:
            if not isinstance(normalized["callbacks"], dict):
                raise DomainError("Agent config 'callbacks' must be a dictionary")
        if "sub_agents" in normalized and normalized["sub_agents"] is not None:
            _check_dict_list(normalized["sub_agents"], field_name="sub_agents")
        if "a2a_agents" in normalized and normalized["a2a_agents"] is not None:
            _check_dict_list(normalized["a2a_agents"], field_name="a2a_agents")
        if "skill_environment" in normalized and normalized["skill_environment"] is not None:
            if not isinstance(normalized["skill_environment"], dict):
                raise DomainError("Agent config 'skill_environment' must be an object/dict")
        if "events_compaction" in normalized and isinstance(normalized["events_compaction"], dict):
            if len(normalized["events_compaction"]) == 0:
                normalized["events_compaction"] = None
        if "live" in normalized and isinstance(normalized["live"], dict):
            if len(normalized["live"]) == 0:
                normalized["live"] = None
        return normalized

    @property
    def sanitized_name(self) -> str:
        return sanitize_adk_agent_name(self.name)

    @property
    def has_ephemeral_resources(self) -> bool:
        return bool(
            self.environments or self.skill_environment is not None or self.toolbox_servers
        )

    def to_runtime_cfg(self) -> dict[str, Any]:
        """Return a unified config dict compatible with downstream resolvers."""
        raw = self.model_dump(by_alias=True, exclude_none=True)
        # Preserve original Python instances in `tools` or `callbacks` if present
        raw["tools"] = list(self.tools)
        for slot in CALLBACK_SLOT_KEYS:
            val = getattr(self, slot, None)
            if val is not None:
                raw[slot] = val
        if self.callbacks is not None:
            raw["callbacks"] = self.callbacks
        if self.planner is not None:
            raw["planner"] = self.planner
        if self.code_executor is not None:
            raw["code_executor"] = self.code_executor
        return raw

    @classmethod
    def from_agent_model(cls, agent_model: AgentModel) -> "AgentNodeSpec":
        """Build the root `AgentNodeSpec` from an ORM `AgentModel`."""
        cfg = dict(agent_model.config or {})
        payload: dict[str, Any] = {
            **cfg,
            "name": sanitize_adk_agent_name(agent_model.slug),
            "description": agent_model.description or "",
            "instruction": agent_model.system_instruction or "",
            "model_provider": agent_model.model_provider,
            "model_name": agent_model.model_name,
            "temperature": agent_model.temperature,
            "memory_enabled": bool(agent_model.memory_enabled),
            "enabled_tools": list(agent_model.enabled_tools or []),
            "skills": list(agent_model.skills or []),
            "mcp_servers": list(agent_model.mcp_servers or []),
        }
        try:
            return cls.model_validate(payload)
        except ValidationError as exc:
            raise DomainError(f"Invalid agent configuration for '{agent_model.slug}': {exc}") from exc

    @classmethod
    def from_child_dict(
        cls,
        node_spec: dict[str, Any],
        *,
        parent_provider: str,
        parent_model_name: str,
        parent_instruction: str,
        default_enable_agui_frontend_tools: bool = True,
    ) -> "AgentNodeSpec":
        """Normalize a Sub-Agent or Workflow LLM node dict with independent capabilities."""
        if not isinstance(node_spec, dict) or not node_spec.get("name"):
            raise DomainError("Each sub_agent / workflow LLM node requires a non-empty 'name'")
        merged = dict(node_spec)
        merged["name"] = sanitize_adk_agent_name(str(node_spec["name"]))
        merged.setdefault("description", f"Sub-agent {merged['name']}")
        if "instruction" not in merged:
            merged["instruction"] = str(node_spec.get("system_instruction") or parent_instruction)
        if not merged.get("model_provider"):
            merged["model_provider"] = parent_provider
        if not merged.get("model_name"):
            # Only inherit parent model_name when using parent's provider
            if merged["model_provider"] == parent_provider:
                merged["model_name"] = parent_model_name
        merged.setdefault("enable_agui_frontend_tools", default_enable_agui_frontend_tools)
        try:
            return cls.model_validate(merged)
        except ValidationError as exc:
            raise DomainError(
                f"Invalid sub_agent/node configuration for '{merged.get('name')}': {exc}"
            ) from exc


def validate_agent_config_payload(
    *,
    config: Optional[dict[str, Any]] = None,
    enabled_tools: Optional[Sequence[Any]] = None,
    mcp_servers: Optional[Sequence[Any]] = None,
    skills: Optional[Sequence[Any]] = None,
    plugins: Optional[Sequence[Any]] = None,
    slug: str = "agent",
    template_type: Optional[str] = None,
    model_provider: Optional[str] = None,
    model_name: Optional[str] = None,
) -> None:
    """Validate API-level Agent payloads before persistence without silently dropping misconfigs."""
    cfg = dict(config or {})
    if "registered_tool_ids" in cfg and "registered_tool_slugs" not in cfg:
        raise DomainError(
            "Unknown agent config key 'registered_tool_ids'; did you mean 'registered_tool_slugs'?"
        )
    run_cfg = cfg.get("run_config")
    if isinstance(run_cfg, dict) and run_cfg.get("http_options") is not None:
        validate_tenant_http_options(
            run_cfg["http_options"],
            field_path="run_config.http_options",
        )
    ctx_cache_cfg = cfg.get("context_cache")
    if isinstance(ctx_cache_cfg, dict) and ctx_cache_cfg.get("create_http_options") is not None:
        validate_tenant_http_options(
            ctx_cache_cfg["create_http_options"],
            field_path="context_cache.create_http_options",
        )
    from saas_agent.agent_runtime.plugins import validate_tenant_plugin_specs
    from saas_agent.config import get_settings

    settings = get_settings()
    allow_unsafe_host_plugins = bool(
        not settings.is_production and settings.allow_local_environment
    )
    if plugins is not None:
        validate_tenant_plugin_specs(
            plugins,
            allow_unsafe_host_plugins=allow_unsafe_host_plugins,
        )
    if isinstance(cfg.get("plugins"), list):
        validate_tenant_plugin_specs(
            cfg["plugins"],
            allow_unsafe_host_plugins=allow_unsafe_host_plugins,
        )
    if enabled_tools is not None:
        _validate_enabled_tools_no_environment_aliases(
            list(enabled_tools),
            location="enabled_tools",
        )
    for node_cfg in _walk_spec_dicts(cfg):
        if "registered_tool_ids" in node_cfg and "registered_tool_slugs" not in node_cfg:
            raise DomainError(
                "Unknown agent config key 'registered_tool_ids'; did you mean 'registered_tool_slugs'?"
            )
        node_label = str(node_cfg.get("name") or "config")
        _validate_enabled_tools_no_environment_aliases(
            node_cfg.get("enabled_tools"),
            location=f"{node_label}.enabled_tools",
        )
    payload: dict[str, Any] = {
        **cfg,
        "name": sanitize_adk_agent_name(slug or "agent"),
        "enabled_tools": (
            list(enabled_tools)
            if enabled_tools is not None
            else list(cfg.get("enabled_tools") or [])
        ),
        "mcp_servers": list(mcp_servers or []),
        "skills": list(skills or []),
    }
    if model_provider and "model_provider" not in payload:
        payload["model_provider"] = model_provider
    if model_name and "model_name" not in payload:
        payload["model_name"] = model_name
    try:
        spec = AgentNodeSpec.model_validate(payload)
        eff_template = (template_type or "llm_assistant").strip().lower()
        if eff_template == "llm_assistant" and spec.mode == "single_turn":
            raise DomainError(
                "Root llm_assistant agent cannot use mode='single_turn'; use 'chat' or 'task' "
                "(single_turn is only for sub-agents or workflow nodes)."
            )
        if spec.events_compaction is not None and spec.events_compaction.enabled:
            comp = spec.events_compaction
            if comp.summarizer_model_provider and not comp.summarizer_model_name:
                from saas_agent.config import get_settings

                effective_provider = model_provider or spec.model_provider
                default_provider = get_settings().default_model_provider
                if comp.summarizer_model_provider not in (
                    effective_provider,
                    default_provider,
                ):
                    raise DomainError(
                        f"events_compaction sets summarizer_model_provider='{comp.summarizer_model_provider}' "
                        "without specifying 'summarizer_model_name'"
                    )
        for sub in spec.sub_agents:
            AgentNodeSpec.from_child_dict(
                sub,
                parent_provider=spec.model_provider or "mock",
                parent_model_name=spec.model_name or "mock-adk-model",
                parent_instruction=spec.instruction or "",
            )
        for a2a in spec.a2a_agents:
            A2aAgentSpec.model_validate(a2a)
    except ValidationError as exc:
        raise DomainError(f"Invalid agent configuration: {exc}") from exc


def _walk_spec_dicts(
    root_cfg: dict[str, Any],
) -> list[dict[str, Any]]:
    """Collect root config plus all nested `sub_agents` and declarative `workflow.nodes`."""
    collected: list[dict[str, Any]] = []
    stack: list[dict[str, Any]] = [root_cfg]
    seen_ids: set[int] = set()
    while stack:
        cur = stack.pop()
        if id(cur) in seen_ids:
            continue
        seen_ids.add(id(cur))
        collected.append(cur)
        for sub in cur.get("sub_agents") or []:
            if isinstance(sub, dict):
                stack.append(sub)
        wf = cur.get("workflow")
        if isinstance(wf, dict):
            for node in wf.get("nodes") or []:
                if isinstance(node, dict):
                    stack.append(node)
    return collected


def tree_has_ephemeral_resources(agent_model: AgentModel) -> bool:
    """Return True if root or ANY nested sub-agent/workflow node uses non-cacheable resources."""
    cfg = agent_model.config or {}
    for node_cfg in _walk_spec_dicts(cfg):
        if (
            node_cfg.get("environments")
            or node_cfg.get("skill_environment")
            or node_cfg.get("toolbox_servers")
            or node_cfg.get("skill_registry")
        ):
            return True
    return False


def tree_has_memory_enabled(agent_model: AgentModel) -> bool:
    """Return True if root or ANY nested sub-agent/workflow node enables memory."""
    if bool(agent_model.memory_enabled):
        return True
    for node_cfg in _walk_spec_dicts(agent_model.config or {}):
        if bool(node_cfg.get("memory_enabled")):
            return True
    return False


def collect_agent_provider_targets(
    agent_model: AgentModel,
    *,
    default_events_compaction: Optional[dict[str, Any]] = None,
) -> list[tuple[str, Optional[str]]]:
    """Return unique `(model_provider, model_name)` pairs needed across the full agent tree."""
    targets: list[tuple[str, Optional[str]]] = []
    seen: set[tuple[str, Optional[str]]] = set()

    def _add(provider: Optional[str], model_name: Optional[str]) -> None:
        if not provider:
            return
        norm_p = str(provider).strip()
        norm_m = str(model_name).strip() if model_name else None
        key = (norm_p, norm_m)
        if key not in seen:
            seen.add(key)
            targets.append(key)

    def _add_compaction_targets(
        comp: Any,
        *,
        fallback_provider: Optional[str],
    ) -> None:
        if not isinstance(comp, dict) or comp.get("enabled") is False or not comp:
            return
        sum_provider = comp.get("summarizer_model_provider") or fallback_provider
        sum_model = comp.get("summarizer_model_name")
        if comp.get("summarizer_model_provider") or sum_model:
            _add(
                str(sum_provider) if sum_provider else None,
                str(sum_model) if sum_model else None,
            )
        for fb in comp.get("summarizer_fallback_models") or ():
            if isinstance(fb, str) and fb.strip():
                _add(str(sum_provider) if sum_provider else None, fb.strip())
            elif isinstance(fb, dict) and fb.get("model_name"):
                _add(
                    str(fb.get("model_provider") or sum_provider or ""),
                    str(fb["model_name"]),
                )

    _add(agent_model.model_provider, agent_model.model_name)
    if (agent_model.template_type or "").strip().lower() == "managed_agent" and (
        agent_model.model_provider or ""
    ).strip().lower() != "gemini":
        _add("gemini", None)
    root_cfg = agent_model.config or {}
    for node_cfg in _walk_spec_dicts(root_cfg):
        np = node_cfg.get("model_provider")
        nm = node_cfg.get("model_name")
        eff_prov = str(np) if np else agent_model.model_provider
        if np:
            _add(str(np), str(nm) if nm else None)
        elif nm:
            _add(eff_prov, str(nm))
        for fb in node_cfg.get("fallback_models") or ():
            if isinstance(fb, str) and fb.strip():
                _add(eff_prov, fb.strip())
            elif isinstance(fb, dict) and fb.get("model_name"):
                _add(
                    str(fb.get("model_provider") or eff_prov),
                    str(fb["model_name"]),
                )
        _add_compaction_targets(
            node_cfg.get("events_compaction"),
            fallback_provider=eff_prov,
        )
        mc_cfg = node_cfg.get("model_consult")
        if isinstance(mc_cfg, dict):
            mc_explicit_prov = mc_cfg.get("model_provider") or mc_cfg.get("advisor_model_provider")
            mc_model = mc_cfg.get("model") or mc_cfg.get("model_name")
            mc_model_str = str(mc_model).strip() if isinstance(mc_model, str) and mc_model.strip() else None
            if mc_explicit_prov:
                _add(str(mc_explicit_prov), mc_model_str)
            elif mc_model_str:
                _add(eff_prov, mc_model_str)
        live_cfg = node_cfg.get("live")
        if isinstance(live_cfg, dict) and str(live_cfg.get("mode") or "").strip().lower() == "cascade":
            for stage_key in ("stt", "tts"):
                stage_raw = live_cfg.get(stage_key)
                stage_dict = stage_raw if isinstance(stage_raw, dict) else {}
                stage_prov = str(stage_dict.get("provider") or "gemini").strip()
                if stage_prov and stage_prov.lower() != "mock":
                    stage_model = stage_dict.get("model")
                    _add(
                        stage_prov,
                        str(stage_model).strip() if stage_model else None,
                    )

    if not root_cfg.get("events_compaction") and default_events_compaction:
        _add_compaction_targets(
            default_events_compaction,
            fallback_provider=agent_model.model_provider,
        )

    all_plugin_specs: list[Any] = list(getattr(agent_model, "plugins", None) or ())
    if isinstance(root_cfg.get("plugins"), list):
        all_plugin_specs.extend(root_cfg["plugins"])
    for p_spec in all_plugin_specs:
        if isinstance(p_spec, str):
            if p_spec.strip().lower() in LLM_SAFETY_JUDGE_PLUGIN_TYPES:
                j_prov = str(agent_model.model_provider or "").strip()
                j_model = str(agent_model.model_name or "").strip() or None
                if j_prov:
                    _add(j_prov, j_model)
            continue
        if not isinstance(p_spec, dict) or p_spec.get("enabled") is False:
            continue
        p_type = str(p_spec.get("type") or p_spec.get("plugin") or p_spec.get("name") or "").strip().lower()
        if p_type not in LLM_SAFETY_JUDGE_PLUGIN_TYPES:
            continue
        p_cfg = dict(p_spec.get("config") or {})
        for k, v in p_spec.items():
            if k not in ("type", "plugin", "config", "enabled"):
                p_cfg.setdefault(k, v)
        if p_cfg.get("judge_llm") is not None:
            continue
        j_prov = str(p_cfg.get("model_provider") or agent_model.model_provider or "").strip()
        j_model = str(p_cfg.get("model_name") or agent_model.model_name or "").strip() or None
        if j_prov:
            _add(j_prov, j_model)

    return targets
