"""Lightweight runtime streaming invariant monitor for detecting silent regressions."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import time
from typing import Any, Optional

from ag_ui.core import BaseEvent, EventType

from saas_agent.api_gateway.routers.usage import STREAM_INVARIANT_VIOLATIONS_TOTAL

logger = logging.getLogger(__name__)

_VISIBLE_FIRST_EVENT_TYPES: frozenset[str] = frozenset(
    {
        EventType.TEXT_MESSAGE_CONTENT.value,
        EventType.TEXT_MESSAGE_CHUNK.value,
        EventType.REASONING_MESSAGE_CONTENT.value,
        EventType.REASONING_MESSAGE_CHUNK.value,
        EventType.TOOL_CALL_START.value,
        EventType.ACTIVITY_SNAPSHOT.value,
    }
)


class RunStreamInvariantMonitor:
    """Observes sanitized AG-UI events per Run and flags silent streaming anomalies.

    Purely observational: never raises or alters emitted events.
    """

    def __init__(
        self,
        *,
        run_id: Any,
        model_provider: str,
        started_mono: Optional[float] = None,
        slow_start_threshold_seconds: float = 5.0,
    ) -> None:
        self._run_id = str(run_id)
        self._model_provider = str(model_provider or "unknown")
        self._started_mono = (
            float(started_mono) if started_mono is not None else time.monotonic()
        )
        self._slow_start_threshold_seconds = float(slow_start_threshold_seconds)

        self.opened_tool_call_ids: set[str] = set()
        self.closed_tool_call_ids: set[str] = set()
        self.text_message_started: int = 0
        self.text_message_ended: int = 0
        self.progress_events_count: int = 0
        self.native_tool_progress_count: int = 0
        self.native_tool_result_count: int = 0
        self.provider_tool_usage_calls: int = 0
        self.first_visible_mono: Optional[float] = None

    def observe(self, event: BaseEvent, *, now_mono: Optional[float] = None) -> None:
        """Record a single sanitized AG-UI event without mutating it."""
        ev_type = (
            event.type.value
            if isinstance(event.type, EventType)
            else str(getattr(event, "type", ""))
        )
        ts = float(now_mono) if now_mono is not None else time.monotonic()
        if self.first_visible_mono is None and ev_type in _VISIBLE_FIRST_EVENT_TYPES:
            self.first_visible_mono = ts

        if ev_type == EventType.TOOL_CALL_START.value:
            tc_id = getattr(event, "tool_call_id", None)
            if tc_id:
                self.opened_tool_call_ids.add(str(tc_id))
        elif ev_type == EventType.TOOL_CALL_END.value:
            tc_id = getattr(event, "tool_call_id", None)
            if tc_id:
                self.closed_tool_call_ids.add(str(tc_id))
        elif ev_type == EventType.TEXT_MESSAGE_START.value:
            self.text_message_started += 1
        elif ev_type == EventType.TEXT_MESSAGE_END.value:
            self.text_message_ended += 1
        elif ev_type == EventType.ACTIVITY_SNAPSHOT.value:
            if getattr(event, "activity_type", None) == "PROGRESS":
                self.progress_events_count += 1
        elif ev_type == EventType.CUSTOM.value:
            name = getattr(event, "name", None)
            value = getattr(event, "value", None)
            if name == "provider_native_tool_progress":
                if not (
                    isinstance(value, Mapping)
                    and str(value.get("tool_type") or "") == "annotation"
                ):
                    self.native_tool_progress_count += 1
            elif name == "provider_native_tool_result":
                self.native_tool_result_count += 1
            elif name == "provider_tool_usage" and isinstance(value, Mapping):
                for k, v in value.items():
                    if str(k).endswith("_calls") and isinstance(v, int) and not isinstance(v, bool):
                        self.provider_tool_usage_calls += v

    def finalize(
        self,
        *,
        llm_calls: int = 0,
        total_tokens: int = 0,
        provider_tool_usage: Optional[Mapping[str, Any]] = None,
        is_cancelled_or_error: bool = False,
    ) -> list[str]:
        """Evaluate completion invariants, emit warnings & Prometheus counters, and return violations."""
        if is_cancelled_or_error:
            return []

        usage_calls = self.provider_tool_usage_calls
        if isinstance(provider_tool_usage, Mapping):
            mapped_calls = sum(
                int(v)
                for k, v in provider_tool_usage.items()
                if str(k).endswith("_calls") and isinstance(v, int) and not isinstance(v, bool)
            )
            usage_calls = max(usage_calls, mapped_calls)

        violations: list[str] = []
        if (self.native_tool_result_count > 0 or usage_calls > 0) and (
            self.native_tool_progress_count == 0
        ):
            violations.append("native_tool_missing_progress")

        unclosed_tools = self.opened_tool_call_ids - self.closed_tool_call_ids
        if unclosed_tools:
            violations.append("unbalanced_tool_calls")

        if self.text_message_started > self.text_message_ended:
            violations.append("unbalanced_text_messages")

        if llm_calls > 0 and total_tokens == 0:
            violations.append("zero_tokens_with_llm_calls")

        if (
            self.first_visible_mono is not None
            and (self.first_visible_mono - self._started_mono)
            >= self._slow_start_threshold_seconds
            and self.progress_events_count == 0
        ):
            violations.append("slow_first_event_without_progress")

        for inv in violations:
            STREAM_INVARIANT_VIOLATIONS_TOTAL.labels(
                model_provider=self._model_provider,
                invariant=inv,
            ).inc()
            logger.warning(
                "Runtime stream invariant violation: invariant=%s run_id=%s provider=%s "
                "native_progress=%d native_result=%d usage_calls=%d unclosed_tools=%d "
                "text_started=%d text_ended=%d llm_calls=%d total_tokens=%d progress=%d",
                inv,
                self._run_id,
                self._model_provider,
                self.native_tool_progress_count,
                self.native_tool_result_count,
                usage_calls,
                len(unclosed_tools),
                self.text_message_started,
                self.text_message_ended,
                llm_calls,
                total_tokens,
                self.progress_events_count,
            )
        return violations
