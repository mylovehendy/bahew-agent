"""Single-source-of-truth Agent capability catalog for discovery & AI provisioning.

Derives live lists directly from `BUILTIN_TOOL_REGISTRY`, `PLUGIN_FACTORY_REGISTRY`,
`CALLBACK_REGISTRY`, `AGENT_PRESET_REGISTRY`, and `AgentNodeSpec` so the API catalog
never drifts from runtime support.
"""

from __future__ import annotations

import inspect
from typing import Any, Optional

from saas_agent.agent_runtime.agent_spec import AgentNodeSpec
from saas_agent.agent_runtime.builtin_tools import BUILTIN_TOOL_REGISTRY
from saas_agent.agent_runtime.callbacks import (
    CALLBACK_REGISTRY,
    _BUILTIN_CALLBACK_FACTORIES,
)
from saas_agent.agent_runtime.plugins import (
    PLUGIN_FACTORY_REGISTRY,
    UNSAFE_HOST_PLUGIN_TYPES,
)
from saas_agent.agent_runtime.presets import list_agent_presets

REMOVED_ADK1_TEMPLATES: dict[str, str] = {
    "sequential_agent": "sequential_workflow",
    "parallel_agent": "parallel_workflow",
    "loop_agent": "loop_workflow",
}

SUPPORTED_ADK2_TEMPLATES: frozenset[str] = frozenset(
    {
        "llm_assistant",
        "sequential_workflow",
        "parallel_workflow",
        "loop_workflow",
        "graph_workflow",
        "managed_agent",
        "langgraph_agent",
    }
)

_PROVIDER_NATIVE_EXTRA_TOOLS: tuple[str, ...] = (
    "web_search",
    "web_search_preview",
    "code_interpreter",
    "model_consult",
)

_TEMPLATE_METADATA: tuple[dict[str, Any], ...] = (
    {
        "id": "llm_assistant",
        "name": "LLM Assistant",
        "description": "General conversational or tool-using ADK LlmAgent. Can also act as a coordinator with `sub_agents` or dynamic delegation.",
        "supports_sub_agents": True,
        "supports_workflow": False,
    },
    {
        "id": "sequential_workflow",
        "name": "Sequential Workflow",
        "description": "Executes `sub_agents` strictly in order (A -> B -> C), passing state between steps.",
        "supports_sub_agents": True,
        "supports_workflow": True,
    },
    {
        "id": "parallel_workflow",
        "name": "Parallel Workflow",
        "description": "Fans out execution to multiple `sub_agents` concurrently and merges outputs.",
        "supports_sub_agents": True,
        "supports_workflow": True,
    },
    {
        "id": "loop_workflow",
        "name": "Loop Workflow",
        "description": "Repeatedly executes `sub_agents` until `exit_loop`, `stop_state_key`, or max iterations is reached.",
        "supports_sub_agents": True,
        "supports_workflow": True,
    },
    {
        "id": "graph_workflow",
        "name": "Graph Workflow (ADK 2.0)",
        "description": "Declarative DAG/state-graph defined via `config.workflow` (`nodes` and `edges`), supporting routing, fan-in joins, HITL pauses, and retries.",
        "supports_sub_agents": False,
        "supports_workflow": True,
    },
    {
        "id": "managed_agent",
        "name": "Managed Agent",
        "description": "Google-managed remote agent executing server-side tools and Remote MCP servers.",
        "supports_sub_agents": False,
        "supports_workflow": False,
    },
    {
        "id": "langgraph_agent",
        "name": "LangGraph Agent",
        "description": "Adapter wrapping a registered LangGraph state graph inside the ADK runtime.",
        "supports_sub_agents": False,
        "supports_workflow": False,
    },
)

_BUILTIN_TOOL_META: dict[str, dict[str, Any]] = {
    "get_current_time": {
        "category": "utility",
        "description": "Return the current UTC date and time.",
        "provider_compatibility": ["all"],
    },
    "calculate_math": {
        "category": "utility",
        "description": "Safely evaluate basic arithmetic expressions.",
        "provider_compatibility": ["all"],
    },
    "preload_memory": {
        "category": "memory",
        "description": "Preload relevant long-term user memories into the prompt before each turn.",
        "provider_compatibility": ["all"],
    },
    "load_memory": {
        "category": "memory",
        "description": "Search and load long-term user memories on demand during a turn.",
        "provider_compatibility": ["all"],
    },
    "load_artifacts": {
        "category": "artifacts",
        "description": "Load session or user artifacts (files/images/text) into model context.",
        "provider_compatibility": ["all"],
    },
    "load_artifacts_tool": {
        "category": "artifacts",
        "description": "Alias for `load_artifacts`.",
        "provider_compatibility": ["all"],
    },
    "web_search": {
        "category": "search_grounding",
        "description": "Provider-native web search grounding (Gemini Google Search or OpenAI Responses web_search).",
        "provider_compatibility": ["gemini", "openai_responses", "azure_openai_responses"],
    },
    "web_search_preview": {
        "category": "search_grounding",
        "description": "OpenAI Responses web search preview alias.",
        "provider_compatibility": ["openai_responses", "azure_openai_responses"],
    },
    "google_search": {
        "category": "search_grounding",
        "description": "Gemini built-in Google Search grounding tool.",
        "provider_compatibility": ["gemini"],
        "notes": "For Gemini with multiple tools, prefer `google_search_multi`.",
    },
    "google_search_multi": {
        "category": "search_grounding",
        "description": "Gemini Google Search tool with `bypass_multi_tools_limit=True` for multi-tool agents.",
        "provider_compatibility": ["gemini"],
    },
    "enterprise_web_search": {
        "category": "search_grounding",
        "description": "ADK enterprise web search grounding tool.",
        "provider_compatibility": ["gemini"],
    },
    "url_context": {
        "category": "search_grounding",
        "description": "Gemini built-in URL context reader.",
        "provider_compatibility": ["gemini"],
    },
    "google_maps_grounding": {
        "category": "search_grounding",
        "description": "Gemini Google Maps grounding tool.",
        "provider_compatibility": ["gemini"],
    },
    "load_web_page": {
        "category": "search_grounding",
        "description": "Fetch and read public web page text.",
        "provider_compatibility": ["all"],
    },
    "code_interpreter": {
        "category": "code",
        "description": "Provider-native code interpreter for OpenAI Responses / Azure OpenAI Responses.",
        "provider_compatibility": ["openai_responses", "azure_openai_responses"],
    },
    "generate_image": {
        "category": "media",
        "description": "Generate images using the platform or App-configured default image model.",
        "provider_compatibility": ["all"],
    },
    "generate_video": {
        "category": "media",
        "description": "Generate videos asynchronously as a long-running operation.",
        "provider_compatibility": ["all"],
        "notes": "Long-running tool (LRO); requires video gateway or BYOK configuration.",
    },
    "start_long_running_export": {
        "category": "workflow_control",
        "description": "Demo/reference long-running async export tool.",
        "provider_compatibility": ["all"],
    },
    "request_input": {
        "category": "hitl",
        "description": "Pause execution and ask the end user for free-form input via AG-UI interrupt.",
        "provider_compatibility": ["all"],
    },
    "adk_request_input": {
        "category": "hitl",
        "description": "Alias for `request_input`.",
        "provider_compatibility": ["all"],
    },
    "get_user_choice": {
        "category": "hitl",
        "description": "Pause execution and present selectable choices to the end user.",
        "provider_compatibility": ["all"],
    },
    "request_sensitive_action_approval": {
        "category": "hitl",
        "description": "Pause execution to request explicit human confirmation before a sensitive action.",
        "provider_compatibility": ["all"],
    },
    "exit_loop": {
        "category": "workflow_control",
        "description": "Signal escalation to exit a `loop_workflow` early.",
        "provider_compatibility": ["all"],
    },
    "stop_streaming": {
        "category": "live_voice",
        "description": "Stop an active streaming tool during a Live BIDI session.",
        "provider_compatibility": ["all"],
    },
    "transfer_to_agent": {
        "category": "multi_agent",
        "description": "Static agent-transfer tool.",
        "provider_compatibility": ["all"],
        "notes": "Do NOT add to `enabled_tools` when `config.sub_agents` is set; ADK injects an enum-scoped transfer tool automatically.",
    },
    "spawn_subagent": {
        "category": "multi_agent",
        "description": "Dynamically spawn an ephemeral least-privilege sub-agent at runtime (`background=True` supported).",
        "provider_compatibility": ["all"],
    },
    "list_registered_agents": {
        "category": "multi_agent",
        "description": "Discover active published Agents owned by or bound to the current App.",
        "provider_compatibility": ["all"],
    },
    "call_registered_agent": {
        "category": "multi_agent",
        "description": "Invoke another published Agent in the same App by slug in an isolated sub-branch.",
        "provider_compatibility": ["all"],
    },
    "subagent_list": {
        "category": "multi_agent",
        "description": "List dynamic sub-agents spawned in the current Run.",
        "provider_compatibility": ["all"],
    },
    "subagent_status": {
        "category": "multi_agent",
        "description": "Inspect the status of a dynamic sub-agent by ID.",
        "provider_compatibility": ["all"],
    },
    "subagent_wait": {
        "category": "multi_agent",
        "description": "Wait for a background dynamic sub-agent to complete and retrieve its summary.",
        "provider_compatibility": ["all"],
    },
    "subagent_cancel": {
        "category": "multi_agent",
        "description": "Cancel a running background dynamic sub-agent.",
        "provider_compatibility": ["all"],
    },
    "ask_parent": {
        "category": "multi_agent",
        "description": "Allow a foreground sub-agent to escalate a clarifying question back to the parent Run.",
        "provider_compatibility": ["all"],
    },
    "model_consult": {
        "category": "multi_agent",
        "description": "Consult a secondary advisor model for second-opinion reasoning.",
        "provider_compatibility": ["all"],
    },
    "authenticated_service_echo": {
        "category": "utility",
        "description": "Reference authenticated function tool for verifying OAuth/credential negotiation.",
        "provider_compatibility": ["all"],
    },
}

_PLUGIN_META: dict[str, tuple[str, str]] = {
    "logging": ("observability", "Standard ADK invocation, model, and tool logging."),
    "debug_logging": ("observability", "Verbose debug event logging."),
    "auto_tracing": ("observability", "Automatic OpenTelemetry tracing across agent invocations."),
    "bigquery_analytics": ("observability", "Export agent analytics events to BigQuery (requires GCP config)."),
    "reflect_retry_tool": ("resilience", "Reflect on failed tool calls and retry with guidance."),
    "reflect_retry_model": ("resilience", "Reflect on transient model errors and retry."),
    "tool_call_integrity": ("security", "Sign and verify tool call integrity with HMAC."),
    "runtime_guardrails": ("security", "Loop/stall detection, repeated-failure damping, and optional `max_iterations` graceful halt."),
    "exfil_guard": ("security", "Block outbound credential leaks and cloud-metadata exfiltration across tools."),
    "sandbox_permission": ("security", "Gate `ask`-level sandbox commands behind HITL approval."),
    "signed_url_redaction": ("security", "Redact signed download URLs inside model request copies."),
    "llm_safety_judge": ("security", "Cloud-agnostic LLM-as-a-judge input/output safety screening (uses BYOK model routing)."),
    "model_armor": ("security", "Google Cloud Model Armor screening (requires optional dependency and config)."),
    "app_tool_policy": ("security", "Restrict allowed/blocked tools across the entire agent tree."),
    "tool_output_pruning": ("context", "Prune stale verbose tool outputs from request copies without altering session history."),
    "volatile_reminder": ("context", "Append `<system-reminder>` text to request tail to keep prefix caching stable."),
    "context_filter": ("context", "Keep only the most recent N invocations in model context."),
    "global_instruction": ("context", "Inject a shared global instruction across all agents in the app tree."),
    "save_files_as_artifacts": ("multimodal", "Persist uploaded inline files automatically as ADK Artifacts."),
    "multimodal_tool_results": ("multimodal", "Convert multimodal tool responses into model-friendly content parts."),
    "staged_a2ui": ("ui", "Stage structured A2UI cards from tool responses without redundant `generate_a2ui` calls."),
    "grounding": ("grounding", "Verify generated claims against registered facts and KB chunks."),
    "knowledge_grounding": ("grounding", "Attach Knowledge Base chunk metadata for inline citation tracking."),
    "force_escalation": ("multi_agent", "Enforce `model_consult` advisor escalation rules."),
    "model_consult_observability": ("observability", "Record structured observability metrics for `model_consult` calls."),
    "usage_metering": ("platform", "Internal token usage metering plugin (auto-injected by the runtime)."),
    "environment_simulation": ("testing", "Simulate tool/environment responses for offline evaluations."),
    "recordings": ("testing", "Record ADK invocations for replay testing."),
    "replay": ("testing", "Replay recorded ADK invocations deterministically."),
}

_CALLBACK_META: dict[str, dict[str, str]] = {
    "before_agent_callback": {
        "guardrail_blocklist": "Reject user prompts matching configured `blocked_terms` before agent execution.",
    },
    "after_agent_callback": {
        "state_stamp": "Write a configured marker value to `callback_context.state[state_key]`.",
        "collect_research_sources": "Harvest web/KB grounding chunks into `sources` state with short IDs (`src-N`).",
        "citation_replacement": "Replace `<cite source=\"src-N\"/>` tags with grounded Markdown links.",
    },
    "before_model_callback": {
        "guardrail_blocklist": "Block prompts or tool outputs containing configured `blocked_terms`.",
        "inject_instruction": "Inject an extra dynamic instruction into the model request.",
    },
    "after_model_callback": {
        "pii_redact": "Redact email addresses and phone numbers from model text and Live output transcripts.",
        "guardrail_blocklist": "Replace model responses matching configured `blocked_terms`.",
    },
    "on_model_error_callback": {
        "fallback_response": "Return a configured fallback text response when a model call errors.",
    },
    "before_tool_callback": {
        "tool_arg_guard": "Validate or inject default arguments before executing a tool.",
    },
    "after_tool_callback": {
        "pii_redact": "Redact email addresses and phone numbers in string fields of dict tool results.",
    },
    "on_tool_error_callback": {
        "fallback_result": "Recover from tool exceptions by returning a structured `recovered_error` dict.",
    },
}

_WORKFLOW_NODE_KINDS: tuple[dict[str, Any], ...] = (
    {
        "kind": "llm_agent",
        "description": "ADK `LlmAgent` node with independent model, tools, KB, memory, and `output_key`.",
        "required_fields": ["name", "instruction"],
    },
    {
        "kind": "join",
        "description": "Fan-in `JoinNode` aggregating outputs from parallel upstream branches.",
        "required_fields": ["name"],
    },
    {
        "kind": "router",
        "description": "Deterministic rule-based router emitting a `route` string based on payload fields (`gt`/`gte`/`lt`/`lte`/`ne`/equality).",
        "required_fields": ["name", "rules"],
    },
    {
        "kind": "classifier",
        "description": "ADK `ClassifierNode` using `LlmClassifier` structured output (`Choice`/`Binary`/`Score`) to route workflow edges deterministically.",
        "required_fields": ["name"],
    },
    {
        "kind": "transform",
        "description": "Safe declarative data transform node (template formatting, key picking, or static state merge).",
        "required_fields": ["name"],
    },
    {
        "kind": "human_input",
        "description": "Pauses workflow execution to request structured human approval/input via AG-UI interrupt.",
        "required_fields": ["name", "message"],
    },
    {
        "kind": "escalation_checker",
        "description": "Data-driven loop stopper checking `state_key` against `expected_value` or `max_iterations`, routing `CONTINUE` or `ESCALATE`.",
        "required_fields": ["name", "state_key"],
    },
    {
        "kind": "tool",
        "description": "Direct deterministic tool execution node inside a workflow graph.",
        "required_fields": ["name", "tool"],
    },
    {
        "kind": "workflow",
        "description": "Nested sub-workflow node containing its own `workflow: {nodes, edges}` definition.",
        "required_fields": ["name", "workflow"],
    },
    {
        "kind": "a2a",
        "description": "Remote A2A agent node invoked via `http(s)://` Agent Card URL.",
        "required_fields": ["name", "agent_card"],
    },
)

_ORCHESTRATION_PATTERNS: tuple[dict[str, Any], ...] = (
    {
        "id": "single_agent",
        "name": "Single Generalist Agent",
        "when_to_use": "One clear persona handles all tasks with a concise prompt and focused toolset (default starting point).",
        "mechanism": "Single `llm_assistant` Agent with `enabled_tools`, `config.registered_tool_slugs`, optional KB/Memory/A2UI/Live.",
        "key_config_fields": ["template_type", "system_instruction", "enabled_tools", "config.registered_tool_slugs", "config.knowledge_base_ids"],
    },
    {
        "id": "sub_agents_tree",
        "name": "Coordinator + Specialist `sub_agents`",
        "when_to_use": "One entry-point coordinator routes requests to 2-5 tightly coupled specialist roles or wraps them as callable tools.",
        "mechanism": "Root `llm_assistant` with `config.sub_agents`. Use default transfer routing, or set `use_as_tool: true` on a child to invoke it as an `AgentTool` and return control to the coordinator.",
        "key_config_fields": ["config.sub_agents", "config.sub_agents[].use_as_tool", "config.sub_agents[].output_key"],
    },
    {
        "id": "workflow_pipeline",
        "name": "Deterministic Pipeline / Graph Workflow",
        "when_to_use": "Execution order, branching, parallel fan-out, refinement loops, or HITL approval gates must be enforced deterministically.",
        "mechanism": "`sequential_workflow`, `parallel_workflow`, `loop_workflow`, or ADK 2.0 `graph_workflow` with `config.workflow.{nodes,edges}`.",
        "key_config_fields": ["template_type", "config.workflow.nodes", "config.workflow.edges", "config.sub_agents"],
    },
    {
        "id": "registered_agent_delegation",
        "name": "Multiple Published Agents (`call_registered_agent`)",
        "when_to_use": "Products need independently versioned, directly addressable user-facing Agents that can also delegate to each other by slug.",
        "mechanism": "Publish multiple Agents in the same App and give the router/assistant `list_registered_agents` + `call_registered_agent` in `enabled_tools`.",
        "key_config_fields": ["enabled_tools", "publish_status", "config.delegation"],
    },
    {
        "id": "dynamic_subagents",
        "name": "On-Demand Dynamic Sub-Agents (`spawn_subagent`)",
        "when_to_use": "Open-ended research or parallel decomposition where the number and roles of helpers are decided at runtime.",
        "mechanism": "Enable `spawn_subagent` (plus `subagent_status`/`subagent_wait`/`subagent_cancel`/`subagent_list` for background jobs) and bound costs via `config.delegation`.",
        "key_config_fields": ["enabled_tools", "config.delegation"],
    },
)

_VALIDATION_NOTES: tuple[str, ...] = (
    "Use `config.registered_tool_slugs` (NEVER `registered_tool_ids`) to attach App-registered OpenAPI, MCP, or Skill tools from `/v1/tools`.",
    "Do NOT include `transfer_to_agent` in `enabled_tools` when `config.sub_agents` is non-empty; ADK auto-injects an enum-scoped transfer tool.",
    "Configure managed execution sandboxes via `config.environments` (e.g. `[{\"type\": \"e2b\", \"scope\": \"session\"}]`), not `enabled_tools`.",
    "Root `llm_assistant` agents cannot use `config.mode=\"single_turn\"`; reserve `single_turn` for sub-agents or workflow nodes.",
    "Set `config.knowledge_base_ids` to `[\"*\"]` (all active App KBs), concrete UUIDs, or `[\"ref:<kb_ref>\"]` when applying via `POST /v1/apps/me/blueprint/apply`.",
    "For `POST /v1/apps/me/blueprint/apply`, run with `dry_run: true` first to validate schemas, SSRF URLs, tool slugs, KB refs, and cron expressions without mutating state.",
    "Never put `sk-app-*` API keys, `X-Platform-Admin-Key`, or raw BYOK secrets into blueprints, prompts, or client code.",
)


def _fallback_tool_description(name: str) -> str:
    entry = BUILTIN_TOOL_REGISTRY.get(name)
    if entry is None:
        return ""
    desc = getattr(entry, "description", None)
    if isinstance(desc, str) and desc.strip():
        return desc.strip().splitlines()[0]
    doc = inspect.getdoc(entry)
    if doc:
        return doc.strip().splitlines()[0]
    return ""


def get_known_builtin_tool_names() -> frozenset[str]:
    """Return all builtin and provider-native tool names accepted in `enabled_tools`."""
    return frozenset(BUILTIN_TOOL_REGISTRY.keys()) | frozenset(_PROVIDER_NATIVE_EXTRA_TOOLS)


def get_canonical_plugin_types() -> frozenset[str]:
    """Return all registered plugin type keys accepted in `AgentModel.plugins`."""
    return frozenset(PLUGIN_FACTORY_REGISTRY.keys())


def _build_builtin_tools_catalog() -> list[dict[str, Any]]:
    names = sorted(get_known_builtin_tool_names())
    items: list[dict[str, Any]] = []
    for name in names:
        meta = _BUILTIN_TOOL_META.get(name, {})
        item: dict[str, Any] = {
            "name": name,
            "category": meta.get("category", "custom"),
            "description": meta.get("description") or _fallback_tool_description(name),
            "provider_compatibility": list(meta.get("provider_compatibility", ["all"])),
        }
        if meta.get("notes"):
            item["notes"] = meta["notes"]
        items.append(item)
    return items


def _build_plugins_catalog() -> list[dict[str, Any]]:
    by_factory: dict[int, list[str]] = {}
    for key, factory in PLUGIN_FACTORY_REGISTRY.items():
        by_factory.setdefault(id(factory), []).append(key)

    items: list[dict[str, Any]] = []
    for keys in by_factory.values():
        keys_sorted = sorted(keys)
        # Prefer snake_case key present in _PLUGIN_META, else the first key containing "_"
        canonical: Optional[str] = next((k for k in keys_sorted if k in _PLUGIN_META), None)
        if canonical is None:
            canonical = next((k for k in keys_sorted if "_" in k), keys_sorted[0])
        if canonical in UNSAFE_HOST_PLUGIN_TYPES:
            continue
        aliases = [k for k in keys_sorted if k != canonical]
        category, description = _PLUGIN_META.get(
            canonical, ("general", f"ADK plugin '{canonical}'.")
        )
        items.append(
            {
                "type": canonical,
                "aliases": aliases,
                "category": category,
                "description": description,
            }
        )
    items.sort(key=lambda x: (x["category"], x["type"]))
    return items


def _build_callbacks_catalog() -> dict[str, list[dict[str, str]]]:
    catalog: dict[str, list[dict[str, str]]] = {}
    for slot in CALLBACK_REGISTRY:
        names = sorted(
            set(_BUILTIN_CALLBACK_FACTORIES.get(slot, {}).keys())
            | set(CALLBACK_REGISTRY.get(slot, {}).keys())
        )
        slot_meta = _CALLBACK_META.get(slot, {})
        entries: list[dict[str, str]] = []
        for name in names:
            desc = slot_meta.get(name, "")
            if not desc:
                fn = CALLBACK_REGISTRY.get(slot, {}).get(name)
                doc = inspect.getdoc(fn) if fn is not None else None
                desc = doc.splitlines()[0].strip() if doc else f"Registered callback '{name}'."
            entries.append({"name": name, "description": desc})
        catalog[slot] = entries
    return catalog


def build_agent_capability_catalog() -> dict[str, Any]:
    """Build the complete live Agent capability catalog for UI builders and AI coding agents."""
    try:
        config_schema: dict[str, Any] = AgentNodeSpec.model_json_schema()
    except Exception:
        config_schema = {}

    return {
        "adk_version": "2.0",
        "template_types": [dict(t) for t in _TEMPLATE_METADATA],
        "builtin_tools": _build_builtin_tools_catalog(),
        "plugins": _build_plugins_catalog(),
        "callbacks": _build_callbacks_catalog(),
        "workflow_node_kinds": [dict(w) for w in _WORKFLOW_NODE_KINDS],
        "orchestration_patterns": [dict(p) for p in _ORCHESTRATION_PATTERNS],
        "presets": list_agent_presets(),
        "config_schema": config_schema,
        "validation_notes": list(_VALIDATION_NOTES),
    }
