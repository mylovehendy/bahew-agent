"""Pure deterministic reducer folding AG-UI 1.0 events into immutable `RunUiState`."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Optional

from saas_agent_sdk.protocol.agui import (
    ActivityDeltaEvent,
    ActivitySnapshotEvent,
    AguiEvent,
    AguiInterrupt,
    AguiTokenUsage,
    ReasoningEndEvent,
    ReasoningMessageChunkEvent,
    ReasoningMessageContentEvent,
    ReasoningMessageEndEvent,
    ReasoningMessageStartEvent,
    ReasoningStartEvent,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateDeltaEvent,
    StateSnapshotEvent,
    StepFinishedEvent,
    StepStartedEvent,
    SubagentErrorEvent,
    SubagentFinishedEvent,
    SubagentStartedEvent,
    TextMessageChunkEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)
from saas_agent_sdk.runtime.a2ui import A2uiSurfaceEngine, A2uiSurfaceModel
from saas_agent_sdk.runtime.json_patch import JsonPatchApplier


class RunPhase(str, Enum):
    IDLE = "IDLE"
    QUEUED_LOCAL = "QUEUED_LOCAL"
    STARTING = "STARTING"
    STREAMING = "STREAMING"
    THINKING = "THINKING"
    INTERRUPTED = "INTERRUPTED"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


@dataclass(frozen=True)
class StreamingTextMessage:
    message_id: str
    role: str
    text: str
    is_complete: bool
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class StreamingReasoningMessage:
    message_id: str
    text: str
    is_complete: bool
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class ToolCallState:
    tool_call_id: str
    tool_call_name: str
    parent_message_id: Optional[str] = None
    args_json: str = ""
    result: Any = None
    is_finished: bool = False
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class SubagentBranchState:
    subagent_run_id: str
    name: str
    description: Optional[str] = None
    parent_subagent_run_id: Optional[str] = None
    status: str = "running"
    error_message: Optional[str] = None


@dataclass(frozen=True)
class ActivitySurfaceState:
    message_id: str
    activity_type: str
    content: dict[str, Any] = field(default_factory=dict)
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class RunUiState:
    run_id: Optional[str] = None
    thread_id: Optional[str] = None
    last_seq: int = 0
    phase: RunPhase = RunPhase.IDLE
    active_steps: frozenset[str] = field(default_factory=frozenset)
    messages: list[StreamingTextMessage] = field(default_factory=list)
    reasoning_messages: list[StreamingReasoningMessage] = field(default_factory=list)
    tool_calls: list[ToolCallState] = field(default_factory=list)
    subagents: dict[str, SubagentBranchState] = field(default_factory=dict)
    activities: dict[str, ActivitySurfaceState] = field(default_factory=dict)
    shared_state: Any = field(default_factory=dict)
    interrupts: list[AguiInterrupt] = field(default_factory=list)
    usage: list[AguiTokenUsage] = field(default_factory=list)
    error_code: Optional[str] = None
    error_message: Optional[str] = None

    @property
    def a2ui_surfaces(self) -> list[ActivitySurfaceState]:
        return [a for a in self.activities.values() if a.activity_type == "a2ui-surface"]

    @property
    def parsed_a2ui_surfaces(self) -> list[A2uiSurfaceModel]:
        return A2uiSurfaceEngine.from_activities(self.a2ui_surfaces)

    @property
    def progress_activities(self) -> list[ActivitySurfaceState]:
        return [a for a in self.activities.values() if a.activity_type == "PROGRESS"]

    @property
    def is_awaiting_background_tool(self) -> bool:
        return (
            self.phase == RunPhase.INTERRUPTED
            and len(self.interrupts) > 0
            and all(i.reason == "long_running_tool" for i in self.interrupts)
        )

    @property
    def is_awaiting_human_approval(self) -> bool:
        return self.phase == RunPhase.INTERRUPTED and not self.is_awaiting_background_tool


def create_initial_run_ui_state(**overrides: Any) -> RunUiState:
    return RunUiState(**overrides)


class AguiEventReducer:
    """Deterministic reducer with monotonic `seq` deduplication."""

    def __init__(self, initial_state: Optional[RunUiState] = None) -> None:
        self._state = initial_state or create_initial_run_ui_state()
        self._message_order: list[str] = [m.message_id for m in self._state.messages]
        self._messages_by_id: dict[str, StreamingTextMessage] = {
            m.message_id: m for m in self._state.messages
        }
        self._reasoning_by_id: dict[str, StreamingReasoningMessage] = {
            r.message_id: r for r in self._state.reasoning_messages
        }
        self._tools_by_id: dict[str, ToolCallState] = {
            t.tool_call_id: t for t in self._state.tool_calls
        }
        self._subagents_by_id: dict[str, SubagentBranchState] = dict(self._state.subagents)
        self._activities_by_id: dict[str, ActivitySurfaceState] = dict(self._state.activities)
        self._active_steps: set[str] = set(self._state.active_steps)

    def snapshot(self) -> RunUiState:
        return self._state

    def apply(self, seq: Optional[int], event: AguiEvent) -> RunUiState:
        is_new_run_transition = (
            isinstance(event, RunStartedEvent)
            and bool(event.run_id.strip())
            and bool(self._state.run_id)
            and event.run_id != self._state.run_id
        )
        if not is_new_run_transition and seq is not None and seq <= self._state.last_seq and self._state.last_seq > 0:
            return self._state
        if is_new_run_transition:
            next_seq = seq if seq is not None else 0
        else:
            next_seq = seq if (seq is not None and seq > self._state.last_seq) else self._state.last_seq

        run_id = self._state.run_id
        thread_id = self._state.thread_id
        phase = self._state.phase
        shared_state = self._state.shared_state
        interrupts = list(self._state.interrupts)
        usage = list(self._state.usage)
        error_code = self._state.error_code
        error_message = self._state.error_message

        if isinstance(event, RunStartedEvent):
            run_id = event.run_id if event.run_id.strip() else run_id
            thread_id = event.thread_id if event.thread_id.strip() else thread_id
            phase = RunPhase.STREAMING
            error_code = None
            error_message = None
        elif isinstance(event, StepStartedEvent):
            self._active_steps.add(event.step_name)
            if event.step_name == "thinking" and phase == RunPhase.STREAMING:
                phase = RunPhase.THINKING
        elif isinstance(event, StepFinishedEvent):
            self._active_steps.discard(event.step_name)
            if event.step_name == "thinking" and phase == RunPhase.THINKING:
                phase = RunPhase.STREAMING
        elif isinstance(event, TextMessageStartEvent):
            if phase == RunPhase.THINKING:
                phase = RunPhase.STREAMING
            if event.message_id not in self._messages_by_id:
                self._message_order.append(event.message_id)
                self._messages_by_id[event.message_id] = StreamingTextMessage(
                    message_id=event.message_id,
                    role=event.role,
                    text="",
                    is_complete=False,
                    subagent_run_id=event.subagent_run_id,
                )
        elif isinstance(event, TextMessageContentEvent):
            if phase == RunPhase.THINKING:
                phase = RunPhase.STREAMING
            prev = self._messages_by_id.get(event.message_id)
            if prev is None:
                prev = StreamingTextMessage(
                    message_id=event.message_id,
                    role="assistant",
                    text="",
                    is_complete=False,
                    subagent_run_id=event.subagent_run_id,
                )
                self._message_order.append(event.message_id)
            self._messages_by_id[event.message_id] = replace(prev, text=prev.text + event.delta)
        elif isinstance(event, TextMessageEndEvent):
            prev = self._messages_by_id.get(event.message_id)
            if prev is not None:
                self._messages_by_id[event.message_id] = replace(prev, is_complete=True)
        elif isinstance(event, TextMessageChunkEvent):
            msg_id = event.message_id or f"chunk_{len(self._message_order)}"
            prev = self._messages_by_id.get(msg_id)
            if prev is None:
                prev = StreamingTextMessage(
                    message_id=msg_id,
                    role=event.role or "assistant",
                    text="",
                    is_complete=False,
                    subagent_run_id=event.subagent_run_id,
                )
                self._message_order.append(msg_id)
            self._messages_by_id[msg_id] = replace(prev, text=prev.text + (event.delta or ""))
        elif isinstance(event, (ReasoningStartEvent, ReasoningMessageStartEvent)):
            phase = RunPhase.THINKING
            if event.message_id not in self._reasoning_by_id:
                self._reasoning_by_id[event.message_id] = StreamingReasoningMessage(
                    message_id=event.message_id,
                    text="",
                    is_complete=False,
                    subagent_run_id=event.subagent_run_id,
                )
        elif isinstance(event, ReasoningMessageContentEvent):
            prev_r = self._reasoning_by_id.get(event.message_id) or StreamingReasoningMessage(
                message_id=event.message_id,
                text="",
                is_complete=False,
                subagent_run_id=event.subagent_run_id,
            )
            self._reasoning_by_id[event.message_id] = replace(
                prev_r, text=prev_r.text + event.delta
            )
        elif isinstance(event, ReasoningMessageChunkEvent):
            r_id = event.message_id or f"reasoning_{len(self._reasoning_by_id)}"
            prev_r = self._reasoning_by_id.get(r_id) or StreamingReasoningMessage(
                message_id=r_id,
                text="",
                is_complete=False,
                subagent_run_id=event.subagent_run_id,
            )
            self._reasoning_by_id[r_id] = replace(prev_r, text=prev_r.text + (event.delta or ""))
        elif isinstance(event, (ReasoningMessageEndEvent, ReasoningEndEvent)):
            prev_r = self._reasoning_by_id.get(event.message_id)
            if prev_r is not None:
                self._reasoning_by_id[event.message_id] = replace(prev_r, is_complete=True)
        elif isinstance(event, ToolCallStartEvent):
            self._tools_by_id[event.tool_call_id] = ToolCallState(
                tool_call_id=event.tool_call_id,
                tool_call_name=event.tool_call_name,
                parent_message_id=event.parent_message_id,
                subagent_run_id=event.subagent_run_id,
            )
        elif isinstance(event, ToolCallArgsEvent):
            prev_t = self._tools_by_id.get(event.tool_call_id) or ToolCallState(
                tool_call_id=event.tool_call_id,
                tool_call_name="",
                subagent_run_id=event.subagent_run_id,
            )
            self._tools_by_id[event.tool_call_id] = replace(
                prev_t, args_json=prev_t.args_json + event.delta
            )
        elif isinstance(event, ToolCallEndEvent):
            prev_t = self._tools_by_id.get(event.tool_call_id)
            if prev_t is not None:
                self._tools_by_id[event.tool_call_id] = replace(prev_t, is_finished=True)
        elif isinstance(event, ToolCallResultEvent):
            prev_t = self._tools_by_id.get(event.tool_call_id) or ToolCallState(
                tool_call_id=event.tool_call_id,
                tool_call_name="",
                subagent_run_id=event.subagent_run_id,
            )
            self._tools_by_id[event.tool_call_id] = replace(
                prev_t, result=event.content, is_finished=True
            )
        elif isinstance(event, StateSnapshotEvent):
            shared_state = event.snapshot
        elif isinstance(event, StateDeltaEvent):
            shared_state = JsonPatchApplier.apply(shared_state, event.delta)
        elif isinstance(event, ActivitySnapshotEvent):
            existing = self._activities_by_id.get(event.message_id)
            if event.replace or existing is None:
                self._activities_by_id[event.message_id] = ActivitySurfaceState(
                    message_id=event.message_id,
                    activity_type=event.activity_type,
                    content=dict(event.content),
                    subagent_run_id=event.subagent_run_id,
                )
        elif isinstance(event, ActivityDeltaEvent):
            existing = self._activities_by_id.get(event.message_id)
            if existing is not None:
                patched = JsonPatchApplier.apply(existing.content, event.patch)
                if isinstance(patched, dict):
                    self._activities_by_id[event.message_id] = replace(existing, content=patched)
        elif isinstance(event, SubagentStartedEvent):
            self._subagents_by_id[event.subagent_run_id] = SubagentBranchState(
                subagent_run_id=event.subagent_run_id,
                name=event.name,
                description=event.description,
                parent_subagent_run_id=event.parent_subagent_run_id,
                status="running",
            )
        elif isinstance(event, SubagentFinishedEvent):
            prev_s = self._subagents_by_id.get(event.subagent_run_id)
            if prev_s is not None:
                self._subagents_by_id[event.subagent_run_id] = replace(prev_s, status="finished")
        elif isinstance(event, SubagentErrorEvent):
            prev_s = self._subagents_by_id.get(event.subagent_run_id)
            if prev_s is not None:
                self._subagents_by_id[event.subagent_run_id] = replace(
                    prev_s, status="error", error_message=event.message
                )
        elif isinstance(event, RunFinishedEvent):
            run_id = event.run_id if event.run_id.strip() else run_id
            thread_id = event.thread_id if event.thread_id.strip() else thread_id
            usage = list(event.usage)
            if event.outcome is not None and event.outcome.type == "interrupt":
                phase = RunPhase.INTERRUPTED
                interrupts = list(event.outcome.interrupts)
            elif event.outcome is not None and event.outcome.type == "cancelled":
                phase = RunPhase.CANCELLED
            else:
                phase = RunPhase.COMPLETED
        elif isinstance(event, RunErrorEvent):
            phase = RunPhase.FAILED
            error_code = event.code
            error_message = event.message

        self._state = RunUiState(
            run_id=run_id,
            thread_id=thread_id,
            last_seq=next_seq,
            phase=phase,
            active_steps=frozenset(self._active_steps),
            messages=[self._messages_by_id[mid] for mid in self._message_order if mid in self._messages_by_id],
            reasoning_messages=list(self._reasoning_by_id.values()),
            tool_calls=list(self._tools_by_id.values()),
            subagents=dict(self._subagents_by_id),
            activities=dict(self._activities_by_id),
            shared_state=shared_state,
            interrupts=interrupts,
            usage=usage,
            error_code=error_code,
            error_message=error_message,
        )
        return self._state
