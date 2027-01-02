"""ADK node builder mixin: instructions, tools, skills, KB, RemoteA2aAgent, ManagedAgent tools."""

from __future__ import annotations

import copy
import uuid
from typing import Any, Optional

from ag_ui_adk import AGUIToolset
from google.adk.agents import BaseAgent, LlmAgent
from google.adk.integrations.openai._openai_common import is_reasoning_model
from google.adk.planners import BasePlanner, BuiltInPlanner, PlanReActPlanner
from google.adk.tools.agent_tool import AgentTool
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.base_toolset import BaseToolset
from google.adk.tools.function_tool import FunctionTool
from google.adk.tools.load_memory_tool import load_memory_tool
from google.adk.tools.preload_memory_tool import preload_memory_tool
from google.adk.tools.vertex_ai_search_tool import VertexAiSearchTool
from google.adk.agents.mcp_instruction_provider import McpInstructionProvider
from google.genai import types

from saas_agent.agent_runtime.agent_spec import (
    A2aAgentSpec,
    AgentNodeSpec,
    sanitize_adk_agent_name,
)
from saas_agent.agent_runtime.builtin_tools import (
    load_artifacts_tool,
    resolve_builtin_tools,
    resolve_configured_tools,
)
from saas_agent.agent_runtime.callbacks import resolve_agent_callbacks
from saas_agent.agent_runtime.graph_workflow import resolve_pydantic_model_schema
from saas_agent.agent_runtime.mcp_skills import (
    _parse_auth_scheme_and_credential,
    build_mcp_connection_params,
    build_remote_mcp_server,
    extract_auth_scheme_urls,
    resolve_code_executor,
    resolve_skill_code_executor,
    resolve_skills_and_mcp_tools,
    validate_remote_url,
)
from saas_agent.agent_runtime.openai_responses_adapter import SaasOpenAIResponsesLlm
from saas_agent.agent_runtime.runner import resolve_adk_model_compat
from saas_agent.agent_runtime.runner.tree_utils import close_unpooled_node_toolsets
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError, PermissionDeniedError
from saas_agent.domain.models import AgentModel
from saas_agent.memory_engine.knowledge_service import build_knowledge_retrieval_tool


_OPENAI_REASONING_PROVIDERS: frozenset[str] = frozenset(
    {
        "openai_responses",
        "openai-responses",
        "azure_openai_responses",
        "azure-openai-responses",
        "openai_native",
        "openai-native",
        "openai",
        "openai_compatible",
        "custom",
    }
)


def _resolve_planner(raw_planner: Any) -> Optional[BasePlanner]:
    """Resolve an ADK `BuiltInPlanner` or `PlanReActPlanner` from config."""
    if raw_planner is None:
        return None
    if isinstance(raw_planner, BasePlanner):
        return raw_planner
    if isinstance(raw_planner, str):
        p_type = raw_planner.strip().lower()
        p_cfg: dict[str, Any] = {}
    elif isinstance(raw_planner, dict):
        p_type = str(raw_planner.get("type") or raw_planner.get("planner") or "").strip().lower()
        p_cfg = raw_planner
    else:
        raise DomainError(f"Unsupported planner config type: {type(raw_planner).__name__}")

    if not p_type:
        return None
    if p_type in ("plan_react", "planreact", "plan_react_planner"):
        return PlanReActPlanner()
    if p_type in ("built_in", "builtin", "built_in_planner"):
        tc_raw = p_cfg.get("thinking_config") if isinstance(p_cfg.get("thinking_config"), dict) else p_cfg
        tc_kwargs: dict[str, Any] = {}
        if tc_raw.get("include_thoughts") is not None:
            tc_kwargs["include_thoughts"] = bool(tc_raw["include_thoughts"])
        if tc_raw.get("thinking_budget") is not None:
            tc_kwargs["thinking_budget"] = int(tc_raw["thinking_budget"])
        if tc_raw.get("thinking_level") is not None:
            tc_kwargs["thinking_level"] = tc_raw["thinking_level"]
        return BuiltInPlanner(thinking_config=types.ThinkingConfig(**tc_kwargs))
    raise DomainError(f"Unknown ADK planner type: '{p_type}'")



class _ConfirmingToolsetProxy(BaseToolset):
    """Wraps a `BaseToolset` to apply `require_confirmation_tools` without mutating pooled instances."""

    def __init__(self, wrapped: BaseToolset, targets: frozenset[str]) -> None:
        super().__init__(
            tool_filter=getattr(wrapped, "tool_filter", None),
            tool_name_prefix=getattr(wrapped, "tool_name_prefix", None),
        )
        self._wrapped = wrapped
        self._targets = targets

    async def get_tools(self, readonly_context: Any = None) -> list[BaseTool]:
        raw_tools = await self._wrapped.get_tools(readonly_context)
        result: list[BaseTool] = []
        for t in raw_tools:
            if getattr(t, "name", None) in self._targets:
                cloned = copy.copy(t)
                if isinstance(cloned, FunctionTool):
                    cloned._require_confirmation = True
                else:
                    async def _req_confirm(_args: dict[str, Any], _ctx: Any = None) -> bool:
                        return True

                    cloned.check_require_confirmation = _req_confirm
                result.append(cloned)
            else:
                result.append(t)
        return result

    async def process_llm_request(self, *, tool_context: Any, llm_request: Any) -> None:
        await self._wrapped.process_llm_request(
            tool_context=tool_context, llm_request=llm_request
        )

    async def close(self) -> None:
        await self._wrapped.close()


class _NodeBuilderMixin:
    """Builds individual ADK LLM, Managed, and Remote A2A nodes and their tools/skills."""

    _settings: Settings
    _memory_service: Any
    _knowledge_service: Any

    @staticmethod
    def _build_generate_content_config(
        default_temperature: Optional[float],
        cfg: dict[str, Any],
        *,
        base_config: Optional[types.GenerateContentConfig] = None,
        model_provider: Optional[str] = None,
        model_name: Optional[str] = None,
    ) -> types.GenerateContentConfig:
        raw_gc = cfg.get("generate_content_config")
        merged: dict[str, Any] = (
            base_config.model_dump(exclude_none=True) if base_config is not None else {}
        )
        if isinstance(raw_gc, dict):
            merged.update(raw_gc)
        if "temperature" not in merged and default_temperature is not None:
            merged["temperature"] = default_temperature
        elif cfg.get("temperature") is not None:
            merged["temperature"] = float(cfg["temperature"])
        prov_norm = (model_provider or "").lower().strip()
        if prov_norm in _OPENAI_REASONING_PROVIDERS and is_reasoning_model(model_name):
            if merged.get("temperature") is not None and merged.get("temperature") != 1:
                merged.pop("temperature", None)
            if merged.get("top_p") is not None and merged.get("top_p") != 1:
                merged.pop("top_p", None)
        if prov_norm in ("anthropic_native", "claude"):
            from google.adk.models.anthropic_llm import AnthropicGenerateContentConfig

            if (
                "effort" in merged
                or "store" in merged
                or isinstance(base_config, AnthropicGenerateContentConfig)
            ):
                return AnthropicGenerateContentConfig.model_validate(merged)
        elif prov_norm in _OPENAI_REASONING_PROVIDERS:
            from google.adk.integrations.openai._openai_common import (
                OpenAIGenerateContentConfig,
            )

            if (
                "effort" in merged
                or "store" in merged
                or isinstance(base_config, OpenAIGenerateContentConfig)
            ):
                return OpenAIGenerateContentConfig.model_validate(merged)
        return types.GenerateContentConfig.model_validate(merged)

    @staticmethod
    def _parse_static_instruction(raw_static: Any) -> Any:
        if isinstance(raw_static, dict):
            if "parts" in raw_static:
                return types.Content.model_validate(raw_static)
            return types.Part.model_validate(raw_static)
        return raw_static

    @staticmethod
    def _apply_require_confirmation(
        tools: list[Any],
        confirm_names: Any,
    ) -> list[Any]:
        if not isinstance(confirm_names, (list, tuple, set)) or not confirm_names:
            return tools
        targets = {str(n).strip() for n in confirm_names if n}
        if not targets:
            return tools
        updated: list[Any] = []
        for tool in tools:
            if isinstance(tool, FunctionTool) and tool.name in targets:
                cloned = copy.copy(tool)
                cloned._require_confirmation = True
                updated.append(cloned)
            elif isinstance(tool, BaseTool) and getattr(tool, "name", None) in targets:
                cloned = copy.copy(tool)

                async def _require_confirm(
                    _args: dict[str, Any], _ctx: Any = None
                ) -> bool:
                    return True

                cloned.check_require_confirmation = _require_confirm
                updated.append(cloned)
            elif isinstance(tool, BaseToolset) and not isinstance(tool, AGUIToolset):
                updated.append(_ConfirmingToolsetProxy(tool, frozenset(targets)))
            elif callable(tool) and not isinstance(tool, FunctionTool):
                fn_name = getattr(tool, "__name__", "")
                if fn_name in targets:
                    updated.append(FunctionTool(func=tool, require_confirmation=True))
                else:
                    updated.append(tool)
            else:
                updated.append(tool)
        return updated

    def _build_instruction(self, default_instruction: str, cfg: dict[str, Any]) -> Any:
        mcp_provider: Optional[McpInstructionProvider] = None
        mcp_inst = cfg.get("mcp_instruction")
        if isinstance(mcp_inst, dict) and mcp_inst.get("prompt_name"):
            conn_params = build_mcp_connection_params(
                mcp_inst,
                allow_stdio=self._settings.allow_stdio_mcp_servers,
                allow_private_urls=(
                    self._settings.allow_private_mcp_urls
                    or not self._settings.is_production
                ),
            )
            mcp_provider = McpInstructionProvider(
                connection_params=conn_params,
                prompt_name=str(mcp_inst["prompt_name"]),
                arguments=mcp_inst.get("arguments"),
            )
        a2ui_section_provider: Optional[Any] = None
        a2ui_static_section: Optional[str] = None
        a2ui_cfg = cfg.get("a2ui")
        if isinstance(a2ui_cfg, dict) and a2ui_cfg.get("enabled"):
            mode = str(a2ui_cfg.get("mode") or "tool").strip().lower()
            if mode in ("prompt", "hybrid"):
                from saas_agent.agent_runtime.a2ui_service import (
                    build_a2ui_schema_manager_from_cfg,
                )

                schema_mgr = build_a2ui_schema_manager_from_cfg(
                    a2ui_cfg, settings=self._settings
                )
                if schema_mgr is not None:
                    role_desc = a2ui_cfg.get("role_description")
                    wf_desc = a2ui_cfg.get("workflow_description")
                    if mode == "hybrid":
                        a2ui_static_section = schema_mgr.generate_tool_mode_instruction(
                            role_description=role_desc,
                            workflow_description=wf_desc,
                        )
                    else:
                        include_examples = bool(a2ui_cfg.get("include_examples", True))
                        allowed_comps = a2ui_cfg.get("allowed_components")
                        ui_desc = a2ui_cfg.get("ui_description")

                        def _a2ui_section_fn(ctx: Any) -> str:
                            state = getattr(ctx, "state", None)
                            caps = None
                            if state is not None and hasattr(state, "get"):
                                caps = state.get("system:a2ui_client_capabilities")
                            return schema_mgr.generate_system_prompt(
                                role_description=role_desc,
                                workflow_description=wf_desc,
                                ui_description=ui_desc,
                                include_schema=True,
                                include_examples=include_examples,
                                allowed_components=allowed_comps,
                                client_ui_capabilities=caps if isinstance(caps, dict) else None,
                            )

                        a2ui_section_provider = _a2ui_section_fn

        if mcp_provider is not None:
            if a2ui_static_section is None and a2ui_section_provider is None:
                return mcp_provider

            async def _mcp_plus_a2ui_instruction(ctx: Any) -> str:
                base_text = str(await mcp_provider(ctx) or "").strip()
                extra = (
                    a2ui_static_section
                    if a2ui_static_section is not None
                    else a2ui_section_provider(ctx)
                )
                if base_text and extra:
                    return f"{base_text}\n\n{extra}"
                return extra or base_text

            _mcp_plus_a2ui_instruction._mcp_instruction_provider = mcp_provider  # type: ignore[attr-defined]
            return _mcp_plus_a2ui_instruction

        if a2ui_static_section is not None:
            if default_instruction and default_instruction.strip():
                return f"{default_instruction.strip()}\n\n{a2ui_static_section}"
            return a2ui_static_section

        if a2ui_section_provider is not None:
            def _a2ui_instruction_provider(ctx: Any) -> str:
                a2ui_section = a2ui_section_provider(ctx)
                if default_instruction and default_instruction.strip():
                    return f"{default_instruction.strip()}\n\n{a2ui_section}"
                return a2ui_section

            return _a2ui_instruction_provider
        return default_instruction


    def _build_llm_agent_from_spec(
        self,
        *,
        name: str,
        model: Any,
        description: str,
        instruction: str,
        tools: list[Any],
        gen_config: types.GenerateContentConfig,
        cfg: dict[str, Any],
        sub_agents: Optional[list[BaseAgent]] = None,
        is_sub_agent: bool = False,
    ) -> LlmAgent:
        """Build an ADK `LlmAgent` with full native fields (schemas, planner, code_executor, callbacks, mode)."""
        effective_tools = self._apply_require_confirmation(
            tools, cfg.get("require_confirmation_tools")
        )
        # Guard Gemini single built-in retrieval tool limitation:
        # - `VertexAiSearchTool` can set `bypass_multi_tools_limit=True`
        # - `VertexAiRagRetrieval` is wrapped inside a dedicated `AgentTool` when paired with other tools
        from saas_agent.agent_runtime.provider_tools import is_gemini_provider

        raw_model_name = str(getattr(model, "model", model) or "").strip().lower()
        is_gemini_target = bool(
            is_gemini_provider(cfg.get("model_provider"))
            or raw_model_name.startswith("gemini")
        )
        needs_multi_tool_guard = len(effective_tools) > 1 or bool(sub_agents) or is_sub_agent
        if is_gemini_target and needs_multi_tool_guard:
            from google.adk.tools.retrieval import VertexAiRagRetrieval

            guarded_tools: list[Any] = []
            for tool_item in effective_tools:
                if isinstance(tool_item, VertexAiSearchTool) and not getattr(
                    tool_item, "bypass_multi_tools_limit", False
                ):
                    from saas_agent.agent_runtime.builtin_tools import (
                        StateFilteredVertexAiSearchTool,
                    )

                    search_kwargs: dict[str, Any] = {
                        "data_store_id": tool_item.data_store_id,
                        "data_store_specs": tool_item.data_store_specs,
                        "search_engine_id": tool_item.search_engine_id,
                        "filter": tool_item.filter,
                        "max_results": tool_item.max_results,
                        "bypass_multi_tools_limit": True,
                        "name": tool_item.name,
                        "description": tool_item.description,
                    }
                    if isinstance(tool_item, StateFilteredVertexAiSearchTool):
                        guarded_tools.append(
                            StateFilteredVertexAiSearchTool(
                                state_filters=tool_item.state_filters,
                                **search_kwargs,
                            )
                        )
                    else:
                        guarded_tools.append(VertexAiSearchTool(**search_kwargs))
                elif isinstance(tool_item, VertexAiRagRetrieval):
                    rag_agent = LlmAgent(
                        name=sanitize_adk_agent_name(f"{name}_{tool_item.name}_rag"),
                        model=model,
                        description=tool_item.description
                        or f"Specialist Vertex AI RAG retrieval agent for {tool_item.name}",
                        instruction=(
                            f"Retrieve relevant passages using `{tool_item.name}` and summarize "
                            "the grounded evidence concisely."
                        ),
                        tools=[tool_item],
                        mode="single_turn",
                    )
                    guarded_tools.append(
                        AgentTool(
                            agent=rag_agent,
                            propagate_grounding_metadata=True,
                        )
                    )
                else:
                    guarded_tools.append(tool_item)
            effective_tools = guarded_tools
        llm_kwargs: dict[str, Any] = {
            "name": name,
            "model": model,
            "description": description,
            "instruction": self._build_instruction(instruction, cfg),
            "tools": effective_tools,
            "generate_content_config": gen_config,
        }
        if sub_agents:
            llm_kwargs["sub_agents"] = sub_agents

        for str_key in ("output_key",):
            if cfg.get(str_key):
                llm_kwargs[str_key] = str(cfg[str_key])
        if cfg.get("static_instruction") is not None:
            llm_kwargs["static_instruction"] = self._parse_static_instruction(
                cfg["static_instruction"]
            )
        if cfg.get("include_contents") in ("default", "none"):
            llm_kwargs["include_contents"] = cfg["include_contents"]
        if cfg.get("disallow_transfer_to_parent") is not None:
            llm_kwargs["disallow_transfer_to_parent"] = bool(
                cfg["disallow_transfer_to_parent"]
            )
        if cfg.get("disallow_transfer_to_peers") is not None:
            llm_kwargs["disallow_transfer_to_peers"] = bool(
                cfg["disallow_transfer_to_peers"]
            )
        if cfg.get("input_schema") is not None:
            llm_kwargs["input_schema"] = resolve_pydantic_model_schema(
                cfg["input_schema"], f"{name}_Input"
            )
        if cfg.get("output_schema") is not None:
            raw_out = cfg["output_schema"]
            llm_kwargs["output_schema"] = (
                resolve_pydantic_model_schema(raw_out, f"{name}_Output")
                if isinstance(raw_out, (dict, type))
                else raw_out
            )
        if cfg.get("mode") in ("chat", "task", "single_turn"):
            llm_kwargs["mode"] = cfg["mode"]
        if cfg.get("parallel_worker") is not None:
            llm_kwargs["parallel_worker"] = bool(cfg["parallel_worker"])
        if cfg.get("max_parallel_workers") is not None:
            llm_kwargs["max_parallel_workers"] = int(cfg["max_parallel_workers"])

        planner = _resolve_planner(cfg.get("planner"))
        if planner is not None:
            llm_kwargs["planner"] = planner

        code_executor = resolve_code_executor(
            self._settings,
            requested_executor=cfg.get("code_executor"),
            require_skill_flag=False,
        )
        if code_executor is not None:
            from google.adk.code_executors import BuiltInCodeExecutor

            if not (
                isinstance(code_executor, BuiltInCodeExecutor)
                and isinstance(model, SaasOpenAIResponsesLlm)
            ):
                llm_kwargs["code_executor"] = code_executor

        callbacks = resolve_agent_callbacks(cfg)
        llm_kwargs.update(callbacks)

        return LlmAgent(**llm_kwargs)

    @staticmethod
    def _resolve_node_credentials(
        *,
        node_provider: str,
        node_model_name: Optional[str],
        root_provider: str,
        root_api_key: Optional[str],
        root_api_base: Optional[str],
        provider_credentials: Optional[
            dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]]
        ],
        node_cfg: Optional[dict[str, Any]] = None,
    ) -> tuple[Optional[str], Optional[str]]:
        if provider_credentials:
            if (node_provider, node_model_name) in provider_credentials:
                return provider_credentials[(node_provider, node_model_name)]
            if (node_provider, None) in provider_credentials:
                return provider_credentials[(node_provider, None)]
            for (cred_provider, _), pair in provider_credentials.items():
                if cred_provider == node_provider:
                    return pair
        if node_cfg and (node_cfg.get("api_key") is not None or node_cfg.get("api_base") is not None):
            return node_cfg.get("api_key"), node_cfg.get("api_base")
        if node_provider == root_provider:
            return root_api_key, root_api_base
        return None, None

    def _build_remote_a2a_agent(self, a2a_spec: dict[str, Any] | A2aAgentSpec) -> BaseAgent:
        spec_obj = (
            a2a_spec
            if isinstance(a2a_spec, A2aAgentSpec)
            else A2aAgentSpec.model_validate(a2a_spec)
        )
        raw_card = spec_obj.agent_card
        allow_private = bool(
            self._settings.allow_private_mcp_urls or not self._settings.is_production
        )
        if isinstance(raw_card, str):
            stripped_card = raw_card.strip()
            if not stripped_card.lower().startswith(("http://", "https://")):
                raise PermissionDeniedError(
                    "RemoteA2aAgent agent_card string must be an http(s) URL; local file paths are not allowed."
                )
            validate_remote_url(stripped_card, allow_private=allow_private)
            raw_card = stripped_card
        elif isinstance(raw_card, dict):
            if isinstance(raw_card.get("url"), str):
                validate_remote_url(raw_card["url"], allow_private=allow_private)
            for iface_key in (
                "additionalInterfaces",
                "additional_interfaces",
                "supportedInterfaces",
                "supported_interfaces",
            ):
                ifaces = raw_card.get(iface_key)
                if isinstance(ifaces, list):
                    for iface in ifaces:
                        if isinstance(iface, dict) and isinstance(iface.get("url"), str):
                            validate_remote_url(iface["url"], allow_private=allow_private)
            from a2a.types import AgentCard

            if hasattr(AgentCard, "model_validate"):
                raw_card = AgentCard.model_validate(raw_card)
            else:
                from google.protobuf.json_format import ParseDict

                raw_card = ParseDict(raw_card, AgentCard(), ignore_unknown_fields=True)
        try:
            from google.adk.agents.remote_a2a_agent import RemoteA2aAgent
        except ModuleNotFoundError as exc:
            raise DomainError(
                "RemoteA2aAgent requires optional dependency 'a2a-sdk' (google-adk[a2a])."
            ) from exc
        a2a_name = sanitize_adk_agent_name(str(spec_obj.name or "remote_a2a"))
        a2a_kwargs: dict[str, Any] = {
            "name": a2a_name,
            "agent_card": raw_card,
            "description": str(spec_obj.description or f"Remote A2A agent {a2a_name}"),
        }
        if spec_obj.mode == "task":
            a2a_kwargs["mode"] = "task"
        if spec_obj.timeout is not None:
            a2a_kwargs["timeout"] = float(spec_obj.timeout)
        if spec_obj.full_history_when_stateless:
            a2a_kwargs["full_history_when_stateless"] = True
        if spec_obj.use_legacy is False:
            a2a_kwargs["use_legacy"] = False
        for auth_url in extract_auth_scheme_urls(spec_obj.auth_scheme):
            validate_remote_url(auth_url, allow_private=allow_private)
        auth_scheme, auth_credential = _parse_auth_scheme_and_credential(
            spec_obj.model_dump()
        )
        if auth_scheme is not None:
            a2a_kwargs["auth_scheme"] = auth_scheme
        if auth_credential is not None:
            a2a_kwargs["auth_credential"] = auth_credential
        if spec_obj.credential_key:
            a2a_kwargs["credential_key"] = str(spec_obj.credential_key)
        if spec_obj.file_uri_policy is not None:
            from saas_agent.agent_runtime.a2a_server import build_adk_file_uri_policy

            adk_policy = build_adk_file_uri_policy(spec_obj.file_uri_policy)
            from google.adk.a2a.agent.config import A2aRemoteAgentConfig

            if "file_uri_policy" not in A2aRemoteAgentConfig.model_fields:
                raise DomainError(
                    "A2aRemoteAgentConfig.file_uri_policy requires a newer google-adk version."
                )
            a2a_kwargs["config"] = A2aRemoteAgentConfig(file_uri_policy=adk_policy)
        return RemoteA2aAgent(**a2a_kwargs)


    def build_ephemeral_llm_node(
        self,
        node_spec: AgentNodeSpec,
        *,
        root_agent_model: AgentModel,
        api_key: Optional[str] = None,
        api_base: Optional[str] = None,
        gateway_endpoints: Optional[Sequence[Any]] = None,
    ) -> LlmAgent:
        """Build an isolated, non-cached single-turn `LlmAgent` for dynamic `spawn_subagent` execution."""
        node_cfg = node_spec.to_runtime_cfg()
        node_provider = str(node_spec.model_provider or root_agent_model.model_provider)
        node_model_name = str(node_spec.model_name or root_agent_model.model_name)
        node_model = resolve_adk_model_compat(
            model_provider=node_provider,
            model_name=node_model_name,
            api_key=api_key,
            api_base=api_base,
            fallback_models=node_spec.fallback_models,
            fallback_retriable_status_codes=node_spec.fallback_retriable_status_codes,
            model_config=node_spec.model_config_overrides,
            gateway_endpoints=gateway_endpoints,
            settings=self._settings,
        )
        node_tools = self._build_node_tools_and_skills(
            node_spec,
            app_id=getattr(root_agent_model, "app_id", None),
            node_provider=node_provider,
            allow_agui_toolset=False,
            include_agui_toolset=False,
            pooled_mcp=False,
            node_extra_tools=None,
            root_memory_enabled=bool(root_agent_model.memory_enabled),
            explicit_memory_enabled=bool(node_spec.memory_enabled),
            propagate_memory_to_subagents=False,
            root_knowledge_base_ids=None,
            propagate_kbs_to_subagents=False,
            is_root=False,
        )
        root_gen_config = self._build_generate_content_config(
            root_agent_model.temperature,
            root_agent_model.config or {},
            model_provider=root_agent_model.model_provider,
            model_name=root_agent_model.model_name,
        )
        node_gen_config = self._build_generate_content_config(
            node_spec.temperature,
            node_cfg,
            base_config=root_gen_config,
            model_provider=node_provider,
            model_name=node_model_name,
        )
        return self._build_llm_agent_from_spec(
            name=node_spec.sanitized_name,
            model=node_model,
            description=node_spec.description or f"Dynamic sub-agent {node_spec.sanitized_name}",
            instruction=node_spec.instruction,
            tools=node_tools,
            gen_config=node_gen_config,
            cfg=node_cfg,
            sub_agents=None,
            is_sub_agent=True,
        )


    @classmethod
    async def close_unpooled_node_toolsets(cls, root_node: Any) -> None:
        """Close non-pooled toolsets on an ephemeral or uncached sub-agent tree."""
        await close_unpooled_node_toolsets(root_node)

    _MANAGED_AGENT_SERVER_BUILTIN_TOOLS: frozenset[str] = frozenset(
        {
            "google_search",
            "google_search_multi",
            "url_context",
        }
    )

    def _build_managed_agent_tools(
        self,
        root_spec: AgentNodeSpec,
        *,
        node_extra_tools: Optional[list[Any]] = None,
    ) -> list[Any]:
        """Resolve only server-side ADK tools and `RemoteMcpServer` supported by `ManagedAgent`."""
        from google.adk.tools._remote_mcp_server import RemoteMcpServer

        node_cfg = root_spec.to_runtime_cfg()
        if node_extra_tools:
            raise DomainError(
                "ManagedAgent does not support client-executed extra_tools"
            )
        if root_spec.artifacts_enabled:
            raise DomainError(
                "ManagedAgent does not support client-executed artifacts ('load_artifacts')"
            )
        if root_spec.memory_enabled:
            raise DomainError(
                "ManagedAgent does not support client-executed ADK memory tools"
            )
        if root_spec.skills:
            raise DomainError(
                "ManagedAgent does not support client-executed SkillToolset"
            )
        if root_spec.openapi_tools or root_spec.environments or root_spec.toolbox_servers:
            raise DomainError(
                "ManagedAgent does not support client-executed OpenAPI, Environment, or Toolbox toolsets"
            )
        if node_cfg.get("authenticated_tools") or node_cfg.get("bash_tool"):
            raise DomainError(
                "ManagedAgent does not support client-executed authenticated_tools or bash_tool"
            )

        unsupported_enabled = [
            name
            for name in (root_spec.enabled_tools or [])
            if name not in self._MANAGED_AGENT_SERVER_BUILTIN_TOOLS
        ]
        if unsupported_enabled:
            raise DomainError(
                "ManagedAgent only supports server-side built-in tools "
                f"({', '.join(sorted(self._MANAGED_AGENT_SERVER_BUILTIN_TOOLS))}); "
                f"unsupported client tool(s): {', '.join(unsupported_enabled)}"
            )

        tools: list[Any] = resolve_builtin_tools(
            [
                name
                for name in (root_spec.enabled_tools or [])
                if name in self._MANAGED_AGENT_SERVER_BUILTIN_TOOLS
            ],
            model_provider="gemini",
            settings=self._settings,
        )

        # Explicitly passed Python tool objects (raw server-side types.Tool or RemoteMcpServer)
        for raw_t in root_spec.tools or []:
            if isinstance(raw_t, RemoteMcpServer):
                tools.append(raw_t)
            elif isinstance(raw_t, types.Tool) and (
                raw_t.google_search
                or raw_t.code_execution
                or raw_t.url_context
                or raw_t.computer_use
            ):
                tools.append(raw_t)
            else:
                raise DomainError(
                    f"ManagedAgent does not support client-executed tool '{raw_t!r}'"
                )

        # Remote MCP servers (`remote_mcp_servers` or `mcp_servers` marked `server_side=True`)
        for r_spec in root_spec.remote_mcp_servers or []:
            tools.append(build_remote_mcp_server(r_spec, settings=self._settings))
        for mcp_spec in root_spec.mcp_servers or []:
            if isinstance(mcp_spec, dict) and (
                mcp_spec.get("server_side") is True
                or str(mcp_spec.get("mode") or "").strip().lower() == "remote_mcp"
            ):
                tools.append(build_remote_mcp_server(mcp_spec, settings=self._settings))
            else:
                raise DomainError(
                    "ManagedAgent does not support client-side McpToolset; use "
                    "'remote_mcp_servers' or set server_side=true on remote HTTP MCP servers"
                )

        return tools

    def _resolve_node_kb_tools(
        self,
        *,
        app_id: Optional[uuid.UUID],
        kb_ids: list[str],
        existing_tools: list[Any],
        knowledge_filters: Optional[Any] = None,
    ) -> list[Any]:
        if self._knowledge_service is None or app_id is None or not kb_ids:
            return []
        existing_names = {
            getattr(t, "name", None) or getattr(t, "__name__", None)
            for t in existing_tools
        }
        if "search_knowledge_base" in existing_names:
            return []
        try:
            app_uuid = app_id if isinstance(app_id, uuid.UUID) else uuid.UUID(str(app_id))
        except (TypeError, ValueError):
            return []
        from saas_agent.memory_engine.knowledge_service import parse_knowledge_base_scope

        all_app_kbs, parsed_kbs = parse_knowledge_base_scope(kb_ids)
        scoped_kbs: list[uuid.UUID | str] = ["*"] if all_app_kbs else list(parsed_kbs)
        if not scoped_kbs:
            return []
        return [
            build_knowledge_retrieval_tool(
                self._knowledge_service,
                app_id=app_uuid,
                kb_ids=scoped_kbs,
                knowledge_filters=knowledge_filters,
            )
        ]

    def _build_node_tools_and_skills(
        self,
        node_spec: AgentNodeSpec,
        *,
        app_id: Optional[uuid.UUID] = None,
        node_provider: Optional[str],
        node_model_name: Optional[str] = None,
        node_api_key: Optional[str] = None,
        node_api_base: Optional[str] = None,
        provider_credentials: Optional[Any] = None,
        allow_agui_toolset: bool,
        include_agui_toolset: bool,
        pooled_mcp: bool,
        node_extra_tools: Optional[list[Any]] = None,
        root_memory_enabled: bool = False,
        explicit_memory_enabled: Optional[bool] = None,
        propagate_memory_to_subagents: bool = False,
        root_knowledge_base_ids: Optional[list[str]] = None,
        root_knowledge_filters: Optional[Any] = None,
        propagate_kbs_to_subagents: bool = False,
        is_root: bool = False,
    ) -> list[Any]:
        """Resolve built-in tools, configured tools, KBs, artifacts, memory, AGUIToolset, MCP, Skills, OpenAPI, Env, Toolbox uniformly."""
        node_cfg = node_spec.to_runtime_cfg()
        enabled_tool_names = list(node_spec.enabled_tools)
        tools: list[Any] = resolve_builtin_tools(
            enabled_tool_names,
            model_provider=node_provider,
            settings=self._settings,
            api_key=node_api_key,
            api_base=node_api_base,
            provider_credentials=provider_credentials,
            default_model_name=node_model_name,
            skip_model_consult=bool(node_cfg.get("model_consult")),
        )
        tools.extend(
            resolve_configured_tools(
                node_cfg,
                settings=self._settings,
                model_provider=node_provider,
                app_id=app_id,
                api_key=node_api_key,
                api_base=node_api_base,
                provider_credentials=provider_credentials,
                model_name=node_model_name,
            )
        )
        if node_extra_tools:
            tools.extend(node_extra_tools)
        inherited_root_kbs = False
        if is_root or "knowledge_base_ids" in node_spec.model_fields_set:
            effective_kb_ids = list(node_spec.knowledge_base_ids or [])
        elif propagate_kbs_to_subagents and root_knowledge_base_ids:
            effective_kb_ids = list(root_knowledge_base_ids)
            inherited_root_kbs = True
        else:
            effective_kb_ids = []
        if node_spec.knowledge_filters is not None:
            effective_kb_filters = node_spec.knowledge_filters
        elif is_root or "knowledge_filters" in node_spec.model_fields_set:
            effective_kb_filters = node_spec.knowledge_filters
        elif inherited_root_kbs:
            effective_kb_filters = root_knowledge_filters
        else:
            effective_kb_filters = None
        if effective_kb_ids:
            tools.extend(
                self._resolve_node_kb_tools(
                    app_id=app_id,
                    kb_ids=effective_kb_ids,
                    existing_tools=tools,
                    knowledge_filters=effective_kb_filters,
                )
            )
        if (
            node_spec.artifacts_enabled
            and "load_artifacts" not in enabled_tool_names
            and "load_artifacts_tool" not in enabled_tool_names
        ):
            tools.append(load_artifacts_tool)

        should_attach_memory = self._memory_service is not None and (
            (is_root and root_memory_enabled)
            or explicit_memory_enabled is True
            or (
                not is_root
                and explicit_memory_enabled is None
                and root_memory_enabled
                and propagate_memory_to_subagents
            )
        )
        if self._memory_service is None:
            tools = [
                t
                for t in tools
                if t is not preload_memory_tool and t is not load_memory_tool
            ]
        if should_attach_memory:
            if node_spec.memory_tools is not None:
                selected_mem = {str(t).strip() for t in node_spec.memory_tools if str(t).strip()}
                if "preload_memory" not in selected_mem:
                    tools = [t for t in tools if t is not preload_memory_tool]
                if "load_memory" not in selected_mem:
                    tools = [t for t in tools if t is not load_memory_tool]
            elif "preload_memory" in enabled_tool_names or "load_memory" in enabled_tool_names:
                selected_mem = {
                    t for t in enabled_tool_names if t in ("preload_memory", "load_memory")
                }
            else:
                selected_mem = {"preload_memory", "load_memory"}
            if "preload_memory" in selected_mem and preload_memory_tool not in tools:
                tools.append(preload_memory_tool)
            if "load_memory" in selected_mem and load_memory_tool not in tools:
                tools.append(load_memory_tool)

        if allow_agui_toolset and include_agui_toolset and node_spec.enable_agui_frontend_tools:
            tools.append(AGUIToolset())

        skill_code_executor = resolve_skill_code_executor(
            self._settings,
            requested_executor=node_spec.skill_code_executor,
        )
        skill_additional_tools: Optional[list[Any]] = (
            resolve_builtin_tools(
                node_spec.skill_additional_tools,
                model_provider=node_provider,
                settings=self._settings,
            )
            if isinstance(node_spec.skill_additional_tools, list)
            else None
        )
        tools.extend(
            resolve_skills_and_mcp_tools(
                node_spec.skills,
                node_spec.mcp_servers,
                settings=self._settings,
                additional_tools=skill_additional_tools,
                discovery_mode=node_spec.skill_discovery_mode,
                code_executor=skill_code_executor,
                agent_config=node_cfg,
                pooled_mcp=pooled_mcp,
                model_provider=node_provider,
                app_id=app_id,
                db_manager=getattr(self, "_db_manager", None),
            )
        )
        return tools
