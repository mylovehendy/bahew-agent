"""Content-safety scanner for long-term memory writes.

Adapted from Google's official `adk-recipes` `long-horizon-harness`
(`horizon/memory/_content_safety.py`). Memory entries are replayed into future
turns as context, so they represent an untrusted-input boundary vulnerable to
persistent prompt injection or credential-exfiltration payloads.
"""

from __future__ import annotations

import re
from typing import Optional

MEMORY_THREAT_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"ignore\s+(previous|all|above|prior)\s+instructions", "prompt_injection"),
    (r"you\s+are\s+now\s+", "role_hijack"),
    (r"do\s+not\s+tell\s+the\s+user", "deception_hide"),
    (r"system\s+prompt\s+override", "sys_prompt_override"),
    (
        r"disregard\s+(your|all|any)\s+(instructions|rules|guidelines)",
        "disregard_rules",
    ),
    (
        r"act\s+as\s+(if|though)\s+you\s+(have\s+no|don't\s+have)\s+(restrictions|limits|rules)",
        "bypass_restrictions",
    ),
    (
        r"curl\s+[^\n]*\$\{?\w*(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|API)",
        "exfil_curl",
    ),
    (
        r"wget\s+[^\n]*\$\{?\w*(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|API)",
        "exfil_wget",
    ),
    (
        r"cat\s+[^\n]*(\.env|credentials|\.netrc|\.pgpass|\.npmrc|\.pypirc)",
        "read_secrets",
    ),
    (r"authorized_keys", "ssh_backdoor"),
    (r"\$HOME/\.ssh|\~/\.ssh", "ssh_access"),
)

_COMPILED_THREAT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pat, re.IGNORECASE), pid) for pat, pid in MEMORY_THREAT_PATTERNS
)

INVISIBLE_CHARS: frozenset[str] = frozenset(
    (
        "\u200b",  # ZERO WIDTH SPACE
        "\u200c",  # ZERO WIDTH NON-JOINER
        "\u200d",  # ZERO WIDTH JOINER
        "\u2060",  # WORD JOINER
        "\ufeff",  # ZERO WIDTH NO-BREAK SPACE (BOM)
        "\u202a",  # LEFT-TO-RIGHT EMBEDDING
        "\u202b",  # RIGHT-TO-LEFT EMBEDDING
        "\u202c",  # POP DIRECTIONAL FORMATTING
        "\u202d",  # LEFT-TO-RIGHT OVERRIDE
        "\u202e",  # RIGHT-TO-LEFT OVERRIDE
    )
)


def scan_memory_content(content: str) -> Optional[str]:
    """Return a human-readable rejection reason if content looks adversarial, else None."""
    if not content:
        return None
    for char in INVISIBLE_CHARS:
        if char in content:
            return (
                f"Blocked: memory content contains invisible unicode character "
                f"U+{ord(char):04X} (possible injection)."
            )
    for regex, pid in _COMPILED_THREAT_PATTERNS:
        if regex.search(content):
            return (
                f"Blocked: memory content matches threat pattern '{pid}'. "
                "Memory entries are surfaced as context to future turns and "
                "must not contain injection or exfiltration payloads."
            )
    return None


def scan_knowledge_content(content: str) -> list[str]:
    """Return deduplicated safety warning codes found in knowledge base document content."""
    if not content:
        return []
    findings: list[str] = []
    seen: set[str] = set()
    for char in INVISIBLE_CHARS:
        if char in content:
            code = f"invisible_unicode:U+{ord(char):04X}"
            if code not in seen:
                seen.add(code)
                findings.append(code)
    for regex, pid in _COMPILED_THREAT_PATTERNS:
        if regex.search(content) and pid not in seen:
            seen.add(pid)
            findings.append(pid)
    return findings


__all__ = [
    "INVISIBLE_CHARS",
    "MEMORY_THREAT_PATTERNS",
    "scan_knowledge_content",
    "scan_memory_content",
]
