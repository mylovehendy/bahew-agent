"""Pure AG-UI / ADK event translation helpers, state filtering, and whitespace guard."""

from __future__ import annotations

import base64
from collections.abc import AsyncGenerator
import json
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
            events.append(
                _make_custom(
                    "adk_live_turn_complete",
                    {"turn_complete": True, "author": author},
                )
            )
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

    # 3. Artifact Delta actions
    actions = getattr(adk_event, "actions", None)
    artifact_delta = getattr(actions, "artifact_delta", None) if actions else None
    if artifact_delta:
        events.append(
            _make_custom(
                "adk_artifact_delta",
                {"artifacts": to_jsonable_python(artifact_delta)},
            )
        )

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
                events.append(
                    _make_custom(
                        "adk_model_artifact",
                        {
                            "mime_type": getattr(file_data, "mime_type", None),
                            "file_uri": getattr(file_data, "file_uri", None),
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

    Handles both:
    1. Raw JSON argument deltas (`custom_metadata["saas_streaming_fc"]`) emitted by
       `SaasOpenAIResponsesLlm` and `SaasOpenAILlm`, supporting parallel tool calls
       and arbitrary nested/typed JSON without lossy re-serialization.
    2. Multi-key / typed `PartialArg` streaming (Gemini fallback path).

    Also guarantees zero duplicate `TOOL_CALL_START/ARGS/END` when the final
    non-partial aggregated ADK event arrives, and preserves `TOOL_CALL_RESULT`
    ID remapping.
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

    async def flush_open_streaming_tool_calls(self) -> AsyncGenerator[BaseEvent, None]:
        """Close any open streamed tool calls before stream termination."""
        for call_id in list(self._active_raw_fcs.keys()):
            async for ev in self._close_active_raw_fc(call_id):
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
        """Enhanced Gemini `partial_args` streaming supporting multi-key & typed JSON values."""
        tool_name = getattr(func_call, "name", None)
        partial_args = getattr(func_call, "partial_args", None)
        will_continue = getattr(func_call, "will_continue", None)

        if tool_name and will_continue and self._active_streaming_fc_id is None:
            if tool_name in self._client_tool_names or tool_name in self._excluded_streaming_tool_names:
                return
            self._active_streaming_fc_id = str(uuid.uuid4())
            self._active_streaming_fc_name = tool_name
            self._streaming_fc_open_paths = []
            self._streaming_fc_started_paths = set()
            self._streaming_fc_in_string = False

            async for ev in self._close_reasoning_stream():
                yield ev
            async for ev in self.force_close_streaming_message():
                yield ev

            if tool_name in self._predict_state_by_tool:
                self._predictive_state_tool_call_ids.add(self._active_streaming_fc_id)
                if tool_name not in self._emitted_predict_state_for_tools:
                    mappings = self._predict_state_by_tool[tool_name]
                    yield CustomEvent(
                        type=EventType.CUSTOM,
                        name="PredictState",
                        value=[m.to_payload() for m in mappings],
                    )
                    self._emitted_predict_state_for_tools.add(tool_name)

            yield ToolCallStartEvent(
                type=EventType.TOOL_CALL_START,
                tool_call_id=self._active_streaming_fc_id,
                tool_call_name=tool_name,
                parent_message_id=None,
            )
            self.emitted_tool_call_ids.add(self._active_streaming_fc_id)
        elif self._active_streaming_fc_id is None:
            return

        tool_call_id = self._active_streaming_fc_id
        in_string = bool(getattr(self, "_streaming_fc_in_string", False))

        if partial_args:
            for partial_arg in partial_args:
                json_path = getattr(partial_arg, "json_path", None) or ""
                string_value = getattr(partial_arg, "string_value", None)
                number_value = getattr(partial_arg, "number_value", None)
                bool_value = getattr(partial_arg, "bool_value", None)
                null_value = getattr(partial_arg, "null_value", None)

                is_new_key = bool(json_path and json_path not in self._streaming_fc_started_paths)
                if is_new_key:
                    key = json_path.lstrip("$.")
                    prefix = ", " if self._streaming_fc_started_paths else "{"
                    if in_string:
                        prefix = '"' + prefix
                        in_string = False
                    self._streaming_fc_started_paths.add(json_path)
                    self._streaming_fc_open_paths.append(json_path)
                    key_prefix = prefix + json.dumps(key, ensure_ascii=False) + ": "
                    if string_value is not None:
                        escaped = json.dumps(string_value, ensure_ascii=False)[1:-1]
                        delta = key_prefix + '"' + escaped
                        in_string = True
                    elif bool_value is not None:
                        delta = key_prefix + ("true" if bool_value else "false")
                    elif number_value is not None:
                        delta = key_prefix + json.dumps(number_value)
                    elif null_value is not None:
                        delta = key_prefix + "null"
                    else:
                        continue
                    yield ToolCallArgsEvent(
                        type=EventType.TOOL_CALL_ARGS,
                        tool_call_id=tool_call_id,
                        delta=delta,
                    )
                elif string_value:
                    escaped = json.dumps(string_value, ensure_ascii=False)[1:-1]
                    yield ToolCallArgsEvent(
                        type=EventType.TOOL_CALL_ARGS,
                        tool_call_id=tool_call_id,
                        delta=escaped,
                    )

        self._streaming_fc_in_string = in_string

        if not partial_args and not will_continue:
            resolved_name = self._active_streaming_fc_name
            if self._streaming_fc_open_paths:
                closing = '"}' if in_string else "}"
                yield ToolCallArgsEvent(
                    type=EventType.TOOL_CALL_ARGS,
                    tool_call_id=tool_call_id,
                    delta=closing,
                )
            should_defer_end = (
                resolved_name in self._streaming_lro_tool_names
                if resolved_name
                else False
            )
            if not should_defer_end:
                yield ToolCallEndEvent(
                    type=EventType.TOOL_CALL_END,
                    tool_call_id=tool_call_id,
                )
            if resolved_name:
                self._completed_streaming_fc_names.add(resolved_name)
                self._last_completed_streaming_fc_name = resolved_name
                self._last_completed_streaming_fc_id = tool_call_id
            self._active_streaming_fc_id = None
            self._active_streaming_fc_name = None
            self._streaming_fc_open_paths = []
            self._streaming_fc_started_paths = set()
            self._streaming_fc_in_string = False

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

        if not is_partial:
            # Close any still-open raw streamed tool calls (e.g. Chat Completions without explicit .done)
            if self._active_raw_fcs:
                async for ev in self.flush_open_streaming_tool_calls():
                    yield ev

            suppressed_ids: list[str] = []
            consumed_by_name: list[tuple[str, str]] = []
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
                            consumed_by_name.append((fc_name, fc_id))
                    elif fc_id and fc_name and self._completed_raw_fc_by_name.get(fc_name):
                        streamed_id = self._completed_raw_fc_by_name[fc_name].pop(0)
                        self._completed_raw_fc_ids.discard(streamed_id)
                        self._confirmed_to_streaming_id[fc_id] = streamed_id
                        suppressed_ids.append(fc_id)
                        consumed_by_name.append((fc_name, streamed_id))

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
