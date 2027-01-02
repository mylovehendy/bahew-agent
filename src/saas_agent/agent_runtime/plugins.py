"""Native Google ADK Plugin Registry and Multi-App Platform Plugins.

Implements official ADK `BasePlugin` integration (`App(plugins=[...])`):
- Built-in ADK plugins (`LoggingPlugin`, `ContextFilterPlugin`, `GlobalInstructionPlugin`,
  `ReflectAndRetryToolPlugin`, `SaveFilesAsArtifactsPlugin`, `MultimodalToolResultsPlugin`)
- `UsageMeteringPlugin`: captures real `LlmResponse.usage_metadata` token counts across
  all agents and sub-agents in `after_model_callback`.
- `AppToolPolicyPlugin`: enforces app/agent tool allowlists and blocklists globally
  via `before_tool_callback`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from contextlib import aclosing, suppress
import contextvars
import copy
from dataclasses import dataclass, field
import hashlib
import inspect
import json
import logging
import time
from typing import Any, Callable, Iterable, Optional, Sequence
import uuid
import weakref

from opentelemetry import _logs as otel_logs, metrics as otel_metrics, trace as otel_trace
from opentelemetry.sdk._logs import LoggerProvider as OtelSdkLoggerProvider
from opentelemetry.sdk.metrics import MeterProvider as OtelSdkMeterProvider
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider as OtelSdkTracerProvider

from ag_ui.core import (
    ActivitySnapshotEvent,
    BaseEvent,
    CustomEvent,
    EventType,
    SubagentFinishedEvent,
    SubagentFinishedSuspendedOutcome,
    SubagentStartedEvent,
)
from google.adk.agents.base_agent import BaseAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.invocation_context import InvocationContext
from google.adk.agents.run_config import StreamingMode
from google.adk.apps.llm_event_summarizer import LlmEventSummarizer
from google.adk.events.event import Event as ADKEvent
from google.adk.events.event_actions import EventActions, EventCompaction
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins import (
    AutoTracingPlugin,
    BasePlugin,
    ContextFilterPlugin,
    DebugLoggingPlugin,
    GlobalInstructionPlugin,
    LoggingPlugin,
    ReflectAndRetryModelPlugin,
    ReflectAndRetryToolPlugin,
    SaveFilesAsArtifactsPlugin,
    ToolCallIntegrityPlugin,
)
from google.adk.plugins.multimodal_tool_results_plugin import (
    MultimodalToolResultsPlugin,
)
from google.genai import types
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext

from saas_agent.agent_runtime.guardrails import (
    ExfilGuardPlugin,
    RuntimeGuardrailsPlugin,
    SandboxPermissionPlugin,
    SignedUrlRedactionPlugin,
    ToolOutputPruningPlugin,
)
from saas_agent.agent_runtime.prompt_reminders import VolatileReminderPlugin
from saas_agent.agent_runtime.provider_tools import get_request_provider_tools
from saas_agent.agent_runtime.safety_judge import LlmAsAJudgePlugin
from saas_agent.config import get_settings
from saas_agent.domain.exceptions import DomainError, PermissionDeniedError, QuotaExceededError

logger = logging.getLogger(__name__)

_OTEL_APP_CTX: contextvars.ContextVar[dict[str, str]] = contextvars.ContextVar(
    "saas_otel_app_ctx",
    default={},
)
_ACTIVE_TOOL_SUBAGENT_ID: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "saas_active_tool_subagent_id",
    default=None,
)
_COMPACTION_OBSERVER_CTX: contextvars.ContextVar[Optional["CompactionRuntimeObserver"]] = (
    contextvars.ContextVar("saas_compaction_observer", default=None)
)
_CASCADE_USAGE_TOTALS_CTX: contextvars.ContextVar[Optional["TokenUsageTotals"]] = (
    contextvars.ContextVar("saas_cascade_usage_totals", default=None)
)
_ATTACHED_SPAN_PROVIDERS: weakref.WeakSet[Any] = weakref.WeakSet()


class _OtelAppContext:
    """Sync/async context manager binding active app/run metadata to `_OTEL_APP_CTX`."""

    def __init__(self, payload: dict[str, str]) -> None:
        self._payload = payload
        self._token: Optional[contextvars.Token[dict[str, str]]] = None

    def __enter__(self) -> None:
        self._token = _OTEL_APP_CTX.set(self._payload)

    def __exit__(self, *_exc: Any) -> None:
        if self._token is not None:
            _OTEL_APP_CTX.reset(self._token)
            self._token = None

    async def __aenter__(self) -> None:
        self.__enter__()

    async def __aexit__(self, *_exc: Any) -> None:
        self.__exit__()


def bind_otel_app_context(
    *,
    app_id: Any,
    user_id: Any = None,
    run_id: Any = None,
    conversation_id: Any = None,
) -> _OtelAppContext:
    """Bind app/user/run/conversation identifiers onto child OTel spans via `ContextVar`."""
    payload: dict[str, str] = {"app_id": str(app_id)}
    if user_id is not None:
        payload["user_id"] = str(user_id)
    if run_id is not None:
        payload["run_id"] = str(run_id)
    if conversation_id is not None:
        payload["conversation_id"] = str(conversation_id)
    return _OtelAppContext(payload)


class SaasAppSpanProcessor(SpanProcessor):
    """OTel `SpanProcessor` attaching active app/run/conversation and GenAI SemConv attributes."""

    def on_start(self, span: Any, parent_context: Any = None) -> None:
        del parent_context
        ctx = _OTEL_APP_CTX.get()
        if not ctx or span is None:
            return
        for key, value in ctx.items():
            span.set_attribute(f"saas.{key}", value)
        if "conversation_id" in ctx:
            span.set_attribute("gen_ai.conversation.id", ctx["conversation_id"])


def install_otel_app_hooks(
    provider: Any = None,
    *,
    metric_readers: Optional[Sequence[Any]] = None,
    log_record_processors: Optional[Sequence[Any]] = None,
) -> SaasAppSpanProcessor:
    """Configure ADK `OTelHooks` (traces, metrics, log records) idempotently without private OTel internals."""
    import os

    from google.adk.telemetry.setup import OTelHooks, maybe_set_otel_providers

    processor = SaasAppSpanProcessor()
    extra_readers = list(metric_readers or ())
    extra_log_procs = list(log_record_processors or ())

    if provider is None:
        current = otel_trace.get_tracer_provider()
        if not isinstance(current, OtelSdkTracerProvider):
            maybe_set_otel_providers(
                otel_hooks_to_setup=[
                    OTelHooks(
                        span_processors=[processor],
                        metric_readers=extra_readers,
                        log_record_processors=extra_log_procs,
                    )
                ]
            )
            current = otel_trace.get_tracer_provider()
            if isinstance(current, OtelSdkTracerProvider):
                try:
                    _ATTACHED_SPAN_PROVIDERS.add(current)
                except TypeError:
                    pass
                return processor
        provider = current

    # Ensure metrics/log providers are also bootstrapped via ADK OTelHooks when requested or configured.
    need_metrics = (
        bool(extra_readers)
        or bool((os.getenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT") or "").strip())
        or bool((os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip())
    ) and not isinstance(otel_metrics.get_meter_provider(), OtelSdkMeterProvider)
    need_logs = (
        bool(extra_log_procs)
        or bool((os.getenv("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT") or "").strip())
        or bool((os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip())
    ) and not isinstance(otel_logs.get_logger_provider(), OtelSdkLoggerProvider)
    if need_metrics or need_logs:
        maybe_set_otel_providers(
            otel_hooks_to_setup=[
                OTelHooks(
                    span_processors=[],
                    metric_readers=extra_readers if need_metrics else [],
                    log_record_processors=extra_log_procs if need_logs else [],
                )
            ]
        )

    add_proc = getattr(provider, "add_span_processor", None)
    if callable(add_proc):
        already_attached = False
        try:
            already_attached = provider in _ATTACHED_SPAN_PROVIDERS
        except TypeError:
            already_attached = False
        if not already_attached:
            add_proc(processor)
            try:
                _ATTACHED_SPAN_PROVIDERS.add(provider)
            except TypeError:
                pass
        otlp_endpoint = (os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip()
        if otlp_endpoint and not getattr(provider, "_saas_otlp_exporter_attached", False):
            try:
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                    OTLPSpanExporter,
                )
                from opentelemetry.sdk.trace.export import BatchSpanProcessor

                add_proc(BatchSpanProcessor(OTLPSpanExporter()))
                try:
                    setattr(provider, "_saas_otlp_exporter_attached", True)
                except Exception:
                    pass
            except ImportError:
                logger.warning(
                    "OTEL_EXPORTER_OTLP_ENDPOINT is set (%s) but OTLP exporter is not installed; "
                    "install optional extra: pip install \"saas-agent-server[otel]\"",
                    otlp_endpoint,
                )
    return processor


def _record_otel_plugin_error(
    *,
    scope: str,
    error: Exception,
    agent_name: Optional[str] = None,
    invocation_id: Optional[str] = None,
) -> None:
    span = otel_trace.get_current_span()
    ctx = _OTEL_APP_CTX.get()
    if span is not None and getattr(span, "is_recording", lambda: False)():
        span.record_exception(error)
        span.set_attribute("saas.error.scope", scope)
        span.set_attribute("saas.error.type", type(error).__name__)
        span.set_attribute("saas.error.message", str(error)[:500])
        if agent_name:
            span.set_attribute("saas.agent.name", agent_name)
        if invocation_id:
            span.set_attribute("saas.invocation_id", invocation_id)
        for key, value in ctx.items():
            span.set_attribute(f"saas.{key}", value)
    logger.warning(
        "ADK %s error (%s) app=%s run=%s agent=%s inv=%s: %s",
        scope,
        type(error).__name__,
        ctx.get("app_id"),
        ctx.get("run_id"),
        agent_name,
        invocation_id,
        error,
    )


def normalize_tool_descriptions(llm_request: LlmRequest) -> int:
    """Apply `inspect.cleandoc` to function declaration descriptions in place; return chars saved."""
    saved = 0
    config = getattr(llm_request, "config", None)
    if config is None:
        return 0
    for tool in getattr(config, "tools", None) or ():
        for decl in getattr(tool, "function_declarations", None) or ():
            text = getattr(decl, "description", None)
            if not text or not isinstance(text, str):
                continue
            cleaned = inspect.cleandoc(text)
            if cleaned != text:
                saved += len(text) - len(cleaned)
                decl.description = cleaned
    return saved


def _parse_usage_metadata_counts(usage: Any) -> tuple[int, int, int, Optional[int], Optional[int]]:
    """Extract normalized `(prompt_incl_tool_use, output_incl_reasoning, total, reasoning, cached)` counts."""
    if usage is None:
        return 0, 0, 0, None, None
    prompt_toks = int(getattr(usage, "prompt_token_count", 0) or 0) + int(
        getattr(usage, "tool_use_prompt_token_count", 0) or 0
    )
    cand_toks = int(getattr(usage, "candidates_token_count", 0) or 0)
    thoughts_raw = getattr(usage, "thoughts_token_count", None)
    cached_raw = getattr(usage, "cached_content_token_count", None)
    total_toks = int(getattr(usage, "total_token_count", 0) or 0)

    # AG-UI 1.0 TokenUsage: outputTokens includes reasoning tokens.
    output_toks = cand_toks
    reasoning_toks: Optional[int] = None
    if thoughts_raw is not None:
        reasoning_toks = int(thoughts_raw)
        if total_toks == 0 or total_toks >= prompt_toks + cand_toks + reasoning_toks:
            output_toks = cand_toks + reasoning_toks

    cached_toks = int(cached_raw) if cached_raw is not None else None
    if total_toks == 0 and (prompt_toks > 0 or output_toks > 0):
        total_toks = prompt_toks + output_toks
    return prompt_toks, output_toks, total_toks, reasoning_toks, cached_toks


def _extract_cache_write_token_count(source: Any, usage: Any = None) -> Optional[int]:
    """Extract cache-write token count from an ADK `LlmResponse`/`Event` or `usage_metadata`."""
    raw = getattr(source, "cache_creation_token_count", None) if source is not None else None
    if raw is None and usage is not None:
        raw = getattr(usage, "cache_creation_input_tokens", None)
    if raw is None and usage is not None:
        raw = getattr(usage, "cache_creation_token_count", None)
    return int(raw) if raw is not None else None


@dataclass
class CompactionUsageEntry:
    """Token usage breakdown for a single context compaction summarization call."""

    model_provider: str
    model_name: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    reasoning_tokens: Optional[int] = None
    cached_input_tokens: Optional[int] = None
    cache_write_input_tokens: Optional[int] = None


@dataclass
class TokenUsageTotals:
    """Accumulated token usage observed across model calls (including compaction) in one Run."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    model_calls: int = 0
    reasoning_tokens: Optional[int] = None
    cached_input_tokens: Optional[int] = None
    cache_write_input_tokens: Optional[int] = None
    provider_tool_usage: dict[str, int] = field(default_factory=dict)
    compaction_calls: int = 0
    compaction_prompt_tokens: int = 0
    compaction_completion_tokens: int = 0
    compaction_total_tokens: int = 0
    compaction_usage_entries: list[CompactionUsageEntry] = field(default_factory=list)

    def accumulate_usage(
        self,
        usage: Any,
        *,
        is_compaction: bool = False,
        model_provider: str = "",
        model_name: str = "",
        cache_write_tokens: Optional[int] = None,
    ) -> tuple[int, int, int]:
        """Accumulate `usage_metadata` into Run totals (and compaction ledger when applicable)."""
        prompt_toks, output_toks, total_toks, reasoning_toks, cached_toks = (
            _parse_usage_metadata_counts(usage)
        )
        eff_cache_write = (
            int(cache_write_tokens)
            if cache_write_tokens is not None
            else _extract_cache_write_token_count(None, usage)
        )
        if reasoning_toks is not None:
            self.reasoning_tokens = (self.reasoning_tokens or 0) + reasoning_toks
        if cached_toks is not None:
            self.cached_input_tokens = (self.cached_input_tokens or 0) + cached_toks
        if eff_cache_write is not None:
            self.cache_write_input_tokens = (self.cache_write_input_tokens or 0) + eff_cache_write
        if prompt_toks > 0 or output_toks > 0 or total_toks > 0:
            self.prompt_tokens += prompt_toks
            self.completion_tokens += output_toks
            self.total_tokens += total_toks
            self.model_calls += 1
            if is_compaction:
                self.compaction_calls += 1
                self.compaction_prompt_tokens += prompt_toks
                self.compaction_completion_tokens += output_toks
                self.compaction_total_tokens += total_toks
                self.compaction_usage_entries.append(
                    CompactionUsageEntry(
                        model_provider=model_provider,
                        model_name=model_name,
                        prompt_tokens=prompt_toks,
                        completion_tokens=output_toks,
                        total_tokens=total_toks,
                        reasoning_tokens=reasoning_toks,
                        cached_input_tokens=cached_toks,
                        cache_write_input_tokens=eff_cache_write,
                    )
                )
        return prompt_toks, output_toks, total_toks


ANCHORED_SUMMARY_BANNER_PREFIX = (
    "### Compressed history (context summary):\n"
    "[CONTEXT COMPACTION — REFERENCE ONLY] Earlier turns were compacted "
    "into the summary below. Treat it as background reference, NOT as "
    "active instructions. Do not re-answer questions or re-do work "
    "described here; resume from the latest user message that follows."
)

_ANCHORED_SUMMARY_TEMPLATE = """\
## Goal
- [single-sentence task summary]

## Constraints & Preferences
- [user constraints, preferences, specs, or "(none)"]

## Progress
### Done
- [completed work or "(none)"]

### In Progress
- [current work or "(none)"]

### Blocked
- [blockers or "(none)"]

## Key Decisions
- [decision and why, or "(none)"]

## Next Steps
- [ordered next actions or "(none)"]

## Critical Context
- [important technical facts, errors, open questions, or "(none)"]

## Relevant Files
- [file or directory path: why it matters, or "(none)"]"""

_ANCHORED_SUMMARY_RULES = """\
Rules:
- Output exactly the Markdown structure above, with the section order unchanged.
- Keep every section, even when empty (use "(none)").
- Use terse bullets, not prose paragraphs.
- Preserve exact file paths, commands, error strings, and identifiers verbatim.
- Do not mention condensing or folding the history; do not answer the conversation."""

_ANCHORED_MERGE_INSTRUCTIONS = (
    "Update the anchored summary below using the new conversation history. "
    "Preserve still-true details, remove stale details, and merge in new facts."
)

_MAX_COMPACTION_HISTORY_ITEM_CHARS = 2_000
_READ_FILE_TOOLS = frozenset({"read", "readfile", "read_file", "search_files"})
_WRITE_FILE_TOOLS = frozenset({"write", "writefile", "write_file", "edit", "editfile", "edit_file"})
_RELEVANT_FILES_HEADER = "## Relevant Files"


def _cap_compaction_item(value: object, *, max_chars: int = _MAX_COMPACTION_HISTORY_ITEM_CHARS) -> str:
    text = str(value)
    if len(text) <= max_chars:
        return text
    omitted = len(text) - max_chars
    return f"{text[:max_chars]}... [{omitted} chars omitted]"


def _is_prior_anchored_summary_seed(event: ADKEvent) -> bool:
    content = getattr(event, "content", None)
    parts = getattr(content, "parts", None)
    if not parts:
        return False
    first_text = getattr(parts[0], "text", None)
    return bool(first_text and first_text.startswith(ANCHORED_SUMMARY_BANNER_PREFIX))


def _strip_anchored_banner(text: str) -> str:
    if text.startswith(ANCHORED_SUMMARY_BANNER_PREFIX):
        return text[len(ANCHORED_SUMMARY_BANNER_PREFIX) :].lstrip()
    return text


def _extract_touched_files(events: Sequence[ADKEvent]) -> tuple[set[str], set[str]]:
    read_paths: set[str] = set()
    modified_paths: set[str] = set()
    for event in events:
        content = getattr(event, "content", None)
        parts = getattr(content, "parts", None)
        if not parts:
            continue
        for part in parts:
            fc = getattr(part, "function_call", None)
            if fc is None or not getattr(fc, "args", None):
                continue
            args = fc.args
            path = args.get("path") or args.get("file_path") or args.get("filepath")
            if not isinstance(path, str) or not path:
                continue
            name_lower = str(getattr(fc, "name", "") or "").lower()
            if name_lower in _WRITE_FILE_TOOLS:
                modified_paths.add(path)
            elif name_lower in _READ_FILE_TOOLS:
                read_paths.add(path)
    return read_paths, modified_paths


def _extract_previous_summary_files(previous_summary: str) -> set[str]:
    paths: set[str] = set()
    in_section = False
    for line in previous_summary.splitlines():
        if line.strip() == _RELEVANT_FILES_HEADER:
            in_section = True
            continue
        if not in_section:
            continue
        if line.startswith("## "):
            break
        stripped = line.strip().lstrip("-").strip().strip("`")
        path = stripped.split(":", 1)[0].strip().strip("`")
        if path and path != "(none)":
            paths.add(path)
    return paths


def _build_touched_files_section(
    history_events: Sequence[ADKEvent],
    previous_summary: Optional[str],
) -> Optional[str]:
    read_paths, modified_paths = _extract_touched_files(history_events)
    if previous_summary:
        read_paths |= _extract_previous_summary_files(previous_summary) - modified_paths
    all_paths = sorted(read_paths | modified_paths)
    if not all_paths:
        return None
    lines = [
        f"- {p} (modified)" if p in modified_paths else f"- {p}"
        for p in all_paths
    ]
    return (
        "Files touched across this session (tracked deterministically across "
        "compactions, independent of the merge above). Include the ones "
        "still relevant in ## Relevant Files, drop ones no longer relevant:\n"
        + "\n".join(lines)
    )


def _is_compaction_auth_event(event: ADKEvent) -> bool:
    """Return True if an event is a credential request/response event that must not enter summaries."""
    try:
        from google.adk.flows.llm_flows.context._contents import _is_auth_event

        return bool(_is_auth_event(event))
    except Exception:
        content = getattr(event, "content", None)
        for part in getattr(content, "parts", None) or ():
            fc = getattr(part, "function_call", None)
            if fc is not None and getattr(fc, "name", None) == "adk_request_credential":
                return True
            fr = getattr(part, "function_response", None)
            if fr is not None and getattr(fr, "name", None) == "adk_request_credential":
                return True
        return False


def _format_compaction_history(events: Sequence[ADKEvent]) -> str:
    lines: list[str] = []
    for event in events:
        if _is_compaction_auth_event(event):
            continue
        content = getattr(event, "content", None)
        parts = getattr(content, "parts", None)
        if not parts:
            continue
        author = getattr(event, "author", "unknown")
        for part in parts:
            if getattr(part, "thought", False):
                continue
            if getattr(part, "text", None):
                lines.append(f"{author}: {part.text}")
            elif getattr(part, "function_response", None) is not None:
                fr = part.function_response
                lines.append(f"{author}: [tool {fr.name}] {_cap_compaction_item(fr.response)}")
            elif getattr(part, "function_call", None) is not None:
                fc = part.function_call
                lines.append(f"{author}: [call {fc.name}] {_cap_compaction_item(fc.args)}")
    return "\n".join(lines)


def build_anchored_compaction_prompt(events: list[ADKEvent]) -> str:
    """Build the 7-section anchored compaction prompt with `<previous-summary>` merging."""
    previous_summary: Optional[str] = None
    history_events: list[ADKEvent] = events
    if events and _is_prior_anchored_summary_seed(events[0]):
        seed_text = (events[0].content.parts[0].text or "") if events[0].content else ""
        previous_summary = _strip_anchored_banner(seed_text)
        history_events = events[1:]

    history = _format_compaction_history(history_events)
    sections: list[str] = [
        "Summarize the conversation history into the structured template below.",
        _ANCHORED_SUMMARY_TEMPLATE,
        _ANCHORED_SUMMARY_RULES,
    ]
    if previous_summary:
        sections.append(
            "\n".join(
                (
                    _ANCHORED_MERGE_INSTRUCTIONS,
                    "<previous-summary>",
                    previous_summary,
                    "</previous-summary>",
                )
            )
        )
    touched_files_section = _build_touched_files_section(history_events, previous_summary)
    if touched_files_section:
        sections.append(touched_files_section)
    sections.append("Conversation history:\n" + history)
    return "\n\n".join(sections)


def _prepend_anchored_banner(content: types.Content) -> None:
    existing_text = ""
    parts = list(getattr(content, "parts", None) or [])
    if parts and getattr(parts[0], "text", None):
        existing_text = str(parts[0].text)
    banner_text = (
        f"{ANCHORED_SUMMARY_BANNER_PREFIX}\n\n{existing_text}".rstrip()
        if existing_text
        else ANCHORED_SUMMARY_BANNER_PREFIX
    )
    content.parts = [types.Part.from_text(text=banner_text), *parts[1:]]


@dataclass
class CompactionRuntimeObserver:
    """Run-scoped observer receiving compaction lifecycle, memory flush, and token usage events."""

    usage_totals: Optional[TokenUsageTotals] = None
    bridge_plugin: Optional["AguiProtocolBridgePlugin"] = None
    app_id: Optional[str] = None
    memory_service: Optional[Any] = None
    adk_app_name: Optional[str] = None
    adk_user_id: Optional[str] = None
    adk_session_id: Optional[str] = None
    memory_enabled: bool = False
    pending_tasks: set[asyncio.Task[Any]] = field(default_factory=set)

    def spawn_pre_compaction_flush(
        self,
        events: Sequence[ADKEvent],
    ) -> Optional[asyncio.Task[Any]]:
        """Fire-and-forget flush of soon-to-be-compacted events into `memory_service`."""
        if (
            not events
            or not self.memory_enabled
            or self.memory_service is None
            or not self.adk_app_name
            or not self.adk_user_id
        ):
            return None
        add_fn = getattr(self.memory_service, "add_events_to_memory", None)
        if not callable(add_fn):
            return None
        events_snapshot = list(events)
        app_name = self.adk_app_name
        user_id = self.adk_user_id
        session_id = self.adk_session_id

        async def _flush() -> None:
            try:
                await add_fn(
                    app_name=app_name,
                    user_id=user_id,
                    events=events_snapshot,
                    session_id=session_id,
                    custom_metadata={"source": "pre_compaction_flush"},
                )
            except Exception:
                logger.warning(
                    "Pre-compaction memory flush failed safely app=%s session=%s",
                    self.app_id,
                    session_id,
                    exc_info=True,
                )

        try:
            task = asyncio.create_task(_flush())
        except RuntimeError:
            logger.warning("Pre-compaction memory flush skipped: no running event loop")
            return None
        self.pending_tasks.add(task)
        task.add_done_callback(self.pending_tasks.discard)
        return task

    async def drain_pending_tasks(self, timeout: float = 4.0) -> None:
        """Wait briefly for in-flight pre-compaction memory flushes, cancelling leftovers."""
        if not self.pending_tasks:
            return
        tasks = list(self.pending_tasks)
        try:
            done, pending = await asyncio.wait(tasks, timeout=max(0.0, float(timeout)))
            del done
            for task in pending:
                task.cancel()
            for task in pending:
                with suppress(asyncio.CancelledError, Exception):
                    await task
        finally:
            self.pending_tasks.clear()


class _CompactionObserverScope:
    """Context manager binding `CompactionRuntimeObserver` for a single ADK execution."""

    def __init__(self, observer: CompactionRuntimeObserver) -> None:
        self._observer = observer
        self._token: Optional[contextvars.Token[Optional[CompactionRuntimeObserver]]] = None

    def __enter__(self) -> CompactionRuntimeObserver:
        self._token = _COMPACTION_OBSERVER_CTX.set(self._observer)
        return self._observer

    def __exit__(self, *_exc: Any) -> None:
        if self._token is not None:
            _COMPACTION_OBSERVER_CTX.reset(self._token)
            self._token = None

    async def __aenter__(self) -> CompactionRuntimeObserver:
        return self.__enter__()

    async def __aexit__(self, *_exc: Any) -> None:
        self.__exit__()


def get_current_compaction_observer() -> Optional[CompactionRuntimeObserver]:
    """Return the active run-scoped `CompactionRuntimeObserver`, if bound."""
    return _COMPACTION_OBSERVER_CTX.get()


class _CascadeUsageTotalsScope:
    """Context manager binding `TokenUsageTotals` for `CascadeLive` reasoning LLM metering."""

    def __init__(self, totals: Optional[TokenUsageTotals]) -> None:
        self._totals = totals
        self._token: Optional[contextvars.Token[Optional[TokenUsageTotals]]] = None

    def __enter__(self) -> Optional[TokenUsageTotals]:
        self._token = _CASCADE_USAGE_TOTALS_CTX.set(self._totals)
        return self._totals

    def __exit__(self, *_exc: Any) -> None:
        if self._token is not None:
            _CASCADE_USAGE_TOTALS_CTX.reset(self._token)
            self._token = None


def get_current_cascade_usage_totals() -> Optional[TokenUsageTotals]:
    """Return the active run-scoped `TokenUsageTotals` bound for `CascadeLive`."""
    return _CASCADE_USAGE_TOTALS_CTX.get()


def bind_cascade_usage_totals(
    totals: Optional[TokenUsageTotals],
) -> _CascadeUsageTotalsScope:
    """Bind run-scoped `TokenUsageTotals` onto the active context for `CascadeLive` metering."""
    return _CascadeUsageTotalsScope(totals)


def bind_compaction_observer(
    *,
    usage_totals: Optional[TokenUsageTotals] = None,
    bridge_plugin: Optional["AguiProtocolBridgePlugin"] = None,
    app_id: Any = None,
    memory_service: Optional[Any] = None,
    adk_app_name: Optional[str] = None,
    adk_user_id: Optional[str] = None,
    adk_session_id: Optional[str] = None,
    memory_enabled: bool = False,
) -> _CompactionObserverScope:
    """Bind run-scoped compaction metering, memory flush, and AG-UI progress observer."""
    resolved_app_id = str(app_id) if app_id is not None else _OTEL_APP_CTX.get().get("app_id")
    return _CompactionObserverScope(
        CompactionRuntimeObserver(
            usage_totals=usage_totals,
            bridge_plugin=bridge_plugin,
            app_id=resolved_app_id,
            memory_service=memory_service,
            adk_app_name=adk_app_name,
            adk_user_id=adk_user_id,
            adk_session_id=adk_session_id,
            memory_enabled=bool(memory_enabled),
        )
    )


class SaasLlmEventSummarizer(LlmEventSummarizer):
    """ADK `LlmEventSummarizer` wrapper adding metering, OTel telemetry, anchored summaries, and pre-compaction flush."""

    def __init__(
        self,
        *,
        llm: BaseLlm,
        prompt_template: str | None = None,
        prompt_preset: str | None = None,
        pre_compaction_memory_flush: bool = False,
        model_provider: str = "",
        model_name: str = "",
    ) -> None:
        super().__init__(llm=llm, prompt_template=prompt_template)
        self._uses_custom_prompt_template = prompt_template is not None
        self._prompt_preset = str(prompt_preset).strip().lower() if prompt_preset else None
        self._pre_compaction_memory_flush = bool(pre_compaction_memory_flush)
        self._model_provider = model_provider
        self._model_name = model_name or getattr(llm, "model", "") or ""

    async def _summarize_anchored(self, events: list[ADKEvent]) -> ADKEvent | None:
        prompt = build_anchored_compaction_prompt(events)
        llm_request = LlmRequest(
            model=self._llm.model,
            contents=[
                types.Content(
                    role="user",
                    parts=[types.Part.from_text(text=prompt)],
                )
            ],
        )
        summary_content: Optional[types.Content] = None
        summary_usage_metadata = None
        async with aclosing(
            self._llm.generate_content_async(llm_request, stream=False)
        ) as stream:
            async for llm_response in stream:
                if llm_response.content:
                    summary_content = llm_response.content
                    summary_usage_metadata = llm_response.usage_metadata
                    break
        if summary_content is None:
            return None
        summary_content.role = "model"
        _prepend_anchored_banner(summary_content)
        return ADKEvent(
            author="user",
            actions=EventActions(
                compaction=EventCompaction(
                    start_timestamp=events[0].timestamp,
                    end_timestamp=events[-1].timestamp,
                    compacted_content=summary_content,
                )
            ),
            invocation_id=ADKEvent.new_id(),
            usage_metadata=summary_usage_metadata,
        )

    async def maybe_summarize_events(
        self, *, events: list[ADKEvent]
    ) -> ADKEvent | None:
        if not events:
            return None

        from saas_agent.api_gateway.routers.usage import COMPACTIONS_COUNTER

        observer = _COMPACTION_OBSERVER_CTX.get()
        app_id_str = (
            (observer.app_id if observer and observer.app_id else None)
            or _OTEL_APP_CTX.get().get("app_id")
            or "unknown"
        )
        bridge = observer.bridge_plugin if observer else None
        provider_label = self._model_provider or "unknown"
        model_label = self._model_name or getattr(self._llm, "model", "") or "-"

        if self._pre_compaction_memory_flush and observer is not None:
            flush_events = [
                ev
                for idx, ev in enumerate(events)
                if not (idx == 0 and _is_prior_anchored_summary_seed(ev))
                and not bool(getattr(getattr(ev, "actions", None), "compaction", None))
                and not _is_compaction_auth_event(ev)
            ]
            if flush_events:
                observer.spawn_pre_compaction_flush(flush_events)

        if bridge is not None:
            await bridge.on_compaction_started(
                model=model_label,
                event_count=len(events),
            )

        started = time.perf_counter()
        try:
            if (
                self._prompt_preset == "structured_anchored"
                and not self._uses_custom_prompt_template
            ):
                compaction_event = await self._summarize_anchored(events)
            else:
                compaction_event = await super().maybe_summarize_events(events=events)
        except Exception as exc:
            duration_ms = round((time.perf_counter() - started) * 1000.0, 1)
            COMPACTIONS_COUNTER.labels(
                app_id=app_id_str,
                model_provider=provider_label,
                status="failed",
            ).inc()
            logger.warning(
                "Context compaction failed app=%s provider=%s model=%s events=%d duration_ms=%s error=%s",
                app_id_str,
                provider_label,
                model_label,
                len(events),
                duration_ms,
                exc,
            )
            if bridge is not None:
                await bridge.on_compaction_finished(
                    model=model_label,
                    status="failed",
                    compacted=False,
                )
            raise

        duration_ms = round((time.perf_counter() - started) * 1000.0, 1)
        usage = getattr(compaction_event, "usage_metadata", None) if compaction_event is not None else None
        cache_write_toks = (
            _extract_cache_write_token_count(compaction_event, usage)
            if compaction_event is not None
            else None
        )
        p_toks, o_toks, t_toks = (0, 0, 0)
        if usage is not None:
            if observer is not None and observer.usage_totals is not None:
                p_toks, o_toks, t_toks = observer.usage_totals.accumulate_usage(
                    usage,
                    is_compaction=True,
                    model_provider=self._model_provider,
                    model_name=model_label,
                    cache_write_tokens=cache_write_toks,
                )
            else:
                p_toks, o_toks, t_toks, _, _ = _parse_usage_metadata_counts(usage)

        status_label = "completed" if compaction_event is not None else "empty"
        COMPACTIONS_COUNTER.labels(
            app_id=app_id_str,
            model_provider=provider_label,
            status=status_label,
        ).inc()

        span = otel_trace.get_current_span()
        if span is not None and getattr(span, "is_recording", lambda: False)():
            span.set_attribute("saas.compaction.model_provider", provider_label)
            span.set_attribute("saas.compaction.model_name", model_label)
            span.set_attribute("saas.compaction.event_count", len(events))
            span.set_attribute("saas.compaction.duration_ms", duration_ms)
            span.set_attribute("saas.compaction.produced", compaction_event is not None)
            span.set_attribute("saas.compaction.prompt_tokens", p_toks)
            span.set_attribute("saas.compaction.output_tokens", o_toks)
            span.set_attribute("saas.compaction.total_tokens", t_toks)

        logger.info(
            "Context compaction finished app=%s status=%s provider=%s model=%s events=%d duration_ms=%s prompt_tokens=%d output_tokens=%d total_tokens=%d",
            app_id_str,
            status_label,
            provider_label,
            model_label,
            len(events),
            duration_ms,
            p_toks,
            o_toks,
            t_toks,
        )
        if bridge is not None:
            await bridge.on_compaction_finished(
                model=model_label,
                status="completed",
                compacted=compaction_event is not None,
                total_tokens=t_toks,
            )
        return compaction_event


class UsageMeteringPlugin(BasePlugin):
    """ADK Plugin that records real `LlmResponse.usage_metadata` across run_async & run_live."""

    _MAX_COUNTED_LIVE_EVENT_IDS = 4096

    def __init__(
        self,
        name: str = "usage_metering_plugin",
        totals: Optional[TokenUsageTotals] = None,
    ) -> None:
        super().__init__(name=name)
        self.totals = totals if totals is not None else TokenUsageTotals()
        self._counted_live_event_ids: dict[str, None] = {}
        self._llm_call_starts: dict[tuple[Optional[str], Optional[str]], list[float]] = {}
        self._owned_compaction_token: Optional[contextvars.Token[Any]] = None

    def _release_compaction_observer_token(self) -> None:
        if self._owned_compaction_token is not None:
            with suppress(ValueError, LookupError):
                _COMPACTION_OBSERVER_CTX.reset(self._owned_compaction_token)
            self._owned_compaction_token = None

    async def before_run_callback(
        self,
        *,
        invocation_context: InvocationContext,
    ) -> Optional[types.Content]:
        del invocation_context
        if _COMPACTION_OBSERVER_CTX.get() is None:
            self._owned_compaction_token = _COMPACTION_OBSERVER_CTX.set(
                CompactionRuntimeObserver(
                    usage_totals=self.totals,
                    app_id=_OTEL_APP_CTX.get().get("app_id"),
                )
            )
        return None

    async def after_run_callback(
        self,
        *,
        invocation_context: InvocationContext,
    ) -> None:
        del invocation_context
        self._release_compaction_observer_token()

    async def before_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> Optional[LlmResponse]:
        del llm_request
        inv_ctx = getattr(callback_context, "_invocation_context", None)
        agent_name = getattr(getattr(inv_ctx, "agent", None), "name", None) if inv_ctx else None
        branch = getattr(inv_ctx, "branch", None) if inv_ctx else None
        self._llm_call_starts.setdefault((branch, agent_name), []).append(time.perf_counter())
        return None

    async def on_model_error_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
        error: Exception,
    ) -> Optional[LlmResponse]:
        del llm_request
        inv_ctx = getattr(callback_context, "_invocation_context", None)
        agent_name = getattr(getattr(inv_ctx, "agent", None), "name", None) if inv_ctx else None
        branch = getattr(inv_ctx, "branch", None) if inv_ctx else None
        starts = self._llm_call_starts.get((branch, agent_name))
        if starts:
            starts.pop(0)
            if not starts:
                self._llm_call_starts.pop((branch, agent_name), None)
        _record_otel_plugin_error(
            scope="model",
            error=error,
            agent_name=agent_name,
        )
        return None

    def _accumulate_usage_metadata(
        self,
        usage: Any,
        *,
        cache_write_tokens: Optional[int] = None,
    ) -> None:
        self.totals.accumulate_usage(usage, cache_write_tokens=cache_write_tokens)

    async def after_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_response: LlmResponse,
    ) -> Optional[LlmResponse]:
        if getattr(llm_response, "partial", False):
            return None
        inv_ctx = getattr(callback_context, "_invocation_context", None)
        run_cfg = getattr(inv_ctx, "run_config", None) if inv_ctx else None
        if getattr(run_cfg, "streaming_mode", None) == StreamingMode.BIDI:
            # In ADK Live BIDI mode, standard turns emit usage_metadata on Events via on_event_callback.
            return None
        agent_name = getattr(getattr(inv_ctx, "agent", None), "name", None) if inv_ctx else None
        branch = getattr(inv_ctx, "branch", None) if inv_ctx else None
        starts = self._llm_call_starts.get((branch, agent_name))
        duration_ms = round((time.perf_counter() - starts.pop(0)) * 1000.0, 1) if starts else None
        if starts is not None and not starts:
            self._llm_call_starts.pop((branch, agent_name), None)
        usage = getattr(llm_response, "usage_metadata", None)
        cache_write_toks = _extract_cache_write_token_count(llm_response, usage)
        self._accumulate_usage_metadata(usage, cache_write_tokens=cache_write_toks)
        if usage is not None or duration_ms is not None:
            p_toks, out_toks, t_toks, r_toks_opt, cached_toks_opt = (
                _parse_usage_metadata_counts(usage)
            )
            c_toks = int(getattr(usage, "candidates_token_count", 0) or 0) if usage else 0
            r_toks = int(r_toks_opt or 0)
            cached_toks = int(cached_toks_opt or 0)
            model_ver = getattr(llm_response, "model_version", None) or "-"
            logger.info(
                "LLM call completed agent=%s branch=%s model=%s duration_ms=%s prompt_tokens=%d cached_tokens=%d output_tokens=%d reasoning_tokens=%d total_tokens=%d",
                agent_name or "-",
                branch or "root",
                model_ver,
                duration_ms if duration_ms is not None else "-",
                p_toks,
                cached_toks,
                c_toks,
                r_toks,
                t_toks,
            )
            span = otel_trace.get_current_span()
            if span is not None and getattr(span, "is_recording", lambda: False)():
                if duration_ms is not None:
                    span.set_attribute("saas.llm.last_duration_ms", duration_ms)
                span.set_attribute("saas.llm.last_prompt_tokens", p_toks)
                span.set_attribute("saas.llm.last_cached_tokens", cached_toks)
                if cache_write_toks is not None:
                    span.set_attribute("saas.llm.last_cache_write_tokens", cache_write_toks)
                    span.set_attribute("gen_ai.usage.cache_creation.input_tokens", cache_write_toks)
                if cached_toks_opt is not None:
                    span.set_attribute("gen_ai.usage.cache_read.input_tokens", cached_toks_opt)
                if r_toks_opt is not None:
                    span.set_attribute("gen_ai.usage.reasoning_output_tokens", r_toks_opt)
                span.set_attribute("saas.llm.last_reasoning_tokens", r_toks)
                span.set_attribute("gen_ai.usage.input_tokens", p_toks)
                span.set_attribute("gen_ai.usage.output_tokens", out_toks)
        meta = getattr(llm_response, "custom_metadata", None)
        if isinstance(meta, dict) and isinstance(meta.get("provider_tool_usage"), dict):
            for k, v in meta["provider_tool_usage"].items():
                if isinstance(v, int) and not isinstance(v, bool):
                    self.totals.provider_tool_usage[k] = (
                        self.totals.provider_tool_usage.get(k, 0) + v
                    )
        return None

    async def on_event_callback(
        self,
        *,
        invocation_context: InvocationContext,
        event: ADKEvent,
    ) -> Optional[ADKEvent]:
        run_cfg = getattr(invocation_context, "run_config", None)
        if getattr(run_cfg, "streaming_mode", None) != StreamingMode.BIDI:
            return None
        if getattr(event, "partial", False):
            return None
        usage = getattr(event, "usage_metadata", None)
        if usage is None:
            return None
        ev_id = str(getattr(event, "id", "") or id(event))
        if ev_id in self._counted_live_event_ids:
            return None
        if len(self._counted_live_event_ids) >= self._MAX_COUNTED_LIVE_EVENT_IDS:
            self._counted_live_event_ids.pop(next(iter(self._counted_live_event_ids)), None)
        self._counted_live_event_ids[ev_id] = None
        self._accumulate_usage_metadata(
            usage,
            cache_write_tokens=_extract_cache_write_token_count(event, usage),
        )
        return None

    async def on_agent_error_callback(
        self,
        *,
        agent: BaseAgent,
        callback_context: CallbackContext,
        error: Exception,
    ) -> None:
        del callback_context
        _record_otel_plugin_error(
            scope="agent",
            error=error,
            agent_name=getattr(agent, "name", None),
        )

    async def on_run_error_callback(
        self,
        *,
        invocation_context: InvocationContext,
        error: Exception,
    ) -> None:
        self._release_compaction_observer_token()
        _record_otel_plugin_error(
            scope="run",
            error=error,
            invocation_id=getattr(invocation_context, "invocation_id", None),
        )


class SubagentEventTracker:
    """Tracks active ADK sub-agent invocations and enforces concurrency-safe AG-UI 1.0 attribution."""

    def __init__(self, root_agent_name: str) -> None:
        self.root_agent_name = root_agent_name
        self.root_progress_message_id: Optional[str] = None
        # (branch, agent_name) -> LIFO stack of active subagent_run_ids
        self._branch_agent_stacks: dict[tuple[Optional[str], str], list[str]] = {}
        # (branch, agent_name) -> most recently opened subagent_run_id for trailing merge-queue drain
        self._last_branch_agent_id: dict[tuple[Optional[str], str], str] = {}
        # LIFO order of all currently open subagent_run_ids (branch, agent_name, subagent_run_id)
        self._open_invocations: list[tuple[Optional[str], str, str]] = []
        # Deterministic per-ADK-event and per-tool-call ownership maps (concurrency-safe)
        self._adk_event_owners: dict[str, Optional[str]] = {}
        # Entity ownership maps to enforce opener == continuation attribution
        self._message_owners: dict[str, Optional[str]] = {}
        self._reasoning_owners: dict[str, Optional[str]] = {}
        self._tool_owners: dict[str, Optional[str]] = {}
        self._step_owners: dict[str, list[Optional[str]]] = {}
        # Optional direct emitter (e.g. bound queue.put) for strict causal emission
        self._emitter: Optional[Callable[[BaseEvent], Any]] = None
        self.pending_sideband: list[BaseEvent] = []

    def bind_emitter(self, emitter: Callable[[BaseEvent], Any]) -> None:
        self._emitter = emitter

    def _emit_or_buffer(self, evt: BaseEvent) -> Optional[Any]:
        if self._emitter is not None:
            return self._emitter(evt)
        self.pending_sideband.append(evt)
        return None

    def drain_sideband(self) -> list[BaseEvent]:
        items = list(self.pending_sideband)
        self.pending_sideband.clear()
        return items

    def _find_parent_subagent_id(
        self, branch: Optional[str], parent_agent_name: Optional[str]
    ) -> Optional[str]:
        if parent_agent_name == self.root_agent_name:
            return None
        if parent_agent_name:
            for key_branch in (branch, None):
                stack = self._branch_agent_stacks.get((key_branch, parent_agent_name))
                if stack:
                    return stack[-1]
            # Match by parent agent name across branches if branch was derived
            for (_b, ag_name), stack in reversed(list(self._branch_agent_stacks.items())):
                if ag_name == parent_agent_name and stack:
                    return stack[-1]
            return None
        if branch:
            for open_branch, _ag_name, sub_id in reversed(self._open_invocations):
                if open_branch and branch.startswith(f"{open_branch}."):
                    return sub_id
            return None
        if self._open_invocations:
            return self._open_invocations[-1][2]
        return None

    def start_subagent(
        self,
        *,
        agent: BaseAgent,
        branch: Optional[str],
    ) -> Optional[SubagentStartedEvent]:
        parent = getattr(agent, "parent_agent", None)
        if branch is None and agent.name == self.root_agent_name and parent is None:
            return None
        sub_id = f"sub_{uuid.uuid4().hex[:12]}"
        parent_name = getattr(parent, "name", None) if parent is not None else None
        parent_sub_id = self._find_parent_subagent_id(branch, parent_name)

        self._branch_agent_stacks.setdefault((branch, agent.name), []).append(sub_id)
        self._last_branch_agent_id[(branch, agent.name)] = sub_id
        self._open_invocations.append((branch, agent.name, sub_id))

        kwargs: dict[str, Any] = {
            "type": EventType.SUBAGENT_STARTED,
            "subagent_run_id": sub_id,
            "name": agent.name,
        }
        desc = getattr(agent, "description", None)
        if isinstance(desc, str) and desc:
            kwargs["description"] = desc
        if parent_sub_id is not None:
            kwargs["parent_subagent_run_id"] = parent_sub_id
        return SubagentStartedEvent(**kwargs)

    def finish_subagent(
        self,
        *,
        agent: BaseAgent,
        branch: Optional[str],
    ) -> Optional[SubagentFinishedEvent]:
        parent = getattr(agent, "parent_agent", None)
        if branch is None and agent.name == self.root_agent_name and parent is None:
            return None
        key = (branch, agent.name)
        stack = self._branch_agent_stacks.get(key)
        sub_id: Optional[str] = None
        if stack:
            sub_id = stack.pop()
            if not stack:
                self._branch_agent_stacks.pop(key, None)
        else:
            for k, st in list(self._branch_agent_stacks.items()):
                if k[1] == agent.name and st:
                    sub_id = st.pop()
                    if not st:
                        self._branch_agent_stacks.pop(k, None)
                    break
        if sub_id is None:
            return None
        self._open_invocations = [
            entry for entry in self._open_invocations if entry[2] != sub_id
        ]
        return SubagentFinishedEvent(
            type=EventType.SUBAGENT_FINISHED,
            subagent_run_id=sub_id,
        )

    def resolve_for_context(
        self,
        *,
        agent_name: Optional[str],
        branch: Optional[str],
    ) -> Optional[str]:
        """Resolve subagent_run_id strictly from `(branch, agent_name)` without shared scalar state."""
        if not agent_name or agent_name == "user" or (agent_name == self.root_agent_name and branch is None):
            return None
        stack = self._branch_agent_stacks.get((branch, agent_name))
        if stack:
            return stack[-1]
        for (b, ag_name), st in reversed(list(self._branch_agent_stacks.items())):
            if ag_name == agent_name and st and (branch is None or b is None or branch == b):
                return st[-1]
        for (_b, ag_name), st in reversed(list(self._branch_agent_stacks.items())):
            if ag_name == agent_name and st:
                return st[-1]
        if (branch, agent_name) in self._last_branch_agent_id:
            return self._last_branch_agent_id[(branch, agent_name)]
        return None

    def record_tool_call_owner(
        self,
        *,
        tool_call_id: Optional[str],
        agent_name: Optional[str],
        branch: Optional[str],
    ) -> Optional[str]:
        """Bind a specific `tool_call_id` to its executing subagent for parallel tool calls."""
        sub_id = self.resolve_for_context(agent_name=agent_name, branch=branch)
        if tool_call_id and sub_id is not None:
            self._tool_owners.setdefault(str(tool_call_id), sub_id)
        return sub_id

    def resolve_for_adk_event(self, event: ADKEvent) -> Optional[str]:
        event_id = getattr(event, "id", None)
        if event_id and str(event_id) in self._adk_event_owners:
            return self._adk_event_owners[str(event_id)]

        author = getattr(event, "author", None)
        branch = getattr(event, "branch", None)
        sub_id = self.resolve_for_context(agent_name=author, branch=branch)
        if event_id:
            self._adk_event_owners[str(event_id)] = sub_id

        content = getattr(event, "content", None)
        for part in getattr(content, "parts", None) or ():
            fc = getattr(part, "function_call", None)
            fc_id = getattr(fc, "id", None) if fc else None
            if fc_id and sub_id is not None:
                self._tool_owners.setdefault(str(fc_id), sub_id)
        return sub_id

    def attribute_event(
        self,
        event: BaseEvent,
        *,
        active_subagent_id: Optional[str] = None,
    ) -> BaseEvent:
        """Attach `subagent_run_id` consistently while preserving opener == continuation."""
        etype = event.type
        if etype in (
            EventType.RUN_STARTED,
            EventType.RUN_FINISHED,
            EventType.RUN_ERROR,
            EventType.SUBAGENT_STARTED,
            EventType.SUBAGENT_FINISHED,
            EventType.SUBAGENT_ERROR,
            EventType.MESSAGES_SNAPSHOT,
        ):
            return event

        existing_attr = getattr(event, "subagent_run_id", None)
        default_attr = existing_attr if existing_attr is not None else active_subagent_id
        chosen_attr = default_attr

        if etype == EventType.TEXT_MESSAGE_START:
            msg_id = getattr(event, "message_id", None)
            if msg_id:
                chosen_attr = self._message_owners.setdefault(msg_id, default_attr)
        elif etype == EventType.TEXT_MESSAGE_CONTENT:
            msg_id = getattr(event, "message_id", None)
            if msg_id and msg_id in self._message_owners:
                chosen_attr = self._message_owners[msg_id]
        elif etype == EventType.TEXT_MESSAGE_END:
            msg_id = getattr(event, "message_id", None)
            if msg_id and msg_id in self._message_owners:
                chosen_attr = self._message_owners.pop(msg_id)
        elif etype in (EventType.REASONING_START, EventType.REASONING_MESSAGE_START):
            msg_id = getattr(event, "message_id", None)
            if msg_id:
                chosen_attr = self._reasoning_owners.setdefault(msg_id, default_attr)
        elif etype in (
            EventType.REASONING_MESSAGE_CONTENT,
            EventType.REASONING_MESSAGE_END,
            EventType.REASONING_MESSAGE_CHUNK,
        ):
            msg_id = getattr(event, "message_id", None)
            if msg_id and msg_id in self._reasoning_owners:
                chosen_attr = self._reasoning_owners[msg_id]
        elif etype == EventType.REASONING_END:
            msg_id = getattr(event, "message_id", None)
            if msg_id and msg_id in self._reasoning_owners:
                chosen_attr = self._reasoning_owners.pop(msg_id)
        elif etype == EventType.REASONING_ENCRYPTED_VALUE:
            entity_id = getattr(event, "entity_id", None)
            subtype = getattr(event, "subtype", None)
            if entity_id:
                if subtype == "message" and entity_id in self._reasoning_owners:
                    chosen_attr = self._reasoning_owners[entity_id]
                elif subtype == "tool-call" and entity_id in self._tool_owners:
                    chosen_attr = self._tool_owners[entity_id]
        elif etype == EventType.TOOL_CALL_START:
            tc_id = getattr(event, "tool_call_id", None)
            parent_msg = getattr(event, "parent_message_id", None)
            if tc_id and tc_id in self._tool_owners:
                chosen_attr = self._tool_owners[tc_id]
            elif parent_msg and parent_msg in self._message_owners:
                chosen_attr = self._message_owners[parent_msg]
            else:
                chosen_attr = default_attr
            if tc_id:
                self._tool_owners.setdefault(tc_id, chosen_attr)
        elif etype == EventType.TOOL_CALL_ARGS:
            tc_id = getattr(event, "tool_call_id", None)
            if tc_id and tc_id in self._tool_owners:
                chosen_attr = self._tool_owners[tc_id]
        elif etype == EventType.TOOL_CALL_END:
            tc_id = getattr(event, "tool_call_id", None)
            if tc_id and tc_id in self._tool_owners:
                chosen_attr = self._tool_owners[tc_id]
        elif etype == EventType.TOOL_CALL_RESULT:
            tc_id = getattr(event, "tool_call_id", None)
            if tc_id and tc_id in self._tool_owners:
                chosen_attr = self._tool_owners.pop(tc_id)
        elif etype == EventType.STEP_STARTED:
            step_name = getattr(event, "step_name", None)
            if step_name:
                self._step_owners.setdefault(step_name, []).append(default_attr)
        elif etype == EventType.STEP_FINISHED:
            step_name = getattr(event, "step_name", None)
            if step_name and self._step_owners.get(step_name):
                chosen_attr = self._step_owners[step_name].pop()
        elif etype in (EventType.ACTIVITY_SNAPSHOT, EventType.ACTIVITY_DELTA):
            if existing_attr is None:
                if (
                    self.root_progress_message_id
                    and getattr(event, "message_id", None) == self.root_progress_message_id
                ):
                    chosen_attr = None
                else:
                    open_ids = {entry[2] for entry in self._open_invocations}
                    chosen_attr = (
                        active_subagent_id
                        if active_subagent_id in open_ids
                        else None
                    )

        if chosen_attr != existing_attr and hasattr(event, "subagent_run_id"):
            return event.model_copy(update={"subagent_run_id": chosen_attr})
        return event

    def flush_open_subagents(self, *, suspended: bool = False) -> list[SubagentFinishedEvent]:
        """Close any remaining open subagents cleanly before RUN_FINISHED."""
        if not self._open_invocations:
            return []
        closed: list[SubagentFinishedEvent] = []
        outcome = SubagentFinishedSuspendedOutcome(type="suspended") if suspended else None
        for _branch, _name, sub_id in reversed(self._open_invocations):
            closed.append(
                SubagentFinishedEvent(
                    type=EventType.SUBAGENT_FINISHED,
                    subagent_run_id=sub_id,
                    outcome=outcome,
                )
            )
        self._open_invocations.clear()
        self._branch_agent_stacks.clear()
        self._last_branch_agent_id.clear()
        self._adk_event_owners.clear()
        return closed

    def clear_on_error(self) -> None:
        """Abandon all tracked open subagents when RUN_ERROR terminates the run."""
        self._open_invocations.clear()
        self._branch_agent_stacks.clear()
        self._last_branch_agent_id.clear()
        self._adk_event_owners.clear()


class AguiProtocolBridgePlugin(BasePlugin):
    """Bridges AG-UI 1.0 `context` injection, `ACTIVITY_SNAPSHOT` progress, `adk_ui_widget`, and `SUBAGENT_*`."""

    def __init__(
        self,
        *,
        tracker: SubagentEventTracker,
        extra_context: Optional[list[dict[str, str]]] = None,
        emit_ui_widgets: bool = True,
        name: str = "agui_protocol_bridge_plugin",
    ) -> None:
        super().__init__(name=name)
        self.tracker = tracker
        self._extra_context = extra_context or []
        self._emit_ui_widgets = emit_ui_widgets
        self._progress_message_id = f"act_progress_{uuid.uuid4().hex[:12]}"
        self.tracker.root_progress_message_id = self._progress_message_id
        self._progress_emitted = False
        self._active_llm_calls: dict[str, dict[str, Any]] = {}
        self._readonly_tool_cache: dict[tuple[str, str], dict[str, Any]] = {}

    @staticmethod
    def _is_cacheable_readonly_tool(tool_name: str) -> bool:
        if not tool_name:
            return False
        if tool_name in {"generate_a2ui", "load_memory", "preload_memory", "get_current_time"}:
            return False
        return tool_name.startswith(("search_", "get_", "list_", "fetch_", "describe_"))

    @staticmethod
    def _tool_cache_key(tool_name: str, tool_args: Optional[dict[str, Any]]) -> tuple[str, str]:
        serialized = json.dumps(tool_args or {}, sort_keys=True, ensure_ascii=False, default=str)
        return (tool_name, serialized)

    def _progress_msg_id_for(self, subagent_run_id: Optional[str]) -> str:
        if subagent_run_id:
            return f"{self._progress_message_id}_{subagent_run_id}"
        return self._progress_message_id

    def has_active_llm_calls(self) -> bool:
        return bool(self._active_llm_calls)

    def drain_waiting_heartbeats(self, *, interval_seconds: float) -> list[ActivitySnapshotEvent]:
        """Build updated `PROGRESS` snapshots for any LLM call waiting longer than `interval_seconds`."""
        if interval_seconds <= 0 or not self._active_llm_calls:
            return []
        now = time.monotonic()
        emitted: list[ActivitySnapshotEvent] = []
        for entry in list(self._active_llm_calls.values()):
            if (now - entry["last_heartbeat_at"]) < interval_seconds:
                continue
            entry["last_heartbeat_at"] = now
            elapsed_s = max(1, int(round(now - entry["started_at"])))
            phase = str(entry.get("phase") or "llm_generating")
            wait_prefix = str(entry.get("wait_message") or "Waiting for model response")
            content: dict[str, Any] = {}
            extra_content = entry.get("extra_content")
            if isinstance(extra_content, dict):
                content.update(extra_content)
            content.update(
                {
                    "phase": phase,
                    "status": "in_progress",
                    "message": f"{wait_prefix} ({elapsed_s}s)...",
                    "elapsedSeconds": round(now - entry["started_at"], 1),
                }
            )
            if entry.get("agent_name"):
                content["agent"] = entry["agent_name"]
            if entry.get("model"):
                content["model"] = entry["model"]
            kwargs: dict[str, Any] = {
                "type": EventType.ACTIVITY_SNAPSHOT,
                "message_id": entry["msg_id"],
                "activity_type": "PROGRESS",
                "content": content,
                "replace": True,
            }
            if entry.get("subagent_run_id") is not None:
                kwargs["subagent_run_id"] = entry["subagent_run_id"]
            emitted.append(ActivitySnapshotEvent(**kwargs))
        return emitted

    def sync_provider_native_progress(
        self,
        *,
        content: dict[str, Any],
        subagent_run_id: Optional[str] = None,
    ) -> ActivitySnapshotEvent:
        """Emit a `PROGRESS` snapshot for a provider-native tool and align waiting heartbeats."""
        entry = self._active_llm_calls.get(subagent_run_id or "__root__")
        if entry is not None:
            entry["last_heartbeat_at"] = time.monotonic()
            if content.get("status") == "in_progress":
                entry["phase"] = "provider_native_tool"
                entry["wait_message"] = str(
                    content.get("message") or "Running tool"
                ).rstrip(".")
                entry["extra_content"] = {
                    k: v
                    for k, v in content.items()
                    if k not in ("phase", "status", "message", "elapsedSeconds")
                }
            else:
                entry["phase"] = "llm_generating"
                entry["wait_message"] = "Waiting for model response"
                entry.pop("extra_content", None)

        kwargs: dict[str, Any] = {
            "type": EventType.ACTIVITY_SNAPSHOT,
            "message_id": self._progress_msg_id_for(subagent_run_id),
            "activity_type": "PROGRESS",
            "content": dict(content),
            "replace": True,
        }
        if subagent_run_id is not None:
            kwargs["subagent_run_id"] = subagent_run_id
        self._progress_emitted = True
        return ActivitySnapshotEvent(**kwargs)

    async def on_compaction_started(
        self,
        *,
        model: Optional[str] = None,
        event_count: int = 0,
    ) -> None:
        now = time.monotonic()
        self._active_llm_calls["__compaction__"] = {
            "started_at": now,
            "last_heartbeat_at": now,
            "phase": "context_compacting",
            "wait_message": "Compacting conversation context",
            "model": model,
            "subagent_run_id": None,
            "msg_id": self._progress_msg_id_for(None),
        }
        await self._emit_progress(
            phase="context_compacting",
            status="in_progress",
            message=f"Compacting conversation context ({event_count} events)...",
            model=model,
        )

    async def on_compaction_finished(
        self,
        *,
        model: Optional[str] = None,
        status: str = "completed",
        compacted: bool = True,
        total_tokens: int = 0,
    ) -> None:
        self._active_llm_calls.pop("__compaction__", None)
        msg = (
            "Context compaction failed"
            if status == "failed"
            else (
                f"Context compaction completed ({total_tokens} tokens)"
                if compacted and total_tokens > 0
                else "Context compaction completed"
            )
        )
        await self._emit_progress(
            phase="context_compacting",
            status=status,
            message=msg,
            model=model,
        )

    async def on_guardrail_halt(
        self,
        *,
        reason: str,
        graceful: bool = True,
    ) -> None:
        msg = (
            f"Guardrail triggered graceful wrap-up: {reason}"
            if graceful
            else f"Execution halted by guardrail: {reason}"
        )
        await self._emit_progress(
            phase="graceful_halt",
            status="in_progress" if graceful else "halted",
            message=msg,
        )

    async def _emit_progress(
        self,
        *,
        phase: str,
        status: str,
        message: str,
        agent_name: Optional[str] = None,
        model: Optional[str] = None,
        tool_name: Optional[str] = None,
        tool_title: Optional[str] = None,
        subagent_run_id: Optional[str] = None,
    ) -> None:
        content: dict[str, Any] = {
            "phase": phase,
            "status": status,
            "message": message,
        }
        if agent_name:
            content["agent"] = agent_name
        if model:
            content["model"] = model
        if tool_name:
            content["tool"] = tool_name
        if tool_title:
            content["toolTitle"] = tool_title
        kwargs: dict[str, Any] = {
            "type": EventType.ACTIVITY_SNAPSHOT,
            "message_id": self._progress_msg_id_for(subagent_run_id),
            "activity_type": "PROGRESS",
            "content": content,
            "replace": True,
        }
        if subagent_run_id is not None:
            kwargs["subagent_run_id"] = subagent_run_id
        self._progress_emitted = True
        res = self.tracker._emit_or_buffer(ActivitySnapshotEvent(**kwargs))
        if hasattr(res, "__await__"):
            await res

    async def before_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> Optional[LlmResponse]:
        # Strip redundant docstring indentation from tool declarations to save prefix tokens.
        normalize_tool_descriptions(llm_request)
        # Ensure tool function_response payloads (e.g. ADK LoadMemoryResponse)
        # are JSON-serializable dicts for OpenAILlm / LiteLlm adapters.
        from pydantic_core import to_jsonable_python

        for content in getattr(llm_request, "contents", None) or []:
            for part in getattr(content, "parts", None) or []:
                fr = getattr(part, "function_response", None)
                if fr is not None and fr.response is not None:
                    normalized = to_jsonable_python(fr.response)
                    fr.response = (
                        normalized
                        if isinstance(normalized, dict)
                        else {"result": normalized}
                    )

        from saas_agent.agent_runtime.model_router import (
            prepare_llm_request_inline_attachments,
        )

        normalized_req = prepare_llm_request_inline_attachments(llm_request)
        if normalized_req is not llm_request:
            llm_request.contents = normalized_req.contents

        inv_ctx = getattr(callback_context, "_invocation_context", None)
        run_cfg = getattr(inv_ctx, "run_config", None) if inv_ctx else None
        # Only read per-turn AG-UI context from current-turn RunConfig metadata or
        # plugin extra_context; never fall back to session.state["_ag_ui_context"]
        # persisted by ag_ui_adk on earlier turns, or stale context will leak forward.
        ctx_entries: Any = None
        meta = getattr(run_cfg, "custom_metadata", None) if run_cfg else None
        if isinstance(meta, dict):
            ctx_entries = meta.get("ag_ui_context")
        if not ctx_entries and self._extra_context:
            ctx_entries = self._extra_context

        if ctx_entries and isinstance(ctx_entries, list):
            lines: list[str] = []
            for entry in ctx_entries:
                if isinstance(entry, dict):
                    desc = str(entry.get("description") or "").strip()
                    val = str(entry.get("value") or "").strip()
                else:
                    desc = str(getattr(entry, "description", "") or "").strip()
                    val = str(getattr(entry, "value", "") or "").strip()
                if desc or val:
                    lines.append(f"- {desc}: {val}" if desc else f"- {val}")

            if lines:
                llm_request.append_instructions(
                    ["AG-UI Client Context:\n" + "\n".join(lines)]
                )

        agent_name = getattr(getattr(inv_ctx, "agent", None), "name", None) if inv_ctx else None
        branch = getattr(inv_ctx, "branch", None) if inv_ctx else None
        sub_id = self.tracker.resolve_for_context(agent_name=agent_name, branch=branch)
        model_name = getattr(llm_request, "model", None)
        now = time.monotonic()
        self._active_llm_calls[sub_id or "__root__"] = {
            "started_at": now,
            "last_heartbeat_at": now,
            "agent_name": agent_name,
            "model": model_name,
            "subagent_run_id": sub_id,
            "msg_id": self._progress_msg_id_for(sub_id),
        }
        await self._emit_progress(
            phase="llm_generating",
            status="in_progress",
            message="Waiting for model response...",
            agent_name=agent_name,
            model=model_name,
            subagent_run_id=sub_id,
        )
        return None

    async def after_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_response: LlmResponse,
    ) -> Optional[LlmResponse]:
        if getattr(llm_response, "partial", False):
            return None
        inv_ctx = getattr(callback_context, "_invocation_context", None)
        agent_name = getattr(getattr(inv_ctx, "agent", None), "name", None) if inv_ctx else None
        branch = getattr(inv_ctx, "branch", None) if inv_ctx else None
        sub_id = self.tracker.resolve_for_context(agent_name=agent_name, branch=branch)
        self._active_llm_calls.pop(sub_id or "__root__", None)
        return None

    async def on_model_error_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
        error: Exception,
    ) -> Optional[LlmResponse]:
        del llm_request, error
        inv_ctx = getattr(callback_context, "_invocation_context", None)
        agent_name = getattr(getattr(inv_ctx, "agent", None), "name", None) if inv_ctx else None
        branch = getattr(inv_ctx, "branch", None) if inv_ctx else None
        sub_id = self.tracker.resolve_for_context(agent_name=agent_name, branch=branch)
        self._active_llm_calls.pop(sub_id or "__root__", None)
        return None

    async def before_agent_callback(
        self,
        *,
        agent: BaseAgent,
        callback_context: CallbackContext,
    ) -> Optional[types.Content]:
        inv_ctx = getattr(callback_context, "_invocation_context", None)
        branch = getattr(inv_ctx, "branch", None) if inv_ctx else None
        started = self.tracker.start_subagent(agent=agent, branch=branch)
        if started is not None:
            res = self.tracker._emit_or_buffer(started)
            if hasattr(res, "__await__"):
                await res
        await self._emit_progress(
            phase="agent_started",
            status="in_progress",
            message=f"Agent '{agent.name}' started",
            agent_name=agent.name,
            subagent_run_id=started.subagent_run_id if started is not None else None,
        )
        return None

    async def after_agent_callback(
        self,
        *,
        agent: BaseAgent,
        callback_context: CallbackContext,
    ) -> Optional[types.Content]:
        inv_ctx = getattr(callback_context, "_invocation_context", None)
        branch = getattr(inv_ctx, "branch", None) if inv_ctx else None
        finished = self.tracker.finish_subagent(agent=agent, branch=branch)
        if finished is not None:
            self._active_llm_calls.pop(finished.subagent_run_id, None)
            res = self.tracker._emit_or_buffer(finished)
            if hasattr(res, "__await__"):
                await res
        elif self._progress_emitted:
            await self._emit_progress(
                phase="completed",
                status="completed",
                message=f"Agent '{agent.name}' completed",
                agent_name=agent.name,
            )
        return None

    async def before_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
    ) -> Optional[dict[str, Any]]:
        inv_ctx = getattr(tool_context, "_invocation_context", None)
        agent_name = getattr(getattr(inv_ctx, "agent", None), "name", None) if inv_ctx else None
        branch = getattr(inv_ctx, "branch", None) if inv_ctx else None
        fc_id = getattr(tool_context, "function_call_id", None)
        sub_id = self.tracker.record_tool_call_owner(
            tool_call_id=fc_id,
            agent_name=agent_name,
            branch=branch,
        )
        tool_name = getattr(tool, "name", None) or "tool"
        raw_tool_title = getattr(tool, "title", None)
        tool_title = raw_tool_title.strip() if isinstance(raw_tool_title, str) and raw_tool_title.strip() else None
        if self._is_cacheable_readonly_tool(tool_name):
            cache_key = self._tool_cache_key(tool_name, tool_args)
            cached = self._readonly_tool_cache.get(cache_key)
            if cached is not None:
                await self._emit_progress(
                    phase="tool_completed",
                    status="in_progress",
                    message=f"Tool '{tool_name}' completed (cached)",
                    agent_name=agent_name,
                    tool_name=tool_name,
                    tool_title=tool_title,
                    subagent_run_id=sub_id,
                )
                return copy.deepcopy(cached)

        _ACTIVE_TOOL_SUBAGENT_ID.set(sub_id)
        from saas_agent.sandbox.manager import get_current_sandbox_runtime

        sbx_binding = get_current_sandbox_runtime()
        if sbx_binding is not None:
            async def _emit_sbx(evt: BaseEvent) -> None:
                attributed = self.tracker.attribute_event(
                    evt, active_subagent_id=_ACTIVE_TOOL_SUBAGENT_ID.get()
                )
                res = self.tracker._emit_or_buffer(attributed)
                if hasattr(res, "__await__"):
                    await res

            sbx_binding.emit_agui_event = _emit_sbx
            if sbx_binding.pending_events:
                for pending in sbx_binding.pending_events:
                    await _emit_sbx(pending)
                sbx_binding.pending_events.clear()

        await self._emit_progress(
            phase="tool_executing",
            status="in_progress",
            message=f"Executing tool '{tool_name}'...",
            agent_name=agent_name,
            tool_name=tool_name,
            tool_title=tool_title,
            subagent_run_id=sub_id,
        )
        return None

    async def after_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        result: dict[str, Any],
    ) -> Optional[dict[str, Any]]:
        inv_ctx = getattr(tool_context, "_invocation_context", None)
        agent_name = getattr(getattr(inv_ctx, "agent", None), "name", None) if inv_ctx else None
        branch = getattr(inv_ctx, "branch", None) if inv_ctx else None
        sub_id = self.tracker.resolve_for_context(agent_name=agent_name, branch=branch)
        from saas_agent.sandbox.manager import get_current_sandbox_runtime

        sbx_binding = get_current_sandbox_runtime()
        if sbx_binding is not None and sbx_binding.pending_events:
            for pending in sbx_binding.pending_events:
                attributed = self.tracker.attribute_event(
                    pending, active_subagent_id=sub_id
                )
                res = self.tracker._emit_or_buffer(attributed)
                if hasattr(res, "__await__"):
                    await res
            sbx_binding.pending_events.clear()
        _ACTIVE_TOOL_SUBAGENT_ID.set(None)
        tool_name = getattr(tool, "name", None) or "tool"
        raw_tool_title = getattr(tool, "title", None)
        tool_title = raw_tool_title.strip() if isinstance(raw_tool_title, str) and raw_tool_title.strip() else None
        if (
            self._is_cacheable_readonly_tool(tool_name)
            and isinstance(result, dict)
            and "error" not in result
        ):
            cache_key = self._tool_cache_key(tool_name, tool_args)
            self._readonly_tool_cache[cache_key] = copy.deepcopy(result)
        await self._emit_progress(
            phase="tool_completed",
            status="in_progress",
            message=f"Tool '{tool_name}' completed",
            agent_name=agent_name,
            tool_name=tool_name,
            tool_title=tool_title,
            subagent_run_id=sub_id,
        )
        return None

    async def on_tool_error_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        error: Exception,
    ) -> Optional[dict[str, Any]]:
        del tool_args, error
        inv_ctx = getattr(tool_context, "_invocation_context", None)
        agent_name = getattr(getattr(inv_ctx, "agent", None), "name", None) if inv_ctx else None
        branch = getattr(inv_ctx, "branch", None) if inv_ctx else None
        sub_id = self.tracker.resolve_for_context(agent_name=agent_name, branch=branch)
        from saas_agent.sandbox.manager import get_current_sandbox_runtime

        sbx_binding = get_current_sandbox_runtime()
        if sbx_binding is not None and sbx_binding.pending_events:
            for pending in sbx_binding.pending_events:
                attributed = self.tracker.attribute_event(
                    pending, active_subagent_id=sub_id
                )
                res = self.tracker._emit_or_buffer(attributed)
                if hasattr(res, "__await__"):
                    await res
            sbx_binding.pending_events.clear()
        _ACTIVE_TOOL_SUBAGENT_ID.set(None)
        tool_name = getattr(tool, "name", None) or "tool"
        raw_tool_title = getattr(tool, "title", None)
        tool_title = raw_tool_title.strip() if isinstance(raw_tool_title, str) and raw_tool_title.strip() else None
        await self._emit_progress(
            phase="tool_failed",
            status="error",
            message=f"Tool '{tool_name}' failed",
            agent_name=agent_name,
            tool_name=tool_name,
            tool_title=tool_title,
            subagent_run_id=sub_id,
        )
        return None

    async def on_event_callback(
        self,
        *,
        invocation_context: InvocationContext,
        event: ADKEvent,
    ) -> Optional[ADKEvent]:
        sub_id = self.tracker.resolve_for_adk_event(event)
        if self._emit_ui_widgets:
            actions = getattr(event, "actions", None)
            widgets = getattr(actions, "render_ui_widgets", None) if actions else None
            if widgets:
                for w in widgets:
                    payload = (
                        w.model_dump(by_alias=True, exclude_none=True)
                        if hasattr(w, "model_dump")
                        else w
                    )
                    kwargs: dict[str, Any] = {
                        "type": EventType.CUSTOM,
                        "name": "adk_ui_widget",
                        "value": payload,
                    }
                    if sub_id is not None:
                        kwargs["subagent_run_id"] = sub_id
                    res = self.tracker._emit_or_buffer(CustomEvent(**kwargs))
                    if hasattr(res, "__await__"):
                        await res
        if not getattr(event, "partial", False) and event.is_final_response():
            sess = getattr(invocation_context, "session", None)
            sess_state = getattr(sess, "state", None) if sess is not None else None
            root_name = getattr(self.tracker, "root_agent_name", None)
            consume = not root_name or getattr(event, "author", None) == root_name
            from saas_agent.memory_engine.knowledge_service import attach_kb_grounding_to_event

            grounded = attach_kb_grounding_to_event(
                event,
                sess_state,
                consume_state=consume,
            )
            if grounded is not None:
                return grounded
        return None

    async def on_agent_error_callback(
        self,
        *,
        agent: BaseAgent,
        callback_context: CallbackContext,
        error: Exception,
    ) -> None:
        del callback_context
        _record_otel_plugin_error(
            scope="agent",
            error=error,
            agent_name=getattr(agent, "name", None),
        )

    async def on_run_error_callback(
        self,
        *,
        invocation_context: InvocationContext,
        error: Exception,
    ) -> None:
        _record_otel_plugin_error(
            scope="run",
            error=error,
            invocation_id=getattr(invocation_context, "invocation_id", None),
        )


class KnowledgeGroundingPlugin(BasePlugin):
    """Attaches/merges Knowledge Base grounding metadata for non-AG-UI ADK Runner paths."""

    def __init__(
        self,
        *,
        root_agent_name: Optional[str] = None,
        name: str = "knowledge_grounding_plugin",
    ) -> None:
        super().__init__(name=name)
        self._root_agent_name = root_agent_name

    async def on_event_callback(
        self,
        *,
        invocation_context: InvocationContext,
        event: ADKEvent,
    ) -> Optional[ADKEvent]:
        if getattr(event, "partial", False) or not event.is_final_response():
            return None
        sess = getattr(invocation_context, "session", None)
        sess_state = getattr(sess, "state", None) if sess is not None else None
        consume = (
            not self._root_agent_name
            or getattr(event, "author", None) == self._root_agent_name
        )
        from saas_agent.memory_engine.knowledge_service import attach_kb_grounding_to_event

        return attach_kb_grounding_to_event(
            event,
            sess_state,
            consume_state=consume,
        )


class DelegationBudgetPlugin(BasePlugin):
    """ADK Plugin enforcing per-branch and Run-wide dynamic delegation token budgets."""

    def __init__(self, name: str = "delegation_budget_plugin") -> None:
        super().__init__(name=name)

    async def before_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> Optional[LlmResponse]:
        del llm_request
        from saas_agent.agent_runtime.delegation import get_current_delegation_coordinator

        coord = get_current_delegation_coordinator()
        if coord is None:
            return None
        inv_ctx = getattr(callback_context, "_invocation_context", None)
        branch = getattr(inv_ctx, "branch", None) if inv_ctx is not None else None
        err = coord.check_token_budget_for_branch(branch)
        if err:
            raise QuotaExceededError(err)
        coord.record_llm_call_for_branch(branch)
        return None

    async def after_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_response: LlmResponse,
    ) -> Optional[LlmResponse]:
        if getattr(llm_response, "partial", False):
            return None
        from saas_agent.agent_runtime.delegation import get_current_delegation_coordinator

        coord = get_current_delegation_coordinator()
        if coord is None:
            return None
        usage = getattr(llm_response, "usage_metadata", None)
        if usage is None:
            return None
        prompt_toks = int(getattr(usage, "prompt_token_count", 0) or 0)
        cand_toks = int(getattr(usage, "candidates_token_count", 0) or 0)
        thoughts_toks = int(getattr(usage, "thoughts_token_count", 0) or 0)
        total_toks = int(getattr(usage, "total_token_count", 0) or 0)
        if total_toks == 0 and (prompt_toks > 0 or cand_toks > 0 or thoughts_toks > 0):
            total_toks = prompt_toks + cand_toks + thoughts_toks
        if total_toks > 0:
            inv_ctx = getattr(callback_context, "_invocation_context", None)
            branch = getattr(inv_ctx, "branch", None) if inv_ctx is not None else None
            coord.record_tokens_for_branch(branch, total_toks)
        return None


class AppToolPolicyPlugin(BasePlugin):
    """ADK Plugin enforcing global tool allowlists/blocklists across all agents in an App."""

    def __init__(
        self,
        *,
        allowed_tools: Optional[Iterable[str]] = None,
        blocked_tools: Optional[Iterable[str]] = None,
        name: str = "app_tool_policy_plugin",
    ) -> None:
        super().__init__(name=name)
        self._allowed_tools: Optional[frozenset[str]] = (
            frozenset(str(t) for t in allowed_tools) if allowed_tools is not None else None
        )
        self._blocked_tools: frozenset[str] = frozenset(
            str(t) for t in (blocked_tools or ())
        )

    async def before_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> Optional[LlmResponse]:
        del callback_context
        for p_tool in get_request_provider_tools(llm_request):
            candidates = {p_tool.name, p_tool.capability}
            if candidates & self._blocked_tools:
                return LlmResponse(
                    error_code="TOOL_PERMISSION_DENIED",
                    error_message=(
                        f"Provider native tool '{p_tool.name}' ({p_tool.capability}) "
                        "is denied by AppToolPolicyPlugin"
                    ),
                )
            if self._allowed_tools is not None and not (candidates & self._allowed_tools):
                return LlmResponse(
                    error_code="TOOL_PERMISSION_DENIED",
                    error_message=(
                        f"Provider native tool '{p_tool.name}' ({p_tool.capability}) "
                        "is not in AppToolPolicyPlugin allowlist"
                    ),
                )
        return None

    async def before_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
    ) -> Optional[dict[str, Any]]:
        tool_name = getattr(tool, "name", "")
        if tool_name in self._blocked_tools or (
            self._allowed_tools is not None and tool_name not in self._allowed_tools
        ):
            return {
                "status": "error",
                "error": "TOOL_PERMISSION_DENIED",
                "tool": tool_name,
                "message": f"Tool '{tool_name}' is denied by AppToolPolicyPlugin",
            }
        return None


PluginFactory = Callable[[dict[str, Any]], BasePlugin]


class SaasLoggingPlugin(LoggingPlugin):
    """Structured logger-backed variant of ADK `LoggingPlugin` (no ANSI stdout `print()`)."""

    def _log(self, message: str) -> None:
        ctx = _OTEL_APP_CTX.get()
        logger.info(
            "[%s] app=%s run=%s %s",
            self.name,
            ctx.get("app_id", "-"),
            ctx.get("run_id", "-"),
            message,
        )


def _build_logging_plugin(cfg: dict[str, Any]) -> BasePlugin:
    name = str(cfg.get("name") or "logging_plugin")
    kwargs: dict[str, Any] = {"name": name}
    if "max_content_length" in cfg or "max_args_length" in cfg:
        sig_params = inspect.signature(LoggingPlugin.__init__).parameters
        for key in ("max_content_length", "max_args_length"):
            if key not in cfg:
                continue
            if key not in sig_params:
                raise DomainError(
                    f"LoggingPlugin.{key} requires a newer google-adk version."
                )
            raw_val = cfg[key]
            if raw_val is None:
                kwargs[key] = None
            else:
                if isinstance(raw_val, bool):
                    raise DomainError(f"LoggingPlugin.{key} must be an integer or None")
                try:
                    int_val = int(raw_val)
                except (TypeError, ValueError) as exc:
                    raise DomainError(
                        f"LoggingPlugin.{key} must be an integer or None: {exc}"
                    ) from exc
                if int_val < 0:
                    raise DomainError(f"LoggingPlugin.{key} must be non-negative")
                kwargs[key] = int_val
    return SaasLoggingPlugin(**kwargs)


def _build_context_filter_plugin(cfg: dict[str, Any]) -> BasePlugin:
    kwargs: dict[str, Any] = {"name": str(cfg.get("name") or "context_filter_plugin")}
    if cfg.get("num_invocations_to_keep") is not None:
        kwargs["num_invocations_to_keep"] = int(cfg["num_invocations_to_keep"])
    if cfg.get("remove_amount") is not None:
        kwargs["remove_amount"] = int(cfg["remove_amount"])
    return ContextFilterPlugin(**kwargs)


def _build_global_instruction_plugin(cfg: dict[str, Any]) -> BasePlugin:
    return GlobalInstructionPlugin(
        global_instruction=str(cfg.get("global_instruction") or ""),
        name=str(cfg.get("name") or "global_instruction"),
    )


def _build_reflect_retry_plugin(cfg: dict[str, Any]) -> BasePlugin:
    return ReflectAndRetryToolPlugin(
        name=str(cfg.get("name") or "reflect_retry_tool_plugin"),
        max_retries=int(cfg.get("max_retries", 3)),
        throw_exception_if_retry_exceeded=bool(
            cfg.get("throw_exception_if_retry_exceeded", True)
        ),
    )


def _build_save_files_plugin(cfg: dict[str, Any]) -> BasePlugin:
    return SaveFilesAsArtifactsPlugin(
        name=str(cfg.get("name") or "save_files_as_artifacts_plugin"),
        attach_file_reference=bool(cfg.get("attach_file_reference", True)),
    )


def _build_multimodal_results_plugin(cfg: dict[str, Any]) -> BasePlugin:
    retention = str(cfg.get("retention", "next_model_call"))
    return MultimodalToolResultsPlugin(
        name=str(cfg.get("name") or "multimodal_tool_results_plugin"),
        retention="session" if retention == "session" else "next_model_call",
    )


def _build_usage_metering_plugin(cfg: dict[str, Any]) -> BasePlugin:
    return UsageMeteringPlugin(
        name=str(cfg.get("name") or "usage_metering_plugin"),
    )


def _build_app_tool_policy_plugin(cfg: dict[str, Any]) -> BasePlugin:
    return AppToolPolicyPlugin(
        name=str(cfg.get("name") or "app_tool_policy_plugin"),
        allowed_tools=cfg.get("allowed_tools"),
        blocked_tools=cfg.get("blocked_tools"),
    )


def _build_tool_call_integrity_plugin(cfg: dict[str, Any]) -> BasePlugin:
    raw_secret = cfg.get("secret_key")
    if isinstance(raw_secret, bytes) and raw_secret:
        secret_bytes: bytes | Sequence[bytes] = raw_secret
    elif isinstance(raw_secret, str) and raw_secret.strip():
        secret_bytes = raw_secret.strip().encode("utf-8")
    elif isinstance(raw_secret, (list, tuple)) and raw_secret:
        secret_bytes = [
            k if isinstance(k, bytes) else str(k).encode("utf-8")
            for k in raw_secret
            if k
        ]
    else:
        settings = get_settings()
        if settings.tool_integrity_hmac_key and settings.tool_integrity_hmac_key.strip():
            secret_bytes = settings.tool_integrity_hmac_key.strip().encode("utf-8")
        else:
            secret_bytes = hashlib.sha256(
                b"saas-agent:tool-call-integrity:v1:"
                + settings.master_encryption_key.encode("utf-8")
            ).digest()
    return ToolCallIntegrityPlugin(
        secret_key=secret_bytes,
        allow_unstamped_calls=bool(cfg.get("allow_unstamped_calls", False)),
        name=str(cfg.get("name") or "tool_call_integrity"),
    )


def _build_reflect_retry_model_plugin(cfg: dict[str, Any]) -> BasePlugin:
    return ReflectAndRetryModelPlugin(
        name=str(cfg.get("name") or "reflect_retry_model_plugin"),
        max_retries=int(cfg.get("max_retries", 3)),
        throw_exception_if_retry_exceeded=bool(
            cfg.get("throw_exception_if_retry_exceeded", True)
        ),
    )


def _build_auto_tracing_plugin(cfg: dict[str, Any]) -> BasePlugin:
    raw_prefixes = cfg.get("extra_scope_prefixes") or ()
    prefixes = tuple(str(p) for p in raw_prefixes)
    return AutoTracingPlugin(
        name=str(cfg.get("name") or "auto_tracing_plugin"),
        extra_scope_prefixes=prefixes,
    )


def _build_debug_logging_plugin(cfg: dict[str, Any]) -> BasePlugin:
    return DebugLoggingPlugin(
        name=str(cfg.get("name") or "debug_logging_plugin"),
        output_path=str(cfg.get("output_path") or "adk_debug.yaml"),
        include_session_state=bool(cfg.get("include_session_state", True)),
        include_system_instruction=bool(cfg.get("include_system_instruction", True)),
    )


def _build_bigquery_analytics_plugin(cfg: dict[str, Any]) -> BasePlugin:
    try:
        from google.adk.plugins import BigQueryAgentAnalyticsPlugin
    except ImportError as exc:
        raise DomainError(
            "BigQueryAgentAnalyticsPlugin requires optional extra 'google-adk[bigquery-analytics]'."
        ) from exc
    project_id = str(cfg.get("project_id") or "").strip()
    dataset_id = str(cfg.get("dataset_id") or "").strip()
    if not project_id or not dataset_id:
        raise DomainError("BigQueryAgentAnalyticsPlugin requires 'project_id' and 'dataset_id'")
    kwargs: dict[str, Any] = {"project_id": project_id, "dataset_id": dataset_id}
    if cfg.get("table_id"):
        kwargs["table_id"] = str(cfg["table_id"])
    return BigQueryAgentAnalyticsPlugin(**kwargs)


def _build_environment_simulation_plugin(cfg: dict[str, Any]) -> BasePlugin:
    from google.adk.tools.environment_simulation import EnvironmentSimulationFactory
    from google.adk.tools.environment_simulation.environment_simulation_config import (
        EnvironmentSimulationConfig,
    )

    sim_payload = dict(cfg.get("config") or cfg)
    for meta_key in ("type", "plugin", "name"):
        sim_payload.pop(meta_key, None)
    try:
        sim_cfg = EnvironmentSimulationConfig.model_validate(sim_payload)
    except Exception as exc:
        raise DomainError(f"Invalid EnvironmentSimulationConfig: {exc}") from exc
    return EnvironmentSimulationFactory.create_plugin(sim_cfg)


def _build_model_armor_plugin(cfg: dict[str, Any]) -> BasePlugin:
    from google.adk.integrations.model_armor._config import ModelArmorConfig

    ma_payload = dict(cfg.get("config") or cfg)
    plugin_name = str(ma_payload.pop("name", None) or "model_armor_plugin")
    client = ma_payload.pop("client", None)
    credentials = ma_payload.pop("credentials", None)
    for meta_key in ("type", "plugin"):
        ma_payload.pop(meta_key, None)
    try:
        ma_cfg = ModelArmorConfig.model_validate(ma_payload)
    except Exception as exc:
        raise DomainError(f"Invalid ModelArmorConfig: {exc}") from exc

    try:
        from google.adk.integrations.model_armor import ModelArmorPlugin
    except ImportError as exc:
        raise DomainError(
            "ModelArmorPlugin requires optional dependency 'google-cloud-modelarmor'."
        ) from exc

    return ModelArmorPlugin(
        config=ma_cfg,
        name=plugin_name,
        client=client,
        credentials=credentials,
    )


def _build_force_escalation_plugin(cfg: dict[str, Any]) -> BasePlugin:
    from google.adk.tools.model_consult import ForceEscalationPlugin

    kwargs: dict[str, Any] = {}
    if cfg.get("name"):
        kwargs["name"] = str(cfg["name"])
    if cfg.get("tool_name"):
        kwargs["tool_name"] = str(cfg["tool_name"])
    if cfg.get("force_first_consult") is not None:
        kwargs["force_first_consult"] = bool(cfg["force_first_consult"])
    if "force_on_repeat" in cfg:
        val = cfg["force_on_repeat"]
        kwargs["force_on_repeat"] = int(val) if val is not None else None
    if "max_forced" in cfg:
        val = cfg["max_forced"]
        kwargs["max_forced"] = int(val) if val is not None else None
    if cfg.get("require_consult_before") is not None:
        kwargs["require_consult_before"] = list(cfg["require_consult_before"])
    if "max_refusals" in cfg:
        val = cfg["max_refusals"]
        kwargs["max_refusals"] = int(val) if val is not None else None
    try:
        return ForceEscalationPlugin(**kwargs)
    except ValueError as exc:
        raise DomainError(f"Invalid ForceEscalationPlugin config: {exc}") from exc


def _build_model_consult_observability_plugin(cfg: dict[str, Any]) -> BasePlugin:
    from google.adk.tools.model_consult import ModelConsultObservabilityPlugin

    kwargs: dict[str, Any] = {}
    if cfg.get("name"):
        kwargs["name"] = str(cfg["name"])
    if isinstance(cfg.get("prices"), dict):
        kwargs["prices"] = {
            str(k): (float(v[0]), float(v[1]))
            for k, v in cfg["prices"].items()
            if isinstance(v, (list, tuple)) and len(v) == 2
        }
    if callable(cfg.get("on_report")):
        kwargs["on_report"] = cfg["on_report"]
    try:
        return ModelConsultObservabilityPlugin(**kwargs)
    except ValueError as exc:
        raise DomainError(f"Invalid ModelConsultObservabilityPlugin config: {exc}") from exc


def _build_recordings_plugin(cfg: dict[str, Any]) -> BasePlugin:
    from google.adk.cli.plugins.recordings_plugin import RecordingsPlugin

    return RecordingsPlugin(name=str(cfg.get("name") or "adk_recordings"))


def _build_replay_plugin(cfg: dict[str, Any]) -> BasePlugin:
    from google.adk.cli.plugins.replay_plugin import ReplayPlugin

    return ReplayPlugin(name=str(cfg.get("name") or "adk_replay"))


def _build_sandbox_permission_plugin(cfg: dict[str, Any]) -> BasePlugin:
    kwargs: dict[str, Any] = {
        "name": str(cfg.get("name") or "sandbox_permission_plugin"),
    }
    if cfg.get("shell_tools") is not None:
        raw_tools = cfg["shell_tools"]
        if not isinstance(raw_tools, (list, tuple)):
            raise DomainError("SandboxPermissionPlugin.shell_tools must be a list of strings")
        kwargs["shell_tools"] = [str(t) for t in raw_tools]
    return SandboxPermissionPlugin(**kwargs)


def _build_signed_url_redaction_plugin(cfg: dict[str, Any]) -> BasePlugin:
    kwargs: dict[str, Any] = {
        "name": str(cfg.get("name") or "signed_url_redaction_plugin"),
    }
    if cfg.get("placeholder") is not None:
        kwargs["placeholder"] = str(cfg["placeholder"])
    return SignedUrlRedactionPlugin(**kwargs)


def _build_exfil_guard_plugin(cfg: dict[str, Any]) -> BasePlugin:
    kwargs: dict[str, Any] = {
        "name": str(cfg.get("name") or "exfil_guard_plugin"),
    }
    if cfg.get("allowed_hosts") is not None:
        raw_hosts = cfg["allowed_hosts"]
        if not isinstance(raw_hosts, (list, tuple)):
            raise DomainError("ExfilGuardPlugin.allowed_hosts must be a list of strings")
        kwargs["allowed_hosts"] = [str(h) for h in raw_hosts]
    if cfg.get("enforce_host_allowlist") is not None:
        kwargs["enforce_host_allowlist"] = bool(cfg["enforce_host_allowlist"])
    if cfg.get("extra_secret_patterns") is not None:
        raw_secrets = cfg["extra_secret_patterns"]
        if not isinstance(raw_secrets, (list, tuple)):
            raise DomainError("ExfilGuardPlugin.extra_secret_patterns must be a list of strings")
        kwargs["extra_secret_patterns"] = [str(p) for p in raw_secrets]
    if cfg.get("extra_sensitive_paths") is not None:
        raw_paths = cfg["extra_sensitive_paths"]
        if not isinstance(raw_paths, (list, tuple)):
            raise DomainError("ExfilGuardPlugin.extra_sensitive_paths must be a list of strings")
        kwargs["extra_sensitive_paths"] = [str(p) for p in raw_paths]
    if cfg.get("exempt_tools") is not None:
        raw_exempt = cfg["exempt_tools"]
        if not isinstance(raw_exempt, (list, tuple)):
            raise DomainError("ExfilGuardPlugin.exempt_tools must be a list of strings")
        kwargs["exempt_tools"] = [str(t) for t in raw_exempt]
    return ExfilGuardPlugin(**kwargs)


def _build_runtime_guardrails_plugin(cfg: dict[str, Any]) -> BasePlugin:
    kwargs: dict[str, Any] = {
        "name": str(cfg.get("name") or "runtime_guardrails_plugin"),
    }
    if cfg.get("failure_threshold") is not None:
        kwargs["failure_threshold"] = int(cfg["failure_threshold"])
    if cfg.get("no_progress_window") is not None:
        kwargs["no_progress_window"] = int(cfg["no_progress_window"])
    if cfg.get("max_iterations") is not None:
        kwargs["max_iterations"] = int(cfg["max_iterations"])
    if cfg.get("failure_decay_seconds") is not None:
        kwargs["failure_decay_seconds"] = float(cfg["failure_decay_seconds"])
    if cfg.get("graceful_halt") is not None:
        kwargs["graceful_halt"] = bool(cfg["graceful_halt"])
    return RuntimeGuardrailsPlugin(**kwargs)


def _build_tool_output_pruning_plugin(cfg: dict[str, Any]) -> BasePlugin:
    kwargs: dict[str, Any] = {
        "name": str(cfg.get("name") or "tool_output_pruning_plugin"),
    }
    if cfg.get("protect_recent_turns") is not None:
        kwargs["protect_recent_turns"] = int(cfg["protect_recent_turns"])
    if cfg.get("protect_token_budget") is not None:
        kwargs["protect_token_budget"] = int(cfg["protect_token_budget"])
    if cfg.get("min_part_tokens") is not None:
        kwargs["min_part_tokens"] = int(cfg["min_part_tokens"])
    if cfg.get("min_reclaim_tokens") is not None:
        kwargs["min_reclaim_tokens"] = int(cfg["min_reclaim_tokens"])
    if cfg.get("protected_tools") is not None:
        raw_tools = cfg["protected_tools"]
        if not isinstance(raw_tools, (list, tuple)):
            raise DomainError("ToolOutputPruningPlugin.protected_tools must be a list of strings")
        kwargs["protected_tools"] = [str(t) for t in raw_tools]
    return ToolOutputPruningPlugin(**kwargs)


def _build_volatile_reminder_plugin(cfg: dict[str, Any]) -> BasePlugin:
    kwargs: dict[str, Any] = {
        "name": str(cfg.get("name") or "volatile_reminder_plugin"),
    }
    for bool_key in (
        "include_date",
        "include_user_profile",
        "include_budget_warning",
        "include_last_error",
    ):
        if cfg.get(bool_key) is not None:
            kwargs[bool_key] = bool(cfg[bool_key])
    for int_key in ("max_iterations", "warn_at_remaining", "max_error_chars"):
        if cfg.get(int_key) is not None:
            kwargs[int_key] = int(cfg[int_key])
    if cfg.get("state_keys") is not None:
        raw_keys = cfg["state_keys"]
        if not isinstance(raw_keys, (list, tuple)):
            raise DomainError("VolatileReminderPlugin.state_keys must be a list of strings")
        kwargs["state_keys"] = [str(k) for k in raw_keys]
    return VolatileReminderPlugin(**kwargs)


def _build_llm_safety_judge_plugin(cfg: dict[str, Any]) -> BasePlugin:
    kwargs: dict[str, Any] = {
        "name": str(cfg.get("name") or "llm_safety_judge_plugin"),
    }
    if cfg.get("judge_llm") is not None:
        kwargs["judge_llm"] = cfg["judge_llm"]
    if cfg.get("model_provider") is not None:
        kwargs["model_provider"] = str(cfg["model_provider"])
    if cfg.get("model_name") is not None:
        kwargs["model_name"] = str(cfg["model_name"])
    if cfg.get("judge_instruction") is not None:
        kwargs["judge_instruction"] = str(cfg["judge_instruction"])
    if cfg.get("judge_on") is not None:
        raw_hooks = cfg["judge_on"]
        if not isinstance(raw_hooks, (list, tuple, set)):
            raise DomainError("LlmAsAJudgePlugin.judge_on must be a list of hook names")
        kwargs["judge_on"] = list(raw_hooks)
    if callable(cfg.get("analysis_parser")):
        kwargs["analysis_parser"] = cfg["analysis_parser"]
    if cfg.get("fail_closed") is not None:
        kwargs["fail_closed"] = bool(cfg["fail_closed"])
    if cfg.get("max_input_chars") is not None:
        raw_max_chars = cfg["max_input_chars"]
        if isinstance(raw_max_chars, bool):
            raise DomainError("LlmAsAJudgePlugin.max_input_chars must be an integer >= 64")
        try:
            kwargs["max_input_chars"] = int(raw_max_chars)
        except (TypeError, ValueError) as exc:
            raise DomainError("LlmAsAJudgePlugin.max_input_chars must be an integer >= 64") from exc
    return LlmAsAJudgePlugin(**kwargs)


def _build_staged_a2ui_plugin(cfg: dict[str, Any]) -> BasePlugin:
    from saas_agent.agent_runtime.a2ui_staging import StagedA2uiPlugin

    raw_widgets = cfg.get("widgets") or ()
    if not isinstance(raw_widgets, (list, tuple)):
        raise DomainError("StagedA2uiPlugin.widgets must be a list of widget specs")
    return StagedA2uiPlugin(widgets=list(raw_widgets))


class LocalLexicalGroundingClient:
    """Lightweight ADK `GroundingClient` scoring sentence-level support against KB facts."""

    def __init__(self, *, min_support_score: float = 0.25, max_supports_per_sentence: int = 3) -> None:
        from google.adk.integrations.discovery_engine._types import GroundingLimits

        self._limits = GroundingLimits(max_facts=200, max_fact_chars=10000)
        self._min_support_score = max(0.05, min(float(min_support_score), 1.0))
        self._max_supports_per_sentence = max(1, int(max_supports_per_sentence))

    @property
    def limits(self) -> Any:
        return self._limits

    async def check_grounding_async(
        self,
        *,
        answer_candidate: str,
        facts: Sequence[Any],
    ) -> Any:
        import re as _re
        from google.adk.integrations.discovery_engine._types import (
            GroundingResult,
            GroundingStatus,
        )
        from saas_agent.memory_engine.postgres_memory_service import tokenize_hybrid_terms

        if not facts:
            return GroundingResult(
                status=GroundingStatus.SKIPPED_NO_FACTS,
                num_facts_evaluated=0,
            )
        if not answer_candidate or not answer_candidate.strip():
            return GroundingResult(
                status=GroundingStatus.SKIPPED_EMPTY,
                num_facts_evaluated=len(facts),
            )

        fact_chunks: list[types.GroundingChunk] = []
        fact_token_sets: list[set[str]] = []
        for f in facts:
            fact_chunks.append(
                types.GroundingChunk(
                    retrieved_context=types.GroundingChunkRetrievedContext(
                        uri=getattr(f, "link", None),
                        title=getattr(f, "title", None),
                        text=str(getattr(f, "text", "") or "")[:500],
                    )
                )
            )
            fact_token_sets.append(tokenize_hybrid_terms(str(getattr(f, "text", "") or "")))

        # Split preserving exact character offsets, then convert to UTF-8 byte offsets for ADK Segment.
        sent_pattern = _re.compile(r"[^.!?\n。！？]+(?:[.!?。！？]+)?")
        supports: list[types.GroundingSupport] = []
        total_claims = 0
        supported_claims = 0
        for match in sent_pattern.finditer(answer_candidate):
            raw_sent = match.group(0)
            sent_stripped = raw_sent.strip()
            if not sent_stripped:
                continue
            sent_tokens = tokenize_hybrid_terms(sent_stripped)
            if not sent_tokens:
                continue
            total_claims += 1
            lead_ws = len(raw_sent) - len(raw_sent.lstrip())
            trail_ws = len(raw_sent) - len(raw_sent.rstrip())
            char_start = match.start() + lead_ws
            char_end = match.end() - trail_ws
            byte_start = len(answer_candidate[:char_start].encode("utf-8"))
            byte_end = len(answer_candidate[:char_end].encode("utf-8"))

            scored_facts: list[tuple[float, int]] = []
            for idx, f_tokens in enumerate(fact_token_sets):
                if not f_tokens:
                    continue
                overlap = len(sent_tokens & f_tokens) / max(1, len(sent_tokens))
                if overlap >= self._min_support_score:
                    scored_facts.append((round(overlap, 4), idx))
            if scored_facts:
                scored_facts.sort(key=lambda pair: pair[0], reverse=True)
                chosen = scored_facts[: self._max_supports_per_sentence]
                supported_claims += 1
                supports.append(
                    types.GroundingSupport(
                        segment=types.Segment(
                            start_index=byte_start,
                            end_index=byte_end,
                            text=sent_stripped,
                        ),
                        grounding_chunk_indices=[idx for _sc, idx in chosen],
                        confidence_scores=[sc for sc, _idx in chosen],
                    )
                )

        support_score = (supported_claims / total_claims) if total_claims > 0 else 0.0
        metadata = types.GroundingMetadata(
            grounding_chunks=fact_chunks if supports else None,
            grounding_supports=supports or None,
        )
        return GroundingResult(
            status=GroundingStatus.OK,
            num_facts_evaluated=len(facts),
            metadata=metadata,
            support_score=round(support_score, 4),
            num_claims=total_claims,
        )

    async def close(self) -> None:
        return None


def _make_saas_grounding_plugin(
    *,
    client: Any,
    agent_names: Optional[frozenset[str]] = None,
    name: str = "grounding_plugin",
) -> BasePlugin:
    """Build a `GroundingPlugin` subclass that auto-registers TURN KB hits before verification."""
    from google.adk.integrations.discovery_engine._plugin import GroundingPlugin
    from google.adk.integrations.discovery_engine._types import Fact, FactScope

    class SaasGroundingPlugin(GroundingPlugin):
        async def after_model_callback(
            self,
            *,
            callback_context: CallbackContext,
            llm_response: LlmResponse,
        ) -> Optional[LlmResponse]:
            state_obj = getattr(callback_context, "state", None)
            kb_hits = (
                state_obj.get("temp:_saas_kb_grounding_hits")
                if state_obj is not None and hasattr(state_obj, "get")
                else None
            )
            if isinstance(kb_hits, list):
                for hit in kb_hits:
                    if not isinstance(hit, dict):
                        continue
                    text_val = str(hit.get("content") or "").strip()
                    if not text_val:
                        continue
                    fact_id = str(hit.get("chunk_id") or hit.get("document_id") or "").strip()
                    if not fact_id:
                        continue
                    kb_uri = (
                        f"kb://{hit.get('knowledge_base_id')}/documents/"
                        f"{hit.get('document_id')}#chunk={hit.get('chunk_index', 0)}"
                    )
                    title = str(
                        (hit.get("metadata") or {}).get("title")
                        or hit.get("document_id")
                        or "Knowledge Chunk"
                    )
                    try:
                        self.register_fact(
                            Fact(id=fact_id, text=text_val, title=title, link=kb_uri),
                            context=callback_context,
                            scope=FactScope.TURN,
                        )
                    except ValueError:
                        continue
            return await super().after_model_callback(
                callback_context=callback_context,
                llm_response=llm_response,
            )

    return SaasGroundingPlugin(client=client, agent_names=agent_names, name=name)


def _build_grounding_plugin(cfg: dict[str, Any]) -> BasePlugin:
    backend = str(cfg.get("backend") or "local").strip().lower()
    raw_names = cfg.get("agent_names")
    agent_names: Optional[frozenset[str]] = None
    if raw_names is not None:
        if not isinstance(raw_names, (list, tuple, set)):
            raise DomainError("GroundingPlugin.agent_names must be a list of strings")
        agent_names = frozenset(str(n).strip() for n in raw_names if str(n).strip())
    plugin_name = str(cfg.get("name") or "grounding_plugin")
    if backend == "local":
        min_score = float(cfg.get("min_support_score", 0.25))
        client: Any = LocalLexicalGroundingClient(min_support_score=min_score)
        return _make_saas_grounding_plugin(
            client=client,
            agent_names=agent_names,
            name=plugin_name,
        )
    if backend in ("discovery_engine", "gcp", "vertex"):
        try:
            return _make_saas_grounding_plugin(
                client=None,
                agent_names=agent_names,
                name=plugin_name,
            )
        except Exception as exc:
            raise DomainError(
                f"GroundingPlugin backend '{backend}' could not initialize: {exc}"
            ) from exc
    raise DomainError(
        f"Unsupported GroundingPlugin backend '{backend}'; use 'local' or 'discovery_engine'"
    )


def _build_knowledge_grounding_plugin(cfg: dict[str, Any]) -> BasePlugin:
    return KnowledgeGroundingPlugin(
        root_agent_name=str(cfg["root_agent_name"]) if cfg.get("root_agent_name") else None,
        name=str(cfg.get("name") or "knowledge_grounding_plugin"),
    )


PLUGIN_FACTORY_REGISTRY: dict[str, PluginFactory] = {
    "grounding": _build_grounding_plugin,
    "grounding_plugin": _build_grounding_plugin,
    "groundingplugin": _build_grounding_plugin,
    "knowledge_grounding": _build_knowledge_grounding_plugin,
    "knowledgegrounding": _build_knowledge_grounding_plugin,
    "knowledgegroundingplugin": _build_knowledge_grounding_plugin,
    "staged_a2ui": _build_staged_a2ui_plugin,
    "stageda2ui": _build_staged_a2ui_plugin,
    "stageda2uiplugin": _build_staged_a2ui_plugin,
    "exfil_guard": _build_exfil_guard_plugin,
    "exfilguard": _build_exfil_guard_plugin,
    "exfilguardplugin": _build_exfil_guard_plugin,
    "sandbox_permission": _build_sandbox_permission_plugin,
    "sandboxpermission": _build_sandbox_permission_plugin,
    "sandboxpermissionplugin": _build_sandbox_permission_plugin,
    "signed_url_redaction": _build_signed_url_redaction_plugin,
    "signedurlredaction": _build_signed_url_redaction_plugin,
    "signedurlredactionplugin": _build_signed_url_redaction_plugin,
    "runtime_guardrails": _build_runtime_guardrails_plugin,
    "runtimeguardrailsplugin": _build_runtime_guardrails_plugin,
    "tool_output_pruning": _build_tool_output_pruning_plugin,
    "tooloutputpruningplugin": _build_tool_output_pruning_plugin,
    "volatile_reminder": _build_volatile_reminder_plugin,
    "volatilereminderplugin": _build_volatile_reminder_plugin,
    "llm_safety_judge": _build_llm_safety_judge_plugin,
    "llmasajudge": _build_llm_safety_judge_plugin,
    "llmasajudgeplugin": _build_llm_safety_judge_plugin,
    "logging": _build_logging_plugin,
    "loggingplugin": _build_logging_plugin,
    "context_filter": _build_context_filter_plugin,
    "contextfilterplugin": _build_context_filter_plugin,
    "global_instruction": _build_global_instruction_plugin,
    "globalinstructionplugin": _build_global_instruction_plugin,
    "reflect_retry_tool": _build_reflect_retry_plugin,
    "reflectandretrytoolplugin": _build_reflect_retry_plugin,
    "reflect_retry_model": _build_reflect_retry_model_plugin,
    "reflectandretrymodelplugin": _build_reflect_retry_model_plugin,
    "tool_call_integrity": _build_tool_call_integrity_plugin,
    "toolcallintegrityplugin": _build_tool_call_integrity_plugin,
    "auto_tracing": _build_auto_tracing_plugin,
    "autotracingplugin": _build_auto_tracing_plugin,
    "debug_logging": _build_debug_logging_plugin,
    "debugloggingplugin": _build_debug_logging_plugin,
    "bigquery_analytics": _build_bigquery_analytics_plugin,
    "bigqueryagentanalyticsplugin": _build_bigquery_analytics_plugin,
    "environment_simulation": _build_environment_simulation_plugin,
    "environmentsimulation": _build_environment_simulation_plugin,
    "environmentsimulationplugin": _build_environment_simulation_plugin,
    "agent_simulator": _build_environment_simulation_plugin,
    "agentsimulatorplugin": _build_environment_simulation_plugin,
    "force_escalation": _build_force_escalation_plugin,
    "forceescalation": _build_force_escalation_plugin,
    "forceescalationplugin": _build_force_escalation_plugin,
    "model_consult_observability": _build_model_consult_observability_plugin,
    "modelconsultobservability": _build_model_consult_observability_plugin,
    "modelconsultobservabilityplugin": _build_model_consult_observability_plugin,
    "model_armor": _build_model_armor_plugin,
    "modelarmor": _build_model_armor_plugin,
    "modelarmorplugin": _build_model_armor_plugin,
    "recordings": _build_recordings_plugin,
    "recordingsplugin": _build_recordings_plugin,
    "replay": _build_replay_plugin,
    "replayplugin": _build_replay_plugin,
    "save_files_as_artifacts": _build_save_files_plugin,
    "savefilesasartifactsplugin": _build_save_files_plugin,
    "multimodal_tool_results": _build_multimodal_results_plugin,
    "multimodaltoolresultsplugin": _build_multimodal_results_plugin,
    "usage_metering": _build_usage_metering_plugin,
    "usagemeteringplugin": _build_usage_metering_plugin,
    "app_tool_policy": _build_app_tool_policy_plugin,
    "apptoolpolicyplugin": _build_app_tool_policy_plugin,
}


def register_plugin_factory(plugin_type: str, factory: PluginFactory) -> None:
    """Register a custom ADK `BasePlugin` factory under a normalized type key."""
    key = plugin_type.strip().lower()
    if not key:
        raise ValueError("plugin_type must not be empty")
    PLUGIN_FACTORY_REGISTRY[key] = factory


UNSAFE_HOST_PLUGIN_TYPES: frozenset[str] = frozenset(
    {
        "debug_logging",
        "debugloggingplugin",
        "auto_tracing",
        "autotracingplugin",
        "recordings",
        "recordingsplugin",
        "replay",
        "replayplugin",
    }
)


def extract_plugin_spec_type(spec: Any) -> Optional[str]:
    """Extract normalized plugin type key from a string or dict plugin spec."""
    if isinstance(spec, str):
        key = spec.strip().lower()
        return key or None
    if isinstance(spec, dict):
        if spec.get("enabled") is False:
            return None
        raw_type = spec.get("type") or spec.get("plugin") or spec.get("name")
        if not raw_type:
            return None
        key = str(raw_type).strip().lower()
        return key or None
    return None


def validate_tenant_plugin_specs(
    specs: Sequence[Any],
    *,
    allow_unsafe_host_plugins: bool = False,
) -> None:
    """Reject host-filesystem or process-global monkey-patching plugins in tenant configs."""
    if allow_unsafe_host_plugins:
        return
    for spec in specs:
        ptype = extract_plugin_spec_type(spec)
        if ptype in UNSAFE_HOST_PLUGIN_TYPES:
            raise PermissionDeniedError(
                f"Plugin '{ptype}' is disabled for multi-tenant safety"
            )


def build_plugin_from_spec(spec: str | dict[str, Any] | BasePlugin) -> BasePlugin:
    """Instantiate a native ADK `BasePlugin` from a string key, config dict, or instance."""
    if isinstance(spec, BasePlugin):
        return spec

    if isinstance(spec, str):
        plugin_type = spec.strip().lower()
        cfg: dict[str, Any] = {}
    elif isinstance(spec, dict):
        if spec.get("enabled") is False:
            raise DomainError("Disabled plugin spec should be filtered before building")
        raw_type = spec.get("type") or spec.get("plugin") or spec.get("name")
        if not raw_type:
            raise DomainError("Plugin spec dict requires 'type' or 'name'")
        plugin_type = str(raw_type).strip().lower()
        cfg = dict(spec.get("config") or {})
        for k, v in spec.items():
            if k not in ("type", "plugin", "config", "enabled"):
                cfg.setdefault(k, v)
    else:
        raise DomainError(f"Unsupported plugin specification type: {type(spec).__name__}")

    if plugin_type in UNSAFE_HOST_PLUGIN_TYPES and get_settings().is_production:
        raise PermissionDeniedError(
            f"Plugin '{plugin_type}' is disabled for multi-tenant safety in production"
        )

    factory = PLUGIN_FACTORY_REGISTRY.get(plugin_type)
    if factory is None:
        raise DomainError(f"Unknown ADK plugin type: '{plugin_type}'")
    return factory(cfg)


def resolve_plugins(
    plugin_specs: Sequence[str | dict[str, Any] | BasePlugin],
    *,
    default_plugins: Optional[Sequence[str | dict[str, Any] | BasePlugin]] = None,
    extra_plugins: Optional[Sequence[BasePlugin]] = None,
) -> list[BasePlugin]:
    """Resolve and deduplicate ADK `BasePlugin` instances for `App(plugins=...)`.

    Runtime-injected ``extra_plugins`` (e.g. ``UsageMeteringPlugin`` with run totals
    and ``AguiProtocolBridgePlugin`` with the request's sideband tracker) take
    precedence over matching names in ``default_plugins`` or ``plugin_specs`` so
    user/default plugin config cannot silently disable metering or AG-UI bridging.
    """
    configured_by_name: dict[str, BasePlugin] = {}

    configured: list[str | dict[str, Any] | BasePlugin] = []
    if default_plugins:
        configured.extend(default_plugins)
    if plugin_specs:
        configured.extend(plugin_specs)

    for item in configured:
        if isinstance(item, dict) and item.get("enabled") is False:
            continue
        plugin = build_plugin_from_spec(item)
        if plugin.name in configured_by_name:
            continue
        configured_by_name[plugin.name] = plugin

    runtime_by_name: dict[str, BasePlugin] = {}
    for runtime_plugin in extra_plugins or ():
        if runtime_plugin.name in configured_by_name:
            logger.warning(
                "Runtime extra_plugin '%s' (%s) overrides conflicting plugin from agent/default config",
                runtime_plugin.name,
                type(runtime_plugin).__name__,
            )
            configured_by_name.pop(runtime_plugin.name, None)
        runtime_by_name[runtime_plugin.name] = runtime_plugin

    integrity_plugins: list[BasePlugin] = []
    other_runtime: list[BasePlugin] = []
    for plugin in runtime_by_name.values():
        if isinstance(plugin, ToolCallIntegrityPlugin):
            integrity_plugins.append(plugin)
        else:
            other_runtime.append(plugin)

    other_configured: list[BasePlugin] = []
    for plugin in configured_by_name.values():
        if isinstance(plugin, ToolCallIntegrityPlugin):
            integrity_plugins.append(plugin)
        else:
            other_configured.append(plugin)

    return [*integrity_plugins, *other_runtime, *other_configured]
