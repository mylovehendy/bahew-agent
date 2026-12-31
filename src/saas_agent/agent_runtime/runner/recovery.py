"""Interrupt/resume gating, credential resume, invocation recovery, and rewind mixin."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
import json
from typing import Any, Optional

from ag_ui.core import BaseEvent, RunAgentInput
from ag_ui_adk.session_manager import INVOCATION_ID_STATE_KEY
from ag_ui_adk.utils.converters import convert_message_content_to_parts
from anyio import CancelScope
from google.adk import Runner
from google.adk.agents import BaseAgent
from google.adk.artifacts import BaseArtifactService
from google.adk.events import get_active_events
from google.adk.plugins import BasePlugin
from google.adk.sessions.base_session_service import GetSessionConfig
from google.genai import types

from saas_agent.agent_runtime.plugins import SubagentEventTracker
from saas_agent.agent_runtime.session_adapter import (
    AppScopedSessionAdapter,
    GuardedSessionServiceProxy,
)
from saas_agent.config import Settings
from saas_agent.domain.models import AdkSessionBindingModel, AgentModel
from saas_agent.event_engine.sanitizer import (
    filter_inbound_client_state,
    validate_user_scoped_state_whitelist,
)
from google.adk.apps import App


class _AGUIProtocolGateError(Exception):
    """Raised when inbound `RunAgentInput` violates AG-UI interrupt/resume gating."""

    def __init__(self, *, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _parse_tool_result_dict(raw_content: Any) -> dict[str, Any]:
    """Normalize an AG-UI ToolMessage content string/list into an ADK FunctionResponse dict."""
    if isinstance(raw_content, dict):
        return dict(raw_content)
    if isinstance(raw_content, list):
        texts = [
            str(getattr(item, "text", None) or (item.get("text") if isinstance(item, dict) else ""))
            for item in raw_content
        ]
        text_val = "\n".join(t for t in texts if t).strip()
    elif raw_content is None:
        text_val = ""
    else:
        text_val = str(raw_content)
    if not text_val or not text_val.strip():
        return {"success": True, "result": None, "status": "completed"}
    try:
        parsed = json.loads(text_val)
        if isinstance(parsed, dict):
            return parsed
        return {"result": parsed}
    except json.JSONDecodeError:
        return {"success": True, "result": text_val, "status": "completed"}


def _format_resume_entry_payload(tool_name: str, entry: Any) -> dict[str, Any]:
    """Map an AG-UI 1.0 `ResumeEntry` into ADK's expected `FunctionResponse.response` dict."""
    payload = getattr(entry, "payload", None)
    cancelled = getattr(entry, "status", None) == "cancelled"
    if tool_name == "adk_request_confirmation":
        if cancelled:
            return {"confirmed": False}
        if isinstance(payload, dict) and "confirmed" in payload:
            return dict(payload)
        if isinstance(payload, bool):
            return {"confirmed": payload}
        if isinstance(payload, dict) and isinstance(payload.get("approved"), bool):
            return {"confirmed": payload["approved"], "payload": payload}
        return {"confirmed": True, "payload": payload}
    if tool_name == "confirm_changes":
        if cancelled:
            return {"accepted": False}
        if isinstance(payload, dict):
            return dict(payload)
        if isinstance(payload, bool):
            return {"accepted": payload}
        if isinstance(payload, str):
            return _parse_tool_result_dict(payload)
        return {"accepted": True}
    if cancelled:
        return {"cancelled": True, "reason": "User cancelled tool execution"}
    if isinstance(payload, dict):
        return dict(payload)
    if payload is None:
        return {"success": True, "result": None, "status": "completed"}
    return {"result": payload}



class _RecoveryMixin:
    """Handles HITL resume gating, credential resume, invocation recovery, and rewind."""

    _settings: Settings
    _session_adapter: AppScopedSessionAdapter
    _artifact_service: BaseArtifactService

    _ADK_PROTOCOL_HITL_TOOLS = frozenset(
        {"adk_request_input", "get_user_choice", "adk_request_credential"}
    )

    async def extract_latest_invocation_id(
        self,
        session_binding: AdkSessionBindingModel,
    ) -> Optional[str]:
        """Read the latest `invocation_id` persisted in active ADK `DatabaseSessionService` events."""
        adk_session = await self._session_adapter.adk_db_service.get_session(
            app_name=session_binding.adk_app_name,
            user_id=session_binding.adk_user_id,
            session_id=session_binding.adk_session_id,
            config=GetSessionConfig(num_recent_events=50),
        )
        if adk_session is None:
            return None

        def _scan_active_events(events_seq: list[Any]) -> Optional[str]:
            active = list(get_active_events(list(events_seq or [])))
            for event in reversed(active):
                inv_id = getattr(event, "invocation_id", None)
                if not isinstance(inv_id, str) or not inv_id:
                    continue
                if inv_id.startswith(("agui-history-", "state_update_", "a2ui_caps_")):
                    continue
                actions = getattr(event, "actions", None)
                if getattr(actions, "rewind_before_invocation_id", None):
                    continue
                if (
                    getattr(event, "author", None) == "system"
                    and getattr(event, "content", None) is None
                ):
                    continue
                return inv_id
            return None

        found_inv = _scan_active_events(list(adk_session.events or []))
        if found_inv:
            return found_inv
        # Rare fallback when the latest 50 events were all synthetic history/state updates.
        if len(adk_session.events or []) >= 50:
            full_session = await self._session_adapter.adk_db_service.get_session(
                app_name=session_binding.adk_app_name,
                user_id=session_binding.adk_user_id,
                session_id=session_binding.adk_session_id,
            )
            if full_session is not None:
                found_full = _scan_active_events(list(full_session.events or []))
                if found_full:
                    return found_full
        state_inv = (adk_session.state or {}).get(INVOCATION_ID_STATE_KEY)
        if isinstance(state_inv, str) and state_inv:
            return state_inv
        return None


    def resolve_allowed_scoped_state_keys(
        self,
        agent_cfg: Optional[dict[str, Any]] = None,
    ) -> frozenset[str]:
        """Resolve validated client-permitted `user:` scoped state keys for an agent."""
        base = validate_user_scoped_state_whitelist(
            getattr(self._settings, "allowed_scoped_state_keys", [])
        )
        cfg = agent_cfg or {}
        raw_agent = cfg.get("allow_scoped_state_keys")
        if raw_agent is False:
            return frozenset()
        if raw_agent is None or raw_agent is True:
            return base
        return base | validate_user_scoped_state_whitelist(raw_agent)

    async def _prepare_direct_run_invocation(
        self,
        *,
        guarded_session_service: GuardedSessionServiceProxy,
        session_binding: AdkSessionBindingModel,
        run_input: RunAgentInput,
        filtered_state: dict[str, Any],
    ) -> tuple[Optional[types.Content], Optional[str], Optional[dict[str, Any]]]:
        """Convert AG-UI `RunAgentInput` into native `(new_message, invocation_id, state_delta)`."""
        from google.adk.events.event import Event as ADKEvent

        raw_msgs = list(run_input.messages or ())
        resumes = list(run_input.resume or ())

        # Metadata-only session read (0 events) to reuse deduplication ledger and LRO ID remapping.
        meta_sess = await guarded_session_service.get_session(
            app_name=session_binding.adk_app_name,
            user_id=session_binding.adk_user_id,
            session_id=session_binding.adk_session_id,
            config=GetSessionConfig(num_recent_events=0),
        )
        existing_state = dict(getattr(meta_sess, "state", None) or {})
        processed_ids_list: list[str] = [
            str(x) for x in (existing_state.get("_ag_ui_processed_ids") or ())
        ]
        processed_set = set(processed_ids_list)
        # Backward compatibility if an existing session was previously created by ADKAgent
        for sk in existing_state:
            if isinstance(sk, str) and sk.startswith("_ag_ui_processed_message:"):
                processed_set.add(sk.split(":", 1)[1])
        lro_id_remap: dict[str, str] = {
            str(k): str(v)
            for k, v in (existing_state.get("_ag_ui_lro_id_remap") or {}).items()
        }
        open_interrupts: dict[str, str] = {
            str(k): str(v)
            for k, v in (existing_state.get("_ag_ui_open_interrupts") or {}).items()
        }

        resumed_call_ids = {
            str(e.interrupt_id) for e in resumes if getattr(e, "interrupt_id", None)
        }
        if open_interrupts:
            missing_interrupts = [iid for iid in open_interrupts if iid not in resumed_call_ids]
            if missing_interrupts:
                if not resumes:
                    raise _AGUIProtocolGateError(
                        code="INTERRUPT_RESUME_REQUIRED",
                        message=(
                            f"Thread has open interrupt(s) {missing_interrupts}; the run "
                            "must answer them through RunAgentInput.resume."
                        ),
                    )
                raise _AGUIProtocolGateError(
                    code="INTERRUPT_RESUME_INCOMPLETE",
                    message=(
                        "resume must address every open interrupt; "
                        f"missing {missing_interrupts}."
                    ),
                )

        call_names_from_input: dict[str, str] = {}
        for m in raw_msgs:
            for tc in getattr(m, "tool_calls", None) or ():
                tc_id = getattr(tc, "id", None)
                fn = getattr(tc, "function", None)
                tc_name = getattr(fn, "name", None) if fn else None
                if tc_id and tc_name:
                    call_names_from_input[str(tc_id)] = str(tc_name)

        unseen_msgs = [
            m
            for m in raw_msgs
            if not getattr(m, "id", None) or str(getattr(m, "id")) not in processed_set
        ]

        unseen_tool_msgs = [
            m
            for m in unseen_msgs
            if getattr(m, "role", None) == "tool"
            and str(getattr(m, "tool_call_id", "") or "") not in resumed_call_ids
        ]
        user_like_msgs = [
            m
            for m in unseen_msgs
            if getattr(m, "role", None) in ("user", "system", "developer")
        ]
        if not user_like_msgs and not resumes and not unseen_tool_msgs:
            # All supplied messages were already processed: fall back to trailing user turn if present.
            trailing_user = [
                m
                for m in raw_msgs
                if getattr(m, "role", None) in ("user", "system", "developer")
            ]
            if trailing_user:
                user_like_msgs = [trailing_user[-1]]

        newly_processed_ids: list[str] = [
            str(getattr(m, "id"))
            for m in unseen_msgs
            if getattr(m, "id", None) and str(getattr(m, "id")) not in processed_set
        ]

        # Lazily fetch recent events ONLY when tool_name / invocation_id cannot be resolved from input.
        missing_names = [
            cid
            for cid in (
                [str(e.interrupt_id) for e in resumes if getattr(e, "interrupt_id", None)]
                + [str(getattr(m, "tool_call_id", "")) for m in unseen_tool_msgs]
            )
            if cid and cid not in call_names_from_input
        ]
        recent_fc_info: dict[str, tuple[str, Optional[str]]] = {}
        if missing_names or resumes or unseen_tool_msgs:
            ev_sess = await guarded_session_service.get_session(
                app_name=session_binding.adk_app_name,
                user_id=session_binding.adk_user_id,
                session_id=session_binding.adk_session_id,
                config=GetSessionConfig(num_recent_events=50),
            )
            for ev in reversed(getattr(ev_sess, "events", None) or ()):
                ev_inv = getattr(ev, "invocation_id", None)
                content = getattr(ev, "content", None)
                for part in getattr(content, "parts", None) or ():
                    fc = getattr(part, "function_call", None)
                    fc_id = getattr(fc, "id", None) if fc else None
                    fc_name = getattr(fc, "name", None) if fc else None
                    if fc_id and fc_name and str(fc_id) not in recent_fc_info:
                        recent_fc_info[str(fc_id)] = (str(fc_name), ev_inv)

        fr_parts: list[types.Part] = []
        synthetic_resume_parts: list[types.Part] = []
        fr_invocation_id: Optional[str] = None
        for entry in resumes:
            raw_cid = str(getattr(entry, "interrupt_id", "") or "")
            mapped_cid = lro_id_remap.get(raw_cid, raw_cid)
            tool_name = (
                call_names_from_input.get(raw_cid)
                or call_names_from_input.get(mapped_cid)
                or open_interrupts.get(raw_cid)
                or open_interrupts.get(mapped_cid)
                or recent_fc_info.get(mapped_cid, (None, None))[0]
                or recent_fc_info.get(raw_cid, (None, None))[0]
                or "unknown"
            )
            has_persisted_fc = (
                mapped_cid in recent_fc_info or raw_cid in recent_fc_info
            )
            if not has_persisted_fc and (
                tool_name == "confirm_changes"
                or tool_name in ("mcp_approval", "openai_mcp_approval")
            ):
                formatted = _format_resume_entry_payload(tool_name, entry)
                if tool_name == "confirm_changes":
                    accepted = bool(formatted.get("accepted", True))
                    decision_text = (
                        f"User confirmed changes for interrupt '{raw_cid}': "
                        f"{json.dumps(formatted, ensure_ascii=False)}"
                        if accepted
                        else f"User rejected changes for interrupt '{raw_cid}': "
                        f"{json.dumps(formatted, ensure_ascii=False)}"
                    )
                else:
                    approved = bool(
                        formatted.get("approve", formatted.get("confirmed", True))
                    )
                    decision_text = (
                        f"User {'approved' if approved else 'rejected'} remote MCP tool execution "
                        f"for interrupt '{raw_cid}': {json.dumps(formatted, ensure_ascii=False)}"
                    )
                synthetic_resume_parts.append(types.Part.from_text(text=decision_text))
                continue
            if fr_invocation_id is None:
                fr_invocation_id = (
                    recent_fc_info.get(mapped_cid, (None, None))[1]
                    or recent_fc_info.get(raw_cid, (None, None))[1]
                )
            fr_parts.append(
                types.Part(
                    function_response=types.FunctionResponse(
                        id=mapped_cid,
                        name=tool_name,
                        response=_format_resume_entry_payload(tool_name, entry),
                    )
                )
            )

        for tm in unseen_tool_msgs:
            raw_cid = str(getattr(tm, "tool_call_id", "") or "")
            mapped_cid = lro_id_remap.get(raw_cid, raw_cid)
            tool_name = (
                call_names_from_input.get(raw_cid)
                or call_names_from_input.get(mapped_cid)
                or recent_fc_info.get(mapped_cid, (None, None))[0]
                or recent_fc_info.get(raw_cid, (None, None))[0]
                or "unknown"
            )
            if fr_invocation_id is None:
                fr_invocation_id = (
                    recent_fc_info.get(mapped_cid, (None, None))[1]
                    or recent_fc_info.get(raw_cid, (None, None))[1]
                )
            fr_parts.append(
                types.Part(
                    function_response=types.FunctionResponse(
                        id=mapped_cid,
                        name=tool_name,
                        response=_parse_tool_result_dict(getattr(tm, "content", None)),
                    )
                )
            )

        user_parts: list[types.Part] = list(synthetic_resume_parts)
        for um in user_like_msgs:
            user_parts.extend(convert_message_content_to_parts(getattr(um, "content", None)))

        merged_state_delta: dict[str, Any] = dict(filtered_state)
        if open_interrupts and resumes:
            merged_state_delta["_ag_ui_open_interrupts"] = {}
        if newly_processed_ids:
            updated_ledger = list(dict.fromkeys([*processed_ids_list, *newly_processed_ids]))[-200:]
            merged_state_delta["_ag_ui_processed_ids"] = updated_ledger

        if fr_parts and user_parts:
            # Both tool results and a new user turn arrived together: record FunctionResponse first.
            if meta_sess is not None:
                fr_inv = fr_invocation_id or existing_state.get(INVOCATION_ID_STATE_KEY) or run_input.run_id
                await guarded_session_service.append_event(
                    meta_sess,
                    ADKEvent(
                        invocation_id=str(fr_inv),
                        author="user",
                        content=types.Content(role="user", parts=fr_parts),
                    ),
                )
            return (
                types.Content(role="user", parts=user_parts),
                None,
                merged_state_delta or None,
            )

        if fr_parts:
            return (
                types.Content(role="user", parts=fr_parts),
                fr_invocation_id or existing_state.get(INVOCATION_ID_STATE_KEY),
                merged_state_delta or None,
            )

        if user_parts:
            return (
                types.Content(role="user", parts=user_parts),
                None,
                merged_state_delta or None,
            )

        if merged_state_delta:
            return (
                types.Content(role="user", parts=[types.Part(text="")]),
                None,
                merged_state_delta,
            )

        return None, None, None

    async def _run_credential_resume_direct(
        self,
        *,
        adk_app: App,
        guarded_session_service: GuardedSessionServiceProxy,
        agent_model: AgentModel,
        session_binding: AdkSessionBindingModel,
        run_input: RunAgentInput,
        adk_invocation_id: Optional[str],
        tracker: Optional[SubagentEventTracker] = None,
        abort_signal: Optional[asyncio.Event] = None,
    ) -> AsyncGenerator[BaseEvent, None]:
        """Resume an `adk_request_credential` interrupt directly via `Runner.run_async`."""
        allowed_user_keys = self.resolve_allowed_scoped_state_keys(agent_model.config or {})
        raw_state = dict(run_input.state) if isinstance(run_input.state, dict) else {}
        filtered_state = filter_inbound_client_state(
            raw_state,
            allowed_user_keys=allowed_user_keys,
        )
        overrides: Optional[dict[str, Any]] = None
        if run_input.context:
            overrides = {
                "custom_metadata": {
                    "ag_ui_context": [
                        {"description": ctx.description, "value": ctx.value}
                        for ctx in run_input.context
                    ]
                }
            }
        run_config = self._build_adk_run_config(agent_model, overrides=overrides)
        meta_sess = await guarded_session_service.get_session(
            app_name=session_binding.adk_app_name,
            user_id=session_binding.adk_user_id,
            session_id=session_binding.adk_session_id,
            config=GetSessionConfig(num_recent_events=0),
        )
        existing_state = dict(getattr(meta_sess, "state", None) or {})
        lro_id_remap: dict[str, str] = {
            str(k): str(v)
            for k, v in (existing_state.get("_ag_ui_lro_id_remap") or {}).items()
        }
        open_interrupts: dict[str, str] = {
            str(k): str(v)
            for k, v in (existing_state.get("_ag_ui_open_interrupts") or {}).items()
        }
        parts: list[types.Part] = []
        answered_ids: set[str] = set()
        for entry in run_input.resume or []:
            raw_cid = str(getattr(entry, "interrupt_id", "") or "")
            mapped_cid = lro_id_remap.get(raw_cid, raw_cid)
            if raw_cid:
                answered_ids.add(raw_cid)
            if mapped_cid:
                answered_ids.add(mapped_cid)
            resp_payload = (
                entry.payload
                if isinstance(entry.payload, dict)
                else {"value": entry.payload}
            )
            parts.append(
                types.Part(
                    function_response=types.FunctionResponse(
                        id=mapped_cid,
                        name="adk_request_credential",
                        response=resp_payload,
                    )
                )
            )
        new_message = types.Content(role="user", parts=parts)
        state_delta: dict[str, Any] = dict(filtered_state)
        state_delta["system:app_id"] = str(session_binding.app_id)
        state_delta["system:user_id"] = str(session_binding.user_id)
        if open_interrupts:
            remaining_interrupts = {
                k: v for k, v in open_interrupts.items() if k not in answered_ids
            }
            state_delta["_ag_ui_open_interrupts"] = remaining_interrupts
        agent_cfg = agent_model.config or {}

        async for evt in self._stream_runner_with_translator(
            adk_app=adk_app,
            guarded_session_service=guarded_session_service,
            adk_events_coro=lambda r: r.run_async(
                user_id=session_binding.adk_user_id,
                session_id=session_binding.adk_session_id,
                invocation_id=adk_invocation_id,
                new_message=new_message,
                state_delta=state_delta or None,
                run_config=run_config,
                abort_signal=abort_signal,
            ),
            business_thread_id=run_input.thread_id,
            run_id=run_input.run_id,
            parent_run_id=run_input.parent_run_id,
            predict_state=self._extract_predict_state(agent_model),
            tracker=tracker,
            session_binding=session_binding,
            emit_state_snapshots=True,
            emit_messages_snapshot=bool(agent_cfg.get("emit_messages_snapshot", False)),
            streaming_function_call_arguments=bool(
                agent_cfg.get("streaming_function_call_arguments", True)
            ),
            abort_signal=abort_signal,
        ):
            yield evt

    async def _detect_credential_resume_from_session(
        self,
        session_binding: AdkSessionBindingModel,
        run_input: RunAgentInput,
    ) -> bool:
        """Auto-detect `adk_request_credential` resume even if `forwardedProps.resume_reason` is absent."""
        resume_ids = {
            str(e.interrupt_id)
            for e in (getattr(run_input, "resume", None) or [])
            if getattr(e, "interrupt_id", None)
        }
        if not resume_ids:
            return False
        sess = await self._session_adapter.adk_db_service.get_session(
            app_name=session_binding.adk_app_name,
            user_id=session_binding.adk_user_id,
            session_id=session_binding.adk_session_id,
            config=GetSessionConfig(num_recent_events=25),
        )
        if sess is None:
            return False
        def _has_cred_call(target_sess: Any) -> bool:
            for ev in reversed(getattr(target_sess, "events", None) or []):
                content = getattr(ev, "content", None)
                for part in getattr(content, "parts", None) or []:
                    fc = getattr(part, "function_call", None)
                    if (
                        fc
                        and getattr(fc, "id", None) in resume_ids
                        and getattr(fc, "name", None) == "adk_request_credential"
                    ):
                        return True
            return False

        if _has_cred_call(sess):
            return True
        if len(sess.events or []) >= 25:
            full_sess = await self._session_adapter.adk_db_service.get_session(
                app_name=session_binding.adk_app_name,
                user_id=session_binding.adk_user_id,
                session_id=session_binding.adk_session_id,
            )
            if full_sess is not None and _has_cred_call(full_sess):
                return True
        return False


    async def resume_adk_invocation_stream(
        self,
        *,
        agent_model: AgentModel,
        session_binding: AdkSessionBindingModel,
        business_thread_id: str,
        run_id: str,
        adk_invocation_id: str,
        parent_run_id: Optional[str] = None,
        api_key: Optional[str] = None,
        api_base: Optional[str] = None,
        provider_credentials: Optional[
            dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]]
        ] = None,
        extra_tools: Optional[list[Any]] = None,
        extra_plugins: Optional[list[BasePlugin]] = None,
        include_agui_toolset: bool = True,
        abort_signal: Optional[asyncio.Event] = None,
    ) -> AsyncGenerator[BaseEvent, None]:
        """Resume an interrupted/crashed ADK workflow invocation directly via `Runner.run_async(..., invocation_id=...)`."""
        guarded_session_service: GuardedSessionServiceProxy = (
            self._session_adapter.build_guarded_proxy(session_binding)
        )
        tracker, combined_plugins = self._prepare_bridge_plugins(
            agent_model,
            extra_plugins=extra_plugins,
            emit_ui_widgets=False,
        )

        adk_app = self.build_resumable_adk_app(
            app_name=session_binding.adk_app_name,
            agent_model=agent_model,
            api_key=api_key,
            api_base=api_base,
            provider_credentials=provider_credentials,
            extra_tools=extra_tools,
            extra_plugins=combined_plugins,
            include_agui_toolset=include_agui_toolset,
        )
        tracker.root_agent_name = adk_app.root_agent.name
        run_config = self._build_adk_run_config(agent_model)
        agent_cfg = agent_model.config or {}

        async for evt in self._stream_runner_with_translator(
            adk_app=adk_app,
            guarded_session_service=guarded_session_service,
            adk_events_coro=lambda r: r.run_async(
                user_id=session_binding.adk_user_id,
                session_id=session_binding.adk_session_id,
                invocation_id=adk_invocation_id,
                new_message=None,
                run_config=run_config,
                abort_signal=abort_signal,
            ),
            business_thread_id=business_thread_id,
            run_id=run_id,
            parent_run_id=parent_run_id,
            predict_state=self._extract_predict_state(agent_model),
            tracker=tracker,
            session_binding=session_binding,
            emit_state_snapshots=True,
            emit_messages_snapshot=bool(agent_cfg.get("emit_messages_snapshot", False)),
            streaming_function_call_arguments=bool(
                agent_cfg.get("streaming_function_call_arguments", True)
            ),
            abort_signal=abort_signal,
        ):
            yield evt

    async def rewind_session_async(
        self,
        *,
        agent_model: AgentModel,
        session_binding: AdkSessionBindingModel,
        rewind_before_invocation_id: str,
        api_key: Optional[str] = None,
        api_base: Optional[str] = None,
    ) -> None:
        """Rewind an ADK session's state and artifacts before the given invocation using ADK `Runner.rewind_async`."""
        del agent_model, api_key, api_base
        guarded_session_service: GuardedSessionServiceProxy = (
            self._session_adapter.build_guarded_proxy(session_binding)
        )
        rewind_runner = Runner(
            app_name=session_binding.adk_app_name,
            agent=BaseAgent(name="rewind_stub"),
            session_service=guarded_session_service,
            artifact_service=self._artifact_service,
        )
        try:
            await rewind_runner.rewind_async(
                user_id=session_binding.adk_user_id,
                session_id=session_binding.adk_session_id,
                rewind_before_invocation_id=rewind_before_invocation_id,
            )
        finally:
            with CancelScope(shield=True):
                await rewind_runner.close()
