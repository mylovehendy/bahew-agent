"""ADK agent & workflow tree builder mixin (with blueprint caching and template dispatch)."""

from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
from typing import Any, Optional

from ag_ui_adk.a2ui_tool import GENERATE_A2UI_TOOL_NAME
from google.adk.agents import BaseAgent, LlmAgent, ManagedAgent
from google.adk.tools._node_tool import NodeTool
from google.adk.tools.agent_tool import AgentTool
from google.adk.workflow import BaseNode, JoinNode, START, Workflow
from google.genai import types

from saas_agent.agent_runtime.agent_spec import (
    AgentNodeSpec,
    tree_has_ephemeral_resources,
)
from saas_agent.agent_runtime.builtin_tools import (
    apply_live_tool_options,
    resolve_builtin_tools,
    resolve_configured_tools,
)
from saas_agent.agent_runtime.callbacks import resolve_agent_callbacks
from saas_agent.agent_runtime.graph_workflow import (
    _parse_retry_config,
    build_classifier_node,
    build_declarative_graph_workflow,
    build_loop_workflow,
    resolve_pydantic_model_schema,
)
from saas_agent.agent_runtime.runner import resolve_adk_model_compat
from saas_agent.agent_runtime.runner.blueprint_cache import _BlueprintCacheEntry
from saas_agent.agent_runtime.runner.tree_utils import (
    _resolve_registered_langgraph,
    _sanitize_agent_tree_tools,
)
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError
from saas_agent.domain.models import AgentModel


class _AgentTreeBuilderMixin:
    """Constructs cached or uncached ADK agent/workflow trees from `AgentModel`."""

    _settings: Settings
    _blueprint_cache: OrderedDict[tuple[Any, ...], _BlueprintCacheEntry]
    _entry_by_node_id: dict[int, _BlueprintCacheEntry]

    def _build_managed_agent_node(
        self,
        *,
        agent_model: AgentModel,
        root_spec: AgentNodeSpec,
        safe_name: str,
        agent_cfg: dict[str, Any],
        api_key: Optional[str],
        api_base: Optional[str],
        provider_credentials: Optional[
            dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]]
        ] = None,
        extra_tools: Optional[list[Any]],
    ) -> ManagedAgent:
        managed_id = str(
            agent_cfg.get("managed_agent_id") or agent_model.model_name or ""
        ).strip()
        if not managed_id or managed_id == "your-managed-agent-id":
            raise DomainError(
                "ManagedAgent requires a valid config.managed_agent_id "
                "(replace placeholder 'your-managed-agent-id' with a real Google Interactions API agent ID)"
            )
        managed_tools = self._build_managed_agent_tools(
            root_spec,
            node_extra_tools=extra_tools,
        )
        managed_kwargs: dict[str, Any] = {
            "name": safe_name,
            "description": agent_model.description or f"Managed agent {safe_name}",
            "agent_id": managed_id,
            "instruction": agent_model.system_instruction or "",
            "tools": managed_tools,
        }
        if agent_cfg.get("environment") is not None:
            managed_kwargs["environment"] = agent_cfg["environment"]
        if agent_cfg.get("agent_config") is not None:
            managed_kwargs["agent_config"] = agent_cfg["agent_config"]
        if agent_cfg.get("mode") == "single_turn":
            managed_kwargs["mode"] = "single_turn"
        retry_cfg = _parse_retry_config(agent_cfg.get("retry_config"))
        if retry_cfg is not None:
            managed_kwargs["retry_config"] = retry_cfg
        if agent_cfg.get("timeout") is not None:
            timeout_val = float(agent_cfg["timeout"])
            if timeout_val <= 0:
                raise DomainError("ManagedAgent config.timeout must be > 0")
            managed_kwargs["timeout"] = timeout_val
        if agent_cfg.get("rerun_on_resume") is not None:
            managed_kwargs["rerun_on_resume"] = bool(agent_cfg["rerun_on_resume"])
        if agent_cfg.get("wait_for_output") is not None:
            managed_kwargs["wait_for_output"] = bool(agent_cfg["wait_for_output"])
        for schema_field, suffix in (
            ("input_schema", "Input"),
            ("output_schema", "Output"),
            ("state_schema", "State"),
        ):
            if agent_cfg.get(schema_field) is not None:
                managed_kwargs[schema_field] = resolve_pydantic_model_schema(
                    agent_cfg[schema_field], f"{safe_name}_{suffix}"
                )

        resolve_creds = getattr(self, "_resolve_node_credentials", None)
        if callable(resolve_creds):
            resolved_key, resolved_base = resolve_creds(
                node_provider="gemini",
                node_model_name=managed_id,
                root_provider=agent_model.model_provider,
                root_api_key=api_key,
                root_api_base=api_base,
                provider_credentials=provider_credentials,
                node_cfg=agent_cfg,
            )
        else:
            resolved_key, resolved_base = api_key, api_base
        effective_managed_key = resolved_key or self._settings.google_api_key or None
        effective_managed_base = resolved_base or (
            None
            if resolved_key
            else (self._settings.google_api_base or "").strip().rstrip("/") or None
        )
        if effective_managed_key or effective_managed_base:
            from google import genai

            client_kwargs: dict[str, Any] = {}
            if effective_managed_key:
                client_kwargs["api_key"] = effective_managed_key
                client_kwargs["vertexai"] = False
            http_opts: dict[str, Any] = {"api_version": "v1beta"}
            if effective_managed_base:
                http_opts["base_url"] = effective_managed_base
            client_kwargs["http_options"] = http_opts
            managed_kwargs["api_client"] = genai.Client(**client_kwargs)
        cb_map = resolve_agent_callbacks(agent_cfg)
        for cb_slot in ("before_agent_callback", "after_agent_callback"):
            if cb_slot in cb_map:
                managed_kwargs[cb_slot] = cb_map[cb_slot]
        return ManagedAgent(**managed_kwargs)

    @staticmethod
    def _build_langgraph_agent_node(
        *,
        agent_model: AgentModel,
        safe_name: str,
        agent_cfg: dict[str, Any],
    ) -> BaseNode:
        graph_key = str(agent_cfg.get("graph_name") or "").strip().lower()
        compiled_graph = _resolve_registered_langgraph(
            graph_key,
            app_id=getattr(agent_model, "app_id", None),
        )
        if compiled_graph is None:
            raise DomainError(
                f"LangGraphAgent '{graph_key}' is not registered via register_langgraph()"
            )
        from google.adk.agents.langgraph_agent import LangGraphAgent

        lg_kwargs: dict[str, Any] = {
            "name": safe_name,
            "description": agent_model.description or f"LangGraph agent {safe_name}",
            "graph": compiled_graph,
            "instruction": agent_model.system_instruction,
        }
        cb_map = resolve_agent_callbacks(agent_cfg)
        for cb_slot in ("before_agent_callback", "after_agent_callback"):
            if cb_slot in cb_map:
                lg_kwargs[cb_slot] = cb_map[cb_slot]
        return LangGraphAgent(**lg_kwargs)

    @staticmethod
    def _make_default_workflow_node_spec(
        agent_model: AgentModel,
        root_spec: AgentNodeSpec,
        *,
        name: str,
        instruction: str,
        with_tools: bool,
        output_key: Optional[str] = None,
        exclude_tool_names: frozenset[str] = frozenset(),
        only_tool_names: Optional[frozenset[str]] = None,
    ) -> AgentNodeSpec:
        if not with_tools:
            node_enabled: list[str] = []
            node_mcp: list[dict[str, Any]] = []
            node_skills: list[dict[str, Any]] = []
            node_cfg_tools: list[Any] = []
            node_oa: list[dict[str, Any]] = []
            node_env: list[dict[str, Any]] = []
            node_tb: list[dict[str, Any]] = []
            node_art = False
            node_mem = False
            node_agui = False
            node_req_conf = None
            node_skill_exec = None
            node_skill_extra = None
            node_skill_env = None
            node_kb_ids: list[str] = []
            node_kb_filters = None
        elif only_tool_names is not None:
            node_enabled = [t for t in root_spec.enabled_tools if t in only_tool_names]
            node_mcp = []
            node_skills = []
            node_cfg_tools = []
            node_oa = []
            node_env = []
            node_tb = []
            node_art = False
            node_mem = False
            node_agui = False
            node_req_conf = root_spec.require_confirmation_tools
            node_skill_exec = None
            node_skill_extra = None
            node_skill_env = None
            node_kb_ids = []
            node_kb_filters = None
        else:
            node_enabled = [t for t in root_spec.enabled_tools if t not in exclude_tool_names]
            node_mcp = list(root_spec.mcp_servers)
            node_skills = list(root_spec.skills)
            node_cfg_tools = list(root_spec.tools)
            node_oa = list(root_spec.openapi_tools)
            node_env = list(root_spec.environments)
            node_tb = list(root_spec.toolbox_servers)
            node_art = root_spec.artifacts_enabled
            node_mem = root_spec.memory_enabled
            node_agui = root_spec.enable_agui_frontend_tools
            node_req_conf = root_spec.require_confirmation_tools
            node_skill_exec = root_spec.skill_code_executor
            node_skill_extra = root_spec.skill_additional_tools
            node_skill_env = root_spec.skill_environment
            node_kb_ids = list(root_spec.knowledge_base_ids)
            node_kb_filters = root_spec.knowledge_filters

        return AgentNodeSpec(
            name=name,
            description=agent_model.description or f"Workflow step {name}",
            instruction=instruction,
            model_provider=agent_model.model_provider,
            model_name=agent_model.model_name,
            fallback_models=root_spec.fallback_models,
            fallback_retriable_status_codes=root_spec.fallback_retriable_status_codes,
            model_config=root_spec.model_config_overrides,
            temperature=agent_model.temperature,
            generate_content_config=root_spec.generate_content_config,
            enabled_tools=node_enabled,
            tools=node_cfg_tools,
            mcp_servers=node_mcp,
            skills=node_skills,
            skill_discovery_mode=root_spec.skill_discovery_mode,
            skill_code_executor=node_skill_exec,
            skill_additional_tools=node_skill_extra,
            skill_script_timeout=root_spec.skill_script_timeout,
            skill_save_output_artifacts=root_spec.skill_save_output_artifacts,
            skill_lifecycle=root_spec.skill_lifecycle,
            skill_environment=node_skill_env,
            openapi_tools=node_oa,
            environments=node_env,
            toolbox_servers=node_tb,
            artifacts_enabled=node_art,
            memory_enabled=node_mem,
            memory_tools=root_spec.memory_tools if node_mem else None,
            knowledge_base_ids=node_kb_ids,
            knowledge_filters=node_kb_filters,
            enable_agui_frontend_tools=node_agui,
            require_confirmation_tools=node_req_conf,
            static_instruction=root_spec.static_instruction,
            mcp_instruction=root_spec.mcp_instruction if with_tools else None,
            include_contents=root_spec.include_contents,
            planner=root_spec.planner if with_tools else None,
            code_executor=root_spec.code_executor if with_tools else None,
            callbacks=root_spec.callbacks,
            before_agent_callback=root_spec.before_agent_callback,
            after_agent_callback=root_spec.after_agent_callback,
            before_model_callback=root_spec.before_model_callback,
            after_model_callback=root_spec.after_model_callback,
            before_tool_callback=root_spec.before_tool_callback,
            after_tool_callback=root_spec.after_tool_callback,
            on_model_error_callback=root_spec.on_model_error_callback,
            on_tool_error_callback=root_spec.on_tool_error_callback,
            output_key=output_key,
        )

    def build_adk_agent_tree(
        self,
        agent_model: AgentModel,
        *,
        api_key: Optional[str] = None,
        api_base: Optional[str] = None,
        provider_credentials: Optional[
            dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]]
        ] = None,
        extra_tools: Optional[list[Any]] = None,
        include_agui_toolset: bool = True,
    ) -> BaseNode:
        """Instantiate (or reuse cached) ADK `LlmAgent`, Workflow, `ManagedAgent`, or `LangGraphAgent`."""
        agent_cfg = agent_model.config or {}
        cache_limit = max(0, int(getattr(self._settings, "agent_blueprint_cache_size", 128)))
        cacheable = (
            cache_limit > 0
            and extra_tools is None
            and not tree_has_ephemeral_resources(agent_model)
        )
        cache_key: Optional[tuple[Any, ...]] = None
        if cacheable:
            cred_parts = [f"root:{api_key or ''}|{api_base or ''}"]
            if provider_credentials:
                for (c_prov, c_mod), (c_key, c_base) in sorted(
                    provider_credentials.items(),
                    key=lambda item: (item[0][0], item[0][1] or ""),
                ):
                    cred_parts.append(f"{c_prov}:{c_mod or ''}:{c_key or ''}|{c_base or ''}")
                gateway_pools = getattr(provider_credentials, "gateway_pools", None)
                if isinstance(gateway_pools, dict):
                    for (p_prov, p_mod), pool in sorted(
                        gateway_pools.items(),
                        key=lambda item: (item[0][0], item[0][1] or ""),
                    ):
                        for ep in pool or ():
                            cred_parts.append(
                                f"pool:{p_prov}:{p_mod or ''}:{ep.channel_id}:{ep.provider}:"
                                f"{ep.upstream_model_name}:{ep.priority}:{ep.api_key or ''}|{ep.api_base or ''}"
                            )
            cred_hash = hashlib.sha256("\n".join(cred_parts).encode("utf-8")).hexdigest()[:16]
            spec_payload = json.dumps(
                {
                    "slug": agent_model.slug,
                    "template_type": agent_model.template_type,
                    "model_provider": agent_model.model_provider,
                    "model_name": agent_model.model_name,
                    "system_instruction": agent_model.system_instruction,
                    "description": agent_model.description,
                    "temperature": agent_model.temperature,
                    "memory_enabled": agent_model.memory_enabled,
                    "enabled_tools": agent_model.enabled_tools,
                    "skills": agent_model.skills,
                    "mcp_servers": agent_model.mcp_servers,
                    "plugins": getattr(agent_model, "plugins", None),
                    "config": agent_cfg,
                    "policy": {
                        "allow_stdio_mcp_servers": self._settings.allow_stdio_mcp_servers,
                        "allow_private_mcp_urls": self._settings.allow_private_mcp_urls,
                        "is_production": self._settings.is_production,
                        "allow_bash_tool": self._settings.allow_bash_tool,
                        "allow_local_environment": self._settings.allow_local_environment,
                        "allow_container_code_executor": self._settings.allow_container_code_executor,
                        "allow_skill_script_execution": self._settings.allow_skill_script_execution,
                    },
                    "platform_gateway_config_version": int(
                        getattr(self._settings, "platform_gateway_config_version", 0)
                    ),
                },
                sort_keys=True,
                default=repr,
            )
            spec_hash = hashlib.sha256(spec_payload.encode("utf-8")).hexdigest()[:16]
            agent_ver = int(getattr(agent_model, "version", 1) or 1)
            app_str = str(getattr(agent_model, "app_id", ""))
            agent_str = str(getattr(agent_model, "id", ""))
            cache_key = (
                app_str,
                agent_str,
                agent_ver,
                spec_hash,
                bool(include_agui_toolset),
                cred_hash,
            )
            cached_entry = self._blueprint_cache.get(cache_key)
            if cached_entry is not None:
                self._blueprint_cache.move_to_end(cache_key)
                return cached_entry.root_node

            # Evict stale versions for this (app_id, agent_id) when version bumps
            stale_ver_keys = [
                k
                for k in self._blueprint_cache
                if k[0] == app_str and k[1] == agent_str and k[2] != agent_ver
            ]
            for sk in stale_ver_keys:
                self._retire_blueprint_entry(self._blueprint_cache.pop(sk))

        built_node = _sanitize_agent_tree_tools(
            self._build_adk_agent_tree_uncached(
                agent_model,
                api_key=api_key,
                api_base=api_base,
                provider_credentials=provider_credentials,
                extra_tools=extra_tools,
                include_agui_toolset=include_agui_toolset,
                pooled_mcp=cacheable,
            )
        )
        if cacheable and cache_key is not None:
            new_entry = _BlueprintCacheEntry(
                cache_key=cache_key,
                root_node=built_node,
            )
            self._blueprint_cache[cache_key] = new_entry
            self._entry_by_node_id[id(built_node)] = new_entry
            self._blueprint_cache.move_to_end(cache_key)
            while len(self._blueprint_cache) > cache_limit:
                _, evicted_entry = self._blueprint_cache.popitem(last=False)
                self._retire_blueprint_entry(evicted_entry)
        return built_node

    def _build_adk_agent_tree_uncached(
        self,
        agent_model: AgentModel,
        *,
        api_key: Optional[str] = None,
        api_base: Optional[str] = None,
        provider_credentials: Optional[
            dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]]
        ] = None,
        extra_tools: Optional[list[Any]] = None,
        include_agui_toolset: bool = True,
        pooled_mcp: bool = False,
    ) -> BaseNode:
        """Build a fresh ADK agent/workflow tree from `AgentModel` using unified `AgentNodeSpec`."""
        agent_cfg = agent_model.config or {}
        root_spec = AgentNodeSpec.from_agent_model(agent_model)
        safe_name = root_spec.sanitized_name
        template = (agent_model.template_type or "llm_assistant").lower()

        _removed_1x_templates = {
            "sequential_agent": "sequential_workflow",
            "parallel_agent": "parallel_workflow",
            "loop_agent": "loop_workflow",
        }
        if template in _removed_1x_templates:
            raise DomainError(
                f"ADK 1.x template_type='{template}' is no longer supported; "
                f"use ADK 2.0 '{_removed_1x_templates[template]}' instead."
            )
        _supported_templates = {
            "llm_assistant",
            "managed_agent",
            "langgraph_agent",
            "graph_workflow",
            "sequential_workflow",
            "parallel_workflow",
            "loop_workflow",
        }
        if template not in _supported_templates:
            raise DomainError(
                f"Unsupported template_type='{template}'. Supported ADK 2.0 templates: "
                + ", ".join(sorted(_supported_templates))
            )
        if template == "llm_assistant" and root_spec.mode == "single_turn":
            raise DomainError(
                "Root llm_assistant agent cannot use mode='single_turn'; use 'chat' or 'task' "
                "(single_turn is only for sub-agents or workflow nodes)."
            )

        propagate_memory = bool(agent_cfg.get("propagate_memory_to_subagents", False))
        propagate_kbs = (
            bool(agent_cfg["propagate_knowledge_bases_to_subagents"])
            if "propagate_knowledge_bases_to_subagents" in agent_cfg
            else template
            in ("graph_workflow", "sequential_workflow", "parallel_workflow", "loop_workflow")
        )

        if template == "managed_agent":
            return self._build_managed_agent_node(
                agent_model=agent_model,
                root_spec=root_spec,
                safe_name=safe_name,
                agent_cfg=agent_cfg,
                api_key=api_key,
                api_base=api_base,
                provider_credentials=provider_credentials,
                extra_tools=extra_tools,
            )

        if template == "langgraph_agent":
            return self._build_langgraph_agent_node(
                agent_model=agent_model,
                safe_name=safe_name,
                agent_cfg=agent_cfg,
            )

        root_gen_config = self._build_generate_content_config(
            agent_model.temperature,
            agent_cfg,
            model_provider=agent_model.model_provider,
            model_name=agent_model.model_name,
        )

        wf_allow_private = bool(
            self._settings.allow_private_mcp_urls or not self._settings.is_production
        )

        def _build_workflow_classifier_node(node_spec: dict[str, Any]) -> BaseNode:
            node_name = str(node_spec.get("name") or "classifier")
            node_provider = str(node_spec.get("model_provider") or agent_model.model_provider)
            if node_spec.get("model_name"):
                node_model_name = str(node_spec["model_name"])
            elif node_provider == agent_model.model_provider:
                node_model_name = str(agent_model.model_name)
            elif node_provider == self._settings.default_model_provider:
                node_model_name = str(self._settings.default_model_name)
            else:
                raise DomainError(
                    f"Classifier node '{node_name}' switches model_provider to '{node_provider}' "
                    "without specifying 'model_name'"
                )
            node_api_key, node_api_base = self._resolve_node_credentials(
                node_provider=node_provider,
                node_model_name=node_model_name,
                root_provider=agent_model.model_provider,
                root_api_key=api_key,
                root_api_base=api_base,
                provider_credentials=provider_credentials,
                node_cfg=node_spec,
            )
            node_model = resolve_adk_model_compat(
                model_provider=node_provider,
                model_name=node_model_name,
                api_key=node_api_key,
                api_base=node_api_base,
                fallback_models=node_spec.get("fallback_models"),
                fallback_retriable_status_codes=node_spec.get("fallback_retriable_status_codes"),
                model_config=node_spec.get("model_config"),
                provider_credentials=provider_credentials,
                settings=self._settings,
            )
            clf_gen_cfg = None
            raw_gc = node_spec.get("generate_content_config")
            if isinstance(raw_gc, dict) or node_spec.get("temperature") is not None:
                cleaned_cfg: dict[str, Any] = dict(node_spec)
                if isinstance(raw_gc, dict):
                    gc_copy = {
                        k: v
                        for k, v in raw_gc.items()
                        if k not in ("system_instruction", "response_schema")
                    }
                    cleaned_cfg["generate_content_config"] = gc_copy
                clf_gen_cfg = self._build_generate_content_config(
                    None,
                    cleaned_cfg,
                    model_provider=node_provider,
                    model_name=node_model_name,
                )
            retry_cfg = _parse_retry_config(node_spec.get("retry_config"))
            timeout = (
                float(node_spec["timeout"])
                if node_spec.get("timeout") is not None
                else None
            )
            return build_classifier_node(
                node_name,
                node_spec,
                model=node_model,
                retry_config=retry_cfg,
                timeout=timeout,
                generate_content_config=clf_gen_cfg,
            )

        def _resolve_workflow_tool_node(node_spec: dict[str, Any]) -> Any:
            t_name = str(node_spec.get("tool") or node_spec.get("tool_name") or "").strip()
            if not t_name:
                raise DomainError(f"Workflow tool node '{node_spec.get('name')}' requires 'tool'")
            found = resolve_builtin_tools(
                [t_name],
                model_provider=agent_model.model_provider,
                settings=self._settings,
            )
            if not found:
                found = resolve_configured_tools(
                    {"tools": [node_spec]},
                    settings=self._settings,
                    model_provider=agent_model.model_provider,
                )
            if not found:
                raise DomainError(f"Unknown built-in tool '{t_name}' in workflow tool node")
            return found[0]

        def _build_llm_node(
            node_spec: AgentNodeSpec | dict[str, Any],
            *,
            allow_agui_toolset: bool = True,
            allow_workflow_children: bool = False,
            node_extra_tools: Optional[list[Any]] = None,
            is_root: bool = False,
            base_gen_config: Optional[types.GenerateContentConfig] = None,
            parent_chain: tuple[str, ...] = (),
        ) -> LlmAgent:
            spec_obj = (
                node_spec
                if isinstance(node_spec, AgentNodeSpec)
                else AgentNodeSpec.from_child_dict(
                    node_spec,
                    parent_provider=agent_model.model_provider,
                    parent_model_name=agent_model.model_name,
                    parent_instruction=agent_model.system_instruction,
                    default_enable_agui_frontend_tools=root_spec.enable_agui_frontend_tools,
                )
            )
            node_cfg = spec_obj.to_runtime_cfg()
            node_name = spec_obj.sanitized_name
            chain = parent_chain + (node_name,)
            if len(chain) > 16:
                raise DomainError(
                    f"Agent nesting depth exceeded maximum (16) at '{node_name}'"
                )

            node_provider = str(spec_obj.model_provider or agent_model.model_provider)
            if spec_obj.model_name:
                node_model_name = str(spec_obj.model_name)
            elif node_provider == agent_model.model_provider:
                node_model_name = str(agent_model.model_name)
            elif node_provider == self._settings.default_model_provider:
                node_model_name = str(self._settings.default_model_name)
            else:
                raise DomainError(
                    f"Agent node '{node_name}' switches model_provider to '{node_provider}' "
                    "without specifying 'model_name'"
                )
            node_api_key, node_api_base = self._resolve_node_credentials(
                node_provider=node_provider,
                node_model_name=node_model_name,
                root_provider=agent_model.model_provider,
                root_api_key=api_key,
                root_api_base=api_base,
                provider_credentials=provider_credentials,
                node_cfg=node_cfg,
            )
            node_model = resolve_adk_model_compat(
                model_provider=node_provider,
                model_name=node_model_name,
                api_key=node_api_key,
                api_base=node_api_base,
                fallback_models=spec_obj.fallback_models,
                fallback_retriable_status_codes=spec_obj.fallback_retriable_status_codes,
                model_config=spec_obj.model_config_overrides,
                provider_credentials=provider_credentials,
                live_config=spec_obj.live,
                settings=self._settings,
            )

            explicit_mem: Optional[bool]
            if is_root:
                explicit_mem = bool(agent_model.memory_enabled)
            elif isinstance(node_spec, dict):
                raw_mem = node_spec.get("memory_enabled")
                explicit_mem = bool(raw_mem) if raw_mem is not None else None
            elif "memory_enabled" in spec_obj.model_fields_set:
                explicit_mem = bool(spec_obj.memory_enabled)
            else:
                explicit_mem = None

            node_tools = self._build_node_tools_and_skills(
                spec_obj,
                app_id=getattr(agent_model, "app_id", None),
                node_provider=node_provider,
                node_model_name=node_model_name,
                node_api_key=node_api_key,
                node_api_base=node_api_base,
                provider_credentials=provider_credentials,
                allow_agui_toolset=allow_agui_toolset,
                include_agui_toolset=include_agui_toolset,
                pooled_mcp=pooled_mcp,
                node_extra_tools=node_extra_tools,
                root_memory_enabled=bool(agent_model.memory_enabled),
                explicit_memory_enabled=explicit_mem,
                propagate_memory_to_subagents=propagate_memory,
                root_knowledge_base_ids=list(root_spec.knowledge_base_ids),
                root_knowledge_filters=root_spec.knowledge_filters,
                propagate_kbs_to_subagents=propagate_kbs,
                is_root=is_root,
            )

            if spec_obj.a2ui is not None and spec_obj.a2ui.enabled:
                a2ui_mode = str(spec_obj.a2ui.mode or "tool").strip().lower()
                if a2ui_mode in ("tool", "hybrid") and not any(
                    getattr(t, "name", None) == GENERATE_A2UI_TOOL_NAME
                    for t in node_tools
                ):
                    from saas_agent.agent_runtime.a2ui_service import (
                        build_a2ui_schema_manager_from_cfg,
                        build_a2ui_subagent_tool,
                    )

                    schema_mgr = build_a2ui_schema_manager_from_cfg(
                        spec_obj.a2ui.model_dump(), settings=self._settings
                    )
                    if schema_mgr is not None:
                        node_tools.append(
                            build_a2ui_subagent_tool(
                                model=node_model,
                                schema_manager=schema_mgr,
                                role_description=spec_obj.a2ui.role_description,
                                workflow_description=spec_obj.a2ui.workflow_description,
                                ui_description=spec_obj.a2ui.ui_description,
                                guidelines=spec_obj.a2ui.guidelines,
                                max_attempts=spec_obj.a2ui.max_attempts,
                                attempt_timeout_seconds=spec_obj.a2ui.attempt_timeout_seconds,
                                total_timeout_seconds=spec_obj.a2ui.total_timeout_seconds,
                                max_calls_per_run=spec_obj.a2ui.max_calls_per_run,
                                min_remaining_run_seconds=spec_obj.a2ui.min_remaining_run_seconds,
                                subagent_max_tokens=spec_obj.a2ui.subagent_max_tokens,
                                subagent_reasoning_effort=spec_obj.a2ui.subagent_reasoning_effort,
                            )
                        )

            node_sub_agents: list[BaseAgent] = []
            for child_raw in spec_obj.sub_agents:
                if not isinstance(child_raw, dict) or not child_raw.get("name"):
                    continue
                if (
                    allow_workflow_children
                    and child_raw.get("kind") == "workflow"
                    and isinstance(child_raw.get("workflow"), dict)
                ):
                    continue
                if isinstance(child_raw.get("workflow"), dict):
                    wf_name = str(child_raw["name"])
                    built_wf = build_declarative_graph_workflow(
                        workflow_name=wf_name,
                        workflow_spec=child_raw["workflow"],
                        llm_node_builder=_build_workflow_llm_node,
                        a2a_node_builder=self._build_remote_a2a_agent,
                        tool_resolver=_resolve_workflow_tool_node,
                        classifier_node_builder=_build_workflow_classifier_node,
                        allow_private_urls=wf_allow_private,
                    )
                    node_tools.append(
                        NodeTool(
                            node=built_wf,
                            name=wf_name,
                            description=str(
                                child_raw.get("description") or f"Executes workflow {wf_name}"
                            ),
                        )
                    )
                    continue
                child_use_as_tool = bool(child_raw.get("use_as_tool"))
                built_child = _build_llm_node(
                    child_raw,
                    allow_agui_toolset=not child_use_as_tool,
                    allow_workflow_children=False,
                    is_root=False,
                    base_gen_config=root_gen_config,
                    parent_chain=chain,
                )
                if child_use_as_tool:
                    node_tools.append(
                        AgentTool(
                            agent=built_child,
                            skip_summarization=bool(child_raw.get("skip_summarization", False)),
                            include_plugins=bool(child_raw.get("include_plugins", True)),
                            propagate_grounding_metadata=bool(
                                child_raw.get("propagate_grounding_metadata", False)
                            ),
                        )
                    )
                else:
                    node_sub_agents.append(built_child)

            for a2a_raw in spec_obj.a2a_agents:
                if not isinstance(a2a_raw, dict) or not a2a_raw.get("agent_card"):
                    continue
                remote_agent = self._build_remote_a2a_agent(a2a_raw)
                if a2a_raw.get("use_as_tool"):
                    node_tools.append(AgentTool(agent=remote_agent))
                else:
                    node_sub_agents.append(remote_agent)

            if spec_obj.live is not None and spec_obj.live.tool_options:
                node_tools = apply_live_tool_options(
                    node_tools, spec_obj.live.tool_options
                )

            node_gen_config = self._build_generate_content_config(
                spec_obj.temperature if is_root else node_cfg.get("temperature"),
                node_cfg,
                base_config=base_gen_config,
                model_provider=node_provider,
                model_name=node_model_name,
            )
            return self._build_llm_agent_from_spec(
                name=node_name,
                model=node_model,
                description=spec_obj.description or (f"Sub-agent {node_name}" if not is_root else ""),
                instruction=spec_obj.instruction,
                tools=node_tools,
                gen_config=node_gen_config,
                cfg=node_cfg,
                sub_agents=node_sub_agents or None,
                is_sub_agent=not is_root,
            )

        def _build_workflow_llm_node(
            node_spec: dict[str, Any],
            *,
            allow_agui_toolset: bool = True,
        ) -> BaseAgent:
            return _build_llm_node(
                node_spec,
                allow_agui_toolset=allow_agui_toolset,
                allow_workflow_children=False,
                is_root=False,
                base_gen_config=root_gen_config,
                parent_chain=(safe_name,),
            )

        def _build_configured_sub_agents(*, allow_workflow_nodes: bool = False) -> list[BaseNode]:
            built: list[BaseNode] = []
            for sub_spec in agent_cfg.get("sub_agents") or []:
                if not isinstance(sub_spec, dict) or not sub_spec.get("name"):
                    continue
                if allow_workflow_nodes and sub_spec.get("kind") == "workflow" and isinstance(sub_spec.get("workflow"), dict):
                    built.append(
                        build_declarative_graph_workflow(
                            workflow_name=str(sub_spec["name"]),
                            workflow_spec=sub_spec["workflow"],
                            llm_node_builder=_build_workflow_llm_node,
                            a2a_node_builder=self._build_remote_a2a_agent,
                            tool_resolver=_resolve_workflow_tool_node,
                            classifier_node_builder=_build_workflow_classifier_node,
                            allow_private_urls=wf_allow_private,
                        )
                    )
                    continue
                use_as_tool = bool(sub_spec.get("use_as_tool"))
                sub_agent = _build_workflow_llm_node(
                    sub_spec,
                    allow_agui_toolset=not use_as_tool,
                )
                if not use_as_tool:
                    built.append(sub_agent)
            return built

        def _attach_configured_a2a_agents(targets: list[Any]) -> None:
            for a2a_spec in agent_cfg.get("a2a_agents") or []:
                if not isinstance(a2a_spec, dict) or not a2a_spec.get("agent_card"):
                    continue
                if not a2a_spec.get("use_as_tool"):
                    targets.append(self._build_remote_a2a_agent(a2a_spec))

        if template == "graph_workflow":
            wf_spec = agent_cfg.get("workflow")
            if not isinstance(wf_spec, dict):
                raise DomainError("template_type='graph_workflow' requires config.workflow dict")
            return build_declarative_graph_workflow(
                workflow_name=safe_name,
                workflow_spec=wf_spec,
                llm_node_builder=_build_workflow_llm_node,
                a2a_node_builder=self._build_remote_a2a_agent,
                tool_resolver=_resolve_workflow_tool_node,
                classifier_node_builder=_build_workflow_classifier_node,
                allow_private_urls=wf_allow_private,
            )

        if template == "sequential_workflow":
            if isinstance(agent_cfg.get("workflow"), dict):
                return build_declarative_graph_workflow(
                    workflow_name=safe_name,
                    workflow_spec=agent_cfg["workflow"],
                    llm_node_builder=_build_workflow_llm_node,
                    a2a_node_builder=self._build_remote_a2a_agent,
                    tool_resolver=_resolve_workflow_tool_node,
                    classifier_node_builder=_build_workflow_classifier_node,
                    allow_private_urls=wf_allow_private,
                )
            custom_subs = _build_configured_sub_agents(allow_workflow_nodes=True)
            _attach_configured_a2a_agents(custom_subs)
            if len(custom_subs) >= 1:
                seq_nodes: list[BaseNode] = [
                    sub.clone(update={"mode": "single_turn"})
                    if idx > 0
                    and isinstance(sub, LlmAgent)
                    and getattr(sub, "mode", None) == "chat"
                    else sub
                    for idx, sub in enumerate(custom_subs)
                ]
                return Workflow(
                    name=safe_name,
                    edges=[(START, *seq_nodes)],
                )
            planner_node = _build_llm_node(
                self._make_default_workflow_node_spec(
                    agent_model,
                    root_spec,
                    name=f"{safe_name}_planner",
                    instruction=f"{agent_model.system_instruction}\nRole: Analyze and plan step 1.",
                    with_tools=True,
                    output_key=agent_cfg.get("planner_output_key"),
                ),
                node_extra_tools=extra_tools,
                base_gen_config=root_gen_config,
            )
            synthesizer_node = _build_llm_node(
                self._make_default_workflow_node_spec(
                    agent_model,
                    root_spec,
                    name=f"{safe_name}_synthesizer",
                    instruction="Synthesize the final answer clearly based on the previous step.",
                    with_tools=False,
                    output_key=agent_cfg.get("output_key"),
                ),
                allow_agui_toolset=False,
                base_gen_config=root_gen_config,
            )
            return Workflow(
                name=safe_name,
                edges=[(START, planner_node, synthesizer_node)],
            )

        if template == "parallel_workflow":
            if isinstance(agent_cfg.get("workflow"), dict):
                return build_declarative_graph_workflow(
                    workflow_name=safe_name,
                    workflow_spec=agent_cfg["workflow"],
                    llm_node_builder=_build_workflow_llm_node,
                    a2a_node_builder=self._build_remote_a2a_agent,
                    tool_resolver=_resolve_workflow_tool_node,
                    classifier_node_builder=_build_workflow_classifier_node,
                    allow_private_urls=wf_allow_private,
                )
            custom_subs = _build_configured_sub_agents(allow_workflow_nodes=True)
            _attach_configured_a2a_agents(custom_subs)
            if len(custom_subs) == 1:
                return Workflow(
                    name=safe_name,
                    edges=[(START, custom_subs[0])],
                )
            if len(custom_subs) >= 2:
                branches = custom_subs
            else:
                worker_a = _build_llm_node(
                    self._make_default_workflow_node_spec(
                        agent_model,
                        root_spec,
                        name=f"{safe_name}_branch_a",
                        instruction=f"{agent_model.system_instruction}\nFocus on perspective A.",
                        with_tools=True,
                    ),
                    node_extra_tools=extra_tools,
                    base_gen_config=root_gen_config,
                )
                worker_b = _build_llm_node(
                    self._make_default_workflow_node_spec(
                        agent_model,
                        root_spec,
                        name=f"{safe_name}_branch_b",
                        instruction=f"{agent_model.system_instruction}\nFocus on perspective B.",
                        with_tools=True,
                    ),
                    node_extra_tools=extra_tools,
                    base_gen_config=root_gen_config,
                )
                branches = [worker_a, worker_b]
            branch_names = {getattr(b, "name", "") for b in branches}
            join_name = f"{safe_name}_join"
            if join_name in branch_names:
                join_name = f"{safe_name}_fan_in_join"
            join_node = JoinNode(name=join_name)
            return Workflow(
                name=safe_name,
                edges=[(START, tuple(branches), join_node)],
            )

        if template == "loop_workflow":
            if isinstance(agent_cfg.get("workflow"), dict):
                return build_declarative_graph_workflow(
                    workflow_name=safe_name,
                    workflow_spec=agent_cfg["workflow"],
                    llm_node_builder=_build_workflow_llm_node,
                    a2a_node_builder=self._build_remote_a2a_agent,
                    tool_resolver=_resolve_workflow_tool_node,
                    classifier_node_builder=_build_workflow_classifier_node,
                    allow_private_urls=wf_allow_private,
                )
            custom_subs = _build_configured_sub_agents(allow_workflow_nodes=True)
            _attach_configured_a2a_agents(custom_subs)
            draft_key = str(agent_cfg.get("output_key") or "current_draft")
            if custom_subs:
                loop_nodes: list[BaseNode] = [
                    sub.clone(update={"mode": "single_turn"})
                    if isinstance(sub, LlmAgent) and getattr(sub, "mode", None) == "chat"
                    else sub
                    for sub in custom_subs
                ]
            else:
                writer_extra = [
                    t
                    for t in (extra_tools or [])
                    if (getattr(t, "name", None) or getattr(t, "__name__", None)) != "exit_loop"
                ]
                reviewer_extra = [
                    t
                    for t in (extra_tools or [])
                    if (getattr(t, "name", None) or getattr(t, "__name__", None)) == "exit_loop"
                ]
                draft_writer = _build_llm_node(
                    self._make_default_workflow_node_spec(
                        agent_model,
                        root_spec,
                        name=f"{safe_name}_writer",
                        instruction=(
                            f"{agent_model.system_instruction}\n\n"
                            f"Generate or refine the response based on review feedback ({{criticism?}}) "
                            f"and prior draft ({{{draft_key}?}}). Output only the draft content."
                        ).strip(),
                        with_tools=True,
                        output_key=draft_key,
                        exclude_tool_names=frozenset({"exit_loop"}),
                    ),
                    node_extra_tools=writer_extra or None,
                    base_gen_config=root_gen_config,
                )
                has_exit_loop = bool(
                    reviewer_extra or "exit_loop" in root_spec.enabled_tools
                )
                reviewer_exit_hint = (
                    "call `exit_loop` immediately without extra text (or reply `APPROVED`)"
                    if has_exit_loop
                    else "reply exactly `APPROVED`"
                )
                quality_reviewer = _build_llm_node(
                    self._make_default_workflow_node_spec(
                        agent_model,
                        root_spec,
                        name=f"{safe_name}_reviewer",
                        instruction=(
                            f"Review the current draft ({{{draft_key}?}}) against all user requirements. "
                            f"If fully satisfied, {reviewer_exit_hint}. "
                            "Otherwise, provide concise actionable critique for the next iteration."
                        ),
                        with_tools=True,
                        output_key="criticism",
                        only_tool_names=frozenset({"exit_loop"}),
                    ),
                    allow_agui_toolset=False,
                    node_extra_tools=reviewer_extra or None,
                    base_gen_config=root_gen_config,
                )
                loop_nodes = [draft_writer, quality_reviewer]

            return build_loop_workflow(
                workflow_name=safe_name,
                nodes=loop_nodes,
                max_iterations=int(agent_cfg.get("max_iterations", 3)),
                output_key=draft_key if not custom_subs else agent_cfg.get("output_key"),
                stop_state_key=agent_cfg.get("stop_state_key"),
                stop_value=agent_cfg.get("stop_value"),
                stop_phrase=agent_cfg.get("stop_phrase", "APPROVED"),
                retry_config=_parse_retry_config(agent_cfg.get("retry_config")),
            )

        return _build_llm_node(
            root_spec,
            allow_agui_toolset=True,
            allow_workflow_children=False,
            node_extra_tools=extra_tools,
            is_root=True,
            base_gen_config=None,
            parent_chain=(),
        )
