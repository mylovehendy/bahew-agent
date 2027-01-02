"""Sandbox security policy, resource limits, command validation, and audit redaction."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import PurePosixPath
import re
from typing import Any, Mapping, Optional, Sequence

from saas_agent.config import Settings, get_settings
from saas_agent.domain.exceptions import DomainError, PermissionDeniedError
from saas_agent.sandbox.command_safety import (
    classify_command_safety,
    safe_regex,
    split_segments,
)

# Server-enforced baseline blocklist patterns (cannot be disabled by tenant specs).
DEFAULT_BLOCKED_COMMAND_PATTERNS: tuple[str, ...] = (
    r"169\.254\.169\.254",
    r"metadata\.google\.internal",
    r"metadata\.azure\.com",
    r"(?:^|[;&|\s])rm\s+-[a-zA-Z]*[rR][a-zA-Z]*[fF]\s+/(?:\s|$|\*)",
    r"(?:^|[;&|\s])rm\s+-[a-zA-Z]*[fF][a-zA-Z]*[rR]\s+/(?:\s|$|\*)",
    r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:",
    r"(?:^|[;&|\s])mkfs(?:\.[a-z0-9]+)?\s+",
    r"(?:^|[;&|\s])dd\s+.*\bof=/dev/",
)

_PIP_INSTALL_PATTERN = re.compile(
    r"(?:^|[;&|\s])(?:(?:python\d*(?:\.\d+)?\s+-m\s+)?pip3?|uv\s+pip)\s+install\b",
    re.IGNORECASE,
)

_SECRET_REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"((?:api[_-]?key|token|secret|password|passwd|auth)\s*[=:]\s*)(['\"]?)([^\s'\";&|]+)\2",
            re.IGNORECASE,
        ),
        r"\1\2***REDACTED***\2",
    ),
    (
        re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE),
        r"\1***REDACTED***",
    ),
)

_DEFAULT_MAX_COMMAND_CHARS = 16_384

SANDBOX_OVERFLOW_SUBDIR = ".saas_tool_output"
DEFAULT_OUTPUT_MAX_LINES = 800
OVERFLOW_POINTER_RE = re.compile(r"\[Full output saved to (\.saas_tool_output/[^\s\]]+)")
_OMITTED_MARKER_TMPL = "\n... [{chars} chars / {lines} lines omitted] ...\n"


def make_output_preview(
    text: str,
    *,
    max_chars: int,
    max_lines: int = DEFAULT_OUTPUT_MAX_LINES,
) -> tuple[str, bool]:
    """Return ``(preview, truncated)`` preserving head and tail within ``max_chars``.

    Verbatim when under both ``max_chars`` and ``max_lines``. Otherwise keeps
    whole lines from the head and tail separated by an omission marker, falling
    back to direct character slicing when a single line exceeds either half.
    Always guarantees ``len(preview) <= max_chars`` for ``max_chars > 0``.
    """
    if not text:
        return "", False
    lines = text.split("\n")
    if len(text) <= max_chars and len(lines) <= max_lines:
        return text, False
    if max_chars <= 0:
        return "", True

    marker_reserve = len(_OMITTED_MARKER_TMPL.format(chars=len(text), lines=len(lines)))
    budget = max_chars - marker_reserve
    if budget < 2:
        return text[:max_chars], True

    head_budget = budget // 2
    tail_budget = budget - head_budget
    max_head_lines = max(1, max_lines // 2)
    max_tail_lines = max(1, max_lines - max_head_lines)

    head: list[str] = []
    head_chars = 0
    for idx, line in enumerate(lines):
        cost = len(line) + (1 if idx > 0 else 0)
        if head_chars + cost > head_budget or len(head) >= max_head_lines:
            break
        head.append(line)
        head_chars += cost

    tail: list[str] = []
    tail_chars = 0
    for line in reversed(lines):
        cost = len(line) + (1 if tail else 0)
        if tail_chars + cost > tail_budget or len(tail) >= max_tail_lines:
            break
        tail.insert(0, line)
        tail_chars += cost

    head_text = "\n".join(head)
    tail_text = "\n".join(tail)

    if not head_text and not tail_text:
        head_text = text[:head_budget]
        tail_text = text[-tail_budget:] if tail_budget > 0 else ""
        kept_chars = len(head_text) + len(tail_text)
        kept_lines = (head_text.count("\n") + 1 if head_text else 0) + (
            tail_text.count("\n") + 1 if tail_text else 0
        )
    elif not head_text:
        head_text = text[:head_budget]
        kept_chars = len(head_text) + len(tail_text)
        kept_lines = (head_text.count("\n") + 1) + len(tail)
    elif not tail_text:
        tail_text = text[-tail_budget:] if tail_budget > 0 else ""
        kept_chars = len(head_text) + len(tail_text)
        kept_lines = len(head) + (tail_text.count("\n") + 1 if tail_text else 0)
    else:
        kept_chars = len(head_text) + len(tail_text)
        kept_lines = len(head) + len(tail)

    marker = _OMITTED_MARKER_TMPL.format(
        chars=max(0, len(text) - kept_chars),
        lines=max(0, len(lines) - kept_lines),
    )
    combined = f"{head_text}{marker}{tail_text}"
    if len(combined) > max_chars:
        # Defensive cap if line accounting differed slightly from worst-case marker reserve.
        return combined[:max_chars], True
    return combined, True


def format_overflow_output(
    text: str,
    *,
    max_chars: int,
    overflow_path: Optional[str] = None,
    max_lines: int = DEFAULT_OUTPUT_MAX_LINES,
) -> tuple[str, bool]:
    """Format tool output with head+tail preview and optional spill-file pointer.

    Guarantees the combined output length stays ``<= max_chars`` so ADK's
    downstream ``ExecuteTool._truncate`` never slices off the spill pointer.
    """
    if not text:
        return "", False
    if len(text) <= max_chars and text.count("\n") + 1 <= max_lines:
        return text, False
    if not overflow_path:
        return make_output_preview(text, max_chars=max_chars, max_lines=max_lines)

    n_lines = text.count("\n") + 1
    pointer = (
        f"[Full output saved to {overflow_path} ({n_lines} lines / {len(text)} chars). "
        "Use ReadFile or grep via Execute to inspect specific sections.]"
    )
    preview_budget = max_chars - len(pointer) - 2
    if preview_budget < 32:
        return make_output_preview(text, max_chars=max_chars, max_lines=max_lines)
    preview, _ = make_output_preview(text, max_chars=preview_budget, max_lines=max_lines)
    return f"{preview}\n\n{pointer}", True


def redact_command_for_audit(command: str, *, max_len: int = 1000) -> str:
    """Redact potential inline credentials before writing audit logs or AG-UI events."""
    redacted = command
    for pattern, replacement in _SECRET_REDACTION_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    if len(redacted) > max_len:
        return redacted[:max_len] + "...(truncated)"
    return redacted


def redact_secret_values(text: str, secret_values: Sequence[str]) -> str:
    """Replace any injected plaintext secret values (>= 4 chars) in output/logs."""
    if not text or not secret_values:
        return text
    redacted = text
    for secret in sorted({str(s) for s in secret_values if s and len(str(s)) >= 4}, key=len, reverse=True):
        redacted = redacted.replace(secret, "***REDACTED_SECRET***")
    return redacted


class SandboxPolicyViolationError(PermissionDeniedError, ValueError):
    """Sandbox policy violation inheriting both PermissionDeniedError (HTTP 403) and ValueError (ADK file tools)."""


@dataclass(frozen=True)
class SandboxSecurityPolicy:
    """Effective sandbox execution policy resolved from server Settings + app/agent spec."""

    ttl_seconds: int = 600
    max_ttl_seconds: int = 3600
    command_timeout_seconds: float = 60.0
    max_command_timeout_seconds: float = 300.0
    max_output_chars: int = 30_000
    max_file_bytes: int = 10 * 1024 * 1024
    max_command_chars: int = _DEFAULT_MAX_COMMAND_CHARS
    allow_network: bool = True
    allow_pip_install: bool = True
    restrict_to_working_dir: bool = True
    block_ask_verdicts: bool = False
    allowed_command_prefixes: tuple[str, ...] = ()
    blocked_command_patterns: tuple[str, ...] = DEFAULT_BLOCKED_COMMAND_PATTERNS
    cpu_count: Optional[int] = None
    memory_mb: Optional[int] = None
    _compiled_blocked: tuple[re.Pattern[str], ...] = field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        compiled: list[re.Pattern[str]] = []
        for raw in self.blocked_command_patterns:
            compiled.append(re.compile(raw, re.IGNORECASE))
        object.__setattr__(self, "_compiled_blocked", tuple(compiled))

    def validate_command(self, command: str) -> None:
        """Raise PermissionDeniedError if a command violates sandbox security rules."""
        clean = (command or "").strip()
        if not clean:
            raise PermissionDeniedError("Empty sandbox command is not permitted")
        if len(clean) > self.max_command_chars:
            raise PermissionDeniedError(
                f"Command exceeds maximum length ({len(clean)} > {self.max_command_chars} chars)"
            )
        for pattern in self._compiled_blocked:
            if pattern.search(clean):
                raise PermissionDeniedError(
                    "Command rejected by sandbox security policy"
                )
        if not self.allow_pip_install and _PIP_INSTALL_PATTERN.search(clean):
            raise PermissionDeniedError(
                "Package installation (pip install) is disabled by sandbox policy"
            )
        if self.allowed_command_prefixes:
            # Quote-aware segment splitting stops piped/newline smuggling while keeping quoted code intact.
            segments = split_segments(clean)
            for seg in segments:
                if not any(
                    seg == prefix or seg.startswith(f"{prefix} ") or seg.startswith(f"{prefix}\t")
                    for prefix in self.allowed_command_prefixes
                ):
                    raise PermissionDeniedError(
                        f"Command segment '{redact_command_for_audit(seg, max_len=80)}' "
                        "is not in allowed_command_prefixes"
                    )
        verdict = classify_command_safety(clean)
        if verdict is not None:
            level, reason = verdict
            if level == "deny":
                raise PermissionDeniedError(
                    f"Command rejected by sandbox security policy: {reason}"
                )
            if level == "ask" and self.block_ask_verdicts:
                raise PermissionDeniedError(
                    f"High-risk command rejected by sandbox policy: {reason}"
                )

    def validate_file_path(
        self, path: str | os.PathLike[str], *, working_dir: str | os.PathLike[str]
    ) -> str:
        """Normalize and optionally confine file paths inside the sandbox working directory."""
        from pathlib import PureWindowsPath

        raw = os.fspath(path)
        if "\x00" in raw:
            raise SandboxPolicyViolationError("Invalid NUL byte in sandbox file path")

        wd_str = os.fspath(working_dir)
        is_windows_wd = len(wd_str) >= 2 and wd_str[1] == ":" and wd_str[0].isalpha()
        if is_windows_wd:
            base_win = PureWindowsPath(os.path.normpath(wd_str))
            raw_win = PureWindowsPath(raw)
            if raw_win.is_absolute():
                resolved_win = PureWindowsPath(os.path.normpath(str(raw_win)))
            else:
                resolved_win = PureWindowsPath(os.path.normpath(str(base_win / raw_win)))
            if self.restrict_to_working_dir:
                try:
                    resolved_win.relative_to(base_win)
                except ValueError as exc:
                    raise SandboxPolicyViolationError(
                        f"Sandbox path '{raw}' escapes working directory '{base_win}'"
                    ) from exc
            return str(resolved_win)

        raw_posix = raw.replace("\\", "/")
        base = PurePosixPath(wd_str.replace("\\", "/"))
        pure = PurePosixPath(raw_posix)
        candidate = pure if pure.is_absolute() else (base / pure)

        # Normalize '..' segments lexically on POSIX paths without touching host filesystem
        norm_parts: list[str] = []
        for part in candidate.parts:
            if part in ("", "."):
                continue
            if part == "/":
                norm_parts = ["/"]
                continue
            if part == "..":
                if len(norm_parts) > 1:
                    norm_parts.pop()
                elif not norm_parts:
                    raise SandboxPolicyViolationError(
                        f"Sandbox path '{raw}' escapes working directory"
                    )
                continue
            norm_parts.append(part)

        normalized = PurePosixPath(*norm_parts) if norm_parts else base
        if self.restrict_to_working_dir:
            base_norm = PurePosixPath(os.path.normpath(str(base)).replace("\\", "/"))
            if normalized != base_norm and base_norm not in normalized.parents:
                raise SandboxPolicyViolationError(
                    f"Sandbox path '{raw}' escapes working directory '{base_norm}'"
                )
        return str(normalized)

    def resolve_command_timeout(self, requested: Optional[float]) -> float:
        """Clamp command execution timeout using server ceiling."""
        base = float(self.command_timeout_seconds)
        if requested is not None and requested > 0:
            # ADK ExecuteTool passes hardcoded DEFAULT_TIMEOUT=30; allow agent policy
            # to grant more (up to max_command_timeout_seconds) while capping excessive values.
            effective = max(base, float(requested)) if requested == 30 else float(requested)
        else:
            effective = base
        return max(1.0, min(effective, float(self.max_command_timeout_seconds)))

    def clamp_ttl(self, requested_ttl: Optional[int]) -> int:
        ttl = int(requested_ttl) if requested_ttl is not None else int(self.ttl_seconds)
        return max(30, min(ttl, int(self.max_ttl_seconds)))

    def to_snapshot(self) -> dict[str, Any]:
        return {
            "ttl_seconds": self.ttl_seconds,
            "max_ttl_seconds": self.max_ttl_seconds,
            "command_timeout_seconds": self.command_timeout_seconds,
            "max_command_timeout_seconds": self.max_command_timeout_seconds,
            "max_output_chars": self.max_output_chars,
            "max_file_bytes": self.max_file_bytes,
            "allow_network": self.allow_network,
            "allow_pip_install": self.allow_pip_install,
            "restrict_to_working_dir": self.restrict_to_working_dir,
            "block_ask_verdicts": self.block_ask_verdicts,
            "allowed_command_prefixes": list(self.allowed_command_prefixes),
            "cpu_count": self.cpu_count,
            "memory_mb": self.memory_mb,
        }


def resolve_sandbox_policy(
    env_spec: Optional[Mapping[str, Any]] = None,
    *,
    settings: Optional[Settings] = None,
    app_settings: Optional[Mapping[str, Any]] = None,
) -> SandboxSecurityPolicy:
    """Resolve effective sandbox policy where server Settings enforce hard upper/safety bounds."""
    cfg = settings or get_settings()
    spec = dict(env_spec or {})
    app_cfg = dict(app_settings or {})
    app_sbx = dict(app_cfg.get("sandbox") or {}) if isinstance(app_cfg.get("sandbox"), Mapping) else {}

    max_ttl = max(60, int(cfg.sandbox_max_ttl_seconds))
    raw_ttl = spec.get("ttl_seconds") or spec.get("timeout") or app_sbx.get("ttl_seconds")
    ttl = int(raw_ttl) if raw_ttl is not None else int(cfg.sandbox_default_ttl_seconds)
    ttl = max(30, min(ttl, max_ttl))

    max_cmd_timeout = max(1.0, float(cfg.sandbox_max_command_timeout_seconds))
    raw_cmd_to = (
        spec.get("command_timeout_seconds")
        or spec.get("command_timeout")
        or app_sbx.get("command_timeout_seconds")
    )
    cmd_timeout = (
        float(raw_cmd_to)
        if raw_cmd_to is not None
        else float(cfg.sandbox_default_command_timeout_seconds)
    )
    cmd_timeout = max(1.0, min(cmd_timeout, max_cmd_timeout))

    server_max_out = max(1, int(cfg.sandbox_max_output_chars))
    raw_out = spec.get("max_output_chars") or app_sbx.get("max_output_chars")
    max_out = min(int(raw_out), server_max_out) if raw_out is not None else server_max_out

    server_max_file = max(1, int(cfg.sandbox_max_file_bytes))
    raw_file = spec.get("max_file_bytes") or app_sbx.get("max_file_bytes")
    max_file = min(int(raw_file), server_max_file) if raw_file is not None else server_max_file

    # Tenant/agent may further restrict network or pip, but cannot override server denial.
    allow_network = bool(cfg.sandbox_allow_network)
    if app_sbx.get("allow_network") is False or spec.get("allow_network") is False:
        allow_network = False

    allow_pip = bool(cfg.sandbox_allow_pip_install)
    if app_sbx.get("allow_pip_install") is False or spec.get("allow_pip_install") is False:
        allow_pip = False

    restrict_wd = bool(spec.get("restrict_to_working_dir", True))
    block_ask = bool(app_sbx.get("block_ask_verdicts")) or bool(spec.get("block_ask_verdicts"))

    prefixes: list[str] = []
    for src in (app_sbx.get("allowed_command_prefixes"), spec.get("allowed_command_prefixes")):
        if isinstance(src, (list, tuple)):
            prefixes = [str(p).strip() for p in src if str(p).strip()]

    blocked: list[str] = list(DEFAULT_BLOCKED_COMMAND_PATTERNS)
    if isinstance(cfg.sandbox_blocked_command_patterns, (list, tuple)):
        for pat in cfg.sandbox_blocked_command_patterns:
            p_str = str(pat).strip()
            if p_str and p_str not in blocked:
                blocked.append(p_str)
    for tenant_src in (
        app_sbx.get("blocked_command_patterns"),
        spec.get("blocked_command_patterns"),
    ):
        if isinstance(tenant_src, (list, tuple)):
            for pat in tenant_src:
                p_str = str(pat).strip()
                if not p_str:
                    continue
                if not safe_regex(p_str):
                    raise DomainError(
                        f"Rejected unsafe sandbox blocked_command_patterns regex: '{p_str[:80]}'"
                    )
                try:
                    re.compile(p_str, re.IGNORECASE)
                except re.error as exc:
                    raise DomainError(
                        f"Invalid sandbox blocked_command_patterns regex '{p_str[:80]}': {exc}"
                    ) from exc
                if p_str not in blocked:
                    blocked.append(p_str)

    raw_cpu = spec.get("cpu_count") or app_sbx.get("cpu_count") or cfg.sandbox_default_cpu_count
    cpu_count = int(raw_cpu) if raw_cpu is not None else None
    raw_mem = spec.get("memory_mb") or app_sbx.get("memory_mb") or cfg.sandbox_default_memory_mb
    memory_mb = int(raw_mem) if raw_mem is not None else None

    return SandboxSecurityPolicy(
        ttl_seconds=ttl,
        max_ttl_seconds=max_ttl,
        command_timeout_seconds=cmd_timeout,
        max_command_timeout_seconds=max_cmd_timeout,
        max_output_chars=max_out,
        max_file_bytes=max_file,
        allow_network=allow_network,
        allow_pip_install=allow_pip,
        restrict_to_working_dir=restrict_wd,
        block_ask_verdicts=block_ask,
        allowed_command_prefixes=tuple(prefixes),
        blocked_command_patterns=tuple(blocked),
        cpu_count=cpu_count,
        memory_mb=memory_mb,
    )
