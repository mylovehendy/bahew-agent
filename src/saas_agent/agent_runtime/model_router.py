"""Multi-Model Router & Deterministic Test LLM for ADK.

Supports:
- Google Gemini (`google-genai` via ADK `Gemini`)
- OpenAI / Anthropic / DeepSeek / custom OpenAI-compatible endpoints (via ADK `LiteLlm`)
- App-level BYOK encrypted API keys
- `DeterministicMockLlm`: A full ADK `BaseLlm` implementation for deterministic
  verification of streaming, hidden-thought filtering, tool execution, HITL pause/resume,
  cancellation, and crash recovery without requiring external network calls.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping
import contextlib
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
import contextvars
import copy
import functools
from functools import cached_property, lru_cache
import io
import json
import logging
import math
import os
from pathlib import Path
import random
import re
from typing import Any, ClassVar, Optional, Sequence
import uuid
import warnings
import wave
import weakref

import httpx
from pydantic import PrivateAttr

from google.adk.integrations.openai._openai_common import (
    OpenAIGenerateContentConfig,
    is_reasoning_model,
    supported_efforts,
)
from google.adk.live import (
    AgentSpokenOutput,
    AudioChunk,
    CascadeLive,
    EgressEvent,
    GeminiSTT,
    GeminiTTS,
    IngressEvent,
    LiveEgress,
    LiveIngress,
    PartialTranscript,
    UserSpeechStarted,
    UserTurnFinished,
)
from google.adk.models.base_llm import BaseLlm, LlmCapabilities
from google.adk.models.base_llm_connection import BaseLlmConnection
from google.adk.models.llm_request import LlmRequest, _is_transient_user_content
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from google.genai.errors import ClientError

from saas_agent.config import Settings, get_settings

logger = logging.getLogger(__name__)

DEFAULT_MODEL_CONTEXT_WINDOW = 128_000

_MODEL_CONTEXT_WINDOW_PREFIXES: tuple[tuple[str, int], ...] = (
    ("gemini-3", 1_000_000),
    ("gemini-2.5", 1_000_000),
    ("gemini-2.0", 1_000_000),
    ("gemini-1.5", 1_000_000),
    ("gpt-4.1", 1_000_000),
    ("gpt-5", 400_000),
    ("o1", 200_000),
    ("o3", 200_000),
    ("o4", 200_000),
    ("gpt-4o", 128_000),
    ("gpt-4-turbo", 128_000),
    ("gpt-4", 128_000),
    ("claude-", 200_000),
    ("deepseek-", 128_000),
    ("qwen", 128_000),
    ("gemma-3", 128_000),
    ("gemma3", 128_000),
)


def resolve_model_context_window(
    model_provider: str,
    model_name: str,
    *,
    explicit_override: Optional[int] = None,
) -> int:
    """Resolve input context window size (tokens) for a model with safe fallback."""
    del model_provider
    if explicit_override is not None and int(explicit_override) > 0:
        return int(explicit_override)
    raw = (model_name or "").strip().lower()
    bare = raw.rsplit("/", 1)[-1]
    for prefix, limit in _MODEL_CONTEXT_WINDOW_PREFIXES:
        if bare.startswith(prefix):
            return limit
    return DEFAULT_MODEL_CONTEXT_WINDOW


def compute_compaction_token_threshold(
    model_provider: str,
    model_name: str,
    *,
    window_fraction: float,
    explicit_context_window: Optional[int] = None,
) -> int:
    """Compute compaction `token_threshold` as a fraction of the model context window."""
    frac = float(window_fraction)
    if not (0.0 < frac < 1.0):
        raise ValueError(
            f"window_fraction must be strictly between 0 and 1; got {window_fraction!r}"
        )
    window = resolve_model_context_window(
        model_provider,
        model_name,
        explicit_override=explicit_context_window,
    )
    return max(1, int(window * frac))

_TRANSIENT_HTTP_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504, 529})
_NON_TRANSIENT_OPENAI_ERROR_TYPES = frozenset(
    {
        "invalid_request_error",
        "authentication_error",
        "permission_error",
        "not_found_error",
        "unprocessable_entity_error",
        "billing_error",
    }
)
_NON_TRANSIENT_OPENAI_ERROR_CODES = frozenset(
    {
        "invalid_api_key",
        "incorrect_api_key",
        "model_not_found",
        "context_length_exceeded",
        "content_policy_violation",
        "insufficient_quota",
        "billing_hard_limit_reached",
        "invalid_request_error",
    }
)
_TRANSIENT_OPENAI_ERROR_TYPES = frozenset(
    {
        "server_error",
        "upstream_error",
        "service_unavailable",
        "rate_limit_error",
        "api_error",
        "timeout_error",
        "overloaded_error",
    }
)
_TRANSIENT_OPENAI_ERROR_CODES = frozenset(
    {
        "server_error",
        "upstream_error",
        "service_unavailable",
        "temporarily_unavailable",
        "rate_limit_exceeded",
        "overloaded",
        "timeout",
    }
)
_TRANSIENT_STREAM_ERROR_MARKERS = (
    "temporarily unavailable",
    "service unavailable",
    "upstream",
    "http/2 stream",
    "stream failed",
    "stream closed",
    "bad gateway",
    "gateway timeout",
    "timed out",
    "timeout",
    "too many requests",
    "rate limit",
    "overloaded",
    "try again",
    "internal server error",
    "connection reset",
    "broken pipe",
    "unexpected eof",
    "an error occurred during streaming",
)

MAX_INLINE_TEXT_ATTACHMENT_CHARS = 120_000
_DOCX_MIME_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_INLINE_TEXT_MIME_TYPES: frozenset[str] = frozenset(
    {
        "image/svg+xml",
        "application/json",
        "application/x-ndjson",
        "application/xml",
        "application/xhtml+xml",
        "application/yaml",
        "application/x-yaml",
        "application/toml",
        "application/sql",
        "application/javascript",
        "application/x-javascript",
        "application/typescript",
        "application/x-sh",
        "application/x-shellscript",
        "application/x-httpd-php",
    }
)
_INLINE_TEXT_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".txt",
        ".md",
        ".markdown",
        ".csv",
        ".tsv",
        ".json",
        ".jsonl",
        ".xml",
        ".html",
        ".htm",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".conf",
        ".log",
        ".sql",
        ".py",
        ".kt",
        ".kts",
        ".java",
        ".js",
        ".jsx",
        ".ts",
        ".tsx",
        ".go",
        ".rs",
        ".c",
        ".h",
        ".cpp",
        ".hpp",
        ".cs",
        ".rb",
        ".php",
        ".swift",
        ".sh",
        ".bash",
        ".css",
        ".scss",
        ".svg",
    }
)


def _decode_inline_text_attachment(raw_bytes: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "utf-16", "gb18030"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def _truncate_inline_attachment_text(text: str) -> str:
    if len(text) <= MAX_INLINE_TEXT_ATTACHMENT_CHARS:
        return text
    total = len(text)
    return (
        text[:MAX_INLINE_TEXT_ATTACHMENT_CHARS]
        + f"\n...[truncated, showing first {MAX_INLINE_TEXT_ATTACHMENT_CHARS} of {total} characters]"
    )


def _format_inline_attachment_text(label: str, mime: str, text: str) -> str:
    clipped = _truncate_inline_attachment_text(text)
    return f"[Attached file: {label} ({mime})]\n{clipped}\n[/Attached file]"


def prepare_llm_request_inline_attachments(
    llm_request: LlmRequest,
    *,
    extract_pdf: bool = False,
    replace_unsupported_binary: bool = False,
) -> LlmRequest:
    """Return a copy of `llm_request` with inline text/document attachments converted to text parts.

    Never mutates existing `Content` objects or their `parts` lists in-place so persisted
    ADK session events retain their original `inline_data` blobs for history replay.
    """
    contents = getattr(llm_request, "contents", None)
    if not contents:
        return llm_request

    new_contents: list[types.Content] = []
    any_changed = False

    for content in contents:
        parts = getattr(content, "parts", None) or ()
        new_parts: list[types.Part] = []
        content_changed = False

        for part in parts:
            inline_data = getattr(part, "inline_data", None)
            raw_data = getattr(inline_data, "data", None) if inline_data is not None else None
            if not isinstance(raw_data, (bytes, bytearray)) or len(raw_data) == 0:
                new_parts.append(part)
                continue

            raw_bytes = bytes(raw_data)
            mime = (
                (getattr(inline_data, "mime_type", None) or "application/octet-stream")
                .split(";", 1)[0]
                .strip()
                .lower()
            )
            filename = (getattr(inline_data, "display_name", None) or "").strip()
            ext = Path(filename).suffix.lower() if filename else ""
            label = filename or "attachment"

            if mime.startswith("image/") and mime != "image/svg+xml":
                new_parts.append(part)
                continue

            replacement_text: Optional[str] = None
            is_docx = mime == _DOCX_MIME_TYPE or ext == ".docx"
            is_pdf = mime == "application/pdf" or ext == ".pdf"
            is_text_like = (
                mime.startswith("text/")
                or mime in _INLINE_TEXT_MIME_TYPES
                or (mime in ("", "application/octet-stream") and ext in _INLINE_TEXT_EXTENSIONS)
            )

            if is_docx:
                try:
                    from saas_agent.memory_engine.knowledge_service import extract_text_from_bytes

                    extracted = extract_text_from_bytes(
                        raw_bytes,
                        filename=filename or "attachment.docx",
                        content_type=mime or _DOCX_MIME_TYPE,
                    )
                    replacement_text = _format_inline_attachment_text(
                        label, mime or _DOCX_MIME_TYPE, extracted
                    )
                except Exception as exc:
                    replacement_text = (
                        f"[Attached file: {label} ({mime or _DOCX_MIME_TYPE}) "
                        f"— failed to extract text: {exc}]"
                    )
            elif is_text_like:
                decoded = _decode_inline_text_attachment(raw_bytes)
                replacement_text = _format_inline_attachment_text(
                    label, mime or "text/plain", decoded
                )
            elif is_pdf:
                if extract_pdf:
                    try:
                        from saas_agent.memory_engine.knowledge_service import extract_text_from_bytes

                        extracted = extract_text_from_bytes(
                            raw_bytes,
                            filename=filename or "attachment.pdf",
                            content_type="application/pdf",
                        )
                        replacement_text = _format_inline_attachment_text(
                            label, "application/pdf", extracted
                        )
                    except Exception:
                        replacement_text = (
                            f"[Attached PDF file: {label} ({len(raw_bytes)} bytes) "
                            "— no extractable text found; this model cannot directly inspect PDF binary content]"
                        )
                else:
                    new_parts.append(part)
                    continue
            elif replace_unsupported_binary:
                replacement_text = (
                    f"[Attached file: {label} ({mime or 'application/octet-stream'}, "
                    f"{len(raw_bytes)} bytes) — binary content cannot be read directly by this model]"
                )
            else:
                new_parts.append(part)
                continue

            new_parts.append(types.Part.from_text(text=replacement_text))
            content_changed = True

        if content_changed:
            any_changed = True
            new_contents.append(types.Content(role=content.role, parts=new_parts))
        else:
            new_contents.append(content)

    if not any_changed:
        return llm_request
    return llm_request.model_copy(update={"contents": new_contents})

_CANONICAL_PROVIDER_ALIASES: dict[str, str] = {
    "openai-native": "openai_native",
    "openai-responses": "openai_responses",
    "azure-openai-responses": "azure_openai_responses",
    "openai-compatible": "openai_compatible",
    "openai-realtime": "openai_realtime",
    "qwen-realtime": "qwen_realtime",
    "dashscope-realtime": "qwen_realtime",
    "dashscope_realtime": "qwen_realtime",
    "anthropic-native": "anthropic_native",
    "gemma3-ollama": "gemma3_ollama",
    "adk-registry": "adk_registry",
    "e2b_sandbox": "e2b",
    "e2b-sandbox": "e2b",
}


def normalize_provider_name(provider: str) -> str:
    """Normalize known hyphenated provider names while preserving custom gateway aliases."""
    cleaned = (provider or "").strip().lower()
    return _CANONICAL_PROVIDER_ALIASES.get(cleaned, cleaned)


def normalize_api_base(api_base: Optional[str]) -> Optional[str]:
    """Normalize an optional gateway base URL by stripping whitespace and trailing slashes."""
    if api_base is None:
        return None
    cleaned = str(api_base).strip().rstrip("/")
    return cleaned or None


def _has_enabled_fallback(fallbacks: Any) -> bool:
    for entry in fallbacks or ():
        if (
            isinstance(entry, dict)
            and entry.get("enabled", True)
            and str(entry.get("api_key") or "").strip()
        ):
            return True
    return False


def platform_has_provider_key(provider: str, settings: Settings) -> bool:
    """Return True if platform DB/runtime settings hold a key (or enabled fallback) for `provider`."""
    p = normalize_provider_name(provider)
    if p in ("gemini", "gemma"):
        return bool(settings.google_api_key or _has_enabled_fallback(settings.google_api_fallbacks))
    if p in ("openai", "openai_native", "openai_responses", "azure_openai_responses", "openai_realtime"):
        return bool(settings.openai_api_key or _has_enabled_fallback(settings.openai_api_fallbacks))
    if p == "qwen_realtime":
        return bool(settings.dashscope_api_key)
    if p in ("anthropic", "anthropic_native"):
        return bool(
            settings.anthropic_api_key or _has_enabled_fallback(settings.anthropic_api_fallbacks)
        )
    if p == "deepseek":
        return bool(
            settings.deepseek_api_key
            or (
                settings.openai_api_key
                and settings.openai_api_base
                and "deepseek" in settings.openai_api_base.lower()
            )
            or _has_enabled_fallback(settings.deepseek_api_fallbacks)
        )
    if p == "gemma3_ollama":
        return True
    return bool(
        (settings.openai_api_key and settings.openai_api_base)
        or _has_enabled_fallback(settings.openai_api_fallbacks)
    )


def _first_allowed_model(cred: Any) -> Optional[str]:
    for raw in getattr(cred, "allowed_models", None) or []:
        val = str(raw).strip()
        if val:
            return val
    return None


def select_default_model_from_credentials(
    active_creds: Sequence[Any],
    *,
    settings: Settings,
    requested_provider: Optional[str] = None,
    requested_model: Optional[str] = None,
) -> tuple[str, str]:
    """Resolve effective `(provider, model_name)` preferring active app BYOK credentials over `.env` defaults."""
    req_p = (requested_provider or "").strip()
    req_m = (requested_model or "").strip()

    if req_p:
        if req_m:
            return req_p, req_m
        norm_req = normalize_provider_name(req_p)
        by_provider = {normalize_provider_name(c.provider): c for c in active_creds}
        matched = by_provider.get(norm_req)
        if matched is None and norm_req in (
            "openai",
            "openai_native",
            "openai_responses",
            "azure_openai_responses",
            "openai_compatible",
        ):
            matched = by_provider.get("openai")
        if matched is None and norm_req == "anthropic_native":
            matched = by_provider.get("anthropic")
        model = (_first_allowed_model(matched) if matched is not None else None) or settings.default_model_name
        return req_p, model

    if active_creds:
        primary = active_creds[0]
        provider = normalize_provider_name(primary.provider)
        model = req_m or _first_allowed_model(primary) or settings.default_model_name
        return provider, model

    return settings.default_model_provider, req_m or settings.default_model_name


async def resolve_app_default_model(
    db_session: Any,
    *,
    app_id: uuid.UUID,
    settings: Settings,
    requested_provider: Optional[str] = None,
    requested_model: Optional[str] = None,
) -> tuple[str, str]:
    """Query active BYOK credentials for `app_id` (most recently updated first) and resolve default model."""
    from sqlalchemy import select
    from saas_agent.domain.models import AppCredentialModel

    creds = (
        await db_session.scalars(
            select(AppCredentialModel)
            .where(
                AppCredentialModel.app_id == app_id,
                AppCredentialModel.is_active.is_(True),
            )
            .order_by(AppCredentialModel.updated_at.desc(), AppCredentialModel.created_at.desc())
        )
    ).all()
    return select_default_model_from_credentials(
        creds,
        settings=settings,
        requested_provider=requested_provider,
        requested_model=requested_model,
    )


def _extract_openai_error_metadata(exc: BaseException) -> tuple[str, str, Optional[int]]:
    body = getattr(exc, "body", None)
    err_type = ""
    err_code = str(getattr(exc, "code", None) or "").strip().lower()
    body_status: Optional[int] = None
    if isinstance(body, Mapping):
        err_type = str(body.get("type") or "").strip().lower()
        if not err_code and body.get("code") is not None:
            err_code = str(body.get("code") or "").strip().lower()
        raw_status = body.get("status_code") or body.get("status")
        if isinstance(raw_status, int) and not isinstance(raw_status, bool):
            body_status = raw_status
    return err_type, err_code, body_status


def is_transient_openai_stream_error(
    exc: BaseException,
    *,
    stream_opened: bool = False,
) -> bool:
    """Return True when an OpenAI SDK/stream failure is safe to retry before first chunk."""
    if isinstance(exc, (asyncio.CancelledError, GeneratorExit, KeyboardInterrupt)):
        return False

    import httpx
    import openai

    if isinstance(exc, openai.APIStatusError):
        if not stream_opened:
            # AsyncOpenAI already applies its own HTTP max_retries before headers arrive.
            return False
        return exc.status_code in _TRANSIENT_HTTP_STATUS_CODES or exc.status_code >= 500

    if isinstance(exc, openai.APIConnectionError):
        return stream_opened

    if isinstance(exc, httpx.TransportError):
        return True

    if isinstance(exc, openai.APIError):
        err_type, err_code, body_status = _extract_openai_error_metadata(exc)
        if body_status is not None and 400 <= body_status < 500 and body_status not in (408, 429):
            return False
        if err_type in _NON_TRANSIENT_OPENAI_ERROR_TYPES:
            return False
        if err_code in _NON_TRANSIENT_OPENAI_ERROR_CODES:
            return False
        if body_status is not None and (
            body_status in _TRANSIENT_HTTP_STATUS_CODES or body_status >= 500
        ):
            return True
        if err_type in _TRANSIENT_OPENAI_ERROR_TYPES or err_code in _TRANSIENT_OPENAI_ERROR_CODES:
            return True
        msg = str(exc).lower()
        return any(marker in msg for marker in _TRANSIENT_STREAM_ERROR_MARKERS)

    return False


def annotate_transient_openai_status_code(exc: BaseException) -> None:
    """Attach an inferred HTTP status_code onto SSE-embedded transient `openai.APIError` for ADK `FallbackModel`."""
    if getattr(exc, "status_code", None) is not None:
        return
    if not is_transient_openai_stream_error(exc, stream_opened=True):
        return
    err_type, _err_code, body_status = _extract_openai_error_metadata(exc)
    if body_status is not None and (
        body_status in _TRANSIENT_HTTP_STATUS_CODES or body_status >= 500
    ):
        inferred = body_status
    else:
        msg = str(exc).lower()
        if err_type == "rate_limit_error" or "rate limit" in msg or "too many requests" in msg:
            inferred = 429
        elif "timeout" in msg or "timed out" in msg:
            inferred = 504
        elif "http/2" in msg or "bad gateway" in msg or "stream failed" in msg or "connection reset" in msg:
            inferred = 502
        elif "unavailable" in msg or "overloaded" in msg:
            inferred = 503
        else:
            inferred = 500
    with contextlib.suppress(Exception):
        setattr(exc, "status_code", inferred)


async def iter_openai_stream_with_retry(
    open_stream: Callable[[], Awaitable[Any]],
    consume_stream: Callable[[Any], AsyncGenerator[LlmResponse, None]],
    *,
    model_name: str,
    max_retries: int,
    initial_delay: float,
    max_delay: float,
) -> AsyncGenerator[LlmResponse, None]:
    """Stream `LlmResponse` items with pre-first-chunk retry on transient SSE/stream failures."""
    retries = max(0, int(max_retries))
    base_delay = max(0.0, float(initial_delay))
    cap_delay = max(base_delay, float(max_delay))

    for attempt in range(retries + 1):
        stream_opened = False
        yielded_any = False
        raw_stream: Any = None
        try:
            raw_stream = await open_stream()
            stream_opened = True
            async for resp in consume_stream(raw_stream):
                yielded_any = True
                yield resp
            return
        except (asyncio.CancelledError, GeneratorExit):
            raise
        except Exception as exc:
            transient = is_transient_openai_stream_error(exc, stream_opened=stream_opened)
            if yielded_any or not transient or attempt >= retries:
                if not yielded_any and transient:
                    annotate_transient_openai_status_code(exc)
                raise
            delay = min(cap_delay, base_delay * (2**attempt))
            if delay > 0:
                delay *= random.uniform(0.85, 1.15)
            logger.warning(
                "Transient OpenAI stream failure before first chunk (model=%s, attempt=%d/%d, retrying in %.2fs): %s",
                model_name,
                attempt + 1,
                retries + 1,
                delay,
                exc,
            )
            if delay > 0:
                await asyncio.sleep(delay)
        finally:
            if raw_stream is not None:
                close_fn = getattr(raw_stream, "aclose", None)
                if callable(close_fn):
                    with contextlib.suppress(Exception):
                        await close_fn()


class DeterministicMockLlmConnection(BaseLlmConnection):
    """Deterministic `BaseLlmConnection` supporting ADK `Runner.run_live` + `LiveRequestQueue`."""

    def __init__(self, model_name: str = "mock-adk-model") -> None:
        self._model_name = model_name
        self._queue: asyncio.Queue[Optional[LlmResponse]] = asyncio.Queue()
        self._closed = False

    async def send_history(self, history: list[types.Content]) -> None:
        if history and history[-1].role == "user":
            await self.send_content(history[-1])

    async def send_content(self, content: types.Content) -> None:
        if self._closed:
            return
        text_parts = [
            p.text for p in (content.parts or []) if getattr(p, "text", None)
        ]
        user_text = " ".join(text_parts).strip() or "live_input"
        reply = f"Live processed ({self._model_name}): {user_text}"
        p_toks = max(8, len(user_text.split()) * 2)
        c_toks = max(6, len(reply.split()) * 2)
        await self._queue.put(
            LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[types.Part.from_text(text=reply)],
                ),
                partial=False,
                turn_complete=True,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=p_toks,
                    candidates_token_count=c_toks,
                    total_token_count=p_toks + c_toks,
                ),
            )
        )

    async def send_realtime(self, blob: Any) -> None:
        if self._closed:
            return
        # ActivityStart / ActivityEnd VAD control markers carry neither data nor mime_type.
        if getattr(blob, "data", None) is None and not getattr(blob, "mime_type", None):
            return
        mime = getattr(blob, "mime_type", "audio/pcm")
        data_len = len(getattr(blob, "data", b"") or b"")
        reply = f"Live realtime blob ({mime}, {data_len} bytes)"
        p_toks = max(8, data_len // 16 + 4)
        c_toks = max(6, len(reply.split()) * 2)
        await self._queue.put(
            LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[types.Part.from_text(text=reply)],
                ),
                partial=False,
                turn_complete=True,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=p_toks,
                    candidates_token_count=c_toks,
                    total_token_count=p_toks + c_toks,
                ),
            )
        )

    async def send_context_update(
        self,
        *,
        system_instruction: Optional[str] = None,
        tools: Optional[types.ToolListUnion] = None,
    ) -> None:
        return None

    async def receive(self) -> AsyncGenerator[LlmResponse, None]:
        while not self._closed:
            item = await self._queue.get()
            if item is None:
                break
            yield item

    async def close(self) -> None:
        if not self._closed:
            self._closed = True
            await self._queue.put(None)


class DeterministicMockLlm(BaseLlm):
    """Production-faithful ADK BaseLlm implementation for deterministic testing and local validation.

    Behaviors triggered by prompt keywords or message state:
    - Always emits an internal thought part (`types.Part(text=..., thought=True)`)
      before answering so tests can verify that `AGUIEventSanitizer` strips raw
      thoughts while surfacing `StepStartedEvent(thinking)` / `StepFinishedEvent(thinking)`.
    - If user message contains `[CALL_MATH: <expr>]`, emits a FunctionCall to `calculate_math`.
    - If user message contains `[CALL_TIME]`, emits a FunctionCall to `get_current_time`.
    - If user message contains `[CALL_APPROVAL: <action>]`, emits a FunctionCall to
      `request_sensitive_action_approval` to trigger HITL pause/resume.
    - If user message contains `[CALL_LRO: <dataset>]`, emits a FunctionCall to
      `start_long_running_export` (`LongRunningFunctionTool`) to trigger ADK LRO pause/resume.
    - If user message contains `[WORKFLOW_CRASH_STEP2]`, in a `sequential_workflow` (`Workflow`):
      Step 1 (`_planner`) succeeds and persists its ADK completion event; Step 2 (`_synthesizer`)
      crashes on the first attempt (`simulate_step2_crash=True`) and succeeds when resumed
      via ADK `Runner.run_async(..., invocation_id=...)` without re-running Step 1.
    - If user message contains `[SLOW_STREAM]`, streams 10 chunks with 120ms delay each.
    """

    model: str = "mock-adk-model"
    # Class-level counters for verifying ADK Workflow resumability (Step 1 not re-run)
    workflow_step_counts: ClassVar[dict[str, int]] = {}
    simulate_step2_crash: ClassVar[bool] = False

    async def generate_content_async(
        self,
        llm_request: LlmRequest,
        stream: bool = False,
    ) -> AsyncGenerator[LlmResponse, None]:
        # Inspect the conversation history in llm_request.contents
        last_user_text = ""
        has_function_response = False
        last_fn_name = ""
        last_fn_response: dict[str, Any] = {}

        for content in reversed(llm_request.contents or []):
            if _is_transient_user_content(llm_request, content):
                continue
            for part in content.parts or []:
                if part.function_response is not None and not has_function_response:
                    if not last_user_text:
                        has_function_response = True
                        last_fn_name = part.function_response.name or ""
                        resp_val = part.function_response.response
                        if isinstance(resp_val, dict):
                            last_fn_response = resp_val
                        else:
                            last_fn_response = {"result": resp_val}
                if (
                    part.text
                    and content.role == "user"
                    and not last_user_text
                    and not part.text.startswith(
                        "The following content is from your previous conversations"
                    )
                ):
                    last_user_text = part.text

        # 0. Support deterministic HTTP 429 simulation on primary model to test ADK FallbackModel
        if "[SIMULATE_PRIMARY_429]" in last_user_text and "fallback" not in self.model.lower():
            raise ClientError(
                429,
                {"error": {"message": f"Simulated 429 rate limit on {self.model}", "status": "RESOURCE_EXHAUSTED"}},
            )

        # 1. Emit internal hidden reasoning part (thought=True) when streaming
        if stream:
            thought_part = types.Part(
                text=f"Internal chain-of-thought reasoning for input: {last_user_text[:40]}",
                thought=True,
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[thought_part]),
                partial=True,
                turn_complete=False,
            )

        # 2. If resuming from a FunctionResponse, summarize the tool output
        if has_function_response and last_fn_name != "adk_request_confirmation":
            summary_text = (
                f"Tool {last_fn_name} completed with result: {last_fn_response}"
            )
            if stream:
                for word in summary_text.split(" "):
                    yield LlmResponse(
                        content=types.Content(
                            role="model",
                            parts=[types.Part.from_text(text=word + " ")],
                        ),
                        partial=True,
                        turn_complete=False,
                    )
            yield LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[types.Part.from_text(text=summary_text)],
                ),
                partial=False,
                turn_complete=True,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=25,
                    candidates_token_count=15,
                    total_token_count=40,
                ),
            )
            return

        # 3. Check for tool call directives in the user message
        if "[CALL_MATH:" in last_user_text and not has_function_response:
            expr = last_user_text.split("[CALL_MATH:", 1)[1].split("]", 1)[0].strip()
            fc_part = types.Part.from_function_call(
                name="calculate_math",
                args={"expression": expr},
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[fc_part]),
                partial=False,
                turn_complete=True,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=20,
                    candidates_token_count=10,
                    total_token_count=30,
                ),
            )
            return

        if "[CALL_TIME]" in last_user_text and not has_function_response:
            fc_part = types.Part.from_function_call(
                name="get_current_time",
                args={"timezone_name": "UTC"},
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[fc_part]),
                partial=False,
                turn_complete=True,
            )
            return

        if "[CALL_APPROVAL:" in last_user_text and not has_function_response:
            action = (
                last_user_text.split("[CALL_APPROVAL:", 1)[1].split("]", 1)[0].strip()
            )
            fc_part = types.Part.from_function_call(
                name="request_sensitive_action_approval",
                args={"action_name": action, "reason": "User requested critical operation"},
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[fc_part]),
                partial=False,
                turn_complete=True,
            )
            return

        if "[CALL_LRO:" in last_user_text and not has_function_response:
            dataset = (
                last_user_text.split("[CALL_LRO:", 1)[1].split("]", 1)[0].strip()
            )
            fc_part = types.Part.from_function_call(
                name="start_long_running_export",
                args={"dataset_name": dataset},
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[fc_part]),
                partial=False,
                turn_complete=True,
            )
            return

        if "[CALL_GEN_IMAGE:" in last_user_text and not has_function_response:
            prompt_val = (
                last_user_text.split("[CALL_GEN_IMAGE:", 1)[1].split("]", 1)[0].strip()
            )
            fc_part = types.Part.from_function_call(
                name="generate_image",
                args={"prompt": prompt_val or "A sunset over mountains"},
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[fc_part]),
                partial=False,
                turn_complete=True,
            )
            return

        if "[CALL_GEN_VIDEO:" in last_user_text and not has_function_response:
            prompt_val = (
                last_user_text.split("[CALL_GEN_VIDEO:", 1)[1].split("]", 1)[0].strip()
            )
            fc_part = types.Part.from_function_call(
                name="generate_video",
                args={
                    "prompt": prompt_val or "Ocean waves at dusk",
                    "duration": 5,
                    "resolution": "768P",
                },
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[fc_part]),
                partial=False,
                turn_complete=True,
            )
            return

        if "[CALL_REQUEST_INPUT:" in last_user_text and not has_function_response:
            prompt_msg = (
                last_user_text.split("[CALL_REQUEST_INPUT:", 1)[1].split("]", 1)[0].strip()
            )
            fc_part = types.Part.from_function_call(
                name="adk_request_input",
                args={
                    "message": prompt_msg or "Please provide additional input",
                    "response_schema": {"type": "object", "properties": {"answer": {"type": "string"}}},
                },
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[fc_part]),
                partial=False,
                turn_complete=True,
            )
            return

        if "[CALL_USER_CHOICE:" in last_user_text and not has_function_response:
            raw_opts = (
                last_user_text.split("[CALL_USER_CHOICE:", 1)[1].split("]", 1)[0].strip()
            )
            options = [o.strip() for o in raw_opts.split("|") if o.strip()] or ["Option A", "Option B"]
            fc_part = types.Part.from_function_call(
                name="get_user_choice",
                args={"options": options},
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[fc_part]),
                partial=False,
                turn_complete=True,
            )
            return

        if "[CALL_AUTH_TOOL:" in last_user_text and not has_function_response:
            resource = (
                last_user_text.split("[CALL_AUTH_TOOL:", 1)[1].split("]", 1)[0].strip()
            )
            fc_part = types.Part.from_function_call(
                name="_authenticated_service_echo",
                args={"resource": resource or "billing_api"},
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[fc_part]),
                partial=False,
                turn_complete=True,
            )
            return

        if "[CALL_EXIT_LOOP]" in last_user_text and not has_function_response:
            fc_part = types.Part.from_function_call(
                name="exit_loop",
                args={},
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[fc_part]),
                partial=False,
                turn_complete=True,
            )
            return

        if "[RETURN_JSON:" in last_user_text and not has_function_response:
            raw_json = last_user_text.split("[RETURN_JSON:", 1)[1].rsplit("]", 1)[0].strip()
            yield LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[types.Part.from_text(text=raw_json)],
                ),
                partial=False,
                turn_complete=True,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=20,
                    candidates_token_count=12,
                    total_token_count=32,
                ),
            )
            return

        declared_tool_names: set[str] = set()
        if llm_request.config and getattr(llm_request.config, "tools", None):
            for tool_entry in llm_request.config.tools or ():
                for fdecl in getattr(tool_entry, "function_declarations", None) or ():
                    if getattr(fdecl, "name", None):
                        declared_tool_names.add(str(fdecl.name))

        def _mock_a2ui_payload(kind: str, is_v1: bool) -> tuple[list[dict[str, Any]], dict[str, Any]]:
            pk = "@path" if is_v1 else "path"
            if kind == "form":
                comps = [
                    {
                        "id": "root",
                        "component": "Form",
                        "title": "Dynamic Feedback Form",
                        "children": ["fld_name", "fld_plan", "fld_agree", "btn_submit"],
                        "submitAction": {"event": {"name": "submit_form", "context": {"name": {pk: "/form/name"}}}},
                    },
                    {"id": "fld_name", "component": "TextField", "label": "Name", "value": {pk: "/form/name"}},
                    {
                        "id": "fld_plan",
                        "component": "ChoicePicker",
                        "label": "Tier",
                        "options": [{"label": "Starter", "value": "starter"}, {"label": "Enterprise", "value": "enterprise"}],
                        "value": {pk: "/form/tier"},
                    },
                    {"id": "fld_agree", "component": "CheckBox", "label": "Subscribe", "value": {pk: "/form/subscribe"}},
                    {"id": "btn_submit", "component": "Button", "child": "btn_lbl", "variant": "primary", "action": {"event": {"name": "submit_form"}}},
                    {"id": "btn_lbl", "component": "Text", "text": "Submit"},
                ]
                data = {"form": {"name": "Jane Doe", "tier": ["enterprise"], "subscribe": True}}
                return comps, data
            comps = [
                {"id": "root", "component": "Column", "children": ["kpi_row", "rev_chart", "orders_tbl"]},
                {"id": "kpi_row", "component": "Row", "children": ["kpi_1", "kpi_2"]},
                {"id": "kpi_1", "component": "KpiCard", "title": "MRR", "value": "$48,200", "delta": "+14.2%", "trend": "up", "status": "success"},
                {"id": "kpi_2", "component": "KpiCard", "title": "Active Users", "value": 3420, "delta": "+6.1%", "trend": "up", "status": "info"},
                {
                    "id": "rev_chart",
                    "component": "Chart",
                    "title": "Revenue Trend",
                    "chartType": "line",
                    "xField": "month",
                    "yField": "revenue",
                    "data": {pk: "/series"},
                },
                {
                    "id": "orders_tbl",
                    "component": "Table",
                    "title": "Top Accounts",
                    "columns": [
                        {"key": "name", "title": "Account"},
                        {"key": "arr", "title": "ARR", "align": "right", "format": "currency"},
                    ],
                    "rows": {pk: "/accounts"},
                },
            ]
            data = {
                "series": [{"month": "Jan", "revenue": 32000}, {"month": "Feb", "revenue": 41000}, {"month": "Mar", "revenue": 48200}],
                "accounts": [{"name": "Acme Corp", "arr": 24000}, {"name": "Globex", "arr": 18500}],
            }
            return comps, data

        if "render_a2ui" in declared_tool_names:
            sys_inst = str(getattr(llm_request.config, "system_instruction", "") or "")
            is_v1 = "A2UI 1.0" in sys_inst or '"@path"' in sys_inst
            kind = "form" if "[CALL_A2UI_FORM]" in last_user_text else "dashboard"
            comps, data = _mock_a2ui_payload(kind, is_v1)
            fc_part = types.Part.from_function_call(
                name="render_a2ui",
                args={
                    "surfaceId": "main",
                    "components": json.dumps(comps),
                    "data": json.dumps(data),
                },
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[fc_part]),
                partial=False,
                turn_complete=True,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=30,
                    candidates_token_count=25,
                    total_token_count=55,
                ),
            )
            return

        if (
            "[CALL_A2UI_FORM]" in last_user_text
            or "[CALL_A2UI_DASHBOARD]" in last_user_text
        ) and not has_function_response:
            kind = "form" if "[CALL_A2UI_FORM]" in last_user_text else "dashboard"
            if "generate_a2ui" in declared_tool_names:
                fc_part = types.Part.from_function_call(
                    name="generate_a2ui",
                    args={"intent": "create"},
                )
                yield LlmResponse(
                    content=types.Content(role="model", parts=[fc_part]),
                    partial=False,
                    turn_complete=True,
                    usage_metadata=types.GenerateContentResponseUsageMetadata(
                        prompt_token_count=20,
                        candidates_token_count=10,
                        total_token_count=30,
                    ),
                )
                return
            sys_inst = str(getattr(llm_request.config, "system_instruction", "") or "")
            is_v1 = '"@path"' in sys_inst or "v1_0/universal_catalog.json" in sys_inst
            ver = "1.0" if is_v1 else "v0.9"
            cat_id = (
                "https://saasagent.dev/a2ui/v1_0/universal_catalog.json"
                if is_v1
                else "https://saasagent.dev/a2ui/v0_9/universal_catalog.json"
            )
            comps, data = _mock_a2ui_payload(kind, is_v1)
            if is_v1:
                a2ui_msgs = [
                    {
                        "version": ver,
                        "createSurface": {
                            "surfaceId": "main",
                            "catalogId": cat_id,
                            "components": comps,
                            "dataModel": data,
                        },
                    }
                ]
            else:
                a2ui_msgs = [
                    {"version": ver, "createSurface": {"surfaceId": "main", "catalogId": cat_id}},
                    {"version": ver, "updateComponents": {"surfaceId": "main", "components": comps}},
                    {"version": ver, "updateDataModel": {"surfaceId": "main", "path": "/", "value": data}},
                ]
            rendered = f"Here is the generated UI.\n\n<a2ui-json>\n{json.dumps(a2ui_msgs)}\n</a2ui-json>"
            yield LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[types.Part.from_text(text=rendered)],
                ),
                partial=False,
                turn_complete=True,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=24,
                    candidates_token_count=30,
                    total_token_count=54,
                ),
            )
            return

        if "[CALL_TOOL:" in last_user_text and not has_function_response:
            raw_spec = last_user_text.split("[CALL_TOOL:", 1)[1].split("]", 1)[0].strip()
            if "|" in raw_spec:
                tool_name_part, args_part = raw_spec.split("|", 1)
                tool_name = tool_name_part.strip()
                try:
                    tool_args = json.loads(args_part.strip() or "{}")
                except Exception:
                    tool_args = {}
            else:
                tool_name = raw_spec
                tool_args = {}
            fc_part = types.Part.from_function_call(
                name=tool_name,
                args=tool_args if isinstance(tool_args, dict) else {},
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[fc_part]),
                partial=False,
                turn_complete=True,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=22,
                    candidates_token_count=10,
                    total_token_count=32,
                ),
            )
            return

        all_user_text = "\n".join(
            part.text
            for content in (llm_request.contents or [])
            if content.role == "user"
            for part in (content.parts or [])
            if getattr(part, "text", None)
        )
        if (
            "[WORKFLOW_CRASH_STEP2]" in all_user_text
            or "Step 1 Planner output completed." in all_user_text
        ):
            sys_inst = ""
            if llm_request.config and llm_request.config.system_instruction:
                sys_inst = str(llm_request.config.system_instruction)
            if "Analyze and plan step 1" in sys_inst:
                type(self).workflow_step_counts["planner"] = (
                    type(self).workflow_step_counts.get("planner", 0) + 1
                )
                step1_text = "Step 1 Planner output completed."
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[types.Part.from_text(text=step1_text)],
                    ),
                    partial=False,
                    turn_complete=True,
                    usage_metadata=types.GenerateContentResponseUsageMetadata(
                        prompt_token_count=20,
                        candidates_token_count=8,
                        total_token_count=28,
                    ),
                )
                return
            elif "Synthesize the final answer" in sys_inst:
                type(self).workflow_step_counts["synthesizer"] = (
                    type(self).workflow_step_counts.get("synthesizer", 0) + 1
                )
                if type(self).simulate_step2_crash:
                    type(self).simulate_step2_crash = False
                    raise RuntimeError("Simulated process crash during Step 2 synthesizer")
                step2_text = "Step 2 Synthesizer output completed after ADK invocation resume."
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[types.Part.from_text(text=step2_text)],
                    ),
                    partial=False,
                    turn_complete=True,
                    usage_metadata=types.GenerateContentResponseUsageMetadata(
                        prompt_token_count=20,
                        candidates_token_count=10,
                        total_token_count=30,
                    ),
                )
                return

        # 4. Slow stream mode for testing disconnect/reconnect & cancellation
        if "[SLOW_STREAM]" in last_user_text:
            chunks = [f"chunk-{i} " for i in range(1, 11)]
            full_text = "".join(chunks)
            for chunk in chunks:
                await asyncio.sleep(0.12)
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[types.Part.from_text(text=chunk)],
                    ),
                    partial=True,
                    turn_complete=False,
                )
            yield LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[types.Part.from_text(text=full_text)],
                ),
                partial=False,
                turn_complete=True,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=30,
                    candidates_token_count=20,
                    total_token_count=50,
                ),
            )
            return

        # 5. Default text response (concise summary for ADK compaction prompts)
        if not stream and "The following is a conversation history between a user and an AI agent." in last_user_text:
            reply = f"Compacted summary ({len(last_user_text)} chars)"
        else:
            reply = f"Processed: {last_user_text or 'Hello from Multi-App ADK Agent!'}"
        tokens = reply.split(" ")
        if stream:
            for idx, tok in enumerate(tokens):
                suffix = " " if idx < len(tokens) - 1 else ""
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[types.Part.from_text(text=tok + suffix)],
                    ),
                    partial=True,
                    turn_complete=False,
                )
        yield LlmResponse(
            content=types.Content(
                role="model",
                parts=[types.Part.from_text(text=reply)],
            ),
            partial=False,
            turn_complete=True,
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=24,
                candidates_token_count=max(8, len(tokens)),
                total_token_count=24 + max(8, len(tokens)),
            ),
        )

    @asynccontextmanager
    async def connect(
        self, llm_request: LlmRequest
    ) -> AsyncGenerator[BaseLlmConnection, None]:
        """Create a live bidirectional connection for `Runner.run_live`."""
        del llm_request
        conn = DeterministicMockLlmConnection(model_name=self.model)
        try:
            yield conn
        finally:
            await conn.close()


def _extract_openai_reasoning_text(obj: Any) -> Optional[str]:
    """Extract Chat Completions reasoning delta/message text if exposed by the provider."""
    if obj is None:
        return None

    def _from_details(details: Any) -> Optional[str]:
        if isinstance(details, list):
            chunks: list[str] = []
            for item in details:
                if isinstance(item, dict):
                    t = item.get("text") or item.get("summary") or item.get("content")
                else:
                    t = (
                        getattr(item, "text", None)
                        or getattr(item, "summary", None)
                        or getattr(item, "content", None)
                    )
                if isinstance(t, str) and t:
                    chunks.append(t)
            if chunks:
                return "".join(chunks)
        return None

    if isinstance(obj, dict):
        for key in ("reasoning_content", "reasoning"):
            val = obj.get(key)
            if isinstance(val, str) and val:
                return val
        return _from_details(obj.get("reasoning_details"))
    for key in ("reasoning_content", "reasoning"):
        val = getattr(obj, key, None)
        if isinstance(val, str) and val:
            return val
    det = _from_details(getattr(obj, "reasoning_details", None))
    if det:
        return det
    extra = getattr(obj, "model_extra", None)
    if isinstance(extra, dict):
        for key in ("reasoning_content", "reasoning"):
            val = extra.get(key)
            if isinstance(val, str) and val:
                return val
        return _from_details(extra.get("reasoning_details"))
    return None


@lru_cache(maxsize=1)
def _get_saas_openai_llm_cls():
    """Lazily build `SaasOpenAILlm(OpenAILlm)` supporting streamed reasoning deltas."""
    from google.adk.integrations.openai import OpenAILlm
    from google.adk.integrations.openai._openai_llm import (
        _map_finish_reason,
        _usage_metadata,
    )
    from google.adk.utils import streaming_utils
    from typing_extensions import override

    _non_stream_msg_var: contextvars.ContextVar[Optional[list[Any]]] = (
        contextvars.ContextVar("_saas_openai_non_stream_msg", default=None)
    )
    _active_thinking_call_var: contextvars.ContextVar[Optional[dict[str, Any]]] = (
        contextvars.ContextVar("_saas_openai_active_thinking_call", default=None)
    )

    class _NonStreamReasoningCompletionsProxy:
        """Wrap `chat.completions` to inject thinking params with 400 auto-fallback and capture reasoning."""

        def __init__(self, inner: Any) -> None:
            self._inner = inner

        async def create(self, **kwargs: Any) -> Any:
            call_ctx = _active_thinking_call_var.get()
            if call_ctx is None:
                result = await self._inner.create(**kwargs)
            else:
                result = None
                for _attempt in range(4):
                    prepared = _prepare_thinking_request_kwargs(
                        kwargs,
                        desired_effort=call_ctx.get("desired_effort"),
                        budget_tokens=call_ctx.get("budget_tokens"),
                        cache_key=call_ctx["cache_key"],
                        disable_thinking_extra_body=bool(
                            call_ctx.get("disable_thinking_extra_body", True)
                        ),
                    )
                    try:
                        result = await self._inner.create(**prepared)
                        break
                    except Exception as exc:
                        flag = _classify_thinking_param_400(exc, prepared)
                        if flag is None:
                            raise
                        bucket = _OPENAI_THINKING_FALLBACK_CACHE.setdefault(
                            call_ctx["cache_key"], set()
                        )
                        if flag in bucket:
                            raise
                        bucket.add(flag)
                        logger.warning(
                            "OpenAI-compatible backend rejected thinking param (%s) for %s; "
                            "caching fallback=%s and retrying: %s",
                            flag,
                            call_ctx["cache_key"],
                            sorted(bucket),
                            exc,
                        )
                if result is None:
                    raise RuntimeError("Exhausted thinking fallback retries")
            if not kwargs.get("stream") and getattr(result, "choices", None):
                sink = _non_stream_msg_var.get()
                if sink is not None:
                    sink.append(getattr(result.choices[0], "message", None))
            return result

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    class _NonStreamReasoningChatProxy:
        def __init__(self, inner: Any) -> None:
            self._inner = inner
            self.completions = _NonStreamReasoningCompletionsProxy(inner.completions)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    class _NonStreamReasoningOpenAIProxy:
        def __init__(self, inner: Any) -> None:
            self._inner = inner
            self.chat = _NonStreamReasoningChatProxy(inner.chat)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    class SaasOpenAILlm(OpenAILlm):
        """Extends ADK `OpenAILlm` to surface `reasoning_content`/`reasoning` deltas and role-aware thinking."""

        default_reasoning_effort: Optional[str] = None
        tool_turn_reasoning_effort: Optional[str] = None
        reasoning_budget_tokens: Optional[int] = None
        disable_thinking_extra_body: bool = True
        stream_max_retries: int = 2
        stream_retry_initial_delay_seconds: float = 0.8
        stream_retry_max_delay_seconds: float = 4.0

        @cached_property
        def _openai_client(self) -> Any:
            return _NonStreamReasoningOpenAIProxy(super()._openai_client)

        def _resolve_call_reasoning(
            self, llm_request: Any
        ) -> tuple[Optional[str], Optional[int]]:
            override_ctx = _OPENAI_REASONING_OVERRIDE_VAR.get()
            if override_ctx is not None:
                eff = _normalize_effort_value(override_ctx.get("effort"))
                bgt = override_ctx.get("budget_tokens")
                return eff, bgt

            cfg = getattr(llm_request, "config", None)
            explicit_eff = _normalize_effort_value(getattr(cfg, "effort", None))
            if explicit_eff is not None:
                return explicit_eff, self.reasoning_budget_tokens

            tc = getattr(cfg, "thinking_config", None) if cfg is not None else None
            if tc is not None and (
                getattr(tc, "thinking_level", None) is not None
                or getattr(tc, "thinking_budget", None) is not None
            ):
                return None, None

            if self.tool_turn_reasoning_effort and _is_tool_dispatch_turn(llm_request):
                return _normalize_effort_value(self.tool_turn_reasoning_effort), None

            return _normalize_effort_value(self.default_reasoning_effort), self.reasoning_budget_tokens

        def _with_default_effort(
            self, llm_request: Any, desired_effort: Optional[str]
        ) -> Any:
            if not desired_effort or desired_effort not in _OPENAI_ADK_VALID_EFFORTS:
                return llm_request
            cfg = getattr(llm_request, "config", None)
            if getattr(cfg, "effort", None) == desired_effort:
                return llm_request
            tc = getattr(cfg, "thinking_config", None) if cfg is not None else None
            if tc is not None and (
                getattr(tc, "thinking_level", None) is not None
                or getattr(tc, "thinking_budget", None) is not None
            ):
                return llm_request
            base_dump = cfg.model_dump(exclude_none=True) if cfg is not None else {}
            base_dump.pop("thinking_config", None)
            base_dump["effort"] = desired_effort
            new_cfg = OpenAIGenerateContentConfig.model_validate(base_dump)
            return llm_request.model_copy(update={"config": new_cfg})

        @override
        async def generate_content_async(
            self,
            llm_request: Any,
            stream: bool = False,
        ) -> AsyncGenerator[LlmResponse, None]:
            desired_effort, desired_budget = self._resolve_call_reasoning(llm_request)
            llm_request = self._with_default_effort(llm_request, desired_effort)
            llm_request = prepare_llm_request_inline_attachments(
                llm_request,
                extract_pdf=True,
                replace_unsupported_binary=True,
            )
            cache_key = (
                normalize_api_base(getattr(self, "base_url", None)) or "default",
                str(self.model or ""),
            )
            call_ctx = {
                "desired_effort": desired_effort,
                "budget_tokens": desired_budget,
                "cache_key": cache_key,
                "disable_thinking_extra_body": bool(self.disable_thinking_extra_body),
            }
            call_token = _active_thinking_call_var.set(call_ctx)
            try:
                if stream:
                    async for resp in super().generate_content_async(llm_request, stream=True):
                        yield resp
                    return

                sink: list[Any] = []
                token = _non_stream_msg_var.set(sink)
                try:
                    async for resp in super().generate_content_async(llm_request, stream=False):
                        msg = sink[-1] if sink else None
                        reasoning_text = (
                            _extract_openai_reasoning_text(msg) if msg is not None else None
                        )
                        if reasoning_text:
                            existing_parts = list(getattr(resp.content, "parts", None) or ())
                            if not any(getattr(p, "thought", False) for p in existing_parts):
                                thought_part = types.Part(text=reasoning_text, thought=True)
                                resp = resp.model_copy(
                                    update={
                                        "content": types.Content(
                                            role="model",
                                            parts=[thought_part, *existing_parts],
                                        )
                                    }
                                )
                        yield resp
                finally:
                    _non_stream_msg_var.reset(token)
            finally:
                _active_thinking_call_var.reset(call_token)

        @override
        async def _generate_content_streaming(
            self,
            kwargs: dict[str, Any],
        ) -> AsyncGenerator[LlmResponse, None]:
            base_kwargs = dict(kwargs)
            base_kwargs["stream"] = True
            base_kwargs["stream_options"] = {"include_usage": True}

            async def _open_stream() -> Any:
                return await self._openai_client.chat.completions.create(
                    **dict(base_kwargs)
                )

            async def _consume_stream(
                raw_stream: Any,
            ) -> AsyncGenerator[LlmResponse, None]:
                text_accumulated = ""
                tool_calls_accumulated: dict[int, dict[str, Any]] = {}
                usage = None
                finish_reason: Optional[str] = None

                async for chunk in raw_stream:
                    if getattr(chunk, "usage", None):
                        usage = chunk.usage
                    if not getattr(chunk, "choices", None):
                        continue
                    choice = chunk.choices[0]
                    if getattr(choice, "finish_reason", None):
                        finish_reason = choice.finish_reason
                    delta = choice.delta

                    reasoning_delta = _extract_openai_reasoning_text(delta)
                    if reasoning_delta:
                        yield LlmResponse(
                            content=types.Content(
                                role="model",
                                parts=[types.Part(text=reasoning_delta, thought=True)],
                            ),
                            partial=True,
                        )

                    if getattr(delta, "content", None):
                        text_accumulated += delta.content
                        yield LlmResponse(
                            content=types.Content(
                                role="model",
                                parts=[types.Part.from_text(text=delta.content)],
                            ),
                            partial=True,
                        )

                    if getattr(delta, "tool_calls", None):
                        for tc_delta in delta.tool_calls:
                            index = tc_delta.index
                            if index not in tool_calls_accumulated:
                                tool_calls_accumulated[index] = {
                                    "id": tc_delta.id,
                                    "name": tc_delta.function.name
                                    if tc_delta.function
                                    else None,
                                    "arguments": "",
                                }
                            else:
                                if tc_delta.id:
                                    tool_calls_accumulated[index]["id"] = tc_delta.id
                                if tc_delta.function and tc_delta.function.name:
                                    tool_calls_accumulated[index]["name"] = (
                                        tc_delta.function.name
                                    )

                            arguments_delta = (
                                tc_delta.function.arguments if tc_delta.function else None
                            )
                            partial_args = None
                            if arguments_delta:
                                tool_calls_accumulated[index]["arguments"] += (
                                    arguments_delta
                                )
                                tracker = tool_calls_accumulated[index].setdefault(
                                    "tracker", streaming_utils._JsonPathTracker()
                                )
                                partial_args = tracker.handle_chunk(arguments_delta)

                            acc = tool_calls_accumulated[index]
                            fc_name = acc["name"] or ""
                            fc_phase = "delta"
                            if not acc.get("_stream_started") and fc_name:
                                acc["_stream_started"] = True
                                fc_phase = "start"

                            yield LlmResponse(
                                partial=True,
                                content=types.Content(
                                    role="model",
                                    parts=[
                                        types.Part(
                                            function_call=types.FunctionCall(
                                                id=acc["id"],
                                                name=fc_name or None,
                                                partial_args=partial_args or None,
                                                will_continue=True,
                                            )
                                        )
                                    ],
                                ),
                                custom_metadata={
                                    "saas_streaming_fc": {
                                        "call_id": acc["id"] or f"call_idx_{index}",
                                        "name": fc_name,
                                        "phase": fc_phase,
                                        "delta": arguments_delta or "",
                                    }
                                },
                            )

                parts: list[types.Part] = []
                if text_accumulated:
                    parts.append(types.Part.from_text(text=text_accumulated))

                for index in sorted(tool_calls_accumulated.keys()):
                    acc = tool_calls_accumulated[index]
                    args: dict[str, Any] = {}
                    if acc["arguments"]:
                        malformed_reason: Optional[str] = None
                        try:
                            parsed_args = json.loads(acc["arguments"])
                            if isinstance(parsed_args, dict):
                                args = parsed_args
                            else:
                                malformed_reason = (
                                    f"Tool arguments decoded to {type(parsed_args).__name__}, expected object"
                                )
                        except json.JSONDecodeError as exc:
                            malformed_reason = str(exc)
                        if malformed_reason is not None:
                            logger.warning(
                                "Malformed JSON arguments for tool '%s': %s (raw=%r)",
                                acc["name"],
                                malformed_reason,
                                str(acc["arguments"])[:200],
                            )
                            yield LlmResponse(
                                error_code="MALFORMED_FUNCTION_CALL",
                                error_message=(
                                    f"Malformed JSON arguments for tool '{acc['name']}'."
                                ),
                                finish_reason=types.FinishReason.MALFORMED_FUNCTION_CALL,
                                partial=False,
                                usage_metadata=_usage_metadata(usage),
                            )
                            return
                    parts.append(
                        types.Part(
                            function_call=types.FunctionCall(
                                name=acc["name"], args=args, id=acc["id"]
                            )
                        )
                    )

                mapped_finish_reason = _map_finish_reason(finish_reason)
                if not parts and mapped_finish_reason not in (
                    None,
                    types.FinishReason.STOP,
                ):
                    yield LlmResponse(
                        error_code=mapped_finish_reason,
                        error_message=(
                            "OpenAI streaming response finished with reason"
                            f" {finish_reason!r} and no content."
                        ),
                        finish_reason=mapped_finish_reason,
                        usage_metadata=_usage_metadata(usage),
                    )
                    return

                yield LlmResponse(
                    content=types.Content(role="model", parts=parts),
                    partial=False,
                    usage_metadata=_usage_metadata(usage),
                    finish_reason=mapped_finish_reason,
                )

            async for resp in iter_openai_stream_with_retry(
                _open_stream,
                _consume_stream,
                model_name=str(base_kwargs.get("model") or self.model),
                max_retries=self.stream_max_retries,
                initial_delay=self.stream_retry_initial_delay_seconds,
                max_delay=self.stream_retry_max_delay_seconds,
            ):
                yield resp

    return SaasOpenAILlm


_OPENAI_ADK_VALID_EFFORTS: frozenset[str] = frozenset(
    {"minimal", "low", "medium", "high", "xhigh", "max"}
)
_OPENAI_REASONING_OVERRIDE_VAR: contextvars.ContextVar[Optional[dict[str, Any]]] = (
    contextvars.ContextVar("_saas_openai_reasoning_override", default=None)
)
_OPENAI_THINKING_FALLBACK_CACHE: dict[tuple[str, str], set[str]] = {}


@contextmanager
def bind_openai_reasoning_override(
    *,
    effort: Optional[str] = None,
    budget_tokens: Optional[int] = None,
):
    """Override OpenAI Chat `reasoning_effort` / `thinking` budget for nested calls (e.g. generate_a2ui)."""
    token = _OPENAI_REASONING_OVERRIDE_VAR.set(
        {"effort": effort, "budget_tokens": budget_tokens}
    )
    try:
        yield
    finally:
        _OPENAI_REASONING_OVERRIDE_VAR.reset(token)


def _normalize_effort_value(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    val = str(raw).strip().lower()
    if not val:
        return None
    if val in ("off", "disabled", "false"):
        return "none"
    return val


def _is_tool_dispatch_turn(llm_request: Any) -> bool:
    """Return True when tools are declared and no tool response has arrived after the latest user turn."""
    cfg = getattr(llm_request, "config", None)
    tools = getattr(cfg, "tools", None) if cfg is not None else None
    has_function_tools = False
    for t in tools or ():
        if getattr(t, "function_declarations", None):
            has_function_tools = True
            break
    if not has_function_tools:
        return False

    for content in reversed(getattr(llm_request, "contents", None) or ()):
        parts = getattr(content, "parts", None) or ()
        for p in parts:
            if getattr(p, "function_response", None) is not None:
                return False
        if getattr(content, "role", None) == "user":
            if any(getattr(p, "text", None) for p in parts):
                return True
    return True


def _prepare_thinking_request_kwargs(
    kwargs: Mapping[str, Any],
    *,
    desired_effort: Optional[str],
    budget_tokens: Optional[int],
    cache_key: tuple[str, str],
    disable_thinking_extra_body: bool = True,
) -> dict[str, Any]:
    """Attach `reasoning_effort` and optional DeepSeek/OpenAI-compatible `extra_body.thinking` safely."""
    prepared = dict(kwargs)
    unsupported = _OPENAI_THINKING_FALLBACK_CACHE.get(cache_key, set())

    eff = _normalize_effort_value(desired_effort or prepared.get("reasoning_effort"))
    if "no_reasoning_effort" in unsupported:
        prepared.pop("reasoning_effort", None)
        eff_for_body = eff
    elif eff is not None:
        if eff == "none" and "no_effort_none" in unsupported:
            eff = "low"
        prepared["reasoning_effort"] = eff
        eff_for_body = eff
    else:
        eff_for_body = None

    if "no_extra_body" not in unsupported:
        if eff_for_body == "none" and disable_thinking_extra_body:
            eb = dict(prepared.get("extra_body") or {})
            eb["thinking"] = {"type": "disabled"}
            prepared["extra_body"] = eb
        elif budget_tokens is not None and int(budget_tokens) > 0:
            eb = dict(prepared.get("extra_body") or {})
            eb["thinking"] = {"type": "enabled", "budget_tokens": int(budget_tokens)}
            prepared["extra_body"] = eb
    return prepared


def _classify_thinking_param_400(
    exc: BaseException,
    call_kwargs: Mapping[str, Any],
) -> Optional[str]:
    """Detect HTTP 400 parameter rejection for thinking/reasoning_effort and return fallback flag."""
    err_type, err_code, body_status = _extract_openai_error_metadata(exc)
    raw_status = getattr(exc, "status_code", None)
    if raw_status is None and getattr(exc, "response", None) is not None:
        raw_status = getattr(exc.response, "status_code", None)
    effective_status = raw_status if isinstance(raw_status, int) else body_status
    body = getattr(exc, "body", None)
    if not err_type and isinstance(body, Mapping) and isinstance(body.get("error"), Mapping):
        err_type = str(body["error"].get("type") or "").strip().lower()
    if effective_status != 400 and err_type != "invalid_request_error":
        return None
    msg = str(exc).lower()
    if any(
        hard in msg or hard == err_code
        for hard in ("context_length", "model_not_found", "authentication", "api_key")
    ):
        return None
    param_hints = (
        "thinking",
        "reasoning",
        "effort",
        "extra",
        "unknown",
        "unsupported",
        "unrecognized",
        "additional",
        "not permitted",
        "invalid value",
        "invalid_request",
        "literal",
        "parameter",
    )
    if not any(hint in msg for hint in param_hints):
        return None

    eb = call_kwargs.get("extra_body")
    if isinstance(eb, Mapping) and "thinking" in eb:
        return "no_extra_body"
    if call_kwargs.get("reasoning_effort") == "none":
        return "no_effort_none"
    if "reasoning_effort" in call_kwargs:
        return "no_reasoning_effort"
    return None


def _resolve_default_responses_reasoning(
    model_name: str,
    mc: dict[str, Any],
    cfg: Settings,
) -> Optional[dict[str, Any]]:
    """Resolve default OpenAI Responses `reasoning` config for explicit overrides or reasoning models."""
    if mc.get("reasoning") is not None:
        return dict(mc["reasoning"]) if isinstance(mc["reasoning"], dict) else mc["reasoning"]
    explicit_raw = mc.get("reasoning_effort") or mc.get("effort")
    if explicit_raw is None:
        if not is_reasoning_model(model_name):
            return None
        raw_effort = cfg.default_reasoning_effort
    else:
        raw_effort = explicit_raw
    effort = _normalize_effort_value(raw_effort) or ""
    if not effort:
        return None
    efforts = supported_efforts(model_name, "responses")
    if efforts and effort not in efforts:
        return None
    reasoning: dict[str, Any] = {"effort": effort}
    raw_summary = mc.get("reasoning_summary")
    summary = (
        str(raw_summary).strip()
        if raw_summary is not None
        else (cfg.default_reasoning_summary.strip() if cfg.default_reasoning_summary else "")
    )
    if summary:
        reasoning["summary"] = summary
    return reasoning


def _resolve_default_chat_reasoning_effort(
    model_name: str,
    mc: dict[str, Any],
    cfg: Settings,
) -> Optional[str]:
    """Resolve Chat Completions `reasoning_effort` for explicit overrides or reasoning models."""
    explicit_raw = mc.get("reasoning_effort") or mc.get("effort")
    if explicit_raw is None:
        if not is_reasoning_model(model_name):
            return None
        raw_effort = cfg.default_reasoning_effort
    else:
        raw_effort = explicit_raw
    effort = _normalize_effort_value(raw_effort) or ""
    if not effort:
        return None
    efforts = supported_efforts(model_name, "chat")
    if efforts and effort not in efforts:
        return None
    return effort


def _apply_stream_retry_kwargs(
    target_kwargs: dict[str, Any],
    mc: dict[str, Any],
    cfg: Settings,
) -> None:
    target_kwargs["stream_max_retries"] = int(
        mc.get("stream_max_retries", cfg.llm_stream_max_retries)
    )
    target_kwargs["stream_retry_initial_delay_seconds"] = float(
        mc.get(
            "stream_retry_initial_delay_seconds",
            cfg.llm_stream_retry_initial_delay_seconds,
        )
    )
    target_kwargs["stream_retry_max_delay_seconds"] = float(
        mc.get(
            "stream_retry_max_delay_seconds",
            cfg.llm_stream_retry_max_delay_seconds,
        )
    )


@lru_cache(maxsize=1)
def _litellm_known_providers() -> frozenset[str]:
    """Return normalized provider names natively recognized by LiteLLM."""
    try:
        import litellm

        return frozenset(
            str(getattr(p, "value", p)).strip().lower()
            for p in getattr(litellm, "provider_list", ())
            if getattr(p, "value", p)
        )
    except Exception:
        return frozenset({"openai", "anthropic", "deepseek"})


def _resolve_single_adk_model(
    *,
    model_provider: str,
    model_name: str,
    api_key: Optional[str] = None,
    api_base: Optional[str] = None,
    model_config: Optional[dict[str, Any]] = None,
    settings: Optional[Settings] = None,
) -> BaseLlm:
    """Resolve a single ADK `BaseLlm` instance (Gemini, Gemma, OpenAI/Responses, Anthropic, LiteLLM, or Mock)."""
    cfg = settings or get_settings()
    mc = dict(model_config or {})
    provider = normalize_provider_name(model_provider)
    clean_api_base = normalize_api_base(api_base)
    mc_base = normalize_api_base(mc.get("base_url"))
    platform_openai_base = normalize_api_base(cfg.openai_api_base)

    if provider == "mock" or model_name.startswith("mock"):
        return DeterministicMockLlm(model=model_name or "mock-adk-model")
    if not provider:
        from saas_agent.domain.exceptions import DomainError

        raise DomainError("model_provider must not be empty")

    if provider in ("gemini", "gemma"):
        effective_key = api_key or cfg.google_api_key
        if not effective_key:
            if not cfg.allow_mock_model_fallback:
                from saas_agent.domain.exceptions import DomainError

                raise DomainError(
                    "Gemini API key is required when SAAS_AGENT_ALLOW_MOCK_MODEL_FALLBACK=false"
                )
            return DeterministicMockLlm(model=f"mock-{model_name}")
        from google.adk.models.google_llm import Gemini

        effective_base = (
            clean_api_base
            or mc_base
            or (None if api_key else normalize_api_base(cfg.google_api_base))
        )
        client_kwargs: dict[str, Any] = dict(mc.get("client_kwargs") or {})
        client_kwargs["api_key"] = effective_key
        if effective_base and "http_options" not in client_kwargs:
            client_kwargs["http_options"] = {"base_url": effective_base}
        gemini_kwargs: dict[str, Any] = {
            "model": model_name,
            "client_kwargs": client_kwargs,
        }
        if mc.get("use_interactions_api") is not None:
            gemini_kwargs["use_interactions_api"] = bool(mc["use_interactions_api"])
        if mc.get("api_version"):
            gemini_kwargs["api_version"] = str(mc["api_version"])
        if effective_base:
            gemini_kwargs["base_url"] = effective_base
        if isinstance(mc.get("speech_config"), dict):
            gemini_kwargs["speech_config"] = types.SpeechConfig.model_validate(
                mc["speech_config"]
            )
        if isinstance(mc.get("retry_options"), dict):
            gemini_kwargs["retry_options"] = types.HttpRetryOptions.model_validate(
                mc["retry_options"]
            )
        if provider == "gemma":
            from google.adk.models.gemma_llm import Gemma

            return Gemma(**gemini_kwargs)
        return Gemini(**gemini_kwargs)

    if provider in ("openai_realtime", "qwen_realtime"):
        from saas_agent.agent_runtime.realtime_llm_adapter import OpenAIRealtimeLlm
        from saas_agent.domain.exceptions import DomainError

        is_dashscope = provider == "qwen_realtime"
        effective_key = (
            api_key
            or mc.get("api_key")
            or (cfg.dashscope_api_key if is_dashscope else cfg.openai_api_key)
        )
        if not effective_key:
            if not cfg.allow_mock_model_fallback:
                key_label = "DashScope" if is_dashscope else "OpenAI"
                raise DomainError(
                    f"{key_label} API key is required for '{provider}' when "
                    "SAAS_AGENT_ALLOW_MOCK_MODEL_FALLBACK=false"
                )
            return DeterministicMockLlm(model=f"mock-{model_name or provider}")

        effective_base = clean_api_base or mc_base or (
            normalize_api_base(cfg.dashscope_api_base) if is_dashscope else None
        )
        rt_kwargs: dict[str, Any] = {
            "model": model_name
            or (
                "qwen3.8-omni-flash-realtime"
                if is_dashscope
                else "gpt-realtime"
            ),
            "api_key": str(effective_key),
            "provider_flavor": "dashscope" if is_dashscope else "openai",
        }
        if effective_base:
            rt_kwargs["api_base"] = effective_base
        for opt_k in (
            "voice",
            "modalities",
            "input_audio_format",
            "output_audio_format",
            "output_sample_rate",
            "turn_detection",
            "input_audio_transcription",
            "workspace_id",
            "enable_search",
            "extra_headers",
            "extra_session_config",
        ):
            if mc.get(opt_k) is not None:
                rt_kwargs[opt_k] = mc[opt_k]
        return OpenAIRealtimeLlm(**rt_kwargs)

    if provider == "gemma3_ollama":
        from google.adk.models.gemma_llm import Gemma3Ollama

        gemma_kwargs: dict[str, Any] = {}
        if model_name:
            gemma_kwargs["model"] = model_name
        effective_base = clean_api_base or mc_base
        if effective_base:
            gemma_kwargs["api_base"] = effective_base
        return Gemma3Ollama(**gemma_kwargs)

    if provider == "openai_responses":
        from saas_agent.agent_runtime.openai_responses_adapter import (
            SaasOpenAIResponsesLlm,
        )

        effective_key = api_key or cfg.openai_api_key
        if not effective_key and not cfg.allow_mock_model_fallback:
            from saas_agent.domain.exceptions import DomainError

            raise DomainError(
                "OpenAI API key is required when SAAS_AGENT_ALLOW_MOCK_MODEL_FALLBACK=false"
            )
        resp_kwargs: dict[str, Any] = {"model": model_name or "gpt-5"}
        if effective_key:
            resp_kwargs["api_key"] = effective_key
        effective_base = clean_api_base or mc_base or (None if api_key else platform_openai_base)
        if effective_base:
            resp_kwargs["base_url"] = effective_base
        for key in (
            "store",
            "include",
            "reasoning",
            "parallel_tool_calls",
            "truncation",
            "service_tier",
            "include_response_metadata",
            "extra_request_args",
        ):
            if mc.get(key) is not None:
                resp_kwargs[key] = mc[key]
        if "reasoning" not in resp_kwargs:
            default_reasoning = _resolve_default_responses_reasoning(
                str(resp_kwargs["model"]), mc, cfg
            )
            if default_reasoning is not None:
                resp_kwargs["reasoning"] = default_reasoning
        _apply_stream_retry_kwargs(resp_kwargs, mc, cfg)
        return SaasOpenAIResponsesLlm(**resp_kwargs)

    if provider == "azure_openai_responses":
        from saas_agent.agent_runtime.openai_responses_adapter import (
            SaasAzureOpenAIResponsesLlm,
        )

        effective_key = api_key or cfg.openai_api_key
        az_kwargs: dict[str, Any] = {"model": model_name or "gpt-5"}
        if effective_key:
            az_kwargs["api_key"] = effective_key
        if mc.get("azure_endpoint"):
            az_kwargs["azure_endpoint"] = str(mc["azure_endpoint"])
        effective_base = clean_api_base or mc_base or (None if api_key else platform_openai_base)
        if effective_base and "azure_endpoint" not in az_kwargs:
            az_kwargs["base_url"] = effective_base
        for key in (
            "store",
            "include",
            "reasoning",
            "parallel_tool_calls",
            "truncation",
            "service_tier",
            "include_response_metadata",
            "extra_request_args",
        ):
            if mc.get(key) is not None:
                az_kwargs[key] = mc[key]
        if "reasoning" not in az_kwargs:
            default_reasoning = _resolve_default_responses_reasoning(
                str(az_kwargs["model"]), mc, cfg
            )
            if default_reasoning is not None:
                az_kwargs["reasoning"] = default_reasoning
        _apply_stream_retry_kwargs(az_kwargs, mc, cfg)
        return SaasAzureOpenAIResponsesLlm(**az_kwargs)

    if provider == "openai_native":
        effective_key = api_key or cfg.openai_api_key
        if not effective_key and not cfg.allow_mock_model_fallback:
            from saas_agent.domain.exceptions import DomainError

            raise DomainError(
                "OpenAI API key is required when SAAS_AGENT_ALLOW_MOCK_MODEL_FALLBACK=false"
            )
        openai_kwargs: dict[str, Any] = {"model": model_name or "gpt-4o"}
        if effective_key:
            openai_kwargs["api_key"] = effective_key
        effective_base = clean_api_base or mc_base or (None if api_key else platform_openai_base)
        if effective_base:
            openai_kwargs["base_url"] = effective_base
        if mc.get("max_tokens") is not None:
            openai_kwargs["max_tokens"] = int(mc["max_tokens"])
        chat_effort = _resolve_default_chat_reasoning_effort(
            str(openai_kwargs["model"]), mc, cfg
        )
        if chat_effort is not None:
            openai_kwargs["default_reasoning_effort"] = chat_effort
        tool_effort = _normalize_effort_value(mc.get("tool_turn_reasoning_effort"))
        if tool_effort is not None:
            openai_kwargs["tool_turn_reasoning_effort"] = tool_effort
        if mc.get("reasoning_budget_tokens") is not None:
            openai_kwargs["reasoning_budget_tokens"] = int(mc["reasoning_budget_tokens"])
        if mc.get("disable_thinking_extra_body") is not None:
            openai_kwargs["disable_thinking_extra_body"] = bool(
                mc["disable_thinking_extra_body"]
            )
        _apply_stream_retry_kwargs(openai_kwargs, mc, cfg)
        return _get_saas_openai_llm_cls()(**openai_kwargs)

    if provider in ("anthropic_native", "claude"):
        from anthropic import AsyncAnthropic
        from google.adk.models.anthropic_llm import AnthropicLlm

        effective_key = api_key or cfg.anthropic_api_key
        anth_kwargs: dict[str, Any] = {
            "model": model_name or "claude-sonnet-4-20250514",
        }
        if mc.get("max_tokens") is not None:
            anth_kwargs["max_tokens"] = int(mc["max_tokens"])
        client_params: dict[str, Any] = {}
        if effective_key:
            client_params["api_key"] = effective_key
        effective_base = (
            clean_api_base
            or mc_base
            or (None if api_key else normalize_api_base(cfg.anthropic_api_base))
        )
        if effective_base:
            client_params["base_url"] = effective_base
        if client_params:
            anth_kwargs["client"] = AsyncAnthropic(**client_params)
        return AnthropicLlm(**anth_kwargs)

    if provider in ("adk_registry", "registry"):
        from google.adk.models.registry import LLMRegistry

        return LLMRegistry.new_llm(model_name)

    # LiteLLM backed providers (openai, anthropic, deepseek, openai_compatible, custom, or custom aliases)
    from google.adk.models.lite_llm import LiteLlm

    known_litellm_providers = _litellm_known_providers()
    explicit_custom_provider = mc.get("custom_llm_provider")
    is_explicit_openai_compat = provider in (
        "custom",
        "openai_compatible",
    )
    is_known_litellm = (
        provider in ("openai", "anthropic", "deepseek")
        or provider in known_litellm_providers
    )
    is_custom_alias = not is_explicit_openai_compat and not is_known_litellm

    effective_base = clean_api_base or mc_base
    if not effective_base and not api_key:
        if provider == "anthropic":
            effective_base = normalize_api_base(cfg.anthropic_api_base)
        elif provider == "deepseek":
            effective_base = normalize_api_base(cfg.deepseek_api_base)
        if not effective_base and (
            provider == "openai"
            or is_explicit_openai_compat
            or is_custom_alias
            or (
                provider == "deepseek"
                and platform_openai_base
                and "deepseek" in platform_openai_base.lower()
            )
        ):
            effective_base = platform_openai_base

    kwargs: dict[str, Any] = {}
    if api_key:
        kwargs["api_key"] = api_key
    elif (provider == "openai" or is_explicit_openai_compat) and cfg.openai_api_key:
        kwargs["api_key"] = cfg.openai_api_key
    elif provider == "anthropic" and cfg.anthropic_api_key:
        kwargs["api_key"] = cfg.anthropic_api_key
    elif provider == "deepseek" and cfg.deepseek_api_key:
        kwargs["api_key"] = cfg.deepseek_api_key
    elif (
        provider == "deepseek"
        and cfg.openai_api_key
        and effective_base
        and "deepseek" in str(effective_base).lower()
    ):
        kwargs["api_key"] = cfg.openai_api_key
    elif is_custom_alias:
        if "deepseek" in provider and cfg.deepseek_api_key:
            kwargs["api_key"] = cfg.deepseek_api_key
        elif cfg.openai_api_key:
            kwargs["api_key"] = cfg.openai_api_key

    if (
        is_custom_alias
        and not explicit_custom_provider
        and "/" not in model_name
        and not effective_base
        and "api_key" not in kwargs
        and not cfg.allow_mock_model_fallback
    ):
        from saas_agent.domain.exceptions import DomainError

        raise DomainError(
            f"Unsupported or unconfigured model provider '{model_provider}'. "
            "Use a supported provider or configure api_base and api_key."
        )

    litellm_model_name = model_name
    if not explicit_custom_provider:
        if is_known_litellm:
            if "/" not in litellm_model_name:
                litellm_model_name = f"{provider}/{model_name}"
            elif not litellm_model_name.startswith(f"{provider}/"):
                kwargs["custom_llm_provider"] = (
                    "openai"
                    if effective_base and provider not in ("anthropic", "deepseek", "openrouter")
                    else provider
                )
        elif is_explicit_openai_compat:
            if "/" not in litellm_model_name:
                litellm_model_name = f"openai/{model_name}"
            else:
                kwargs["custom_llm_provider"] = "openai"
        elif "deepseek" in provider and not effective_base and cfg.deepseek_api_key:
            if "/" not in litellm_model_name:
                litellm_model_name = f"deepseek/{model_name}"
        else:
            if "/" not in litellm_model_name:
                litellm_model_name = f"openai/{model_name}"
            else:
                kwargs["custom_llm_provider"] = "openai"

    if (
        (provider == "openai" or is_explicit_openai_compat or is_custom_alias)
        and "api_key" not in kwargs
        and not cfg.allow_mock_model_fallback
    ):
        from saas_agent.domain.exceptions import DomainError

        raise DomainError(
            "OpenAI API key is required when SAAS_AGENT_ALLOW_MOCK_MODEL_FALLBACK=false"
        )

    if effective_base:
        kwargs["api_base"] = effective_base
    for opt_k in ("custom_llm_provider", "extra_headers", "temperature"):
        if mc.get(opt_k) is not None:
            kwargs[opt_k] = mc[opt_k]
    kwargs["drop_params"] = bool(mc.get("drop_params", True))

    return LiteLlm(model=litellm_model_name, **kwargs)


def _lookup_provider_creds(
    provider_credentials: Optional[
        dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]]
    ],
    provider: str,
    model_name: Optional[str] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Lookup `(api_key, api_base)` from resolved per-tree BYOK credentials."""
    if not provider_credentials:
        return None, None
    norm_prov = normalize_provider_name(provider)
    for cand_key in (
        (provider, model_name),
        (norm_prov, model_name),
        (provider, None),
        (norm_prov, None),
    ):
        if cand_key in provider_credentials:
            return provider_credentials[cand_key]
    for (cp, cm), creds in provider_credentials.items():
        if normalize_provider_name(cp) == norm_prov and (
            cm is None or cm == model_name
        ):
            return creds
    return None, None


class RegexRedactingLiveEgress(LiveEgress):
    """Pre-synthesis `LiveEgress` wrapper that redacts sensitive patterns before TTS."""

    def __init__(
        self,
        inner_tts: LiveEgress,
        patterns: Sequence[str],
        *,
        replacement: str = "[REDACTED]",
    ) -> None:
        self._tts = inner_tts
        self._patterns = [re.compile(p) for p in patterns]
        self._replacement = replacement

    def _redact(self, text: str) -> str:
        out = text
        for pat in self._patterns:
            out = pat.sub(self._replacement, out)
        return out

    async def __call__(
        self, text: AsyncIterator[str], *, cancel: asyncio.Event
    ) -> AsyncGenerator[EgressEvent, None]:
        async def sanitized_text() -> AsyncGenerator[str, None]:
            buf = ""
            async for delta in text:
                if cancel.is_set():
                    break
                buf += delta
                # Hold deltas until sentence punctuation or newline so patterns split
                # across token deltas (e.g. "sk-" + "secret123") are redacted whole.
                match = None
                for m in re.finditer(r"[.!?\u3002\uff01\uff1f\n]+", buf):
                    match = m
                if match is not None:
                    end_idx = match.end()
                    head, buf = buf[:end_idx], buf[end_idx:]
                    yield self._redact(head)
                elif len(buf) >= 128:
                    cut = buf.rfind(" ")
                    if cut > 0:
                        head, buf = buf[: cut + 1], buf[cut + 1 :]
                        yield self._redact(head)
            if buf and not cancel.is_set():
                yield self._redact(buf)

        async for event in self._tts(sanitized_text(), cancel=cancel):
            yield event


class DeterministicMockLiveIngress(LiveIngress):
    """Deterministic `LiveIngress` for local/CI testing of `CascadeLive`."""

    async def __call__(
        self, audio: AsyncIterator[types.Blob]
    ) -> AsyncGenerator[IngressEvent, None]:
        chunks: list[bytes] = []
        async for blob in audio:
            data = getattr(blob, "data", None)
            if data:
                chunks.append(bytes(data))
        if not chunks:
            return
        raw = b"".join(chunks)
        if raw.startswith(b"MOCK_SPEECH:"):
            transcript = (
                raw[len(b"MOCK_SPEECH:") :]
                .decode("utf-8", errors="replace")
                .strip()
            )
        else:
            transcript = "Mock transcribed speech"
        if not transcript:
            return
        yield UserSpeechStarted()
        words = transcript.split()
        partial_text = words[0] if len(words) > 1 else transcript
        yield PartialTranscript(text=partial_text)
        yield UserTurnFinished(text=transcript)


class DeterministicMockLiveEgress(LiveEgress):
    """Deterministic `LiveEgress` for local/CI testing of `CascadeLive`."""

    def __init__(self, *, sample_rate: int = 24000) -> None:
        self._sample_rate = sample_rate

    async def __call__(
        self, text: AsyncIterator[str], *, cancel: asyncio.Event
    ) -> AsyncGenerator[EgressEvent, None]:
        buf = ""
        async for delta in text:
            if cancel.is_set():
                return
            buf += delta
        spoken = buf.strip()
        if not spoken or cancel.is_set():
            return
        # 5 ms of deterministic 16-bit mono PCM so CascadeLive playback wait is brief.
        pcm_frame = b"\x00\x01" * max(24, (self._sample_rate // 200))
        yield AudioChunk(
            blob=types.Blob(
                mime_type=f"audio/pcm;rate={self._sample_rate}",
                data=pcm_frame,
            )
        )
        yield AgentSpokenOutput(text=spoken)


_BUILTIN_LIVE_STT_PROVIDERS = frozenset(
    {"gemini", "elevenlabs", "openai_compatible", "mock"}
)
_BUILTIN_LIVE_TTS_PROVIDERS = frozenset(
    {"gemini", "elevenlabs", "openai_compatible", "mock"}
)
_LIVE_STT_PROVIDER_REGISTRY: dict[str, Callable[..., LiveIngress]] = {}
_LIVE_TTS_PROVIDER_REGISTRY: dict[str, Callable[..., LiveEgress]] = {}


def register_live_stt_provider(
    name: str, factory: Callable[..., LiveIngress]
) -> None:
    """Register a custom `LiveIngress` (STT) factory for `CascadeLive`."""
    norm = normalize_provider_name(name)
    if not norm:
        raise ValueError("Live STT provider name must not be empty")
    _LIVE_STT_PROVIDER_REGISTRY[norm] = factory


def unregister_live_stt_provider(name: str) -> None:
    """Remove a custom `LiveIngress` (STT) factory from the registry."""
    _LIVE_STT_PROVIDER_REGISTRY.pop(normalize_provider_name(name), None)


def register_live_tts_provider(
    name: str, factory: Callable[..., LiveEgress]
) -> None:
    """Register a custom `LiveEgress` (TTS) factory for `CascadeLive`."""
    norm = normalize_provider_name(name)
    if not norm:
        raise ValueError("Live TTS provider name must not be empty")
    _LIVE_TTS_PROVIDER_REGISTRY[norm] = factory


def unregister_live_tts_provider(name: str) -> None:
    """Remove a custom `LiveEgress` (TTS) factory from the registry."""
    _LIVE_TTS_PROVIDER_REGISTRY.pop(normalize_provider_name(name), None)


def is_supported_live_stt_provider(name: str) -> bool:
    norm = normalize_provider_name(name)
    return norm in _BUILTIN_LIVE_STT_PROVIDERS or norm in _LIVE_STT_PROVIDER_REGISTRY


def is_supported_live_tts_provider(name: str) -> bool:
    norm = normalize_provider_name(name)
    return norm in _BUILTIN_LIVE_TTS_PROVIDERS or norm in _LIVE_TTS_PROVIDER_REGISTRY


def _parse_pcm_sample_rate(mime_type: Optional[str], default: int = 16000) -> int:
    for param in (mime_type or "").lower().split(";")[1:]:
        key, _, val = param.partition("=")
        if key.strip() == "rate" and val.strip().isdigit():
            return int(val.strip())
    return default


def _pcm_to_wav_bytes(
    pcm_bytes: bytes,
    *,
    sample_rate: int = 16000,
    channels: int = 1,
    sampwidth: int = 2,
) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


_TTS_SENTENCE_SPLIT_RE = re.compile(
    r'[.!?\u2026]["\'\u201d\u2019)\]]*\s+'
    r'|[\u3002\uff01\uff1f]["\'\u201d\u2019)\]\u300d\u300f\uff09]*\s*'
    r"|\n+"
)
_TTS_CJK_CLAUSE_RE = re.compile(r"[\uff0c\u3001\uff1b\uff1a]")


def _pop_tts_sentence(buffer: str, *, max_chars: int) -> tuple[Optional[str], str]:
    match = _TTS_SENTENCE_SPLIT_RE.search(buffer)
    if match:
        return buffer[: match.end()], buffer[match.end() :]
    if len(buffer) < max_chars:
        return None, buffer
    head = buffer[:max_chars]
    cut = head.rfind(" ")
    if cut > 0:
        return buffer[: cut + 1], buffer[cut + 1 :]
    clauses = list(_TTS_CJK_CLAUSE_RE.finditer(head))
    if clauses:
        cut = clauses[-1].end()
        return buffer[:cut], buffer[cut:]
    return head, buffer[max_chars:]


def _pcm16_rms_normalized(pcm_bytes: bytes) -> float:
    """Compute normalized [0.0, 1.0] RMS amplitude of 16-bit signed little-endian PCM."""
    usable = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if usable <= 0:
        return 0.0
    samples = memoryview(pcm_bytes[:usable]).cast("h")
    n = len(samples)
    if n == 0:
        return 0.0
    step = max(1, n // 512)
    sum_sq = 0
    count = 0
    for i in range(0, n, step):
        val = samples[i]
        sum_sq += val * val
        count += 1
    if count == 0:
        return 0.0
    return math.sqrt(sum_sq / count) / 32768.0


def _pcm_chunk_duration_ms(pcm_bytes: bytes, *, sample_rate: int = 16000) -> float:
    if sample_rate <= 0 or not pcm_bytes:
        return 0.0
    return (len(pcm_bytes) / 2.0 / float(sample_rate)) * 1000.0


class _MeteredAuxiliaryLlm(BaseLlm):
    """Proxy recording `usage_metadata` from auxiliary LLM calls (e.g. ModelConsultTool) into run totals."""

    _inner: BaseLlm = PrivateAttr()

    def __init__(self, *, inner: BaseLlm) -> None:
        super().__init__(model=inner.model)
        self._inner = inner

    @property
    def capabilities(self) -> LlmCapabilities:
        return self._inner.capabilities

    def _supports_dynamic_instruction_routing(self) -> bool:
        return bool(
            getattr(self._inner, "_supports_dynamic_instruction_routing", lambda: False)()
        )

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        from saas_agent.agent_runtime.plugins import (
            get_current_cascade_usage_totals,
            get_current_compaction_observer,
        )

        last_usage: Any = None
        try:
            async for resp in self._inner.generate_content_async(
                llm_request, stream=stream
            ):
                usage = getattr(resp, "usage_metadata", None)
                if usage is not None:
                    last_usage = usage
                yield resp
        finally:
            if last_usage is not None:
                observer = get_current_compaction_observer()
                totals = (
                    observer.usage_totals
                    if observer is not None and observer.usage_totals is not None
                    else get_current_cascade_usage_totals()
                )
                if totals is not None:
                    totals.accumulate_usage(last_usage)

    def connect(self, llm_request: LlmRequest):  # type: ignore[override]
        return self._inner.connect(llm_request)


class _MeteredCascadeReasoningLlm(BaseLlm):
    """Lightweight proxy capturing `usage_metadata` from `CascadeLive` reasoning turns."""

    _inner: BaseLlm = PrivateAttr()

    def __init__(self, *, inner: BaseLlm) -> None:
        super().__init__(model=inner.model)
        self._inner = inner

    @property
    def capabilities(self) -> LlmCapabilities:
        return self._inner.capabilities

    def _supports_dynamic_instruction_routing(self) -> bool:
        return bool(
            getattr(self._inner, "_supports_dynamic_instruction_routing", lambda: False)()
        )

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        from saas_agent.agent_runtime.plugins import get_current_cascade_usage_totals

        last_usage: Any = None
        forwarded_to_event_with_usage = False
        try:
            async for resp in self._inner.generate_content_async(
                llm_request, stream=stream
            ):
                usage = getattr(resp, "usage_metadata", None)
                if usage is not None:
                    last_usage = usage
                    is_emitted_error = bool(getattr(resp, "error_code", None))
                    has_non_partial_fc = (
                        not getattr(resp, "partial", False)
                        and any(
                            getattr(p, "function_call", None)
                            for p in (getattr(getattr(resp, "content", None), "parts", None) or ())
                        )
                    )
                    if is_emitted_error or has_non_partial_fc:
                        forwarded_to_event_with_usage = True
                yield resp
        finally:
            if last_usage is not None and not forwarded_to_event_with_usage:
                totals = get_current_cascade_usage_totals()
                if totals is not None:
                    totals.accumulate_usage(last_usage)

    def connect(self, llm_request: LlmRequest):  # type: ignore[override]
        return self._inner.connect(llm_request)


class OpenAICompatibleSTT(LiveIngress):
    """Universal `LiveIngress` backed by `/v1/audio/transcriptions` (OpenAI / Whisper / compatible)."""

    def __init__(
        self,
        *,
        api_key: str,
        api_base: str = "https://api.openai.com/v1",
        model: str = "whisper-1",
        language: Optional[str] = None,
        prompt: Optional[str] = None,
        silence_duration_ms: int = 800,
        vad_energy_threshold: float = 0.015,
        disable_automatic_activity_detection: bool = False,
        max_segment_seconds: float = 30.0,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self._api_key = api_key
        self._api_base = normalize_api_base(api_base) or "https://api.openai.com/v1"
        self._model = model
        self._language = language
        self._prompt = prompt
        self._silence_duration_ms = max(100, int(silence_duration_ms))
        self._vad_energy_threshold = max(0.0, float(vad_energy_threshold))
        self._disable_automatic_activity_detection = bool(
            disable_automatic_activity_detection
        )
        self._max_segment_seconds = max(0.5, float(max_segment_seconds))
        self._http_client = http_client

    async def _transcribe_chunks(
        self, chunks: list[bytes], first_mime: Optional[str]
    ) -> str:
        if not chunks:
            return ""
        raw = b"".join(chunks)
        base_mime = (first_mime or "audio/pcm").lower().split(";")[0].strip()
        if base_mime in ("audio/wav", "audio/x-wav"):
            upload_bytes, filename, content_type = raw, "speech.wav", "audio/wav"
        elif base_mime in ("audio/mpeg", "audio/mp3"):
            upload_bytes, filename, content_type = raw, "speech.mp3", "audio/mpeg"
        elif base_mime in ("audio/ogg", "audio/webm"):
            ext = "ogg" if "ogg" in base_mime else "webm"
            upload_bytes, filename, content_type = raw, f"speech.{ext}", base_mime
        else:
            sample_rate = _parse_pcm_sample_rate(first_mime, 16000)
            upload_bytes = _pcm_to_wav_bytes(raw, sample_rate=sample_rate)
            filename, content_type = "speech.wav", "audio/wav"

        form_data: dict[str, Any] = {"model": self._model}
        if self._language:
            form_data["language"] = self._language
        if self._prompt:
            form_data["prompt"] = self._prompt

        url = f"{self._api_base}/audio/transcriptions"
        headers = {"Authorization": f"Bearer {self._api_key}"}

        if self._http_client is not None:
            resp = await self._http_client.post(
                url,
                headers=headers,
                data=form_data,
                files={"file": (filename, upload_bytes, content_type)},
            )
            resp.raise_for_status()
        else:
            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.post(
                    url,
                    headers=headers,
                    data=form_data,
                    files={"file": (filename, upload_bytes, content_type)},
                )
                resp.raise_for_status()

        ctype = (resp.headers.get("content-type") or "").lower()
        if "json" in ctype or resp.text.lstrip().startswith("{"):
            return str((resp.json() or {}).get("text") or "").strip()
        return resp.text.strip()

    async def __call__(
        self, audio: AsyncIterator[types.Blob]
    ) -> AsyncGenerator[IngressEvent, None]:
        utterance_chunks: list[bytes] = []
        fallback_chunks: list[bytes] = []
        first_mime: Optional[str] = None
        speech_active = False
        emitted_any_turn = False
        utterance_ms = 0.0
        silence_ms = 0.0
        max_ms = self._max_segment_seconds * 1000.0
        manual_ms = 0.0

        async for blob in audio:
            data = getattr(blob, "data", None)
            if not data:
                continue
            chunk = bytes(data)
            if first_mime is None:
                first_mime = getattr(blob, "mime_type", None)
            base_mime = (first_mime or "audio/pcm").lower().split(";")[0].strip()
            sample_rate = _parse_pcm_sample_rate(
                getattr(blob, "mime_type", None) or first_mime, 16000
            )
            is_pcm = base_mime in ("", "audio/pcm", "audio/l16")

            if self._disable_automatic_activity_detection or not is_pcm:
                utterance_chunks.append(chunk)
                if is_pcm:
                    manual_ms += _pcm_chunk_duration_ms(chunk, sample_rate=sample_rate)
                    if manual_ms >= max_ms:
                        if not speech_active:
                            yield UserSpeechStarted()
                            speech_active = True
                        transcript = await self._transcribe_chunks(utterance_chunks, first_mime)
                        utterance_chunks.clear()
                        manual_ms = 0.0
                        speech_active = False
                        if transcript:
                            emitted_any_turn = True
                            yield UserTurnFinished(text=transcript)
                continue

            rms = _pcm16_rms_normalized(chunk)
            dur_ms = _pcm_chunk_duration_ms(chunk, sample_rate=sample_rate)
            if rms >= self._vad_energy_threshold:
                if not speech_active:
                    speech_active = True
                    fallback_chunks.clear()
                    yield UserSpeechStarted()
                utterance_chunks.append(chunk)
                utterance_ms += dur_ms
                silence_ms = 0.0
            elif speech_active:
                utterance_chunks.append(chunk)
                utterance_ms += dur_ms
                silence_ms += dur_ms
            else:
                if not emitted_any_turn:
                    fallback_chunks.append(chunk)
                    if len(fallback_chunks) > 256:
                        fallback_chunks.pop(0)
                continue

            if speech_active and (
                silence_ms >= self._silence_duration_ms or utterance_ms >= max_ms
            ):
                transcript = await self._transcribe_chunks(utterance_chunks, first_mime)
                utterance_chunks.clear()
                speech_active = False
                utterance_ms = 0.0
                silence_ms = 0.0
                if transcript:
                    emitted_any_turn = True
                    yield UserTurnFinished(text=transcript)

        remaining = (
            utterance_chunks
            if utterance_chunks
            else (fallback_chunks if (fallback_chunks and not emitted_any_turn) else [])
        )
        if not remaining:
            return
        transcript = await self._transcribe_chunks(remaining, first_mime)
        if not transcript:
            return
        if not speech_active:
            yield UserSpeechStarted()
        yield UserTurnFinished(text=transcript)


class OpenAICompatibleTTS(LiveEgress):
    """Universal `LiveEgress` backed by `/v1/audio/speech` (OpenAI / CosyVoice / Fish / compatible)."""

    def __init__(
        self,
        *,
        api_key: str,
        api_base: str = "https://api.openai.com/v1",
        model: str = "gpt-4o-mini-tts",
        voice: str = "alloy",
        response_format: str = "pcm",
        sample_rate: int = 24000,
        speed: Optional[float] = None,
        max_segment_chars: int = 240,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self._api_key = api_key
        self._api_base = normalize_api_base(api_base) or "https://api.openai.com/v1"
        self._model = model
        self._voice = voice
        self._response_format = response_format
        self._sample_rate = sample_rate
        self._speed = speed
        self._max_segment_chars = max_segment_chars
        self._http_client = http_client

    async def _synthesize_sentence(
        self,
        sentence: str,
        *,
        cancel: asyncio.Event,
    ) -> AsyncGenerator[EgressEvent, None]:
        if not sentence.strip() or cancel.is_set():
            return
        url = f"{self._api_base}/audio/speech"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": self._model,
            "input": sentence,
            "voice": self._voice,
            "response_format": self._response_format,
        }
        if self._speed is not None:
            payload["speed"] = float(self._speed)

        out_mime = (
            f"audio/pcm;rate={self._sample_rate}"
            if self._response_format == "pcm"
            else f"audio/{self._response_format}"
        )

        async def _stream_with_client(client: httpx.AsyncClient) -> AsyncGenerator[bytes, None]:
            async with client.stream("POST", url, headers=headers, json=payload) as resp:
                resp.raise_for_status()
                async for chunk in resp.aiter_bytes(chunk_size=4096):
                    if cancel.is_set():
                        break
                    if chunk:
                        yield chunk

        if self._http_client is not None:
            async for chunk in _stream_with_client(self._http_client):
                yield AudioChunk(blob=types.Blob(mime_type=out_mime, data=chunk))
        else:
            async with httpx.AsyncClient(timeout=60.0) as client:
                async for chunk in _stream_with_client(client):
                    yield AudioChunk(blob=types.Blob(mime_type=out_mime, data=chunk))

        if not cancel.is_set():
            yield AgentSpokenOutput(text=sentence)

    async def __call__(
        self, text: AsyncIterator[str], *, cancel: asyncio.Event
    ) -> AsyncGenerator[EgressEvent, None]:
        buf = ""
        async for delta in text:
            if cancel.is_set():
                return
            buf += delta
            while True:
                seg, buf = _pop_tts_sentence(buf, max_chars=self._max_segment_chars)
                if seg is None:
                    break
                async for evt in self._synthesize_sentence(seg, cancel=cancel):
                    yield evt
                if cancel.is_set():
                    return
        if buf and not cancel.is_set():
            async for evt in self._synthesize_sentence(buf, cancel=cancel):
                yield evt


def _resolve_live_ingress(
    *,
    stt_spec: Any,
    primary_provider: str,
    primary_api_key: Optional[str],
    primary_api_base: Optional[str],
    provider_credentials: Optional[
        dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]]
    ],
    cfg: Settings,
) -> LiveIngress:
    """Resolve an ADK `LiveIngress` (STT) instance with strict per-provider BYOK isolation."""
    from saas_agent.domain.exceptions import DomainError

    provider = normalize_provider_name(getattr(stt_spec, "provider", "gemini") or "gemini")
    model_name = getattr(stt_spec, "model", None)

    custom_factory = _LIVE_STT_PROVIDER_REGISTRY.get(provider)
    if custom_factory is not None:
        return custom_factory(
            stt_spec=stt_spec,
            primary_provider=primary_provider,
            primary_api_key=primary_api_key,
            primary_api_base=primary_api_base,
            provider_credentials=provider_credentials,
            settings=cfg,
        )

    if provider == "mock":
        if cfg.is_production:
            raise DomainError("live.stt.provider='mock' is prohibited in production")
        return DeterministicMockLiveIngress()

    if provider == "gemini":
        cred_key, cred_base = _lookup_provider_creds(
            provider_credentials, "gemini", model_name
        )
        effective_key = getattr(stt_spec, "api_key", None) or cred_key
        effective_base = normalize_api_base(
            getattr(stt_spec, "api_base", None) or cred_base
        )
        if effective_key is None and normalize_provider_name(primary_provider) == "gemini":
            effective_key = primary_api_key
            if effective_base is None:
                effective_base = normalize_api_base(primary_api_base)
        if not effective_key:
            effective_key = cfg.google_api_key
            if effective_base is None:
                effective_base = normalize_api_base(cfg.google_api_base)
        if not effective_key:
            if not cfg.allow_mock_model_fallback:
                raise DomainError(
                    "Gemini API key is required for cascade STT when "
                    "SAAS_AGENT_ALLOW_MOCK_MODEL_FALLBACK=false"
                )
            return DeterministicMockLiveIngress()

        from google.adk.models.google_llm import Gemini

        client_kwargs: dict[str, Any] = {"api_key": effective_key}
        if effective_base:
            client_kwargs["http_options"] = {"base_url": effective_base}
        gemini_kwargs: dict[str, Any] = {
            "model": model_name or "gemini-3.5-transcribe-live",
            "client_kwargs": client_kwargs,
        }
        if effective_base:
            gemini_kwargs["base_url"] = effective_base
        gemini_llm = Gemini(**gemini_kwargs)

        stt_kwargs: dict[str, Any] = {"model": gemini_llm}
        lang_codes = getattr(stt_spec, "language_codes", None)
        custom_vocab = getattr(stt_spec, "custom_vocabulary", None)
        if lang_codes is not None or custom_vocab is not None:
            atc_kwargs: dict[str, Any] = {}
            if lang_codes is not None:
                atc_kwargs["language_codes"] = list(lang_codes)
            if custom_vocab is not None:
                atc_kwargs["custom_vocabulary"] = list(custom_vocab)
            stt_kwargs["audio_transcription_config"] = types.AudioTranscriptionConfig(
                **atc_kwargs
            )
        disable_vad = bool(getattr(stt_spec, "disable_automatic_activity_detection", False))
        silence_ms = getattr(stt_spec, "silence_duration_ms", None)
        if disable_vad or silence_ms is not None:
            vad_kwargs: dict[str, Any] = {}
            if disable_vad:
                vad_kwargs["disabled"] = True
            if silence_ms is not None:
                vad_kwargs["silence_duration_ms"] = int(silence_ms)
            stt_kwargs["activity_detection"] = types.AutomaticActivityDetection(
                **vad_kwargs
            )
        max_replay_ms = getattr(stt_spec, "max_replay_ms", None)
        if max_replay_ms is not None:
            stt_kwargs["max_replay_ms"] = int(max_replay_ms)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            return GeminiSTT(**stt_kwargs)

    if provider == "elevenlabs":
        cred_key, _ = _lookup_provider_creds(
            provider_credentials, "elevenlabs", model_name
        )
        effective_key = (
            getattr(stt_spec, "api_key", None)
            or cred_key
            or cfg.elevenlabs_api_key
        )
        if not effective_key:
            raise DomainError(
                "ElevenLabs API key is required for live.stt.provider='elevenlabs'"
            )
        try:
            import elevenlabs as _elevenlabs_pkg  # noqa: F401
        except ImportError as exc:
            raise DomainError(
                "ElevenLabs live speech requires the 'elevenlabs' package "
                "(pip install google-adk[elevenlabs])"
            ) from exc
        from google.adk.integrations.eleven_labs import ElevenLabsSTT

        el_kwargs: dict[str, Any] = {"api_key": effective_key}
        if model_name:
            el_kwargs["model_id"] = str(model_name)
        lang_codes = getattr(stt_spec, "language_codes", None)
        if lang_codes:
            el_kwargs["language_code"] = str(lang_codes[0])
        if getattr(stt_spec, "vad_silence_threshold_secs", None) is not None:
            el_kwargs["vad_silence_threshold_secs"] = float(
                stt_spec.vad_silence_threshold_secs
            )
        if getattr(stt_spec, "vad_threshold", None) is not None:
            el_kwargs["vad_threshold"] = float(stt_spec.vad_threshold)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            return ElevenLabsSTT(**el_kwargs)

    if provider == "openai_compatible":
        cred_key, cred_base = _lookup_provider_creds(
            provider_credentials, "openai_compatible", model_name
        )
        if cred_key is None and cred_base is None:
            cred_key, cred_base = _lookup_provider_creds(
                provider_credentials, "openai", model_name
            )
        effective_key = getattr(stt_spec, "api_key", None) or cred_key
        effective_base = normalize_api_base(
            getattr(stt_spec, "api_base", None) or cred_base
        )
        norm_primary = normalize_provider_name(primary_provider)
        if effective_key is None and norm_primary in (
            "openai",
            "openai_native",
            "openai_responses",
            "openai_compatible",
            "openai_realtime",
        ):
            effective_key = primary_api_key
            if effective_base is None:
                effective_base = normalize_api_base(primary_api_base)
        if not effective_key:
            effective_key = cfg.openai_api_key
        if not effective_base and not getattr(stt_spec, "api_key", None):
            effective_base = normalize_api_base(cfg.openai_api_base)
        if not effective_key:
            raise DomainError(
                "API key is required for live.stt.provider='openai_compatible'"
            )
        lang_codes = getattr(stt_spec, "language_codes", None)
        lang = str(lang_codes[0]).split("-")[0] if lang_codes else None
        stt_kwargs: dict[str, Any] = {
            "api_key": str(effective_key),
            "api_base": effective_base or "https://api.openai.com/v1",
            "model": str(model_name or "whisper-1"),
            "language": lang,
            "prompt": getattr(stt_spec, "prompt", None),
            "disable_automatic_activity_detection": bool(
                getattr(stt_spec, "disable_automatic_activity_detection", False)
            ),
        }
        if getattr(stt_spec, "silence_duration_ms", None) is not None:
            stt_kwargs["silence_duration_ms"] = int(stt_spec.silence_duration_ms)
        if getattr(stt_spec, "vad_energy_threshold", None) is not None:
            stt_kwargs["vad_energy_threshold"] = float(stt_spec.vad_energy_threshold)
        if getattr(stt_spec, "max_segment_seconds", None) is not None:
            stt_kwargs["max_segment_seconds"] = float(stt_spec.max_segment_seconds)
        return OpenAICompatibleSTT(**stt_kwargs)

    raise DomainError(f"Unsupported live STT provider: {provider!r}")


def _resolve_live_egress(
    *,
    tts_spec: Any,
    primary_provider: str,
    primary_api_key: Optional[str],
    primary_api_base: Optional[str],
    provider_credentials: Optional[
        dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]]
    ],
    cfg: Settings,
) -> LiveEgress:
    """Resolve an ADK `LiveEgress` (TTS) instance with optional pre-synthesis regex redaction."""
    from saas_agent.domain.exceptions import DomainError

    provider = normalize_provider_name(getattr(tts_spec, "provider", "gemini") or "gemini")
    model_name = getattr(tts_spec, "model", None)
    egress: LiveEgress

    custom_factory = _LIVE_TTS_PROVIDER_REGISTRY.get(provider)
    if custom_factory is not None:
        egress = custom_factory(
            tts_spec=tts_spec,
            primary_provider=primary_provider,
            primary_api_key=primary_api_key,
            primary_api_base=primary_api_base,
            provider_credentials=provider_credentials,
            settings=cfg,
        )
    elif provider == "mock":
        if cfg.is_production:
            raise DomainError("live.tts.provider='mock' is prohibited in production")
        egress = DeterministicMockLiveEgress(
            sample_rate=int(getattr(tts_spec, "sample_rate", None) or 24000)
        )
    elif provider == "gemini":
        cred_key, cred_base = _lookup_provider_creds(
            provider_credentials, "gemini", model_name
        )
        effective_key = getattr(tts_spec, "api_key", None) or cred_key
        effective_base = normalize_api_base(
            getattr(tts_spec, "api_base", None) or cred_base
        )
        if effective_key is None and normalize_provider_name(primary_provider) == "gemini":
            effective_key = primary_api_key
            if effective_base is None:
                effective_base = normalize_api_base(primary_api_base)
        if not effective_key:
            effective_key = cfg.google_api_key
            if effective_base is None:
                effective_base = normalize_api_base(cfg.google_api_base)
        if not effective_key:
            if not cfg.allow_mock_model_fallback:
                raise DomainError(
                    "Gemini API key is required for cascade TTS when "
                    "SAAS_AGENT_ALLOW_MOCK_MODEL_FALLBACK=false"
                )
            egress = DeterministicMockLiveEgress(
                sample_rate=int(getattr(tts_spec, "sample_rate", None) or 24000)
            )
        else:
            from google.adk.models.google_llm import Gemini

            client_kwargs: dict[str, Any] = {"api_key": effective_key}
            if effective_base:
                client_kwargs["http_options"] = {"base_url": effective_base}
            gemini_kwargs: dict[str, Any] = {
                "model": model_name or "gemini-3.8-flash-lite-tts",
                "client_kwargs": client_kwargs,
            }
            if effective_base:
                gemini_kwargs["base_url"] = effective_base
            gemini_llm = Gemini(**gemini_kwargs)

            tts_kwargs: dict[str, Any] = {"model": gemini_llm}
            raw_speech_cfg = getattr(tts_spec, "speech_config", None)
            voice = getattr(tts_spec, "voice", None)
            if isinstance(raw_speech_cfg, dict):
                tts_kwargs["speech_config"] = types.SpeechConfig.model_validate(
                    raw_speech_cfg
                )
            elif voice:
                tts_kwargs["speech_config"] = str(voice)
            if getattr(tts_spec, "min_segment_chars", None) is not None:
                tts_kwargs["min_segment_chars"] = int(tts_spec.min_segment_chars)
            if getattr(tts_spec, "max_segment_chars", None) is not None:
                tts_kwargs["max_segment_chars"] = int(tts_spec.max_segment_chars)
            if getattr(tts_spec, "prefetch_segments", None) is not None:
                tts_kwargs["prefetch_segments"] = int(tts_spec.prefetch_segments)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                egress = GeminiTTS(**tts_kwargs)
    elif provider == "elevenlabs":
        cred_key, _ = _lookup_provider_creds(
            provider_credentials, "elevenlabs", model_name
        )
        effective_key = (
            getattr(tts_spec, "api_key", None)
            or cred_key
            or cfg.elevenlabs_api_key
        )
        if not effective_key:
            raise DomainError(
                "ElevenLabs API key is required for live.tts.provider='elevenlabs'"
            )
        try:
            import elevenlabs as _elevenlabs_pkg  # noqa: F401
        except ImportError as exc:
            raise DomainError(
                "ElevenLabs live speech requires the 'elevenlabs' package "
                "(pip install google-adk[elevenlabs])"
            ) from exc
        from google.adk.integrations.eleven_labs import ElevenLabsTTS

        el_kwargs: dict[str, Any] = {"api_key": effective_key}
        if model_name:
            el_kwargs["model_id"] = str(model_name)
        if getattr(tts_spec, "voice", None):
            el_kwargs["voice_id"] = str(tts_spec.voice)
        if getattr(tts_spec, "sample_rate", None) is not None:
            el_kwargs["sample_rate"] = int(tts_spec.sample_rate)
        if getattr(tts_spec, "max_segment_chars", None) is not None:
            el_kwargs["max_sentence_chars"] = int(tts_spec.max_segment_chars)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            egress = ElevenLabsTTS(**el_kwargs)
    elif provider == "openai_compatible":
        cred_key, cred_base = _lookup_provider_creds(
            provider_credentials, "openai_compatible", model_name
        )
        if cred_key is None and cred_base is None:
            cred_key, cred_base = _lookup_provider_creds(
                provider_credentials, "openai", model_name
            )
        effective_key = getattr(tts_spec, "api_key", None) or cred_key
        effective_base = normalize_api_base(
            getattr(tts_spec, "api_base", None) or cred_base
        )
        norm_primary = normalize_provider_name(primary_provider)
        if effective_key is None and norm_primary in (
            "openai",
            "openai_native",
            "openai_responses",
            "openai_compatible",
            "openai_realtime",
        ):
            effective_key = primary_api_key
            if effective_base is None:
                effective_base = normalize_api_base(primary_api_base)
        if not effective_key:
            effective_key = cfg.openai_api_key
        if not effective_base and not getattr(tts_spec, "api_key", None):
            effective_base = normalize_api_base(cfg.openai_api_base)
        if not effective_key:
            raise DomainError(
                "API key is required for live.tts.provider='openai_compatible'"
            )
        egress = OpenAICompatibleTTS(
            api_key=str(effective_key),
            api_base=effective_base or "https://api.openai.com/v1",
            model=str(model_name or "gpt-4o-mini-tts"),
            voice=str(getattr(tts_spec, "voice", None) or "alloy"),
            response_format=str(
                getattr(tts_spec, "response_format", None) or "pcm"
            ),
            sample_rate=int(getattr(tts_spec, "sample_rate", None) or 24000),
            speed=getattr(tts_spec, "speed", None),
            max_segment_chars=int(
                getattr(tts_spec, "max_segment_chars", None) or 240
            ),
        )
    else:
        raise DomainError(f"Unsupported live TTS provider: {provider!r}")

    patterns = list(getattr(tts_spec, "redact_patterns", None) or ())
    if patterns:
        replacement = str(getattr(tts_spec, "redact_replacement", "[REDACTED]") or "[REDACTED]")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            egress = RegexRedactingLiveEgress(
                egress, patterns, replacement=replacement
            )
    return egress


def _resolve_platform_llm_family(provider: str) -> Optional[str]:
    p = normalize_provider_name(provider)
    if p in ("mock", "gemma3_ollama", "adk_registry", "registry", "qwen_realtime"):
        return None
    if p in ("gemini", "gemma"):
        return "gemini"
    if p in ("anthropic", "anthropic_native", "claude"):
        return "anthropic"
    if p == "deepseek":
        return "deepseek"
    return "openai"


def _build_platform_llm_endpoints(
    *,
    model_provider: str,
    model_name: str,
    cfg: Settings,
) -> list[Any]:
    from saas_agent.agent_runtime.llm_gateway_health import LlmGatewayEndpoint

    family = _resolve_platform_llm_family(model_provider)
    if family is None:
        return []

    norm_provider = normalize_provider_name(model_provider)
    if family == "gemini":
        primary_key = (cfg.google_api_key or "").strip() or None
        primary_base = normalize_api_base(cfg.google_api_base)
        raw_fallbacks = cfg.google_api_fallbacks or []
    elif family == "anthropic":
        primary_key = (cfg.anthropic_api_key or "").strip() or None
        primary_base = normalize_api_base(cfg.anthropic_api_base)
        raw_fallbacks = cfg.anthropic_api_fallbacks or []
    elif family == "deepseek":
        ds_key = (cfg.deepseek_api_key or "").strip() or None
        ds_base = normalize_api_base(cfg.deepseek_api_base)
        if not ds_key and cfg.openai_api_key and cfg.openai_api_base and "deepseek" in cfg.openai_api_base.lower():
            ds_key = (cfg.openai_api_key or "").strip() or None
            ds_base = ds_base or normalize_api_base(cfg.openai_api_base)
        primary_key = ds_key
        primary_base = ds_base
        raw_fallbacks = cfg.deepseek_api_fallbacks or []
    else:
        primary_key = (cfg.openai_api_key or "").strip() or None
        primary_base = normalize_api_base(cfg.openai_api_base)
        raw_fallbacks = cfg.openai_api_fallbacks or []

    enabled_fallbacks: list[tuple[int, int, dict[str, Any]]] = []
    for idx, entry in enumerate(raw_fallbacks):
        if not isinstance(entry, dict) or not entry.get("enabled", True):
            continue
        fb_key = str(entry.get("api_key") or "").strip()
        fb_id = str(entry.get("id") or "").strip()
        if not fb_key or not fb_id:
            continue
        enabled_fallbacks.append((int(entry.get("priority") or 200), idx, entry))
    enabled_fallbacks.sort(key=lambda item: (item[0], item[1]))

    endpoints: list[LlmGatewayEndpoint] = []
    seen_sigs: set[tuple[str, str, str, str]] = set()

    if primary_key or not enabled_fallbacks:
        primary_sig = (norm_provider, primary_base or "", primary_key or "", model_name)
        seen_sigs.add(primary_sig)
        endpoints.append(
            LlmGatewayEndpoint(
                channel_id=f"platform_primary:{family}",
                channel_name=f"平台主 {family} 网关",
                source="platform_primary",
                provider=norm_provider,
                api_key=primary_key,
                api_base=primary_base,
                upstream_model_name=model_name,
                priority=100,
                used_byok=False,
            )
        )

    for priority, _, entry in enabled_fallbacks:
        fb_id = str(entry["id"]).strip()
        fb_key = str(entry["api_key"]).strip()
        fb_base = normalize_api_base(entry.get("api_base"))
        raw_fb_prov = str(entry.get("gateway_provider") or "").strip()
        eff_provider = normalize_provider_name(raw_fb_prov) if raw_fb_prov else norm_provider
        model_map = entry.get("model_map") if isinstance(entry.get("model_map"), dict) else {}
        mapped_model = str(model_map.get(model_name) or model_map.get("*") or model_name).strip()
        sig = (eff_provider, fb_base or "", fb_key, mapped_model)
        if sig in seen_sigs:
            continue
        seen_sigs.add(sig)
        endpoints.append(
            LlmGatewayEndpoint(
                channel_id=f"platform_fallback:{family}:{fb_id}",
                channel_name=str(entry.get("name") or fb_id),
                source="platform_fallback",
                provider=eff_provider,
                api_key=fb_key,
                api_base=fb_base,
                upstream_model_name=mapped_model,
                priority=priority,
                fallback_id=fb_id,
                used_byok=False,
            )
        )

    return endpoints


def _extract_resumption_handle(llm_request: LlmRequest) -> Optional[str]:
    live_cfg = getattr(llm_request, "live_connect_config", None)
    if live_cfg is None:
        return None
    resumption = getattr(live_cfg, "session_resumption", None)
    if resumption is None:
        return None
    handle = getattr(resumption, "handle", None)
    if isinstance(handle, str) and handle.strip():
        return handle.strip()
    return None


def _extract_previous_response_id(llm_request: LlmRequest) -> Optional[str]:
    raw_prev = getattr(llm_request, "previous_interaction_id", None)
    if isinstance(raw_prev, str) and raw_prev.strip():
        return raw_prev.strip()
    cfg = getattr(llm_request, "config", None)
    if cfg is None:
        return None
    extra = getattr(cfg, "model_extra", None)
    if isinstance(extra, Mapping):
        raw = extra.get("previous_response_id")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    labels = getattr(cfg, "labels", None)
    if isinstance(labels, Mapping):
        raw = labels.get("previous_response_id")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _extract_response_id_from_llm_response(llm_response: LlmResponse) -> Optional[str]:
    interaction_id = getattr(llm_response, "interaction_id", None)
    if isinstance(interaction_id, str) and interaction_id.strip():
        return interaction_id.strip()
    meta = getattr(llm_response, "custom_metadata", None)
    if isinstance(meta, Mapping):
        for key in ("response_id", "openai_response_id"):
            raw = meta.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
        openai_resp = meta.get("openai_response")
        if isinstance(openai_resp, Mapping):
            raw = openai_resp.get("id")
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    return None


def _snapshot_llm_request(llm_request: LlmRequest) -> dict[str, Any]:
    contents = getattr(llm_request, "contents", None)
    cfg = getattr(llm_request, "config", None)
    live_cfg = getattr(llm_request, "live_connect_config", None)
    tools_dict = getattr(llm_request, "tools_dict", None)
    return {
        "model": llm_request.model,
        "contents": (
            [
                c.model_copy(deep=True) if hasattr(c, "model_copy") else copy.deepcopy(c)
                for c in contents
            ]
            if contents is not None
            else None
        ),
        "config": cfg.model_copy(deep=True) if hasattr(cfg, "model_copy") else cfg,
        "live_connect_config": (
            live_cfg.model_copy(deep=True) if hasattr(live_cfg, "model_copy") else live_cfg
        ),
        "tools_dict": dict(tools_dict) if isinstance(tools_dict, Mapping) else tools_dict,
    }


def _restore_llm_request(llm_request: LlmRequest, snapshot: dict[str, Any]) -> None:
    llm_request.model = snapshot["model"]
    if snapshot["contents"] is not None:
        llm_request.contents = [
            c.model_copy(deep=True) if hasattr(c, "model_copy") else copy.deepcopy(c)
            for c in snapshot["contents"]
        ]
    if snapshot["config"] is not None:
        llm_request.config = (
            snapshot["config"].model_copy(deep=True)
            if hasattr(snapshot["config"], "model_copy")
            else snapshot["config"]
        )
    if snapshot["live_connect_config"] is not None:
        llm_request.live_connect_config = (
            snapshot["live_connect_config"].model_copy(deep=True)
            if hasattr(snapshot["live_connect_config"], "model_copy")
            else snapshot["live_connect_config"]
        )
    if snapshot["tools_dict"] is not None:
        llm_request.tools_dict = dict(snapshot["tools_dict"])


class ResilientGatewayLlm(BaseLlm):
    """ADK `BaseLlm` wrapper providing multi-gateway failover, model_map, cooldown, and sticky session routing."""

    model: str
    _endpoints: list[Any] = PrivateAttr(default_factory=list)
    _delegates: list[BaseLlm] = PrivateAttr(default_factory=list)
    _health_tracker: Any = PrivateAttr(default=None)
    _live_owner: list[tuple[weakref.ref[LlmRequest], int]] = PrivateAttr(default_factory=list)
    _response_owners: dict[str, int] = PrivateAttr(default_factory=dict)

    def _remember_live_owner(self, llm_request: LlmRequest, index: int) -> None:
        self._live_owner = [
            (req_ref, owner)
            for req_ref, owner in self._live_owner
            if req_ref() is not None and req_ref() is not llm_request
        ]
        self._live_owner.append((weakref.ref(llm_request), index))

    def _recall_live_owner(self, llm_request: LlmRequest) -> Optional[int]:
        for req_ref, owner in self._live_owner:
            if req_ref() is llm_request:
                return owner
        return None

    def _remember_response_owner(self, response_id: str, index: int) -> None:
        if len(self._response_owners) >= 512:
            oldest_key = next(iter(self._response_owners))
            self._response_owners.pop(oldest_key, None)
        self._response_owners[response_id] = index

    async def generate_content_async(
        self,
        llm_request: LlmRequest,
        stream: bool = False,
    ) -> AsyncGenerator[LlmResponse, None]:
        from saas_agent.agent_runtime.llm_gateway_health import classify_llm_gateway_error

        prev_resp_id = _extract_previous_response_id(llm_request)
        pinned_idx = self._response_owners.get(prev_resp_id) if prev_resp_id else None
        if pinned_idx is not None and 0 <= pinned_idx < len(self._endpoints):
            candidates: list[tuple[int, Any]] = [(pinned_idx, self._endpoints[pinned_idx])]
        else:
            candidates = await self._health_tracker.order_endpoints_by_health(self._endpoints)

        last_pos = len(candidates) - 1
        for pos, (orig_idx, endpoint) in enumerate(candidates):
            delegate = self._delegates[orig_idx]
            snapshot = _snapshot_llm_request(llm_request) if pos < last_pos else None
            llm_request.model = delegate.model
            response_yielded = False
            agen = delegate.generate_content_async(llm_request, stream)
            try:
                async for llm_response in agen:
                    response_yielded = True
                    resp_id = _extract_response_id_from_llm_response(llm_response)
                    if resp_id:
                        self._remember_response_owner(resp_id, orig_idx)
                    yield llm_response
                await self._health_tracker.record_success(endpoint.channel_id)
                return
            except (asyncio.CancelledError, GeneratorExit):
                raise
            except Exception as exc:
                can_failover, should_cooldown = classify_llm_gateway_error(exc)
                if should_cooldown:
                    await self._health_tracker.record_failure(endpoint.channel_id, str(exc))
                if response_yielded or not can_failover or pos == last_pos:
                    if not response_yielded:
                        annotate_transient_openai_status_code(exc)
                    raise
                logger.warning(
                    "LLM gateway '%s' (%s/%s) failed (cooldown=%s); failing over to next gateway: %s",
                    endpoint.channel_id,
                    endpoint.provider,
                    endpoint.upstream_model_name,
                    should_cooldown,
                    exc,
                )
                if snapshot is not None:
                    _restore_llm_request(llm_request, snapshot)
            finally:
                close_fn = getattr(agen, "aclose", None)
                if callable(close_fn):
                    with contextlib.suppress(Exception):
                        await close_fn()

    @asynccontextmanager
    async def connect(
        self,
        llm_request: LlmRequest,
    ) -> AsyncIterator[BaseLlmConnection]:
        from saas_agent.agent_runtime.llm_gateway_health import classify_llm_gateway_error

        resumption_handle = _extract_resumption_handle(llm_request)
        if resumption_handle is not None:
            remembered = self._recall_live_owner(llm_request)
            if remembered is not None and 0 <= remembered < len(self._endpoints):
                candidates: list[tuple[int, Any]] = [(remembered, self._endpoints[remembered])]
            else:
                candidates = [(0, self._endpoints[0])]
        else:
            candidates = await self._health_tracker.order_endpoints_by_health(self._endpoints)

        last_pos = len(candidates) - 1
        async with AsyncExitStack() as stack:
            for pos, (orig_idx, endpoint) in enumerate(candidates):
                delegate = self._delegates[orig_idx]
                snapshot = _snapshot_llm_request(llm_request) if pos < last_pos else None
                llm_request.model = delegate.model
                try:
                    conn = await stack.enter_async_context(delegate.connect(llm_request))
                except (asyncio.CancelledError, GeneratorExit):
                    raise
                except Exception as exc:
                    can_failover, should_cooldown = classify_llm_gateway_error(exc)
                    if should_cooldown:
                        await self._health_tracker.record_failure(endpoint.channel_id, str(exc))
                    if not can_failover or pos == last_pos:
                        if resumption_handle is None:
                            annotate_transient_openai_status_code(exc)
                        raise
                    logger.warning(
                        "LLM live gateway '%s' (%s/%s) failed to connect (cooldown=%s); failing over: %s",
                        endpoint.channel_id,
                        endpoint.provider,
                        endpoint.upstream_model_name,
                        should_cooldown,
                        exc,
                    )
                    if snapshot is not None:
                        _restore_llm_request(llm_request, snapshot)
                    continue
                await self._health_tracker.record_success(endpoint.channel_id)
                self._remember_live_owner(llm_request, orig_idx)
                yield conn
                return

    @property
    def capabilities(self) -> LlmCapabilities:
        if not self._delegates:
            return super().capabilities
        return LlmCapabilities(
            output_schema_and_tools=all(
                d.capabilities.output_schema_and_tools for d in self._delegates
            )
        )

    def _supports_dynamic_instruction_routing(self) -> bool:
        return all(
            getattr(d, "_supports_dynamic_instruction_routing", lambda: False)()
            for d in self._delegates
        )


def _resolve_resilient_adk_model(
    *,
    model_provider: str,
    model_name: str,
    api_key: Optional[str] = None,
    api_base: Optional[str] = None,
    model_config: Optional[dict[str, Any]] = None,
    provider_credentials: Optional[Any] = None,
    gateway_endpoints: Optional[Sequence[Any]] = None,
    settings: Settings,
) -> BaseLlm:
    from saas_agent.agent_runtime.llm_gateway_health import (
        ProviderCredentialsMap,
        get_llm_health_tracker,
    )

    norm_prov = normalize_provider_name(model_provider)
    endpoints: list[Any] = []

    if gateway_endpoints:
        endpoints = list(gateway_endpoints)
    elif isinstance(provider_credentials, ProviderCredentialsMap):
        pool = provider_credentials.get_pool(model_provider, model_name)
        if pool:
            endpoints = pool

    # Strict BYOK isolation: when caller provides an explicit api_key without a pool,
    # NEVER fall back to platform primary or platform fallback pools.
    if not endpoints and api_key is not None:
        return _resolve_single_adk_model(
            model_provider=model_provider,
            model_name=model_name,
            api_key=api_key,
            api_base=api_base,
            model_config=model_config,
            settings=settings,
        )

    if not endpoints:
        endpoints = _build_platform_llm_endpoints(
            model_provider=model_provider,
            model_name=model_name,
            cfg=settings,
        )

    if not endpoints:
        return _resolve_single_adk_model(
            model_provider=model_provider,
            model_name=model_name,
            api_key=api_key,
            api_base=api_base,
            model_config=model_config,
            settings=settings,
        )

    if (
        len(endpoints) == 1
        and endpoints[0].upstream_model_name == model_name
        and normalize_provider_name(endpoints[0].provider) == norm_prov
    ):
        ep = endpoints[0]
        return _resolve_single_adk_model(
            model_provider=ep.provider,
            model_name=ep.upstream_model_name,
            api_key=ep.api_key if ep.api_key is not None else api_key,
            api_base=ep.api_base if ep.api_base is not None else api_base,
            model_config=model_config,
            settings=settings,
        )

    delegates: list[BaseLlm] = []
    for ep in endpoints:
        delegates.append(
            _resolve_single_adk_model(
                model_provider=ep.provider,
                model_name=ep.upstream_model_name,
                api_key=ep.api_key,
                api_base=ep.api_base,
                model_config=model_config,
                settings=settings,
            )
        )

    wrapper = ResilientGatewayLlm(model=model_name)
    wrapper._endpoints = list(endpoints)
    wrapper._delegates = delegates
    wrapper._health_tracker = get_llm_health_tracker(settings)
    return wrapper


def resolve_adk_model(
    *,
    model_provider: str,
    model_name: str,
    api_key: Optional[str] = None,
    api_base: Optional[str] = None,
    fallback_models: Optional[list[Any]] = None,
    fallback_retriable_status_codes: Optional[Sequence[int]] = None,
    model_config: Optional[dict[str, Any]] = None,
    provider_credentials: Optional[
        dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]]
    ] = None,
    gateway_endpoints: Optional[Sequence[Any]] = None,
    live_config: Optional[Any] = None,
    settings: Optional[Settings] = None,
) -> BaseLlm | str:
    """Resolve an ADK model instance (or ADK native `FallbackModel` / `CascadeLive` chain) for an Agent configuration."""
    cfg = settings or get_settings()
    norm_primary_provider = normalize_provider_name(model_provider)
    primary = _resolve_resilient_adk_model(
        model_provider=model_provider,
        model_name=model_name,
        api_key=api_key,
        api_base=api_base,
        model_config=model_config,
        provider_credentials=provider_credentials,
        gateway_endpoints=gateway_endpoints,
        settings=cfg,
    )
    resolved_model: BaseLlm | str = primary
    if fallback_models:
        chain: list[BaseLlm | str] = [primary]
        for fb in fallback_models:
            if isinstance(fb, BaseLlm):
                chain.append(fb)
            elif isinstance(fb, str) and fb.strip():
                chain.append(
                    _resolve_resilient_adk_model(
                        model_provider=model_provider,
                        model_name=fb.strip(),
                        api_key=api_key,
                        api_base=api_base,
                        model_config=model_config,
                        provider_credentials=provider_credentials,
                        settings=cfg,
                    )
                )
            elif isinstance(fb, dict) and fb.get("model_name"):
                fb_provider = str(fb.get("model_provider") or model_provider)
                fb_model = str(fb["model_name"])
                norm_fb_provider = normalize_provider_name(fb_provider)
                fb_key = fb.get("api_key")
                fb_base = fb.get("api_base")
                if fb_key is None and fb_base is None:
                    mapped_key, mapped_base = _lookup_provider_creds(
                        provider_credentials, fb_provider, fb_model
                    )
                    fb_key = mapped_key
                    fb_base = mapped_base
                if fb_key is None and fb_base is None and norm_fb_provider == norm_primary_provider:
                    fb_key = api_key
                    fb_base = api_base
                elif fb_base is None and norm_fb_provider == norm_primary_provider:
                    fb_base = api_base
                chain.append(
                    _resolve_resilient_adk_model(
                        model_provider=fb_provider,
                        model_name=fb_model,
                        api_key=fb_key,
                        api_base=fb_base,
                        model_config=fb.get("model_config") or model_config,
                        provider_credentials=provider_credentials,
                        settings=cfg,
                    )
                )

        if len(chain) > 1:
            from google.adk.models import FallbackModel

            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                if fallback_retriable_status_codes is not None:
                    resolved_model = FallbackModel(
                        models=chain,
                        retriable_status_codes=frozenset(
                            int(c) for c in fallback_retriable_status_codes
                        ),
                    )
                else:
                    resolved_model = FallbackModel(
                        models=chain,
                        retriable_status_codes=FallbackModel.DEFAULT_STATUS_CODES | {408},
                    )

    if live_config is not None:
        from saas_agent.agent_runtime.agent_spec import LiveConfigSpec

        live_spec = (
            live_config
            if isinstance(live_config, LiveConfigSpec)
            else LiveConfigSpec.model_validate(live_config)
        )
        if live_spec.mode == "cascade":
            stt = _resolve_live_ingress(
                stt_spec=live_spec.stt,
                primary_provider=model_provider,
                primary_api_key=api_key,
                primary_api_base=api_base,
                provider_credentials=provider_credentials,
                cfg=cfg,
            )
            tts = _resolve_live_egress(
                tts_spec=live_spec.tts,
                primary_provider=model_provider,
                primary_api_key=api_key,
                primary_api_base=api_base,
                provider_credentials=provider_credentials,
                cfg=cfg,
            )
            reasoning_llm = (
                _MeteredCascadeReasoningLlm(inner=resolved_model)
                if isinstance(resolved_model, BaseLlm)
                else resolved_model
            )
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                return CascadeLive(model=reasoning_llm, stt=stt, tts=tts)

    return resolved_model
