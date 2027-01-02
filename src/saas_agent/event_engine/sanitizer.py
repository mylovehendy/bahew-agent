"""AG-UI Event Sanitizer enforcing official event schemas and configurable reasoning exposure.

Requirement #6:
- Strictly follow official AG-UI event schemas (`ag_ui.core.BaseEvent`).
- By default (`expose_reasoning=False`), hide internal model reasoning/thoughts (`REASONING_*`,
  legacy `THINKING_*`, raw chain-of-thought text, and encrypted thought signatures) and
  surface only user-appropriate execution status (`StepStartedEvent(step_name="thinking")`
  and `StepFinishedEvent(step_name="thinking")`).
- When an agent explicitly enables `capabilities.reasoning.supported=True` (`expose_reasoning=True`),
  pass through official AG-UI 1.0 `REASONING_START`, `REASONING_MESSAGE_*`, and `REASONING_END`
  events instead of unconditionally intercepting all `REASONING_*` events.
- `REASONING_ENCRYPTED_VALUE` remains suppressed unless `capabilities.reasoning.encrypted=True`
  (`expose_encrypted_reasoning=True`) is explicitly configured.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Set as AbstractSet
from typing import Any, Optional

from ag_ui.core import (
    BaseEvent,
    EventType,
    StateDeltaEvent,
    StateSnapshotEvent,
    StepFinishedEvent,
    StepStartedEvent,
)

from saas_agent.domain.exceptions import PermissionDeniedError

# Official AG-UI 1.0 readable reasoning events (may pass through when `expose_reasoning=True`).
_OFFICIAL_REASONING_START_TYPES: frozenset[EventType] = frozenset(
    {EventType.REASONING_START}
)
_OFFICIAL_REASONING_CONTENT_TYPES: frozenset[EventType] = frozenset(
    {
        EventType.REASONING_MESSAGE_START,
        EventType.REASONING_MESSAGE_CONTENT,
        EventType.REASONING_MESSAGE_END,
        EventType.REASONING_MESSAGE_CHUNK,
    }
)
_OFFICIAL_REASONING_END_TYPES: frozenset[EventType] = frozenset(
    {EventType.REASONING_END}
)
_OFFICIAL_REASONING_VISIBLE_TYPES: frozenset[EventType] = (
    _OFFICIAL_REASONING_START_TYPES
    | _OFFICIAL_REASONING_CONTENT_TYPES
    | _OFFICIAL_REASONING_END_TYPES
)

# Deprecated AG-UI 0.x THINKING_* types + REASONING_* types when reasoning is masked.
_HIDDEN_REASONING_START_TYPES: frozenset[Any] = frozenset(
    filter(
        None,
        {
            EventType.REASONING_START,
            getattr(EventType, "THINKING_START", None),
        },
    )
)

_HIDDEN_REASONING_CONTENT_TYPES: frozenset[Any] = frozenset(
    filter(
        None,
        {
            EventType.REASONING_MESSAGE_START,
            EventType.REASONING_MESSAGE_CONTENT,
            EventType.REASONING_MESSAGE_END,
            EventType.REASONING_MESSAGE_CHUNK,
            EventType.REASONING_ENCRYPTED_VALUE,
            getattr(EventType, "THINKING_TEXT_MESSAGE_START", None),
            getattr(EventType, "THINKING_TEXT_MESSAGE_CONTENT", None),
            getattr(EventType, "THINKING_TEXT_MESSAGE_END", None),
            getattr(EventType, "THINKING_TEXT_MESSAGE_CHUNK", None),
        },
    )
)

_HIDDEN_REASONING_END_TYPES: frozenset[Any] = frozenset(
    filter(
        None,
        {
            EventType.REASONING_END,
            getattr(EventType, "THINKING_END", None),
        },
    )
)

_INTERNAL_STATE_KEYS: frozenset[str] = frozenset(
    {
        "app_id",
        "tenant_id",
        "conversation_id",
        "pending_tool_calls",
        "lro_tool_call_id_remap",
    }
)
_INTERNAL_STATE_PREFIXES: tuple[str, ...] = (
    "_ag_ui_",
    "_adk_",
    "_saas_",
    "temp:",
    "app:",
    "system:",
    "adk_oauth_state:",
    "adk_oauth_credential:",
    "multimodal_tool_results_plugin:",
    "grounding:session_fact:",
    "ui:register:",
    "ui:emitted:",
)
_INTERNAL_STATE_SUFFIXES: tuple[str, ...] = (
    "_existing_exchanged_credential",
    ":pending_delta",
)


def is_always_internal_state_key(key: str) -> bool:
    """Return True if a state key is unconditionally internal (never exposed to clients)."""
    return (
        key in _INTERNAL_STATE_KEYS
        or key.startswith(_INTERNAL_STATE_PREFIXES)
        or key.endswith(_INTERNAL_STATE_SUFFIXES)
    )


def validate_user_scoped_state_whitelist(raw_keys: Any) -> frozenset[str]:
    """Validate an allowlist of client-permitted `user:` scoped state keys."""
    if not raw_keys:
        return frozenset()
    if not isinstance(raw_keys, (list, tuple, set, frozenset)):
        raise PermissionDeniedError(
            "allow_scoped_state_keys must be a boolean or list of 'user:'-prefixed keys"
        )
    allowed: set[str] = set()
    for raw in raw_keys:
        key = str(raw).strip()
        if not key:
            continue
        if not key.startswith("user:") or len(key) <= len("user:"):
            raise PermissionDeniedError(
                f"Scoped state allowlist key '{key}' rejected: only explicit 'user:<key>' entries are permitted."
            )
        allowed.add(key)
    return frozenset(allowed)


def filter_inbound_client_state(
    state: dict[str, Any],
    *,
    allowed_user_keys: Optional[AbstractSet[str]] = None,
) -> dict[str, Any]:
    """Filter client-supplied state, blocking internal/`app:` keys and un-whitelisted `user:` keys."""
    allowed = allowed_user_keys or frozenset()
    cleaned: dict[str, Any] = {}
    for raw_k, val in state.items():
        ks = str(raw_k)
        if is_internal_state_key(ks, allowed_user_keys=allowed):
            continue
        cleaned[ks] = val
    return cleaned


def is_internal_state_key(
    key: str,
    *,
    allowed_user_keys: Optional[AbstractSet[str]] = None,
) -> bool:
    """Return True if a session state key is internal or un-whitelisted scoped state."""
    if is_always_internal_state_key(key):
        return True
    if key.startswith("user:"):
        return not (allowed_user_keys is not None and key in allowed_user_keys)
    return False


def filter_public_state(
    state: dict[str, Any],
    *,
    allowed_user_keys: Optional[AbstractSet[str]] = None,
) -> dict[str, Any]:
    """Strip internal platform/AG-UI middleware and non-whitelisted scoped keys before exposing state."""
    return {
        k: v
        for k, v in state.items()
        if not is_internal_state_key(str(k), allowed_user_keys=allowed_user_keys)
    }


def filter_public_state_delta(
    delta: list[Any],
    *,
    allowed_user_keys: Optional[AbstractSet[str]] = None,
) -> list[Any]:
    """Strip RFC 6902 JSON Patch operations targeting internal or un-whitelisted scoped state keys."""
    cleaned: list[Any] = []
    for op in delta:
        raw_path = op.get("path") if isinstance(op, dict) else getattr(op, "path", None)
        if raw_path is None:
            cleaned.append(op)
            continue
        path = str(raw_path)
        top_key = path.lstrip("/").split("/", 1)[0].replace("~1", "/").replace("~0", "~")
        if top_key and is_internal_state_key(top_key, allowed_user_keys=allowed_user_keys):
            continue
        cleaned.append(op)
    return cleaned


class AGUIEventSanitizer:
    """Stateful per-run sanitizer for reasoning visibility, state isolation, and AG-UI compliance."""

    def __init__(
        self,
        thinking_step_name: str = "thinking",
        *,
        expose_reasoning: bool = False,
        expose_encrypted_reasoning: bool = False,
        allowed_scoped_state_keys: Optional[Iterable[str]] = None,
    ) -> None:
        self._thinking_step_name = thinking_step_name
        self._expose_reasoning = expose_reasoning
        self._expose_encrypted_reasoning = expose_encrypted_reasoning
        self._allowed_user_keys = validate_user_scoped_state_whitelist(
            list(allowed_scoped_state_keys) if allowed_scoped_state_keys is not None else []
        )
        self._open_thinking_owners: list[Optional[str]] = []

    @classmethod
    def from_agent_config(
        cls,
        agent_config: Optional[Mapping[str, Any]],
        *,
        allowed_scoped_state_keys: Optional[Iterable[str]] = None,
        thinking_step_name: str = "thinking",
    ) -> AGUIEventSanitizer:
        """Build a sanitizer configured from an agent's declared `capabilities.reasoning`."""
        cfg = agent_config if isinstance(agent_config, Mapping) else {}
        caps = cfg.get("capabilities")
        reasoning_caps = caps.get("reasoning") if isinstance(caps, Mapping) else None
        expose_reasoning = bool(
            isinstance(reasoning_caps, Mapping)
            and reasoning_caps.get("supported") is True
        )
        expose_encrypted_reasoning = bool(
            isinstance(reasoning_caps, Mapping)
            and reasoning_caps.get("encrypted") is True
        )
        return cls(
            thinking_step_name=thinking_step_name,
            expose_reasoning=expose_reasoning,
            expose_encrypted_reasoning=expose_encrypted_reasoning,
            allowed_scoped_state_keys=allowed_scoped_state_keys,
        )

    @property
    def _in_thinking_step(self) -> bool:
        return bool(self._open_thinking_owners)

    def _open_step_event(self, owner: Optional[str]) -> StepStartedEvent:
        if owner is not None:
            return StepStartedEvent(
                type=EventType.STEP_STARTED,
                step_name=self._thinking_step_name,
                subagent_run_id=owner,
            )
        return StepStartedEvent(
            type=EventType.STEP_STARTED,
            step_name=self._thinking_step_name,
        )

    def _close_step_event(self, owner: Optional[str]) -> StepFinishedEvent:
        if owner is not None:
            return StepFinishedEvent(
                type=EventType.STEP_FINISHED,
                step_name=self._thinking_step_name,
                subagent_run_id=owner,
            )
        return StepFinishedEvent(
            type=EventType.STEP_FINISHED,
            step_name=self._thinking_step_name,
        )

    def process_event(self, event: BaseEvent) -> list[BaseEvent]:
        """Filter a raw `ag_ui.core.BaseEvent` into zero, one, or more safe official AG-UI events."""
        if not isinstance(event, BaseEvent):
            raise TypeError(f"Expected official ag_ui.core.BaseEvent, got {type(event).__name__}")

        ev_type = event.type
        owner: Optional[str] = getattr(event, "subagent_run_id", None)

        # Strip server-internal and un-whitelisted scoped keys from outbound STATE_SNAPSHOT and STATE_DELTA events.
        if isinstance(event, StateSnapshotEvent):
            if isinstance(event.snapshot, dict):
                event = event.model_copy(
                    update={
                        "snapshot": filter_public_state(
                            event.snapshot,
                            allowed_user_keys=self._allowed_user_keys,
                        )
                    }
                )
        elif isinstance(event, StateDeltaEvent):
            if isinstance(event.delta, list):
                cleaned_delta = filter_public_state_delta(
                    event.delta,
                    allowed_user_keys=self._allowed_user_keys,
                )
                if not cleaned_delta:
                    return []
                event = event.model_copy(update={"delta": cleaned_delta})

        # Encrypted reasoning signatures are gated independently by `capabilities.reasoning.encrypted`.
        if ev_type == EventType.REASONING_ENCRYPTED_VALUE:
            return [event] if self._expose_encrypted_reasoning else []

        # Official AG-UI 1.0 readable reasoning events pass through when explicitly enabled.
        if self._expose_reasoning and ev_type in _OFFICIAL_REASONING_VISIBLE_TYPES:
            return [event]

        # 1. Start of internal reasoning -> emit official StepStartedEvent(stepName="thinking")
        if ev_type in _HIDDEN_REASONING_START_TYPES:
            if owner not in self._open_thinking_owners:
                self._open_thinking_owners.append(owner)
                return [self._open_step_event(owner)]
            return []

        # 2. Internal reasoning content or encrypted thought signature -> suppress raw content
        if ev_type in _HIDDEN_REASONING_CONTENT_TYPES:
            if (
                owner not in self._open_thinking_owners
                and ev_type != EventType.REASONING_ENCRYPTED_VALUE
            ):
                self._open_thinking_owners.append(owner)
                return [self._open_step_event(owner)]
            return []

        # 3. End of internal reasoning -> close the "thinking" step for that owner if open
        if ev_type in _HIDDEN_REASONING_END_TYPES:
            if owner in self._open_thinking_owners:
                self._open_thinking_owners.remove(owner)
                return [self._close_step_event(owner)]
            return []

        # 4. Any non-reasoning official AG-UI event:
        # Close matching owner's open thinking step (or all open steps before run termination).
        out: list[BaseEvent] = []
        if ev_type in (EventType.RUN_FINISHED, EventType.RUN_ERROR):
            out.extend(self.flush_Before_terminal())
        elif owner in self._open_thinking_owners:
            self._open_thinking_owners.remove(owner)
            out.append(self._close_step_event(owner))
        out.append(event)
        return out

    def flush_Before_terminal(self) -> list[BaseEvent]:
        """Ensure any open thinking steps are closed before a terminal event."""
        if not self._open_thinking_owners:
            return []
        closed = [
            self._close_step_event(owner)
            for owner in reversed(self._open_thinking_owners)
        ]
        self._open_thinking_owners.clear()
        return closed
