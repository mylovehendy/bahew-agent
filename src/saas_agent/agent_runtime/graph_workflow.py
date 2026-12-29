"""Declarative ADK 2.0 Graph Workflow Builder (`google.adk.workflow`).

Supports building multi-app-safe ADK 2.0 `Workflow` graphs from JSON specs:
- Node kinds:
  - `llm_agent`: ADK `LlmAgent` node
  - `join`: ADK `JoinNode` fan-in aggregator
  - `human_input`: ADK `FunctionNode` yielding `google.adk.events.RequestInput`
  - `router`: Deterministic rule-based `FunctionNode` emitting `Event(output=..., route=...)`
  - `transform`: Safe declarative `FunctionNode` (template / key-pick / static merge)
  - `a2a`: ADK `RemoteA2aAgent` node
- Edges:
  - `START` -> node(s)
  - node -> node(s) (fan-out)
  - conditional routing edges (`route: str | int | bool | list | "__DEFAULT__"`)
- Node & Workflow `RetryConfig`, `timeout`, `max_concurrency`, `input_schema`, `output_schema`.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
import json
import math
import re
from typing import Any, Callable, Optional, Sequence

from google.adk.agents import BaseAgent, Context, LlmAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events.event import Event
from google.adk.events.event_actions import EventActions
from google.adk.events.request_input import RequestInput
from google.adk.tools.function_tool import FunctionTool
from google.adk.workflow import (
    BaseNode,
    DEFAULT_ROUTE,
    Edge,
    FunctionNode,
    JoinNode,
    RetryConfig,
    START,
    Workflow,
    node as wrap_workflow_node,
)
from pydantic import BaseModel, Field, ValidationError, create_model

from saas_agent.domain.exceptions import DomainError

_DYNAMIC_SCHEMA_CACHE: dict[str, type[BaseModel]] = {}


def resolve_pydantic_model_schema(
    raw_schema: Any,
    model_name: str = "DynamicInputSchema",
) -> Optional[type[BaseModel]]:
    """Convert a JSON Schema dict into a cached dynamic Pydantic `BaseModel` class for ADK `input_schema`/`output_schema`/`state_schema`."""
    if raw_schema is None:
        return None
    if isinstance(raw_schema, type) and issubclass(raw_schema, BaseModel):
        return raw_schema
    if not isinstance(raw_schema, dict):
        raise DomainError(f"Unsupported schema type for '{model_name}': {type(raw_schema).__name__}")

    props = raw_schema.get("properties") or {}
    required = sorted(str(r) for r in (raw_schema.get("required") or []))
    canonical_props: dict[str, dict[str, Any]] = {}
    for field_name, prop_spec in sorted(props.items(), key=lambda kv: str(kv[0])):
        if isinstance(prop_spec, dict):
            canonical_props[str(field_name)] = {
                "type": str(prop_spec.get("type") or "string").lower(),
                "description": prop_spec.get("description"),
                "has_default": "default" in prop_spec,
                "default": prop_spec.get("default"),
            }
        else:
            canonical_props[str(field_name)] = {"raw": True}

    cache_key = json.dumps(
        {"properties": canonical_props, "required": required},
        sort_keys=True,
        default=repr,
    )
    cached = _DYNAMIC_SCHEMA_CACHE.get(cache_key)
    if cached is not None:
        return cached

    type_map: dict[str, Any] = {
        "string": str,
        "integer": int,
        "number": float,
        "boolean": bool,
        "array": list[Any],
        "object": dict[str, Any],
    }
    required_set = set(required)
    fields: dict[str, Any] = {}
    for field_name, prop_spec in props.items():
        if not isinstance(prop_spec, dict):
            fields[str(field_name)] = (Any, ...)
            continue
        py_type = type_map.get(str(prop_spec.get("type") or "string").lower(), Any)
        desc = prop_spec.get("description")
        default = prop_spec.get("default")
        if str(field_name) in required_set and "default" not in prop_spec:
            fields[str(field_name)] = (py_type, Field(..., description=desc))
        else:
            fields[str(field_name)] = (Optional[py_type], Field(default=default, description=desc))
    model_cls = create_model(sanitize_node_name(model_name), **fields)
    _DYNAMIC_SCHEMA_CACHE[cache_key] = model_cls
    return model_cls


def sanitize_node_name(raw: str) -> str:
    """Ensure a workflow node name is a valid non-reserved Python identifier (`str.isidentifier()`)."""
    cleaned = re.sub(r"[^a-zA-Z0-9_]", "_", raw.strip())
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"node_{cleaned}"
    cleaned = cleaned[:64]
    if cleaned == "user":
        return "user_agent"
    return cleaned


def _parse_retry_config(raw: Any) -> Optional[RetryConfig]:
    if not isinstance(raw, dict) or not raw:
        return None
    kwargs: dict[str, Any] = {}
    if raw.get("max_attempts") is not None:
        kwargs["max_attempts"] = int(raw["max_attempts"])
    for key in ("initial_delay", "max_delay", "backoff_factor", "jitter"):
        if raw.get(key) is not None:
            kwargs[key] = float(raw[key])
    if "exceptions" in raw and raw["exceptions"] is not None:
        raw_exceptions = raw["exceptions"]
        if isinstance(raw_exceptions, (str, bytes, bytearray)) or not isinstance(
            raw_exceptions, (list, tuple, set, frozenset)
        ):
            raise DomainError(
                "retry_config.exceptions must be a list/sequence of exception class names"
            )
        kwargs["exceptions"] = [str(e) for e in raw_exceptions]
    try:
        return RetryConfig(**kwargs)
    except (ValidationError, ValueError) as exc:
        raise DomainError(f"Invalid retry_config: {exc}") from exc


def _extract_state_path_value(state: Any, key_path: str, field_path: Optional[str] = None) -> tuple[bool, Any]:
    """Resolve `state_key` (supporting dotted nested paths like `research_evaluation.grade`)."""
    raw = str(key_path or "").strip()
    if not raw:
        return False, None
    if "." in raw and not field_path:
        root_key, nested = raw.split(".", 1)
        if root_key not in state:
            return False, None
        return True, _extract_field_value(state.get(root_key), nested)
    if raw not in state:
        return False, None
    val = state.get(raw)
    if field_path:
        val = _extract_field_value(val, field_path)
    return True, val


class StateConditionEscalationAgent(BaseAgent):
    """Data-driven loop stopper (`EventActions(escalate=True)`) adapted from `deep-search`."""

    state_key: str
    field_path: Optional[str] = None
    expected_value: Any = True

    def __init__(
        self,
        *,
        name: str,
        state_key: str,
        expected_value: Any = True,
        field_path: Optional[str] = None,
    ) -> None:
        super().__init__(
            name=name,
            state_key=state_key,
            field_path=field_path,
            expected_value=expected_value,
        )

    async def _run_async_impl(
        self, ctx: InvocationContext
    ) -> AsyncGenerator[Event, None]:
        found, value = _extract_state_path_value(
            ctx.session.state, self.state_key, self.field_path
        )
        matched = found and value == self.expected_value
        if matched:
            yield Event(author=self.name, actions=EventActions(escalate=True))
        else:
            yield Event(author=self.name)


def _build_escalation_checker_node(
    name: str,
    spec: dict[str, Any],
    *,
    retry_config: Optional[RetryConfig] = None,
    timeout: Optional[float] = None,
) -> FunctionNode:
    state_key = str(spec.get("state_key") or "").strip()
    if not state_key:
        raise DomainError(f"Workflow escalation_checker node '{name}' requires 'state_key'")
    field_path = str(spec.get("field")).strip() if spec.get("field") else None
    has_expected = "expected_value" in spec or "equals" in spec
    expected_val = spec.get("expected_value") if "expected_value" in spec else spec.get("equals", True)
    max_iters_raw = spec.get("max_iterations")
    max_iters = max(1, int(max_iters_raw)) if max_iters_raw is not None else None
    iter_key = f"temp:_adk_esc_iter_{name}"
    inv_key = f"temp:_adk_esc_inv_{name}"

    def _checker_step(node_input: Any, ctx: Context):
        state_updates: dict[str, Any] = {}
        hit_max = False
        if max_iters is not None:
            current_inv = getattr(ctx, "invocation_id", "")
            prev_count = (
                int(ctx.state.get(iter_key, 0) or 0)
                if ctx.state.get(inv_key) == current_inv
                else 0
            )
            count = prev_count + 1
            hit_max = count >= max_iters
            state_updates[iter_key] = 0 if hit_max else count
            state_updates[inv_key] = current_inv

        found, value = _extract_state_path_value(ctx.state, state_key, field_path)
        matched = (found and value == expected_val) if has_expected else (found and bool(value))
        if matched or hit_max:
            yield Event(
                output=node_input,
                state=state_updates or None,
                actions=EventActions(escalate=True),
                route="ESCALATE",
                branch=ctx.branch,
            )
            return
        yield Event(
            output=node_input,
            state=state_updates or None,
            route="CONTINUE",
            branch=ctx.branch,
        )

    kwargs: dict[str, Any] = {"func": _checker_step, "name": name}
    if retry_config is not None:
        kwargs["retry_config"] = retry_config
    if timeout is not None:
        kwargs["timeout"] = timeout
    return FunctionNode(**kwargs)


def _try_parse_json_payload(data: Any) -> Optional[dict[str, Any]]:
    if isinstance(data, dict):
        return data
    text_val = _text_of_input(data).strip()
    if not text_val:
        return None
    try:
        parsed = json.loads(text_val)
        if isinstance(parsed, dict):
            return parsed
    except (ValueError, TypeError):
        pass
    start = text_val.find("{")
    end = text_val.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text_val[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except (ValueError, TypeError):
            return None
    return None


def _coerce_number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            num = float(stripped)
            return num if math.isfinite(num) else None
        except ValueError:
            return None
    return None


def _extract_field_value(data: Any, field: Optional[str]) -> Any:
    if not field:
        return data
    cur = data
    if not isinstance(cur, dict):
        parsed = _try_parse_json_payload(cur)
        if parsed is not None:
            cur = parsed
    for part in str(field).split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif hasattr(cur, part):
            cur = getattr(cur, part)
        else:
            return None
    return cur


def _text_of_input(node_input: Any) -> str:
    if isinstance(node_input, str):
        return node_input
    if isinstance(node_input, dict):
        return str(node_input)
    parts = getattr(node_input, "parts", None)
    if parts:
        texts = [getattr(p, "text", None) for p in parts if getattr(p, "text", None)]
        if texts:
            return "\n".join(texts)
    return str(node_input) if node_input is not None else ""


def _build_human_input_node(
    node_name: str,
    spec: dict[str, Any],
    *,
    retry_config: Optional[RetryConfig],
    timeout: Optional[float],
) -> FunctionNode:
    message = str(spec.get("message") or "Please provide input to continue the workflow.")
    payload = spec.get("payload")
    payload_state_key = spec.get("payload_state_key")
    response_schema = spec.get("response_schema")
    interrupt_prefix = str(spec.get("interrupt_id") or f"wf_input_{node_name}")

    def _human_input_step(node_input: Any, ctx: Context):
        if payload is not None:
            req_payload = payload
        elif payload_state_key:
            state_payload = ctx.state.get(str(payload_state_key))
            combined: dict[str, Any] = {}
            if state_payload is not None:
                combined["event_data"] = state_payload
            if node_input is not None:
                combined["previous_output"] = node_input
            req_payload = combined or None
        else:
            req_payload = (
                {"previous_output": node_input} if node_input is not None else None
            )
        yield RequestInput(
            interrupt_id=interrupt_prefix,
            message=message,
            payload=req_payload,
            response_schema=response_schema,
        )

    return FunctionNode(
        func=_human_input_step,
        name=node_name,
        rerun_on_resume=bool(spec.get("rerun_on_resume", False)),
        retry_config=retry_config,
        timeout=timeout,
    )


def _build_router_node(
    node_name: str,
    spec: dict[str, Any],
    *,
    retry_config: Optional[RetryConfig],
    timeout: Optional[float],
) -> FunctionNode:
    rules = [r for r in (spec.get("rules") or []) if isinstance(r, dict)]
    default_route = spec.get("default_route", DEFAULT_ROUTE)
    state_key_fallback = spec.get("state_key")
    save_parsed_to_state = spec.get("save_parsed_to_state")
    max_iters_raw = spec.get("max_iterations")
    max_iters = int(max_iters_raw) if max_iters_raw is not None else None
    max_iters_route = spec.get("max_iterations_route", default_route)

    def _router_step(node_input: Any, ctx: Context):
        state_updates: dict[str, Any] = {}
        if max_iters is not None:
            current_inv = getattr(ctx, "invocation_id", "")
            iter_key = f"temp:_adk_router_iter_{node_name}"
            inv_key = f"temp:_adk_router_inv_{node_name}"
            prev_count = (
                int(ctx.state.get(iter_key, 0) or 0)
                if ctx.state.get(inv_key) == current_inv
                else 0
            )
            count = prev_count + 1
            if count >= max(1, max_iters):
                state_updates[iter_key] = 0
                state_updates[inv_key] = current_inv
                yield Event(
                    output=node_input,
                    state=state_updates,
                    route=max_iters_route,
                    branch=ctx.branch,
                )
                return
            state_updates[iter_key] = count
            state_updates[inv_key] = current_inv

        parsed_payload = _try_parse_json_payload(node_input)
        if save_parsed_to_state and parsed_payload is not None:
            state_updates[str(save_parsed_to_state)] = parsed_payload

        text_val = _text_of_input(node_input)
        matched_route = default_route
        for rule in rules:
            field = rule.get("field")
            candidate = (
                _extract_field_value(node_input, str(field))
                if field
                else (
                    ctx.state.get(str(state_key_fallback))
                    if state_key_fallback
                    else text_val
                )
            )
            checks: list[bool] = []
            if "equals" in rule:
                checks.append(candidate == rule["equals"])
            if "ne" in rule:
                checks.append(candidate != rule["ne"])
            if "contains" in rule:
                checks.append(str(rule["contains"]).lower() in str(candidate or "").lower())
            if "regex" in rule:
                checks.append(bool(re.search(str(rule["regex"]), str(candidate or ""))))
            for op_key, op_fn in (
                ("gt", lambda a, b: a > b),
                ("gte", lambda a, b: a >= b),
                ("lt", lambda a, b: a < b),
                ("lte", lambda a, b: a <= b),
            ):
                if op_key in rule:
                    lhs = _coerce_number(candidate)
                    rhs = _coerce_number(rule[op_key])
                    checks.append(lhs is not None and rhs is not None and op_fn(lhs, rhs))
            if checks and all(checks):
                matched_route = rule.get("route", default_route)
                break

        yield Event(
            output=node_input,
            state=state_updates,
            route=matched_route,
            branch=ctx.branch,
        )

    return FunctionNode(
        func=_router_step,
        name=node_name,
        retry_config=retry_config,
        timeout=timeout,
    )


def _build_transform_node(
    node_name: str,
    spec: dict[str, Any],
    *,
    retry_config: Optional[RetryConfig],
    timeout: Optional[float],
) -> FunctionNode:
    template = spec.get("template")
    pick_keys = spec.get("pick_keys")
    static_merge = spec.get("merge")

    def _transform_step(node_input: Any, ctx: Context) -> Any:
        del ctx
        if isinstance(template, str):
            text_val = _text_of_input(node_input)
            return template.replace("{{input}}", text_val)
        if isinstance(node_input, dict):
            base = (
                {k: node_input.get(k) for k in pick_keys}
                if isinstance(pick_keys, list)
                else dict(node_input)
            )
            if isinstance(static_merge, dict):
                base.update(static_merge)
            return base
        if isinstance(static_merge, dict):
            return {"input": _text_of_input(node_input), **static_merge}
        return _text_of_input(node_input)

    return FunctionNode(
        func=_transform_step,
        name=node_name,
        retry_config=retry_config,
        timeout=timeout,
    )


def build_declarative_graph_workflow(
    *,
    workflow_name: str,
    workflow_spec: dict[str, Any],
    llm_node_builder: Callable[[dict[str, Any]], BaseAgent],
    a2a_node_builder: Callable[[dict[str, Any]], BaseAgent],
    tool_resolver: Optional[Callable[[dict[str, Any]], Any]] = None,
) -> Workflow:
    """Build an ADK 2.0 `Workflow` from a declarative JSON graph specification."""
    raw_nodes = workflow_spec.get("nodes") or []
    raw_edges = workflow_spec.get("edges") or []
    if not isinstance(raw_nodes, list) or not raw_nodes:
        raise DomainError("graph_workflow requires a non-empty 'workflow.nodes' list")
    if not isinstance(raw_edges, list) or not raw_edges:
        raise DomainError("graph_workflow requires a non-empty 'workflow.edges' list")

    nodes_by_name: dict[str, BaseNode] = {}
    for node_spec in raw_nodes:
        if not isinstance(node_spec, dict) or not node_spec.get("name"):
            raise DomainError("Each workflow node requires a 'name'")
        raw_name = str(node_spec["name"])
        node_name = sanitize_node_name(raw_name)
        kind = str(node_spec.get("kind") or "llm_agent").strip().lower()
        retry_cfg = _parse_retry_config(node_spec.get("retry_config"))
        timeout = (
            float(node_spec["timeout"])
            if node_spec.get("timeout") is not None
            else None
        )

        if kind == "join":
            node_obj: BaseNode = JoinNode(
                name=node_name,
                description=str(node_spec.get("description") or ""),
                retry_config=retry_cfg,
                timeout=timeout,
                input_schema=resolve_pydantic_model_schema(
                    node_spec.get("input_schema"), f"{node_name}_Input"
                ),
                output_schema=resolve_pydantic_model_schema(
                    node_spec.get("output_schema"), f"{node_name}_Output"
                ),
            )
        elif kind == "human_input":
            node_obj = _build_human_input_node(
                node_name,
                node_spec,
                retry_config=retry_cfg,
                timeout=timeout,
            )
        elif kind == "router":
            node_obj = _build_router_node(
                node_name,
                node_spec,
                retry_config=retry_cfg,
                timeout=timeout,
            )
        elif kind == "transform":
            node_obj = _build_transform_node(
                node_name,
                node_spec,
                retry_config=retry_cfg,
                timeout=timeout,
            )
        elif kind == "escalation_checker":
            node_obj = _build_escalation_checker_node(
                node_name,
                node_spec,
                retry_config=retry_cfg,
                timeout=timeout,
            )
        elif kind == "tool":
            if tool_resolver is None:
                raise DomainError("Workflow tool nodes require a tool_resolver")
            tool_like = tool_resolver(node_spec)
            node_kwargs: dict[str, Any] = {"name": node_name}
            if retry_cfg is not None:
                node_kwargs["retry_config"] = retry_cfg
            if timeout is not None:
                node_kwargs["timeout"] = timeout
            parallel_worker = bool(node_spec.get("parallel_worker", False))
            if node_spec.get("parallel_worker") is not None:
                node_kwargs["parallel_worker"] = parallel_worker
            if node_spec.get("max_parallel_workers") is not None:
                if not parallel_worker:
                    raise DomainError(
                        f"Workflow tool node '{raw_name}' sets 'max_parallel_workers' "
                        "without 'parallel_worker=True'"
                    )
                node_kwargs["max_parallel_workers"] = int(node_spec["max_parallel_workers"])
            if node_spec.get("parameter_binding") in ("state", "node_input"):
                node_kwargs["parameter_binding"] = node_spec["parameter_binding"]
            if node_spec.get("require_confirmation") is not None:
                node_kwargs["require_confirmation"] = bool(node_spec["require_confirmation"])
            if (
                node_spec.get("parameter_binding") in ("state", "node_input")
                or node_spec.get("require_confirmation") is not None
            ):
                if isinstance(tool_like, FunctionTool) and callable(getattr(tool_like, "func", None)):
                    tool_like = tool_like.func
                elif not callable(tool_like):
                    raise DomainError(
                        f"Workflow tool node '{raw_name}' with 'require_confirmation' or "
                        "'parameter_binding' requires a Python callable or FunctionTool"
                    )
            node_obj = wrap_workflow_node(tool_like, **node_kwargs)
        elif kind == "workflow":
            sub_wf_spec = node_spec.get("workflow")
            if not isinstance(sub_wf_spec, dict):
                raise DomainError(f"Workflow node '{raw_name}' with kind='workflow' requires 'workflow' spec")
            node_obj = build_declarative_graph_workflow(
                workflow_name=node_name,
                workflow_spec=sub_wf_spec,
                llm_node_builder=llm_node_builder,
                a2a_node_builder=a2a_node_builder,
                tool_resolver=tool_resolver,
            )
            if retry_cfg is not None:
                node_obj = node_obj.model_copy(update={"retry_config": retry_cfg})
            if timeout is not None:
                node_obj = node_obj.model_copy(update={"timeout": timeout})
        elif kind == "a2a":
            node_obj = a2a_node_builder(node_spec)
            if retry_cfg is not None:
                node_obj = node_obj.model_copy(update={"retry_config": retry_cfg})
            if timeout is not None:
                node_obj = node_obj.model_copy(update={"timeout": timeout})
        elif kind == "llm_agent":
            spec_copy = dict(node_spec)
            spec_copy["name"] = node_name
            node_obj = llm_node_builder(spec_copy)
            if retry_cfg is not None:
                node_obj = node_obj.model_copy(update={"retry_config": retry_cfg})
            if timeout is not None:
                node_obj = node_obj.model_copy(update={"timeout": timeout})
        else:
            raise DomainError(f"Unsupported workflow node kind: '{kind}'")

        nodes_by_name[raw_name] = node_obj
        nodes_by_name[node_name] = node_obj

    def _resolve_ref(ref: str) -> BaseNode:
        if ref == "START":
            return START
        if ref in nodes_by_name:
            return nodes_by_name[ref]
        san = sanitize_node_name(ref)
        if san in nodes_by_name:
            return nodes_by_name[san]
        raise DomainError(f"Workflow edge references unknown node '{ref}'")

    parsed_edges: list[Edge] = []
    non_start_targets: set[int] = set()
    for edge_spec in raw_edges:
        if not isinstance(edge_spec, dict):
            raise DomainError("Each workflow edge must be a dict with 'from' and 'to'")
        from_ref = str(edge_spec.get("from") or "").strip()
        to_raw = edge_spec.get("to")
        if not from_ref or not to_raw:
            raise DomainError("Each workflow edge requires 'from' and 'to'")
        from_node = _resolve_ref(from_ref)
        targets = to_raw if isinstance(to_raw, list) else [to_raw]
        route = edge_spec.get("route")
        for target_ref in targets:
            to_node = _resolve_ref(str(target_ref).strip())
            if from_node is not START and getattr(from_node, "name", None) != START.name:
                non_start_targets.add(id(to_node))
            parsed_edges.append(
                Edge(
                    from_node=from_node,
                    to_node=to_node,
                    route=route,
                )
            )

    # ADK GraphValidationError rejects LlmAgent(mode='chat') following any non-START node.
    chat_replacements: dict[int, BaseNode] = {}
    for edge in parsed_edges:
        to_node = edge.to_node
        if (
            id(to_node) in non_start_targets
            and isinstance(to_node, LlmAgent)
            and getattr(to_node, "mode", None) == "chat"
            and id(to_node) not in chat_replacements
        ):
            chat_replacements[id(to_node)] = to_node.clone(update={"mode": "single_turn"})
    if chat_replacements:
        parsed_edges = [
            edge.model_copy(
                update={
                    "from_node": chat_replacements.get(id(edge.from_node), edge.from_node),
                    "to_node": chat_replacements.get(id(edge.to_node), edge.to_node),
                }
            )
            for edge in parsed_edges
        ]

    wf_kwargs: dict[str, Any] = {
        "name": sanitize_node_name(workflow_name),
        "edges": parsed_edges,
    }
    wf_retry = _parse_retry_config(workflow_spec.get("retry_config"))
    if wf_retry is not None:
        wf_kwargs["retry_config"] = wf_retry
    if workflow_spec.get("max_concurrency") is not None:
        wf_kwargs["max_concurrency"] = int(workflow_spec["max_concurrency"])
    if workflow_spec.get("input_schema") is not None:
        wf_kwargs["input_schema"] = resolve_pydantic_model_schema(
            workflow_spec["input_schema"], f"{workflow_name}_Input"
        )
    if workflow_spec.get("state_schema") is not None:
        wf_kwargs["state_schema"] = resolve_pydantic_model_schema(
            workflow_spec["state_schema"], f"{workflow_name}_State"
        )
    if workflow_spec.get("output_schema") is not None:
        wf_kwargs["output_schema"] = resolve_pydantic_model_schema(
            workflow_spec["output_schema"], f"{workflow_name}_Output"
        )

    return Workflow(**wf_kwargs)


def build_loop_workflow(
    *,
    workflow_name: str,
    nodes: Sequence[BaseNode],
    max_iterations: int = 3,
    output_key: Optional[str] = None,
    stop_state_key: Optional[str] = None,
    stop_value: Any = None,
    stop_phrase: Optional[str] = None,
    retry_config: Optional[RetryConfig] = None,
) -> Workflow:
    """Build an ADK 2.0 `Workflow` bounded iterative loop using a conditional back-edge."""
    if not nodes:
        raise DomainError("loop_workflow requires at least one sub-agent or workflow node")

    safe_wf_name = sanitize_node_name(workflow_name)
    bound = max(1, int(max_iterations))
    existing_names = {getattr(n, "name", "") for n in nodes}
    gate_name = f"{safe_wf_name}_loop_gate"
    if gate_name in existing_names:
        gate_name = f"{safe_wf_name}_cycle_gate"
    done_name = f"{safe_wf_name}_loop_done"
    if done_name in existing_names:
        done_name = f"{safe_wf_name}_cycle_done"

    iter_key = f"temp:_adk_loop_iter_{safe_wf_name}"
    inv_key = f"temp:_adk_loop_inv_{safe_wf_name}"
    idx_key = f"temp:_adk_loop_evt_idx_{safe_wf_name}"

    def _loop_gate_step(node_input: Any, ctx: Context):
        current_inv = getattr(ctx, "invocation_id", "")
        session_events = list(getattr(getattr(ctx, "session", None), "events", None) or ())

        if ctx.state.get(inv_key) == current_inv:
            prev_count = int(ctx.state.get(iter_key, 0) or 0)
            start_idx = int(ctx.state.get(idx_key, 0) or 0)
        else:
            prev_count = 0
            start_idx = 0
        count = prev_count + 1

        escalated = any(
            getattr(ev, "invocation_id", None) == current_inv
            and bool(getattr(getattr(ev, "actions", None), "escalate", False))
            for ev in session_events[start_idx:]
        )

        state_matched = False
        if stop_state_key:
            found, state_val = _extract_state_path_value(ctx.state, stop_state_key)
            if found:
                if stop_value is not None:
                    state_matched = state_val == stop_value
                elif stop_phrase:
                    state_matched = str(stop_phrase).lower() in str(state_val or "").lower()
                else:
                    state_matched = bool(state_val)
        elif stop_phrase:
            state_matched = str(stop_phrase).lower() in _text_of_input(node_input).lower()

        should_stop = escalated or state_matched or count >= bound
        if should_stop:
            final_output = (
                ctx.state.get(output_key)
                if output_key and ctx.state.get(output_key) is not None
                else node_input
            )
            yield Event(
                output=final_output,
                state={iter_key: 0, inv_key: current_inv, idx_key: len(session_events)},
                route="DONE",
                branch=ctx.branch,
            )
            return

        orig_prompt = _text_of_input(getattr(ctx, "user_content", None))
        next_input = orig_prompt or _text_of_input(node_input) or "Continue iterative refinement."
        yield Event(
            output=next_input,
            state={iter_key: count, inv_key: current_inv, idx_key: len(session_events)},
            route="CONTINUE",
            branch=ctx.branch,
        )

    def _loop_done_step(node_input: Any, ctx: Context):
        del ctx
        yield Event(output=node_input)

    loop_gate = FunctionNode(func=_loop_gate_step, name=gate_name)
    loop_done = FunctionNode(func=_loop_done_step, name=done_name)

    wf_kwargs: dict[str, Any] = {
        "name": safe_wf_name,
        "edges": [
            (START, *nodes, loop_gate),
            (loop_gate, {"CONTINUE": nodes[0], "DONE": loop_done}),
        ],
    }
    if retry_config is not None:
        wf_kwargs["retry_config"] = retry_config
    return Workflow(**wf_kwargs)
