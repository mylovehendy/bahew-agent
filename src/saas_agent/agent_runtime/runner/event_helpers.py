"""Pure AG-UI / ADK event translation helpers, state filtering, and whitespace guard."""

from __future__ import annotations

import base64
from collections.abc import AsyncGenerator, Mapping
from dataclasses import dataclass, field
import json
import re
from types import SimpleNamespace
from typing import Any, Optional
import uuid

from ag_ui.core import (
    BaseEvent,
    CustomEvent,
    EventType,
    Interrupt,
    StateDeltaEvent,
    StateSnapshotEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
)
from ag_ui_adk import EventTranslator
from pydantic_core import to_jsonable_python

_FALLBACK_CREDENTIAL_SECRET_KEYS = frozenset(
    {
        "password",
        "token",
        "additionalHeaders",
        "additional_headers",
        "clientSecret",
        "client_secret",
        "authResponseUri",
        "auth_response_uri",
        "authCode",
        "auth_code",
        "accessToken",
        "access_token",
        "refreshToken",
        "refresh_token",
        "idToken",
        "id_token",
        "codeVerifier",
        "code_verifier",
        "privateKeyId",
        "private_key_id",
        "privateKey",
        "private_key",
        "apiKey",
        "api_key",
    }
)


def _strip_credential_secrets_fallback(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _strip_credential_secrets_fallback(val)
            for key, val in value.items()
            if key not in _FALLBACK_CREDENTIAL_SECRET_KEYS
        }
    if isinstance(value, list):
        return [_strip_credential_secrets_fallback(item) for item in value]
    return value


def sanitize_auth_config_for_client(value: Any) -> Any:
    """Strip credential secrets from an `authConfig` subtree before sending to clients."""
    try:
        from google.adk.auth.auth_credential import _redact_auth_config_secrets

        return _redact_auth_config_secrets(value)
    except Exception:
        return _strip_credential_secrets_fallback(value)


def sanitize_adk_event_for_client_translation(adk_event: Any) -> Any:
    """Return a copy-on-write sanitized event for `adk_request_credential` client emission.

    Never mutates the original ADK session event so server-side OAuth exchange still
    retains `client_secret` / `code_verifier` for resume handling.
    """
    content = getattr(adk_event, "content", None)
    parts = getattr(content, "parts", None)
    if not parts:
        return adk_event

    needs_copy = False
    for part in parts:
        fc = getattr(part, "function_call", None)
        if (
            fc is not None
            and getattr(fc, "name", None) == "adk_request_credential"
            and isinstance(getattr(fc, "args", None), dict)
        ):
            needs_copy = True
            break
    if not needs_copy:
        return adk_event

    new_parts: list[Any] = []
    for part in parts:
        fc = getattr(part, "function_call", None)
        if (
            fc is not None
            and getattr(fc, "name", None) == "adk_request_credential"
            and isinstance(getattr(fc, "args", None), dict)
        ):
            sanitized_args = dict(fc.args)
            for auth_key in ("authConfig", "auth_config"):
                if auth_key in sanitized_args:
                    sanitized_args[auth_key] = sanitize_auth_config_for_client(
                        sanitized_args[auth_key]
                    )
            if hasattr(fc, "model_copy"):
                new_fc = fc.model_copy(update={"args": sanitized_args})
            else:
                from google.genai import types

                new_fc = types.FunctionCall(
                    id=getattr(fc, "id", None),
                    name=fc.name,
                    args=sanitized_args,
                )
            if hasattr(part, "model_copy"):
                new_parts.append(part.model_copy(update={"function_call": new_fc}))
            else:
                from google.genai import types

                new_parts.append(types.Part(function_call=new_fc))
        else:
            new_parts.append(part)

    if hasattr(content, "model_copy"):
        new_content = content.model_copy(update={"parts": new_parts})
    else:
        new_content = SimpleNamespace(
            role=getattr(content, "role", None),
            parts=new_parts,
        )

    if hasattr(adk_event, "model_copy"):
        return adk_event.model_copy(update={"content": new_content})
    event_attrs = dict(vars(adk_event)) if hasattr(adk_event, "__dict__") else {}
    event_attrs["content"] = new_content
    return SimpleNamespace(**event_attrs)


class _WhitespaceMessageGuard:
    """Suppress pure-whitespace TEXT_MESSAGE_* triplets (e.g. ' ' emitted before tool calls)."""

    def __init__(self) -> None:
        self._buffered: dict[str, list[BaseEvent]] = {}

    def process(self, event: BaseEvent) -> list[BaseEvent]:
        etype = event.type
        if etype == EventType.TEXT_MESSAGE_START:
            msg_id = getattr(event, "message_id", None)
            if msg_id:
                self._buffered[msg_id] = [event]
                return []
        elif etype == EventType.TEXT_MESSAGE_CONTENT:
            msg_id = getattr(event, "message_id", None)
            if msg_id and msg_id in self._buffered:
                buf = self._buffered[msg_id]
                buf.append(event)
                has_visible = any(
                    bool(getattr(e, "delta", "") and str(getattr(e, "delta", "")).strip())
                    for e in buf
                    if e.type == EventType.TEXT_MESSAGE_CONTENT
                )
                if has_visible:
                    self._buffered.pop(msg_id, None)
                    return buf
                return []
        elif etype == EventType.TEXT_MESSAGE_END:
            msg_id = getattr(event, "message_id", None)
            if msg_id and msg_id in self._buffered:
                self._buffered.pop(msg_id, None)
                return []
        return [event]

    def clear_pending(self) -> None:
        self._buffered.clear()


def _build_interrupt_for_tool_call(
    tc_id: str,
    tc_name: str,
    raw_args: str,
) -> Interrupt:
    """Convert an unanswered ADK LRO / HITL / Auth function call into an AG-UI 1.0 Interrupt."""
    try:
        parsed_args = json.loads(raw_args) if raw_args else {}
    except Exception:
        parsed_args = {}
    if not isinstance(parsed_args, dict):
        parsed_args = {}

    if tc_name == "adk_request_input":
        return Interrupt(
            id=tc_id,
            reason="human_input",
            tool_call_id=tc_id,
            message=str(parsed_args.get("message") or "Additional user input required"),
            metadata={
                "toolName": tc_name,
                "responseSchema": parsed_args.get("response_schema")
                or parsed_args.get("responseSchema"),
                "payload": parsed_args.get("payload"),
            },
        )
    if tc_name == "get_user_choice":
        options = parsed_args.get("options") or []
        return Interrupt(
            id=tc_id,
            reason="user_choice",
            tool_call_id=tc_id,
            message="Please select one of the available options",
            metadata={"toolName": tc_name, "options": options},
        )
    if tc_name == "adk_request_credential":
        raw_auth_cfg = parsed_args.get("authConfig") or parsed_args.get("auth_config")
        return Interrupt(
            id=tc_id,
            reason="credential",
            tool_call_id=tc_id,
            message=str(
                parsed_args.get("message") or "Authentication credential required"
            ),
            metadata={
                "toolName": tc_name,
                "authConfig": sanitize_auth_config_for_client(raw_auth_cfg),
                "functionCallId": parsed_args.get("functionCallId")
                or parsed_args.get("function_call_id"),
            },
        )
    return Interrupt(
        id=tc_id,
        reason="long_running_tool",
        tool_call_id=tc_id,
        message=f"Awaiting completion of long-running tool '{tc_name}'",
        metadata={"toolName": tc_name, "args": parsed_args},
    )


def _extract_adk_supplemental_agui_events(
    adk_event: Any,
    *,
    include_live_events: bool = False,
    live_architecture: Optional[str] = None,
    subagent_run_id: Optional[str] = None,
) -> list[CustomEvent]:
    """Extract ADK native metadata, code execution, artifacts, and Live BIDI signals dropped by EventTranslator."""
    events: list[CustomEvent] = []
    is_partial = bool(getattr(adk_event, "partial", False))
    author = getattr(adk_event, "author", None)

    def _make_custom(name: str, value: Any) -> CustomEvent:
        kwargs: dict[str, Any] = {
            "type": EventType.CUSTOM,
            "name": name,
            "value": value,
        }
        if subagent_run_id is not None:
            kwargs["subagent_run_id"] = subagent_run_id
        return CustomEvent(**kwargs)

    # 1. Live BIDI multimodal / control signals (even on partial/turn events)
    if include_live_events:
        arch = live_architecture or "speech_to_speech"
        for attr_name, event_name in (
            ("input_transcription", "adk_live_input_transcription"),
            ("output_transcription", "adk_live_output_transcription"),
            ("live_session_resumption_update", "adk_live_session_resumption"),
            ("go_away", "adk_live_go_away"),
            ("voice_activity", "adk_live_voice_activity"),
        ):
            val = getattr(adk_event, attr_name, None)
            if val is not None:
                payload = to_jsonable_python(val)
                if (
                    attr_name in ("input_transcription", "output_transcription")
                    and isinstance(payload, dict)
                ):
                    is_final = (
                        bool(payload["finished"])
                        if payload.get("finished") is not None
                        else (not is_partial)
                    )
                    if is_final:
                        update_mode = "replace"
                    elif attr_name == "input_transcription":
                        update_mode = "replace" if arch == "cascade" else "append"
                    else:
                        update_mode = "append"
                    payload = {
                        **payload,
                        "is_final": is_final,
                        "update_mode": update_mode,
                        "live_architecture": arch,
                    }
                events.append(_make_custom(event_name, payload))

        if getattr(adk_event, "interrupted", None) is True:
            events.append(
                _make_custom(
                    "adk_live_interrupted",
                    {"interrupted": True, "author": author},
                )
            )
        live_sid = getattr(adk_event, "live_session_id", None)
        if live_sid:
            events.append(_make_custom("adk_live_session_info", {"live_session_id": live_sid}))
        if getattr(adk_event, "turn_complete", None) is True:
            tc_payload: dict[str, Any] = {"turn_complete": True, "author": author}
            tc_reason = getattr(adk_event, "turn_complete_reason", None)
            if tc_reason is not None:
                tc_payload["turn_complete_reason"] = to_jsonable_python(tc_reason)
            events.append(_make_custom("adk_live_turn_complete", tc_payload))
        interaction_status = getattr(adk_event, "interaction_status", None)
        if interaction_status is not None:
            events.append(
                _make_custom(
                    "adk_live_interaction_status",
                    {
                        "interaction_status": to_jsonable_python(interaction_status),
                        "author": author,
                    },
                )
            )
        live_usage = getattr(adk_event, "usage_metadata", None)
        if live_usage is not None:
            p_toks = int(getattr(live_usage, "prompt_token_count", 0) or 0)
            c_toks = int(getattr(live_usage, "candidates_token_count", 0) or 0)
            thoughts_raw = getattr(live_usage, "thoughts_token_count", None)
            cached_raw = getattr(live_usage, "cached_content_token_count", None)
            total_toks = int(getattr(live_usage, "total_token_count", 0) or 0)
            output_toks = c_toks
            reasoning_toks: Optional[int] = None
            if thoughts_raw is not None:
                reasoning_toks = int(thoughts_raw)
                if total_toks == 0 or total_toks >= p_toks + c_toks + reasoning_toks:
                    output_toks = c_toks + reasoning_toks
            if total_toks == 0 and (p_toks > 0 or output_toks > 0):
                total_toks = p_toks + output_toks
            usage_payload: dict[str, Any] = {
                "author": author,
                "prompt_tokens": p_toks,
                "output_tokens": output_toks,
                "total_tokens": total_toks,
            }
            if reasoning_toks is not None:
                usage_payload["reasoning_tokens"] = reasoning_toks
            if cached_raw is not None:
                usage_payload["cached_input_tokens"] = int(cached_raw)
            cache_write_raw = getattr(adk_event, "cache_creation_token_count", None)
            if cache_write_raw is None:
                cache_write_raw = getattr(live_usage, "cache_creation_input_tokens", None)
            if cache_write_raw is not None:
                usage_payload["cache_write_input_tokens"] = int(cache_write_raw)
            model_ver = getattr(adk_event, "model_version", None)
            if model_ver:
                usage_payload["model_version"] = str(model_ver)
            events.append(_make_custom("adk_live_usage", usage_payload))
        live_err_code = getattr(adk_event, "error_code", None)
        live_err_msg = getattr(adk_event, "error_message", None)
        if live_err_code is not None or live_err_msg is not None:
            events.append(
                _make_custom(
                    "adk_live_error",
                    {
                        "error_code": live_err_code,
                        "error_message": live_err_msg,
                        "author": author,
                    },
                )
            )

    # 2. Grounding & Citation metadata (emit once on final/non-partial event)
    if not is_partial:
        gm = getattr(adk_event, "grounding_metadata", None)
        if gm is not None:
            events.append(_make_custom("adk_grounding_metadata", to_jsonable_python(gm)))

        cm = getattr(adk_event, "citation_metadata", None)
        if cm is not None:
            events.append(_make_custom("adk_citation_metadata", to_jsonable_python(cm)))

        ucm = getattr(adk_event, "url_context_metadata", None)
        if ucm is not None:
            events.append(
                _make_custom("adk_url_context_metadata", to_jsonable_python(ucm))
            )

    # 2b. Provider Native Tools (OpenAI Responses web_search, code_interpreter, file_search, remote_mcp, annotations, usage)
    custom_meta = getattr(adk_event, "custom_metadata", None)
    if isinstance(custom_meta, dict):
        if is_partial and custom_meta.get("provider_native_stream_event"):
            events.append(
                _make_custom(
                    "provider_native_tool_progress",
                    to_jsonable_python(custom_meta["provider_native_stream_event"]),
                )
            )
        if not is_partial:
            for tool_evt in custom_meta.get("provider_native_tool_events") or ():
                events.append(
                    _make_custom(
                        "provider_native_tool_result",
                        to_jsonable_python(tool_evt),
                    )
                )
            if custom_meta.get("provider_native_annotations"):
                events.append(
                    _make_custom(
                        "provider_native_annotations",
                        {
                            "annotations": to_jsonable_python(
                                custom_meta["provider_native_annotations"]
                            )
                        },
                    )
                )
            if custom_meta.get("provider_tool_usage"):
                events.append(
                    _make_custom(
                        "provider_tool_usage",
                        to_jsonable_python(custom_meta["provider_tool_usage"]),
                    )
                )

    # 2c. ADK 2.17 tool display names, public custom_metadata, control actions & noteworthy response metadata
    if not is_partial:
        if isinstance(custom_meta, dict):
            tool_display_names = custom_meta.get(_TOOL_DISPLAY_NAMES_KEY)
            if isinstance(tool_display_names, dict) and tool_display_names:
                events.append(
                    _make_custom(
                        "adk_tool_display_names",
                        {
                            "tool_display_names": to_jsonable_python(tool_display_names),
                            "author": author,
                        },
                    )
                )
            pub_meta = _filter_public_custom_metadata(custom_meta)
            if pub_meta:
                events.append(
                    _make_custom(
                        "adk_custom_metadata",
                        {
                            "metadata": to_jsonable_python(pub_meta),
                            "author": author,
                        },
                    )
                )

        if author != "user":
            resp_meta: dict[str, Any] = {}
            cache_creation = getattr(adk_event, "cache_creation_token_count", None)
            if cache_creation is not None:
                resp_meta["cache_creation_token_count"] = int(cache_creation)
            cache_md = getattr(adk_event, "cache_metadata", None)
            if cache_md is not None:
                resp_meta["cache_metadata"] = to_jsonable_python(cache_md)
            interaction_id = getattr(adk_event, "interaction_id", None)
            if interaction_id:
                resp_meta["interaction_id"] = str(interaction_id)
            environment_id = getattr(adk_event, "environment_id", None)
            if environment_id:
                resp_meta["environment_id"] = str(environment_id)
            avg_logprobs = getattr(adk_event, "avg_logprobs", None)
            if avg_logprobs is not None:
                resp_meta["avg_logprobs"] = to_jsonable_python(avg_logprobs)
            logprobs_result = getattr(adk_event, "logprobs_result", None)
            if logprobs_result is not None:
                resp_meta["logprobs_result"] = to_jsonable_python(logprobs_result)
            finish_reason = getattr(adk_event, "finish_reason", None)
            fr_str = (
                str(getattr(finish_reason, "value", finish_reason)).upper()
                if finish_reason is not None
                else None
            )
            if fr_str and fr_str not in ("STOP", "FINISHREASON.STOP"):
                resp_meta["finish_reason"] = to_jsonable_python(finish_reason)
            if resp_meta:
                model_ver = getattr(adk_event, "model_version", None)
                if model_ver:
                    resp_meta["model_version"] = str(model_ver)
                if fr_str and "finish_reason" not in resp_meta:
                    resp_meta["finish_reason"] = to_jsonable_python(finish_reason)
                resp_meta["author"] = author
                events.append(_make_custom("adk_response_metadata", resp_meta))

    # 3. Artifact Delta & control flow actions
    actions = getattr(adk_event, "actions", None)
    artifact_delta = getattr(actions, "artifact_delta", None) if actions else None
    if artifact_delta:
        events.append(
            _make_custom(
                "adk_artifact_delta",
                {"artifacts": to_jsonable_python(artifact_delta)},
            )
        )
    if not is_partial and actions is not None:
        ctrl_payload: dict[str, Any] = {}
        transfer_to = getattr(actions, "transfer_to_agent", None)
        if transfer_to:
            ctrl_payload["transfer_to_agent"] = str(transfer_to)
        transfer_reason = getattr(actions, "transfer_reason", None)
        if transfer_reason:
            ctrl_payload["transfer_reason"] = str(transfer_reason)
        if getattr(actions, "escalate", None):
            ctrl_payload["escalate"] = True
        route_val = getattr(actions, "route", None)
        if route_val is not None:
            ctrl_payload["route"] = to_jsonable_python(route_val)
        if ctrl_payload:
            ctrl_payload["author"] = author
            events.append(_make_custom("adk_control_action", ctrl_payload))

    # 4. Content parts: executable_code, code_execution_result, and model/live inline media artifacts
    content = getattr(adk_event, "content", None)
    for part in getattr(content, "parts", None) or ():
        if not is_partial:
            exec_code = getattr(part, "executable_code", None)
            if exec_code is not None:
                events.append(
                    _make_custom(
                        "adk_code_execution",
                        {"kind": "executable_code", **to_jsonable_python(exec_code)},
                    )
                )
            code_res = getattr(part, "code_execution_result", None)
            if code_res is not None:
                events.append(
                    _make_custom(
                        "adk_code_execution",
                        {"kind": "code_execution_result", **to_jsonable_python(code_res)},
                    )
                )

        if author != "user":
            inline = getattr(part, "inline_data", None)
            if inline is not None and getattr(inline, "data", None) is not None:
                mime_type = str(getattr(inline, "mime_type", None) or "application/octet-stream")
                raw_bytes = inline.data
                data_b64 = (
                    base64.b64encode(raw_bytes).decode("ascii")
                    if isinstance(raw_bytes, (bytes, bytearray))
                    else str(raw_bytes)
                )
                if include_live_events and mime_type.startswith("audio/"):
                    events.append(
                        _make_custom(
                            "adk_live_audio",
                            {
                                "mime_type": mime_type,
                                "data_base64": data_b64,
                                "author": author,
                            },
                        )
                    )
                elif include_live_events and mime_type.startswith("video/"):
                    events.append(
                        _make_custom(
                            "adk_live_video",
                            {
                                "mime_type": mime_type,
                                "data_base64": data_b64,
                                "author": author,
                            },
                        )
                    )
                elif not is_partial or include_live_events:
                    events.append(
                        _make_custom(
                            "adk_model_artifact",
                            {
                                "mime_type": mime_type,
                                "data_base64": data_b64,
                                "author": author,
                            },
                        )
                    )

        file_data = getattr(part, "file_data", None)
        if not is_partial and file_data is not None:
            file_uri = getattr(file_data, "file_uri", None)
            if author != "user" or (
                include_live_events
                and str(file_uri or "").startswith("artifact://")
            ):
                events.append(
                    _make_custom(
                        "adk_model_artifact",
                        {
                            "mime_type": getattr(file_data, "mime_type", None),
                            "file_uri": file_uri,
                            "author": author,
                        },
                    )
                )

    # 5. ADK 2.0 Workflow node output (`Event.output` & `Event.node_info`) when no message content is present
    if not is_partial and content is None:
        wf_output = getattr(adk_event, "output", None)
        if wf_output is not None:
            node_info = getattr(adk_event, "node_info", None)
            events.append(
                _make_custom(
                    "adk_workflow_output",
                    {
                        "author": author,
                        "node_path": getattr(node_info, "path", None) if node_info else None,
                        "output_for": (
                            list(getattr(node_info, "output_for", None) or ())
                            if node_info
                            else []
                        ),
                        "output": to_jsonable_python(wf_output),
                    },
                )
            )

    return events


def _extract_native_queries_from_payload(payload: Mapping[str, Any]) -> list[str]:
    """Collect deduplicated non-empty search queries from a native tool payload."""
    queries: list[str] = []

    def _add(raw: Any) -> None:
        if isinstance(raw, str):
            val = raw.strip()
            if val and val not in queries:
                queries.append(val)
        elif isinstance(raw, (list, tuple)):
            for item in raw:
                if isinstance(item, str):
                    val = item.strip()
                    if val and val not in queries:
                        queries.append(val)

    _add(payload.get("query"))
    _add(payload.get("queries"))
    action = payload.get("action")
    if isinstance(action, Mapping):
        _add(action.get("query"))
        _add(action.get("queries"))
    item = payload.get("item")
    if isinstance(item, Mapping):
        _add(item.get("queries"))
        item_action = item.get("action")
        if isinstance(item_action, Mapping):
            _add(item_action.get("query"))
            _add(item_action.get("queries"))
    return queries


def _extract_native_sources_count(payload: Mapping[str, Any]) -> int:
    seen: set[str] = set()

    def _collect(raw: Any) -> None:
        if not isinstance(raw, (list, tuple)):
            return
        for entry in raw:
            if isinstance(entry, Mapping):
                key = str(entry.get("url") or entry.get("file_id") or entry.get("title") or "")
                if key:
                    seen.add(key)

    _collect(payload.get("sources"))
    action = payload.get("action")
    if isinstance(action, Mapping):
        _collect(action.get("sources"))
    item = payload.get("item")
    if isinstance(item, Mapping):
        _collect(item.get("results"))
        item_action = item.get("action")
        if isinstance(item_action, Mapping):
            _collect(item_action.get("sources"))
    return len(seen)


def build_provider_native_progress_activity_content(
    payload: Mapping[str, Any],
    *,
    agent_name: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Convert a `provider_native_tool_progress` payload into `ACTIVITY_SNAPSHOT(PROGRESS)` content."""
    tool_type = str(payload.get("tool_type") or "").strip()
    if not tool_type or tool_type == "annotation":
        return None

    tool_phase = str(payload.get("phase") or "in_progress").strip() or "in_progress"
    raw_status = str(payload.get("status") or "").strip().lower()
    if tool_phase == "failed" or raw_status == "failed":
        status = "failed"
    elif tool_phase in ("completed", "done") or raw_status == "completed":
        status = "completed"
    else:
        status = "in_progress"

    item = payload.get("item") if isinstance(payload.get("item"), Mapping) else {}
    queries = _extract_native_queries_from_payload(payload)
    primary_query = queries[0] if queries else None
    sources_count = _extract_native_sources_count(payload)
    server_label = payload.get("server_label") or item.get("server_label")
    tool_name = payload.get("name") or item.get("name")
    call_id = (
        payload.get("call_id")
        or payload.get("item_id")
        or item.get("id")
        or payload.get("approval_request_id")
    )

    mcp_label = ""
    if server_label and tool_name:
        mcp_label = f"{server_label}.{tool_name}"
    elif server_label or tool_name:
        mcp_label = str(server_label or tool_name)

    if tool_type == "web_search":
        if status == "failed":
            message = f"Web search failed: {primary_query}" if primary_query else "Web search failed"
        elif status == "completed":
            message = f"Web search completed: {primary_query}" if primary_query else "Web search completed"
        else:
            message = f"Searching the web: {primary_query}" if primary_query else "Searching the web..."
    elif tool_type == "file_search":
        if status == "failed":
            message = "File search failed"
        elif status == "completed":
            message = f"File search completed: {primary_query}" if primary_query else "File search completed"
        else:
            message = f"Searching files: {primary_query}" if primary_query else "Searching files..."
    elif tool_type == "code_interpreter":
        if status == "failed":
            message = "Code interpreter failed"
        elif status == "completed":
            message = "Code interpreter completed"
        else:
            message = "Running code interpreter..."
    elif tool_type == "remote_mcp":
        if status == "failed":
            message = (
                f"Remote MCP tool '{mcp_label}' failed"
                if mcp_label
                else "Remote MCP tool failed"
            )
        elif status == "completed":
            message = (
                f"Remote MCP tool '{mcp_label}' completed"
                if mcp_label
                else "Remote MCP tool completed"
            )
        else:
            message = (
                f"Calling remote MCP tool '{mcp_label}'..."
                if mcp_label
                else "Calling remote MCP tool..."
            )
    elif tool_type == "remote_mcp_list_tools":
        if status == "failed":
            message = "Failed to list remote MCP tools"
        elif status == "completed":
            message = "Remote MCP tools listed"
        else:
            message = (
                f"Listing remote MCP tools ({server_label})..."
                if server_label
                else "Listing remote MCP tools..."
            )
    elif tool_type == "mcp_approval_request":
        message = (
            f"Approval required for remote MCP tool '{mcp_label}'"
            if mcp_label
            else "Approval required for remote MCP tool"
        )
    elif tool_type == "image_generation":
        if status == "failed":
            message = "Image generation failed"
        elif status == "completed":
            message = "Image generation completed"
        else:
            message = "Generating image..."
    elif tool_type == "url_context":
        if status == "failed":
            message = "Failed to read web URLs"
        elif status == "completed":
            message = "Loaded web URLs"
        else:
            message = "Reading web URLs..."
    else:
        if status == "failed":
            message = f"{tool_type} failed"
        elif status == "completed":
            message = f"{tool_type} completed"
        else:
            message = f"Running {tool_type}..."

    content: dict[str, Any] = {
        "phase": "provider_native_tool",
        "status": status,
        "tool": tool_type,
        "toolType": tool_type,
        "toolPhase": tool_phase,
        "message": message,
    }
    if call_id:
        content["callId"] = str(call_id)
    if primary_query:
        content["query"] = primary_query
    if queries:
        content["queries"] = queries
    if sources_count > 0:
        content["sourcesCount"] = sources_count
    if server_label:
        content["serverLabel"] = str(server_label)
    if tool_name:
        content["toolName"] = str(tool_name)
    if agent_name:
        content["agent"] = str(agent_name)
    return content


class ProviderNativeStreamTracker:
    """Tracks per-run provider-native streaming progress deduplication & Gemini partial tools."""

    def __init__(self) -> None:
        self._turn_index: int = 0
        self._seen_gemini_queries: set[str] = set()
        self._seen_gemini_sources: set[str] = set()
        self._seen_gemini_urls: set[str] = set()
        self._seen_gemini_code_keys: set[tuple[str, str]] = set()
        self._gemini_code_idx: int = 0
        self._active_progress_keys: set[tuple[str, str]] = set()

    def should_bridge_progress_activity(self, payload: Mapping[str, Any]) -> bool:
        """Throttle high-frequency delta chunks while keeping lifecycle transitions lossless."""
        tool_type = str(payload.get("tool_type") or "").strip()
        if not tool_type or tool_type == "annotation":
            return False
        tool_phase = str(payload.get("phase") or "in_progress").strip()
        item = payload.get("item") if isinstance(payload.get("item"), Mapping) else {}
        call_id = str(
            payload.get("call_id")
            or payload.get("item_id")
            or item.get("id")
            or payload.get("approval_request_id")
            or payload.get("output_index")
            or ""
        )
        key = (tool_type, call_id)
        if tool_phase in ("code_delta", "arguments_delta"):
            if key in self._active_progress_keys:
                return False
            self._active_progress_keys.add(key)
            return True
        if tool_phase in ("completed", "done", "failed"):
            self._active_progress_keys.discard(key)
            return True
        self._active_progress_keys.add(key)
        return True

    def on_non_partial_event(self, adk_event: Any) -> None:
        """Reset per-turn Gemini deduplication state after a completed non-partial model event."""
        if getattr(adk_event, "author", None) == "user":
            return
        self._turn_index += 1
        self._seen_gemini_queries.clear()
        self._seen_gemini_sources.clear()
        self._seen_gemini_urls.clear()
        self._seen_gemini_code_keys.clear()
        self._gemini_code_idx = 0

    def extract_partial_gemini_progress(self, adk_event: Any) -> list[CustomEvent]:
        """Emit deduplicated `provider_native_tool_progress` events from partial Gemini chunks."""
        if not getattr(adk_event, "partial", False):
            return []
        custom_meta = getattr(adk_event, "custom_metadata", None)
        if isinstance(custom_meta, dict) and custom_meta.get("provider_native_stream_event"):
            return []

        emitted: list[CustomEvent] = []

        # 1. Grounding metadata (google_search)
        gm = getattr(adk_event, "grounding_metadata", None)
        if gm is not None:
            new_queries: list[str] = []
            for raw_q in getattr(gm, "web_search_queries", None) or ():
                if isinstance(raw_q, str):
                    q = raw_q.strip()
                    if q and q not in self._seen_gemini_queries:
                        self._seen_gemini_queries.add(q)
                        new_queries.append(q)
            new_sources: list[dict[str, Any]] = []
            for chunk in getattr(gm, "grounding_chunks", None) or ():
                web = getattr(chunk, "web", None)
                if web is None:
                    continue
                uri = getattr(web, "uri", None)
                if not uri:
                    continue
                uri_str = str(uri).strip()
                if uri_str and uri_str not in self._seen_gemini_sources:
                    self._seen_gemini_sources.add(uri_str)
                    src: dict[str, Any] = {"url": uri_str}
                    title = getattr(web, "title", None)
                    if title:
                        src["title"] = str(title)
                    new_sources.append(src)
            if new_queries or new_sources:
                payload: dict[str, Any] = {
                    "tool_type": "web_search",
                    "call_id": f"gemini_web_search_{self._turn_index}",
                    "phase": "completed" if new_sources else "searching",
                    "provider": "gemini",
                }
                if new_queries:
                    payload["query"] = new_queries[0]
                    payload["queries"] = new_queries
                if new_sources:
                    payload["sources"] = new_sources
                emitted.append(
                    CustomEvent(
                        type=EventType.CUSTOM,
                        name="provider_native_tool_progress",
                        value=payload,
                    )
                )

        # 2. URL context metadata
        ucm = getattr(adk_event, "url_context_metadata", None)
        if ucm is not None:
            new_urls: list[str] = []
            for entry in getattr(ucm, "url_metadata", None) or ():
                raw_url = getattr(entry, "retrieved_url", None)
                if raw_url is None and isinstance(entry, Mapping):
                    raw_url = entry.get("retrieved_url") or entry.get("url")
                if isinstance(raw_url, str):
                    url_str = raw_url.strip()
                    if url_str and url_str not in self._seen_gemini_urls:
                        self._seen_gemini_urls.add(url_str)
                        new_urls.append(url_str)
            if new_urls:
                emitted.append(
                    CustomEvent(
                        type=EventType.CUSTOM,
                        name="provider_native_tool_progress",
                        value={
                            "tool_type": "url_context",
                            "call_id": f"gemini_url_context_{self._turn_index}",
                            "phase": "completed",
                            "provider": "gemini",
                            "urls": new_urls,
                        },
                    )
                )

        # 3. Built-in code execution parts
        content = getattr(adk_event, "content", None)
        for part in getattr(content, "parts", None) or ():
            exec_code = getattr(part, "executable_code", None)
            if exec_code is not None:
                code_str = str(getattr(exec_code, "code", None) or "")
                dedup_key = ("executable_code", code_str)
                if code_str and dedup_key not in self._seen_gemini_code_keys:
                    self._seen_gemini_code_keys.add(dedup_key)
                    idx = self._gemini_code_idx
                    self._gemini_code_idx += 1
                    lang_raw = getattr(exec_code, "language", None)
                    payload = {
                        "tool_type": "code_interpreter",
                        "call_id": f"gemini_code_exec_{self._turn_index}_{idx}",
                        "phase": "code_done",
                        "provider": "gemini",
                        "code": code_str,
                    }
                    if lang_raw is not None:
                        payload["language"] = str(getattr(lang_raw, "value", lang_raw))
                    emitted.append(
                        CustomEvent(
                            type=EventType.CUSTOM,
                            name="provider_native_tool_progress",
                            value=payload,
                        )
                    )
            code_res = getattr(part, "code_execution_result", None)
            if code_res is not None:
                out_str = str(getattr(code_res, "output", None) or "")
                outcome_raw = getattr(code_res, "outcome", None)
                outcome_str = (
                    str(getattr(outcome_raw, "value", outcome_raw))
                    if outcome_raw is not None
                    else ""
                )
                dedup_key = ("code_execution_result", f"{outcome_str}:{out_str}")
                if dedup_key not in self._seen_gemini_code_keys:
                    self._seen_gemini_code_keys.add(dedup_key)
                    idx = max(0, self._gemini_code_idx - 1)
                    is_failed = "FAIL" in outcome_str.upper() or "DEADLINE" in outcome_str.upper()
                    payload = {
                        "tool_type": "code_interpreter",
                        "call_id": f"gemini_code_exec_{self._turn_index}_{idx}",
                        "phase": "failed" if is_failed else "completed",
                        "provider": "gemini",
                        "output": out_str,
                    }
                    if outcome_str:
                        payload["outcome"] = outcome_str
                    emitted.append(
                        CustomEvent(
                            type=EventType.CUSTOM,
                            name="provider_native_tool_progress",
                            value=payload,
                        )
                    )

        return emitted


def extract_ui_widget_events(adk_event: Any) -> list[CustomEvent]:
    actions = getattr(adk_event, "actions", None)
    widgets = getattr(actions, "render_ui_widgets", None) if actions else None
    if not widgets:
        return []
    return [
        CustomEvent(
            type=EventType.CUSTOM,
            name="adk_ui_widget",
            value=w.model_dump(by_alias=True, exclude_none=True)
            if hasattr(w, "model_dump")
            else w,
        )
        for w in widgets
    ]


def is_internal_state_key(key: str) -> bool:
    return key.startswith(
        (
            "_ag_ui_processed_message:",
            "_ag_ui_processed_ids",
            "_ag_ui_lro_id_remap",
            "_ag_ui_open_interrupts",
            "_ag_ui_context",
            "temp:",
            "ui:register:",
            "ui:emitted:",
        )
    )


def build_state_delta_event(state_delta: dict[str, Any]) -> Optional[StateDeltaEvent]:
    patches: list[dict[str, Any]] = []
    for key, value in state_delta.items():
        key_str = str(key)
        if is_internal_state_key(key_str):
            continue
        escaped = key_str.replace("~", "~0").replace("/", "~1")
        patches.append({"op": "add", "path": f"/{escaped}", "value": value})
    if not patches:
        return None
    return StateDeltaEvent(type=EventType.STATE_DELTA, delta=patches)


def build_state_snapshot_event(state_snapshot: dict[str, Any]) -> StateSnapshotEvent:
    filtered = {
        key: value
        for key, value in state_snapshot.items()
        if not is_internal_state_key(str(key))
    }
    return StateSnapshotEvent(type=EventType.STATE_SNAPSHOT, snapshot=filtered)


DEFAULT_EXCLUDED_STREAMING_TOOLS: frozenset[str] = frozenset(
    {
        "adk_request_confirmation",
        "confirm_changes",
        "adk_request_credential",
        "adk_request_input",
        "get_user_choice",
    }
)

try:
    from google.adk.events.event import (
        TOOL_DISPLAY_NAMES_METADATA_KEY as _TOOL_DISPLAY_NAMES_KEY,
    )
except Exception:
    _TOOL_DISPLAY_NAMES_KEY = "adk:tool_display_names"

try:
    from google.adk.events._internal_metadata import (
        public_metadata as _adk_public_metadata,
    )
except Exception:
    _adk_public_metadata = None

_BRIDGE_CUSTOM_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "saas_streaming_fc",
        "provider_native_stream_event",
        "provider_native_tool_events",
        "provider_native_annotations",
        "provider_tool_usage",
        "openai_response",
        "ag_ui_context",
        _TOOL_DISPLAY_NAMES_KEY,
    }
)
_INTERNAL_CUSTOM_METADATA_PREFIXES: tuple[str, ...] = (
    "_adk_",
    "__adk_internal_",
    "_ag_ui_",
    "temp:",
    "app:",
    "system:",
)


def _filter_public_custom_metadata(custom_meta: dict[str, Any]) -> dict[str, Any]:
    """Strip ADK-internal, tenant-internal, and bridge-owned keys from `Event.custom_metadata`."""
    if _adk_public_metadata is not None:
        base = _adk_public_metadata(custom_meta) or {}
    else:
        base = dict(custom_meta)
    return {
        k: v
        for k, v in base.items()
        if k not in _BRIDGE_CUSTOM_METADATA_KEYS
        and not (isinstance(k, str) and k.startswith(_INTERNAL_CUSTOM_METADATA_PREFIXES))
    }


_JSON_PATH_TOKEN_RE = re.compile(
    r"""
    \[\s*(\d+)\s*\]
    | \['((?:[^'\\]|\\.)*)'\]
    | \["((?:[^"\\]|\\.)*)"\]
    | (?:\.?((?:[^.\[\]\\]|\\.)+))
    """,
    re.VERBOSE,
)


def _unescape_json_path_segment(value: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        if match.group(1):
            return chr(int(match.group(1), 16))
        ch = match.group(2)
        return {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f"}.get(ch, ch)

    return re.sub(r"\\u([0-9a-fA-F]{4})|\\(.)", _replace, value)


def _parse_json_path_tokens(json_path: str) -> tuple[list[str | int], Optional[str]]:
    """Parse a JSONPath into `(tokens, empty_container)` where `empty_container` is `'[]'`, `'{}'`, or `None`."""
    empty_container: Optional[str] = None
    raw = json_path
    if raw.endswith("[]"):
        empty_container = "[]"
        raw = raw[:-2]
    elif raw.endswith("{}"):
        empty_container = "{}"
        raw = raw[:-2]

    if raw.startswith("$."):
        path = raw[2:]
    elif raw.startswith("$"):
        path = raw[1:]
    else:
        path = raw

    tokens: list[str | int] = []
    for match in _JSON_PATH_TOKEN_RE.finditer(path):
        if match.group(1) is not None:
            tokens.append(int(match.group(1)))
        elif match.group(2) is not None:
            tokens.append(_unescape_json_path_segment(match.group(2)))
        elif match.group(3) is not None:
            tokens.append(_unescape_json_path_segment(match.group(3)))
        elif match.group(4) is not None:
            tokens.append(_unescape_json_path_segment(match.group(4)))
    return tokens, empty_container


@dataclass
class _PartialArgsStreamState:
    """Tracks incremental JSON construction for a single streaming `partial_args` tool call."""

    slot_key: str
    tool_call_id: str
    name: str
    mode: str = "unknown"  # "unknown" | "json_path" | "raw_delta"
    opened_root: bool = False
    container_stack: list[list[Any]] = field(default_factory=list)
    open_path: list[str | int] = field(default_factory=list)
    open_string_path: Optional[tuple[str | int, ...]] = None
    emitted_paths: set[tuple[str | int, ...]] = field(default_factory=set)


def collect_lro_tool_names(root_agent: Any) -> set[str]:
    """Recursively collect names of LongRunningFunctionTool / is_long_running tools."""
    from google.adk.tools.long_running_tool import LongRunningFunctionTool

    names: set[str] = set()
    stack = [root_agent]
    seen: set[int] = set()
    while stack:
        agent = stack.pop()
        if id(agent) in seen:
            continue
        seen.add(id(agent))
        for tool in getattr(agent, "tools", None) or ():
            t_name = getattr(tool, "name", None)
            if t_name and (
                isinstance(tool, LongRunningFunctionTool)
                or getattr(tool, "is_long_running", False)
            ):
                names.add(str(t_name))
            sub_from_tool = getattr(tool, "agent", None)
            if sub_from_tool is not None:
                stack.append(sub_from_tool)
        for sub_agent in getattr(agent, "sub_agents", None) or ():
            stack.append(sub_agent)
    return names


class SaasEventTranslator(EventTranslator):
    """Extends `ag_ui_adk.EventTranslator` with lossless incremental tool-call streaming.

    Handles:
    1. Raw JSON argument deltas (`custom_metadata["saas_streaming_fc"]`) emitted by
       `SaasOpenAIResponsesLlm` and `SaasOpenAILlm`, supporting parallel tool calls
       and arbitrary nested/typed JSON without lossy re-serialization.
    2. Multi-call, nested/array JSONPath `PartialArg` streaming (Gemini, LiteLLM, Anthropic)
       and raw string `PartialArg` streaming (Interactions API / `ManagedAgent`), including
       Vertex closing chunks that carry `partial_args` with `will_continue=None/False`.

    Guarantees zero duplicate `TOOL_CALL_START/ARGS/END` when the final non-partial
    aggregated ADK event arrives, and preserves `TOOL_CALL_RESULT` ID remapping.
    """

    def __init__(
        self,
        *args: Any,
        excluded_streaming_tool_names: Optional[set[str] | frozenset[str]] = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._excluded_streaming_tool_names: frozenset[str] = frozenset(
            excluded_streaming_tool_names or ()
        ) | DEFAULT_EXCLUDED_STREAMING_TOOLS
        self._active_raw_fcs: dict[str, dict[str, Any]] = {}
        self._completed_raw_fc_ids: set[str] = set()
        self._completed_raw_fc_by_name: dict[str, list[str]] = {}
        self._active_partial_fcs: dict[str, _PartialArgsStreamState] = {}
        self._completed_partial_fc_ids: set[str] = set()
        self._completed_partial_fc_by_name: dict[str, list[str]] = {}

    def _is_streaming_excluded(self, call_id: str, tool_name: str, lro_ids: set[str]) -> bool:
        if call_id in lro_ids or call_id in self._client_emitted_tool_call_ids:
            return True
        if tool_name in self._client_tool_names:
            return True
        if tool_name in self._excluded_streaming_tool_names:
            return True
        return False

    async def _close_active_raw_fc(self, call_id: str) -> AsyncGenerator[BaseEvent, None]:
        state = self._active_raw_fcs.pop(call_id, None)
        if state is None:
            return
        name = str(state.get("name") or "")
        self._completed_raw_fc_ids.add(call_id)
        if name:
            self._completed_raw_fc_by_name.setdefault(name, []).append(call_id)
        yield ToolCallEndEvent(
            type=EventType.TOOL_CALL_END,
            tool_call_id=call_id,
        )

    def _close_partial_fc_json(self, state: _PartialArgsStreamState) -> str:
        buf: list[str] = []
        if state.open_string_path is not None:
            buf.append('"')
            state.emitted_paths.add(state.open_string_path)
            state.open_string_path = None
        while state.container_stack:
            frame = state.container_stack.pop()
            buf.append("]" if frame[0] == "array" else "}")
        state.open_path.clear()
        return "".join(buf)

    async def _close_partial_fc(self, slot_key: str) -> AsyncGenerator[BaseEvent, None]:
        state = self._active_partial_fcs.pop(slot_key, None)
        if state is None:
            return
        if state.mode == "json_path" and state.opened_root:
            closing = self._close_partial_fc_json(state)
            if closing:
                yield ToolCallArgsEvent(
                    type=EventType.TOOL_CALL_ARGS,
                    tool_call_id=state.tool_call_id,
                    delta=closing,
                )
        should_defer_end = state.name in self._streaming_lro_tool_names if state.name else False
        if not should_defer_end:
            yield ToolCallEndEvent(
                type=EventType.TOOL_CALL_END,
                tool_call_id=state.tool_call_id,
            )
        self._completed_partial_fc_ids.add(state.tool_call_id)
        if state.name:
            self._completed_partial_fc_by_name.setdefault(state.name, []).append(
                state.tool_call_id
            )
            self._completed_streaming_fc_names.add(state.name)

    async def flush_open_streaming_tool_calls(self) -> AsyncGenerator[BaseEvent, None]:
        """Close any open streamed tool calls before stream termination."""
        for call_id in list(self._active_raw_fcs.keys()):
            async for ev in self._close_active_raw_fc(call_id):
                yield ev
        for slot_key in list(self._active_partial_fcs.keys()):
            async for ev in self._close_partial_fc(slot_key):
                yield ev

    def _resolve_partial_fc_slot(
        self,
        fc_id: Optional[str],
        tool_name: str,
    ) -> tuple[Optional[str], Optional[str]]:
        """Return `(slot_key, prev_anon_slot_to_close)` for a `partial_args` chunk."""
        if fc_id:
            return str(fc_id), None
        if tool_name:
            anon_key = f"__anon__:{tool_name}"
            if anon_key in self._active_partial_fcs:
                return anon_key, None
            for existing_key in list(self._active_partial_fcs.keys()):
                if existing_key.startswith("__anon__:"):
                    return anon_key, existing_key
            return anon_key, None
        if self._active_partial_fcs:
            last_key = next(reversed(self._active_partial_fcs.keys()))
            return last_key, None
        return None, None

    def _emit_partial_args_deltas(
        self,
        state: _PartialArgsStreamState,
        partial_args: Any,
    ) -> list[str]:
        """Convert a sequence of ADK `PartialArg` objects into JSON delta strings."""
        deltas: list[str] = []
        for partial_arg in partial_args or ():
            json_path = getattr(partial_arg, "json_path", None) or ""
            string_value = getattr(partial_arg, "string_value", None)
            number_value = getattr(partial_arg, "number_value", None)
            bool_value = getattr(partial_arg, "bool_value", None)
            null_value = getattr(partial_arg, "null_value", None)
            pa_will_continue = getattr(partial_arg, "will_continue", None)

            if not json_path:
                if string_value is not None:
                    state.mode = "raw_delta"
                    if string_value:
                        deltas.append(string_value)
                continue

            state.mode = "json_path"
            tokens, empty_container = _parse_json_path_tokens(json_path)
            if not tokens:
                continue
            token_key = tuple(tokens)

            if state.open_string_path == token_key:
                if string_value is not None:
                    if string_value:
                        escaped = json.dumps(string_value, ensure_ascii=False)[1:-1]
                        deltas.append(escaped)
                    if pa_will_continue is False:
                        deltas.append('"')
                        state.emitted_paths.add(token_key)
                        state.open_string_path = None
                elif pa_will_continue is False:
                    deltas.append('"')
                    state.emitted_paths.add(token_key)
                    state.open_string_path = None
                continue

            has_scalar = (
                string_value is not None
                or number_value is not None
                or bool_value is not None
                or null_value is not None
            )
            if empty_container is None and not has_scalar:
                continue

            if token_key in state.emitted_paths and string_value is None:
                continue

            buf: list[str] = []
            if state.open_string_path is not None:
                buf.append('"')
                state.emitted_paths.add(state.open_string_path)
                state.open_string_path = None

            if not state.opened_root:
                buf.append("{")
                state.container_stack.append(["object", False])
                state.open_path = []
                state.opened_root = True

            parent_tokens = tokens[:-1]
            leaf_token = tokens[-1]

            lcp = 0
            while (
                lcp < len(state.open_path)
                and lcp < len(parent_tokens)
                and state.open_path[lcp] == parent_tokens[lcp]
            ):
                lcp += 1

            while len(state.open_path) > lcp:
                frame = state.container_stack.pop()
                buf.append("]" if frame[0] == "array" else "}")
                state.open_path.pop()

            for idx in range(lcp, len(parent_tokens)):
                tok = parent_tokens[idx]
                next_tok = tokens[idx + 1]
                child_kind = "array" if isinstance(next_tok, int) else "object"
                parent_frame = state.container_stack[-1]
                if parent_frame[0] == "object":
                    if parent_frame[1]:
                        buf.append(", ")
                    buf.append(json.dumps(str(tok), ensure_ascii=False))
                    buf.append(": ")
                    parent_frame[1] = True
                else:
                    target_idx = int(tok)
                    while parent_frame[2] < target_idx:
                        if parent_frame[1]:
                            buf.append(", ")
                        buf.append("null")
                        parent_frame[1] = True
                        parent_frame[2] += 1
                    if parent_frame[1]:
                        buf.append(", ")
                    parent_frame[1] = True
                    parent_frame[2] += 1

                if child_kind == "array":
                    buf.append("[")
                    state.container_stack.append(["array", False, 0])
                else:
                    buf.append("{")
                    state.container_stack.append(["object", False])
                state.open_path.append(tok)

            top_frame = state.container_stack[-1]
            if top_frame[0] == "object":
                if top_frame[1]:
                    buf.append(", ")
                buf.append(json.dumps(str(leaf_token), ensure_ascii=False))
                buf.append(": ")
                top_frame[1] = True
            else:
                target_idx = int(leaf_token)
                while top_frame[2] < target_idx:
                    if top_frame[1]:
                        buf.append(", ")
                    buf.append("null")
                    top_frame[1] = True
                    top_frame[2] += 1
                if top_frame[1]:
                    buf.append(", ")
                top_frame[1] = True
                top_frame[2] += 1

            if empty_container is not None:
                buf.append(empty_container)
                state.emitted_paths.add(token_key)
            elif string_value is not None:
                escaped = json.dumps(string_value, ensure_ascii=False)[1:-1]
                buf.append('"')
                buf.append(escaped)
                if pa_will_continue is False:
                    buf.append('"')
                    state.emitted_paths.add(token_key)
                else:
                    state.open_string_path = token_key
            elif bool_value is not None:
                buf.append("true" if bool_value else "false")
                state.emitted_paths.add(token_key)
            elif number_value is not None:
                buf.append(json.dumps(number_value))
                state.emitted_paths.add(token_key)
            elif null_value is not None:
                buf.append("null")
                state.emitted_paths.add(token_key)

            if buf:
                deltas.append("".join(buf))
        return deltas

    async def _handle_partial_args_fc(
        self,
        func_call: Any,
        lro_ids: set[str],
    ) -> AsyncGenerator[BaseEvent, None]:
        raw_id = getattr(func_call, "id", None)
        fc_id = str(raw_id).strip() if raw_id else None
        tool_name = str(getattr(func_call, "name", None) or "").strip()
        partial_args = getattr(func_call, "partial_args", None)
        will_continue = getattr(func_call, "will_continue", None)

        slot_key, prev_anon_to_close = self._resolve_partial_fc_slot(fc_id, tool_name)
        if prev_anon_to_close is not None:
            async for ev in self._close_partial_fc(prev_anon_to_close):
                yield ev

        if slot_key is None:
            return

        state = self._active_partial_fcs.get(slot_key)
        resolved_name = tool_name or (state.name if state else "")
        resolved_call_id = state.tool_call_id if state else (fc_id or str(uuid.uuid4()))

        if self._is_streaming_excluded(fc_id or resolved_call_id, resolved_name, lro_ids):
            return

        if state is None:
            if not resolved_name:
                return
            if not partial_args and will_continue is not True:
                return
            if resolved_call_id in self._completed_partial_fc_ids:
                return
            async for ev in self._close_reasoning_stream():
                yield ev
            async for ev in self.force_close_streaming_message():
                yield ev
            if resolved_name in self._predict_state_by_tool:
                self._predictive_state_tool_call_ids.add(resolved_call_id)
                if resolved_name not in self._emitted_predict_state_for_tools:
                    mappings = self._predict_state_by_tool[resolved_name]
                    yield CustomEvent(
                        type=EventType.CUSTOM,
                        name="PredictState",
                        value=[m.to_payload() for m in mappings],
                    )
                    self._emitted_predict_state_for_tools.add(resolved_name)
            state = _PartialArgsStreamState(
                slot_key=slot_key,
                tool_call_id=resolved_call_id,
                name=resolved_name,
            )
            self._active_partial_fcs[slot_key] = state
            self.emitted_tool_call_ids.add(resolved_call_id)
            yield ToolCallStartEvent(
                type=EventType.TOOL_CALL_START,
                tool_call_id=resolved_call_id,
                tool_call_name=resolved_name,
                parent_message_id=None,
            )
        elif resolved_name and not state.name:
            state.name = resolved_name

        for delta in self._emit_partial_args_deltas(state, partial_args):
            yield ToolCallArgsEvent(
                type=EventType.TOOL_CALL_ARGS,
                tool_call_id=state.tool_call_id,
                delta=delta,
            )

        # In `json_path` mode, Vertex/Gemini may omit `will_continue` (None) or send False
        # on the final chunk that ALSO carries `partial_args`.
        # In `raw_delta` mode (Interactions API), `will_continue` is always None on every
        # chunk, so wait for the final non-partial event / flush_open_streaming_tool_calls.
        should_close = False
        if state.mode == "json_path" and not will_continue:
            should_close = True
        elif state.mode == "unknown" and not partial_args and will_continue is False:
            should_close = True

        if should_close and slot_key in self._active_partial_fcs:
            async for ev in self._close_partial_fc(slot_key):
                yield ev

    async def _handle_raw_streaming_fc(
        self,
        fc_meta: dict[str, Any],
        lro_ids: set[str],
    ) -> AsyncGenerator[BaseEvent, None]:
        call_id = str(fc_meta.get("call_id") or "").strip()
        tool_name = str(fc_meta.get("name") or "").strip()
        phase = str(fc_meta.get("phase") or "").strip().lower()
        delta = fc_meta.get("delta")
        delta_str = str(delta) if delta is not None else ""

        if not call_id:
            return

        active_state = self._active_raw_fcs.get(call_id)
        resolved_name = tool_name or (str(active_state.get("name") or "") if active_state else "")
        if self._is_streaming_excluded(call_id, resolved_name, lro_ids):
            return

        if active_state is None and call_id not in self._completed_raw_fc_ids:
            if not resolved_name:
                return
            async for ev in self._close_reasoning_stream():
                yield ev
            async for ev in self.force_close_streaming_message():
                yield ev
            if resolved_name in self._predict_state_by_tool:
                self._predictive_state_tool_call_ids.add(call_id)
                if resolved_name not in self._emitted_predict_state_for_tools:
                    mappings = self._predict_state_by_tool[resolved_name]
                    yield CustomEvent(
                        type=EventType.CUSTOM,
                        name="PredictState",
                        value=[m.to_payload() for m in mappings],
                    )
                    self._emitted_predict_state_for_tools.add(resolved_name)
            self._active_raw_fcs[call_id] = {
                "tool_call_id": call_id,
                "name": resolved_name,
                "started": True,
            }
            self.emitted_tool_call_ids.add(call_id)
            yield ToolCallStartEvent(
                type=EventType.TOOL_CALL_START,
                tool_call_id=call_id,
                tool_call_name=resolved_name,
                parent_message_id=None,
            )
        elif active_state is not None and resolved_name and not active_state.get("name"):
            active_state["name"] = resolved_name

        if delta_str and call_id in self._active_raw_fcs:
            yield ToolCallArgsEvent(
                type=EventType.TOOL_CALL_ARGS,
                tool_call_id=call_id,
                delta=delta_str,
            )

        if phase == "end" and call_id in self._active_raw_fcs:
            async for ev in self._close_active_raw_fc(call_id):
                yield ev

    async def _translate_streaming_function_call(
        self,
        func_call: Any,
    ) -> AsyncGenerator[BaseEvent, None]:
        """Delegate `partial_args` streaming to the multi-call nested JSONPath engine."""
        async for ev in self._handle_partial_args_fc(func_call, set()):
            yield ev

    async def translate(
        self,
        adk_event: Any,
        thread_id: str,
        run_id: str,
    ) -> AsyncGenerator[BaseEvent, None]:
        is_partial = bool(getattr(adk_event, "partial", False))

        if self._streaming_fc_args_enabled and is_partial:
            meta = getattr(adk_event, "custom_metadata", None)
            fc_meta = meta.get("saas_streaming_fc") if isinstance(meta, dict) else None
            if isinstance(fc_meta, dict):
                try:
                    lro_ids = set(getattr(adk_event, "long_running_tool_ids", []) or [])
                except Exception:
                    lro_ids = set()
                # Preserve any text/thought parts on the same partial event without double-emitting FC events.
                content = getattr(adk_event, "content", None)
                parts = getattr(content, "parts", None) or ()
                if any(getattr(p, "text", None) for p in parts):
                    async for ev in self._translate_text_content(adk_event, thread_id, run_id):
                        yield ev
                async for ev in self._handle_raw_streaming_fc(fc_meta, lro_ids):
                    yield ev
                return

            fcs = (
                adk_event.get_function_calls()
                if hasattr(adk_event, "get_function_calls")
                else ()
            )
            if fcs:
                has_streaming_fc = any(
                    bool(getattr(fc, "partial_args", None))
                    or getattr(fc, "will_continue", None) is not None
                    or (
                        bool(getattr(fc, "id", None))
                        and str(getattr(fc, "id")) in self._active_partial_fcs
                    )
                    or (
                        bool(getattr(fc, "name", None))
                        and f"__anon__:{getattr(fc, 'name')}" in self._active_partial_fcs
                    )
                    or (
                        not getattr(fc, "id", None)
                        and not getattr(fc, "name", None)
                        and bool(self._active_partial_fcs)
                    )
                    for fc in fcs
                )
                if has_streaming_fc:
                    try:
                        lro_ids = set(getattr(adk_event, "long_running_tool_ids", []) or [])
                    except Exception:
                        lro_ids = set()
                    content = getattr(adk_event, "content", None)
                    parts = getattr(content, "parts", None) or ()
                    if any(getattr(p, "text", None) for p in parts):
                        async for ev in self._translate_text_content(
                            adk_event, thread_id, run_id
                        ):
                            yield ev
                    for fc in fcs:
                        async for ev in self._handle_partial_args_fc(fc, lro_ids):
                            yield ev
                    return

        if not is_partial:
            # Close any still-open streamed tool calls (raw OpenAI or partial_args / Interactions)
            if self._active_raw_fcs or self._active_partial_fcs:
                async for ev in self.flush_open_streaming_tool_calls():
                    yield ev

            suppressed_ids: list[str] = []
            if hasattr(adk_event, "get_function_calls"):
                for fc in adk_event.get_function_calls() or ():
                    fc_id = getattr(fc, "id", None)
                    fc_name = str(getattr(fc, "name", None) or "")
                    if fc_id and fc_id in self._completed_raw_fc_ids:
                        suppressed_ids.append(fc_id)
                        self._completed_raw_fc_ids.discard(fc_id)
                        name_queue = self._completed_raw_fc_by_name.get(fc_name)
                        if name_queue and fc_id in name_queue:
                            name_queue.remove(fc_id)
                    elif fc_id and fc_name and self._completed_raw_fc_by_name.get(fc_name):
                        streamed_id = self._completed_raw_fc_by_name[fc_name].pop(0)
                        self._completed_raw_fc_ids.discard(streamed_id)
                        self._confirmed_to_streaming_id[fc_id] = streamed_id
                        suppressed_ids.append(fc_id)
                    elif fc_id and fc_id in self._completed_partial_fc_ids:
                        suppressed_ids.append(fc_id)
                        self._completed_partial_fc_ids.discard(fc_id)
                        name_queue = self._completed_partial_fc_by_name.get(fc_name)
                        if name_queue and fc_id in name_queue:
                            name_queue.remove(fc_id)
                    elif fc_id and fc_name and self._completed_partial_fc_by_name.get(fc_name):
                        streamed_id = self._completed_partial_fc_by_name[fc_name].pop(0)
                        self._completed_partial_fc_ids.discard(streamed_id)
                        self._confirmed_to_streaming_id[fc_id] = streamed_id
                        suppressed_ids.append(fc_id)

            if suppressed_ids:
                original_client_ids = set(self._client_emitted_tool_call_ids)
                self._client_emitted_tool_call_ids = original_client_ids | set(suppressed_ids)
                try:
                    async for ev in super().translate(adk_event, thread_id, run_id):
                        yield ev
                finally:
                    self._client_emitted_tool_call_ids = original_client_ids
                return

        async for ev in super().translate(adk_event, thread_id, run_id):
            yield ev
