"""Direct ADK Runner streaming executor and `run_agui_stream` orchestration mixin."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Mapping
from contextlib import ExitStack, aclosing, suppress
import json
import logging
from typing import Any, Callable, Optional
import uuid

from ag_ui.core import (
    PROTOCOL_VERSION,
    ActivitySnapshotEvent,
    BaseEvent,
    CustomEvent,
    EventType,
    Interrupt,
    MessagesSnapshotEvent,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedEvent,
    RunFinishedInterruptOutcome,
    RunStartedEvent,
    StateDeltaEvent,
    StateSnapshotEvent,
    ToolCallResultEvent,
)
from ag_ui_adk import EventTranslator
from ag_ui_adk.a2ui_tool import A2UISubAgentTool
from ag_ui_adk.config import PredictStateMapping
from ag_ui_adk.event_translator import adk_events_to_messages
from anyio import CancelScope
from google.adk import Runner
from google.adk.agents import LlmAgent
from google.adk.apps import App
from google.adk.events import get_active_events
from google.adk.events._abort_events import is_abort_event
from google.adk.plugins import BasePlugin
from google.adk.sessions.base_session_service import GetSessionConfig
from google.adk.tools.agent_tool import AgentTool
from pydantic_core import to_jsonable_python

from saas_agent.agent_runtime.builtin_tools import MEDIA_RUN_CONTEXT
from saas_agent.agent_runtime.delegation import get_current_delegation_coordinator
from saas_agent.agent_runtime.plugins import (
    AguiProtocolBridgePlugin,
    SubagentEventTracker,
    UsageMeteringPlugin,
    bind_compaction_observer,
)
from saas_agent.agent_runtime.runner.a2ui_bridge import (
    A2uiStreamBridge,
    collect_resume_a2ui_events,
    prepare_a2ui_run_setup,
)
from saas_agent.agent_runtime.runner.event_helpers import (
    ProviderNativeStreamTracker,
    SaasEventTranslator,
    _WhitespaceMessageGuard,
    _build_interrupt_for_tool_call,
    _extract_adk_supplemental_agui_events,
    build_provider_native_progress_activity_content,
    build_state_delta_event,
    collect_lro_tool_names,
    build_state_snapshot_event,
    extract_ui_widget_events,
    is_internal_state_key,
    sanitize_adk_event_for_client_translation,
    sanitize_auth_config_for_client,
)
from saas_agent.agent_runtime.runner.recovery import _AGUIProtocolGateError
from saas_agent.agent_runtime.runner.tree_utils import (
    _collect_output_schema_agent_names,
    _replace_agui_toolsets_in_tree,
    close_node_external_resources,
)
from saas_agent.agent_runtime.session_adapter import (
    AppScopedSessionAdapter,
    GuardedSessionServiceProxy,
)
from saas_agent.config import Settings
from saas_agent.domain.models import AdkSessionBindingModel, AgentModel
from saas_agent.event_engine.sanitizer import filter_inbound_client_state

logger = logging.getLogger(__name__)


class _StreamExecutorMixin:
    """Drives single-track direct ADK `Runner.run_async` streaming with AG-UI translation."""

    _settings: Settings
    _session_adapter: AppScopedSessionAdapter
    _media_service: Any

    @staticmethod
    def _extract_ui_widget_events(adk_event: Any) -> list[CustomEvent]:
        return extract_ui_widget_events(adk_event)

    @staticmethod
    def _is_internal_state_key(key: str) -> bool:
        return is_internal_state_key(key)

    @staticmethod
    def _build_state_delta_event(state_delta: dict[str, Any]) -> Optional[StateDeltaEvent]:
        return build_state_delta_event(state_delta)

    @staticmethod
    def _build_state_snapshot_event(state_snapshot: dict[str, Any]) -> StateSnapshotEvent:
        return build_state_snapshot_event(state_snapshot)

    async def _stream_runner_with_translator(
        self,
        *,
        adk_app: App,
        guarded_session_service: GuardedSessionServiceProxy,
        adk_events_coro: Callable[[Runner], AsyncGenerator[Any, None]],
        business_thread_id: str,
        run_id: str,
        parent_run_id: Optional[str] = None,
        predict_state: Optional[list[PredictStateMapping]] = None,
        tracker: Optional[SubagentEventTracker] = None,
        session_binding: Optional[AdkSessionBindingModel] = None,
        emit_state_snapshots: bool = False,
        emit_messages_snapshot: bool = False,
        include_live_events: bool = False,
        live_architecture: Optional[str] = None,
        frontend_tools: Optional[list[Any]] = None,
        streaming_function_call_arguments: bool = False,
        on_finally: Optional[Callable[[], Any]] = None,
        a2ui_schema_manager: Optional[Any] = None,
        a2ui_mode: Optional[str] = None,
        a2ui_inference_format: Optional[str] = None,
        a2ui_client_capabilities: Optional[dict[str, Any]] = None,
        inject_a2ui_tool: Optional[A2UISubAgentTool] = None,
        initial_events: Optional[list[BaseEvent]] = None,
        abort_signal: Optional[asyncio.Event] = None,
        memory_enabled: Optional[bool] = None,
        clear_open_interrupts_on_complete: bool = False,
    ) -> AsyncGenerator[BaseEvent, None]:
        """Shared ADK Runner + official `EventTranslator` stream loop for all execution paths."""

        lease_stack = ExitStack()
        lease_stack.enter_context(self.acquire_blueprint_lease(adk_app.root_agent))

        proxy_queue: asyncio.Queue[BaseEvent] = asyncio.Queue()
        client_emitted_tool_call_ids: set[str] = set()
        long_running_tool_ids: set[str] = set()
        effective_root, created_proxies = _replace_agui_toolsets_in_tree(
            root_agent=adk_app.root_agent,
            frontend_tools=list(frontend_tools or []),
            event_queue=proxy_queue,
            predict_state=predict_state,
            long_running_tool_ids=long_running_tool_ids,
            a2ui_inference_format=a2ui_inference_format,
            inject_a2ui_tool=inject_a2ui_tool,
        )
        effective_app = (
            adk_app.model_copy(update={"root_agent": effective_root})
            if effective_root is not adk_app.root_agent
            else adk_app
        )

        if tracker is not None:
            tracker.bind_emitter(proxy_queue.put)

        runner = self.create_runner(
            app=effective_app,
            session_service=guarded_session_service,
        )
        client_tool_names = {
            getattr(t, "name", None)
            for t in (frontend_tools or [])
            if getattr(t, "name", None)
        }
        output_schema_names = _collect_output_schema_agent_names(effective_root)
        if (
            isinstance(effective_root, LlmAgent)
            and getattr(effective_root, "output_schema", None)
            and not getattr(effective_root, "sub_agents", None)
            and not any(
                isinstance(t, AgentTool)
                for t in (getattr(effective_root, "tools", None) or ())
            )
        ):
            # Standalone root LlmAgent with output_schema returns its JSON directly to the caller.
            output_schema_names.discard(effective_root.name)
        translator = SaasEventTranslator(
            predict_state=predict_state,
            client_emitted_tool_call_ids=client_emitted_tool_call_ids,
            client_tool_names=client_tool_names if created_proxies else None,
            is_resumable=True,
            streaming_function_call_arguments=streaming_function_call_arguments,
            output_schema_agent_names=output_schema_names or None,
            excluded_streaming_tool_names=collect_lro_tool_names(effective_root),
        )
        for proxy in created_proxies:
            proxy._translator_emitted_tool_call_ids = translator.emitted_tool_call_ids
            proxy._translator_lro_emitted_ids_by_name = translator.lro_emitted_ids_by_name
            proxy._emitted_tool_call_ids = client_emitted_tool_call_ids

        def _attr(ev: BaseEvent, active_sub_id: Optional[str] = None) -> BaseEvent:
            if tracker is None:
                return ev
            if ev.type == EventType.RUN_ERROR:
                tracker.clear_on_error()
                return ev
            return tracker.attribute_event(ev, active_subagent_id=active_sub_id)

        def _active_proxy_subagent_id() -> Optional[str]:
            if tracker is not None and tracker._open_invocations:
                return tracker._open_invocations[-1][2]
            return None

        yield RunStartedEvent(
            type=EventType.RUN_STARTED,
            thread_id=business_thread_id,
            run_id=run_id,
            parent_run_id=parent_run_id,
            protocol_version=PROTOCOL_VERSION,
        )
        for init_evt in initial_events or ():
            yield _attr(init_evt)

        observed_lro_calls: dict[str, tuple[str, str]] = {}
        answered_tool_calls: set[str] = set()
        emitted_ui_widget_ids: set[str] = set()
        observed_mcp_approvals: list[dict[str, Any]] = []
        pending_lro_id_remap: dict[str, str] = {}
        deferred_hitl_ends: list[tuple[BaseEvent, Optional[str]]] = []

        def _flush_deferred_ends_for(tc_id: Optional[str] = None) -> list[BaseEvent]:
            if not deferred_hitl_ends:
                return []
            ready: list[BaseEvent] = []
            remaining: list[tuple[BaseEvent, Optional[str]]] = []
            for evt_item, sub_id in deferred_hitl_ends:
                evt_tc_id = getattr(evt_item, "tool_call_id", None)
                if tc_id is None or evt_tc_id == tc_id:
                    ready.append(_attr(evt_item, sub_id))
                else:
                    remaining.append((evt_item, sub_id))
            deferred_hitl_ends[:] = remaining
            return ready
        terminal_adk_error: Optional[tuple[str, str]] = None
        ws_guard = _WhitespaceMessageGuard()
        a2ui_bridge = A2uiStreamBridge(
            settings=self._settings,
            schema_manager=a2ui_schema_manager,
            a2ui_mode=a2ui_mode,
            inference_format=a2ui_inference_format,
            client_capabilities=a2ui_client_capabilities,
        )
        native_stream_tracker = ProviderNativeStreamTracker()

        def _filter_text_event(ev: BaseEvent) -> list[BaseEvent]:
            stage1 = a2ui_bridge.filter_text_event(ev)
            out: list[BaseEvent] = []
            for s_ev in stage1:
                out.extend(ws_guard.process(s_ev))
            return out
        bridge_plugin = next(
            (
                p
                for p in (getattr(effective_app, "plugins", None) or ())
                if isinstance(p, AguiProtocolBridgePlugin)
            ),
            None,
        )
        usage_plugin = next(
            (
                p
                for p in (getattr(effective_app, "plugins", None) or ())
                if isinstance(p, UsageMeteringPlugin)
            ),
            None,
        )
        compaction_observer = lease_stack.enter_context(
            bind_compaction_observer(
                usage_totals=usage_plugin.totals if usage_plugin is not None else None,
                bridge_plugin=bridge_plugin,
                app_id=getattr(session_binding, "app_id", None),
                memory_service=self._memory_service,
                adk_app_name=getattr(session_binding, "adk_app_name", None),
                adk_user_id=getattr(session_binding, "adk_user_id", None),
                adk_session_id=getattr(session_binding, "adk_session_id", None),
                memory_enabled=bool(
                    memory_enabled
                    if memory_enabled is not None
                    else getattr(session_binding, "memory_enabled", False)
                ),
            )
        )
        heartbeat_interval = float(
            getattr(self._settings, "model_waiting_heartbeat_seconds", 2.0) or 0.0
        )
        def _bridge_native_progress_event(
            custom_evt: BaseEvent,
            *,
            agent_name: Optional[str],
            sub_id: Optional[str],
        ) -> Optional[ActivitySnapshotEvent]:
            if (
                custom_evt.type != EventType.CUSTOM
                or getattr(custom_evt, "name", None) != "provider_native_tool_progress"
                or not isinstance(getattr(custom_evt, "value", None), Mapping)
            ):
                return None
            payload = custom_evt.value
            if not native_stream_tracker.should_bridge_progress_activity(payload):
                return None
            act_content = build_provider_native_progress_activity_content(
                payload,
                agent_name=agent_name,
            )
            if act_content is None:
                return None
            if bridge_plugin is not None:
                return bridge_plugin.sync_provider_native_progress(
                    content=act_content,
                    subagent_run_id=sub_id,
                )
            msg_id = f"act_progress_{run_id}" + (f"_{sub_id}" if sub_id else "")
            kwargs: dict[str, Any] = {
                "type": EventType.ACTIVITY_SNAPSHOT,
                "message_id": msg_id,
                "activity_type": "PROGRESS",
                "content": act_content,
                "replace": True,
            }
            if sub_id is not None:
                kwargs["subagent_run_id"] = sub_id
            return ActivitySnapshotEvent(**kwargs)

        def _maybe_emit_a2ui_from_event(
            ev: BaseEvent, sub_id: Optional[str]
        ) -> list[BaseEvent]:
            return a2ui_bridge.maybe_emit_from_event(ev, sub_id, _attr)

        def _drain_proxy_events() -> list[BaseEvent]:
            drained: list[BaseEvent] = []
            if tracker is not None:
                for sb_evt in tracker.drain_sideband():
                    drained.append(_attr(sb_evt))
            while not proxy_queue.empty():
                pe = proxy_queue.get_nowait()
                sub_id = _active_proxy_subagent_id()
                if pe.type == EventType.TOOL_CALL_RESULT:
                    tc_id = getattr(pe, "tool_call_id", None)
                    if tc_id:
                        answered_tool_calls.add(tc_id)
                elif (
                    pe.type == EventType.CUSTOM
                    and getattr(pe, "name", None) == "adk_ui_widget"
                    and isinstance(getattr(pe, "value", None), Mapping)
                ):
                    raw_wid = pe.value.get("id")
                    if raw_wid is not None and str(raw_wid):
                        emitted_ui_widget_ids.add(str(raw_wid))
                elif (
                    pe.type == EventType.CUSTOM
                    and getattr(pe, "name", None) == "provider_native_tool_result"
                    and isinstance(getattr(pe, "value", None), dict)
                    and pe.value.get("tool_type") == "mcp_approval_request"
                ):
                    observed_mcp_approvals.append(dict(pe.value))
                drained.append(_attr(pe, sub_id))
                drained.extend(_maybe_emit_a2ui_from_event(pe, sub_id))
            return drained

        try:
            async with aclosing(adk_events_coro(runner)) as adk_events:
                adk_iter = adk_events.__aiter__()
                adk_task: Optional[asyncio.Task[Any]] = asyncio.create_task(
                    adk_iter.__anext__()
                )
                proxy_task: Optional[asyncio.Task[BaseEvent]] = asyncio.create_task(
                    proxy_queue.get()
                )
                try:
                    while adk_task is not None:
                        wait_set = {t for t in (adk_task, proxy_task) if t is not None}
                        wait_timeout = (
                            heartbeat_interval
                            if (
                                heartbeat_interval > 0
                                and bridge_plugin is not None
                                and bridge_plugin.has_active_llm_calls()
                            )
                            else None
                        )
                        done, _ = await asyncio.wait(
                            wait_set,
                            timeout=wait_timeout,
                            return_when=asyncio.FIRST_COMPLETED,
                        )

                        if not done:
                            if bridge_plugin is not None and heartbeat_interval > 0:
                                for hb_evt in bridge_plugin.drain_waiting_heartbeats(
                                    interval_seconds=heartbeat_interval
                                ):
                                    yield _attr(hb_evt, getattr(hb_evt, "subagent_run_id", None))
                            continue

                        if proxy_task is not None and proxy_task in done:
                            pq_evt = proxy_task.result()
                            proxy_task = None
                            pq_sub_id = _active_proxy_subagent_id()
                            if pq_evt.type == EventType.TOOL_CALL_RESULT:
                                tc_id = getattr(pq_evt, "tool_call_id", None)
                                if tc_id:
                                    answered_tool_calls.add(tc_id)
                            elif (
                                pq_evt.type == EventType.CUSTOM
                                and getattr(pq_evt, "name", None) == "provider_native_tool_result"
                                and isinstance(getattr(pq_evt, "value", None), dict)
                                and pq_evt.value.get("tool_type") == "mcp_approval_request"
                            ):
                                observed_mcp_approvals.append(dict(pq_evt.value))
                            yield _attr(pq_evt, pq_sub_id)
                            for extra_a2ui in _maybe_emit_a2ui_from_event(pq_evt, pq_sub_id):
                                yield extra_a2ui
                            for de in _drain_proxy_events():
                                yield de
                            proxy_task = asyncio.create_task(proxy_queue.get())

                        if adk_task in done:
                            try:
                                adk_event = adk_task.result()
                            except StopAsyncIteration:
                                adk_task = None
                                break
                            adk_task = asyncio.create_task(adk_iter.__anext__())

                            for de in _drain_proxy_events():
                                yield de

                            active_sub_id = (
                                tracker.resolve_for_adk_event(adk_event)
                                if tracker is not None
                                else None
                            )
                            is_partial_evt = bool(getattr(adk_event, "partial", False))
                            if not is_partial_evt:
                                evt_err_code = getattr(adk_event, "error_code", None)
                                evt_err_msg = getattr(adk_event, "error_message", None)
                                if evt_err_code is not None or evt_err_msg is not None:
                                    err_code_str = str(evt_err_code or "ADK_AGENT_ERROR")
                                    is_transient_live = include_live_events and err_code_str in {
                                        "UNAVAILABLE",
                                        "DEADLINE_EXCEEDED",
                                        "RESOURCE_EXHAUSTED",
                                        "UNKNOWN",
                                        "CASCADE_TURN_FAILED",
                                    }
                                    if not is_transient_live and not (
                                        err_code_str == "INVOCATION_ABORTED"
                                        and abort_signal is not None
                                        and abort_signal.is_set()
                                    ):
                                        terminal_adk_error = (
                                            err_code_str,
                                            str(
                                                evt_err_msg
                                                or f"ADK agent returned error: {err_code_str}"
                                            ),
                                        )
                                else:
                                    evt_content = getattr(adk_event, "content", None)
                                    has_meaningful_content = any(
                                        (
                                            (getattr(p, "text", None) and not getattr(p, "thought", False))
                                            or getattr(p, "function_call", None) is not None
                                            or (include_live_events and getattr(p, "inline_data", None) is not None)
                                        )
                                        for p in (getattr(evt_content, "parts", None) or ())
                                    )
                                    has_live_turn_activity = include_live_events and (
                                        getattr(adk_event, "input_transcription", None) is not None
                                        or getattr(adk_event, "output_transcription", None) is not None
                                        or getattr(adk_event, "turn_complete", None) is True
                                    )
                                    if has_meaningful_content or has_live_turn_activity:
                                        terminal_adk_error = None
                            lro_ids = set(getattr(adk_event, "long_running_tool_ids", None) or ())
                            has_lro_call = False
                            if (
                                lro_ids
                                and getattr(adk_event, "content", None)
                                and getattr(adk_event.content, "parts", None)
                            ):
                                for part in adk_event.content.parts:
                                    fc = getattr(part, "function_call", None)
                                    fc_id = getattr(fc, "id", None) if fc else None
                                    fc_name = getattr(fc, "name", None) if fc else None
                                    if fc_id and fc_id in lro_ids:
                                        has_lro_call = True
                                        # Frontend tools (`AGUIToolset` / `ClientProxyTool`) are client-executed
                                        # and end the turn with `outcome=None`, not an interrupt outcome.
                                        if (
                                            fc_name
                                            and fc_name not in client_tool_names
                                            and fc_name not in ("adk_request_confirmation", "confirm_changes")
                                        ):
                                            raw_fc_args = getattr(fc, "args", None)
                                            if raw_fc_args is not None:
                                                if fc_name == "adk_request_credential" and isinstance(raw_fc_args, dict):
                                                    safe_fc_args = dict(raw_fc_args)
                                                    for auth_key in ("authConfig", "auth_config"):
                                                        if auth_key in safe_fc_args:
                                                            safe_fc_args[auth_key] = sanitize_auth_config_for_client(
                                                                safe_fc_args[auth_key]
                                                            )
                                                    raw_args = json.dumps(safe_fc_args, ensure_ascii=False)
                                                else:
                                                    raw_args = json.dumps(raw_fc_args, ensure_ascii=False)
                                            else:
                                                raw_args = ""
                                            observed_lro_calls[fc_id] = (fc_name, raw_args)

                            if has_lro_call:
                                if hasattr(translator, "_close_reasoning_stream"):
                                    async for r_close in translator._close_reasoning_stream():
                                        yield _attr(r_close, active_sub_id)
                                async for ag_ui_event in translator.translate_text_only(
                                    adk_event,
                                    business_thread_id,
                                    run_id,
                                ):
                                    for filtered_evt in _filter_text_event(ag_ui_event):
                                        yield _attr(filtered_evt, active_sub_id)
                                async for close_event in translator.force_close_streaming_message():
                                    for filtered_evt in _filter_text_event(close_event):
                                        yield _attr(filtered_evt, active_sub_id)
                                # Emit thought signatures on LRO tool calls if translator supports it.
                                if hasattr(translator, "_translate_function_call_signatures"):
                                    ev_parts = getattr(getattr(adk_event, "content", None), "parts", None) or ()
                                    async for sig_evt in translator._translate_function_call_signatures(ev_parts):
                                        yield _attr(sig_evt, active_sub_id)
                                # Translate parallel non-LRO function calls so they are not dropped.
                                non_lro_fc_parts = [
                                    p
                                    for p in (getattr(getattr(adk_event, "content", None), "parts", None) or ())
                                    if getattr(p, "function_call", None) is not None
                                    and not (
                                        getattr(p.function_call, "id", None)
                                        and getattr(p.function_call, "id", None) in lro_ids
                                    )
                                ]
                                if non_lro_fc_parts and hasattr(adk_event, "model_copy"):
                                    non_lro_content = adk_event.content.model_copy(
                                        update={"parts": non_lro_fc_parts}
                                    )
                                    non_lro_ev = adk_event.model_copy(
                                        update={
                                            "content": non_lro_content,
                                            "long_running_tool_ids": set(),
                                        }
                                    )
                                    async for non_lro_agui in translator.translate(
                                        non_lro_ev,
                                        business_thread_id,
                                        run_id,
                                    ):
                                        if non_lro_agui.type in (
                                            EventType.TOOL_CALL_START,
                                            EventType.TOOL_CALL_ARGS,
                                            EventType.TOOL_CALL_END,
                                            EventType.TOOL_CALL_RESULT,
                                        ):
                                            yield _attr(non_lro_agui, active_sub_id)
                                async for lro_event in translator.translate_lro_function_calls(
                                    sanitize_adk_event_for_client_translation(adk_event)
                                ):
                                    if (
                                        lro_event.type == EventType.TOOL_CALL_END
                                        and getattr(lro_event, "tool_call_id", None) in observed_lro_calls
                                    ):
                                        deferred_hitl_ends.append((lro_event, active_sub_id))
                                    else:
                                        yield _attr(lro_event, active_sub_id)
                                # Capture LRO ID remapping when partial emitted IDs differ from persisted ADK IDs.
                                if not getattr(adk_event, "partial", False):
                                    consumed_idx: dict[str, int] = {}
                                    for part in getattr(getattr(adk_event, "content", None), "parts", None) or ():
                                        fc = getattr(part, "function_call", None)
                                        final_id = getattr(fc, "id", None) if fc else None
                                        fc_name = getattr(fc, "name", None) if fc else None
                                        if final_id and fc_name:
                                            emitted_ids = translator.lro_emitted_ids_by_name.get(fc_name, [])
                                            idx = consumed_idx.get(fc_name, 0)
                                            if idx < len(emitted_ids):
                                                consumed_idx[fc_name] = idx + 1
                                                if emitted_ids[idx] != final_id:
                                                    pending_lro_id_remap[emitted_ids[idx]] = final_id
                                actions = getattr(adk_event, "actions", None)
                                state_delta = getattr(actions, "state_delta", None) if actions else None
                                if isinstance(state_delta, dict) and state_delta:
                                    delta_evt = self._build_state_delta_event(state_delta)
                                    if delta_evt is not None:
                                        yield _attr(delta_evt, active_sub_id)
                            else:
                                async for ag_ui_event in translator.translate(
                                    adk_event,
                                    business_thread_id,
                                    run_id,
                                ):
                                    if ag_ui_event.type == EventType.TOOL_CALL_RESULT:
                                        tc_id = getattr(ag_ui_event, "tool_call_id", None)
                                        if tc_id:
                                            answered_tool_calls.add(tc_id)
                                    for filtered_evt in _filter_text_event(ag_ui_event):
                                        yield _attr(filtered_evt, active_sub_id)
                                    for extra_a2ui in _maybe_emit_a2ui_from_event(
                                        ag_ui_event, active_sub_id
                                    ):
                                        yield extra_a2ui
                                # Handle LRO FunctionResponses that carry A2UI progress cards or synchronous failures
                                if (
                                    not getattr(adk_event, "partial", False)
                                    and hasattr(adk_event, "get_function_responses")
                                ):
                                    for fr in adk_event.get_function_responses() or ():
                                        fr_id = getattr(fr, "id", None)
                                        fr_resp = getattr(fr, "response", None)
                                        if not fr_id:
                                            continue
                                        mapped_fr_id = translator._confirmed_to_streaming_id.get(
                                            fr_id, fr_id
                                        )
                                        is_lro_fr = (
                                            fr_id in translator.long_running_tool_ids
                                            or mapped_fr_id in translator.long_running_tool_ids
                                        )
                                        if is_lro_fr:
                                            is_aborted_fr = bool(is_abort_event(adk_event))
                                            has_err_dict = (
                                                isinstance(fr_resp, dict)
                                                and (
                                                    fr_resp.get("status") in ("failed", "error", "completed")
                                                    or "error" in fr_resp
                                                )
                                            )
                                            if is_aborted_fr or has_err_dict:
                                                answered_tool_calls.add(fr_id)
                                                answered_tool_calls.add(mapped_fr_id)
                                            if isinstance(fr_resp, dict):
                                                for snap_evt in a2ui_bridge.maybe_emit_from_lro_function_response(
                                                    mapped_fr_id=mapped_fr_id,
                                                    fr_resp=fr_resp,
                                                    sub_id=active_sub_id,
                                                    attr_fn=_attr,
                                                ):
                                                    yield snap_evt
                                                if not is_aborted_fr and fr_resp.get("status") in ("failed", "error", "completed"):
                                                    for ready_end in _flush_deferred_ends_for(mapped_fr_id):
                                                        yield ready_end
                                                    tc_res = ToolCallResultEvent(
                                                        message_id=str(uuid.uuid4()),
                                                        type=EventType.TOOL_CALL_RESULT,
                                                        tool_call_id=mapped_fr_id,
                                                        content=json.dumps(
                                                            to_jsonable_python(fr_resp),
                                                            ensure_ascii=False,
                                                        ),
                                                    )
                                                    yield _attr(tc_res, active_sub_id)
                            for snap_evt in a2ui_bridge.extract_inline_surface_events(
                                adk_event=adk_event,
                                run_id=run_id,
                                sub_id=active_sub_id,
                                attr_fn=_attr,
                            ):
                                yield snap_evt
                            for pe_out in _drain_proxy_events():
                                yield pe_out
                            for widget_evt in self._extract_ui_widget_events(adk_event):
                                raw_wid = (
                                    widget_evt.value.get("id")
                                    if isinstance(getattr(widget_evt, "value", None), Mapping)
                                    else None
                                )
                                wid = str(raw_wid) if raw_wid is not None and str(raw_wid) else None
                                if wid is not None and wid in emitted_ui_widget_ids:
                                    continue
                                if wid is not None:
                                    emitted_ui_widget_ids.add(wid)
                                yield _attr(widget_evt, active_sub_id)
                            evt_author = getattr(adk_event, "author", None)
                            for gem_evt in native_stream_tracker.extract_partial_gemini_progress(
                                adk_event
                            ):
                                yield _attr(gem_evt, active_sub_id)
                                progress_act = _bridge_native_progress_event(
                                    gem_evt,
                                    agent_name=evt_author,
                                    sub_id=active_sub_id,
                                )
                                if progress_act is not None:
                                    yield _attr(progress_act, active_sub_id)
                            for sup_evt in _extract_adk_supplemental_agui_events(
                                adk_event,
                                include_live_events=include_live_events,
                                live_architecture=live_architecture,
                                subagent_run_id=active_sub_id,
                            ):
                                if (
                                    sup_evt.type == EventType.CUSTOM
                                    and getattr(sup_evt, "name", None) == "provider_native_tool_result"
                                    and isinstance(getattr(sup_evt, "value", None), dict)
                                    and sup_evt.value.get("tool_type") == "mcp_approval_request"
                                ):
                                    observed_mcp_approvals.append(dict(sup_evt.value))
                                yield _attr(sup_evt, active_sub_id)
                                progress_act = _bridge_native_progress_event(
                                    sup_evt,
                                    agent_name=evt_author,
                                    sub_id=active_sub_id,
                                )
                                if progress_act is not None:
                                    yield _attr(progress_act, active_sub_id)
                            if not is_partial_evt:
                                native_stream_tracker.on_non_partial_event(adk_event)
                finally:
                    for pending in (adk_task, proxy_task):
                        if pending is not None and not pending.done():
                            pending.cancel()
                            with suppress(asyncio.CancelledError, StopAsyncIteration, Exception):
                                await pending

            for de in _drain_proxy_events():
                yield de

            for confirm_evt in translator.get_and_clear_deferred_confirm_events():
                yield _attr(confirm_evt)
            async for tc_end_evt in translator.flush_open_streaming_tool_calls():
                yield _attr(tc_end_evt)
            if hasattr(translator, "_close_reasoning_stream"):
                async for r_close in translator._close_reasoning_stream():
                    yield _attr(r_close)
            async for close_event in translator.force_close_streaming_message():
                for filtered_evt in _filter_text_event(close_event):
                    yield _attr(filtered_evt)
            ws_guard.clear_pending()

            if abort_signal is not None and abort_signal.is_set():
                for ready_end in _flush_deferred_ends_for():
                    yield ready_end
                if tracker is not None:
                    for sub_fin in tracker.flush_open_subagents(suspended=False):
                        yield sub_fin
                return

            suppressed_dlg_ids = set(
                getattr(
                    get_current_delegation_coordinator(),
                    "suppressed_interrupt_ids",
                    None,
                )
                or ()
            )
            interrupts: list[Interrupt] = [
                intr
                for intr in translator.pending_interrupts
                if getattr(intr, "id", None) not in suppressed_dlg_ids
            ]
            existing_int_ids = {i.id for i in interrupts}
            for tc_id, (tc_name, raw_args) in observed_lro_calls.items():
                if (
                    tc_id not in answered_tool_calls
                    and tc_id not in existing_int_ids
                    and tc_id not in suppressed_dlg_ids
                ):
                    interrupts.append(_build_interrupt_for_tool_call(tc_id, tc_name, raw_args))

            if not interrupts and observed_mcp_approvals:
                interrupts = [
                    Interrupt(
                        id=str(req.get("approval_request_id") or f"mcpr_{idx}"),
                        reason="mcp_approval",
                        message=(
                            f"Approval required for remote MCP tool "
                            f"'{req.get('server_label')}.{req.get('name')}'"
                        ),
                        metadata=req,
                    )
                    for idx, req in enumerate(observed_mcp_approvals)
                ]

            if terminal_adk_error is not None and not interrupts:
                for ready_end in _flush_deferred_ends_for():
                    yield ready_end
                if tracker is not None:
                    for sub_fin in tracker.flush_open_subagents(suspended=False):
                        yield sub_fin
                yield RunErrorEvent(
                    type=EventType.RUN_ERROR,
                    code=terminal_adk_error[0],
                    message=terminal_adk_error[1],
                )
                return

            if tracker is not None:
                for sub_fin in tracker.flush_open_subagents(suspended=bool(interrupts)):
                    yield sub_fin

            if (
                pending_lro_id_remap
                or interrupts
                or (clear_open_interrupts_on_complete and not interrupts)
            ) and session_binding is not None:
                from google.adk.events.event import Event as ADKEvent
                from google.adk.events.event_actions import EventActions

                remap_sess = await guarded_session_service.get_session(
                    app_name=session_binding.adk_app_name,
                    user_id=session_binding.adk_user_id,
                    session_id=session_binding.adk_session_id,
                    config=GetSessionConfig(num_recent_events=0),
                )
                if remap_sess is not None:
                    post_delta: dict[str, Any] = {}
                    if pending_lro_id_remap:
                        post_delta["_ag_ui_lro_id_remap"] = {
                            **dict((remap_sess.state or {}).get("_ag_ui_lro_id_remap") or {}),
                            **pending_lro_id_remap,
                        }
                    if interrupts:
                        post_delta["_ag_ui_open_interrupts"] = {
                            str(i.id): str(
                                (i.metadata or {}).get("toolName") or i.reason or "unknown"
                            )
                            for i in interrupts
                            if getattr(i, "id", None)
                        }
                    elif clear_open_interrupts_on_complete and (remap_sess.state or {}).get("_ag_ui_open_interrupts"):
                        post_delta["_ag_ui_open_interrupts"] = {}
                    if post_delta:
                        await guarded_session_service.append_event(
                            remap_sess,
                            ADKEvent(
                                invocation_id=f"state_update_{uuid.uuid4().hex[:8]}",
                                author="user",
                                actions=EventActions(state_delta=post_delta),
                            ),
                        )

            for ready_end in _flush_deferred_ends_for():
                yield ready_end

            accumulated_predict_state: dict[str, Any] = {}
            for proxy in created_proxies:
                accumulated_predict_state.update(proxy.get_accumulated_predict_state())

            if emit_state_snapshots and session_binding is not None:
                snap_cfg = (
                    None
                    if emit_messages_snapshot
                    else GetSessionConfig(num_recent_events=0)
                )
                sess = await guarded_session_service.get_session(
                    app_name=session_binding.adk_app_name,
                    user_id=session_binding.adk_user_id,
                    session_id=session_binding.adk_session_id,
                    config=snap_cfg,
                )
                if sess is not None:
                    base_state = dict(getattr(sess, "state", None) or {})
                    if accumulated_predict_state:
                        base_state.update(accumulated_predict_state)
                    if base_state:
                        yield self._build_state_snapshot_event(base_state)
                    if emit_messages_snapshot and getattr(sess, "events", None):
                        active_events = list(get_active_events(list(sess.events)))
                        msgs = adk_events_to_messages(active_events)
                        if msgs:
                            yield MessagesSnapshotEvent(
                                type=EventType.MESSAGES_SNAPSHOT,
                                messages=msgs,
                            )
            elif accumulated_predict_state:
                yield self._build_state_snapshot_event(accumulated_predict_state)

            outcome = (
                RunFinishedInterruptOutcome(
                    type="interrupt",
                    interrupts=interrupts,
                )
                if interrupts
                else None
            )
            yield RunFinishedEvent(
                type=EventType.RUN_FINISHED,
                thread_id=business_thread_id,
                run_id=run_id,
                outcome=outcome,
            )
        except Exception:
            if tracker is not None:
                tracker.clear_on_error()
            raise
        finally:
            try:
                if on_finally is not None:
                    on_finally()
                with CancelScope(shield=True):
                    await compaction_observer.drain_pending_tasks()
                    await self.close_runner(runner, effective_app)
                    if id(adk_app.root_agent) not in getattr(self, "_entry_by_node_id", {}):
                        await close_node_external_resources(effective_app.root_agent)
            finally:
                lease_stack.close()

    async def run_agui_stream(
        self,
        *,
        agent_model: AgentModel,
        session_binding: AdkSessionBindingModel,
        run_input: RunAgentInput,
        api_key: Optional[str] = None,
        api_base: Optional[str] = None,
        provider_credentials: Optional[
            dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]]
        ] = None,
        extra_tools: Optional[list[Any]] = None,
        extra_plugins: Optional[list[BasePlugin]] = None,
        credential_resume_invocation_id: Optional[str] = None,
        abort_signal: Optional[asyncio.Event] = None,
        system_state: Optional[dict[str, Any]] = None,
    ) -> AsyncGenerator[BaseEvent, None]:
        """Execute an ADK Run via `ADKAgent.from_app` with `ResumabilityConfig(is_resumable=True)`."""
        guarded_session_service: GuardedSessionServiceProxy = (
            self._session_adapter.build_guarded_proxy(session_binding)
        )
        is_credential_resume = credential_resume_invocation_id is not None or (
            bool(getattr(run_input, "resume", None))
            and isinstance(run_input.forwarded_props, dict)
            and run_input.forwarded_props.get("resume_reason") == "credential"
        )
        if not is_credential_resume and getattr(run_input, "resume", None):
            is_credential_resume = await self._detect_credential_resume_from_session(
                session_binding, run_input
            )

        ctx_items = [
            {"description": c.description, "value": c.value}
            for c in (run_input.context or [])
        ]
        tracker, combined_plugins = self._prepare_bridge_plugins(
            agent_model,
            extra_plugins=extra_plugins,
            emit_ui_widgets=not is_credential_resume,
            extra_context=ctx_items,
        )

        adk_app = self.build_resumable_adk_app(
            app_name=session_binding.adk_app_name,
            agent_model=agent_model,
            api_key=api_key,
            api_base=api_base,
            provider_credentials=provider_credentials,
            extra_tools=extra_tools,
            extra_plugins=combined_plugins,
            include_agui_toolset=not is_credential_resume,
        )
        tracker.root_agent_name = adk_app.root_agent.name

        # Direct Runner path for `adk_request_credential` resume so `_AuthLlmRequestProcessor`
        # sees the credential FunctionResponse as the last user event without empty placeholder.
        if is_credential_resume:
            inv_id = credential_resume_invocation_id or (
                await self.extract_latest_invocation_id(session_binding)
            )
            async for evt in self._run_credential_resume_direct(
                adk_app=adk_app,
                guarded_session_service=guarded_session_service,
                agent_model=agent_model,
                session_binding=session_binding,
                run_input=run_input,
                adk_invocation_id=inv_id,
                tracker=tracker,
                abort_signal=abort_signal,
                system_state=system_state,
            ):
                yield evt
            return

        agent_cfg = agent_model.config or {}
        allowed_user_keys = self.resolve_allowed_scoped_state_keys(agent_cfg)
        raw_state = dict(run_input.state) if isinstance(run_input.state, dict) else {}
        filtered_state = filter_inbound_client_state(
            raw_state,
            allowed_user_keys=allowed_user_keys,
        )

        try:
            new_message, target_invocation_id, state_delta = (
                await self._prepare_direct_run_invocation(
                    guarded_session_service=guarded_session_service,
                    session_binding=session_binding,
                    run_input=run_input,
                    filtered_state=filtered_state,
                )
            )
        except _AGUIProtocolGateError as gate_err:
            await self.close_app_plugins(adk_app)
            yield RunErrorEvent(
                type=EventType.RUN_ERROR,
                message=gate_err.message,
                code=gate_err.code,
            )
            return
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

        a2ui_setup = prepare_a2ui_run_setup(
            agent_cfg=agent_cfg,
            run_input=run_input,
            root_agent=adk_app.root_agent,
            settings=self._settings,
        )
        a2ui_schema_manager = a2ui_setup.schema_manager
        a2ui_mode = a2ui_setup.mode
        a2ui_inference_format = a2ui_setup.inference_format
        a2ui_caps = a2ui_setup.client_capabilities
        server_identity_state: dict[str, Any] = {
            "system:app_id": str(session_binding.app_id),
            "system:user_id": str(session_binding.user_id),
        }
        if system_state:
            for sk, sv in system_state.items():
                sk_str = str(sk)
                if sk_str.startswith("system:") and sv is not None:
                    server_identity_state[sk_str] = sv
        if a2ui_caps:
            server_identity_state["system:a2ui_client_capabilities"] = a2ui_caps
        state_delta = {
            **dict(state_delta or {}),
            **server_identity_state,
        }
        frontend_tools_list = a2ui_setup.frontend_tools
        inject_a2ui_tool = a2ui_setup.inject_a2ui_tool

        media_ctx_token = MEDIA_RUN_CONTEXT.set(
            {
                "media_service": self._media_service,
                "app_id": session_binding.app_id,
                "user_id": session_binding.user_id,
                "conversation_id": session_binding.conversation_id,
                "agent_id": agent_model.id,
                "run_id": run_input.run_id,
            }
        )
        try:
            resume_a2ui_events = collect_resume_a2ui_events(
                run_input=run_input,
                a2ui_setup=a2ui_setup,
                settings=self._settings,
            )

            async for evt in self._stream_runner_with_translator(
                adk_app=adk_app,
                guarded_session_service=guarded_session_service,
                adk_events_coro=lambda r: r.run_async(
                    user_id=session_binding.adk_user_id,
                    session_id=session_binding.adk_session_id,
                    invocation_id=target_invocation_id,
                    new_message=new_message,
                    state_delta=state_delta,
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
                frontend_tools=frontend_tools_list,
                streaming_function_call_arguments=bool(
                    agent_cfg.get("streaming_function_call_arguments", True)
                ),
                a2ui_schema_manager=a2ui_schema_manager,
                a2ui_mode=a2ui_mode,
                a2ui_inference_format=a2ui_inference_format,
                a2ui_client_capabilities=a2ui_caps,
                inject_a2ui_tool=inject_a2ui_tool,
                initial_events=resume_a2ui_events or None,
                abort_signal=abort_signal,
                memory_enabled=bool(getattr(agent_model, "memory_enabled", False)),
            ):
                yield evt
        finally:
            MEDIA_RUN_CONTEXT.reset(media_ctx_token)
