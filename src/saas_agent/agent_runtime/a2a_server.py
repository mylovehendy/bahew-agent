"""ADK A2A Server & AgentCard Builder (`google.adk.a2a`).

Provides:
- `build_agent_card(...)`: Builds an A2A-compliant AgentCard via ADK's `AgentCardBuilder`
  (when `a2a-sdk` is installed) or a specification-compliant fallback dict.
- `handle_a2a_jsonrpc(...)`: Executes A2A JSON-RPC 2.0 methods (`message/send`,
  `message/stream`, `tasks/get`, `tasks/cancel`) against the app's ADK `App`,
  persisting real `RunModel` task state, token metering, plugin cleanup, and memory ingestion.
- `build_adk_a2a_starlette_app(...)`: Wraps ADK's official `to_a2a(...)` + `A2aAgentExecutor`
  when `a2a-sdk` is installed.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncGenerator, Mapping
from contextlib import ExitStack, aclosing
import json
from typing import Any, Optional
import uuid

from anyio import CancelScope
from google.adk import Runner
from google.adk.agents import BaseAgent
from google.adk.events._abort_events import is_abort_event
from google.adk.workflow import Workflow
from google.genai import types
from pydantic_core import to_jsonable_python

from saas_agent.agent_runtime.a2ui_service import (
    A2UI_MIME_TYPE,
    a2ui_messages_to_a2a_parts,
    build_a2ui_schema_manager_from_cfg,
    collect_agent_a2ui_catalog_ids,
    extract_a2ui_operations_from_payload,
    get_a2ui_a2a_extension_dict,
    get_builtin_catalog,
    parse_a2ui_response_parts,
    strip_a2ui_tags,
    validate_a2ui_operations,
)
from saas_agent.agent_runtime.delegation import bind_delegation_runtime
from saas_agent.agent_runtime.plugins import (
    TokenUsageTotals,
    UsageMeteringPlugin,
    bind_compaction_observer,
    bind_otel_app_context,
)
from saas_agent.agent_runtime.runner.event_helpers import is_internal_state_key
from saas_agent.agent_runtime.runner.tree_utils import close_node_external_resources
from saas_agent.agent_runtime.runner_adapter import ADKRunnerAdapter
from saas_agent.agent_runtime.session_adapter import (
    AppBoundA2aSessionService,
    AppScopedSessionAdapter,
    format_adk_app_name,
    format_adk_user_id,
)
from saas_agent.api_gateway.routers.usage import RUNS_COUNTER
from saas_agent.domain.exceptions import DomainError, PermissionDeniedError
from saas_agent.domain.models import AdkSessionBindingModel, AgentModel, RunStatus
from saas_agent.domain.repositories import ConversationRepository, RunRepository
from saas_agent.infra.database import DatabaseManager
from saas_agent.sandbox.manager import SandboxRuntimeBinding, bind_sandbox_runtime
from saas_agent.worker.executor import (
    RunExecutionCoordinator,
    _build_usage_breakdown,
    _deduct_wallet_usage_credits,
    _is_resolved_tree_fully_byok,
    compute_cost_usd_micros,
    increment_prometheus_token_counters,
    record_usage_records_and_wallet,
)

_A2A_HITL_TOOLS: frozenset[str] = frozenset(
    {
        "adk_request_confirmation",
        "confirm_changes",
        "adk_request_input",
        "get_user_choice",
        "adk_request_credential",
    }
)

_FILE_URI_PLACEHOLDER_PREFIX = "[A2A file reference not loaded:"
_VALID_FILE_URI_MODES = frozenset({"deny_all", "allow_prefixes", "allow_all"})
_VALID_DISALLOWED_ACTIONS = frozenset({"placeholder", "drop", "reject"})


def _sanitize_for_placeholder(value: Optional[str]) -> str:
    if not value:
        return ""
    chars: list[str] = []
    for ch in value:
        code = ord(ch)
        if code < 0x20 or 0x7F <= code <= 0x9F or ch in ("\u2028", "\u2029"):
            chars.append(" ")
        elif ch not in ('"', "\\"):
            chars.append(ch)
    return "".join(chars).strip()[:128]


def resolve_a2a_file_uri_policy(raw_policy: Any) -> dict[str, Any]:
    """Normalize an A2A `file_uri_policy` spec; defaults to `deny_all` + `placeholder`."""
    if raw_policy is None:
        return {"mode": "deny_all", "allowed_prefixes": (), "on_disallowed": "placeholder"}

    try:
        from google.adk.a2a.converters import FileUriPolicy

        if isinstance(raw_policy, FileUriPolicy):
            return {"_adk_policy": raw_policy}
    except ImportError:
        pass

    if not isinstance(raw_policy, Mapping):
        raise DomainError(
            "a2a file_uri_policy must be a mapping or ADK FileUriPolicy instance"
        )

    on_disallowed = str(raw_policy.get("on_disallowed") or "placeholder").strip().lower()
    if on_disallowed not in _VALID_DISALLOWED_ACTIONS:
        raise DomainError(
            f"Unsupported file_uri_policy on_disallowed={on_disallowed!r}; "
            "expected 'placeholder', 'drop', or 'reject'"
        )

    raw_mode = raw_policy.get("mode")
    if raw_mode is None:
        if "allowed_prefixes" in raw_policy and raw_policy["allowed_prefixes"] is not None:
            mode = "allow_prefixes"
        elif raw_policy.get("allow_all") is True:
            mode = "allow_all"
        else:
            mode = "deny_all"
    else:
        mode = str(raw_mode).strip().lower()

    if mode not in _VALID_FILE_URI_MODES:
        raise DomainError(
            f"Unsupported file_uri_policy mode={mode!r}; "
            "expected 'deny_all', 'allow_prefixes', or 'allow_all'"
        )

    prefixes: tuple[str, ...] = ()
    if mode == "allow_prefixes":
        raw_prefixes = raw_policy.get("allowed_prefixes")
        if not isinstance(raw_prefixes, (list, tuple)) or not raw_prefixes:
            raise DomainError(
                "file_uri_policy with mode='allow_prefixes' requires a non-empty 'allowed_prefixes' list"
            )
        cleaned: list[str] = []
        for p in raw_prefixes:
            if not isinstance(p, str) or not p.strip():
                raise DomainError(
                    "file_uri_policy 'allowed_prefixes' entries must be non-empty strings"
                )
            cleaned.append(p)
        prefixes = tuple(cleaned)

    return {
        "mode": mode,
        "allowed_prefixes": prefixes,
        "on_disallowed": on_disallowed,
    }


def build_adk_file_uri_policy(raw_policy: Any) -> Any:
    """Convert a policy spec into ADK's native `FileUriPolicy` when available."""
    if raw_policy is None:
        return None
    normalized = resolve_a2a_file_uri_policy(raw_policy)
    if "_adk_policy" in normalized:
        return normalized["_adk_policy"]

    try:
        from google.adk.a2a.converters import DisallowedAction, FileUriPolicy
    except ImportError as exc:
        raise DomainError(
            "ADK native FileUriPolicy requires a newer google-adk version."
        ) from exc

    action = DisallowedAction(normalized["on_disallowed"])
    mode = normalized["mode"]
    try:
        if mode == "allow_all":
            return FileUriPolicy.allow_all(on_disallowed=action)
        if mode == "allow_prefixes":
            return FileUriPolicy.allow_prefixes(
                *normalized["allowed_prefixes"], on_disallowed=action
            )
        return FileUriPolicy(on_disallowed=action)
    except ValueError as exc:
        raise DomainError(f"Invalid A2A file_uri_policy: {exc}") from exc


def _serialize_a2a_message(obj: Any) -> dict[str, Any]:
    """Serialize an A2A SDK model (Pydantic in 0.3.x or Protobuf in 1.x) to a camelCase JSON dict."""
    if hasattr(obj, "model_dump_json"):
        return json.loads(obj.model_dump_json(by_alias=True, exclude_none=True))
    from google.protobuf.json_format import MessageToDict

    return MessageToDict(obj, preserving_proto_field_name=False)


async def build_agent_card(
    *,
    agent: AgentModel,
    runner_adapter: ADKRunnerAdapter,
    rpc_url: str,
    api_key: Optional[str] = None,
    api_base: Optional[str] = None,
    provider_credentials: Optional[
        dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]]
    ] = None,
) -> dict[str, Any]:
    """Build an A2A-compliant Agent Card using ADK's `AgentCardBuilder` or A2A fallback."""
    root_node = runner_adapter.build_adk_agent_tree(
        agent,
        api_key=api_key,
        api_base=api_base,
        provider_credentials=provider_credentials,
        include_agui_toolset=False,
    )
    agent_cfg = agent.config or {}
    a2ui_cfg = agent_cfg.get("a2ui") if isinstance(agent_cfg.get("a2ui"), dict) else None
    a2ui_catalog_ids = collect_agent_a2ui_catalog_ids(agent_cfg)

    def _attach_a2ui_to_card(card_dict: dict[str, Any]) -> dict[str, Any]:
        if not a2ui_catalog_ids:
            return card_dict
        out_modes = list(card_dict.get("defaultOutputModes") or ["text/plain"])
        if A2UI_MIME_TYPE not in out_modes:
            out_modes.append(A2UI_MIME_TYPE)
        card_dict["defaultOutputModes"] = out_modes
        caps = card_dict.setdefault("capabilities", {})
        if not isinstance(caps, dict):
            caps = {}
            card_dict["capabilities"] = caps
        exts = list(caps.get("extensions") or [])
        pv = str((a2ui_cfg or {}).get("protocol_version") or "v0.9")
        accepts_inline = bool((a2ui_cfg or {}).get("accepts_inline_catalogs", False))
        ext_dict = get_a2ui_a2a_extension_dict(
            a2ui_catalog_ids,
            protocol_version=pv,
            accepts_inline_catalogs=accepts_inline,
        )
        exts = [
            e
            for e in exts
            if not (
                isinstance(e, dict)
                and str(e.get("uri") or "").startswith("https://a2ui.org/a2a-extension/a2ui/")
            )
        ]
        exts.append(ext_dict)
        caps["extensions"] = exts
        return card_dict

    if isinstance(root_node, (BaseAgent, Workflow)):
        try:
            from google.adk.a2a.utils.agent_card_builder import AgentCardBuilder

            builder = AgentCardBuilder(
                agent=root_node,
                rpc_url=rpc_url,
                agent_version=f"{agent.version}.0.0",
            )
            card = await builder.build()
            card_dict = _serialize_a2a_message(card)
            card_dict.setdefault("url", rpc_url)
            return _attach_a2ui_to_card(card_dict)
        except ImportError:
            pass

    skills_list: list[dict[str, Any]] = [
        {
            "id": agent.slug,
            "name": agent.name,
            "description": agent.description or agent.system_instruction,
            "tags": ["adk", agent.template_type],
        }
    ]
    for tool_name in agent.enabled_tools or []:
        skills_list.append(
            {
                "id": f"{agent.slug}_{tool_name}",
                "name": tool_name,
                "description": f"Built-in tool {tool_name}",
                "tags": ["tool"],
            }
        )
    for sk in agent.skills or []:
        if isinstance(sk, dict) and sk.get("name"):
            skills_list.append(
                {
                    "id": str(sk["name"]),
                    "name": str(sk["name"]),
                    "description": str(sk.get("description") or sk["name"]),
                    "tags": ["skill"],
                }
            )
    return _attach_a2ui_to_card(
        {
            "name": root_node.name,
            "description": agent.description or agent.system_instruction,
            "url": rpc_url,
            "version": f"{agent.version}.0.0",
            "capabilities": {
                "streaming": True,
                "pushNotifications": False,
                "stateTransitionHistory": True,
            },
            "defaultInputModes": ["text/plain"],
            "defaultOutputModes": ["text/plain"],
            "skills": skills_list,
        }
    )


def build_adk_a2a_starlette_app(
    *,
    agent: AgentModel,
    runner_adapter: ADKRunnerAdapter,
    app_id: Optional[uuid.UUID] = None,
    user_id: Optional[uuid.UUID] = None,
    api_key: Optional[str] = None,
    api_base: Optional[str] = None,
    provider_credentials: Optional[
        dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]]
    ] = None,
    extra_tools: Optional[list[Any]] = None,
    runner: Optional[Runner] = None,
    task_store: Optional[Any] = None,
    lifespan: Optional[Any] = None,
    security_schemes: Optional[dict[str, Any]] = None,
    default_skill_security: Optional[list[dict[str, list[str]]]] = None,
    file_uri_policy: Any = None,
    agent_executor_factory: Optional[Any] = None,
    host: str = "localhost",
    port: int = 8080,
    protocol: str = "http",
    rpc_path: str = "",
) -> Any:
    """Wrap ADK's official `to_a2a` with a persistent, app-isolated `Runner` instead of `InMemoryRunner`."""
    from google.adk.a2a.utils.agent_to_a2a import to_a2a

    effective_app_id = app_id or agent.app_id
    app_name = format_adk_app_name(effective_app_id, agent.id)
    adk_app = runner_adapter.build_resumable_adk_app(
        app_name=app_name,
        agent_model=agent,
        api_key=api_key,
        api_base=api_base,
        provider_credentials=provider_credentials,
        extra_tools=extra_tools,
        include_agui_toolset=False,
    )
    if runner is None:
        expected_uid = (
            format_adk_user_id(effective_app_id, user_id)
            if user_id is not None
            else None
        )
        session_service = AppBoundA2aSessionService(
            runner_adapter._session_adapter.adk_db_service,
            app_id=effective_app_id,
            expected_app_name=adk_app.name,
            expected_user_id=expected_uid,
        )
        runner = runner_adapter.create_runner(
            app=adk_app,
            session_service=session_service,
        )
    to_a2a_kwargs: dict[str, Any] = {
        "host": host,
        "port": port,
        "protocol": protocol,
        "rpc_path": rpc_path,
        "runner": runner,
    }
    if task_store is not None:
        to_a2a_kwargs["task_store"] = task_store
    if lifespan is not None:
        to_a2a_kwargs["lifespan"] = lifespan
    if security_schemes is not None:
        to_a2a_kwargs["security_schemes"] = security_schemes
    if default_skill_security is not None:
        to_a2a_kwargs["default_skill_security"] = default_skill_security

    effective_policy = file_uri_policy
    if effective_policy is None and isinstance(agent.config, dict):
        effective_policy = agent.config.get("a2a_file_uri_policy") or agent.config.get(
            "file_uri_policy"
        )
    if agent_executor_factory is not None:
        to_a2a_kwargs["agent_executor_factory"] = agent_executor_factory
    elif effective_policy is not None:
        adk_policy = build_adk_file_uri_policy(effective_policy)
        from google.adk.a2a.executor.a2a_agent_executor import A2aAgentExecutor
        from google.adk.a2a.executor.config import A2aAgentExecutorConfig

        if "file_uri_policy" not in A2aAgentExecutorConfig.model_fields:
            raise DomainError(
                "A2aAgentExecutorConfig.file_uri_policy requires a newer google-adk version."
            )
        executor_cfg = A2aAgentExecutorConfig(file_uri_policy=adk_policy)
        to_a2a_kwargs["agent_executor_factory"] = (
            lambda r, _cfg=executor_cfg: A2aAgentExecutor(runner=r, config=_cfg)
        )
    return to_a2a(adk_app.root_agent, **to_a2a_kwargs)


def _extract_a2a_message_parts(
    params: dict[str, Any],
    *,
    file_uri_policy: Any = None,
) -> list[types.Part]:
    """Extract multimodal ADK `types.Part` items from A2A `message.parts` (text, file, data)."""
    policy = resolve_a2a_file_uri_policy(file_uri_policy)
    msg = params.get("message") if isinstance(params.get("message"), dict) else {}
    parts = msg.get("parts") or []
    adk_parts: list[types.Part] = []
    for p in parts:
        if not isinstance(p, dict):
            continue
        kind = str(p.get("kind") or p.get("type") or "").strip().lower()
        if p.get("text") is not None and kind in ("", "text"):
            txt = str(p["text"])
            if txt:
                adk_parts.append(types.Part.from_text(text=txt))
            continue
        file_obj = p.get("file") if isinstance(p.get("file"), dict) else None
        if kind == "file" or file_obj is not None:
            f = file_obj or {}
            mime = str(f.get("mimeType") or f.get("mime_type") or "application/octet-stream")
            file_name = str(f.get("name") or "") or None
            raw_b64 = f.get("bytes")
            uri = f.get("uri")
            if isinstance(raw_b64, str) and raw_b64:
                try:
                    adk_parts.append(
                        types.Part.from_bytes(
                            data=base64.b64decode(raw_b64),
                            mime_type=mime,
                        )
                    )
                except Exception:
                    pass
            elif isinstance(uri, str) and uri:
                from google.adk.a2a.converters import FileUriContext

                adk_policy = policy.get("_adk_policy")
                if adk_policy is None:
                    adk_policy = build_adk_file_uri_policy(policy)
                allowed = bool(
                    adk_policy.is_allowed(
                        FileUriContext(uri=uri, mime_type=mime, name=file_name)
                    )
                )
                on_disallowed = adk_policy.on_disallowed.value

                if allowed:
                    adk_parts.append(types.Part.from_uri(file_uri=uri, mime_type=mime))
                elif on_disallowed == "placeholder":
                    adk_parts.append(
                        types.Part.from_text(
                            text=(
                                f"{_FILE_URI_PLACEHOLDER_PREFIX}"
                                f' name="{_sanitize_for_placeholder(file_name)}",'
                                f' mime="{_sanitize_for_placeholder(mime)}"]'
                            )
                        )
                    )
                elif on_disallowed == "reject":
                    raise PermissionDeniedError(
                        f"A2A file URI disallowed by policy: {uri}"
                    )
                # 'drop': omit part
            continue
        if kind == "data" or "data" in p:
            data_val = p.get("data")
            if data_val is not None:
                try:
                    serialized = json.dumps(data_val, ensure_ascii=False)
                except TypeError:
                    serialized = str(data_val)
                adk_parts.append(types.Part.from_text(text=serialized))
    if not adk_parts:
        adk_parts.append(types.Part.from_text(text=str(params.get("text") or "Hello")))
    return adk_parts


def _extract_a2a_message_text(params: dict[str, Any]) -> str:
    texts = [
        str(p.text)
        for p in _extract_a2a_message_parts(params)
        if getattr(p, "text", None)
    ]
    return "\n".join(texts).strip() or str(params.get("text") or "Hello")


def _extract_adk_event_text(adk_event: Any) -> str:
    content = getattr(adk_event, "content", None)
    if not content or not getattr(content, "parts", None):
        return ""
    texts: list[str] = []
    for p in content.parts:
        if getattr(p, "thought", False):
            continue
        if getattr(p, "text", None):
            texts.append(str(p.text))
    return "".join(texts)


def _format_workflow_output_text(output_val: Any) -> str:
    """Serialize an ADK 2.0 `Event.output` payload into A2A text when no `content` was emitted."""
    if output_val is None:
        return ""
    if isinstance(output_val, str):
        return output_val
    serializable = to_jsonable_python(output_val)
    if isinstance(serializable, str):
        return serializable
    return json.dumps(serializable, ensure_ascii=False)


def _extract_adk_event_media_parts(adk_event: Any) -> list[dict[str, Any]]:
    content = getattr(adk_event, "content", None)
    if not content or not getattr(content, "parts", None):
        return []
    media_parts: list[dict[str, Any]] = []
    for p in content.parts:
        inline = getattr(p, "inline_data", None)
        if inline is not None and getattr(inline, "data", None) is not None:
            raw_bytes = inline.data
            b64 = (
                base64.b64encode(raw_bytes).decode("ascii")
                if isinstance(raw_bytes, (bytes, bytearray))
                else str(raw_bytes)
            )
            media_parts.append(
                {
                    "kind": "file",
                    "file": {
                        "mimeType": str(getattr(inline, "mime_type", None) or "application/octet-stream"),
                        "bytes": b64,
                    },
                }
            )
        file_data = getattr(p, "file_data", None)
        if file_data is not None and getattr(file_data, "file_uri", None):
            media_parts.append(
                {
                    "kind": "file",
                    "file": {
                        "mimeType": getattr(file_data, "mime_type", None),
                        "uri": file_data.file_uri,
                    },
                }
            )
    return media_parts


def _extract_adk_event_a2ui_parts(
    adk_event: Any,
    *,
    agent: AgentModel,
    settings: Any,
) -> list[dict[str, Any]]:
    """Extract validated A2UI `DataPart`s (`application/json+a2ui`) from ADK tool responses or text."""
    content = getattr(adk_event, "content", None)
    if not content or not getattr(content, "parts", None):
        return []

    a2ui_cfg = (agent.config or {}).get("a2ui") if isinstance(agent.config, dict) else None
    schema_mgr = build_a2ui_schema_manager_from_cfg(a2ui_cfg, settings=settings)
    if schema_mgr is not None:
        catalogs = schema_mgr.resolve_active_catalogs()
        inf_fmt = schema_mgr.inference_format
        surface_id = schema_mgr.default_surface_id
    else:
        pv = str(getattr(settings, "a2ui_default_protocol_version", "v0.9") or "v0.9")
        catalogs = [get_builtin_catalog("universal", pv)]
        inf_fmt = "direct_json"
        surface_id = "main"

    a2ui_messages: list[dict[str, Any]] = []
    for p in content.parts:
        fr = getattr(p, "function_response", None)
        if fr is not None and getattr(fr, "response", None) is not None:
            ops = extract_a2ui_operations_from_payload(fr.response)
            if ops:
                res = validate_a2ui_operations(ops, catalogs=catalogs)
                if res["valid"]:
                    a2ui_messages.extend(ops)
        txt = getattr(p, "text", None)
        if txt and not getattr(p, "thought", False) and schema_mgr is not None:
            _texts, parsed_msgs, _errs = parse_a2ui_response_parts(
                str(txt),
                catalogs=catalogs,
                inference_format=inf_fmt,
                surface_id=surface_id,
            )
            if parsed_msgs:
                a2ui_messages.extend(parsed_msgs)
    return a2ui_messages_to_a2a_parts(a2ui_messages) if a2ui_messages else []


def _update_lro_tracking(
    adk_event: Any,
    unanswered_lro: dict[str, dict[str, Any]],
) -> None:
    """Track unanswered ADK long-running/HITL calls for `input-required` A2A state."""
    lro_ids = set(getattr(adk_event, "long_running_tool_ids", None) or ())
    content = getattr(adk_event, "content", None)
    for part in getattr(content, "parts", None) or ():
        fc = getattr(part, "function_call", None)
        if fc is not None and getattr(fc, "id", None) and getattr(fc, "name", None):
            fc_id = str(fc.id)
            fc_name = str(fc.name)
            if fc_id in lro_ids or fc_name in _A2A_HITL_TOOLS:
                unanswered_lro[fc_id] = {
                    "id": fc_id,
                    "toolCallId": fc_id,
                    "toolName": fc_name,
                    "args": dict(fc.args) if isinstance(getattr(fc, "args", None), dict) else {},
                }
        fr = getattr(part, "function_response", None)
        if fr is not None and getattr(fr, "id", None):
            unanswered_lro.pop(str(fr.id), None)


def _resolve_task_uuid(raw_id: Any) -> uuid.UUID:
    if raw_id:
        try:
            return uuid.UUID(str(raw_id))
        except ValueError:
            pass
    return uuid.uuid4()


def _sanitize_adk_event_for_a2a(adk_event: Any, agent: AgentModel) -> Any:
    """Strip internal state deltas and hidden thought parts unless reasoning exposure is enabled."""
    cfg = agent.config if isinstance(agent.config, Mapping) else {}
    caps = cfg.get("capabilities") if isinstance(cfg.get("capabilities"), Mapping) else {}
    reasoning_cfg = caps.get("reasoning") if isinstance(caps.get("reasoning"), Mapping) else {}
    reasoning_supported = bool(reasoning_cfg.get("supported", False))

    updates: dict[str, Any] = {}
    content = getattr(adk_event, "content", None)
    parts = getattr(content, "parts", None)
    if not reasoning_supported and parts and any(getattr(p, "thought", False) for p in parts):
        filtered_parts = [p for p in parts if not getattr(p, "thought", False)]
        if hasattr(content, "model_copy"):
            updates["content"] = content.model_copy(update={"parts": filtered_parts})
        else:
            updates["content"] = types.Content(
                role=getattr(content, "role", "model"),
                parts=filtered_parts,
            )

    actions = getattr(adk_event, "actions", None)
    state_delta = getattr(actions, "state_delta", None)
    if isinstance(state_delta, Mapping) and any(is_internal_state_key(str(k)) for k in state_delta):
        public_delta = {
            k: v for k, v in state_delta.items() if not is_internal_state_key(str(k))
        }
        if hasattr(actions, "model_copy"):
            updates["actions"] = actions.model_copy(update={"state_delta": public_delta})

    if not updates:
        return adk_event
    if hasattr(adk_event, "model_copy"):
        return adk_event.model_copy(update=updates)
    return adk_event


def _unregister_a2a_cancel_handles(
    coordinator: Optional[RunExecutionCoordinator],
    run_uuid: uuid.UUID,
) -> None:
    if coordinator is None:
        return
    coordinator._cancel_scopes.pop(run_uuid, None)
    coordinator._abort_signals.pop(run_uuid, None)
    grace_task = coordinator._cancel_grace_tasks.pop(run_uuid, None)
    if grace_task is not None and not grace_task.done():
        grace_task.cancel()


async def _prepare_a2a_task_execution(
    *,
    params: dict[str, Any],
    agent: AgentModel,
    app_id: uuid.UUID,
    user_id: uuid.UUID,
    db_manager: DatabaseManager,
    session_adapter: AppScopedSessionAdapter,
    runner_adapter: ADKRunnerAdapter,
    coordinator: Optional[RunExecutionCoordinator],
) -> tuple[
    uuid.UUID,
    uuid.UUID,
    AdkSessionBindingModel,
    Any,
    Runner,
    Any,
    TokenUsageTotals,
    bool,
]:
    msg = params.get("message") if isinstance(params.get("message"), dict) else {}
    context_id = msg.get("contextId") or params.get("contextId")
    run_uuid = _resolve_task_uuid(params.get("id"))
    conv_uuid: Optional[uuid.UUID] = None
    if context_id:
        try:
            conv_uuid = uuid.UUID(str(context_id))
        except ValueError:
            conv_uuid = None

    byok_api_key: Optional[str] = None
    byok_api_base: Optional[str] = None
    used_byok = False
    async with db_manager.session(app_id=app_id) as db_session:
        if coordinator is not None:
            await coordinator.verify_run_quotas(db_session, app_id=app_id, user_id=user_id)
        conv_repo = ConversationRepository(db_session)
        if conv_uuid is not None:
            try:
                conv = await conv_repo.get_conversation(
                    app_id=app_id,
                    conversation_id=conv_uuid,
                    user_id=user_id,
                )
            except Exception:
                conv = await conv_repo.create_conversation(
                    app_id=app_id,
                    user_id=user_id,
                    agent_id=agent.id,
                    title=f"A2A Context {context_id}",
                )
        else:
            conv = await conv_repo.create_conversation(
                app_id=app_id,
                user_id=user_id,
                agent_id=agent.id,
                title=f"A2A Context {context_id or 'default'}",
            )
        binding = await session_adapter.ensure_session_for_conversation(
            db_session,
            app_id=app_id,
            user_id=user_id,
            conversation_id=conv.id,
            agent_id=agent.id,
            force_rotate=False,
        )
        tree_creds: dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]] = {}
        if coordinator is not None:
            agent, byok_api_key, byok_api_base, tree_creds = (
                await coordinator.prepare_agent_runtime_context(
                    db_session,
                    app_id=app_id,
                    agent_model=agent,
                )
            )
            used_byok = _is_resolved_tree_fully_byok(agent, byok_api_key, tree_creds)

        run_repo = RunRepository(db_session)
        await run_repo.create_run(
            run_id=run_uuid,
            app_id=app_id,
            user_id=user_id,
            conversation_id=conv.id,
            agent_id=agent.id,
            adk_session_id=binding.adk_session_id,
            input_payload={"mode": "a2a", "params": params},
            auto_resume_on_crash=False,
        )
        await run_repo.mark_running(
            app_id=app_id,
            run_id=run_uuid,
            worker_id=runner_adapter._settings.worker_id,
            lease_ttl_seconds=runner_adapter._settings.run_lease_ttl_seconds,
        )
        conv_id = conv.id

    extra_tools = (
        coordinator._build_extra_tools_for_agent(app_id=app_id, agent_model=agent)
        if coordinator is not None
        and getattr(runner_adapter, "_knowledge_service", None) is None
        else None
    )
    usage_totals = TokenUsageTotals()
    usage_plugin = UsageMeteringPlugin(totals=usage_totals)
    guarded_proxy = session_adapter.build_guarded_proxy(binding)
    adk_app = runner_adapter.build_resumable_adk_app(
        app_name=binding.adk_app_name,
        agent_model=agent,
        api_key=byok_api_key,
        api_base=byok_api_base,
        provider_credentials=tree_creds or None,
        extra_tools=extra_tools or None,
        extra_plugins=[usage_plugin],
        include_agui_toolset=False,
    )
    # Bind any A2UISubAgentTool in the tree with a local event queue so `generate_a2ui` works in A2A too.
    from saas_agent.agent_runtime.runner_adapter import _replace_agui_toolsets_in_tree

    a2ui_queue: asyncio.Queue[Any] = asyncio.Queue()
    effective_root, _ = _replace_agui_toolsets_in_tree(
        root_agent=adk_app.root_agent,
        frontend_tools=[],
        event_queue=a2ui_queue,
    )
    if effective_root is not adk_app.root_agent:
        adk_app = adk_app.model_copy(update={"root_agent": effective_root})

    # Dynamic A2UI capability negotiation from `message.metadata.a2ui_client_capabilities` (per `a2ui.md`).
    msg_meta = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {}
    client_a2ui_caps = msg_meta.get("a2ui_client_capabilities") or params.get(
        "a2ui_client_capabilities"
    )
    a2ui_cfg = (agent.config or {}).get("a2ui") if isinstance(agent.config, dict) else None
    schema_mgr = build_a2ui_schema_manager_from_cfg(
        a2ui_cfg, settings=runner_adapter._settings
    )
    if isinstance(client_a2ui_caps, dict) or schema_mgr is not None:
        from google.adk.events.event import Event as ADKEvent
        from google.adk.events.event_actions import EventActions
        from google.adk.sessions.base_session_service import GetSessionConfig

        adk_sess = await guarded_proxy.get_session(
            app_name=binding.adk_app_name,
            user_id=binding.adk_user_id,
            session_id=binding.adk_session_id,
            config=GetSessionConfig(num_recent_events=0),
        )
        if adk_sess is not None:
            state_delta: dict[str, Any] = {"system:a2ui_enabled": True}
            if isinstance(client_a2ui_caps, dict):
                state_delta["system:a2ui_client_capabilities"] = dict(client_a2ui_caps)
                if schema_mgr is not None:
                    active_cats = schema_mgr.resolve_active_catalogs(client_a2ui_caps)
                    state_delta["system:a2ui_catalog_ids"] = [
                        c.catalog_id for c in active_cats
                    ]
            await guarded_proxy.append_event(
                adk_sess,
                ADKEvent(
                    author="system",
                    invocation_id=f"a2ui_caps_{uuid.uuid4().hex[:10]}",
                    actions=EventActions(state_delta=state_delta),
                ),
            )

    runner = runner_adapter.create_runner(
        app=adk_app,
        session_service=guarded_proxy,
    )
    run_config = runner_adapter._build_adk_run_config(agent)
    return run_uuid, conv_id, binding, adk_app, runner, run_config, usage_totals, used_byok


def _enter_a2a_runtime_bindings(
    stack: ExitStack,
    *,
    coordinator: Optional[RunExecutionCoordinator],
    runner_adapter: ADKRunnerAdapter,
    agent: AgentModel,
    app_id: uuid.UUID,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
    run_id: uuid.UUID,
    binding: AdkSessionBindingModel,
) -> None:
    """Bind DelegationCoordinator and SandboxRuntimeBinding for A2A tool executions."""
    if coordinator is None:
        return
    timeout_sec = int(runner_adapter._settings.default_run_execution_timeout_seconds)
    delegation_coord = coordinator._build_delegation_coordinator(
        app_id=app_id,
        user_id=user_id,
        agent_model=agent,
        run_timeout_seconds=timeout_sec,
    )
    stack.enter_context(bind_delegation_runtime(delegation_coord))
    if getattr(coordinator, "_sandbox_manager", None) is not None:
        stack.enter_context(
            bind_sandbox_runtime(
                SandboxRuntimeBinding(
                    app_id=app_id,
                    user_id=user_id,
                    adk_session_id=binding.adk_session_id,
                    conversation_id=conversation_id,
                    agent_id=agent.id,
                    run_id=run_id,
                    sandbox_manager=coordinator._sandbox_manager,
                )
            )
        )


async def _finalize_a2a_run(
    *,
    db_manager: DatabaseManager,
    coordinator: Optional[RunExecutionCoordinator],
    agent: AgentModel,
    app_id: uuid.UUID,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
    run_id: uuid.UUID,
    binding: AdkSessionBindingModel,
    adk_invocation_id: Optional[str],
    usage_totals: TokenUsageTotals,
    unanswered_lro: dict[str, dict[str, Any]],
    error_info: Optional[tuple[str, str]],
    cancelled: bool = False,
    used_byok: bool = False,
) -> str:
    """Persist truthful A2A task status, token usage, wallet deduction, and memory ingestion; return A2A state string."""
    prompt_toks = usage_totals.prompt_tokens
    completion_toks = usage_totals.completion_tokens
    total_toks = usage_totals.total_tokens
    usage_breakdown = _build_usage_breakdown(agent, usage_totals)
    cost_micros = (
        sum(item["cost_usd_micros"] for item in usage_breakdown)
        if usage_breakdown
        else compute_cost_usd_micros(
            model_provider=agent.model_provider,
            model_name=agent.model_name,
            prompt_tokens=prompt_toks,
            completion_tokens=completion_toks,
        )
    )

    if cancelled:
        a2a_state = "canceled"
        metric_status = RunStatus.CANCELLED.value
    elif error_info is not None:
        a2a_state = "failed"
        metric_status = RunStatus.FAILED.value
    elif unanswered_lro:
        a2a_state = "input-required"
        metric_status = RunStatus.PAUSED.value
    else:
        a2a_state = "completed"
        metric_status = RunStatus.COMPLETED.value

    trial_owner_id: Optional[uuid.UUID] = None
    is_trial_run = False
    async with db_manager.session(app_id=app_id) as db_session:
        repo = RunRepository(db_session)
        if adk_invocation_id:
            await repo.set_adk_invocation_id(
                app_id=app_id,
                run_id=run_id,
                adk_invocation_id=adk_invocation_id,
            )
        if cancelled:
            await repo.mark_cancelled(app_id=app_id, run_id=run_id, last_seq=0)
        elif error_info is not None:
            await repo.mark_failed(
                app_id=app_id,
                run_id=run_id,
                error_code=error_info[0],
                error_message=error_info[1],
                last_seq=0,
            )
        elif unanswered_lro:
            await repo.mark_paused(
                app_id=app_id,
                run_id=run_id,
                interrupt_payload={"interrupts": list(unanswered_lro.values())},
                checkpoint_seq=0,
            )
        else:
            await repo.mark_completed(
                app_id=app_id,
                run_id=run_id,
                last_seq=0,
                prompt_tokens=prompt_toks,
                completion_tokens=completion_toks,
            )

        if total_toks > 0:
            record_usage_records_and_wallet(
                db_session,
                app_id=app_id,
                user_id=user_id,
                agent_model=agent,
                conversation_id=conversation_id,
                run_id=run_id,
                breakdown=usage_breakdown,
                total_tokens=total_toks,
                total_cost_micros=cost_micros,
            )
            trial_owner_id, is_trial_run = await _deduct_wallet_usage_credits(
                db_session,
                app_id=app_id,
                run_id=run_id,
                model_name=agent.model_name,
                total_tokens=total_toks,
                cost_micros=cost_micros,
                used_byok=used_byok,
            )

    RUNS_COUNTER.labels(
        app_id=str(app_id),
        model_provider=agent.model_provider,
        status=metric_status,
    ).inc()
    if total_toks > 0:
        if coordinator is not None and coordinator._rate_limiter is not None:
            await coordinator._rate_limiter.record_tokens_consumed(
                app_id=app_id,
                tokens=total_toks,
            )
            if is_trial_run and trial_owner_id is not None:
                await coordinator._rate_limiter.record_trial_tokens_consumed(
                    owner_user_id=trial_owner_id,
                    tokens=total_toks,
                )
        increment_prometheus_token_counters(
            app_id=app_id,
            default_provider=agent.model_provider,
            breakdown=usage_breakdown,
        )

    if a2a_state == "completed" and coordinator is not None:
        await coordinator._maybe_enqueue_memory_ingestion(
            agent_model=agent,
            session_binding=binding,
        )

    return a2a_state


def _convert_via_adk_a2a_if_available(
    adk_event: Any,
    agents_artifacts: dict[str, str],
    task_id: str,
    context_id: str,
) -> Optional[list[dict[str, Any]]]:
    """Use ADK's official `convert_event_to_a2a_events` when `a2a-sdk` is installed."""
    try:
        from google.adk.a2a.converters.from_adk_event import convert_event_to_a2a_events
    except ImportError:
        return None
    converted = convert_event_to_a2a_events(
        adk_event,
        agents_artifacts=agents_artifacts,
        task_id=task_id,
        context_id=context_id,
    )
    return [_serialize_a2a_message(ev) for ev in converted]


async def execute_a2a_message_send(
    *,
    rpc_id: Any,
    params: dict[str, Any],
    agent: AgentModel,
    app_id: uuid.UUID,
    user_id: uuid.UUID,
    db_manager: DatabaseManager,
    session_adapter: AppScopedSessionAdapter,
    runner_adapter: ADKRunnerAdapter,
    coordinator: Optional[RunExecutionCoordinator] = None,
) -> dict[str, Any]:
    """Execute A2A `message/send` synchronously and return a JSON-RPC 2.0 Task response."""
    agent_cfg = agent.config if isinstance(agent.config, Mapping) else {}
    raw_policy = agent_cfg.get("a2a_file_uri_policy") or agent_cfg.get("file_uri_policy")
    in_parts = _extract_a2a_message_parts(params, file_uri_policy=raw_policy)
    (
        run_uuid,
        conv_id,
        binding,
        adk_app,
        runner,
        run_config,
        usage_totals,
        used_byok,
    ) = await _prepare_a2a_task_execution(
        params=params,
        agent=agent,
        app_id=app_id,
        user_id=user_id,
        db_manager=db_manager,
        session_adapter=session_adapter,
        runner_adapter=runner_adapter,
        coordinator=coordinator,
    )
    task_id = str(run_uuid)
    user_content = types.Content(role="user", parts=in_parts)

    final_chunks: list[str] = []
    last_workflow_output: Any = None
    media_artifacts: list[dict[str, Any]] = []
    unanswered_lro: dict[str, dict[str, Any]] = {}
    error_info: Optional[tuple[str, str]] = None
    latest_inv_id: Optional[str] = None
    cancelled = False
    abort_signal = asyncio.Event()
    cancel_scope = CancelScope()

    try:
        if coordinator is not None:
            coordinator._cancel_scopes[run_uuid] = cancel_scope
            coordinator._abort_signals[run_uuid] = abort_signal
        with cancel_scope:
            with ExitStack() as runtime_stack:
                runtime_stack.enter_context(runner_adapter.acquire_blueprint_lease(adk_app.root_agent))
                _enter_a2a_runtime_bindings(
                    runtime_stack,
                    coordinator=coordinator,
                    runner_adapter=runner_adapter,
                    agent=agent,
                    app_id=app_id,
                    user_id=user_id,
                    conversation_id=conv_id,
                    run_id=run_uuid,
                    binding=binding,
                )
                async with bind_otel_app_context(
                    app_id=app_id,
                    user_id=user_id,
                    run_id=run_uuid,
                    conversation_id=conv_id,
                ), bind_compaction_observer(
                    usage_totals=usage_totals,
                    app_id=app_id,
                ), aclosing(
                    runner.run_async(
                        user_id=binding.adk_user_id,
                        session_id=binding.adk_session_id,
                        new_message=user_content,
                        run_config=run_config,
                        abort_signal=abort_signal,
                    )
                ) as adk_events:
                    async for evt in adk_events:
                        if getattr(evt, "invocation_id", None):
                            latest_inv_id = str(evt.invocation_id)
                        if getattr(evt, "error_code", None) or getattr(evt, "error_message", None):
                            error_info = (
                                str(getattr(evt, "error_code", None) or "A2A_EXECUTION_ERROR"),
                                str(getattr(evt, "error_message", None) or "ADK agent returned error"),
                            )
                        evt_aborted = bool(is_abort_event(evt))
                        if evt_aborted:
                            for fr in evt.get_function_responses() or ():
                                if getattr(fr, "id", None):
                                    unanswered_lro.pop(str(fr.id), None)
                        elif not abort_signal.is_set():
                            _update_lro_tracking(evt, unanswered_lro)
                        if getattr(evt, "partial", False):
                            continue
                        txt = _extract_adk_event_text(evt)
                        if txt:
                            final_chunks.append(txt)
                        if getattr(evt, "output", None) is not None:
                            last_workflow_output = evt.output
                        parts = _extract_adk_event_media_parts(evt)
                        if parts:
                            media_artifacts.append(
                                {"artifactId": f"art_{uuid.uuid4().hex[:12]}", "parts": parts}
                            )
                        a2ui_parts = _extract_adk_event_a2ui_parts(
                            evt,
                            agent=agent,
                            settings=runner_adapter._settings,
                        )
                        if a2ui_parts:
                            media_artifacts.append(
                                {"artifactId": f"art_a2ui_{uuid.uuid4().hex[:10]}", "parts": a2ui_parts}
                            )
        if cancel_scope.cancelled_caught or abort_signal.is_set():
            cancelled = True
    except asyncio.CancelledError:
        cancelled = True
        with CancelScope(shield=True):
            _unregister_a2a_cancel_handles(coordinator, run_uuid)
            await runner_adapter.close_runner(runner, adk_app)
            if id(adk_app.root_agent) not in getattr(runner_adapter, "_entry_by_node_id", {}):
                await close_node_external_resources(adk_app.root_agent)
            await _finalize_a2a_run(
                db_manager=db_manager,
                coordinator=coordinator,
                agent=agent,
                app_id=app_id,
                user_id=user_id,
                conversation_id=conv_id,
                run_id=run_uuid,
                binding=binding,
                adk_invocation_id=latest_inv_id,
                usage_totals=usage_totals,
                unanswered_lro=unanswered_lro,
                error_info=error_info,
                cancelled=True,
                used_byok=used_byok,
            )
        raise
    except Exception as exc:
        error_info = ("A2A_EXECUTION_ERROR", str(exc))
    finally:
        _unregister_a2a_cancel_handles(coordinator, run_uuid)
        if not cancelled:
            with CancelScope(shield=True):
                await runner_adapter.close_runner(runner, adk_app)
                if id(adk_app.root_agent) not in getattr(runner_adapter, "_entry_by_node_id", {}):
                    await close_node_external_resources(adk_app.root_agent)

    a2a_state = await _finalize_a2a_run(
        db_manager=db_manager,
        coordinator=coordinator,
        agent=agent,
        app_id=app_id,
        user_id=user_id,
        conversation_id=conv_id,
        run_id=run_uuid,
        binding=binding,
        adk_invocation_id=latest_inv_id,
        usage_totals=usage_totals,
        unanswered_lro=unanswered_lro,
        error_info=error_info,
        cancelled=cancelled,
        used_byok=used_byok,
    )

    final_text = "\n".join(final_chunks).strip()
    if any(
        p.get("metadata", {}).get("mimeType") == A2UI_MIME_TYPE
        for art in media_artifacts
        for p in art.get("parts") or ()
        if isinstance(p, dict)
    ):
        final_text = strip_a2ui_tags(final_text)
    if not final_text and last_workflow_output is not None:
        final_text = _format_workflow_output_text(last_workflow_output)
    status_text = (
        error_info[1]
        if error_info is not None
        else (final_text or ("Awaiting required input" if unanswered_lro else ""))
    )
    artifacts = list(media_artifacts)
    if final_text:
        artifacts.insert(
            0,
            {
                "artifactId": f"art_{uuid.uuid4().hex[:12]}",
                "parts": [{"kind": "text", "text": final_text}],
            },
        )

    status_obj: dict[str, Any] = {
        "state": a2a_state,
        "message": {
            "role": "agent",
            "kind": "message",
            "messageId": f"msg_{uuid.uuid4().hex[:12]}",
            "parts": [{"kind": "text", "text": status_text}],
        },
    }
    if unanswered_lro:
        status_obj["interrupts"] = list(unanswered_lro.values())

    return {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "result": {
            "id": task_id,
            "contextId": str(conv_id),
            "kind": "task",
            "status": status_obj,
            "artifacts": artifacts,
        },
    }


async def stream_a2a_message(
    *,
    rpc_id: Any,
    params: dict[str, Any],
    agent: AgentModel,
    app_id: uuid.UUID,
    user_id: uuid.UUID,
    db_manager: DatabaseManager,
    session_adapter: AppScopedSessionAdapter,
    runner_adapter: ADKRunnerAdapter,
    coordinator: Optional[RunExecutionCoordinator] = None,
) -> AsyncGenerator[dict[str, Any], None]:
    """Stream A2A `message/stream` JSON-RPC 2.0 SSE payloads with truthful task states."""
    agent_cfg = agent.config if isinstance(agent.config, Mapping) else {}
    raw_policy = agent_cfg.get("a2a_file_uri_policy") or agent_cfg.get("file_uri_policy")
    in_parts = _extract_a2a_message_parts(params, file_uri_policy=raw_policy)
    (
        run_uuid,
        conv_id,
        binding,
        adk_app,
        runner,
        run_config,
        usage_totals,
        used_byok,
    ) = await _prepare_a2a_task_execution(
        params=params,
        agent=agent,
        app_id=app_id,
        user_id=user_id,
        db_manager=db_manager,
        session_adapter=session_adapter,
        runner_adapter=runner_adapter,
        coordinator=coordinator,
    )
    task_id = str(run_uuid)
    user_content = types.Content(role="user", parts=in_parts)

    yield {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "result": {
            "kind": "status-update",
            "taskId": task_id,
            "contextId": str(conv_id),
            "status": {"state": "working"},
            "final": False,
        },
    }

    collected_final: list[str] = []
    last_workflow_output: Any = None
    unanswered_lro: dict[str, dict[str, Any]] = {}
    error_info: Optional[tuple[str, str]] = None
    latest_inv_id: Optional[str] = None
    agents_artifacts: dict[str, str] = {}
    emitted_a2ui_in_stream = False
    cancelled = False
    abort_signal = asyncio.Event()
    cancel_scope = CancelScope()

    lease_stack = ExitStack()
    lease_stack.enter_context(runner_adapter.acquire_blueprint_lease(adk_app.root_agent))
    _enter_a2a_runtime_bindings(
        lease_stack,
        coordinator=coordinator,
        runner_adapter=runner_adapter,
        agent=agent,
        app_id=app_id,
        user_id=user_id,
        conversation_id=conv_id,
        run_id=run_uuid,
        binding=binding,
    )
    try:
        if coordinator is not None:
            coordinator._cancel_scopes[run_uuid] = cancel_scope
            coordinator._abort_signals[run_uuid] = abort_signal
        with cancel_scope:
            async with bind_otel_app_context(
                app_id=app_id,
                user_id=user_id,
                run_id=run_uuid,
                conversation_id=conv_id,
            ), bind_compaction_observer(
                usage_totals=usage_totals,
                app_id=app_id,
            ), aclosing(
                runner.run_async(
                    user_id=binding.adk_user_id,
                    session_id=binding.adk_session_id,
                    new_message=user_content,
                    run_config=run_config,
                    abort_signal=abort_signal,
                )
            ) as adk_events:
                async for evt in adk_events:
                    if getattr(evt, "invocation_id", None):
                        latest_inv_id = str(evt.invocation_id)
                    if getattr(evt, "error_code", None) or getattr(evt, "error_message", None):
                        error_info = (
                            str(getattr(evt, "error_code", None) or "A2A_EXECUTION_ERROR"),
                            str(getattr(evt, "error_message", None) or "ADK agent returned error"),
                        )
                    evt_aborted = bool(is_abort_event(evt))
                    if evt_aborted:
                        for fr in evt.get_function_responses() or ():
                            if getattr(fr, "id", None):
                                unanswered_lro.pop(str(fr.id), None)
                    elif not abort_signal.is_set():
                        _update_lro_tracking(evt, unanswered_lro)
                    if not getattr(evt, "partial", False) and getattr(evt, "output", None) is not None:
                        last_workflow_output = evt.output

                    sanitized_evt = _sanitize_adk_event_for_a2a(evt, agent)
                    sanitized_has_payload = bool(
                        getattr(getattr(sanitized_evt, "content", None), "parts", None)
                        or getattr(sanitized_evt, "error_code", None)
                        or getattr(sanitized_evt, "error_message", None)
                        or getattr(getattr(sanitized_evt, "actions", None), "state_delta", None)
                        or getattr(getattr(sanitized_evt, "actions", None), "artifact_delta", None)
                        or getattr(sanitized_evt, "output", None) is not None
                    )
                    if sanitized_evt is not evt and not sanitized_has_payload:
                        continue

                    official_updates = _convert_via_adk_a2a_if_available(
                        sanitized_evt,
                        agents_artifacts,
                        task_id,
                        str(conv_id),
                    )
                    if official_updates is not None:
                        for upd in official_updates:
                            yield {"jsonrpc": "2.0", "id": rpc_id, "result": upd}
                        if not getattr(evt, "partial", False):
                            a2ui_parts = _extract_adk_event_a2ui_parts(
                                evt,
                                agent=agent,
                                settings=runner_adapter._settings,
                            )
                            if a2ui_parts:
                                emitted_a2ui_in_stream = True
                                yield {
                                    "jsonrpc": "2.0",
                                    "id": rpc_id,
                                    "result": {
                                        "kind": "artifact-update",
                                        "taskId": task_id,
                                        "contextId": str(conv_id),
                                        "artifact": {
                                            "artifactId": f"art_a2ui_{uuid.uuid4().hex[:10]}",
                                            "parts": a2ui_parts,
                                        },
                                        "append": False,
                                    },
                                }
                        txt = _extract_adk_event_text(evt)
                        if txt and not getattr(evt, "partial", False):
                            collected_final.append(txt)
                        continue

                    txt = _extract_adk_event_text(evt)
                    if txt:
                        if getattr(evt, "partial", False):
                            yield {
                                "jsonrpc": "2.0",
                                "id": rpc_id,
                                "result": {
                                    "kind": "artifact-update",
                                    "taskId": task_id,
                                    "contextId": str(conv_id),
                                    "artifact": {
                                        "artifactId": f"art_{task_id}",
                                        "parts": [{"kind": "text", "text": txt}],
                                    },
                                    "append": True,
                                },
                            }
                        else:
                            collected_final.append(txt)

                    if not getattr(evt, "partial", False):
                        media_parts = _extract_adk_event_media_parts(evt)
                        if media_parts:
                            yield {
                                "jsonrpc": "2.0",
                                "id": rpc_id,
                                "result": {
                                    "kind": "artifact-update",
                                    "taskId": task_id,
                                    "contextId": str(conv_id),
                                    "artifact": {
                                        "artifactId": f"art_{uuid.uuid4().hex[:12]}",
                                        "parts": media_parts,
                                    },
                                    "append": False,
                                },
                            }
                        a2ui_parts = _extract_adk_event_a2ui_parts(
                            evt,
                            agent=agent,
                            settings=runner_adapter._settings,
                        )
                        if a2ui_parts:
                            emitted_a2ui_in_stream = True
                            yield {
                                "jsonrpc": "2.0",
                                "id": rpc_id,
                                "result": {
                                    "kind": "artifact-update",
                                    "taskId": task_id,
                                    "contextId": str(conv_id),
                                    "artifact": {
                                        "artifactId": f"art_a2ui_{uuid.uuid4().hex[:10]}",
                                        "parts": a2ui_parts,
                                    },
                                    "append": False,
                                },
                            }
        if cancel_scope.cancelled_caught or abort_signal.is_set():
            cancelled = True
    except asyncio.CancelledError:
        cancelled = True
        with CancelScope(shield=True):
            _unregister_a2a_cancel_handles(coordinator, run_uuid)
            try:
                await runner_adapter.close_runner(runner, adk_app)
                if id(adk_app.root_agent) not in getattr(runner_adapter, "_entry_by_node_id", {}):
                    await close_node_external_resources(adk_app.root_agent)
            finally:
                lease_stack.close()
            await _finalize_a2a_run(
                db_manager=db_manager,
                coordinator=coordinator,
                agent=agent,
                app_id=app_id,
                user_id=user_id,
                conversation_id=conv_id,
                run_id=run_uuid,
                binding=binding,
                adk_invocation_id=latest_inv_id,
                usage_totals=usage_totals,
                unanswered_lro=unanswered_lro,
                error_info=error_info,
                cancelled=True,
                used_byok=used_byok,
            )
        raise
    except Exception as exc:
        error_info = ("A2A_EXECUTION_ERROR", str(exc))
    finally:
        _unregister_a2a_cancel_handles(coordinator, run_uuid)
        with CancelScope(shield=True):
            try:
                await runner_adapter.close_runner(runner, adk_app)
                if id(adk_app.root_agent) not in getattr(runner_adapter, "_entry_by_node_id", {}):
                    await close_node_external_resources(adk_app.root_agent)
            finally:
                lease_stack.close()

    a2a_state = await _finalize_a2a_run(
        db_manager=db_manager,
        coordinator=coordinator,
        agent=agent,
        app_id=app_id,
        user_id=user_id,
        conversation_id=conv_id,
        run_id=run_uuid,
        binding=binding,
        adk_invocation_id=latest_inv_id,
        usage_totals=usage_totals,
        unanswered_lro=unanswered_lro,
        error_info=error_info,
        cancelled=cancelled,
        used_byok=used_byok,
    )

    final_text = "\n".join(collected_final).strip()
    if emitted_a2ui_in_stream:
        final_text = strip_a2ui_tags(final_text)
    if not final_text and last_workflow_output is not None:
        final_text = _format_workflow_output_text(last_workflow_output)
    status_text = (
        error_info[1]
        if error_info is not None
        else (final_text or ("Awaiting required input" if unanswered_lro else ""))
    )
    status_obj: dict[str, Any] = {
        "state": a2a_state,
        "message": {
            "role": "agent",
            "kind": "message",
            "messageId": f"msg_{uuid.uuid4().hex[:12]}",
            "parts": [{"kind": "text", "text": status_text}],
        },
    }
    if unanswered_lro:
        status_obj["interrupts"] = list(unanswered_lro.values())

    yield {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "result": {
            "kind": "status-update",
            "taskId": task_id,
            "contextId": str(conv_id),
            "status": status_obj,
            "final": True,
        },
    }


async def execute_a2a_task_query(
    *,
    rpc_id: Any,
    method: str,
    params: dict[str, Any],
    app_id: uuid.UUID,
    user_id: uuid.UUID,
    db_manager: DatabaseManager,
    coordinator: RunExecutionCoordinator,
) -> dict[str, Any]:
    """Handle A2A `tasks/get` and `tasks/cancel` against app-scoped Runs."""
    task_id_raw = str(params.get("id") or "")
    try:
        run_uuid = uuid.UUID(task_id_raw)
    except ValueError:
        return {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "error": {"code": -32602, "message": f"Invalid task id '{task_id_raw}'"},
        }

    state_map = {
        RunStatus.QUEUED.value: "submitted",
        RunStatus.RUNNING.value: "working",
        RunStatus.PAUSED.value: "input-required",
        RunStatus.CANCELLING.value: "working",
        RunStatus.COMPLETED.value: "completed",
        RunStatus.FAILED.value: "failed",
        RunStatus.CANCELLED.value: "canceled",
    }

    if method == "tasks/cancel":
        run = await coordinator.request_cancel(
            app_id=app_id,
            user_id=user_id,
            run_id=run_uuid,
        )
    else:
        async with db_manager.session(app_id=app_id) as db_session:
            run = await RunRepository(db_session).get_run(
                app_id=app_id,
                run_id=run_uuid,
                user_id=user_id,
            )

    status_obj: dict[str, Any] = {"state": state_map.get(run.status, "unknown")}
    if run.status == RunStatus.PAUSED.value and isinstance(run.interrupt_payload, dict):
        status_obj["interrupts"] = run.interrupt_payload.get("interrupts") or []
    elif run.status == RunStatus.FAILED.value and run.error_message:
        status_obj["message"] = {
            "role": "agent",
            "kind": "message",
            "messageId": f"msg_{run.id.hex[:12]}",
            "parts": [{"kind": "text", "text": run.error_message}],
        }

    return {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "result": {
            "id": str(run.id),
            "contextId": str(run.conversation_id),
            "kind": "task",
            "status": status_obj,
        },
    }
