"""AG-UI 1.0 protocol types, parser, and SSE frame wrapper."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Any, Literal, Optional, Union

JsonObject = dict[str, Any]
JsonValue = Any


# --- AG-UI 1.0 Input Models ---


@dataclass(frozen=True)
class AguiTool:
    name: str
    description: str
    parameters: JsonObject

    def to_wire_dict(self) -> JsonObject:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }


@dataclass(frozen=True)
class AguiContext:
    description: str
    value: str

    def to_wire_dict(self) -> JsonObject:
        return {"description": self.description, "value": self.value}


@dataclass(frozen=True)
class BinaryInputContent:
    mime_type: str
    type: Literal["binary"] = "binary"
    id: Optional[str] = None
    url: Optional[str] = None
    data: Optional[str] = None
    filename: Optional[str] = None

    def to_wire_dict(self) -> JsonObject:
        out: JsonObject = {"type": self.type, "mimeType": self.mime_type}
        if self.id is not None:
            out["id"] = self.id
        if self.url is not None:
            out["url"] = self.url
        if self.data is not None:
            out["data"] = self.data
        if self.filename is not None:
            out["filename"] = self.filename
        return out


@dataclass(frozen=True)
class RunAgentInput:
    thread_id: str
    run_id: str
    protocol_version: Optional[str] = None
    parent_run_id: Optional[str] = None
    state: JsonValue = field(default_factory=dict)
    messages: list[JsonObject] = field(default_factory=list)
    tools: list[AguiTool] = field(default_factory=list)
    context: list[AguiContext] = field(default_factory=list)
    forwarded_props: Optional[JsonObject] = None
    resume: Optional[list[JsonObject]] = None

    def to_wire_dict(self) -> JsonObject:
        out: JsonObject = {
            "threadId": self.thread_id,
            "runId": self.run_id,
            "state": self.state if self.state is not None else {},
            "messages": list(self.messages),
            "tools": [t.to_wire_dict() for t in self.tools],
            "context": [c.to_wire_dict() for c in self.context],
        }
        if self.protocol_version is not None:
            out["protocolVersion"] = self.protocol_version
        if self.parent_run_id is not None:
            out["parentRunId"] = self.parent_run_id
        if self.forwarded_props is not None:
            out["forwardedProps"] = self.forwarded_props
        if self.resume is not None:
            out["resume"] = list(self.resume)
        return out


# --- AG-UI 1.0 Shared Structures ---


@dataclass(frozen=True)
class AguiInterrupt:
    id: str
    reason: str
    message: Optional[str] = None
    tool_call_id: Optional[str] = None
    response_schema: Optional[JsonObject] = None
    expires_at: Optional[str] = None
    subagent_run_id: Optional[str] = None
    metadata: Optional[JsonObject] = None


@dataclass(frozen=True)
class AguiTokenUsage:
    provider: Optional[str] = None
    model: Optional[str] = None
    input_tokens: Optional[float] = None
    output_tokens: Optional[float] = None
    total_tokens: Optional[float] = None
    reasoning_tokens: Optional[float] = None
    cached_input_tokens: Optional[float] = None
    cache_write_input_tokens: Optional[float] = None


@dataclass(frozen=True)
class RunFinishedOutcome:
    type: str
    interrupts: list[AguiInterrupt] = field(default_factory=list)
    result: JsonValue = None
    reason: Optional[str] = None


@dataclass(frozen=True)
class JsonPatchOperation:
    op: str
    path: str
    value: JsonValue = None
    has_value: bool = False
    from_path: Optional[str] = None


# --- AG-UI 1.0 Event Dataclasses ---


@dataclass(frozen=True)
class RunStartedEvent:
    thread_id: str
    run_id: str
    type: Literal["RUN_STARTED"] = "RUN_STARTED"
    parent_run_id: Optional[str] = None
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class RunFinishedEvent:
    thread_id: str
    run_id: str
    type: Literal["RUN_FINISHED"] = "RUN_FINISHED"
    result: JsonValue = None
    outcome: Optional[RunFinishedOutcome] = None
    usage: list[AguiTokenUsage] = field(default_factory=list)
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class RunErrorEvent:
    message: str
    type: Literal["RUN_ERROR"] = "RUN_ERROR"
    code: Optional[str] = None
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class StepStartedEvent:
    step_name: str
    type: Literal["STEP_STARTED"] = "STEP_STARTED"
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class StepFinishedEvent:
    step_name: str
    type: Literal["STEP_FINISHED"] = "STEP_FINISHED"
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class TextMessageStartEvent:
    message_id: str
    role: str = "assistant"
    type: Literal["TEXT_MESSAGE_START"] = "TEXT_MESSAGE_START"
    name: Optional[str] = None
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class TextMessageContentEvent:
    message_id: str
    delta: str
    type: Literal["TEXT_MESSAGE_CONTENT"] = "TEXT_MESSAGE_CONTENT"
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class TextMessageEndEvent:
    message_id: str
    type: Literal["TEXT_MESSAGE_END"] = "TEXT_MESSAGE_END"
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class TextMessageChunkEvent:
    type: Literal["TEXT_MESSAGE_CHUNK"] = "TEXT_MESSAGE_CHUNK"
    message_id: Optional[str] = None
    role: Optional[str] = None
    delta: Optional[str] = None
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class ReasoningStartEvent:
    message_id: str
    type: Literal["REASONING_START"] = "REASONING_START"
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class ReasoningMessageStartEvent:
    message_id: str
    role: str = "reasoning"
    type: Literal["REASONING_MESSAGE_START"] = "REASONING_MESSAGE_START"
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class ReasoningMessageContentEvent:
    message_id: str
    delta: str
    type: Literal["REASONING_MESSAGE_CONTENT"] = "REASONING_MESSAGE_CONTENT"
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class ReasoningMessageEndEvent:
    message_id: str
    type: Literal["REASONING_MESSAGE_END"] = "REASONING_MESSAGE_END"
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class ReasoningMessageChunkEvent:
    type: Literal["REASONING_MESSAGE_CHUNK"] = "REASONING_MESSAGE_CHUNK"
    message_id: Optional[str] = None
    delta: Optional[str] = None
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class ReasoningEndEvent:
    message_id: str
    type: Literal["REASONING_END"] = "REASONING_END"
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class ReasoningEncryptedValueEvent:
    subtype: str
    entity_id: str
    encrypted_value: str
    type: Literal["REASONING_ENCRYPTED_VALUE"] = "REASONING_ENCRYPTED_VALUE"
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class ToolCallStartEvent:
    tool_call_id: str
    tool_call_name: str
    type: Literal["TOOL_CALL_START"] = "TOOL_CALL_START"
    parent_message_id: Optional[str] = None
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class ToolCallArgsEvent:
    tool_call_id: str
    delta: str
    type: Literal["TOOL_CALL_ARGS"] = "TOOL_CALL_ARGS"
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class ToolCallEndEvent:
    tool_call_id: str
    type: Literal["TOOL_CALL_END"] = "TOOL_CALL_END"
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class ToolCallResultEvent:
    message_id: str
    tool_call_id: str
    content: JsonValue
    type: Literal["TOOL_CALL_RESULT"] = "TOOL_CALL_RESULT"
    role: Optional[str] = None
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class StateSnapshotEvent:
    snapshot: JsonValue
    type: Literal["STATE_SNAPSHOT"] = "STATE_SNAPSHOT"
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class StateDeltaEvent:
    delta: list[JsonPatchOperation]
    type: Literal["STATE_DELTA"] = "STATE_DELTA"
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class MessagesSnapshotEvent:
    messages: list[JsonObject]
    type: Literal["MESSAGES_SNAPSHOT"] = "MESSAGES_SNAPSHOT"
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class ActivitySnapshotEvent:
    message_id: str
    activity_type: str
    content: JsonObject
    replace: bool = True
    type: Literal["ACTIVITY_SNAPSHOT"] = "ACTIVITY_SNAPSHOT"
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class ActivityDeltaEvent:
    message_id: str
    activity_type: str
    patch: list[JsonPatchOperation]
    type: Literal["ACTIVITY_DELTA"] = "ACTIVITY_DELTA"
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class SubagentStartedEvent:
    subagent_run_id: str
    name: str
    type: Literal["SUBAGENT_STARTED"] = "SUBAGENT_STARTED"
    description: Optional[str] = None
    parent_subagent_run_id: Optional[str] = None
    timestamp: Optional[float] = None


@dataclass(frozen=True)
class SubagentFinishedEvent:
    subagent_run_id: str
    type: Literal["SUBAGENT_FINISHED"] = "SUBAGENT_FINISHED"
    result: JsonValue = None
    outcome: Optional[JsonObject] = None
    timestamp: Optional[float] = None


@dataclass(frozen=True)
class SubagentErrorEvent:
    subagent_run_id: str
    message: str
    type: Literal["SUBAGENT_ERROR"] = "SUBAGENT_ERROR"
    code: Optional[str] = None
    timestamp: Optional[float] = None


@dataclass(frozen=True)
class CustomEvent:
    name: str
    type: Literal["CUSTOM"] = "CUSTOM"
    value: JsonValue = None
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class RawEvent:
    event: JsonValue
    type: Literal["RAW"] = "RAW"
    source: Optional[str] = None
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


@dataclass(frozen=True)
class UnknownEvent:
    original_type: str
    raw: JsonObject
    type: Literal["UNKNOWN"] = "UNKNOWN"
    timestamp: Optional[float] = None
    subagent_run_id: Optional[str] = None


AguiEvent = Union[
    RunStartedEvent,
    RunFinishedEvent,
    RunErrorEvent,
    StepStartedEvent,
    StepFinishedEvent,
    TextMessageStartEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageChunkEvent,
    ReasoningStartEvent,
    ReasoningMessageStartEvent,
    ReasoningMessageContentEvent,
    ReasoningMessageEndEvent,
    ReasoningMessageChunkEvent,
    ReasoningEndEvent,
    ReasoningEncryptedValueEvent,
    ToolCallStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    StateSnapshotEvent,
    StateDeltaEvent,
    MessagesSnapshotEvent,
    ActivitySnapshotEvent,
    ActivityDeltaEvent,
    SubagentStartedEvent,
    SubagentFinishedEvent,
    SubagentErrorEvent,
    CustomEvent,
    RawEvent,
    UnknownEvent,
]


@dataclass(frozen=True)
class AguiSseFrame:
    """SSE frame supporting both typed attributes and legacy dict-style access (`frame['id']`, `frame['data']`)."""

    seq: Optional[int]
    id: Optional[int]
    event: AguiEvent
    data: dict[str, Any]
    raw_json: str

    def __getitem__(self, key: str) -> Any:
        if key == "id":
            return self.id
        if key == "seq":
            return self.seq
        if key == "data":
            return self.data
        if key == "event":
            return self.event
        if key == "raw_json":
            return self.raw_json
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default


def _as_dict(val: Any) -> Optional[JsonObject]:
    return val if isinstance(val, dict) else None


def _as_str(val: Any) -> Optional[str]:
    return val if isinstance(val, str) else None


def _as_num(val: Any) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    return float(val)


def _as_bool(val: Any) -> Optional[bool]:
    return val if isinstance(val, bool) else None


def _parse_patches(val: Any) -> list[JsonPatchOperation]:
    if not isinstance(val, list):
        return []
    out: list[JsonPatchOperation] = []
    for item in val:
        obj = _as_dict(item)
        if obj is None:
            continue
        op = _as_str(obj.get("op"))
        path = _as_str(obj.get("path"))
        if not op or path is None:
            continue
        out.append(
            JsonPatchOperation(
                op=op,
                path=path,
                value=obj.get("value"),
                has_value="value" in obj,
                from_path=_as_str(obj.get("from")),
            )
        )
    return out


def _parse_interrupts(val: Any) -> list[AguiInterrupt]:
    if not isinstance(val, list):
        return []
    out: list[AguiInterrupt] = []
    for item in val:
        obj = _as_dict(item)
        if obj is None:
            continue
        out.append(
            AguiInterrupt(
                id=_as_str(obj.get("id")) or "",
                reason=_as_str(obj.get("reason")) or "",
                message=_as_str(obj.get("message")),
                tool_call_id=_as_str(obj.get("toolCallId")),
                response_schema=_as_dict(obj.get("responseSchema")),
                expires_at=_as_str(obj.get("expiresAt")),
                subagent_run_id=_as_str(obj.get("subagentRunId")),
                metadata=_as_dict(obj.get("metadata")),
            )
        )
    return out


def _parse_outcome(val: Any) -> Optional[RunFinishedOutcome]:
    if isinstance(val, str):
        return RunFinishedOutcome(type=val, interrupts=[])
    obj = _as_dict(val)
    if obj is None:
        return None
    kind = _as_str(obj.get("type"))
    if not kind:
        return None
    return RunFinishedOutcome(
        type=kind,
        interrupts=_parse_interrupts(obj.get("interrupts")),
        result=obj.get("result"),
        reason=_as_str(obj.get("reason")),
    )


def _parse_usage_list(val: Any) -> list[AguiTokenUsage]:
    if not isinstance(val, list):
        return []
    out: list[AguiTokenUsage] = []
    for item in val:
        obj = _as_dict(item)
        if obj is None:
            continue
        out.append(
            AguiTokenUsage(
                provider=_as_str(obj.get("provider")),
                model=_as_str(obj.get("model")),
                input_tokens=_as_num(obj.get("inputTokens")),
                output_tokens=_as_num(obj.get("outputTokens")),
                total_tokens=_as_num(obj.get("totalTokens")),
                reasoning_tokens=_as_num(obj.get("reasoningTokens")),
                cached_input_tokens=_as_num(obj.get("cachedInputTokens")),
                cache_write_input_tokens=_as_num(obj.get("cacheWriteInputTokens")),
            )
        )
    return out


class AguiEventParser:
    """Stateless parser converting raw AG-UI 1.0 JSON payloads into typed dataclasses."""

    @staticmethod
    def parse(raw: Union[str, JsonObject]) -> AguiEvent:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        rec = _as_dict(parsed)
        if rec is None:
            return UnknownEvent(original_type="UNKNOWN", raw={})

        ev_type = _as_str(rec.get("type")) or "UNKNOWN"
        ts = _as_num(rec.get("timestamp"))
        sub_id = _as_str(rec.get("subagentRunId"))

        if ev_type == "RUN_STARTED":
            return RunStartedEvent(
                thread_id=_as_str(rec.get("threadId")) or "",
                run_id=_as_str(rec.get("runId")) or "",
                parent_run_id=_as_str(rec.get("parentRunId")),
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "RUN_FINISHED":
            return RunFinishedEvent(
                thread_id=_as_str(rec.get("threadId")) or "",
                run_id=_as_str(rec.get("runId")) or "",
                result=rec.get("result"),
                outcome=_parse_outcome(rec.get("outcome")),
                usage=_parse_usage_list(rec.get("usage")),
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "RUN_ERROR":
            return RunErrorEvent(
                message=_as_str(rec.get("message")) or "Run failed",
                code=_as_str(rec.get("code")),
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "STEP_STARTED":
            return StepStartedEvent(
                step_name=_as_str(rec.get("stepName")) or "",
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "STEP_FINISHED":
            return StepFinishedEvent(
                step_name=_as_str(rec.get("stepName")) or "",
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "TEXT_MESSAGE_START":
            return TextMessageStartEvent(
                message_id=_as_str(rec.get("messageId")) or "",
                role=_as_str(rec.get("role")) or "assistant",
                name=_as_str(rec.get("name")),
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "TEXT_MESSAGE_CONTENT":
            return TextMessageContentEvent(
                message_id=_as_str(rec.get("messageId")) or "",
                delta=_as_str(rec.get("delta")) or "",
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "TEXT_MESSAGE_END":
            return TextMessageEndEvent(
                message_id=_as_str(rec.get("messageId")) or "",
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "TEXT_MESSAGE_CHUNK":
            return TextMessageChunkEvent(
                message_id=_as_str(rec.get("messageId")),
                role=_as_str(rec.get("role")),
                delta=_as_str(rec.get("delta")),
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "REASONING_START":
            return ReasoningStartEvent(
                message_id=_as_str(rec.get("messageId")) or "",
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "REASONING_MESSAGE_START":
            return ReasoningMessageStartEvent(
                message_id=_as_str(rec.get("messageId")) or "",
                role=_as_str(rec.get("role")) or "reasoning",
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "REASONING_MESSAGE_CONTENT":
            return ReasoningMessageContentEvent(
                message_id=_as_str(rec.get("messageId")) or "",
                delta=_as_str(rec.get("delta")) or "",
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "REASONING_MESSAGE_END":
            return ReasoningMessageEndEvent(
                message_id=_as_str(rec.get("messageId")) or "",
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "REASONING_MESSAGE_CHUNK":
            return ReasoningMessageChunkEvent(
                message_id=_as_str(rec.get("messageId")),
                delta=_as_str(rec.get("delta")),
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "REASONING_END":
            return ReasoningEndEvent(
                message_id=_as_str(rec.get("messageId")) or "",
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "REASONING_ENCRYPTED_VALUE":
            return ReasoningEncryptedValueEvent(
                subtype=_as_str(rec.get("subtype")) or "message",
                entity_id=_as_str(rec.get("entityId")) or "",
                encrypted_value=_as_str(rec.get("encryptedValue")) or "",
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "TOOL_CALL_START":
            return ToolCallStartEvent(
                tool_call_id=_as_str(rec.get("toolCallId")) or "",
                tool_call_name=_as_str(rec.get("toolCallName")) or "",
                parent_message_id=_as_str(rec.get("parentMessageId")),
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "TOOL_CALL_ARGS":
            return ToolCallArgsEvent(
                tool_call_id=_as_str(rec.get("toolCallId")) or "",
                delta=_as_str(rec.get("delta")) or "",
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "TOOL_CALL_END":
            return ToolCallEndEvent(
                tool_call_id=_as_str(rec.get("toolCallId")) or "",
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "TOOL_CALL_RESULT":
            return ToolCallResultEvent(
                message_id=_as_str(rec.get("messageId")) or "",
                tool_call_id=_as_str(rec.get("toolCallId")) or "",
                content=rec["content"] if "content" in rec else "",
                role=_as_str(rec.get("role")),
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "STATE_SNAPSHOT":
            return StateSnapshotEvent(
                snapshot=rec["snapshot"] if "snapshot" in rec else {},
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "STATE_DELTA":
            return StateDeltaEvent(
                delta=_parse_patches(rec.get("delta")),
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "MESSAGES_SNAPSHOT":
            raw_msgs = rec.get("messages")
            msgs = [m for m in raw_msgs if isinstance(m, dict)] if isinstance(raw_msgs, list) else []
            return MessagesSnapshotEvent(
                messages=msgs,
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "ACTIVITY_SNAPSHOT":
            replace_val = _as_bool(rec.get("replace"))
            return ActivitySnapshotEvent(
                message_id=_as_str(rec.get("messageId")) or "",
                activity_type=_as_str(rec.get("activityType")) or "",
                content=_as_dict(rec.get("content")) or {},
                replace=True if replace_val is None else replace_val,
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "ACTIVITY_DELTA":
            return ActivityDeltaEvent(
                message_id=_as_str(rec.get("messageId")) or "",
                activity_type=_as_str(rec.get("activityType")) or "",
                patch=_parse_patches(rec.get("patch")),
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "SUBAGENT_STARTED":
            return SubagentStartedEvent(
                subagent_run_id=sub_id or "",
                name=_as_str(rec.get("name")) or "",
                description=_as_str(rec.get("description")),
                parent_subagent_run_id=_as_str(rec.get("parentSubagentRunId")),
                timestamp=ts,
            )
        if ev_type == "SUBAGENT_FINISHED":
            return SubagentFinishedEvent(
                subagent_run_id=sub_id or "",
                result=rec.get("result"),
                outcome=_as_dict(rec.get("outcome")),
                timestamp=ts,
            )
        if ev_type == "SUBAGENT_ERROR":
            return SubagentErrorEvent(
                subagent_run_id=sub_id or "",
                message=_as_str(rec.get("message")) or "Subagent error",
                code=_as_str(rec.get("code")),
                timestamp=ts,
            )
        if ev_type == "CUSTOM":
            return CustomEvent(
                name=_as_str(rec.get("name")) or "",
                value=rec.get("value"),
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        if ev_type == "RAW":
            return RawEvent(
                event=rec["event"] if "event" in rec else {},
                source=_as_str(rec.get("source")),
                timestamp=ts,
                subagent_run_id=sub_id,
            )
        return UnknownEvent(
            original_type=ev_type,
            raw=rec,
            timestamp=ts,
            subagent_run_id=sub_id,
        )
