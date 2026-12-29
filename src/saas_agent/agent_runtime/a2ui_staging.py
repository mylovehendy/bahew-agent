"""A2UI Staged Widget Registry & Companion Text Presentation Contract.

Prevents three known ADK / parallel-tool UI pitfalls:
1. Duplicate widget IDs across parallel tool calls (single-point flush deduplicates).
2. Non-deterministic emission order (walks declared `StagedWidgetRegistry` order).
3. Orphan widgets / missing events (writes `ui:emitted:<name>` session delta so ADK
   `base_agent` always emits an event, and enforces a `default_companion` text floor
   when the model emits an empty reply beside a live widget).

Also appends at most one `<presentation_contract>` instruction block to the tail of
`llm_request.config.system_instruction` using the exact same `is_widget_live` predicate
as the flush pass, keeping the prompt prefix cache intact when no widget is live.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
import logging
from typing import Any, Callable, Optional

from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins import BasePlugin
from google.genai import types

logger = logging.getLogger(__name__)

# Stable gate reason strings
NOT_STAGED = "not staged this turn"
ALREADY_EMITTED = "already emitted"
SUPPRESSED = "suppressed for this turn"
EMPTY_REGISTER = "register empty"
DUPLICATE_WIDGET_ID = "duplicate widget id"
RENDER_FAILED = "widget renderer failed"
EMITTED = "emitted"

StateMapping = MutableMapping[str, Any]


class PresentationRole(StrEnum):
    """What a live widget is doing for the user in the current turn."""

    DATA_PRIMARY = "data_primary"
    SUPPORTING = "supporting"
    REPRISE = "reprise"


class PresentationContract(StrEnum):
    """Collapsed reply-shape contract (at most one per turn)."""

    SYNTHESIS = "synthesis"
    ANSWER = "answer"
    ACKNOWLEDGE = "acknowledge"


_PRECEDENCE: tuple[tuple[PresentationRole, PresentationContract], ...] = (
    (PresentationRole.DATA_PRIMARY, PresentationContract.SYNTHESIS),
    (PresentationRole.SUPPORTING, PresentationContract.ANSWER),
    (PresentationRole.REPRISE, PresentationContract.ACKNOWLEDGE),
)

_CONTRACT_INSTRUCTIONS: dict[PresentationContract, str] = {
    PresentationContract.SYNTHESIS: (
        "<presentation_contract>\n"
        "Write the visible reply now. The user can already see the structured items and "
        "figures on screen, so do not list them or restate them as bullets. Add at most "
        "three concise insights the visual cannot show (key takeaway, comparison, or next "
        "step) in two or three sentences.\n"
        "</presentation_contract>"
    ),
    PresentationContract.ANSWER: (
        "<presentation_contract>\n"
        "Write the visible reply now. Answer the user's question directly in a sentence or "
        "two, then stop. The widget beside your reply holds the details, so point at it "
        "rather than transcribing it.\n"
        "</presentation_contract>"
    ),
    PresentationContract.ACKNOWLEDGE: (
        "<presentation_contract>\n"
        "Write the visible reply now. This visual has already been shown and described to "
        "the user. One short sentence confirming it is back on screen is enough; do not "
        "describe its contents again.\n"
        "</presentation_contract>"
    ),
}


def contract_for_roles(roles: Iterable[PresentationRole]) -> Optional[PresentationContract]:
    """Collapse live widget roles into a single turn contract, or `None` for text-only turns."""
    present = set(roles)
    for role, contract in _PRECEDENCE:
        if role in present:
            return contract
    return None


def instruction_for_contract(contract: Optional[PresentationContract]) -> str:
    """Return the canonical `<presentation_contract>` prompt block, or `''` for `None`."""
    if contract is None:
        return ""
    return _CONTRACT_INSTRUCTIONS.get(contract, "")


@dataclass(frozen=True)
class StagedWidgetSpec:
    """Declarative specification for one staged A2UI widget slot."""

    name: str
    surface_id: str
    presentation_role: PresentationRole = PresentationRole.DATA_PRIMARY
    default_companion: str = "Here are the updated details on screen."
    provider: str = "a2ui"
    renderer: Optional[Callable[[dict[str, Any], "StagedWidgetSpec"], Any]] = None

    @property
    def register_key(self) -> str:
        return f"ui:register:{self.name}"

    @property
    def emitted_key(self) -> str:
        return f"ui:emitted:{self.name}"

    @property
    def dirty_key(self) -> str:
        return f"temp:ui:dirty:{self.name}"

    @property
    def suppress_key(self) -> str:
        return f"temp:ui:suppress:{self.name}"

    @property
    def revived_key(self) -> str:
        return f"temp:ui:revived:{self.name}"


class StagedWidgetRegistry:
    """Ordered registry of `StagedWidgetSpec` entries defining deterministic flush order."""

    def __init__(self, specs: Sequence[StagedWidgetSpec] = ()) -> None:
        ordered: list[StagedWidgetSpec] = []
        by_name: dict[str, StagedWidgetSpec] = {}
        for spec in specs:
            key = spec.name.strip()
            if not key:
                raise ValueError("StagedWidgetSpec.name must not be empty")
            if key in by_name:
                raise ValueError(f"Duplicate StagedWidgetSpec name: '{key}'")
            by_name[key] = spec
            ordered.append(spec)
        self._specs: tuple[StagedWidgetSpec, ...] = tuple(ordered)
        self._by_name: dict[str, StagedWidgetSpec] = by_name

    @property
    def specs(self) -> tuple[StagedWidgetSpec, ...]:
        return self._specs

    def get(self, name: str) -> Optional[StagedWidgetSpec]:
        return self._by_name.get(name)


def register_payload(state: Mapping[str, Any], spec: StagedWidgetSpec) -> dict[str, Any]:
    """Return the staged mapping payload or `{}` if empty/non-mapping."""
    raw = state.get(spec.register_key)
    if isinstance(raw, Mapping):
        return dict(raw)
    if raw is not None:
        logger.warning(
            "Widget register '%s' holds %s instead of Mapping; ignoring",
            spec.register_key,
            type(raw).__name__,
        )
    return {}


def stage_widget(
    state: StateMapping,
    spec: StagedWidgetSpec,
    payload: Mapping[str, Any],
) -> None:
    """Stage a fresh widget payload for the end-of-turn flush."""
    state[spec.register_key] = dict(payload)
    state[spec.dirty_key] = True
    state[spec.emitted_key] = False
    state[spec.revived_key] = False
    state[spec.suppress_key] = False


def revive_widget(state: StateMapping, spec: StagedWidgetSpec) -> bool:
    """Re-show the previously stored payload without recomputing it."""
    if not register_payload(state, spec):
        return False
    state[spec.dirty_key] = True
    state[spec.emitted_key] = False
    state[spec.suppress_key] = False
    state[spec.revived_key] = True
    return True


def suppress_widget(state: StateMapping, spec: StagedWidgetSpec) -> None:
    """Veto emission of this widget for the current turn while keeping its register intact."""
    state[spec.suppress_key] = True


def clear_staged_widget(state: StateMapping, spec: StagedWidgetSpec) -> None:
    """Discard the staged register and reset lifecycle flags."""
    state[spec.register_key] = {}
    state[spec.dirty_key] = False
    state[spec.emitted_key] = False
    state[spec.revived_key] = False
    state[spec.suppress_key] = False


def blocking_reason(state: Mapping[str, Any], spec: StagedWidgetSpec) -> Optional[str]:
    """Single shared gate predicate used by both contract resolution and flush."""
    if not bool(state.get(spec.dirty_key)):
        return NOT_STAGED
    if bool(state.get(spec.emitted_key)):
        return ALREADY_EMITTED
    if bool(state.get(spec.suppress_key)):
        return SUPPRESSED
    if not register_payload(state, spec):
        return EMPTY_REGISTER
    return None


def is_widget_live(state: Mapping[str, Any], spec: StagedWidgetSpec) -> bool:
    """Return True if the widget clears all state-decidable gates for this turn."""
    return blocking_reason(state, spec) is None


def resolve_turn_contract(
    state: Mapping[str, Any],
    specs: Sequence[StagedWidgetSpec],
) -> tuple[Optional[PresentationContract], list[StagedWidgetSpec]]:
    """Resolve the single collapsed presentation contract and live specs for the turn."""
    live_specs: list[StagedWidgetSpec] = []
    roles: list[PresentationRole] = []
    for spec in specs:
        if not is_widget_live(state, spec):
            continue
        live_specs.append(spec)
        if bool(state.get(spec.revived_key)):
            roles.append(PresentationRole.REPRISE)
        else:
            roles.append(spec.presentation_role)
    return contract_for_roles(roles), live_specs


@dataclass(frozen=True)
class EmissionOutcome:
    """Audit result for one widget during a flush pass."""

    name: str
    emitted: bool
    reason: str
    widget_id: Optional[str] = None


def emit_staged_widgets(
    ctx: Any,
    registry: StagedWidgetRegistry,
) -> list[EmissionOutcome]:
    """Flush all live staged widgets in deterministic order from one context.

    Writes `ui:emitted:<name> = True` (a session-scoped state delta) for every emitted
    widget so ADK's `base_agent` always emits the event instead of dropping render-only
    actions silently.
    """
    from google.adk.events.ui_widget import UiWidget

    state = ctx.state
    outcomes: list[EmissionOutcome] = []
    emitted_ids: set[str] = set()

    for spec in registry.specs:
        reason = blocking_reason(state, spec)
        if reason is not None:
            outcomes.append(EmissionOutcome(spec.name, False, reason))
            continue

        payload = register_payload(state, spec)
        try:
            if spec.renderer is not None:
                widget = spec.renderer(payload, spec)
            else:
                widget = UiWidget(
                    id=f"staged-{spec.surface_id}-{spec.name}",
                    provider=spec.provider,
                    payload=payload,
                )
        except Exception as exc:
            logger.warning("Failed building staged widget '%s': %s", spec.name, exc)
            outcomes.append(EmissionOutcome(spec.name, False, RENDER_FAILED))
            continue

        widget_id = str(getattr(widget, "id", "") or f"staged-{spec.surface_id}-{spec.name}")
        if widget_id in emitted_ids:
            outcomes.append(
                EmissionOutcome(spec.name, False, DUPLICATE_WIDGET_ID, widget_id=widget_id)
            )
            continue

        try:
            ctx.render_ui_widget(widget)
        except Exception as exc:
            logger.warning("Failed rendering staged widget '%s': %s", spec.name, exc)
            outcomes.append(
                EmissionOutcome(spec.name, False, RENDER_FAILED, widget_id=widget_id)
            )
            continue

        emitted_ids.add(widget_id)
        # Session-scoped write guarantees both dedupe and `state.has_delta() == True`.
        state[spec.emitted_key] = True
        outcomes.append(EmissionOutcome(spec.name, True, EMITTED, widget_id=widget_id))

    return outcomes


def _response_has_function_call(llm_response: LlmResponse) -> bool:
    content = getattr(llm_response, "content", None)
    for part in getattr(content, "parts", None) or ():
        if getattr(part, "function_call", None) is not None:
            return True
    return False


def _response_has_visible_text(llm_response: LlmResponse) -> bool:
    content = getattr(llm_response, "content", None)
    for part in getattr(content, "parts", None) or ():
        if getattr(part, "thought", False):
            continue
        txt = getattr(part, "text", None)
        if txt and str(txt).strip():
            return True
    return False


def _parse_widget_spec(raw: StagedWidgetSpec | Mapping[str, Any]) -> StagedWidgetSpec:
    if isinstance(raw, StagedWidgetSpec):
        return raw
    if not isinstance(raw, Mapping):
        raise ValueError(f"Unsupported staged widget spec type: {type(raw).__name__}")
    name = str(raw.get("name") or "").strip()
    surface_id = str(raw.get("surface_id") or name or "main").strip()
    raw_role = str(raw.get("presentation_role") or PresentationRole.DATA_PRIMARY.value).strip().lower()
    role = PresentationRole(raw_role)
    companion = str(raw.get("default_companion") or "Here are the updated details on screen.").strip()
    provider = str(raw.get("provider") or "a2ui").strip() or "a2ui"
    renderer = raw.get("renderer") if callable(raw.get("renderer")) else None
    return StagedWidgetSpec(
        name=name,
        surface_id=surface_id,
        presentation_role=role,
        default_companion=companion,
        provider=provider,
        renderer=renderer,
    )


class StagedA2uiPlugin(BasePlugin):
    """ADK `BasePlugin` coordinating staged A2UI widgets and companion text contracts."""

    def __init__(
        self,
        *,
        widgets: Sequence[StagedWidgetSpec | Mapping[str, Any]] = (),
        name: str = "staged_a2ui_plugin",
    ) -> None:
        super().__init__(name=name)
        parsed = [_parse_widget_spec(w) for w in widgets]
        self._registry = StagedWidgetRegistry(parsed)
        self._emit_ui_widgets = True
        self.last_outcomes: list[EmissionOutcome] = []

    @property
    def registry(self) -> StagedWidgetRegistry:
        return self._registry

    async def before_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> Optional[LlmResponse]:
        if not self._registry.specs:
            return None
        state = getattr(callback_context, "state", None)
        if state is None:
            return None
        contract, _live = resolve_turn_contract(state, self._registry.specs)
        block = instruction_for_contract(contract)
        if not block:
            return None
        cfg = llm_request.config
        if cfg is None:
            cfg = types.GenerateContentConfig()
            llm_request.config = cfg
        existing = cfg.system_instruction
        if isinstance(existing, str):
            if block not in existing:
                cfg.system_instruction = f"{existing}\n\n{block}" if existing.strip() else block
        elif existing is None:
            cfg.system_instruction = block
        else:
            llm_request.append_instructions([block])
        return None

    async def after_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_response: LlmResponse,
    ) -> Optional[LlmResponse]:
        if not self._registry.specs:
            return None
        if getattr(llm_response, "partial", False):
            return None
        if _response_has_function_call(llm_response) or _response_has_visible_text(llm_response):
            return None
        state = getattr(callback_context, "state", None)
        if state is None:
            return None
        _contract, live_specs = resolve_turn_contract(state, self._registry.specs)
        if not live_specs:
            return None
        companion = live_specs[0].default_companion or "Here are the updated details on screen."
        existing_content = getattr(llm_response, "content", None)
        existing_parts = list(getattr(existing_content, "parts", None) or ())
        existing_parts.append(types.Part.from_text(text=companion))
        new_content = types.Content(role="model", parts=existing_parts)
        return llm_response.model_copy(update={"content": new_content})

    async def after_agent_callback(
        self,
        *,
        callback_context: CallbackContext,
    ) -> Optional[types.Content]:
        if not self._registry.specs:
            self.last_outcomes = []
            return None
        self.last_outcomes = emit_staged_widgets(callback_context, self._registry)
        return None
