"""Minimal RFC 6902 JSON Patch applier for AG-UI STATE_DELTA and ACTIVITY_DELTA."""

from __future__ import annotations

import copy
import re
from typing import Any, Optional

from saas_agent_sdk.protocol.agui import JsonPatchOperation

_DIGITS_RE = re.compile(r"^\d+$")
_MISSING = object()


class JsonPatchApplier:
    """Pure immutable RFC 6902 patch applier matching TypeScript/Android SDK behavior."""

    @staticmethod
    def apply(target: Any, operations: list[JsonPatchOperation]) -> Any:
        current = target
        for op in operations:
            current = _apply_single(current, op)
        return current


def _parse_pointer(pointer: str) -> list[str]:
    if pointer == "":
        return []
    if pointer == "/":
        return [""]
    raw = pointer[1:] if pointer.startswith("/") else pointer
    return [seg.replace("~1", "/").replace("~0", "~") for seg in raw.split("/")]


def _parse_array_index(token: str) -> Optional[int]:
    if not _DIGITS_RE.match(token):
        return None
    return int(token)


def _apply_single(root: Any, op: JsonPatchOperation) -> Any:
    tokens = _parse_pointer(op.path)
    if op.op == "add":
        return _set_at(root, tokens, copy.deepcopy(op.value) if op.has_value else None, False)
    if op.op == "replace":
        return _set_at(root, tokens, copy.deepcopy(op.value) if op.has_value else None, True)
    if op.op == "remove":
        return _remove_at(root, tokens)
    if op.op == "copy":
        if op.from_path is None:
            return root
        val = _get_at(root, _parse_pointer(op.from_path))
        if val is _MISSING:
            return root
        return _set_at(root, tokens, copy.deepcopy(val), False)
    if op.op == "move":
        if op.from_path is None:
            return root
        from_tokens = _parse_pointer(op.from_path)
        val = _get_at(root, from_tokens)
        if val is _MISSING:
            return root
        removed = _remove_at(root, from_tokens)
        return _set_at(removed, tokens, copy.deepcopy(val), False)
    return root


def _get_at(root: Any, tokens: list[str]) -> Any:
    curr = root
    for t in tokens:
        if isinstance(curr, dict):
            if t not in curr:
                return _MISSING
            curr = curr[t]
        elif isinstance(curr, list):
            idx = _parse_array_index(t)
            if idx is None or idx < 0 or idx >= len(curr):
                return _MISSING
            curr = curr[idx]
        else:
            return _MISSING
    return curr


def _set_at(node: Any, tokens: list[str], value: Any, replace_only: bool) -> Any:
    if not tokens:
        return value
    head, tail = tokens[0], tokens[1:]

    if isinstance(node, dict):
        result = dict(node)
        if not tail:
            if not replace_only or head in result:
                result[head] = value
        else:
            child = result.get(head, {})
            result[head] = _set_at(child, tail, value, replace_only)
        return result

    if isinstance(node, list):
        result_list = list(node)
        if not tail:
            if head == "-" and not replace_only:
                result_list.append(value)
            else:
                idx = _parse_array_index(head)
                if idx is not None and 0 <= idx <= len(result_list):
                    if idx < len(result_list):
                        if replace_only:
                            result_list[idx] = value
                        else:
                            result_list.insert(idx, value)
                    elif not replace_only:
                        result_list.append(value)
        else:
            idx = _parse_array_index(head)
            if idx is not None and 0 <= idx < len(result_list):
                result_list[idx] = _set_at(result_list[idx], tail, value, replace_only)
        return result_list

    return node


def _remove_at(node: Any, tokens: list[str]) -> Any:
    if not tokens:
        return None
    head, tail = tokens[0], tokens[1:]

    if isinstance(node, dict):
        result = dict(node)
        if not tail:
            result.pop(head, None)
        elif head in result:
            result[head] = _remove_at(result[head], tail)
        return result

    if isinstance(node, list):
        result_list = list(node)
        idx = _parse_array_index(head)
        if idx is not None and 0 <= idx < len(result_list):
            if not tail:
                result_list.pop(idx)
            else:
                result_list[idx] = _remove_at(result_list[idx], tail)
        return result_list

    return node
