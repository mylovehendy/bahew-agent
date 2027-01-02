"""A2UI setup, resume snapshot collection, and streaming bridge helpers."""

from __future__ import annotations

import copy
from dataclasses import dataclass
import logging
from typing import Any, Callable, Optional
import uuid

from ag_ui.core import ActivitySnapshotEvent, BaseEvent, EventType, RunAgentInput
from ag_ui_adk.a2ui_tool import (
    A2UISubAgentTool,
    GENERATE_A2UI_TOOL_NAME,
    RENDER_A2UI_TOOL_NAME,
)
from google.adk.agents import LlmAgent

from saas_agent.config import Settings

logger = logging.getLogger(__name__)


@dataclass
class A2uiRunSetup:
    """Resolved per-run A2UI configuration and optional injected sub-agent tool."""

    schema_manager: Optional[Any]
    mode: Optional[str]
    inference_format: str
    client_capabilities: Optional[dict[str, Any]]
    frontend_tools: list[Any]
    inject_a2ui_tool: Optional[A2UISubAgentTool]


def prepare_a2ui_run_setup(
    *,
    agent_cfg: dict[str, Any],
    run_input: RunAgentInput,
    root_agent: Any,
    settings: Settings,
) -> A2uiRunSetup:
    """Resolve A2UI schema manager, mode, capabilities, and optional `injectA2UITool` override."""
    from saas_agent.agent_runtime.a2ui_service import (
        SaasA2uiSchemaManager,
        build_a2ui_schema_manager_from_cfg,
        build_a2ui_subagent_tool,
        extract_a2ui_capabilities_from_agui_input,
        resolve_run_a2ui_inference_format,
    )

    a2ui_cfg = agent_cfg.get("a2ui") if isinstance(agent_cfg.get("a2ui"), dict) else None
    a2ui_schema_manager = build_a2ui_schema_manager_from_cfg(
        a2ui_cfg, settings=settings
    )
    a2ui_mode = (
        str(a2ui_cfg.get("mode") or "tool").strip().lower()
        if a2ui_cfg and a2ui_cfg.get("enabled")
        else None
    )
    a2ui_inference_format = resolve_run_a2ui_inference_format(
        run_input, a2ui_cfg, settings=settings
    )
    a2ui_caps = extract_a2ui_capabilities_from_agui_input(run_input)

    frontend_tools_list = list(run_input.tools or [])
    inject_a2ui_tool: Optional[A2UISubAgentTool] = None
    forwarded = run_input.forwarded_props if isinstance(run_input.forwarded_props, dict) else {}
    inject_flag = forwarded.get("injectA2UITool")
    explicitly_disabled = isinstance(a2ui_cfg, dict) and a2ui_cfg.get("enabled") is False
    if inject_flag and not explicitly_disabled:
        render_drop_name = (
            inject_flag if isinstance(inject_flag, str) else RENDER_A2UI_TOOL_NAME
        )
        frontend_tools_list = [
            t for t in frontend_tools_list if getattr(t, "name", None) != render_drop_name
        ]
        if isinstance(root_agent, LlmAgent) and not any(
            getattr(t, "name", None) == GENERATE_A2UI_TOOL_NAME
            for t in (getattr(root_agent, "tools", None) or ())
        ):
            if a2ui_schema_manager is None:
                a2ui_schema_manager = SaasA2uiSchemaManager(
                    catalog="universal",
                    protocol_version=settings.a2ui_default_protocol_version,
                    inference_format=a2ui_inference_format,
                    settings=settings,
                )
            inject_kwargs: dict[str, Any] = {
                "model": root_agent.canonical_model,
                "schema_manager": a2ui_schema_manager,
            }
            if isinstance(a2ui_cfg, dict):
                for key in (
                    "role_description",
                    "workflow_description",
                    "ui_description",
                    "guidelines",
                    "max_attempts",
                    "attempt_timeout_seconds",
                    "total_timeout_seconds",
                    "max_calls_per_run",
                    "min_remaining_run_seconds",
                    "subagent_max_tokens",
                ):
                    if a2ui_cfg.get(key) is not None:
                        inject_kwargs[key] = a2ui_cfg[key]
            inject_a2ui_tool = build_a2ui_subagent_tool(**inject_kwargs)
            a2ui_mode = a2ui_mode or "tool"

    return A2uiRunSetup(
        schema_manager=a2ui_schema_manager,
        mode=a2ui_mode,
        inference_format=a2ui_inference_format,
        client_capabilities=a2ui_caps,
        frontend_tools=frontend_tools_list,
        inject_a2ui_tool=inject_a2ui_tool,
    )


def collect_resume_a2ui_events(
    *,
    run_input: RunAgentInput,
    a2ui_setup: A2uiRunSetup,
    settings: Settings,
) -> list[BaseEvent]:
    """Validate and convert any A2UI operations embedded in `RunAgentInput.resume` payloads."""
    from saas_agent.agent_runtime.a2ui_service import (
        build_a2ui_surface_snapshot_event,
        extract_a2ui_operations_from_payload,
        get_builtin_catalog,
        validate_a2ui_operations,
    )

    resume_a2ui_events: list[BaseEvent] = []
    for entry in getattr(run_input, "resume", None) or ():
        entry_payload = getattr(entry, "payload", None)
        ops = extract_a2ui_operations_from_payload(entry_payload)
        if ops:
            catalogs = (
                a2ui_setup.schema_manager.resolve_active_catalogs(
                    a2ui_setup.client_capabilities
                )
                if a2ui_setup.schema_manager is not None
                else [
                    get_builtin_catalog(
                        "universal", settings.a2ui_default_protocol_version
                    )
                ]
            )
            if validate_a2ui_operations(ops, catalogs=catalogs)["valid"]:
                int_id = str(getattr(entry, "interrupt_id", None) or uuid.uuid4().hex[:8])
                resume_a2ui_events.append(
                    build_a2ui_surface_snapshot_event(
                        message_id=f"a2ui-surface-resume-{int_id}",
                        operations=ops,
                    )
                )
    return resume_a2ui_events


class A2uiStreamBridge:
    """Encapsulates per-stream A2UI tag filtering, validation, and snapshot deduplication."""

    def __init__(
        self,
        *,
        settings: Settings,
        schema_manager: Optional[Any] = None,
        a2ui_mode: Optional[str] = None,
        inference_format: Optional[str] = None,
        client_capabilities: Optional[dict[str, Any]] = None,
    ) -> None:
        from saas_agent.agent_runtime.a2ui_service import (
            A2UI_ACTIVITY_TYPE,
            A2uiStreamTagFilter,
            build_a2ui_surface_snapshot_event,
            extract_a2ui_operations_from_payload,
            get_builtin_catalog,
            group_a2ui_messages_by_surface,
            parse_a2ui_response_parts,
            validate_a2ui_operations,
        )

        self._activity_type = A2UI_ACTIVITY_TYPE
        self._build_snapshot = build_a2ui_surface_snapshot_event
        self._extract_ops = extract_a2ui_operations_from_payload
        self._group_by_surface = group_a2ui_messages_by_surface
        self._parse_parts = parse_a2ui_response_parts
        self._validate_ops = validate_a2ui_operations

        self.schema_manager = schema_manager
        self.a2ui_mode = a2ui_mode
        self.inference_format = inference_format
        self.tag_filter = (
            A2uiStreamTagFilter() if a2ui_mode in ("prompt", "hybrid") else None
        )
        self.emitted_snapshots: dict[str, Any] = {}
        self.active_catalogs = (
            schema_manager.resolve_active_catalogs(client_capabilities)
            if schema_manager is not None
            else [get_builtin_catalog("universal", settings.a2ui_default_protocol_version)]
        )

    def filter_text_event(self, ev: BaseEvent) -> list[BaseEvent]:
        return self.tag_filter.process(ev) if self.tag_filter is not None else [ev]

    def maybe_emit_from_event(
        self,
        ev: BaseEvent,
        sub_id: Optional[str],
        attr_fn: Callable[[BaseEvent, Optional[str]], BaseEvent],
    ) -> list[BaseEvent]:
        if (
            isinstance(ev, ActivitySnapshotEvent)
            and getattr(ev, "activity_type", None) == self._activity_type
        ):
            self.emitted_snapshots[ev.message_id] = copy.deepcopy(ev.content)
            return []
        if ev.type == EventType.TOOL_CALL_RESULT:
            ops = self._extract_ops(getattr(ev, "content", None))
            if ops:
                validation = self._validate_ops(
                    ops, catalogs=self.active_catalogs
                )
                if not validation["valid"]:
                    logger.warning(
                        "A2UI tool result operations failed validation: %s",
                        validation["errors"],
                    )
                    return []
                tc_id = getattr(ev, "tool_call_id", None) or uuid.uuid4().hex[:8]
                msg_id = f"a2ui-surface-{tc_id}"
                snap = self._build_snapshot(message_id=msg_id, operations=ops)
                if self.emitted_snapshots.get(msg_id) != snap.content:
                    self.emitted_snapshots[msg_id] = copy.deepcopy(snap.content)
                    return [attr_fn(snap, sub_id)]
        return []

    def maybe_emit_from_lro_function_response(
        self,
        *,
        mapped_fr_id: str,
        fr_resp: dict[str, Any],
        sub_id: Optional[str],
        attr_fn: Callable[[BaseEvent, Optional[str]], BaseEvent],
    ) -> list[BaseEvent]:
        ops = self._extract_ops(fr_resp)
        if not ops:
            return []
        validation = self._validate_ops(ops, catalogs=self.active_catalogs)
        if not validation["valid"]:
            return []
        msg_id = f"a2ui-surface-{mapped_fr_id}"
        snap = self._build_snapshot(message_id=msg_id, operations=ops)
        if self.emitted_snapshots.get(msg_id) != snap.content:
            self.emitted_snapshots[msg_id] = copy.deepcopy(snap.content)
            return [attr_fn(snap, sub_id)]
        return []

    def extract_inline_surface_events(
        self,
        *,
        adk_event: Any,
        run_id: str,
        sub_id: Optional[str],
        attr_fn: Callable[[BaseEvent, Optional[str]], BaseEvent],
    ) -> list[BaseEvent]:
        if (
            self.a2ui_mode not in ("prompt", "hybrid")
            or getattr(adk_event, "partial", False)
            or not getattr(adk_event, "content", None)
        ):
            return []
        raw_text = "".join(
            str(getattr(p, "text", ""))
            for p in (getattr(adk_event.content, "parts", None) or ())
            if getattr(p, "text", None) and not getattr(p, "thought", False)
        )
        if not raw_text.strip():
            return []
        default_surface_id = (
            self.schema_manager.default_surface_id
            if self.schema_manager is not None
            else "main"
        )
        _texts, a2ui_msgs, a2ui_errs = self._parse_parts(
            raw_text,
            catalogs=self.active_catalogs,
            inference_format=self.inference_format or "direct_json",
            surface_id=default_surface_id,
        )
        if a2ui_errs:
            logger.warning(
                "Inline A2UI response validation failed: %s",
                a2ui_errs,
            )
        if not a2ui_msgs:
            return []
        emitted: list[BaseEvent] = []
        for sid, surf_ops in self._group_by_surface(
            a2ui_msgs,
            default_surface_id=default_surface_id,
        ).items():
            msg_id = f"a2ui-surface-{run_id}-{sid}"
            snap = self._build_snapshot(
                message_id=msg_id,
                operations=surf_ops,
                inference_format=self.inference_format,
            )
            if self.emitted_snapshots.get(msg_id) != snap.content:
                self.emitted_snapshots[msg_id] = copy.deepcopy(snap.content)
                emitted.append(attr_fn(snap, sub_id))
        return emitted
