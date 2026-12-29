"""Argv-structural shell command classifier and tenant regex ReDoS guard.

Adapted from Google's official `adk-recipes` `long-horizon-harness`
(`horizon/guardrails/command_safety.py`, `command_classify.py`, `_regex_safety.py`).
Uses Python standard library only (`os.path`, `re`, `shlex`).
"""

from __future__ import annotations

import os.path
import re
import shlex
from typing import Optional

# ---------------------------------------------------------------------------
# ReDoS heuristic guard for tenant-authored regex patterns
# ---------------------------------------------------------------------------
_MAX_REGEX_LEN = 1000
_NESTED_QUANTIFIER = re.compile(r"\([^)]*[+*][^)]*\)\s*[+*{]")


def safe_regex(pattern: str) -> bool:
    """Return False if a tenant-authored regex is oversized or shows nested quantifiers."""
    if not isinstance(pattern, str) or len(pattern) > _MAX_REGEX_LEN:
        return False
    return _NESTED_QUANTIFIER.search(pattern) is None


# ---------------------------------------------------------------------------
# Quote-aware shell wrapper & segment helpers
# ---------------------------------------------------------------------------
_WRAPPER_RE = re.compile(
    r"""^(?:bash|sh|zsh)\s+-c\s+(['"])(.*)\1\s*$""", re.DOTALL
)
_SHELL_C_FLAG = re.compile(r"^-[a-z]*c[a-z]*$")

_CONTROL_OPS = frozenset({"|", "||", "&&", ";", "&"})
_PIPE_OPS = frozenset({"|", "||"})

_LAUNCHERS = frozenset(
    {
        "command",
        "nice",
        "nohup",
        "stdbuf",
        "setsid",
        "ionice",
        "xargs",
        "timeout",
    }
)
_LAUNCHER_VALUE_FLAGS: dict[str, set[str]] = {
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n", "-p", "-P", "-u", "--class", "--classdata", "--pid"},
    "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "xargs": {
        "-I",
        "-i",
        "-d",
        "--delimiter",
        "-E",
        "-e",
        "--eof",
        "-n",
        "--max-args",
        "-L",
        "-l",
        "--max-lines",
        "-P",
        "--max-procs",
        "-s",
        "--max-chars",
        "--replace",
    },
}

_DANGEROUS_RM_TARGETS = frozenset(
    {
        "/",
        "~",
        "$HOME",
        "/etc",
        "/usr",
        "/bin",
        "/sbin",
        "/lib",
        "/lib64",
        "/boot",
        "/sys",
        "/proc",
        "/dev",
        "/var",
        "/root",
        "/home",
        "/Users",
    }
)
_HOME_CONTAINERS = ("/home", "/Users")
_DANGEROUS_RM_PREFIXES = (
    "/etc",
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib64",
    "/boot",
    "/sys",
    "/proc",
    "/dev",
    "/var",
    "/root",
)
_FIND_DESTRUCTIVE = frozenset(
    {
        "-delete",
        "-exec",
        "-execdir",
        "-ok",
        "-okdir",
        "-fls",
        "-fprint",
        "-fprint0",
    }
)
_PIPE_INTERPRETERS = frozenset(
    {"sh", "bash", "zsh", "python", "python3", "perl", "ruby", "node", "php"}
)
_CLOUD_DELETE: dict[str, frozenset[str]] = {
    "bq": frozenset({"rm"}),
    "gcloud": frozenset({"delete", "rm"}),
    "gsutil": frozenset({"rm"}),
    "kubectl": frozenset({"delete"}),
    "terraform": frozenset({"destroy"}),
    "docker": frozenset({"rm", "rmi", "prune"}),
    "gws": frozenset({"delete"}),
}
_GIT_VALUE_FLAGS = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix"}
)
_GIT_GATED_SUBCOMMANDS = frozenset(
    {"push", "reset", "clean", "filter-branch", "filter-repo"}
)


def strip_wrapper(command: str) -> str:
    """Unwrap a single `bash -c '...'` / `sh -c "..."` / `zsh -c '...'` wrapper."""
    m = _WRAPPER_RE.match(command.strip())
    return m.group(2).strip() if m else command.strip()


def split_segments(command: str) -> list[str]:
    """Split on top-level `&&` / `||` / `|` / `;` / bare `&` / newline (quote-aware)."""
    parts: list[str] = []
    buf: list[str] = []
    in_single = in_double = False
    i, n = 0, len(command)

    def flush() -> None:
        seg = "".join(buf).strip()
        if seg:
            parts.append(seg)
        buf.clear()

    while i < n:
        ch = command[i]
        if in_single:
            buf.append(ch)
            in_single = ch != "'"
            i += 1
        elif in_double:
            if ch == "\\" and i + 1 < n:
                buf.append(ch + command[i + 1])
                i += 2
            else:
                buf.append(ch)
                in_double = ch != '"'
                i += 1
        elif ch == "\\" and i + 1 < n:
            buf.append(ch + command[i + 1])
            i += 2
        elif ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
        elif ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
        elif ch in ";\n":
            flush()
            i += 1
        elif ch == "&":
            prev, nxt = command[i - 1 : i], command[i + 1 : i + 2]
            if nxt == "&":
                flush()
                i += 2
            elif prev not in ("<", ">", "&") and nxt not in ("<", ">", "&"):
                flush()
                i += 1
            else:
                buf.append(ch)
                i += 1
        elif ch == "|":
            flush()
            i += 2 if command[i + 1 : i + 2] == "|" else 1
        else:
            buf.append(ch)
            i += 1
    flush()
    return parts


def has_command_substitution(segment: str) -> bool:
    """Return True if segment contains `$(...)`, backticks, `<()`/`>()`, or unbalanced quotes."""
    i, n = 0, len(segment)
    in_single = in_double = False
    while i < n:
        ch = segment[i]
        if in_single:
            in_single = ch != "'"
            i += 1
        elif ch == "\\" and i + 1 < n:
            i += 2
        elif in_double:
            if ch == "`" or segment[i : i + 2] == "$(":
                return True
            in_double = ch != '"'
            i += 1
        elif segment[i : i + 2] == "$'":
            i += 2
            while i < n and segment[i] != "'":
                i += 2 if segment[i] == "\\" else 1
            if i >= n:
                return True
            i += 1
        elif ch == "'":
            in_single = True
            i += 1
        elif ch == '"':
            in_double = True
            i += 1
        elif ch == "`" or segment[i : i + 2] in ("$(", "<(", ">("):
            return True
        else:
            i += 1
    return in_single or in_double


def lex(command: str) -> Optional[list[str]]:
    """Tokenize a shell command with POSIX quoting and operator awareness."""
    try:
        lx = shlex.shlex(command, posix=True, punctuation_chars=True)
        lx.whitespace_split = True
        return list(lx)
    except ValueError:
        return None


def _split_tokens(tokens: list[str]) -> list[tuple[list[str], bool]]:
    out: list[tuple[list[str], bool]] = []
    cur: list[str] = []
    cur_is_pipe_target = False
    for tok in tokens:
        if tok in _CONTROL_OPS:
            if cur:
                out.append((cur, cur_is_pipe_target))
                cur = []
            cur_is_pipe_target = tok in _PIPE_OPS
            continue
        cur.append(tok)
    if cur:
        out.append((cur, cur_is_pipe_target))
    return out


def _segments_with_pipe(command: str) -> list[tuple[list[str], bool]]:
    inner = strip_wrapper(command)
    toks = lex(inner)
    if toks is None:
        segs: list[tuple[list[str], bool]] = []
        for seg in split_segments(inner) or [inner]:
            try:
                segs.append((shlex.split(seg), False))
            except ValueError:
                continue
        return segs
    if len(toks) >= 3 and os.path.basename(toks[0]) in {"bash", "sh", "zsh"}:
        ci = next(
            (j for j, t in enumerate(toks) if _SHELL_C_FLAG.match(t)),
            None,
        )
        if ci is not None and ci + 1 < len(toks):
            return _segments_with_pipe(toks[ci + 1])
    return _split_tokens(toks)


def segments(command: str) -> list[list[str]]:
    """Return per-segment argv lists, unwrapping `bash -c` / `-lc` shells recursively."""
    return [argv for argv, _ in _segments_with_pipe(command)]


def _effective(argv: list[str]) -> tuple[list[str], bool]:
    """Strip env assignments and unwrap sudo/doas/env/transparent launchers."""
    i, escalated = 0, False
    while i < len(argv):
        tok = argv[i]
        if (
            "=" in tok
            and not tok.startswith("-")
            and "/" not in tok.split("=", 1)[0]
        ):
            i += 1
            continue
        base = os.path.basename(tok)
        if base in {"sudo", "doas"}:
            escalated = True
            i += 1
            while i < len(argv) and argv[i].startswith("-"):
                i += 1
            continue
        if base == "env":
            i += 1
            continue
        if base in _LAUNCHERS:
            i += 1
            value_flags = _LAUNCHER_VALUE_FLAGS.get(base, set())
            while i < len(argv):
                cur = argv[i]
                if cur.startswith("-"):
                    if "=" in cur:
                        i += 1
                    elif cur in value_flags:
                        i += 2
                    else:
                        i += 1
                elif cur.lstrip("+-").isdigit():
                    i += 1
                else:
                    break
            continue
        break
    return argv[i:], escalated


def _is_user_home_root(target: str) -> bool:
    parts = target.split("/")
    return (
        len(parts) == 3
        and f"/{parts[1]}" in _HOME_CONTAINERS
        and bool(parts[2])
    )


def _dangerous_target(target: str) -> bool:
    trimmed = target.rstrip("/*")
    if (
        target == "/*"
        or target in _DANGEROUS_RM_TARGETS
        or trimmed in _DANGEROUS_RM_TARGETS
        or _is_user_home_root(trimmed)
    ):
        return True
    return any(
        target == p or target.startswith(p + "/") for p in _DANGEROUS_RM_PREFIXES
    )


def _rm_verdict(argv: list[str]) -> Optional[tuple[str, str]]:
    short_flags = [
        t[1:] for t in argv[1:] if t.startswith("-") and not t.startswith("--")
    ]
    has_r = "--recursive" in argv or any("r" in f.lower() for f in short_flags)
    has_f = "--force" in argv or any("f" in f.lower() for f in short_flags)
    if not (has_r and has_f):
        return None
    targets = [t for t in argv[1:] if not t.startswith("-")]
    if any(_dangerous_target(t) for t in targets):
        return ("deny", "recursive force-delete of a system/home root")
    if any(t in {".", "./", "..", "../", "*"} for t in targets):
        return (
            "ask",
            "recursive force-delete of the working directory or a glob",
        )
    return None


def _git_positionals(argv: list[str]) -> list[str]:
    out: list[str] = []
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok in _GIT_VALUE_FLAGS:
            i += 2
        elif tok.startswith("-"):
            i += 1
        else:
            out.append(tok)
            i += 1
    return out


def _git_verdict(argv: list[str]) -> Optional[tuple[str, str]]:
    positionals = _git_positionals(argv)
    sub = next((t for t in positionals if t in _GIT_GATED_SUBCOMMANDS), None)
    if sub is None:
        return None
    flags = [t for t in argv[1:] if t.startswith("-")]
    if sub == "push":
        if any(
            f in {"-f", "--force"} or f.startswith("--force-with-lease")
            for f in flags
        ):
            return ("ask", "git force-push rewrites remote history")
        if any(f in {"--delete", "-d", "--mirror"} for f in flags):
            return ("ask", "git push deletes or mirrors a remote ref")
        if any(p.startswith("+") for p in positionals):
            return (
                "ask",
                "git force-push via +refspec rewrites remote history",
            )
        return None
    if sub == "reset" and "--hard" in flags:
        return ("ask", "git reset --hard discards changes")
    if sub == "clean":
        short = [f[1:] for f in flags if not f.startswith("--")]
        if "--force" in flags or any("f" in s for s in short):
            return ("ask", "git clean deletes untracked files")
        return None
    if sub in {"filter-branch", "filter-repo"}:
        return ("ask", "git history rewrite")
    return None


def _segment_verdict(
    argv: list[str],
    *,
    is_pipe_target: bool,
) -> Optional[tuple[str, str]]:
    if not argv:
        return None
    eff, escalated = _effective(argv)
    if not eff:
        return None
    binary = os.path.basename(eff[0])
    if is_pipe_target and binary in _PIPE_INTERPRETERS:
        return ("ask", "piping into an interpreter")
    if binary == "rm":
        v = _rm_verdict(eff)
        if v is not None:
            return v
    if binary == "find" and any(t in _FIND_DESTRUCTIVE for t in eff[1:]):
        return ("ask", "find with a side-effecting action")
    if binary == "git":
        v = _git_verdict(eff)
        if v is not None:
            return v
    if binary in {"chmod", "chown"}:
        short_flags = [
            t[1:]
            for t in eff[1:]
            if t.startswith("-") and not t.startswith("--")
        ]
        recursive = "--recursive" in eff[1:] or any(
            "r" in f.lower() for f in short_flags
        )
        targets = [t for t in eff[1:] if not t.startswith("-")]
        if recursive and any(_dangerous_target(t) for t in targets):
            return ("ask", f"recursive {binary} on a system/home root")
    if binary == "mv":
        targets = [t for t in eff[1:] if not t.startswith("-")]
        if any(t == "/dev/null" or t.startswith("/dev/null/") for t in targets):
            return ("ask", "mv into /dev/null destroys data")
    delete_verbs = _CLOUD_DELETE.get(binary)
    if delete_verbs is not None and any(
        t in delete_verbs for t in eff[1:] if not t.startswith("-")
    ):
        return ("ask", f"{binary} destructive delete")
    if binary in {"sudo", "su"}:
        return ("ask", f"privilege escalation via {binary}")
    if escalated:
        return ("ask", "privilege escalation")
    return None


def classify_command_safety(command: str) -> Optional[tuple[str, str]]:
    """Return strongest verdict across shell segments: `('deny', reason)`, `('ask', reason)`, or `None`."""
    if lex(strip_wrapper(command)) is None and not segments(command):
        return ("ask", "command could not be parsed")
    segs = _segments_with_pipe(command)
    if not segs:
        return ("ask", "command could not be parsed")
    verdict: Optional[tuple[str, str]] = None
    for argv, is_pipe_target in segs:
        v = _segment_verdict(argv, is_pipe_target=is_pipe_target)
        if v is None:
            continue
        if v[0] == "deny":
            return v
        verdict = v
    return verdict


_SKIP_PREFIX_WRAPPERS = frozenset({"env", "command", "nice", "nohup"})
_BARE_WORD_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._+-]*$")


def significant_tokens(segment: str) -> list[str]:
    """Return binary + positional tokens past leading assignments/wrappers.

    Skips self-contained ``--flag=value`` tokens and stops at the first bare
    flag (``-n``, ``--context``) so a flag's value cannot impersonate a
    subcommand. Never unwraps ``sudo``/``doas`` so escalated forms stay distinct.
    """
    tokens = segment.split()
    i = 0
    while i < len(tokens) and (
        "=" in tokens[i] or tokens[i] in _SKIP_PREFIX_WRAPPERS
    ):
        i += 1
    positional: list[str] = []
    for token in tokens[i:]:
        if token.startswith("-"):
            if "=" in token:
                continue
            break
        positional.append(token)
    return positional


def derive_command_prefix(segment: str) -> str:
    """Derive a safe auto-scope prefix (binary + optional bare subcommand)."""
    positional = significant_tokens(segment)
    if not positional:
        return segment.strip()
    binary = positional[0]
    nxt = positional[1] if len(positional) > 1 else None
    if (
        "/" not in binary
        and _BARE_WORD_RE.match(binary)
        and nxt is not None
        and _BARE_WORD_RE.match(nxt)
    ):
        return f"{binary} {nxt}"
    return binary


def matches_command_prefix(segment: str, prefix: str) -> bool:
    """Return True if `segment`'s significant tokens start with `prefix`'s tokens."""
    want = [tok for tok in (prefix or "").strip().split() if tok]
    if not want:
        return False
    have = significant_tokens(segment)
    return len(have) >= len(want) and have[: len(want)] == want


__all__ = [
    "classify_command_safety",
    "derive_command_prefix",
    "has_command_substitution",
    "lex",
    "matches_command_prefix",
    "safe_regex",
    "segments",
    "significant_tokens",
    "split_segments",
    "strip_wrapper",
]
