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
import copy
import json
import math
import re
from typing import Any, Callable, Literal, Optional, Sequence

from google.adk.agents import BaseAgent, Context, LlmAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.auth.auth_tool import AuthConfig
from google.adk.events.event import Event
from google.adk.events.event_actions import EventActions
from google.adk.events.request_input import RequestInput
from google.adk.tools.base_tool import BaseTool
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

_MAX_RETRY_ATTEMPTS = 10
_MAX_RETRY_INITIAL_DELAY = 60.0
_MAX_RETRY_MAX_DELAY = 300.0
_MAX_RETRY_BACKOFF_FACTOR = 5.0
_MAX_WORKFLOW_CONCURRENCY = 32
_MAX_PARALLEL_WORKERS = 32


def _validate_parallel_worker_opts(
    raw_name: str,
    node_spec: dict[str, Any],
) -> tuple[bool, Optional[int]]:
    parallel_worker = bool(node_spec.get("parallel_worker", False))
    raw_max_pw = node_spec.get("max_parallel_workers")
    if raw_max_pw is not None:
        if not parallel_worker:
            raise DomainError(
                f"Workflow node '{raw_name}' sets 'max_parallel_workers' "
                "without 'parallel_worker=True'"
            )
        if isinstance(raw_max_pw, bool):
            raise DomainError(
                f"Workflow node '{raw_name}' max_parallel_workers must be an integer between 1 and {_MAX_PARALLEL_WORKERS}"
            )
        try:
            max_pw = int(raw_max_pw)
        except (TypeError, ValueError) as exc:
            raise DomainError(
                f"Workflow node '{raw_name}' max_parallel_workers must be an integer"
            ) from exc
        if max_pw < 1 or max_pw > _MAX_PARALLEL_WORKERS:
            raise DomainError(
                f"Workflow node '{raw_name}' max_parallel_workers ({max_pw}) "
                f"must be between 1 and {_MAX_PARALLEL_WORKERS}"
            )
        return True, max_pw
    return parallel_worker, None


def _parse_workflow_node_auth_config(
    node_spec: dict[str, Any],
    *,
    allow_private_urls: bool = False,
) -> Optional[AuthConfig]:
    raw_auth_cfg = node_spec.get("auth_config")
    if raw_auth_cfg is None:
        if node_spec.get("auth_scheme") is None:
            return None
        raw_auth_cfg = {
            "auth_scheme": node_spec.get("auth_scheme"),
            "raw_auth_credential": node_spec.get("auth_credential"),
            "credential_key": node_spec.get("credential_key"),
        }
    if isinstance(raw_auth_cfg, AuthConfig):
        from saas_agent.agent_runtime.mcp_skills import (
            extract_auth_scheme_urls,
            validate_remote_url,
        )

        for auth_url in extract_auth_scheme_urls(raw_auth_cfg.auth_scheme):
            validate_remote_url(auth_url, allow_private=allow_private_urls)
        return raw_auth_cfg
    if not isinstance(raw_auth_cfg, dict):
        raise DomainError("Workflow node 'auth_config' must be an object or AuthConfig")

    from saas_agent.agent_runtime.mcp_skills import (
        _parse_auth_scheme_and_credential,
        extract_auth_scheme_urls,
        validate_remote_url,
    )

    for auth_url in extract_auth_scheme_urls(raw_auth_cfg.get("auth_scheme")):
        validate_remote_url(auth_url, allow_private=allow_private_urls)
    auth_scheme, auth_cred = _parse_auth_scheme_and_credential(
        {
            "auth_scheme": raw_auth_cfg.get("auth_scheme"),
            "auth_credential": raw_auth_cfg.get("raw_auth_credential")
            or raw_auth_cfg.get("auth_credential"),
        }
    )
    cfg_kwargs: dict[str, Any] = {}
    if auth_scheme is not None:
        cfg_kwargs["auth_scheme"] = auth_scheme
    if auth_cred is not None:
        cfg_kwargs["raw_auth_credential"] = auth_cred
    if raw_auth_cfg.get("credential_key") is not None:
        cfg_kwargs["credential_key"] = str(raw_auth_cfg["credential_key"])
    try:
        return AuthConfig(**cfg_kwargs)
    except ValidationError as exc:
        raise DomainError(f"Invalid workflow node auth_config: {exc}") from exc


def _parse_classifier_question(raw: Any) -> Any:
    from google.adk.labs.classifiers import Binary, Choice, Score

    if isinstance(raw, (Choice, Binary, Score)):
        return raw
    if not isinstance(raw, dict):
        raise DomainError("Classifier question must be a dict or Choice/Binary/Score object")
    q_data = dict(raw)
    q_type = str(q_data.get("type") or "").strip().lower()
    if not q_type:
        criteria = q_data.get("criteria")
        if isinstance(criteria, dict):
            q_type = "choice"
        elif isinstance(criteria, str):
            q_type = "binary"
        else:
            raise DomainError("Classifier question requires 'type' ('choice', 'binary', or 'score')")
        q_data["type"] = q_type
    try:
        if q_type == "choice":
            return Choice.model_validate(q_data)
        if q_type == "binary":
            return Binary.model_validate(q_data)
        if q_type == "score":
            return Score.model_validate(q_data)
    except ValidationError as exc:
        raise DomainError(f"Invalid classifier question ({q_type}): {exc}") from exc
    raise DomainError(f"Unsupported classifier question type: '{q_type}'")


def build_classifier_node(
    node_name: str,
    spec: dict[str, Any],
    *,
    model: Any,
    retry_config: Optional[RetryConfig] = None,
    timeout: Optional[float] = None,
    generate_content_config: Optional[Any] = None,
) -> BaseNode:
    """Build an ADK `ClassifierNode` backed by `LlmClassifier` using a unified `BaseLlm`."""
    from google.adk.labs.classifiers import ClassifierNode, LlmClassifier

    classifier_kwargs: dict[str, Any] = {"model": model}
    if generate_content_config is not None:
        classifier_kwargs["generate_content_config"] = generate_content_config
    try:
        classifier = LlmClassifier(**classifier_kwargs)
    except (ValidationError, ValueError) as exc:
        raise DomainError(f"Invalid LlmClassifier config for node '{node_name}': {exc}") from exc

    node_kwargs: dict[str, Any] = {
        "name": node_name,
        "description": str(spec.get("description") or ""),
        "classifier": classifier,
    }
    if spec.get("question") is not None:
        node_kwargs["question"] = _parse_classifier_question(spec["question"])
    if spec.get("questions") is not None:
        raw_qs = spec["questions"]
        if not isinstance(raw_qs, dict) or not raw_qs:
            raise DomainError(f"Classifier node '{node_name}' 'questions' must be a non-empty dict")
        node_kwargs["questions"] = {
            str(q_name): _parse_classifier_question(q_spec)
            for q_name, q_spec in raw_qs.items()
        }
    if spec.get("route_question") is not None:
        node_kwargs["route_question"] = str(spec["route_question"])
    if spec.get("routes") is not None:
        raw_routes = spec["routes"]
        if not isinstance(raw_routes, (list, tuple, set, frozenset)):
            raise DomainError(f"Classifier node '{node_name}' 'routes' must be a list/set")
        node_kwargs["routes"] = set(raw_routes)
    if spec.get("threshold") is not None:
        node_kwargs["threshold"] = float(spec["threshold"])
    if spec.get("answer_key") is not None:
        node_kwargs["answer_key"] = str(spec["answer_key"])
    if retry_config is not None:
        node_kwargs["retry_config"] = retry_config
    if timeout is not None:
        node_kwargs["timeout"] = timeout
    try:
        return ClassifierNode(**node_kwargs)
    except (ValidationError, ValueError) as exc:
        raise DomainError(f"Invalid ClassifierNode config for node '{node_name}': {exc}") from exc


def _resolve_json_schema_field_type(
    prop_spec: dict[str, Any],
    *,
    field_name: str,
    model_prefix: str,
) -> Any:
    if isinstance(prop_spec.get("enum"), list) and prop_spec["enum"]:
        return Literal[tuple(prop_spec["enum"])]
    schema_type = str(prop_spec.get("type") or "string").lower()
    if schema_type == "array":
        items = prop_spec.get("items")
        if isinstance(items, dict):
            item_type = _resolve_json_schema_field_type(
                items, field_name=f"{field_name}_item", model_prefix=model_prefix
            )
            return list[item_type]  # type: ignore[valid-type]
        return list[Any]
    if schema_type == "object" and isinstance(prop_spec.get("properties"), dict):
        return resolve_pydantic_model_schema(prop_spec, f"{model_prefix}_{field_name}")
    type_map: dict[str, Any] = {
        "string": str,
        "integer": int,
        "number": float,
        "boolean": bool,
        "array": list[Any],
        "object": dict[str, Any],
    }
    return type_map.get(schema_type, Any)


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

    root_type = raw_schema.get("type")
    props = raw_schema.get("properties")
    if root_type is not None and str(root_type).lower() != "object" and not isinstance(props, dict):
        raise DomainError(
            f"JSON Schema for '{model_name}' must be an object schema with 'properties', got type={root_type!r}"
        )
    props = props or {}
    cache_key = json.dumps(raw_schema, sort_keys=True, default=repr)
    cached = _DYNAMIC_SCHEMA_CACHE.get(cache_key)
    if cached is not None:
        return cached

    required_set = {str(r) for r in (raw_schema.get("required") or [])}
    fields: dict[str, Any] = {}
    for field_name, prop_spec in props.items():
        if not isinstance(prop_spec, dict):
            fields[str(field_name)] = (Any, ...)
            continue
        py_type = _resolve_json_schema_field_type(
            prop_spec,
            field_name=str(field_name),
            model_prefix=model_name,
        )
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
        max_attempts = int(raw["max_attempts"])
        if max_attempts > _MAX_RETRY_ATTEMPTS:
            raise DomainError(
                f"retry_config.max_attempts ({max_attempts}) exceeds maximum {_MAX_RETRY_ATTEMPTS}"
            )
        kwargs["max_attempts"] = max_attempts
    float_caps = {
        "initial_delay": _MAX_RETRY_INITIAL_DELAY,
        "max_delay": _MAX_RETRY_MAX_DELAY,
        "backoff_factor": _MAX_RETRY_BACKOFF_FACTOR,
    }
    for key in ("initial_delay", "max_delay", "backoff_factor", "jitter"):
        if raw.get(key) is not None:
            val = float(raw[key])
            cap = float_caps.get(key)
            if cap is not None and val > cap:
                raise DomainError(f"retry_config.{key} ({val}) exceeds maximum {cap}")
            kwargs[key] = val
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
    auth_config: Optional[AuthConfig] = None,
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
    if auth_config is not None:
        kwargs["auth_config"] = auth_config
        kwargs["rerun_on_resume"] = True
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
    auth_config: Optional[AuthConfig] = None,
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

    fn_kwargs: dict[str, Any] = {
        "func": _human_input_step,
        "name": node_name,
        "rerun_on_resume": bool(spec.get("rerun_on_resume", False)) or (auth_config is not None),
        "retry_config": retry_config,
        "timeout": timeout,
    }
    if auth_config is not None:
        fn_kwargs["auth_config"] = auth_config
    return FunctionNode(**fn_kwargs)


def _build_router_node(
    node_name: str,
    spec: dict[str, Any],
    *,
    retry_config: Optional[RetryConfig],
    timeout: Optional[float],
    auth_config: Optional[AuthConfig] = None,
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

    fn_kwargs: dict[str, Any] = {
        "func": _router_step,
        "name": node_name,
        "retry_config": retry_config,
        "timeout": timeout,
    }
    if auth_config is not None:
        fn_kwargs["auth_config"] = auth_config
        fn_kwargs["rerun_on_resume"] = True
    return FunctionNode(**fn_kwargs)


def _build_transform_node(
    node_name: str,
    spec: dict[str, Any],
    *,
    retry_config: Optional[RetryConfig],
    timeout: Optional[float],
    auth_config: Optional[AuthConfig] = None,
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

    fn_kwargs: dict[str, Any] = {
        "func": _transform_step,
        "name": node_name,
        "retry_config": retry_config,
        "timeout": timeout,
    }
    if auth_config is not None:
        fn_kwargs["auth_config"] = auth_config
        fn_kwargs["rerun_on_resume"] = True
    return FunctionNode(**fn_kwargs)


def build_declarative_graph_workflow(
    *,
    workflow_name: str,
    workflow_spec: dict[str, Any],
    llm_node_builder: Callable[[dict[str, Any]], BaseAgent],
    a2a_node_builder: Callable[[dict[str, Any]], BaseAgent],
    tool_resolver: Optional[Callable[[dict[str, Any]], Any]] = None,
    classifier_node_builder: Optional[Callable[[dict[str, Any]], BaseNode]] = None,
    allow_private_urls: bool = False,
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
        auth_cfg = _parse_workflow_node_auth_config(
            node_spec, allow_private_urls=allow_private_urls
        )
        parallel_worker, max_pw = _validate_parallel_worker_opts(raw_name, node_spec)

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
                auth_config=auth_cfg,
            )
        elif kind == "router":
            node_obj = _build_router_node(
                node_name,
                node_spec,
                retry_config=retry_cfg,
                timeout=timeout,
                auth_config=auth_cfg,
            )
        elif kind == "transform":
            node_obj = _build_transform_node(
                node_name,
                node_spec,
                retry_config=retry_cfg,
                timeout=timeout,
                auth_config=auth_cfg,
            )
        elif kind == "escalation_checker":
            node_obj = _build_escalation_checker_node(
                node_name,
                node_spec,
                retry_config=retry_cfg,
                timeout=timeout,
                auth_config=auth_cfg,
            )
        elif kind == "classifier":
            if classifier_node_builder is None:
                raise DomainError(
                    "Workflow classifier nodes require a classifier_node_builder"
                )
            spec_copy = dict(node_spec)
            spec_copy["name"] = node_name
            node_obj = classifier_node_builder(spec_copy)
        elif kind == "tool":
            if tool_resolver is None:
                raise DomainError("Workflow tool nodes require a tool_resolver")
            tool_like = tool_resolver(node_spec)
            node_kwargs: dict[str, Any] = {"name": node_name}
            if retry_cfg is not None:
                node_kwargs["retry_config"] = retry_cfg
            if timeout is not None:
                node_kwargs["timeout"] = timeout
            if node_spec.get("parallel_worker") is not None:
                node_kwargs["parallel_worker"] = parallel_worker
            if max_pw is not None:
                node_kwargs["max_parallel_workers"] = max_pw
            param_binding = node_spec.get("parameter_binding")
            req_confirm = node_spec.get("require_confirmation")
            if param_binding == "state":
                node_kwargs["parameter_binding"] = "state"
                if auth_cfg is not None:
                    node_kwargs["auth_config"] = auth_cfg
                    node_kwargs["rerun_on_resume"] = True
                if req_confirm is not None:
                    node_kwargs["require_confirmation"] = bool(req_confirm)
                    if req_confirm:
                        node_kwargs["rerun_on_resume"] = True
                if isinstance(tool_like, FunctionTool) and callable(getattr(tool_like, "func", None)):
                    tool_like = tool_like.func
                elif not callable(tool_like):
                    raise DomainError(
                        f"Workflow tool node '{raw_name}' with 'parameter_binding=\"state\"' "
                        "requires a Python callable or FunctionTool"
                    )
            elif isinstance(tool_like, BaseTool):
                if auth_cfg is not None:
                    raise DomainError(
                        "Workflow node auth_config requires a FunctionNode "
                        "(set parameter_binding='state' for FunctionTool nodes)"
                    )
                # Keep BaseTool wrapped as ADK _ToolNode to preserve plugin tool callbacks & node_input binding.
                if req_confirm is not None:
                    cloned_tool = copy.copy(tool_like)
                    if isinstance(cloned_tool, FunctionTool):
                        cloned_tool._require_confirmation = bool(req_confirm)
                    elif bool(req_confirm):
                        async def _always_confirm(_args: dict[str, Any], _ctx: Any = None) -> bool:
                            return True

                        cloned_tool.check_require_confirmation = _always_confirm
                    tool_like = cloned_tool
            else:
                if auth_cfg is not None:
                    node_kwargs["auth_config"] = auth_cfg
                    node_kwargs["rerun_on_resume"] = True
                if param_binding == "node_input":
                    node_kwargs["parameter_binding"] = "node_input"
                if req_confirm is not None:
                    node_kwargs["require_confirmation"] = bool(req_confirm)
                    if req_confirm:
                        node_kwargs["rerun_on_resume"] = True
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
                classifier_node_builder=classifier_node_builder,
                allow_private_urls=allow_private_urls,
            )
            wf_updates: dict[str, Any] = {}
            if retry_cfg is not None:
                wf_updates["retry_config"] = retry_cfg
            if timeout is not None:
                wf_updates["timeout"] = timeout
            if wf_updates:
                node_obj = node_obj.model_copy(update=wf_updates)
        elif kind == "a2a":
            node_obj = a2a_node_builder(node_spec)
            a2a_updates: dict[str, Any] = {}
            if retry_cfg is not None:
                a2a_updates["retry_config"] = retry_cfg
            if timeout is not None:
                a2a_updates["timeout"] = timeout
            if a2a_updates:
                node_obj = (
                    node_obj.clone(update=a2a_updates)
                    if hasattr(node_obj, "clone")
                    else node_obj.model_copy(update=a2a_updates)
                )
        elif kind == "llm_agent":
            spec_copy = dict(node_spec)
            spec_copy["name"] = node_name
            node_obj = llm_node_builder(spec_copy)
            llm_updates: dict[str, Any] = {}
            if retry_cfg is not None:
                llm_updates["retry_config"] = retry_cfg
            if timeout is not None:
                llm_updates["timeout"] = timeout
            if llm_updates:
                node_obj = (
                    node_obj.clone(update=llm_updates)
                    if hasattr(node_obj, "clone")
                    else node_obj.model_copy(update=llm_updates)
                )
        else:
            raise DomainError(f"Unsupported workflow node kind: '{kind}'")

        if parallel_worker and kind not in ("llm_agent", "tool"):
            pw_kwargs: dict[str, Any] = {"name": node_name, "parallel_worker": True}
            if max_pw is not None:
                pw_kwargs["max_parallel_workers"] = max_pw
            node_obj = wrap_workflow_node(node_obj, **pw_kwargs)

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
    if workflow_spec.get("description") is not None:
        wf_kwargs["description"] = str(workflow_spec["description"])
    if workflow_spec.get("timeout") is not None:
        wf_timeout = _coerce_number(workflow_spec["timeout"])
        if wf_timeout is None or wf_timeout <= 0:
            raise DomainError("workflow.timeout must be a positive finite number")
        wf_kwargs["timeout"] = wf_timeout
    wf_retry = _parse_retry_config(workflow_spec.get("retry_config"))
    if wf_retry is not None:
        wf_kwargs["retry_config"] = wf_retry
    if workflow_spec.get("max_concurrency") is not None:
        max_conc = int(workflow_spec["max_concurrency"])
        if max_conc < 1 or max_conc > _MAX_WORKFLOW_CONCURRENCY:
            raise DomainError(
                f"workflow.max_concurrency ({max_conc}) must be between 1 and {_MAX_WORKFLOW_CONCURRENCY}"
            )
        wf_kwargs["max_concurrency"] = max_conc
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
