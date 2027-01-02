"""ADK App, RunConfig, compaction, context cache, plugin, and Runner assembly mixin."""

from __future__ import annotations

import logging
import re
from typing import Any, Optional
import uuid

from ag_ui_adk.config import PredictStateMapping
from google.adk import Runner
from google.adk.agents.context_cache_config import ContextCacheConfig
from google.adk.agents.run_config import (
    RunConfig as ADKRunConfig,
    StreamingMode,
    ToolThreadPoolConfig,
)
from google.adk.apps import App, ResumabilityConfig
from google.adk.apps.app import EventsCompactionConfig
from google.adk.artifacts import BaseArtifactService, InMemoryArtifactService
from google.adk.auth.credential_service.base_credential_service import (
    BaseCredentialService,
)
from google.adk.auth.credential_service.in_memory_credential_service import (
    InMemoryCredentialService,
)
from google.adk.memory.base_memory_service import BaseMemoryService
from google.adk.memory.in_memory_memory_service import InMemoryMemoryService
from google.adk.plugins import BasePlugin, ContextFilterPlugin
from google.adk.sessions.base_session_service import GetSessionConfig
from google.adk.telemetry.context import ContentCapturingMode, TelemetryConfig
from google.genai import types
from pydantic import ValidationError

from saas_agent.agent_runtime.agent_spec import (
    EventsCompactionSpec,
    validate_tenant_http_options,
)
from saas_agent.agent_runtime.model_router import compute_compaction_token_threshold
from saas_agent.agent_runtime.plugins import (
    AguiProtocolBridgePlugin,
    DelegationBudgetPlugin,
    KnowledgeGroundingPlugin,
    SaasLlmEventSummarizer,
    SubagentEventTracker,
    resolve_plugins,
    validate_tenant_plugin_specs,
)
from saas_agent.agent_runtime.runner import resolve_adk_model_compat
from saas_agent.agent_runtime.runner.tree_utils import _sanitize_adk_agent_name
from saas_agent.agent_runtime.safety_judge import LLM_SAFETY_JUDGE_PLUGIN_TYPES
from saas_agent.agent_runtime.session_adapter import (
    AppBoundMcpSessionService,
    AppScopedSessionAdapter,
    format_adk_app_name,
    format_adk_user_id,
)
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError
from saas_agent.domain.models import AgentModel

logger = logging.getLogger(__name__)


_MAX_TOOL_THREAD_POOL_WORKERS = 8

_CAPTURE_MODE_ALLOWS: dict[str, frozenset[str]] = {
    "NO_CONTENT": frozenset({"NO_CONTENT"}),
    "SPAN_ONLY": frozenset({"NO_CONTENT", "SPAN_ONLY"}),
    "EVENT_ONLY": frozenset({"NO_CONTENT", "EVENT_ONLY"}),
    "SPAN_AND_EVENT": frozenset({"NO_CONTENT", "SPAN_ONLY", "EVENT_ONLY", "SPAN_AND_EVENT"}),
}


def _tree_has_kb_tool(root_node: Any) -> bool:
    """Return True if any node in the ADK agent/workflow tree attaches `KnowledgeBaseRetrievalTool`."""
    from saas_agent.agent_runtime.runner.tree_utils import iter_agent_tree_nodes
    from saas_agent.memory_engine.knowledge_service import KnowledgeBaseRetrievalTool

    return any(
        isinstance(tool, KnowledgeBaseRetrievalTool)
        for node in iter_agent_tree_nodes(root_node)
        for tool in getattr(node, "tools", None) or ()
    )


class _AppAssemblyMixin:
    """Assembles ADK `App`, `Runner`, `RunConfig`, compaction, caching, plugins, and MCP servers."""

    _settings: Settings
    _session_adapter: AppScopedSessionAdapter
    _artifact_service: BaseArtifactService
    _credential_service: BaseCredentialService
    _memory_service: Optional[BaseMemoryService]

    def _has_active_compaction(self, agent_model: AgentModel) -> bool:
        agent_raw = (agent_model.config or {}).get("events_compaction")
        raw = (
            agent_raw
            if isinstance(agent_raw, dict) and agent_raw
            else self._settings.default_events_compaction
        )
        return isinstance(raw, dict) and bool(raw) and raw.get("enabled") is not False


    def _build_compaction_config(
        self,
        agent_model: AgentModel,
        *,
        api_key: Optional[str] = None,
        api_base: Optional[str] = None,
        provider_credentials: Optional[
            dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]]
        ] = None,
    ) -> Optional[EventsCompactionConfig]:
        agent_raw = (agent_model.config or {}).get("events_compaction")
        if agent_raw is not None and not isinstance(agent_raw, dict):
            raise DomainError("Agent config 'events_compaction' must be an object/dict")
        raw = (
            agent_raw
            if isinstance(agent_raw, dict) and agent_raw
            else self._settings.default_events_compaction
        )
        if not isinstance(raw, dict) or not raw:
            return None
        try:
            spec = EventsCompactionSpec.model_validate(raw)
        except ValidationError as exc:
            raise DomainError(f"Invalid events_compaction configuration: {exc}") from exc
        if not spec.enabled:
            return None

        sum_provider = str(spec.summarizer_model_provider or agent_model.model_provider)
        if spec.summarizer_model_name:
            sum_model_name = str(spec.summarizer_model_name)
        elif sum_provider == agent_model.model_provider:
            sum_model_name = str(agent_model.model_name)
        elif sum_provider == self._settings.default_model_provider:
            sum_model_name = str(self._settings.default_model_name)
        else:
            raise DomainError(
                f"events_compaction sets summarizer_model_provider='{sum_provider}' "
                "without specifying 'summarizer_model_name'"
            )
        sum_key, sum_base = self._resolve_node_credentials(
            node_provider=sum_provider,
            node_model_name=sum_model_name,
            root_provider=agent_model.model_provider,
            root_api_key=api_key,
            root_api_base=api_base,
            provider_credentials=provider_credentials,
            node_cfg=raw,
        )
        summarizer_llm = resolve_adk_model_compat(
            model_provider=sum_provider,
            model_name=sum_model_name,
            api_key=sum_key,
            api_base=sum_base,
            fallback_models=spec.summarizer_fallback_models,
            model_config=spec.summarizer_model_config,
            provider_credentials=provider_credentials,
            settings=self._settings,
        )
        kwargs: dict[str, Any] = {
            "summarizer": SaasLlmEventSummarizer(
                llm=summarizer_llm,
                prompt_template=spec.prompt_template,
                prompt_preset=spec.prompt_preset,
                pre_compaction_memory_flush=spec.pre_compaction_memory_flush,
                model_provider=sum_provider,
                model_name=sum_model_name,
            ),
        }
        if spec.compaction_interval is not None:
            kwargs["compaction_interval"] = int(spec.compaction_interval)
            kwargs["overlap_size"] = (
                int(spec.overlap_size) if spec.overlap_size is not None else 1
            )
        effective_token_threshold: Optional[int] = None
        if spec.token_threshold is not None:
            effective_token_threshold = int(spec.token_threshold)
        elif spec.window_fraction is not None:
            effective_token_threshold = compute_compaction_token_threshold(
                str(agent_model.model_provider),
                str(agent_model.model_name),
                window_fraction=float(spec.window_fraction),
                explicit_context_window=spec.model_context_window,
            )
        if effective_token_threshold is not None:
            kwargs["token_threshold"] = effective_token_threshold
            kwargs["event_retention_size"] = (
                int(spec.event_retention_size)
                if spec.event_retention_size is not None
                else 4
            )
        return EventsCompactionConfig(**kwargs)


    def _build_adk_run_config(
        self,
        agent_model: AgentModel,
        *,
        streaming_mode: StreamingMode = StreamingMode.SSE,
        overrides: Optional[dict[str, Any]] = None,
    ) -> ADKRunConfig:
        """Build ADK `RunConfig` with `TelemetryConfig`, `ToolThreadPoolConfig`, `GetSessionConfig`, and Live BIDI/tier options."""
        agent_cfg = agent_model.config or {}
        run_cfg_raw = agent_cfg.get("run_config")
        run_cfg_dict = dict(run_cfg_raw) if isinstance(run_cfg_raw, dict) else {}
        if isinstance(overrides, dict):
            for ok, ov in overrides.items():
                if (
                    ok == "custom_metadata"
                    and isinstance(ov, dict)
                    and isinstance(run_cfg_dict.get("custom_metadata"), dict)
                ):
                    run_cfg_dict["custom_metadata"] = {
                        **run_cfg_dict["custom_metadata"],
                        **ov,
                    }
                else:
                    run_cfg_dict[ok] = ov

        platform_capture_str = str(
            self._settings.otel_capture_content or "NO_CONTENT"
        ).upper()
        requested_capture_str = str(
            run_cfg_dict.get("otel_capture_content")
            or agent_cfg.get("otel_capture_content")
            or platform_capture_str
        ).upper()
        if self._settings.is_production:
            allowed_modes = _CAPTURE_MODE_ALLOWS.get(
                platform_capture_str, frozenset({"NO_CONTENT"})
            )
            capture_mode_str = (
                requested_capture_str
                if requested_capture_str in allowed_modes
                else platform_capture_str
            )
        else:
            capture_mode_str = requested_capture_str
        capture_mode = getattr(
            ContentCapturingMode,
            capture_mode_str,
            ContentCapturingMode.NO_CONTENT,
        )
        raw_exp_opt_in = run_cfg_dict.get("otel_experimental_telemetry")
        if raw_exp_opt_in is None:
            raw_exp_opt_in = agent_cfg.get("otel_experimental_telemetry")
        if raw_exp_opt_in is None and self._settings.otel_experimental_telemetry:
            raw_exp_opt_in = True
        if self._settings.is_production and not self._settings.otel_experimental_telemetry:
            experimental_telemetry: Optional[bool] = None
        else:
            experimental_telemetry = (
                bool(raw_exp_opt_in) if raw_exp_opt_in is not None else None
            )
        semconv_raw = (
            run_cfg_dict.get("otel_semconv_stability")
            or agent_cfg.get("otel_semconv_stability")
            or self._settings.otel_semconv_stability
        )
        semconv_stability = (
            str(semconv_raw).strip().lower()
            if semconv_raw is not None and str(semconv_raw).strip().lower() in ("stable", "experimental")
            else None
        )
        if self._settings.is_production and not self._settings.otel_experimental_features:
            raw_exp_features: Any = None
        else:
            raw_exp_features = (
                run_cfg_dict.get("otel_experimental_features")
                if run_cfg_dict.get("otel_experimental_features") is not None
                else (
                    agent_cfg.get("otel_experimental_features")
                    if agent_cfg.get("otel_experimental_features") is not None
                    else self._settings.otel_experimental_features
                )
            )
        exp_features = (
            frozenset(str(f).strip() for f in raw_exp_features if str(f).strip())
            if isinstance(raw_exp_features, (list, tuple, set, frozenset)) and raw_exp_features
            else None
        )
        telemetry_cfg = TelemetryConfig(
            capture_message_content=capture_mode,
            adk_experimental_telemetry_opt_in=experimental_telemetry,
            genai_semconv_stability_opt_in=semconv_stability,  # type: ignore[arg-type]
            experimental_features_opt_in=exp_features,
        )

        kwargs: dict[str, Any] = {
            "streaming_mode": streaming_mode,
            "telemetry": telemetry_cfg,
        }
        hard_cap = int(getattr(self._settings, "hard_max_llm_calls", 200) or 0)
        default_cap = int(getattr(self._settings, "default_max_llm_calls", 50) or 50)
        requested_max_calls = (
            run_cfg_dict.get("max_llm_calls")
            if run_cfg_dict.get("max_llm_calls") is not None
            else agent_cfg.get("max_llm_calls")
        )
        if requested_max_calls is not None:
            parsed_calls = int(requested_max_calls)
            if parsed_calls <= 0:
                parsed_calls = default_cap
            if hard_cap > 0:
                parsed_calls = min(parsed_calls, hard_cap)
            kwargs["max_llm_calls"] = parsed_calls
        elif default_cap > 0:
            kwargs["max_llm_calls"] = min(default_cap, hard_cap) if hard_cap > 0 else default_cap

        if isinstance(run_cfg_dict.get("custom_metadata"), dict):
            kwargs["custom_metadata"] = dict(run_cfg_dict["custom_metadata"])
        if isinstance(run_cfg_dict.get("labels"), dict):
            kwargs["labels"] = {str(k): str(v) for k, v in run_cfg_dict["labels"].items()}

        max_workers = run_cfg_dict.get("tool_thread_pool_max_workers")
        if max_workers is not None:
            clamped_workers = max(1, min(int(max_workers), _MAX_TOOL_THREAD_POOL_WORKERS))
            kwargs["tool_thread_pool_config"] = ToolThreadPoolConfig(
                max_workers=clamped_workers
            )

        raw_get_sess = run_cfg_dict.get("get_session_config")
        explicit_num_recent = (
            raw_get_sess.get("num_recent_events")
            if isinstance(raw_get_sess, dict) and raw_get_sess.get("num_recent_events") is not None
            else run_cfg_dict.get("num_recent_events")
        )
        compaction_active = self._has_active_compaction(agent_model)
        if explicit_num_recent is not None:
            num_recent = explicit_num_recent
        else:
            default_recent = getattr(self._settings, "default_get_session_recent_events", None)
            if compaction_active and default_recent is not None:
                logger.info(
                    "Skipping default_get_session_recent_events=%s for agent '%s' because events_compaction is active.",
                    default_recent,
                    agent_model.slug,
                )
                num_recent = None
            else:
                num_recent = default_recent
        after_ts = (
            raw_get_sess.get("after_timestamp")
            if isinstance(raw_get_sess, dict) and raw_get_sess.get("after_timestamp") is not None
            else run_cfg_dict.get("after_timestamp")
        )
        if num_recent is not None or after_ts is not None:
            if compaction_active:
                logger.warning(
                    "Agent '%s' combines events_compaction with GetSessionConfig(num_recent_events=%s, after_timestamp=%s); "
                    "truncated session reads may drop prior compaction summary events.",
                    agent_model.slug,
                    num_recent,
                    after_ts,
                )
            sess_cfg_kwargs: dict[str, Any] = {}
            if num_recent is not None:
                sess_cfg_kwargs["num_recent_events"] = int(num_recent)
            if after_ts is not None:
                sess_cfg_kwargs["after_timestamp"] = float(after_ts)
            kwargs["get_session_config"] = GetSessionConfig(**sess_cfg_kwargs)

        raw_model_ctx = run_cfg_dict.get("model_input_context")
        if isinstance(raw_model_ctx, list) and raw_model_ctx:
            parsed_ctx: list[types.Content] = []
            for item in raw_model_ctx:
                if isinstance(item, types.Content):
                    parsed_ctx.append(item)
                elif isinstance(item, dict):
                    parsed_ctx.append(types.Content.model_validate(item))
                elif isinstance(item, str) and item.strip():
                    parsed_ctx.append(
                        types.Content(
                            role="user",
                            parts=[types.Part.from_text(text=item)],
                        )
                    )
            if parsed_ctx:
                kwargs["model_input_context"] = parsed_ctx

        if run_cfg_dict.get("service_tier") is not None:
            kwargs["service_tier"] = str(run_cfg_dict["service_tier"])
        if (
            str(kwargs.get("service_tier", "")).strip().lower() == "deferred"
            and kwargs.get("streaming_mode") == StreamingMode.SSE
        ):
            kwargs["streaming_mode"] = StreamingMode.NONE
        if isinstance(run_cfg_dict.get("response_modalities"), list):
            kwargs["response_modalities"] = [
                types.Modality(str(m).upper())
                if not isinstance(m, types.Modality)
                else m
                for m in run_cfg_dict["response_modalities"]
            ]
        if isinstance(run_cfg_dict.get("speech_config"), dict):
            kwargs["speech_config"] = types.SpeechConfig.model_validate(
                run_cfg_dict["speech_config"]
            )
        if run_cfg_dict.get("http_options") is not None:
            kwargs["http_options"] = validate_tenant_http_options(
                run_cfg_dict["http_options"],
                field_path="run_config.http_options",
            )
        if "input_audio_transcription" in run_cfg_dict:
            raw_in_trans = run_cfg_dict["input_audio_transcription"]
            if raw_in_trans is None or raw_in_trans is False:
                kwargs["input_audio_transcription"] = None
            elif isinstance(raw_in_trans, dict):
                kwargs["input_audio_transcription"] = (
                    types.AudioTranscriptionConfig.model_validate(raw_in_trans)
                )
        if "output_audio_transcription" in run_cfg_dict:
            raw_out_trans = run_cfg_dict["output_audio_transcription"]
            if raw_out_trans is None or raw_out_trans is False:
                kwargs["output_audio_transcription"] = None
            elif isinstance(raw_out_trans, dict):
                kwargs["output_audio_transcription"] = (
                    types.AudioTranscriptionConfig.model_validate(raw_out_trans)
                )
        if isinstance(run_cfg_dict.get("realtime_input_config"), dict):
            kwargs["realtime_input_config"] = types.RealtimeInputConfig.model_validate(
                run_cfg_dict["realtime_input_config"]
            )
        if isinstance(run_cfg_dict.get("history_config"), dict):
            kwargs["history_config"] = types.HistoryConfig.model_validate(
                run_cfg_dict["history_config"]
            )
        if isinstance(run_cfg_dict.get("avatar_config"), dict):
            kwargs["avatar_config"] = types.AvatarConfig.model_validate(
                run_cfg_dict["avatar_config"]
            )
        if isinstance(run_cfg_dict.get("translation_config"), dict):
            kwargs["translation_config"] = types.TranslationConfig.model_validate(
                run_cfg_dict["translation_config"]
            )
        if isinstance(run_cfg_dict.get("proactivity"), dict):
            kwargs["proactivity"] = types.ProactivityConfig.model_validate(
                run_cfg_dict["proactivity"]
            )
        if "session_resumption" in run_cfg_dict:
            raw_resump = run_cfg_dict["session_resumption"]
            if raw_resump is None or raw_resump is False:
                kwargs["session_resumption"] = None
            elif isinstance(raw_resump, dict):
                kwargs["session_resumption"] = (
                    types.SessionResumptionConfig.model_validate(raw_resump)
                )
        if "context_window_compression" in run_cfg_dict:
            raw_comp = run_cfg_dict["context_window_compression"]
            if raw_comp is None or raw_comp is False:
                kwargs["context_window_compression"] = None
            elif isinstance(raw_comp, dict):
                kwargs["context_window_compression"] = (
                    types.ContextWindowCompressionConfig.model_validate(raw_comp)
                )
        for bool_key in (
            "explicit_vad_signal",
            "enable_affective_dialog",
            "save_live_blob",
            "support_cfc",
            "include_thoughts_from_other_agents",
        ):
            if run_cfg_dict.get(bool_key) is not None:
                kwargs[bool_key] = bool(run_cfg_dict[bool_key])
        if run_cfg_dict.get("enable_live_context_updates") is not None:
            enabled_val = bool(run_cfg_dict["enable_live_context_updates"])
            if "enable_live_context_updates" in ADKRunConfig.model_fields:
                kwargs["enable_live_context_updates"] = enabled_val
            elif not enabled_val:
                raise DomainError(
                    "RunConfig.enable_live_context_updates=False requires a newer google-adk version."
                )

        return ADKRunConfig(**kwargs)

    def _build_context_cache_config(
        self,
        agent_model: AgentModel,
    ) -> Optional[ContextCacheConfig]:
        raw = (agent_model.config or {}).get(
            "context_cache"
        ) or self._settings.default_context_cache
        if not isinstance(raw, dict) or raw.get("enabled") is False:
            return None
        if not raw:
            return None
        kwargs: dict[str, Any] = {}
        for key in ("cache_intervals", "ttl_seconds", "min_tokens"):
            if raw.get(key) is not None:
                kwargs[key] = int(raw[key])
        raw_http = raw.get("create_http_options")
        if raw_http is not None:
            kwargs["create_http_options"] = validate_tenant_http_options(
                raw_http,
                field_path="context_cache.create_http_options",
            )
        return ContextCacheConfig(**kwargs)

    @staticmethod
    def _extract_predict_state(
        agent_model: AgentModel,
    ) -> Optional[list[PredictStateMapping]]:
        raw = (agent_model.config or {}).get("predict_state")
        if not isinstance(raw, list) or not raw:
            return None
        mappings: list[PredictStateMapping] = []
        for item in raw:
            if isinstance(item, PredictStateMapping):
                mappings.append(item)
            elif isinstance(item, dict) and all(
                k in item for k in ("state_key", "tool", "tool_argument")
            ):
                mappings.append(
                    PredictStateMapping(
                        state_key=str(item["state_key"]),
                        tool=str(item["tool"]),
                        tool_argument=str(item["tool_argument"]),
                        emit_confirm_tool=bool(item.get("emit_confirm_tool", True)),
                        stream_tool_call=bool(item.get("stream_tool_call", False)),
                    )
                )
        return mappings or None

    def build_resumable_adk_app(
        self,
        *,
        app_name: str,
        agent_model: AgentModel,
        api_key: Optional[str] = None,
        api_base: Optional[str] = None,
        provider_credentials: Optional[
            dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]]
        ] = None,
        extra_tools: Optional[list[Any]] = None,
        extra_plugins: Optional[list[BasePlugin]] = None,
        include_agui_toolset: bool = True,
    ) -> App:
        """Wrap the ADK agent tree in an official ADK `App` with `plugins` and `ResumabilityConfig`."""
        root_agent = self.build_adk_agent_tree(
            agent_model,
            api_key=api_key,
            api_base=api_base,
            provider_credentials=provider_credentials,
            extra_tools=extra_tools,
            include_agui_toolset=include_agui_toolset,
        )
        configured_plugins: list[Any] = list(getattr(agent_model, "plugins", None) or [])
        config_plugins = (agent_model.config or {}).get("plugins")
        if isinstance(config_plugins, list):
            configured_plugins.extend(config_plugins)
        validate_tenant_plugin_specs(
            configured_plugins,
            allow_unsafe_host_plugins=bool(
                not self._settings.is_production and self._settings.allow_local_environment
            ),
        )

        def _hydrate_safety_judge_specs(specs: list[Any]) -> list[Any]:
            hydrated: list[Any] = []
            for p_item in specs:
                normalized_item: Any = p_item
                if isinstance(p_item, str):
                    if p_item.strip().lower() in LLM_SAFETY_JUDGE_PLUGIN_TYPES:
                        normalized_item = {"type": p_item.strip(), "config": {}}
                    else:
                        hydrated.append(p_item)
                        continue
                if isinstance(normalized_item, dict) and normalized_item.get("enabled") is not False:
                    p_type = (
                        str(
                            normalized_item.get("type")
                            or normalized_item.get("plugin")
                            or normalized_item.get("name")
                            or ""
                        )
                        .strip()
                        .lower()
                    )
                    if p_type in LLM_SAFETY_JUDGE_PLUGIN_TYPES:
                        p_cfg = dict(normalized_item.get("config") or {})
                        for k, v in normalized_item.items():
                            if k not in ("type", "plugin", "config", "enabled"):
                                p_cfg.setdefault(k, v)
                        if p_cfg.get("judge_llm") is None:
                            j_provider = str(p_cfg.get("model_provider") or agent_model.model_provider)
                            if p_cfg.get("model_name"):
                                j_model_name = str(p_cfg["model_name"])
                            elif j_provider == agent_model.model_provider:
                                j_model_name = str(agent_model.model_name)
                            elif j_provider == self._settings.default_model_provider:
                                j_model_name = str(self._settings.default_model_name)
                            else:
                                raise DomainError(
                                    f"llm_safety_judge sets model_provider='{j_provider}' without specifying 'model_name'"
                                )
                            j_key, j_base = self._resolve_node_credentials(
                                node_provider=j_provider,
                                node_model_name=j_model_name,
                                root_provider=agent_model.model_provider,
                                root_api_key=api_key,
                                root_api_base=api_base,
                                provider_credentials=provider_credentials,
                                node_cfg=p_cfg,
                            )
                            judge_llm = resolve_adk_model_compat(
                                model_provider=j_provider,
                                model_name=j_model_name,
                                api_key=j_key,
                                api_base=j_base,
                                provider_credentials=provider_credentials,
                                settings=self._settings,
                            )
                            p_copy = dict(normalized_item)
                            p_cfg_copy = dict(p_cfg)
                            p_cfg_copy["judge_llm"] = judge_llm
                            p_cfg_copy["model_provider"] = j_provider
                            p_cfg_copy["model_name"] = j_model_name
                            p_copy["config"] = p_cfg_copy
                            hydrated.append(p_copy)
                            continue
                hydrated.append(normalized_item)
            return hydrated

        resolved_configured_plugins = _hydrate_safety_judge_specs(configured_plugins)
        resolved_default_plugins = _hydrate_safety_judge_specs(
            list(self._settings.default_plugins or [])
        )

        plugins = resolve_plugins(
            resolved_configured_plugins,
            default_plugins=resolved_default_plugins,
            extra_plugins=extra_plugins,
        )
        if (
            not any(isinstance(p, (AguiProtocolBridgePlugin, KnowledgeGroundingPlugin)) for p in plugins)
            and _tree_has_kb_tool(root_agent)
        ):
            plugins.append(
                KnowledgeGroundingPlugin(root_agent_name=getattr(root_agent, "name", None))
            )
        compaction_cfg = self._build_compaction_config(
            agent_model,
            api_key=api_key,
            api_base=api_base,
            provider_credentials=provider_credentials,
        )
        if compaction_cfg is not None and any(
            isinstance(p, ContextFilterPlugin) for p in plugins
        ):
            logger.warning(
                "Agent '%s' enables both events_compaction and ContextFilterPlugin; "
                "ContextFilterPlugin may slice off earlier compaction summaries from llm_request.contents.",
                agent_model.slug,
            )
        cache_cfg = self._build_context_cache_config(agent_model)

        valid_app_name = re.sub(r"[^a-zA-Z0-9_-]", "_", app_name)
        if not valid_app_name or not valid_app_name[0].isalpha():
            valid_app_name = f"app_{valid_app_name}"
        is_resumable = bool((agent_model.config or {}).get("resumable", True))
        return App(
            name=valid_app_name,
            root_agent=root_agent,
            plugins=plugins,
            events_compaction_config=compaction_cfg,
            context_cache_config=cache_cfg,
            resumability_config=ResumabilityConfig(is_resumable=is_resumable),
        )

    def ensure_production_services(self) -> None:
        """Fail loudly in production if ArtifactService or CredentialService is in-memory."""
        if not self._settings.is_production:
            return
        if isinstance(self._artifact_service, InMemoryArtifactService):
            raise DomainError(
                "Production mode requires a persistent BaseArtifactService "
                "(InMemoryArtifactService is prohibited)."
            )
        if isinstance(self._credential_service, InMemoryCredentialService):
            raise DomainError(
                "Production mode requires a persistent BaseCredentialService "
                "(InMemoryCredentialService is prohibited)."
            )
        if isinstance(self._memory_service, InMemoryMemoryService):
            raise DomainError(
                "Production mode requires a persistent BaseMemoryService "
                "(InMemoryMemoryService is prohibited)."
            )

    def create_runner(self, *, app: App, session_service: Any) -> Runner:
        """Construct an ADK `Runner` after verifying production persistence boundaries."""
        self.ensure_production_services()
        return Runner(
            app=app,
            session_service=session_service,
            artifact_service=self._artifact_service,
            memory_service=self._memory_service,
            credential_service=self._credential_service,
        )

    def build_mcp_server(
        self,
        *,
        agent_model: AgentModel,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        api_key: Optional[str] = None,
        api_base: Optional[str] = None,
        provider_credentials: Optional[
            dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]]
        ] = None,
        name: Optional[str] = None,
        instructions: Optional[str] = None,
        extra_plugins: Optional[list[BasePlugin]] = None,
    ) -> tuple[Any, Runner, App]:
        """Expose an app-scoped ADK Agent as a native FastMCP server via `to_mcp_server`."""
        from google.adk.tools.mcp_tool import to_mcp_server

        app_name = format_adk_app_name(app_id, agent_model.id)
        adk_user_id = format_adk_user_id(app_id, user_id)
        adk_app = self.build_resumable_adk_app(
            app_name=app_name,
            agent_model=agent_model,
            api_key=api_key,
            api_base=api_base,
            provider_credentials=provider_credentials,
            extra_plugins=extra_plugins,
            include_agui_toolset=False,
        )
        mcp_session_service = AppBoundMcpSessionService(
            self._session_adapter.adk_db_service,
            expected_app_name=adk_app.name,
            expected_user_id=adk_user_id,
        )
        runner = self.create_runner(
            app=adk_app,
            session_service=mcp_session_service,
        )
        tool_name = name or _sanitize_adk_agent_name(agent_model.slug)
        server = to_mcp_server(
            adk_app,
            name=tool_name,
            instructions=instructions or agent_model.system_instruction,
            runner=runner,
        )
        return server, runner, adk_app


    @staticmethod
    async def close_app_plugins(adk_app: App) -> None:
        """Close every plugin attached to `adk_app` once, logging failures instead of swallowing silently."""
        for plugin in adk_app.plugins:
            p_close = getattr(plugin, "close", None)
            if callable(p_close):
                try:
                    p_res = p_close()
                    if hasattr(p_res, "__await__"):
                        await p_res
                except Exception:
                    logger.warning(
                        "Failed closing plugin '%s' (%s)",
                        getattr(plugin, "name", None) or type(plugin).__name__,
                        type(plugin).__name__,
                        exc_info=True,
                    )


    @staticmethod
    def _prepare_bridge_plugins(
        agent_model: AgentModel,
        *,
        extra_plugins: Optional[list[BasePlugin]] = None,
        emit_ui_widgets: bool = True,
        extra_context: Optional[list[dict[str, str]]] = None,
    ) -> tuple[SubagentEventTracker, list[BasePlugin]]:
        root_name = _sanitize_adk_agent_name(agent_model.slug)
        tracker = SubagentEventTracker(root_agent_name=root_name)
        bridge_plugin = AguiProtocolBridgePlugin(
            tracker=tracker,
            extra_context=extra_context,
            emit_ui_widgets=emit_ui_widgets,
        )
        combined_plugins = list(extra_plugins or [])
        combined_plugins.append(bridge_plugin)
        if not any(isinstance(p, DelegationBudgetPlugin) for p in combined_plugins):
            combined_plugins.append(DelegationBudgetPlugin())
        return tracker, combined_plugins

    @classmethod
    async def close_app_resources(cls, adk_app: App) -> None:
        """Close unpooled toolsets and plugins for standalone `App` lifecycles (e.g. evaluation)."""
        root = getattr(adk_app, "root_agent", None)
        if root is not None:
            await cls.close_unpooled_node_toolsets(root)
        await cls.close_app_plugins(adk_app)

    @classmethod
    async def close_runner(
        cls,
        runner: Optional[Runner],
        adk_app: App,
        *,
        plugins_owned_by_caller: bool = False,
    ) -> None:
        """Close an ADK `Runner` and ensure `adk_app.plugins` are closed exactly once."""
        skip_closing_plugins = bool(
            getattr(
                getattr(runner, "plugin_manager", None),
                "_skip_closing_plugins",
                False,
            )
        )
        runner_closed = False
        close_fn = getattr(runner, "close", None) if runner is not None else None
        if callable(close_fn):
            try:
                res = close_fn()
                if hasattr(res, "__await__"):
                    await res
                runner_closed = True
            except Exception:
                logger.warning("Failed closing ADK Runner", exc_info=True)
        # Direct `Runner.close()` already invokes `plugin_manager.close()` unless `_skip_closing_plugins` is True.
        if not runner_closed or skip_closing_plugins or plugins_owned_by_caller:
            await cls.close_app_plugins(adk_app)

    @classmethod
    async def _close_runner_and_plugins(cls, runner: Runner, adk_app: App) -> None:
        await cls.close_runner(runner, adk_app)
