"""Live BIDI streaming architecture detection, validation, and execution mixin."""

from __future__ import annotations

from collections.abc import AsyncGenerator
import logging
from typing import Any, Optional

from ag_ui.core import BaseEvent
from google.adk.agents import LlmAgent
from google.adk.agents.live_request_queue import LiveRequestQueue
from google.adk.agents.run_config import StreamingMode
from google.adk.live import CascadeLive
from google.adk.plugins import BasePlugin
from google.adk.workflow import START, Workflow
from google.genai import types

from saas_agent.agent_runtime.plugins import (
    UsageMeteringPlugin,
    bind_cascade_usage_totals,
)
from saas_agent.agent_runtime.session_adapter import (
    AppScopedSessionAdapter,
    GuardedSessionServiceProxy,
)
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError
from saas_agent.domain.models import AdkSessionBindingModel, AgentModel

logger = logging.getLogger(__name__)


class _LiveRunnerMixin:
    """Executes bidirectional Live audio/multimodal streams via `Runner.run_live`."""

    _settings: Settings
    _session_adapter: AppScopedSessionAdapter

    @staticmethod
    def resolve_live_architecture(agent_model: AgentModel) -> str:
        """Return `'cascade'` or `'speech_to_speech'` for an `AgentModel` (including workflow/sub-agents)."""
        cfg = agent_model.config or {}

        def _cfg_has_cascade(node_cfg: Any) -> bool:
            if not isinstance(node_cfg, dict):
                return False
            live_cfg = node_cfg.get("live")
            if (
                isinstance(live_cfg, dict)
                and str(live_cfg.get("mode") or "").strip().lower() == "cascade"
            ):
                return True
            for sub in node_cfg.get("sub_agents") or ():
                if _cfg_has_cascade(sub):
                    return True
            wf = node_cfg.get("workflow")
            if isinstance(wf, dict):
                for wn in wf.get("nodes") or ():
                    if _cfg_has_cascade(wn):
                        return True
            return False

        return "cascade" if _cfg_has_cascade(cfg) else "speech_to_speech"

    @staticmethod
    def _detect_tree_live_architecture(root_node: Any) -> str:
        """Inspect built ADK `LlmAgent`/`Workflow` tree to detect `CascadeLive` vs `speech_to_speech`."""
        visited: set[int] = set()

        def _visit(node: Any) -> bool:
            if node is None or id(node) in visited:
                return False
            visited.add(id(node))
            if isinstance(getattr(node, "model", None), CascadeLive):
                return True
            for sub in getattr(node, "sub_agents", None) or ():
                if _visit(sub):
                    return True
            if isinstance(node, Workflow) and getattr(node, "graph", None) is not None:
                for wf_node in getattr(node.graph, "nodes", None) or ():
                    if wf_node is START or getattr(wf_node, "name", None) == START.name:
                        continue
                    if _visit(wf_node):
                        return True
            return False

        return "cascade" if _visit(root_node) else "speech_to_speech"

    @staticmethod
    def _validate_live_agent_tree(agent_model: AgentModel, root_node: Any) -> None:
        """Reject unsupported workflow topologies and misconfigured silent workflow nodes under `run_live()`."""
        template = (agent_model.template_type or "llm_assistant").strip().lower()
        if template in ("parallel_workflow", "loop_workflow"):
            raise DomainError(
                f"Template '{template}' is not supported in Live BIDI mode; "
                "ADK run_live() only supports single-path Workflows, sequential_workflow, or LlmAgent."
            )
        if isinstance(root_node, Workflow) and getattr(root_node, "graph", None) is not None:
            llm_nodes = [
                n
                for n in (getattr(root_node.graph, "nodes", None) or ())
                if isinstance(n, LlmAgent)
            ]
            if llm_nodes and not any(
                getattr(n, "mode", None) in ("task", "chat") for n in llm_nodes
            ):
                raise DomainError(
                    "Live Workflow requires at least one speaking LlmAgent node with "
                    "mode='task' or mode='chat' (single_turn nodes ignore LiveRequestQueue)."
                )

    async def run_live_stream(
        self,
        *,
        agent_model: AgentModel,
        session_binding: AdkSessionBindingModel,
        live_request_queue: LiveRequestQueue,
        business_thread_id: str,
        run_id: str,
        api_key: Optional[str] = None,
        api_base: Optional[str] = None,
        provider_credentials: Optional[
            dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]]
        ] = None,
        extra_tools: Optional[list[Any]] = None,
        extra_plugins: Optional[list[BasePlugin]] = None,
        run_config_overrides: Optional[dict[str, Any]] = None,
    ) -> AsyncGenerator[BaseEvent, None]:
        """Execute an ADK bidirectional live streaming session via `Runner.run_live` + `LiveRequestQueue`."""
        guarded_session_service: GuardedSessionServiceProxy = (
            self._session_adapter.build_guarded_proxy(session_binding)
        )
        tracker, combined_plugins = self._prepare_bridge_plugins(
            agent_model,
            extra_plugins=extra_plugins,
            emit_ui_widgets=True,
        )
        adk_app = self.build_resumable_adk_app(
            app_name=session_binding.adk_app_name,
            agent_model=agent_model,
            api_key=api_key,
            api_base=api_base,
            provider_credentials=provider_credentials,
            extra_tools=extra_tools,
            extra_plugins=combined_plugins,
            include_agui_toolset=False,
        )
        self._validate_live_agent_tree(agent_model, adk_app.root_agent)
        tracker.root_agent_name = adk_app.root_agent.name
        run_config = self._build_adk_run_config(
            agent_model,
            streaming_mode=StreamingMode.BIDI,
            overrides=run_config_overrides,
        )
        # ADK Live multi-agent handoffs require input and output audio transcription
        # so transferred agents have text history context (google.adk.live._runner_utils).
        live_updates: dict[str, Any] = {}
        if getattr(adk_app.root_agent, "sub_agents", None):
            if run_config.input_audio_transcription is None:
                live_updates["input_audio_transcription"] = types.AudioTranscriptionConfig()
            if run_config.output_audio_transcription is None:
                live_updates["output_audio_transcription"] = types.AudioTranscriptionConfig()
            if live_updates:
                logger.info(
                    "Auto-enabling Live audio transcription for multi-agent '%s' (%s)",
                    adk_app.root_agent.name,
                    ", ".join(sorted(live_updates)),
                )

        live_architecture = self._detect_tree_live_architecture(adk_app.root_agent)
        agent_run_cfg = (agent_model.config or {}).get("run_config")
        explicit_resump = (
            isinstance(run_config_overrides, dict)
            and "session_resumption" in run_config_overrides
        ) or (
            isinstance(agent_run_cfg, dict)
            and "session_resumption" in agent_run_cfg
        )
        explicit_comp = (
            isinstance(run_config_overrides, dict)
            and "context_window_compression" in run_config_overrides
        ) or (
            isinstance(agent_run_cfg, dict)
            and "context_window_compression" in agent_run_cfg
        )
        if (
            live_architecture == "speech_to_speech"
            and not explicit_resump
            and run_config.session_resumption is None
            and getattr(self._settings, "live_default_session_resumption", True)
        ):
            live_updates["session_resumption"] = types.SessionResumptionConfig()
        if (
            live_architecture == "speech_to_speech"
            and not explicit_comp
            and run_config.context_window_compression is None
        ):
            live_updates["context_window_compression"] = (
                types.ContextWindowCompressionConfig(
                    sliding_window=types.SlidingWindow()
                )
            )
        if live_updates:
            run_config = run_config.model_copy(update=live_updates)

        cascade_totals = None
        for plg in extra_plugins or ():
            if isinstance(plg, UsageMeteringPlugin):
                cascade_totals = plg.totals
                break

        with bind_cascade_usage_totals(cascade_totals):
            async for evt in self._stream_runner_with_translator(
                adk_app=adk_app,
                guarded_session_service=guarded_session_service,
                adk_events_coro=lambda r: r.run_live(
                    user_id=session_binding.adk_user_id,
                    session_id=session_binding.adk_session_id,
                    live_request_queue=live_request_queue,
                    run_config=run_config,
                ),
                business_thread_id=business_thread_id,
                run_id=run_id,
                predict_state=self._extract_predict_state(agent_model),
                tracker=tracker,
                session_binding=session_binding,
                include_live_events=True,
                live_architecture=live_architecture,
                streaming_function_call_arguments=bool(
                    (agent_model.config or {}).get("streaming_function_call_arguments", True)
                ),
                on_finally=live_request_queue.close,
            ):
                yield evt
