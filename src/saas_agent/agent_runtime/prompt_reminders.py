"""Prefix-Cache Friendly Volatile `<system-reminder>` Tail Plugin.

Adapted from Google's official `adk-recipes` `long-horizon-harness`
(`horizon/conversation/reminders.py`). Keeps stable instructions inside ADK's
`static_instruction` / `system_instruction` untouched so prompt caches remain
byte-stable across turns, while volatile context (user profile narrative, UTC date,
iteration budget warning, last tool error, and optional state keys) rides at the
tail of `llm_request.contents`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import logging
from typing import Any, Optional

from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins import BasePlugin
from google.genai import types

from saas_agent.agent_runtime.artifact_service import _parse_adk_scope
from saas_agent.agent_runtime.guardrails import (
    HALT_HANDOFF_DELIVERED_KEY,
    ITERATION_COUNT_KEY,
    LAST_ERROR_STATE_KEY,
)
from saas_agent.domain.exceptions import DomainError
from saas_agent.memory_engine.dream_review import render_user_profile

logger = logging.getLogger(__name__)

REMINDER_OPEN = "<system-reminder>"
REMINDER_CLOSE = "</system-reminder>"
USER_PROFILE_CACHE_STATE_KEY = "temp:_saas_user_profile"


def _wrap_reminder(body: str) -> str:
    return f"{REMINDER_OPEN}\n{body.strip()}\n{REMINDER_CLOSE}"


def build_budget_reminder(
    *,
    iteration: int,
    max_iterations: int,
    warn_at_remaining: int = 5,
) -> Optional[str]:
    """Return a wrap-up reminder when remaining iterations fall within `warn_at_remaining`."""
    if max_iterations <= 0:
        return None
    remaining = max_iterations - iteration
    if remaining > warn_at_remaining:
        return None
    remaining = max(0, remaining)
    return _wrap_reminder(
        f"Iteration budget running low: {remaining} of {max_iterations} "
        "model calls remain before this turn is halted. Wrap up — finish the "
        "current step and deliver your result rather than starting new work."
    )


def build_error_reminder(
    *,
    last_error: Optional[str],
    max_error_chars: int = 800,
) -> Optional[str]:
    """Return a truncated diagnostic nudge for the most recent tool failure."""
    if not last_error:
        return None
    text = str(last_error)
    if len(text) > max_error_chars:
        text = text[:max_error_chars] + " […truncated]"
    return _wrap_reminder(
        f"Your last tool call failed: {text}\n"
        "Before retrying, diagnose the cause carefully instead of repeating "
        "the exact same call."
    )


def build_volatile_reminder(
    *,
    state: Optional[Mapping[str, Any]] = None,
    user_profile: Any = None,
    include_date: bool = True,
    state_keys: Optional[Sequence[str]] = None,
    now_utc: Optional[datetime] = None,
) -> Optional[str]:
    """Assemble the trailing volatile reminder block without touching system_instruction."""
    sections: list[str] = []
    profile_block = render_user_profile(user_profile, include_lists=False)
    if profile_block:
        sections.append(profile_block)

    if state and state_keys:
        kv_lines: list[str] = []
        for raw_key in state_keys:
            key = str(raw_key).strip()
            if not key or key not in state:
                continue
            val = state.get(key)
            if val is None or val == "":
                continue
            kv_lines.append(f"- {key}: {val}")
        if kv_lines:
            sections.append("Context:\n" + "\n".join(kv_lines))

    if include_date:
        ts = now_utc or datetime.now(timezone.utc)
        sections.append(f"Today is {ts.strftime('%Y-%m-%d')} (UTC).")

    if not sections:
        return None
    return _wrap_reminder("\n\n".join(sections))


class VolatileReminderPlugin(BasePlugin):
    """ADK `BasePlugin` appending volatile context reminders to `llm_request.contents` tail."""

    def __init__(
        self,
        *,
        name: str = "volatile_reminder_plugin",
        include_date: bool = True,
        include_user_profile: bool = True,
        include_budget_warning: bool = True,
        max_iterations: Optional[int] = None,
        warn_at_remaining: int = 5,
        include_last_error: bool = True,
        max_error_chars: int = 800,
        state_keys: Optional[Sequence[str]] = None,
    ) -> None:
        if warn_at_remaining < 0:
            raise DomainError(
                f"VolatileReminderPlugin.warn_at_remaining must be >= 0; got {warn_at_remaining}"
            )
        if max_error_chars < 64:
            raise DomainError(
                f"VolatileReminderPlugin.max_error_chars must be >= 64; got {max_error_chars}"
            )
        if max_iterations is not None and max_iterations < 1:
            raise DomainError(
                f"VolatileReminderPlugin.max_iterations must be >= 1; got {max_iterations}"
            )
        super().__init__(name=name)
        self._include_date = bool(include_date)
        self._include_user_profile = bool(include_user_profile)
        self._include_budget_warning = bool(include_budget_warning)
        self._max_iterations = int(max_iterations) if max_iterations is not None else None
        self._warn_at_remaining = int(warn_at_remaining)
        self._include_last_error = bool(include_last_error)
        self._max_error_chars = int(max_error_chars)
        self._state_keys = tuple(str(k).strip() for k in (state_keys or ()) if str(k).strip())

    async def _load_user_profile_once(self, state: Any) -> Any:
        if USER_PROFILE_CACHE_STATE_KEY in state:
            return state.get(USER_PROFILE_CACHE_STATE_KEY)

        from saas_agent.agent_runtime.plugins import get_current_compaction_observer

        observer = get_current_compaction_observer()
        mem_svc = getattr(observer, "memory_service", None) if observer else None
        get_profile_fn = getattr(mem_svc, "get_user_profile", None) if mem_svc else None
        if not callable(get_profile_fn):
            return None

        adk_app_name = getattr(observer, "adk_app_name", None)
        adk_user_id = getattr(observer, "adk_user_id", None)
        if not adk_app_name or not adk_user_id:
            return None
        try:
            app_id, user_id = _parse_adk_scope(adk_app_name, adk_user_id)
            profile = await get_profile_fn(app_id=app_id, user_id=user_id)
        except Exception:
            logger.debug("VolatileReminderPlugin failed to load user profile safely", exc_info=True)
            return None
        cached = (
            profile.model_dump()
            if hasattr(profile, "model_dump")
            else (dict(profile) if isinstance(profile, Mapping) else None)
        )
        state[USER_PROFILE_CACHE_STATE_KEY] = cached
        return cached

    async def before_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> Optional[LlmResponse]:
        state = callback_context.state
        # Yield to RuntimeGuardrailsPlugin's graceful handoff prompt so it stays last.
        if state.get(HALT_HANDOFF_DELIVERED_KEY):
            return None

        reminders: list[str] = []

        user_profile = (
            await self._load_user_profile_once(state)
            if self._include_user_profile
            else None
        )
        volatile_block = build_volatile_reminder(
            state=state,
            user_profile=user_profile,
            include_date=self._include_date,
            state_keys=self._state_keys,
        )
        if volatile_block:
            reminders.append(volatile_block)

        if self._include_budget_warning and self._max_iterations is not None:
            iteration = int(state.get(ITERATION_COUNT_KEY, 0) or 0)
            budget_block = build_budget_reminder(
                iteration=iteration,
                max_iterations=self._max_iterations,
                warn_at_remaining=self._warn_at_remaining,
            )
            if budget_block:
                reminders.append(budget_block)

        if self._include_last_error:
            last_err = state.get(LAST_ERROR_STATE_KEY)
            if last_err:
                err_block = build_error_reminder(
                    last_error=str(last_err),
                    max_error_chars=self._max_error_chars,
                )
                if err_block:
                    reminders.append(err_block)

        if not reminders:
            return None

        contents = list(getattr(llm_request, "contents", None) or [])
        transient_list = getattr(llm_request, "_transient_user_contents", None)
        for text in reminders:
            reminder_content = types.Content(
                role="user", parts=[types.Part.from_text(text=text)]
            )
            contents.append(reminder_content)
            if isinstance(transient_list, list):
                transient_list.append(reminder_content)
        llm_request.contents = contents
        return None


__all__ = [
    "REMINDER_CLOSE",
    "REMINDER_OPEN",
    "USER_PROFILE_CACHE_STATE_KEY",
    "VolatileReminderPlugin",
    "build_budget_reminder",
    "build_error_reminder",
    "build_volatile_reminder",
]
