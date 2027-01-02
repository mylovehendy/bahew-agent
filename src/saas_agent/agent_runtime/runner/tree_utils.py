"""ADK agent tree utilities: shallow cloning, tool sanitization, LangGraph registry, and AGUIToolset binding."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
import copy
import logging
from typing import Any, Optional

from ag_ui_adk import AGUIToolset
from ag_ui_adk.a2ui_tool import A2UISubAgentTool
from ag_ui_adk.client_proxy_toolset import ClientProxyToolset
from ag_ui_adk.config import PredictStateMapping
from google.adk.agents import BaseAgent, LlmAgent
from google.adk.agents.mcp_instruction_provider import McpInstructionProvider
try:
    from google.adk.flows.llm_flows.extensions._agent_transfer import (
        _get_transfer_targets as get_transfer_targets,
    )
except ImportError:
    from google.adk.flows.llm_flows.agent_transfer import (
        _get_transfer_targets as get_transfer_targets,
    )
from google.adk.tools._node_tool import NodeTool
from google.adk.tools.agent_tool import AgentTool
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.base_toolset import BaseToolset
from google.adk.workflow import START, Workflow

from saas_agent.agent_runtime.agent_spec import sanitize_adk_agent_name
from saas_agent.agent_runtime.mcp_skills import _PooledMcpToolset

_LANGGRAPH_REGISTRY: dict[tuple[Optional[str], str], Any] = {}
logger = logging.getLogger(__name__)


def register_langgraph(
    name: str,
    compiled_graph: Any,
    *,
    app_id: Optional[Any] = None,
) -> None:
    """Register a compiled LangGraph graph for `template_type='langgraph_agent'`, optionally scoped by `app_id`."""
    key = name.strip().lower()
    if not key:
        raise ValueError("graph name must not be empty")
    scope = str(app_id) if app_id is not None else None
    _LANGGRAPH_REGISTRY[(scope, key)] = compiled_graph


def _ensure_default_langgraph_registered() -> Any:
    """Lazily register a built-in demo `default_graph` compiled LangGraph when available."""
    existing = _LANGGRAPH_REGISTRY.get((None, "default_graph"))
    if existing is not None:
        return existing
    try:
        from langchain_core.messages import AIMessage
        from langgraph.graph import END, MessagesState, START, StateGraph
    except Exception:
        return None

    def _analyze_node(state: MessagesState) -> dict[str, Any]:
        msgs = state.get("messages") or []
        last_text = ""
        for msg in reversed(msgs):
            content = getattr(msg, "content", "")
            if isinstance(content, str) and content.strip():
                last_text = content.strip()
                break
        intent = "query"
        if any(k in last_text.lower() for k in ("计算", "calc", "+", "*", "math")):
            intent = "computation"
        elif any(k in last_text.lower() for k in ("状态", "status", "健康", "check")):
            intent = "diagnostics"
        return {
            "messages": [
                AIMessage(
                    content=(
                        f"[LangGraph default_graph] 节点流转: classify(intent={intent}) -> respond\n"
                        f"已接收输入: {last_text or '(empty)'}"
                    )
                )
            ]
        }

    builder = StateGraph(MessagesState)
    builder.add_node("classify_and_respond", _analyze_node)
    builder.add_edge(START, "classify_and_respond")
    builder.add_edge("classify_and_respond", END)
    compiled = builder.compile()
    _LANGGRAPH_REGISTRY[(None, "default_graph")] = compiled
    return compiled


def _resolve_registered_langgraph(name: str, *, app_id: Optional[Any]) -> Any:
    key = name.strip().lower()
    if app_id is not None:
        scoped = _LANGGRAPH_REGISTRY.get((str(app_id), key))
        if scoped is not None:
            return scoped
    found = _LANGGRAPH_REGISTRY.get((None, key))
    if found is None and key == "default_graph":
        return _ensure_default_langgraph_registered()
    return found


def _sanitize_adk_agent_name(slug: str) -> str:
    """Ensure agent name is a valid Python identifier for ADK LlmAgent."""
    return sanitize_adk_agent_name(slug)


def _shallow_copy_workflow_graph(graph: Any) -> Any:
    """Shallow-copy a Workflow `Graph` and every non-START node inside it."""
    node_map: dict[int, Any] = {}

    def _copy_node(node: Any) -> Any:
        nid = id(node)
        if nid in node_map:
            return node_map[nid]
        if node is START or getattr(node, "name", None) == START.name:
            node_map[nid] = node
            return node
        copied_node = _shallow_copy_agent_tree(node)
        node_map[nid] = copied_node
        return copied_node

    new_edges = [
        edge.model_copy(
            update={
                "from_node": _copy_node(edge.from_node),
                "to_node": _copy_node(edge.to_node),
            }
        )
        for edge in getattr(graph, "edges", None) or ()
    ]
    new_nodes = [_copy_node(n) for n in getattr(graph, "nodes", None) or ()]
    return graph.model_copy(update={"edges": new_edges, "nodes": new_nodes})


def iter_agent_tree_nodes(root: Any) -> Iterator[Any]:
    """Yield every unique node across `sub_agents`, `Workflow.graph`, `_ParallelWorker`, `Node`, `AgentTool`, and `NodeTool`."""
    if root is None:
        return
    visited: set[int] = set()
    stack: list[Any] = [root]
    while stack:
        node = stack.pop()
        if node is None or id(node) in visited:
            continue
        if node is START or getattr(node, "name", None) == START.name:
            continue
        visited.add(id(node))
        yield node

        iter_static = getattr(node, "_iter_static_children", None)
        if callable(iter_static):
            try:
                for child in iter_static():
                    if child is not None:
                        stack.append(child)
            except Exception:
                pass

        for tool in getattr(node, "tools", None) or ():
            if isinstance(tool, AgentTool) and getattr(tool, "agent", None) is not None:
                stack.append(tool.agent)
            elif isinstance(tool, NodeTool) and getattr(tool, "node", None) is not None:
                stack.append(tool.node)
            elif getattr(tool, "agent", None) is not None:
                stack.append(tool.agent)
        for sub in getattr(node, "sub_agents", None) or ():
            stack.append(sub)
        graph = getattr(node, "graph", None)
        if graph is not None:
            for wf_node in getattr(graph, "nodes", None) or ():
                if wf_node is START or getattr(wf_node, "name", None) == START.name:
                    continue
                stack.append(wf_node)
        inner_pw = getattr(node, "_node", None)
        if inner_pw is not None:
            stack.append(inner_pw)
        inner_node = getattr(node, "_inner_node", None)
        if inner_node is not None:
            stack.append(inner_node)


def _shallow_copy_agent_tree(agent: Any) -> Any:
    """Shallow-copy an ADK agent tree including `sub_agents`, `AgentTool`, `NodeTool`, `_ParallelWorker`, and `Workflow.graph`."""
    try:
        copied = agent.model_copy(deep=False)
    except AttributeError:
        return agent

    orig_mode_tools = list(getattr(agent, "_constructed_mode_tools", None) or ())
    constructed_ids = {id(t) for t in orig_mode_tools}

    tools = getattr(agent, "tools", None)
    kept_tools: Optional[list[Any]] = None
    if isinstance(tools, (list, tuple)):
        current_ids = {id(t) for t in tools}
        kept_tools = []
        for t in tools:
            if id(t) in constructed_ids:
                continue
            if isinstance(t, AgentTool) and getattr(t, "agent", None) is not None:
                t_copy = copy.copy(t)
                t_copy.agent = _shallow_copy_agent_tree(t.agent)
                kept_tools.append(t_copy)
            elif isinstance(t, NodeTool) and getattr(t, "node", None) is not None:
                t_copy = copy.copy(t)
                t_copy.node = _shallow_copy_agent_tree(t.node)
                kept_tools.append(t_copy)
            else:
                kept_tools.append(t)
        copied.tools = kept_tools
    else:
        current_ids = set()

    sub_agents = getattr(agent, "sub_agents", None)
    if isinstance(sub_agents, (list, tuple)):
        copied_subs = [_shallow_copy_agent_tree(sa) for sa in sub_agents]
        for sub, original in zip(copied_subs, sub_agents):
            if isinstance(sub, BaseAgent) and sub is not original:
                sub.parent_agent = copied
        copied.sub_agents = copied_subs

    if isinstance(copied, LlmAgent) and kept_tools is not None and hasattr(copied, "_build_mode_tools"):
        taken_names = {
            getattr(t, "name", None)
            for t in kept_tools
            if isinstance(t, BaseTool) and getattr(t, "name", None)
        }
        taken_names.update(
            getattr(t, "name", None)
            for t in orig_mode_tools
            if id(t) not in current_ids and getattr(t, "name", None)
        )
        rebuilt_mode_tools = [
            t
            for t in copied._build_mode_tools()
            if getattr(t, "name", None) not in taken_names
        ]
        kept_tools.extend(rebuilt_mode_tools)
        copied.tools = kept_tools
        object.__setattr__(copied, "_constructed_mode_tools", rebuilt_mode_tools)

    if getattr(agent, "_node", None) is not None:
        object.__setattr__(copied, "_node", _shallow_copy_agent_tree(agent._node))
    if getattr(agent, "_inner_node", None) is not None:
        object.__setattr__(copied, "_inner_node", _shallow_copy_agent_tree(agent._inner_node))

    if isinstance(copied, Workflow) and getattr(copied, "graph", None) is not None:
        copied.graph = _shallow_copy_workflow_graph(copied.graph)
    return copied


def _tool_declaration_name(tool: Any) -> Optional[str]:
    """Return the LLM tool declaration name for single tools, or None for toolsets/provider dicts."""
    if isinstance(tool, (BaseToolset, dict)):
        return None
    name = getattr(tool, "name", None)
    if isinstance(name, str) and name:
        return name
    if callable(tool):
        fn_name = getattr(tool, "__name__", None)
        if isinstance(fn_name, str) and fn_name:
            return fn_name
    return None


def _sanitize_agent_tree_tools(root_agent: Any) -> Any:
    """Strip static `transfer_to_agent` when ADK auto-injects it, and deduplicate tool names per node."""
    for node in iter_agent_tree_nodes(root_agent):
        if isinstance(node, LlmAgent) and isinstance(getattr(node, "tools", None), list):
            has_transfer_targets = bool(get_transfer_targets(node))
            seen_names: set[str] = set()
            filtered_tools: list[Any] = []
            changed = False

            for tool in node.tools:
                decl_name = _tool_declaration_name(tool)
                if has_transfer_targets and decl_name == "transfer_to_agent":
                    logger.debug(
                        "Stripping redundant static 'transfer_to_agent' from LlmAgent '%s' "
                        "because ADK auto-injects TransferToAgentTool for its transfer targets.",
                        getattr(node, "name", ""),
                    )
                    changed = True
                    continue
                if decl_name is not None:
                    if decl_name in seen_names:
                        logger.debug(
                            "Deduplicating tool '%s' on LlmAgent '%s'.",
                            decl_name,
                            getattr(node, "name", ""),
                        )
                        changed = True
                        continue
                    seen_names.add(decl_name)
                filtered_tools.append(tool)

            if changed:
                node.tools[:] = filtered_tools
    return root_agent


def _collect_output_schema_agent_names(root: Any) -> set[str]:
    """Collect names of `LlmAgent` nodes declaring `output_schema` so structured outputs stay hidden."""
    return {
        node.name
        for node in iter_agent_tree_nodes(root)
        if isinstance(node, LlmAgent) and getattr(node, "output_schema", None)
    }


def _tree_contains_agui_toolset(root: Any) -> bool:
    """Return True if any `LlmAgent` in the tree holds an `AGUIToolset` or `A2UISubAgentTool`."""
    for node in iter_agent_tree_nodes(root):
        for tool in getattr(node, "tools", None) or ():
            if isinstance(tool, (AGUIToolset, A2UISubAgentTool)):
                return True
    return False


def _replace_agui_toolsets_in_tree(
    *,
    root_agent: Any,
    frontend_tools: list[Any],
    event_queue: asyncio.Queue[Any],
    predict_state: Optional[list[PredictStateMapping]] = None,
    long_running_tool_ids: Optional[set[str]] = None,
    a2ui_inference_format: Optional[str] = None,
    inject_a2ui_tool: Optional[A2UISubAgentTool] = None,
) -> tuple[Any, list[ClientProxyToolset]]:
    """Return a shallow-copied agent tree with per-run `ClientProxyToolset` and `A2UISubAgentTool` bindings."""
    if not _tree_contains_agui_toolset(root_agent) and inject_a2ui_tool is None:
        return root_agent, []

    copied_root = _shallow_copy_agent_tree(root_agent)
    created_proxies: list[ClientProxyToolset] = []
    lro_set = long_running_tool_ids if long_running_tool_ids is not None else set()

    for node in iter_agent_tree_nodes(copied_root):
        if isinstance(node, LlmAgent) and getattr(node, "tools", None):
            new_tools: list[Any] = []
            replaced = False
            for tool in node.tools:
                if isinstance(tool, AGUIToolset):
                    proxy = ClientProxyToolset(
                        ag_ui_tools=frontend_tools,
                        event_queue=event_queue,
                        tool_filter=tool.tool_filter,
                        tool_name_prefix=tool.tool_name_prefix,
                        predict_state=predict_state,
                    )
                    proxy._long_running_tool_ids = lro_set
                    created_proxies.append(proxy)
                    new_tools.append(proxy)
                    replaced = True
                elif isinstance(tool, A2UISubAgentTool):
                    new_tools.append(
                        tool.for_run(event_queue, inference_format=a2ui_inference_format)
                    )
                    replaced = True
                else:
                    new_tools.append(tool)
            if replaced:
                node.tools = new_tools

    if (
        inject_a2ui_tool is not None
        and isinstance(copied_root, LlmAgent)
        and not any(
            getattr(t, "name", None) == inject_a2ui_tool.name
            for t in (getattr(copied_root, "tools", None) or ())
        )
    ):
        copied_root.tools = [
            *list(copied_root.tools or ()),
            inject_a2ui_tool.for_run(event_queue, inference_format=a2ui_inference_format),
        ]
    return copied_root, created_proxies


def collect_pooled_mcp_toolsets(root: Any) -> list[_PooledMcpToolset]:
    return [
        t
        for node in iter_agent_tree_nodes(root)
        for t in getattr(node, "tools", None) or ()
        if isinstance(t, _PooledMcpToolset)
    ]


def collect_node_external_resources(root: Any) -> list[Any]:
    """Collect `RemoteA2aAgent` instances and `McpInstructionProvider` session managers for teardown."""
    resources: list[Any] = []
    seen: set[int] = set()
    for node in iter_agent_tree_nodes(root):
        if callable(getattr(node, "cleanup", None)) and id(node) not in seen:
            seen.add(id(node))
            resources.append(node)
        inst = getattr(node, "instruction", None)
        mcp_inst = (
            inst
            if isinstance(inst, McpInstructionProvider)
            else getattr(inst, "_mcp_instruction_provider", None)
        )
        if mcp_inst is not None:
            mgr = getattr(mcp_inst, "_mcp_session_manager", None)
            if mgr is not None and callable(getattr(mgr, "close", None)) and id(mgr) not in seen:
                seen.add(id(mgr))
                resources.append(mgr)
    return resources


async def close_node_external_resources(root_node: Any) -> None:
    """Close `RemoteA2aAgent` HTTP clients and `McpInstructionProvider` sessions on a node tree."""
    for res in collect_node_external_resources(root_node):
        fn = getattr(res, "cleanup", None) or getattr(res, "close", None)
        if not callable(fn):
            continue
        try:
            out = fn()
            if hasattr(out, "__await__"):
                await out
        except Exception:
            logger.warning(
                "Failed closing external node resource %s",
                type(res).__name__,
                exc_info=True,
            )


async def close_unpooled_node_toolsets(root_node: Any) -> None:
    """Close non-pooled toolsets, RemoteA2aAgent pools, and McpInstructionProvider sessions."""
    for node in iter_agent_tree_nodes(root_node):
        for t in getattr(node, "tools", None) or ():
            t_close = getattr(t, "close", None)
            if callable(t_close) and not isinstance(t, _PooledMcpToolset):
                try:
                    t_res = t_close()
                    if hasattr(t_res, "__await__"):
                        await t_res
                except Exception:
                    logger.warning(
                        "Failed closing unpooled toolset %s",
                        type(t).__name__,
                        exc_info=True,
                    )
    await close_node_external_resources(root_node)
