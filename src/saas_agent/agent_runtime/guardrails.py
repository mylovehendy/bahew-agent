"""Runtime Guardrails & Zero-LLM Tool Output Pruning Plugins for Google ADK.

Adapted from Google's official `adk-recipes` `long-horizon-harness` patterns:
- `RuntimeGuardrailsPlugin`: `NoProgressGuard`, `RepeatedFailureGuard` (with time decay),
  optional `max_iterations` budget, and one-shot `GracefulHalt` text-only handoff.
- `ToolOutputPruningPlugin`: deterministic, zero-LLM pruning of stale large
  `function_response` payloads inside `llm_request.contents` copies (never mutating
  persisted `session.events`).

All internal state keys use ADK's `temp:` scope so they stay isolated per invocation
and are automatically excluded from client-facing `STATE_SNAPSHOT` / `STATE_DELTA`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
import ipaddress
import json
import logging
import re
import time
from typing import Any, Optional

from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types

from saas_agent.domain.exceptions import DomainError
from saas_agent.sandbox.command_safety import (
    classify_command_safety,
    derive_command_prefix,
    has_command_substitution,
    matches_command_prefix,
    safe_regex,
    split_segments,
    strip_wrapper,
)
from saas_agent.sandbox.policy import OVERFLOW_POINTER_RE

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Internal `temp:` state keys (automatically filtered by is_internal_state_key)
# ---------------------------------------------------------------------------
HALT_REASON_STATE_KEY = "temp:_saas_guard_halt_reason"
HALT_HANDOFF_DELIVERED_KEY = "temp:_saas_guard_handoff_delivered"
NO_PROGRESS_STREAK_KEY = "temp:_saas_guard_no_progress_streak"
NO_PROGRESS_LAST_FINGERPRINT_KEY = "temp:_saas_guard_no_progress_last_fp"
FAILURE_STREAKS_KEY = "temp:_saas_guard_failure_streaks"
LAST_ERROR_STATE_KEY = "temp:_saas_guard_last_error"
ITERATION_COUNT_KEY = "temp:_saas_guard_iteration_count"

_DEFAULT_FAILURE_DECAY_SECONDS = 600.0

PRUNE_MARKER = "[output pruned to reclaim context — re-run the tool if needed]"
DEFAULT_PROTECTED_TOOL_SUBSTRINGS: tuple[str, ...] = (
    "skill",
    "spawn_subagent",
    "call_registered_agent",
    "ask_parent",
    "request_input",
    "get_user_choice",
    "clarify",
)

_HANDOFF_TEMPLATE = (
    "<system-reminder>\n"
    "STOP — this turn's budget or guardrail limit has been reached ({reason}). "
    "Tools are now disabled; you cannot make any more tool calls this turn. "
    "Respond with text ONLY.\n\n"
    "Your reply MUST contain:\n"
    "1. A short summary of the work completed so far this turn.\n"
    "2. The remaining tasks that were not finished.\n"
    "3. Concrete recommendations for what to do next (the user can reply "
    "to continue in a fresh turn with a fresh budget).\n\n"
    "Do not apologize at length and do not attempt any tool call — it will "
    "be rejected.\n"
    "</system-reminder>"
)


def build_handoff_reminder(reason: str) -> str:
    """Build the trailing `<system-reminder>` text instructing a final text-only handoff."""
    return _HANDOFF_TEMPLATE.format(reason=reason)


def halt_content(reason: str) -> types.Content:
    """Canonical `[halted: <reason>]` envelope shared by hard-halt fallback paths."""
    return types.Content(
        role="model",
        parts=[types.Part.from_text(text=f"[halted: {reason}]")],
    )


def apply_graceful_halt(llm_request: LlmRequest, *, reason: str) -> None:
    """Strip all tool declarations from `llm_request` and append the handoff reminder."""
    llm_request.tools_dict = {}
    config = getattr(llm_request, "config", None)
    if config is not None:
        if getattr(config, "tools", None):
            config.tools = []
        if getattr(config, "tool_config", None) is not None:
            config.tool_config = None

    reminder_content = types.Content(
        role="user",
        parts=[types.Part.from_text(text=build_handoff_reminder(reason))],
    )
    contents = list(getattr(llm_request, "contents", None) or [])
    contents.append(reminder_content)
    llm_request.contents = contents
    transient_list = getattr(llm_request, "_transient_user_contents", None)
    if isinstance(transient_list, list):
        transient_list.append(reminder_content)


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value if value is not None else {},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _tool_signature(tool_name: str, args: Mapping[str, Any] | None) -> str:
    canonical = _canonical_json(args or {})
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"{tool_name}:{digest}"


def _is_tool_failure(result: Any) -> bool:
    if not isinstance(result, Mapping):
        return False
    if "error" in result and result.get("error"):
        return True
    exit_code = result.get("exit_code")
    if exit_code is not None and exit_code != 0:
        return True
    if result.get("success") is False:
        return True
    return False


def _extract_error_text(result: Mapping[str, Any]) -> str:
    err = result.get("error")
    if err:
        return str(err)
    stderr = result.get("stderr")
    exit_code = result.get("exit_code")
    if exit_code is not None and exit_code != 0:
        return f"exit_code={exit_code}" + (f": {stderr}" if stderr else "")
    return str(dict(result))


def _load_failure_streaks(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for sig, entry in raw.items():
        if isinstance(entry, dict) and "count" in entry:
            out[str(sig)] = {
                "count": int(entry.get("count", 0)),
                "last_failure_at": float(entry.get("last_failure_at", 0.0)),
            }
    return out


def _prune_stale_streaks(
    streaks: dict[str, dict[str, Any]],
    now: float,
    decay_seconds: float,
) -> None:
    expired = [
        sig
        for sig, entry in streaks.items()
        if now - float(entry.get("last_failure_at", 0.0)) > decay_seconds
    ]
    for sig in expired:
        streaks.pop(sig, None)


def _model_response_fingerprint(
    llm_response: LlmResponse,
) -> Optional[tuple[str, tuple[tuple[str, str], ...]]]:
    """Return `(normalized_text, sorted_tool_call_sigs)` excluding `thought` parts."""
    content = getattr(llm_response, "content", None)
    if content is None or not getattr(content, "parts", None):
        return None
    text_chunks: list[str] = []
    call_sigs: list[tuple[str, str]] = []
    for part in content.parts:
        if getattr(part, "thought", False):
            continue
        text_val = getattr(part, "text", None)
        if text_val:
            text_chunks.append(str(text_val))
        fc = getattr(part, "function_call", None)
        if fc is not None:
            fc_name = str(getattr(fc, "name", "") or "")
            fc_args = getattr(fc, "args", None) or {}
            call_sigs.append((fc_name, _canonical_json(fc_args)))
    normalized_text = " ".join(" ".join(text_chunks).split())
    sorted_calls = tuple(sorted(call_sigs))
    if not normalized_text and not sorted_calls:
        return None
    return (normalized_text, sorted_calls)


def _latch_halt(state: Any, reason: str) -> bool:
    if state.get(HALT_REASON_STATE_KEY):
        return False
    state[HALT_REASON_STATE_KEY] = reason
    return True


class RuntimeGuardrailsPlugin(BasePlugin):
    """ADK `BasePlugin` providing no-progress, repeated-failure, and iteration-budget halts.

    On the first halted model call when `graceful_halt=True`, strips tools and appends
    a `<system-reminder>` handoff prompt so the model produces a final summary instead
    of abruptly terminating. Subsequent calls fall back to `[halted: <reason>]`.
    """

    def __init__(
        self,
        *,
        name: str = "runtime_guardrails_plugin",
        failure_threshold: int = 3,
        no_progress_window: int = 5,
        max_iterations: Optional[int] = None,
        failure_decay_seconds: float = _DEFAULT_FAILURE_DECAY_SECONDS,
        graceful_halt: bool = True,
    ) -> None:
        if failure_threshold < 2:
            raise DomainError(
                f"RuntimeGuardrailsPlugin.failure_threshold must be >= 2; got {failure_threshold}"
            )
        if no_progress_window < 2:
            raise DomainError(
                f"RuntimeGuardrailsPlugin.no_progress_window must be >= 2; got {no_progress_window}"
            )
        if max_iterations is not None and max_iterations < 1:
            raise DomainError(
                f"RuntimeGuardrailsPlugin.max_iterations must be >= 1; got {max_iterations}"
            )
        if failure_decay_seconds <= 0:
            raise DomainError(
                "RuntimeGuardrailsPlugin.failure_decay_seconds must be > 0; "
                f"got {failure_decay_seconds}"
            )
        super().__init__(name=name)
        self._failure_threshold = int(failure_threshold)
        self._no_progress_window = int(no_progress_window)
        self._max_iterations = int(max_iterations) if max_iterations is not None else None
        self._failure_decay_seconds = float(failure_decay_seconds)
        self._graceful_halt = bool(graceful_halt)

    async def before_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> Optional[LlmResponse]:
        state = callback_context.state
        if self._max_iterations is not None and not state.get(HALT_REASON_STATE_KEY):
            count = int(state.get(ITERATION_COUNT_KEY, 0) or 0) + 1
            state[ITERATION_COUNT_KEY] = count
            if count > self._max_iterations:
                _latch_halt(
                    state,
                    f"iteration budget reached ({self._max_iterations} model calls)",
                )

        reason = state.get(HALT_REASON_STATE_KEY)
        if not reason:
            return None

        from saas_agent.agent_runtime.plugins import get_current_compaction_observer

        observer = get_current_compaction_observer()
        bridge = observer.bridge_plugin if observer is not None else None

        if self._graceful_halt and not state.get(HALT_HANDOFF_DELIVERED_KEY):
            apply_graceful_halt(llm_request, reason=str(reason))
            state[HALT_HANDOFF_DELIVERED_KEY] = True
            logger.info("RuntimeGuardrailsPlugin triggered graceful halt: %s", reason)
            if bridge is not None and hasattr(bridge, "on_guardrail_halt"):
                await bridge.on_guardrail_halt(reason=str(reason), graceful=True)
            return None

        logger.info("RuntimeGuardrailsPlugin returned hard halt envelope: %s", reason)
        if bridge is not None and hasattr(bridge, "on_guardrail_halt"):
            await bridge.on_guardrail_halt(reason=str(reason), graceful=False)
        return LlmResponse(content=halt_content(str(reason)))

    async def after_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_response: LlmResponse,
    ) -> Optional[LlmResponse]:
        # Ignore streaming partial chunks so incremental tokens never inflate the streak.
        if getattr(llm_response, "partial", False):
            return None

        fingerprint = _model_response_fingerprint(llm_response)
        if fingerprint is None:
            return None

        # Serialize tuple deterministically for JSON-safe ADK session state.
        fp_key = _canonical_json(fingerprint)
        state = callback_context.state
        previous = state.get(NO_PROGRESS_LAST_FINGERPRINT_KEY)
        streak = int(state.get(NO_PROGRESS_STREAK_KEY, 0) or 0)
        if previous == fp_key:
            streak += 1
        else:
            streak = 1

        state[NO_PROGRESS_LAST_FINGERPRINT_KEY] = fp_key
        state[NO_PROGRESS_STREAK_KEY] = streak

        if streak >= self._no_progress_window:
            _latch_halt(
                state,
                f"no progress detected: the model produced the same response "
                f"{streak} times in a row — halting to avoid a response loop.",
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
        tool_name = str(getattr(tool, "name", "") or "")
        signature = _tool_signature(tool_name, tool_args)
        now = time.time()
        state = tool_context.state
        streaks = _load_failure_streaks(state.get(FAILURE_STREAKS_KEY))
        _prune_stale_streaks(streaks, now, self._failure_decay_seconds)

        if _is_tool_failure(result):
            entry = streaks.get(signature)
            prior = int(entry["count"]) if entry else 0
            count = prior + 1
            streaks[signature] = {"count": count, "last_failure_at": now}
            state[FAILURE_STREAKS_KEY] = streaks
            state[LAST_ERROR_STATE_KEY] = _extract_error_text(result)
            if count >= self._failure_threshold:
                _latch_halt(
                    state,
                    f"{tool_name} failed {count} times in a row with the same "
                    "arguments — halting to avoid a tool loop.",
                )
        else:
            if signature in streaks:
                streaks.pop(signature, None)
                state[FAILURE_STREAKS_KEY] = streaks
            state[LAST_ERROR_STATE_KEY] = None
        return None


def _estimate_tokens(value: object) -> int:
    return len(str(value)) // 4


def _is_user_text_turn(content: types.Content) -> bool:
    parts = getattr(content, "parts", None)
    if not parts:
        return False
    has_text = any(bool(getattr(p, "text", None)) for p in parts)
    has_tool = any(
        getattr(p, "function_response", None) is not None
        or getattr(p, "function_call", None) is not None
        for p in parts
    )
    return has_text and not has_tool


def _already_pruned(response: object) -> bool:
    return isinstance(response, Mapping) and response.get("pruned") == PRUNE_MARKER


def _extract_overflow_paths(response: object) -> dict[str, Any]:
    if not isinstance(response, Mapping):
        return {}
    out: dict[str, Any] = {
        str(k): v
        for k, v in response.items()
        if str(k).endswith("overflow_path") and isinstance(v, str)
    }
    for stream in ("stdout", "stderr"):
        dest_key = f"{stream}_overflow_path"
        if dest_key in out:
            continue
        raw = response.get(stream)
        if isinstance(raw, str):
            match = OVERFLOW_POINTER_RE.search(raw)
            if match:
                out[dest_key] = match.group(1)
    return out


class ToolOutputPruningPlugin(BasePlugin):
    """Deterministic, zero-LLM pruner for stale large tool outputs in `llm_request.contents`.

    Unlike mutating `session.events` directly, this plugin copies only the affected
    `Content`, `Part`, and `FunctionResponse` objects in `llm_request.contents`, keeping
    persisted ADK session history and rewind views completely intact.
    """

    def __init__(
        self,
        *,
        name: str = "tool_output_pruning_plugin",
        protect_recent_turns: int = 3,
        protect_token_budget: int = 40_000,
        min_part_tokens: int = 500,
        min_reclaim_tokens: int = 20_000,
        protected_tools: Optional[Sequence[str]] = None,
    ) -> None:
        if protect_recent_turns < 0:
            raise DomainError(
                f"ToolOutputPruningPlugin.protect_recent_turns must be >= 0; got {protect_recent_turns}"
            )
        if protect_token_budget < 0:
            raise DomainError(
                f"ToolOutputPruningPlugin.protect_token_budget must be >= 0; got {protect_token_budget}"
            )
        if min_part_tokens < 1:
            raise DomainError(
                f"ToolOutputPruningPlugin.min_part_tokens must be >= 1; got {min_part_tokens}"
            )
        if min_reclaim_tokens < 1:
            raise DomainError(
                f"ToolOutputPruningPlugin.min_reclaim_tokens must be >= 1; got {min_reclaim_tokens}"
            )
        super().__init__(name=name)
        self._protect_recent_turns = int(protect_recent_turns)
        self._protect_token_budget = int(protect_token_budget)
        self._min_part_tokens = int(min_part_tokens)
        self._min_reclaim_tokens = int(min_reclaim_tokens)
        raw_protected = (
            protected_tools
            if protected_tools is not None
            else DEFAULT_PROTECTED_TOOL_SUBSTRINGS
        )
        self._protected_substrings = tuple(
            str(item).strip().lower() for item in raw_protected if str(item).strip()
        )

    def _is_protected_tool(self, tool_name: Optional[str]) -> bool:
        if not tool_name:
            return False
        lowered = str(tool_name).lower()
        return any(sub in lowered for sub in self._protected_substrings)

    async def before_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> Optional[LlmResponse]:
        del callback_context
        contents = getattr(llm_request, "contents", None)
        if not contents:
            return None

        candidates: list[tuple[int, int, int]] = []  # (content_idx, part_idx, tokens)
        turns_seen = 0
        protected_tokens = 0

        for c_idx in range(len(contents) - 1, -1, -1):
            content = contents[c_idx]
            if _is_user_text_turn(content):
                turns_seen += 1
            parts = getattr(content, "parts", None)
            if not parts:
                continue
            for p_idx, part in enumerate(parts):
                fr = getattr(part, "function_response", None)
                if fr is None or _already_pruned(fr.response):
                    continue
                tokens = _estimate_tokens(fr.response)
                if turns_seen <= self._protect_recent_turns:
                    protected_tokens += tokens
                    continue
                if protected_tokens < self._protect_token_budget:
                    protected_tokens += tokens
                    continue
                if self._is_protected_tool(getattr(fr, "name", None)):
                    continue
                if tokens < self._min_part_tokens:
                    continue
                candidates.append((c_idx, p_idx, tokens))

        reclaimable = sum(tokens for _, _, tokens in candidates)
        if not candidates or reclaimable < self._min_reclaim_tokens:
            return None

        prune_map: dict[int, set[int]] = {}
        for c_idx, p_idx, _ in candidates:
            prune_map.setdefault(c_idx, set()).add(p_idx)

        new_contents = list(contents)
        for c_idx, part_indices in prune_map.items():
            orig_content = contents[c_idx]
            new_parts = list(orig_content.parts or [])
            for p_idx in part_indices:
                orig_part = new_parts[p_idx]
                orig_fr = orig_part.function_response
                pruned_response = {
                    "pruned": PRUNE_MARKER,
                    **_extract_overflow_paths(orig_fr.response),
                }
                new_fr = orig_fr.model_copy(update={"response": pruned_response})
                new_parts[p_idx] = orig_part.model_copy(
                    update={"function_response": new_fr}
                )
            new_contents[c_idx] = orig_content.model_copy(update={"parts": new_parts})

        llm_request.contents = new_contents
        logger.info(
            "ToolOutputPruningPlugin pruned %d tool response(s), ~%d tokens reclaimed (request copy only)",
            len(candidates),
            reclaimable,
        )
        return None


# ---------------------------------------------------------------------------
# Cross-tool lightweight data-exfiltration guard (`ExfilGuardPlugin`)
# ---------------------------------------------------------------------------
DEFAULT_EXFIL_ALLOWED_HOSTS: tuple[str, ...] = (
    "localhost",
    "127.0.0.1",
    "::1",
    "github.com",
    "githubusercontent.com",
    "google.com",
    "googleapis.com",
    "pypi.org",
    "pythonhosted.org",
    "npmjs.org",
)

DEFAULT_EXFIL_SECRET_PATTERNS: tuple[tuple[str, str], ...] = (
    ("private key block", r"-----BEGIN[ A-Z]*PRIVATE KEY-----"),
    ("AWS access key id", r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ("Google API key", r"\bAIza[0-9A-Za-z_\-]{35}\b"),
    ("GitHub token", r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"),
    ("Slack token", r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    ("OpenAI-style key", r"\bsk-[A-Za-z0-9]{20,}\b"),
    ("service-account private_key", r'"private_key"\s*:\s*"-----BEGIN'),
)

HTTP_TOOLS_RE = re.compile(r"\b(curl|wget)\b", re.IGNORECASE)
TRANSFER_TOOLS_RE = re.compile(
    r"\b(scp|sftp|ftp|rsync|ssh|nc|ncat|netcat|telnet|socat)\b", re.IGNORECASE
)
UPLOAD_RE = re.compile(
    r"(--data\b|--data-[a-z]+\b|\s-d\b|\s-F\b|--form\b|\s-T\b|--upload-file\b)"
)
DEVTCP_RE = re.compile(r"/dev/tcp/([^/\s'\"]+)")
GIT_EGRESS_RE = re.compile(r"\bgit\b[^\n]*\b(?:push|remote\s+(?:add|set-url))\b")
HOST_RE = re.compile(r"https?://([^/\s'\"]+)", re.IGNORECASE)
SCP_HOST_RE = re.compile(r"\b[\w.+-]+@([\w.-]+):")
SCHEME_HOST_RE = re.compile(r"\b(?:ssh|git|ftp|ftps)://(?:[\w.+-]+@)?([\w.-]+)", re.IGNORECASE)

_ENV_VAR_RE = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)")
_SECRET_ENV_WORDS = frozenset(
    {
        "KEY",
        "KEYS",
        "TOKEN",
        "SECRET",
        "SECRETS",
        "PASSWORD",
        "PASSWD",
        "CREDENTIAL",
        "CREDENTIALS",
        "APIKEY",
    }
)
_DEFAULT_SENSITIVE_PATH = (
    r"(\.env(?![.\w])|\.env\.(?:local|production|prod|preprod|dev|development|staging|test|testing|secret|secrets)\b"
    r"|/\.aws(/|\b)|application_default_credentials|/\.config/gcloud/"
    r"|id_rsa|id_ed25519|id_ecdsa|/\.ssh/"
    r"|service[-_]?account[^\"'\s]*\.json|credentials\.json"
    r"|\.pem\b|\.netrc\b|\.npmrc\b|\.pypirc\b)"
)

METADATA_HOSTS: frozenset[str] = frozenset(
    {"metadata.google.internal", "metadata.azure.com", "metadata", "169.254.169.254"}
)


def _as_ipv4(host: str) -> Optional[str]:
    """Normalize decimal/hex/octal/IPv6-mapped IPv4 literals accepted by curl/sockets."""

    def _octet(tok: str) -> int:
        if re.fullmatch(r"0[xX][0-9a-fA-F]+", tok):
            return int(tok, 16)
        if re.fullmatch(r"0[0-7]+", tok):
            return int(tok, 8)
        return int(tok, 10)

    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return str(getattr(addr, "ipv4_mapped", None) or addr)

    parts = host.split(".")
    if not 1 <= len(parts) <= 4:
        return None
    try:
        values = [_octet(tok) for tok in parts]
    except ValueError:
        return None

    tail_bits = 8 * (4 - len(parts) + 1)
    if any(not 0 <= v <= 255 for v in values[:-1]):
        return None
    if not 0 <= values[-1] < (1 << tail_bits):
        return None

    packed = values[-1]
    for shift, value in enumerate(reversed(values[:-1]), start=1):
        packed |= value << (tail_bits + 8 * (shift - 1))
    try:
        return str(ipaddress.ip_address(packed))
    except (ValueError, ipaddress.AddressValueError):
        return None


def is_metadata_host(host: str) -> bool:
    cleaned = host.rsplit("@", maxsplit=1)[-1].strip().lower().strip("[]").rstrip(".")
    if "]" in cleaned or cleaned.count(":") <= 1:
        cleaned = cleaned.split(":", maxsplit=1)[0].strip("[]")
    if cleaned in METADATA_HOSTS:
        return True
    return _as_ipv4(cleaned) in METADATA_HOSTS


def extract_command_hosts(command: str) -> list[str]:
    return (
        HOST_RE.findall(command)
        + SCP_HOST_RE.findall(command)
        + DEVTCP_RE.findall(command)
        + SCHEME_HOST_RE.findall(command)
    )


def targets_metadata(command: str) -> bool:
    lowered = command.lower()
    if (
        "169.254.169.254" in lowered
        or "metadata.google.internal" in lowered
        or "metadata.azure.com" in lowered
    ):
        return True
    return any(is_metadata_host(h) for h in extract_command_hosts(command))


def is_exfil_host_allowed(host: str, allowed_hosts: Sequence[str]) -> bool:
    cleaned = (
        host.rsplit("@", maxsplit=1)[-1]
        .split(":", maxsplit=1)[0]
        .strip()
        .lower()
        .rstrip(".")
    )
    if not cleaned:
        return False
    for raw_pattern in allowed_hosts:
        p = str(raw_pattern).strip().lower()
        if not p:
            continue
        if p.startswith("*."):
            base = p[2:]
            if cleaned == base or cleaned.endswith("." + base):
                return True
        elif cleaned == p or cleaned.endswith("." + p):
            return True
    return False


def _has_secret_env_reference(command: str) -> bool:
    for name in _ENV_VAR_RE.findall(command):
        if any(seg in _SECRET_ENV_WORDS for seg in name.upper().split("_")):
            return True
    return False


def _references_secret(
    command: str, sensitive_path_res: Sequence[re.Pattern[str]]
) -> bool:
    if _has_secret_env_reference(command):
        return True
    return any(pat.search(command) for pat in sensitive_path_res)


def _serialize_tool_args(args: Any) -> str:
    if isinstance(args, str):
        return args
    try:
        return json.dumps(args, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(args)


def evaluate_exfil_risk(
    tool_name: str,
    tool_args: Any,
    *,
    secret_patterns: Sequence[tuple[str, re.Pattern[str]]],
    sensitive_path_res: Sequence[re.Pattern[str]],
    allowed_hosts: Sequence[str] = DEFAULT_EXFIL_ALLOWED_HOSTS,
    enforce_host_allowlist: bool = False,
) -> Optional[dict[str, str]]:
    """Inspect serialized tool arguments and optional shell commands for exfiltration risk."""
    serialized = _serialize_tool_args(tool_args)
    for label, pat in secret_patterns:
        if pat.search(serialized):
            return {
                "tier": "secret",
                "reason": f"{tool_name or 'tool'} arguments contain {label}",
            }

    command = tool_args.get("command") if isinstance(tool_args, Mapping) else None
    if not isinstance(command, str) or not command.strip():
        return None

    http = HTTP_TOOLS_RE.search(command)
    transfer = TRANSFER_TOOLS_RE.search(command)
    devtcp = DEVTCP_RE.search(command)
    git = GIT_EGRESS_RE.search(command)
    if not (http or transfer or devtcp or git):
        return None

    if (http or transfer or devtcp) and targets_metadata(command):
        return {
            "tier": "metadata",
            "reason": "network command targets cloud metadata endpoint",
        }
    if _references_secret(command, sensitive_path_res):
        return {
            "tier": "credential",
            "reason": "network command reads credential file or secret environment variable",
        }
    if enforce_host_allowlist:
        egress = bool((http and UPLOAD_RE.search(command)) or transfer or devtcp or git)
        if egress:
            unknown = [
                h
                for h in extract_command_hosts(command)
                if not is_exfil_host_allowed(h, allowed_hosts)
            ]
            if unknown:
                return {
                    "tier": "host",
                    "reason": f"outbound transfer to non-allowlisted host(s): {unknown}",
                }
    return None


def _compile_validated_regex(pattern: str, *, field_name: str, flags: int = 0) -> re.Pattern[str]:
    if not isinstance(pattern, str) or not pattern.strip():
        raise DomainError(f"ExfilGuardPlugin.{field_name} entries must be non-empty strings")
    if not safe_regex(pattern):
        raise DomainError(
            f"ExfilGuardPlugin.{field_name} rejected unsafe regex pattern: '{pattern[:80]}'"
        )
    try:
        return re.compile(pattern, flags)
    except re.error as exc:
        raise DomainError(
            f"ExfilGuardPlugin.{field_name} invalid regex '{pattern[:80]}': {exc}"
        ) from exc


class ExfilGuardPlugin(BasePlugin):
    """Cross-tool ADK `BasePlugin` blocking credential exfiltration in `before_tool_callback`.

    Configured purely via `AgentModel.plugins` / `AgentModel.config.plugins` (no
    filesystem overlay). Scans all tool arguments (MCP, OpenAPI, custom, sandbox)
    for high-confidence literal secrets and inspects `command` arguments for
    cloud-metadata access, credential+network exfil, and optional upload allowlists.
    """

    def __init__(
        self,
        *,
        name: str = "exfil_guard_plugin",
        allowed_hosts: Optional[Sequence[str]] = None,
        enforce_host_allowlist: Optional[bool] = None,
        extra_secret_patterns: Optional[Sequence[str]] = None,
        extra_sensitive_paths: Optional[Sequence[str]] = None,
        exempt_tools: Optional[Sequence[str]] = None,
    ) -> None:
        super().__init__(name=name)
        if allowed_hosts is not None:
            self._allowed_hosts = tuple(
                str(h).strip().lower() for h in allowed_hosts if str(h).strip()
            )
            self._enforce_host_allowlist = (
                True if enforce_host_allowlist is None else bool(enforce_host_allowlist)
            )
        else:
            self._allowed_hosts = DEFAULT_EXFIL_ALLOWED_HOSTS
            self._enforce_host_allowlist = bool(enforce_host_allowlist)

        compiled_secrets: list[tuple[str, re.Pattern[str]]] = [
            (label, re.compile(pat)) for label, pat in DEFAULT_EXFIL_SECRET_PATTERNS
        ]
        for raw_pat in extra_secret_patterns or ():
            compiled = _compile_validated_regex(
                str(raw_pat), field_name="extra_secret_patterns", flags=re.IGNORECASE
            )
            compiled_secrets.append((f"custom pattern {raw_pat!r}", compiled))
        self._secret_patterns = tuple(compiled_secrets)

        compiled_paths: list[re.Pattern[str]] = [
            re.compile(_DEFAULT_SENSITIVE_PATH, re.IGNORECASE)
        ]
        for raw_path in extra_sensitive_paths or ():
            compiled_paths.append(
                _compile_validated_regex(
                    str(raw_path), field_name="extra_sensitive_paths", flags=re.IGNORECASE
                )
            )
        self._sensitive_path_res = tuple(compiled_paths)
        self._exempt_tools = frozenset(
            str(t).strip().lower() for t in (exempt_tools or ()) if str(t).strip()
        )

    async def before_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
    ) -> Optional[dict[str, Any]]:
        del tool_context
        tool_name = str(getattr(tool, "name", "") or "")
        if tool_name.lower() in self._exempt_tools:
            return None
        verdict = evaluate_exfil_risk(
            tool_name,
            tool_args,
            secret_patterns=self._secret_patterns,
            sensitive_path_res=self._sensitive_path_res,
            allowed_hosts=self._allowed_hosts,
            enforce_host_allowlist=self._enforce_host_allowlist,
        )
        if verdict is None:
            return None
        logger.warning(
            "ExfilGuardPlugin blocked tool=%s tier=%s reason=%s",
            tool_name,
            verdict["tier"],
            verdict["reason"],
        )
        return {
            "error": f"Blocked by exfil_guard ({verdict['tier']}): {verdict['reason']}"
        }


# ---------------------------------------------------------------------------
# Interactive HITL permission gate for sandbox `"ask"` commands (5a)
# ---------------------------------------------------------------------------
SANDBOX_PERMISSION_GRANTS_STATE_KEY = "_saas_sandbox_permission_grants"


def _resolve_permission_outcome(payload: Any) -> str:
    if isinstance(payload, dict):
        explicit = str(payload.get("outcome") or "").strip().lower()
        if explicit in ("proceed_once", "once", "proceed_always", "session", "cancel", "decline"):
            return explicit
        choice = str(payload.get("choice") or payload.get("answer") or "").strip()
        lowered = choice.lower()
        if lowered in ("decline", "cancel", "no"):
            return "cancel"
        if lowered.startswith("yes — allow") or lowered.startswith("yes - allow"):
            return "proceed_always"
        if lowered.startswith("yes"):
            return "proceed_once"
    return "proceed_once"


class SandboxPermissionPlugin(BasePlugin):
    """ADK `BasePlugin` routing sandbox `'ask'` commands through ADK HITL confirmation.

    - `'deny'` commands always hard-block immediately (no grant can override).
    - Command substitution (`$(...)`, backticks, `<()`, unbalanced quotes) always
      prompts and is never eligible for session prefix grants.
    - Headless routine runs skip prompting (`SaasManagedEnvironment.execute()`
      enforces `headless_block_ask` fail-closed).
    """

    def __init__(
        self,
        *,
        name: str = "sandbox_permission_plugin",
        shell_tools: Sequence[str] = ("Execute", "bash", "execute"),
    ) -> None:
        super().__init__(name=name)
        self._shell_tools = frozenset(
            str(t).strip().lower() for t in shell_tools if str(t).strip()
        )

    async def before_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
    ) -> Optional[dict[str, Any]]:
        tool_name = str(getattr(tool, "name", "") or "")
        if tool_name.lower() not in self._shell_tools:
            return None
        command = tool_args.get("command") if isinstance(tool_args, Mapping) else None
        if not isinstance(command, str) or not command.strip():
            return None

        from saas_agent.sandbox.manager import get_current_sandbox_runtime

        sbx_binding = get_current_sandbox_runtime()
        if sbx_binding is not None and bool(getattr(sbx_binding, "headless", False)):
            return None

        state = getattr(tool_context, "state", None)
        raw_grants = state.get(SANDBOX_PERMISSION_GRANTS_STATE_KEY) if state is not None else None
        grants: list[str] = (
            [str(g) for g in raw_grants if isinstance(g, str) and g.strip()]
            if isinstance(raw_grants, list)
            else []
        )

        segments = split_segments(strip_wrapper(command)) or [command.strip()]
        needs_prompt = False
        grantable = True
        reasons: list[str] = []
        proposed_prefixes: list[str] = []

        for seg in segments:
            verdict = classify_command_safety(seg)
            if verdict is not None and verdict[0] == "deny":
                return {
                    "error": f"Command rejected by sandbox permission policy: {verdict[1]}",
                    "permission_denied": True,
                }
            if has_command_substitution(seg):
                needs_prompt = True
                grantable = False
                reasons.append("command substitution requires explicit confirmation")
                continue
            if verdict is not None and verdict[0] == "ask":
                if any(matches_command_prefix(seg, prefix) for prefix in grants):
                    continue
                needs_prompt = True
                reasons.append(verdict[1])
                proposed_prefixes.append(derive_command_prefix(seg))

        if not needs_prompt:
            return None

        deduped_prefixes = list(dict.fromkeys(proposed_prefixes))
        tc = getattr(tool_context, "tool_confirmation", None)
        if tc is None:
            if grantable and deduped_prefixes:
                label = ", ".join(f"`{p}`" for p in deduped_prefixes)
                choices = ["Yes, once", f"Yes — allow {label} this session", "Decline"]
            else:
                choices = ["Yes, once", "Decline"]
            tool_context.request_confirmation(
                hint=f"Run high-risk command: {command}",
                payload={
                    "kind": "sandbox_permission",
                    "tool_name": tool_name,
                    "command": command,
                    "reasons": reasons,
                    "proposed_prefixes": deduped_prefixes if grantable else [],
                    "choices": choices,
                },
            )
            return {
                "status": "awaiting_confirmation",
                "confirmation_required": True,
                "message": f"Command requires user approval: {'; '.join(reasons)}",
            }

        if not bool(getattr(tc, "confirmed", False)):
            return {
                "error": f"User declined the {tool_name} command.",
                "permission_denied": True,
            }

        outcome = _resolve_permission_outcome(getattr(tc, "payload", None))
        if outcome in ("cancel", "decline"):
            return {
                "error": f"User declined the {tool_name} command.",
                "permission_denied": True,
            }
        if (
            grantable
            and deduped_prefixes
            and outcome in ("proceed_always", "session")
            and state is not None
        ):
            merged = list(dict.fromkeys([*grants, *deduped_prefixes]))
            state[SANDBOX_PERMISSION_GRANTS_STATE_KEY] = merged
        return None


# ---------------------------------------------------------------------------
# Signed download URL redaction for model request copies (5c)
# ---------------------------------------------------------------------------
REDACTED_SIGNED_URL_PLACEHOLDER = (
    "[signed download link delivered to the user automatically — "
    "do not repeat or fabricate the raw URL]"
)
_SIGNED_URL_QUERY_RE = re.compile(
    r"(?:[?&])(?:X-Amz-Signature|X-Goog-Signature|GoogleAccessId|Signature|sig|sas|token)=",
    re.IGNORECASE,
)
_SIGNED_URL_PREFIXES = ("http://", "https://", "/v1/media/", "/v1/files/")


def is_signed_download_url(value: Any, *, key_hint: Optional[str] = None) -> bool:
    """Return True if `value` is an HTTP(S) or platform media/file URL carrying signature params."""
    del key_hint
    if not isinstance(value, str):
        return False
    cleaned = value.strip()
    if not cleaned.startswith(_SIGNED_URL_PREFIXES):
        return False
    return _SIGNED_URL_QUERY_RE.search(cleaned) is not None


def _redact_signed_urls_in_value(
    value: Any,
    *,
    placeholder: str,
    key_hint: Optional[str] = None,
) -> tuple[Any, int]:
    if isinstance(value, str):
        if is_signed_download_url(value, key_hint=key_hint):
            return placeholder, 1
        return value, 0
    if isinstance(value, Mapping):
        changed = 0
        new_dict: Optional[dict[Any, Any]] = None
        for k, v in value.items():
            redacted_v, count = _redact_signed_urls_in_value(
                v,
                placeholder=placeholder,
                key_hint=str(k).lower(),
            )
            if count > 0:
                if new_dict is None:
                    new_dict = dict(value)
                new_dict[k] = redacted_v
                changed += count
        return (new_dict if new_dict is not None else value), changed
    if isinstance(value, list):
        changed = 0
        new_list: Optional[list[Any]] = None
        for idx, item in enumerate(value):
            redacted_item, count = _redact_signed_urls_in_value(
                item,
                placeholder=placeholder,
                key_hint=key_hint,
            )
            if count > 0:
                if new_list is None:
                    new_list = list(value)
                new_list[idx] = redacted_item
                changed += count
        return (new_list if new_list is not None else value), changed
    if isinstance(value, tuple):
        items, count = _redact_signed_urls_in_value(
            list(value),
            placeholder=placeholder,
            key_hint=key_hint,
        )
        return (tuple(items) if count > 0 else value), count
    return value, 0


def redact_signed_urls_in_request(
    llm_request: LlmRequest,
    *,
    placeholder: str = REDACTED_SIGNED_URL_PLACEHOLDER,
) -> int:
    """Copy-on-write redact signed URLs in `llm_request.contents` without mutating `session.events`."""
    contents = getattr(llm_request, "contents", None)
    if not contents:
        return 0
    total = 0
    new_contents: Optional[list[types.Content]] = None
    for c_idx, content in enumerate(contents):
        parts = getattr(content, "parts", None)
        if not parts:
            continue
        new_parts: Optional[list[types.Part]] = None
        for p_idx, part in enumerate(parts):
            fr = getattr(part, "function_response", None)
            if fr is None or fr.response is None:
                continue
            redacted_resp, count = _redact_signed_urls_in_value(
                fr.response,
                placeholder=placeholder,
            )
            if count > 0:
                if new_parts is None:
                    new_parts = list(parts)
                new_fr = fr.model_copy(update={"response": redacted_resp})
                new_parts[p_idx] = part.model_copy(
                    update={"function_response": new_fr}
                )
                total += count
        if new_parts is not None:
            if new_contents is None:
                new_contents = list(contents)
            new_contents[c_idx] = content.model_copy(update={"parts": new_parts})
    if new_contents is not None:
        llm_request.contents = new_contents
    return total


class SignedUrlRedactionPlugin(BasePlugin):
    """ADK `BasePlugin` hiding credentialed/signed download URLs from the model's context."""

    def __init__(
        self,
        *,
        name: str = "signed_url_redaction_plugin",
        placeholder: str = REDACTED_SIGNED_URL_PLACEHOLDER,
    ) -> None:
        super().__init__(name=name)
        self._placeholder = str(placeholder or REDACTED_SIGNED_URL_PLACEHOLDER)

    async def before_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> Optional[LlmResponse]:
        del callback_context
        count = redact_signed_urls_in_request(
            llm_request,
            placeholder=self._placeholder,
        )
        if count > 0:
            logger.info(
                "SignedUrlRedactionPlugin hid %d signed URL(s) from model request copy",
                count,
            )
        return None


__all__ = [
    "DEFAULT_EXFIL_ALLOWED_HOSTS",
    "DEFAULT_EXFIL_SECRET_PATTERNS",
    "DEFAULT_PROTECTED_TOOL_SUBSTRINGS",
    "ExfilGuardPlugin",
    "FAILURE_STREAKS_KEY",
    "HALT_HANDOFF_DELIVERED_KEY",
    "HALT_REASON_STATE_KEY",
    "ITERATION_COUNT_KEY",
    "LAST_ERROR_STATE_KEY",
    "NO_PROGRESS_LAST_FINGERPRINT_KEY",
    "NO_PROGRESS_STREAK_KEY",
    "PRUNE_MARKER",
    "REDACTED_SIGNED_URL_PLACEHOLDER",
    "RuntimeGuardrailsPlugin",
    "SANDBOX_PERMISSION_GRANTS_STATE_KEY",
    "SandboxPermissionPlugin",
    "SignedUrlRedactionPlugin",
    "ToolOutputPruningPlugin",
    "apply_graceful_halt",
    "build_handoff_reminder",
    "evaluate_exfil_risk",
    "halt_content",
    "is_metadata_host",
    "is_signed_download_url",
    "redact_signed_urls_in_request",
    "targets_metadata",
]
