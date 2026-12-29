"""Official A2UI (Agent-to-UI) Service powered by `a2ui-agent-sdk`, `a2ui-core`, and `ag-ui-a2ui-toolkit`.

Provides:
- Built-in A2UI `BasicCatalog` (v0.9 / 1.0) and `SaaS Universal Catalog` (Basic +
  cross-platform `Form`, `KpiCard`, `Chart`, `Table`, `ProgressBar`, `Badge`, `CodeBlock`)
- `SaasA2uiSchemaManager`: prompt generation (schema + validated few-shot examples +
  component pruning), dynamic client capability negotiation, and custom catalog loading
- Unified validation & parsing (`validate_a2ui_operations`, `parse_a2ui_response_parts`)
  for AG-UI (`ActivitySnapshotEvent(activity_type="a2ui-surface")`), A2A (`DataPart` with
  `mimeType="application/json+a2ui"`), and direct ADK Runner execution
- `_MeteredA2uiLlm`: `BaseLlm` wrapper ensuring `A2UISubAgentTool` generation & retry
  calls report real token usage into `TokenUsageTotals`
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Iterator, Mapping, Sequence
import asyncio
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
import copy
from functools import lru_cache
import json
import logging
from pathlib import Path
import re
import time
from typing import Any, Literal, Optional
import uuid

from a2ui.catalog_transformers import ComponentPruningTransformer
from a2ui.core import A2uiCatalogError, A2uiError, Catalog, CatalogApi
from a2ui.core.catalog import ModelComponentApi
from a2ui.core.basic_catalog import BasicCatalog
from a2ui.core.basic_catalog.v0_9.components import CatalogComponentCommon as V09ComponentCommon
from a2ui.core.basic_catalog.v1_0.components import Weight as V10Weight
from a2ui.core.common import to_protocol_version
from a2ui.core.schema import ProtocolVersion
from a2ui.core.schema.v0_9 import common_types as v09_types
from a2ui.core.schema.v1_0 import common_types as v10_types
from a2ui.inference_formats.direct_json import (
    DirectJsonFormatFactory,
    DirectJsonPromptGenerator,
)
from a2ui.inference_formats.direct_json.json_reader import read_json
from a2ui.inference_formats.direct_json.schema_prompt import protocol_schema_prompt
from a2ui.inference_formats.express import ExpressFormatFactory
from a2ui.parser import A2uiPart, TextPart
from a2ui.parser.messages import to_message_dicts
from a2ui.processor import (
    A2uiRequestProcessor,
    CatalogConfig,
    FileSystemCatalogProvider,
    InMemoryCatalogProvider,
)
from a2ui.utils import resolve_catalogs, validate_payload
from ag_ui.core import (
    ActivitySnapshotEvent,
    EventType,
    RunAgentInput,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
)
from ag_ui_a2ui_toolkit import (
    A2UI_OPERATIONS_KEY,
    A2UI_SCHEMA_CONTEXT_DESCRIPTION,
    DEFAULT_DESIGN_GUIDELINES,
    DEFAULT_GENERATION_GUIDELINES,
    MAX_A2UI_ATTEMPTS,
    validate_a2ui_components,
)
from ag_ui_adk.a2ui_google_sdk import (
    catalog_protocol_version,
    normalize_catalog_dict,
)
from ag_ui_adk.a2ui_protocol import v1_guidelines, validate_v1_components
from ag_ui_adk.a2ui_tool import (
    A2UISubAgentTool,
    GENERATE_A2UI_TOOL_NAME,
    RENDER_A2UI_TOOL_NAME,
    get_a2ui_tool,
    run_inference_format,
)
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from pydantic import BaseModel, ConfigDict, Field

from saas_agent.config import Settings, get_settings
from saas_agent.domain.exceptions import DomainError, PermissionDeniedError

logger = logging.getLogger(__name__)

A2UI_MIME_TYPE = "application/json+a2ui"
A2UI_ACTIVITY_TYPE = "a2ui-surface"
A2UI_EXTENSION_URI_V09 = "https://a2ui.org/a2a-extension/a2ui/v0.9"
A2UI_EXTENSION_URI_V10 = "https://a2ui.org/a2a-extension/a2ui/v1.0"

SAAS_UNIVERSAL_CATALOG_ID_V09 = "https://saasagent.dev/a2ui/v0_9/universal_catalog.json"
SAAS_UNIVERSAL_CATALOG_ID_V10 = "https://saasagent.dev/a2ui/v1_0/universal_catalog.json"
BASIC_CATALOG_ID_V09 = "https://a2ui.org/specification/v0_9/catalogs/basic/catalog.json"
BASIC_CATALOG_ID_V10 = "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json"

EXTENDED_COMPONENT_NAMES: tuple[str, ...] = (
    "Form",
    "KpiCard",
    "Chart",
    "Table",
    "ProgressBar",
    "Badge",
    "CodeBlock",
)

_DEFAULT_UNIVERSAL_ROLE = (
    "You are an intelligent AI assistant that communicates clearly and renders "
    "interactive, cross-platform A2UI surfaces (forms, dashboard KPI cards, "
    "charts, tables, lists, tabs, and rich detail views) whenever structured UI "
    "helps the user."
)
_DEFAULT_UNIVERSAL_WORKFLOW = (
    "Analyze the user's request and conversation context. When presenting "
    "structured data, metrics, comparisons, charts, tables, or collecting user "
    "inputs via forms, generate valid A2UI operations targeting Web, Android, "
    "and iOS renderers uniformly."
)
_DEFAULT_UNIVERSAL_UI_DESC = (
    "Use `Form` with `TextField`/`CheckBox`/`ChoicePicker`/`Slider`/`DateTimeInput` "
    "and `Button` for interactive forms; `KpiCard` inside `Row`/`Column` for "
    "dashboard metrics; `Chart` (`line`/`bar`/`area`/`pie`/`donut`/`scatter`/`radar`) "
    "for visualizations; `Table` for structured tabular data; and `Card`/`Tabs`/`List`/"
    "`Modal`/`ProgressBar`/`Badge`/`CodeBlock` for rich layouts."
)

_A2UI_TAG_BLOCK_RE = re.compile(
    r"<a2ui(?:-(?:json|express))?>\s*.*?\s*</a2ui(?:-(?:json|express))?>",
    re.DOTALL | re.IGNORECASE,
)

_A2UI_OPEN_TAGS: tuple[str, ...] = ("<a2ui-json>", "<a2ui-express>", "<a2ui>")
_A2UI_CLOSE_TAGS: dict[str, str] = {
    "<a2ui-json>": "</a2ui-json>",
    "<a2ui-express>": "</a2ui-express>",
    "<a2ui>": "</a2ui>",
}

_HYPHENATED_V1_EXAMPLE_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ('"card-id"', '"cardId"'),
    ("'card-id'", "'cardId'"),
    ('"avatar-img"', '"avatarImg"'),
    ('"form-col"', '"formCol"'),
    ('"name-field"', '"nameField"'),
    ('"submit-row"', '"submitRow"'),
    ('"submit-btn"', '"submitBtn"'),
    ('"btn-text"', '"btnText"'),
    ('"product-comparison"', '"productComparison"'),
    ('"title-text"', '"titleText"'),
    ('"page-title"', '"pageTitle"'),
    ('"kpi-row"', '"kpiRow"'),
)

_V1_HARD_CONSTRAINTS_RULE = (
    "CRITICAL A2UI 1.0 IDENTIFIER, ENUM, ACTION & BINDING RULES:\n"
    "- Every component `id` (and every `child`, `children`, `componentId`, `trigger`, `content` reference) "
    "MUST be a valid UAX #31 identifier matching `^[A-Za-z_][A-Za-z0-9_]*$` (e.g. `root`, `titleText`, `card1`). "
    "NEVER use hyphens `-` or start an ID with a digit.\n"
    "- Every Action object (`Button.action`, `Form.submitAction`, `KpiCard.action`, `Table.rowAction`) "
    "MUST wrap event actions as `{\"event\": {\"name\": \"...\", \"context\": {...}}}` — "
    "NEVER flat `{\"name\": \"...\", \"context\": {...}}`.\n"
    "- Enum properties (such as `Badge.variant`, `Button.variant`, `KpiCard.status`, `KpiCard.trend`, "
    "`Chart.chartType`, `Form.layout`, `Table.columns[].align/format`) MUST be literal enum strings, "
    "NEVER `{\"@path\": ...}` bindings.\n"
    "- Every `{\"@path\": \"/...\"}` binding and repeating `{\"componentId\": \"...\", \"path\": \"/...\"}` "
    "MUST resolve to an initialized key inside `data`.\n"
    "- Keep generated surfaces concise (prefer a compact interactive summary card with <= 20 components; "
    "when the assistant reply already printed full scripts/dialogue as Markdown text, do NOT duplicate full "
    "multi-line script paragraphs inside the card—focus on cast/options, real IDs/URLs from context, and primary action buttons)."
)


def sanitize_v1_a2ui_guidelines(
    guidelines: Optional[Mapping[str, str]],
    *,
    direct_json: bool = True,
) -> dict[str, str]:
    """Sanitize A2UI 1.0 guidelines by eliminating hyphenated ID examples and appending hard rules."""
    base = v1_guidelines(dict(guidelines) if guidelines else None, direct_json=direct_json)
    out: dict[str, str] = {}
    for key, val in base.items():
        if not isinstance(val, str):
            out[key] = val
            continue
        cleaned = val
        for bad, good in _HYPHENATED_V1_EXAMPLE_REPLACEMENTS:
            cleaned = cleaned.replace(bad, good)
        out[key] = cleaned
    gen = out.get("generation_guidelines") or ""
    if "NEVER use hyphens `-`" not in gen:
        out["generation_guidelines"] = f"{gen.rstrip()}\n\n{_V1_HARD_CONSTRAINTS_RULE}".strip()
    return out


_FALLBACK_ENUM_PROPERTIES: dict[str, dict[str, tuple[str, ...]]] = {
    "Badge": {"variant": ("default", "primary", "success", "warning", "danger", "info")},
    "Button": {"variant": ("default", "primary", "borderless")},
    "KpiCard": {
        "status": ("default", "success", "warning", "danger", "info"),
        "trend": ("up", "down", "flat"),
    },
    "Chart": {"chartType": ("bar", "line", "area", "pie", "donut", "scatter", "radar")},
    "Form": {"layout": ("vertical", "horizontal", "grid")},
    "ProgressBar": {"status": ("default", "success", "warning", "danger")},
}


def _extract_schema_enum(prop_schema: Any) -> Optional[tuple[str, ...]]:
    if not isinstance(prop_schema, Mapping):
        return None
    raw_enum = prop_schema.get("enum")
    if isinstance(raw_enum, list) and raw_enum and all(isinstance(x, str) for x in raw_enum):
        return tuple(raw_enum)
    for branch_key in ("anyOf", "oneOf"):
        branches = prop_schema.get(branch_key)
        if isinstance(branches, list):
            for branch in branches:
                found = _extract_schema_enum(branch)
                if found:
                    return found
    return None


def _collect_catalog_enum_props(
    catalog: Optional[Mapping[str, Any]],
) -> dict[str, dict[str, tuple[str, ...]]]:
    mapping: dict[str, dict[str, tuple[str, ...]]] = {
        ctype: dict(props) for ctype, props in _FALLBACK_ENUM_PROPERTIES.items()
    }
    raw_comps = (catalog or {}).get("components")
    if not isinstance(raw_comps, Mapping):
        return mapping
    for ctype, schema in raw_comps.items():
        if not isinstance(schema, Mapping):
            continue
        props = schema.get("properties")
        if not isinstance(props, Mapping):
            continue
        comp_enums = mapping.setdefault(str(ctype), {})
        for pname, pschema in props.items():
            enum_vals = _extract_schema_enum(pschema)
            if enum_vals:
                comp_enums[str(pname)] = enum_vals
    return mapping


def _to_valid_uax31_id(raw_id: str, used: set[str]) -> str:
    if raw_id == "root":
        used.add("root")
        return "root"
    parts = [p for p in re.split(r"[^0-9A-Za-z_]+", raw_id) if p]
    if not parts:
        base = "comp"
    else:
        head = parts[0]
        tail = "".join(p[:1].upper() + p[1:] for p in parts[1:])
        base = head + tail
    if base[0].isdigit():
        base = f"c{base}"
    if not base.isidentifier():
        base = re.sub(r"[^0-9A-Za-z_]", "_", base)
        if not base or base[0].isdigit():
            base = f"c_{base}"
    candidate = base
    suffix = 2
    while candidate in used:
        candidate = f"{base}_{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


def _resolve_json_pointer(data: Any, path: str) -> tuple[bool, Any]:
    if not isinstance(path, str) or not path.startswith("/"):
        return False, None
    if path == "/":
        return True, data
    cursor = data
    for raw_seg in path[1:].split("/"):
        seg = raw_seg.replace("~1", "/").replace("~0", "~")
        if isinstance(cursor, Mapping) and seg in cursor:
            cursor = cursor[seg]
        elif isinstance(cursor, list) and seg.isdigit() and int(seg) < len(cursor):
            cursor = cursor[int(seg)]
        else:
            return False, None
    return True, cursor


def _set_json_pointer_default(data: dict[str, Any], path: str, default_val: Any) -> bool:
    if not path.startswith("/") or path == "/":
        return False
    segments = [s.replace("~1", "/").replace("~0", "~") for s in path[1:].split("/")]
    cursor: Any = data
    for seg in segments[:-1]:
        if not isinstance(cursor, dict):
            return False
        nxt = cursor.get(seg)
        if nxt is None:
            nxt = {}
            cursor[seg] = nxt
        elif not isinstance(nxt, dict):
            return False
        cursor = nxt
    leaf = segments[-1]
    if isinstance(cursor, dict) and leaf not in cursor:
        cursor[leaf] = default_val
        return True
    return False


def _infer_default_for_path(components: Sequence[Any], path: str) -> Any:
    for comp in components:
        if not isinstance(comp, Mapping):
            continue
        ctype = comp.get("component")
        children = comp.get("children")
        if isinstance(children, Mapping) and children.get("path") == path:
            return []
        for field_name in ("rows", "data", "items"):
            val = comp.get(field_name)
            if isinstance(val, Mapping) and val.get("@path") == path:
                return []
        val_prop = comp.get("value")
        if isinstance(val_prop, Mapping) and val_prop.get("@path") == path:
            if ctype == "Slider":
                min_v = comp.get("min")
                return min_v if isinstance(min_v, (int, float)) else 1.0
            if ctype == "CheckBox":
                return False
            if ctype == "ChoicePicker":
                opts = comp.get("options")
                if isinstance(opts, list) and opts and isinstance(opts[0], Mapping) and "value" in opts[0]:
                    return [opts[0]["value"]]
                return []
    return ""


def _resolve_enum_binding_value(
    path_str: str,
    data: Mapping[str, Any],
    allowed: tuple[str, ...],
) -> str:
    if path_str.startswith("/"):
        ok, resolved = _resolve_json_pointer(data, path_str)
        if ok and isinstance(resolved, str) and resolved in allowed:
            return resolved
    else:
        for val in data.values():
            if isinstance(val, list):
                for item in val:
                    if isinstance(item, Mapping) and isinstance(item.get(path_str), str):
                        cand = item[path_str]
                        if cand in allowed:
                            return cand
    return "default" if "default" in allowed else allowed[0]


def _find_unresolved_v1_paths(value: Any, data: Mapping[str, Any]) -> list[str]:
    unresolved: list[str] = []

    def _walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                _walk(item)
        elif isinstance(node, Mapping):
            paths = [node.get("@path")]
            if isinstance(node.get("componentId"), str):
                paths.append(node.get("path"))
            for p in paths:
                if isinstance(p, str) and p.startswith("/"):
                    ok, _ = _resolve_json_pointer(data, p)
                    if not ok and p not in unresolved:
                        unresolved.append(p)
            for v in node.values():
                _walk(v)

    _walk(value)
    return unresolved


def repair_v1_a2ui_args(
    args: Mapping[str, Any],
    catalog: Optional[Mapping[str, Any]] = None,
) -> tuple[dict[str, Any], list[str]]:
    """Deterministically repair common A2UI 1.0 schema/identifier/binding errors locally."""
    repaired = copy.deepcopy(dict(args))
    repair_actions: list[str] = []

    raw_components = repaired.get("components")
    if not isinstance(raw_components, list):
        return repaired, repair_actions

    # 1. Normalize invalid UAX #31 component IDs and rewrite all references
    id_map: dict[str, str] = {}
    used_ids: set[str] = set()
    for comp in raw_components:
        if not isinstance(comp, Mapping):
            continue
        cid = comp.get("id")
        if isinstance(cid, str) and cid and cid.isidentifier():
            used_ids.add(cid)

    for comp in raw_components:
        if not isinstance(comp, dict):
            continue
        cid = comp.get("id")
        if isinstance(cid, str) and cid and not cid.isidentifier():
            new_id = _to_valid_uax31_id(cid, used_ids)
            id_map[cid] = new_id
            comp["id"] = new_id

    if id_map:
        for comp in raw_components:
            if not isinstance(comp, dict):
                continue
            for ref_key in ("child", "trigger", "content", "header", "footer"):
                ref_val = comp.get(ref_key)
                if isinstance(ref_val, str) and ref_val in id_map:
                    comp[ref_key] = id_map[ref_val]
            children = comp.get("children")
            if isinstance(children, list):
                comp["children"] = [
                    id_map.get(c, c) if isinstance(c, str) else c for c in children
                ]
            elif isinstance(children, dict):
                tpl_cid = children.get("componentId")
                if isinstance(tpl_cid, str) and tpl_cid in id_map:
                    children["componentId"] = id_map[tpl_cid]
            for tabs_key in ("tabItems", "tabs"):
                tabs = comp.get(tabs_key)
                if isinstance(tabs, list):
                    for tab in tabs:
                        if isinstance(tab, dict) and isinstance(tab.get("child"), str):
                            tab["child"] = id_map.get(tab["child"], tab["child"])
        repair_actions.append("normalized_component_ids")

    # 2. Inline enum properties mistakenly written as {"@path": ...}
    data_obj = repaired.get("data")
    data_dict: dict[str, Any] = data_obj if isinstance(data_obj, dict) else {}
    enum_map = _collect_catalog_enum_props(catalog)
    inlined_enum = False
    for comp in raw_components:
        if not isinstance(comp, dict):
            continue
        ctype = str(comp.get("component") or "")
        comp_enums = enum_map.get(ctype)
        if comp_enums:
            for prop_name, allowed in comp_enums.items():
                prop_val = comp.get(prop_name)
                if isinstance(prop_val, Mapping) and ("@path" in prop_val or "path" in prop_val):
                    p_str = str(prop_val.get("@path") or prop_val.get("path") or "")
                    comp[prop_name] = _resolve_enum_binding_value(p_str, data_dict, allowed)
                    inlined_enum = True
        if ctype == "Table" and isinstance(comp.get("columns"), list):
            for col in comp["columns"]:
                if not isinstance(col, dict):
                    continue
                for col_prop, col_allowed in (
                    ("align", ("left", "center", "right")),
                    ("format", ("text", "number", "currency", "percent", "date", "badge")),
                ):
                    cval = col.get(col_prop)
                    if isinstance(cval, Mapping) and ("@path" in cval or "path" in cval):
                        col[col_prop] = col_allowed[0]
                        inlined_enum = True
    if inlined_enum:
        repair_actions.append("inlined_enum_bindings")

    # 3. Initialize missing root data keys for unresolved @path / repeating template bindings
    unresolved_paths = _find_unresolved_v1_paths(raw_components, data_dict)
    if unresolved_paths:
        added_data = False
        for path_str in unresolved_paths:
            default_val = _infer_default_for_path(raw_components, path_str)
            if _set_json_pointer_default(data_dict, path_str, default_val):
                added_data = True
        if added_data:
            repaired["data"] = data_dict
            repair_actions.append("initialized_missing_data_bindings")

    # 4. Wrap flat action dicts (`{"name": ..., "context": ...}`) into `{"event": ...}`
    wrapped_action = False
    for comp in raw_components:
        if not isinstance(comp, dict):
            continue
        for action_key in ("action", "submitAction", "rowAction"):
            val = comp.get(action_key)
            if (
                isinstance(val, Mapping)
                and "event" not in val
                and "functionCall" not in val
                and isinstance(val.get("name"), str)
                and val["name"].strip()
            ):
                event_obj: dict[str, Any] = {"name": val["name"].strip()}
                if isinstance(val.get("context"), Mapping):
                    event_obj["context"] = dict(val["context"])
                comp[action_key] = {"event": event_obj}
                wrapped_action = True
    if wrapped_action:
        repair_actions.append("wrapped_action_event")

    return repaired, repair_actions


def classify_a2ui_errors(errors: Sequence[Mapping[str, Any]]) -> list[str]:
    """Map A2UI validation errors into stable observability/prohibition categories."""
    categories: list[str] = []

    def _add(cat: str) -> None:
        if cat not in categories:
            categories.append(cat)

    for err in errors:
        code = str(err.get("code") or "").lower()
        msg = str(err.get("message") or "").lower()
        if code == "a2ui_attempt_timeout":
            _add("attempt_timeout")
        elif code == "a2ui_llm_error":
            _add("llm_error")
        elif code == "empty_components":
            _add("empty_components")
        elif "uax #31" in msg or "valid identifier" in msg:
            _add("invalid_identifier")
        elif code == "unresolved_binding" or "does not resolve in the data model" in msg:
            _add("unresolved_binding")
        elif ".action:" in msg or ".submitaction:" in msg or ".rowaction:" in msg or (
            "action" in msg and "not valid under any of the given schemas" in msg
        ):
            _add("invalid_action_schema")
        elif "@path" in msg and ("is not one of" in msg or "is not of type 'string'" in msg):
            _add("enum_literal_required")
        elif "is not one of" in msg:
            _add("enum_literal_required")
        else:
            _add("schema_error")
    return categories


_PROHIBITION_TEXT_BY_CATEGORY: dict[str, str] = {
    "invalid_identifier": (
        "CRITICAL: Every component `id` and reference MUST match `^[A-Za-z_][A-Za-z0-9_]*$` "
        "(camelCase like `titleText`, `card1`). NEVER use hyphens `-`."
    ),
    "unresolved_binding": (
        "CRITICAL: Every `{\"@path\": \"/...\"}` and repeating template `path` MUST exist in `data`. "
        "Or omit data bindings and pass literal strings directly."
    ),
    "invalid_action_schema": (
        "CRITICAL: Every Button.action / Form.submitAction / KpiCard.action / Table.rowAction MUST wrap event actions "
        "as `{\"event\": {\"name\": \"...\", \"context\": {...}}}`, NEVER flat `{\"name\": ..., \"context\": ...}`."
    ),
    "enum_literal_required": (
        "CRITICAL: Enum properties (such as `Badge.variant`, `Button.variant`, `KpiCard.status`, "
        "`Chart.chartType`) MUST be literal strings (e.g. `\"default\"`, `\"primary\"`), NEVER `{\"@path\": ...}`."
    ),
    "attempt_timeout": (
        "CRITICAL: Keep the UI surface compact (<= 15 simple components, flat Column/Cards/Text) so it generates quickly."
    ),
}


def normalize_a2ui_protocol_version(raw: Optional[str]) -> ProtocolVersion:
    """Normalize a user/config A2UI version string to `ProtocolVersion.V0_9` or `V1_0`."""
    val = (raw or "1.0").strip()
    if val in ("v1.0", "1.0", "v1"):
        val = "1.0"
    elif val in ("v0.9", "0.9"):
        val = "v0.9"
    try:
        pv = to_protocol_version(val)
    except (ValueError, A2uiError) as exc:
        raise DomainError(
            f"Unsupported A2UI protocol_version '{raw}'. Supported versions: 'v0.9', '1.0'."
        ) from exc
    if pv not in (ProtocolVersion.V0_9, ProtocolVersion.V1_0):
        raise DomainError(
            f"Unsupported A2UI protocol_version '{raw}'. Supported versions: 'v0.9', '1.0'."
        )
    return pv


def get_a2ui_extension_uri(version: ProtocolVersion | str) -> str:
    pv = normalize_a2ui_protocol_version(
        version.value if isinstance(version, ProtocolVersion) else str(version)
    )
    return A2UI_EXTENSION_URI_V10 if pv == ProtocolVersion.V1_0 else A2UI_EXTENSION_URI_V09


def get_a2ui_a2a_extension_dict(
    supported_catalog_ids: Sequence[str],
    *,
    protocol_version: ProtocolVersion | str = ProtocolVersion.V1_0,
    accepts_inline_catalogs: bool = False,
) -> dict[str, Any]:
    """Build the A2A AgentCard extension entry matching `a2ui.md`."""
    params: dict[str, Any] = {
        "supportedCatalogIds": list(dict.fromkeys(str(cid) for cid in supported_catalog_ids if cid)),
    }
    if accepts_inline_catalogs:
        params["acceptsInlineCatalogs"] = True
    return {
        "uri": get_a2ui_extension_uri(protocol_version),
        "description": "Ability to render and interact with A2UI surfaces.",
        "required": False,
        "params": params,
    }


def _build_extended_components(version: ProtocolVersion) -> list[ModelComponentApi]:
    """Build cross-platform extended components (`Form`, `KpiCard`, `Chart`, `Table`, `ProgressBar`, `Badge`, `CodeBlock`)."""
    is_v1 = version == ProtocolVersion.V1_0
    base_cls: type[BaseModel] = v10_types.ComponentCommon if is_v1 else V09ComponentCommon
    tmod = v10_types if is_v1 else v09_types

    ChildListT = tmod.ChildList
    ActionT = tmod.Action
    DynStrT = tmod.DynamicString
    DynNumT = tmod.DynamicNumber
    DynBoolT = tmod.DynamicBoolean
    DataBindingT = tmod.DataBinding

    class _TableColumn(BaseModel):
        model_config = ConfigDict(extra="allow", populate_by_name=True)
        key: str = Field(..., description="Row object field key.")
        title: str = Field(..., description="Column header label.")
        align: Optional[Literal["left", "center", "right"]] = Field(
            default="left", description="Cell horizontal alignment."
        )
        format: Optional[
            Literal["text", "number", "currency", "percent", "date", "badge"]
        ] = Field(default="text", description="Cell formatting hint.")
        width: Optional[str] = Field(default=None, description="Optional CSS/layout width hint.")
        sortable: Optional[bool] = Field(default=False, description="Whether column is sortable.")

    class _ChartSeries(BaseModel):
        model_config = ConfigDict(extra="allow", populate_by_name=True)
        key: str = Field(..., description="Data field key for this series.")
        label: Optional[str] = Field(default=None, description="Display label for legend.")
        color: Optional[str] = Field(default=None, description="Optional hex color.")
        type: Optional[Literal["line", "bar", "area"]] = Field(
            default=None, description="Optional per-series chart override."
        )

    class FormComponent(base_cls):  # type: ignore[valid-type, misc]
        model_config = ConfigDict(populate_by_name=True)
        component: Literal["Form"] = "Form"
        title: Optional[DynStrT] = Field(default=None, description="Form header title.")
        description: Optional[DynStrT] = Field(
            default=None, description="Helper text shown below the form title."
        )
        children: ChildListT = Field(
            ..., description="Ordered list or template of form input/button component IDs."
        )
        layout: Optional[Literal["vertical", "horizontal", "grid"]] = Field(
            default="vertical", description="Form field arrangement."
        )
        submit_label: Optional[DynStrT] = Field(
            default=None, alias="submitLabel", description="Label for primary submit button."
        )
        reset_label: Optional[DynStrT] = Field(
            default=None, alias="resetLabel", description="Optional label for reset button."
        )
        submit_action: Optional[ActionT] = Field(
            default=None, alias="submitAction", description="Action dispatched on form submit."
        )

    class KpiCardComponent(base_cls):  # type: ignore[valid-type, misc]
        model_config = ConfigDict(populate_by_name=True)
        component: Literal["KpiCard"] = "KpiCard"
        title: DynStrT = Field(..., description="Metric title.")
        value: DynStrT | DynNumT = Field(..., description="Primary metric value.")
        prefix: Optional[DynStrT] = Field(default=None, description="Value prefix, e.g. '$'.")
        suffix: Optional[DynStrT] = Field(default=None, description="Value suffix, e.g. '%'.")
        unit: Optional[DynStrT] = Field(default=None, description="Measurement unit label.")
        delta: Optional[DynStrT] = Field(default=None, description="Delta string, e.g. '+12.4%'.")
        trend: Optional[Literal["up", "down", "flat"]] = Field(
            default=None, description="Trend direction indicator."
        )
        trend_label: Optional[DynStrT] = Field(
            default=None, alias="trendLabel", description="Comparison period label."
        )
        subtitle: Optional[DynStrT] = Field(default=None, description="Secondary descriptive note.")
        icon: Optional[DynStrT] = Field(default=None, description="Optional standard icon name.")
        status: Optional[Literal["default", "success", "warning", "danger", "info"]] = Field(
            default="default", description="Semantic accent tone."
        )
        sparkline: Optional[list[float] | DataBindingT] = Field(
            default=None, description="Optional numeric series for compact sparkline."
        )
        action: Optional[ActionT] = Field(default=None, description="Optional click action.")

    class ChartComponent(base_cls):  # type: ignore[valid-type, misc]
        model_config = ConfigDict(populate_by_name=True)
        component: Literal["Chart"] = "Chart"
        title: Optional[DynStrT] = Field(default=None, description="Chart title.")
        subtitle: Optional[DynStrT] = Field(default=None, description="Chart subtitle.")
        chart_type: Literal["line", "bar", "area", "pie", "donut", "scatter", "radar"] = Field(
            default="bar", alias="chartType", description="Visualization geometry type."
        )
        data: list[dict[str, Any]] | DataBindingT = Field(
            ..., description="Array of data records or DataBinding path to records."
        )
        x_field: Optional[str] = Field(
            default=None, alias="xField", description="Category / X-axis field name."
        )
        y_field: Optional[str] = Field(
            default=None, alias="yField", description="Primary value / Y-axis field name."
        )
        series_field: Optional[str] = Field(
            default=None, alias="seriesField", description="Optional grouping field for series."
        )
        series: Optional[list[_ChartSeries]] = Field(
            default=None, description="Explicit multi-series configuration."
        )
        show_legend: Optional[DynBoolT] = Field(
            default=None, alias="showLegend", description="Whether to show legend."
        )
        show_grid: Optional[DynBoolT] = Field(
            default=None, alias="showGrid", description="Whether to show gridlines."
        )
        height: Optional[float] = Field(default=None, description="Preferred height in dp/px.")
        unit: Optional[DynStrT] = Field(default=None, description="Value unit label.")
        colors: Optional[list[str]] = Field(default=None, description="Palette hex colors.")

    class TableComponent(base_cls):  # type: ignore[valid-type, misc]
        model_config = ConfigDict(populate_by_name=True)
        component: Literal["Table"] = "Table"
        title: Optional[DynStrT] = Field(default=None, description="Table title.")
        columns: list[_TableColumn] = Field(..., description="Ordered column definitions.")
        rows: list[dict[str, Any]] | DataBindingT = Field(
            ..., description="Row record array or DataBinding path to rows."
        )
        row_key: Optional[str] = Field(
            default=None, alias="rowKey", description="Unique row identifier key."
        )
        striped: Optional[bool] = Field(default=True, description="Alternating row striping.")
        bordered: Optional[bool] = Field(default=False, description="Show cell borders.")
        searchable: Optional[bool] = Field(default=False, description="Enable client-side filter.")
        page_size: Optional[int] = Field(
            default=None, alias="pageSize", description="Rows per page when paginated."
        )
        empty_text: Optional[DynStrT] = Field(
            default=None, alias="emptyText", description="Fallback text when rows are empty."
        )
        row_action: Optional[ActionT] = Field(
            default=None, alias="rowAction", description="Action dispatched when a row is tapped."
        )

    class ProgressBarComponent(base_cls):  # type: ignore[valid-type, misc]
        model_config = ConfigDict(populate_by_name=True)
        component: Literal["ProgressBar"] = "ProgressBar"
        label: Optional[DynStrT] = Field(default=None, description="Progress label.")
        value: DynNumT = Field(..., description="Current numeric value.")
        max: Optional[DynNumT] = Field(default=None, description="Maximum value (defaults to 100).")
        show_percent: Optional[DynBoolT] = Field(
            default=None, alias="showPercent", description="Display formatted percentage."
        )
        status: Optional[Literal["default", "success", "warning", "danger"]] = Field(
            default="default", description="Visual status color."
        )
        variant: Optional[Literal["line", "circle"]] = Field(
            default="line", description="Progress indicator geometry."
        )

    class BadgeComponent(base_cls):  # type: ignore[valid-type, misc]
        model_config = ConfigDict(populate_by_name=True)
        component: Literal["Badge"] = "Badge"
        text: DynStrT = Field(..., description="Badge label text.")
        variant: Optional[Literal["default", "primary", "success", "warning", "danger", "info"]] = Field(
            default="default", description="Badge semantic variant."
        )

    class CodeBlockComponent(base_cls):  # type: ignore[valid-type, misc]
        model_config = ConfigDict(populate_by_name=True)
        component: Literal["CodeBlock"] = "CodeBlock"
        code: DynStrT = Field(..., description="Source code or JSON content.")
        language: Optional[str] = Field(default=None, description="Language identifier.")
        title: Optional[DynStrT] = Field(default=None, description="Optional filename or title.")
        show_line_numbers: Optional[bool] = Field(
            default=True, alias="showLineNumbers", description="Show line numbers."
        )

    models: list[type[BaseModel]] = [
        FormComponent,
        KpiCardComponent,
        ChartComponent,
        TableComponent,
        ProgressBarComponent,
        BadgeComponent,
        CodeBlockComponent,
    ]
    if is_v1:
        # Match BasicCatalog 1.0 components by adding optional `weight` field directly on extended models.
        extended_v1: list[ModelComponentApi] = []
        for cls in models:
            weighted = type(
                f"{cls.__name__}V1",
                (cls,),
                {
                    "__annotations__": {"weight": Optional[V10Weight]},
                    "weight": Field(default=None),
                },
            )
            extended_v1.append(ModelComponentApi(weighted))
        return extended_v1

    return [ModelComponentApi(cls) for cls in models]


@lru_cache(maxsize=4)
def get_builtin_catalog(
    catalog_kind: str = "universal",
    protocol_version: str = "1.0",
) -> CatalogApi:
    """Return a cached built-in A2UI `Catalog` (`basic` or `universal`) for `v0.9` or `1.0`."""
    pv = normalize_a2ui_protocol_version(protocol_version)
    basic = BasicCatalog(pv)
    kind = (catalog_kind or "universal").strip().lower()
    if kind == "basic":
        return basic
    if kind != "universal":
        raise DomainError(
            f"Unknown built-in A2UI catalog '{catalog_kind}'. Use 'universal' or 'basic'."
        )

    extended = _build_extended_components(pv)
    if pv == ProtocolVersion.V1_0:
        return Catalog(
            catalog_id=SAAS_UNIVERSAL_CATALOG_ID_V10,
            protocol_version=basic.protocol_version,
            components=[*basic.components.values(), *extended],
            functions=list(basic.functions.values()),
            schema_dialect="https://json-schema.org/draft/2020-12/schema",
            schema_id=SAAS_UNIVERSAL_CATALOG_ID_V10,
            title="SaaS Agent Universal A2UI Catalog (1.0)",
            description=(
                "Cross-platform A2UI 1.0 catalog combining BasicCatalog with Form, "
                "KpiCard, Chart, Table, ProgressBar, Badge, and CodeBlock for Web/Android/iOS."
            ),
            declared_protocol_version="1.0",
            instructions=(
                (basic.instructions or "")
                + "\n\n## Universal Cross-Platform Components\n"
                + "- Use `Form` wrapping `TextField`, `CheckBox`, `ChoicePicker`, `Slider`, `DateTimeInput`, and `Button` for multi-field forms.\n"
                + "- Use `KpiCard` inside `Row` / `Column` for KPI dashboard cards.\n"
                + "- Use `Chart` (`chartType`: line, bar, area, pie, donut, scatter, radar) for data visualizations.\n"
                + "- Use `Table` (`columns` + `rows`) for tabular data."
            ),
            union_defs={"anyComponent": None, "anyFunction": None},
        )

    return Catalog(
        catalog_id=SAAS_UNIVERSAL_CATALOG_ID_V09,
        protocol_version=basic.protocol_version,
        components=[*basic.components.values(), *extended],
        functions=list(basic.functions.values()),
        theme_schema=basic.theme_schema,
        schema_dialect="https://json-schema.org/draft/2020-12/schema",
        schema_id=SAAS_UNIVERSAL_CATALOG_ID_V09,
        title="SaaS Agent Universal A2UI Catalog (v0.9)",
        description=(
            "Cross-platform A2UI v0.9 catalog combining BasicCatalog with Form, "
            "KpiCard, Chart, Table, ProgressBar, Badge, and CodeBlock for Web/Android/iOS."
        ),
        declared_protocol_version="v0.9",
        common_types_uri="https://a2ui.org/specification/v0_9/common_types.json",
        theme_location="$defs",
        instructions=(
            "Use `Form` with input fields for forms, `KpiCard` inside `Row`/`Column` for "
            "dashboard cards, `Chart` for charts, and `Table` for structured tables."
        ),
        union_defs={"anyComponent": None, "anyFunction": None},
    )


def list_builtin_catalog_documents() -> list[dict[str, Any]]:
    """Return full serialized catalog documents for Web / Android / iOS discovery."""
    docs: list[dict[str, Any]] = []
    for kind in ("universal", "basic"):
        for ver in ("v0.9", "1.0"):
            cat = get_builtin_catalog(kind, ver)
            doc = cat.to_json()
            doc["protocolVersion"] = ver
            docs.append(doc)
    return docs


def _build_universal_examples(
    catalog_id: str,
    version: ProtocolVersion,
) -> list[list[dict[str, Any]]]:
    """Construct validated few-shot examples covering Form, Dashboard KPI+Chart, and Table."""
    ver = version.value
    path_key = "@path" if version == ProtocolVersion.V1_0 else "path"

    if version == ProtocolVersion.V1_0:
        submit_action: dict[str, Any] = {
            "event": {"name": "submit_profile", "context": {"name": {"@path": "/form/name"}, "plan": {"@path": "/form/plan"}}}
        }
        create_form_msg = {
            "version": ver,
            "createSurface": {
                "surfaceId": "profile_form",
                "catalogId": catalog_id,
                "components": [
                    {
                        "id": "root",
                        "component": "Form",
                        "title": "Workspace Setup",
                        "children": ["name_input", "plan_picker", "notify_chk", "submit_btn"],
                        "submitAction": submit_action,
                    },
                    {"id": "name_input", "component": "TextField", "label": "Full Name", "value": {path_key: "/form/name"}},
                    {
                        "id": "plan_picker",
                        "component": "ChoicePicker",
                        "label": "Plan",
                        "options": [{"label": "Starter", "value": "starter"}, {"label": "Pro", "value": "pro"}],
                        "value": {path_key: "/form/plan"},
                    },
                    {"id": "notify_chk", "component": "CheckBox", "label": "Email Alerts", "value": {path_key: "/form/notify"}},
                    {"id": "submit_btn", "component": "Button", "child": "submit_lbl", "variant": "primary", "action": submit_action},
                    {"id": "submit_lbl", "component": "Text", "text": "Save Settings"},
                ],
                "dataModel": {"form": {"name": "Alice", "plan": ["pro"], "notify": True}},
            },
        }
        form_turn = [create_form_msg]
        dashboard_turn = [
            {
                "version": ver,
                "createSurface": {
                    "surfaceId": "kpi_dashboard",
                    "catalogId": catalog_id,
                    "components": [
                        {"id": "root", "component": "Column", "children": ["kpi_row", "rev_chart", "orders_tbl"]},
                        {"id": "kpi_row", "component": "Row", "children": ["kpi_mrr", "kpi_users"]},
                        {"id": "kpi_mrr", "component": "KpiCard", "title": "MRR", "value": "$48,200", "delta": "+14.2%", "trend": "up", "status": "success"},
                        {"id": "kpi_users", "component": "KpiCard", "title": "Active Users", "value": 3420, "delta": "+6.1%", "trend": "up", "status": "info"},
                        {
                            "id": "rev_chart",
                            "component": "Chart",
                            "title": "Monthly Revenue",
                            "chartType": "line",
                            "xField": "month",
                            "yField": "revenue",
                            "data": {path_key: "/revenueSeries"},
                        },
                        {
                            "id": "orders_tbl",
                            "component": "Table",
                            "title": "Recent Orders",
                            "columns": [
                                {"key": "id", "title": "Order"},
                                {"key": "customer", "title": "Customer"},
                                {"key": "amount", "title": "Amount", "align": "right", "format": "currency"},
                            ],
                            "rows": {path_key: "/orders"},
                        },
                    ],
                    "dataModel": {
                        "revenueSeries": [
                            {"month": "Jan", "revenue": 32000},
                            {"month": "Feb", "revenue": 41000},
                            {"month": "Mar", "revenue": 48200},
                        ],
                        "orders": [
                            {"id": "ORD-101", "customer": "Acme Corp", "amount": 2400},
                            {"id": "ORD-102", "customer": "Globex", "amount": 1850},
                        ],
                    },
                },
            }
        ]
        return [form_turn, dashboard_turn]

    # v0.9
    submit_action_09: dict[str, Any] = {
        "event": {"name": "submit_profile", "context": {"name": {"path": "/form/name"}, "plan": {"path": "/form/plan"}}}
    }
    form_turn_09 = [
        {"version": ver, "createSurface": {"surfaceId": "profile_form", "catalogId": catalog_id}},
        {
            "version": ver,
            "updateComponents": {
                "surfaceId": "profile_form",
                "components": [
                    {
                        "id": "root",
                        "component": "Form",
                        "title": "Workspace Setup",
                        "children": ["name_input", "plan_picker", "notify_chk", "submit_btn"],
                        "submitAction": submit_action_09,
                    },
                    {"id": "name_input", "component": "TextField", "label": "Full Name", "value": {path_key: "/form/name"}},
                    {
                        "id": "plan_picker",
                        "component": "ChoicePicker",
                        "label": "Plan",
                        "options": [{"label": "Starter", "value": "starter"}, {"label": "Pro", "value": "pro"}],
                        "value": {path_key: "/form/plan"},
                    },
                    {"id": "notify_chk", "component": "CheckBox", "label": "Email Alerts", "value": {path_key: "/form/notify"}},
                    {"id": "submit_btn", "component": "Button", "child": "submit_lbl", "variant": "primary", "action": submit_action_09},
                    {"id": "submit_lbl", "component": "Text", "text": "Save Settings"},
                ],
            },
        },
        {
            "version": ver,
            "updateDataModel": {
                "surfaceId": "profile_form",
                "path": "/",
                "value": {"form": {"name": "Alice", "plan": ["pro"], "notify": True}},
            },
        },
    ]
    dashboard_turn_09 = [
        {"version": ver, "createSurface": {"surfaceId": "kpi_dashboard", "catalogId": catalog_id}},
        {
            "version": ver,
            "updateComponents": {
                "surfaceId": "kpi_dashboard",
                "components": [
                    {"id": "root", "component": "Column", "children": ["kpi_row", "rev_chart", "orders_tbl"]},
                    {"id": "kpi_row", "component": "Row", "children": ["kpi_mrr", "kpi_users"]},
                    {"id": "kpi_mrr", "component": "KpiCard", "title": "MRR", "value": "$48,200", "delta": "+14.2%", "trend": "up", "status": "success"},
                    {"id": "kpi_users", "component": "KpiCard", "title": "Active Users", "value": 3420, "delta": "+6.1%", "trend": "up", "status": "info"},
                    {
                        "id": "rev_chart",
                        "component": "Chart",
                        "title": "Monthly Revenue",
                        "chartType": "line",
                        "xField": "month",
                        "yField": "revenue",
                        "data": {path_key: "/revenueSeries"},
                    },
                    {
                        "id": "orders_tbl",
                        "component": "Table",
                        "title": "Recent Orders",
                        "columns": [
                            {"key": "id", "title": "Order"},
                            {"key": "customer", "title": "Customer"},
                            {"key": "amount", "title": "Amount", "align": "right", "format": "currency"},
                        ],
                        "rows": {path_key: "/orders"},
                    },
                ],
            },
        },
        {
            "version": ver,
            "updateDataModel": {
                "surfaceId": "kpi_dashboard",
                "path": "/",
                "value": {
                    "revenueSeries": [
                        {"month": "Jan", "revenue": 32000},
                        {"month": "Feb", "revenue": 41000},
                        {"month": "Mar", "revenue": 48200},
                    ],
                    "orders": [
                        {"id": "ORD-101", "customer": "Acme Corp", "amount": 2400},
                        {"id": "ORD-102", "customer": "Globex", "amount": 1850},
                    ],
                },
            },
        },
    ]
    return [form_turn_09, dashboard_turn_09]


def _validate_catalog_file_path(raw_path: str, settings: Settings) -> Path:
    """Enforce explicit opt-in & root containment for filesystem custom catalogs."""
    if not settings.a2ui_allow_custom_catalog_paths:
        raise PermissionDeniedError(
            "Filesystem A2UI custom catalogs are disabled (set SAAS_AGENT_A2UI_ALLOW_CUSTOM_CATALOG_PATHS=true to enable)."
        )
    candidate = Path(raw_path).expanduser().resolve()
    if settings.a2ui_catalog_root:
        root = Path(settings.a2ui_catalog_root).expanduser().resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise PermissionDeniedError(
                f"Catalog path '{raw_path}' escapes SAAS_AGENT_A2UI_CATALOG_ROOT"
            ) from exc
    if not candidate.is_file():
        raise DomainError(f"A2UI catalog file not found: '{raw_path}'")
    return candidate


def _load_custom_catalog_config(
    spec: dict[str, Any],
    *,
    default_version: ProtocolVersion,
    settings: Settings,
    transformers: Optional[list[Any]] = None,
) -> CatalogConfig:
    """Load a custom catalog from inline JSON or a guarded filesystem path."""
    pv_raw = spec.get("protocol_version") or spec.get("protocolVersion") or default_version.value
    pv = normalize_a2ui_protocol_version(str(pv_raw))
    catalog_id = spec.get("catalog_id") or spec.get("catalogId")

    if isinstance(spec.get("catalog"), Mapping):
        doc = dict(spec["catalog"])
        if catalog_id and not doc.get("catalogId"):
            doc["catalogId"] = str(catalog_id)
        if not doc.get("protocolVersion"):
            doc["protocolVersion"] = pv.value
        cat = InMemoryCatalogProvider(
            doc,
            protocol_version=pv,
            catalog_id=str(catalog_id) if catalog_id else None,
        ).load()
        return CatalogConfig(catalog=cat, transformers=transformers)

    if isinstance(spec.get("components"), Mapping):
        doc = dict(spec)
        if catalog_id and not doc.get("catalogId"):
            doc["catalogId"] = str(catalog_id)
        if not doc.get("protocolVersion"):
            doc["protocolVersion"] = pv.value
        cat = InMemoryCatalogProvider(
            doc,
            protocol_version=pv,
            catalog_id=str(catalog_id) if catalog_id else None,
        ).load()
        return CatalogConfig(catalog=cat, transformers=transformers)

    catalog_path = spec.get("catalog_path") or spec.get("path")
    if isinstance(catalog_path, str) and catalog_path.strip():
        resolved = _validate_catalog_file_path(catalog_path.strip(), settings)
        cat = FileSystemCatalogProvider(
            str(resolved),
            protocol_version=pv,
            catalog_id=str(catalog_id) if catalog_id else None,
        ).load()
        return CatalogConfig(catalog=cat, transformers=transformers)

    raise DomainError(
        "Custom A2UI catalog entry requires 'catalog' (inline dict), 'components' dict, or 'catalog_path'."
    )


class SaasA2uiSchemaManager:
    """ADK/A2UI schema manager faithful to `a2ui.md` backed by `a2ui-agent-sdk` 0.10.x."""

    def __init__(
        self,
        *,
        catalog: str = "universal",
        protocol_version: str = "1.0",
        inference_format: str = "direct_json",
        allowed_components: Optional[Sequence[str]] = None,
        custom_catalogs: Optional[Sequence[dict[str, Any]]] = None,
        accepts_inline_catalogs: bool = False,
        default_surface_id: str = "main",
        settings: Optional[Settings] = None,
    ) -> None:
        self._settings = settings or get_settings()
        self.protocol_version = normalize_a2ui_protocol_version(protocol_version)
        self.inference_format = (inference_format or "direct_json").strip().lower()
        if self.inference_format not in ("direct_json", "express"):
            raise DomainError(
                f"Unsupported A2UI inference_format '{inference_format}'. Use 'direct_json' or 'express'."
            )
        self.allowed_components = (
            [str(c).strip() for c in allowed_components if str(c).strip()]
            if allowed_components
            else None
        )
        self.accepts_inline_catalogs = bool(accepts_inline_catalogs)
        self.default_surface_id = (default_surface_id or "main").strip() or "main"

        transformers = (
            [ComponentPruningTransformer(allowed_components=self.allowed_components)]
            if self.allowed_components
            else None
        )

        configs: list[CatalogConfig] = []
        cat_key = (catalog or "universal").strip().lower()
        if cat_key in ("universal", "basic"):
            base_cat = get_builtin_catalog(cat_key, self.protocol_version.value)
            configs.append(CatalogConfig(catalog=base_cat, transformers=transformers))
            if cat_key == "universal":
                # Also allow standard BasicCatalog clients to negotiate down cleanly.
                configs.append(
                    CatalogConfig(
                        catalog=get_builtin_catalog("basic", self.protocol_version.value),
                        transformers=transformers,
                    )
                )
        else:
            # Support direct catalogId matching one of our built-in IDs
            matched = self._match_builtin_by_id(catalog)
            if matched is not None:
                configs.append(CatalogConfig(catalog=matched, transformers=transformers))
            elif not custom_catalogs:
                raise DomainError(
                    f"Unknown A2UI catalog '{catalog}'. Expected 'universal', 'basic', or supply custom_catalogs."
                )

        for custom in custom_catalogs or ():
            if isinstance(custom, Mapping):
                configs.append(
                    _load_custom_catalog_config(
                        dict(custom),
                        default_version=self.protocol_version,
                        settings=self._settings,
                        transformers=transformers,
                    )
                )

        if not configs:
            raise DomainError("At least one A2UI catalog must be configured.")

        self._catalog_configs = configs

    @staticmethod
    def _match_builtin_by_id(catalog_id: str) -> Optional[CatalogApi]:
        cid = (catalog_id or "").strip()
        for kind in ("universal", "basic"):
            for ver in ("v0.9", "1.0"):
                cat = get_builtin_catalog(kind, ver)
                if cat.catalog_id == cid:
                    return cat
        return None

    @property
    def catalog_configs(self) -> list[CatalogConfig]:
        return list(self._catalog_configs)

    @property
    def supported_catalog_ids(self) -> list[str]:
        return list(
            dict.fromkeys(cfg.transformed_catalog.catalog_id for cfg in self._catalog_configs)
        )

    def resolve_active_catalogs(
        self,
        renderer_capabilities: Optional[Mapping[str, Any]] = None,
    ) -> list[CatalogApi]:
        """Resolve active catalogs given optional `a2ui_client_capabilities` (dynamic catalogs)."""
        if not renderer_capabilities:
            return [cfg.transformed_catalog for cfg in self._catalog_configs]
        caps_dict = dict(renderer_capabilities)
        if "v1.0" in caps_dict and "1.0" not in caps_dict:
            caps_dict["1.0"] = caps_dict.pop("v1.0")
        try:
            return resolve_catalogs(
                self._catalog_configs,
                caps_dict,
                accepts_inline_catalogs=self.accepts_inline_catalogs,
            )
        except A2uiError as exc:
            logger.warning(
                "Client A2UI capability negotiation fell back to default catalog: %s", exc
            )
            return [cfg.transformed_catalog for cfg in self._catalog_configs]

    def get_selected_catalog(
        self,
        *,
        client_ui_capabilities: Optional[Mapping[str, Any]] = None,
    ) -> CatalogApi:
        """Return the highest-priority active catalog (matching `a2ui.md` helper signature)."""
        return self.resolve_active_catalogs(client_ui_capabilities)[0]

    def build_processor(
        self,
        *,
        catalogs: Optional[Sequence[CatalogApi]] = None,
        include_examples: bool = True,
        inference_format: Optional[str] = None,
        surface_id: Optional[str] = None,
    ) -> A2uiRequestProcessor:
        active = list(catalogs) if catalogs else self.resolve_active_catalogs()
        fmt = (inference_format or self.inference_format).strip().lower()
        primary = active[0]

        examples: Optional[list[list[dict[str, Any]]]] = None
        if include_examples and fmt == "direct_json" and primary.catalog_id in (
            SAAS_UNIVERSAL_CATALOG_ID_V09,
            SAAS_UNIVERSAL_CATALOG_ID_V10,
        ):
            raw_examples = _build_universal_examples(primary.catalog_id, self.protocol_version)
            # Filter out examples referencing components pruned away by `allowed_components`.
            allowed_names = set(primary.components.keys())
            filtered_examples: list[list[dict[str, Any]]] = []
            for turn in raw_examples:
                used: set[str] = set()
                for msg in turn:
                    for action in ("createSurface", "updateComponents"):
                        body = msg.get(action)
                        if isinstance(body, dict):
                            for comp in body.get("components") or ():
                                if isinstance(comp, dict) and comp.get("component"):
                                    used.add(str(comp["component"]))
                if used <= allowed_names:
                    filtered_examples.append(turn)
            examples = filtered_examples or None

        factory = (
            ExpressFormatFactory(
                surface_id=surface_id or self.default_surface_id,
                version=self.protocol_version.value,
            )
            if fmt == "express"
            else DirectJsonFormatFactory()
        )
        return A2uiRequestProcessor(
            catalogs=active,
            examples=examples,
            format_factory=factory,
        )

    def generate_system_prompt(
        self,
        *,
        role_description: Optional[str] = None,
        workflow_description: Optional[str] = None,
        ui_description: Optional[str] = None,
        include_schema: bool = True,
        include_examples: bool = True,
        allowed_components: Optional[Sequence[str]] = None,
        client_ui_capabilities: Optional[Mapping[str, Any]] = None,
    ) -> str:
        """Generate an A2UI system prompt combining role, workflow, schema, and examples."""
        active = self.resolve_active_catalogs(client_ui_capabilities)
        if allowed_components:
            pruner = ComponentPruningTransformer(
                allowed_components=[str(c).strip() for c in allowed_components if str(c).strip()]
            )
            active = [pruner.transform(cat) for cat in active]

        processor = self.build_processor(catalogs=active, include_examples=include_examples)
        sections: list[str] = [
            f"## Role\n{role_description or _DEFAULT_UNIVERSAL_ROLE}",
            f"## Workflow\n{workflow_description or _DEFAULT_UNIVERSAL_WORKFLOW}",
            f"## UI Guidelines\n{ui_description or _DEFAULT_UNIVERSAL_UI_DESC}",
        ]
        if self.inference_format == "express":
            if include_schema:
                sections.append(processor.prompt_snippet)
            return "\n\n".join(sections)

        prompt_gen = processor.format.prompt_generator
        if isinstance(prompt_gen, DirectJsonPromptGenerator):
            if include_schema:
                sections.append(prompt_gen.generate_base_rules())
                if self.protocol_version == ProtocolVersion.V1_0:
                    sections.append(_V1_HARD_CONSTRAINTS_RULE)
                catalog_schema = prompt_gen.generate_catalog_instructions(include_schema=True)
                if catalog_schema:
                    sections.append(catalog_schema)
            if include_examples:
                ex_str = prompt_gen.generate_examples(validate=False)
                if ex_str:
                    sections.append(f"## Examples\n{ex_str}")
        elif include_schema:
            sections.append(processor.prompt_snippet)
        return "\n\n".join(sections)

    def generate_tool_mode_instruction(
        self,
        *,
        role_description: Optional[str] = None,
        workflow_description: Optional[str] = None,
    ) -> str:
        """Concise, cache-stable instruction for `hybrid` / `tool` mode without duplicating full Schema."""
        lines = [
            "## A2UI Interactive UI Card Tool (`generate_a2ui`)",
            (
                role_description
                or "When structured cards, comparison options, forms, tables, or voice/script summaries "
                "improve clarity, you may call the `generate_a2ui` tool to render an interactive UI surface."
            ),
            (
                workflow_description
                or "- First stream your complete Markdown text answer to the user, THEN call `generate_a2ui` "
                "(so the user already has full readable results even if card rendering fails or degrades).\n"
                "- Do NOT emit raw `<a2ui-json>` or `<a2ui>` blocks in plain text when `generate_a2ui` is available.\n"
                "- Ask `generate_a2ui` for a compact interactive summary card (<= 20 components, passing real IDs/URLs in `changes` and avoiding repeating full script paragraphs already printed in text).\n"
                "- If `generate_a2ui` returns `degraded_to_text: true` or an error, do NOT call `generate_a2ui` again; "
                "briefly note that the UI card fell back to text display and finish your response."
            ),
        ]
        return "\n".join(lines)


_V1_ENVELOPE_ALIASES: dict[str, str] = {
    "@catalogId": "catalogId",
    "@accessibility": "accessibility",
    "@metadata": "metadata",
    "@checks": "checks",
}


def normalize_a2ui_operations_for_wire(
    operations: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Return deep-copied A2UI operations with normalized v1.0 version strings and envelope keys."""
    normalized: list[dict[str, Any]] = []
    for raw_op in operations:
        op = copy.deepcopy(dict(raw_op))
        ver = op.get("version")
        if isinstance(ver, str) and ver.strip() in ("v1.0", "v1"):
            op["version"] = "1.0"
        if str(op.get("version") or "") == "1.0":
            for msg_key in ("createSurface", "updateComponents"):
                body = op.get(msg_key)
                if isinstance(body, dict) and isinstance(body.get("components"), list):
                    for comp in body["components"]:
                        if isinstance(comp, dict):
                            for alias_key, std_key in _V1_ENVELOPE_ALIASES.items():
                                if alias_key in comp:
                                    val = comp.pop(alias_key)
                                    comp.setdefault(std_key, val)
        normalized.append(op)
    return normalized


class A2uiStreamTagFilter:
    """Streaming-safe filter stripping `<a2ui-json>`, `<a2ui-express>`, and `<a2ui>` blocks from AG-UI text events."""

    _MAX_OPEN_LEN = max(len(t) for t in _A2UI_OPEN_TAGS)

    def __init__(
        self,
        *,
        progress_interval_seconds: float = 2.5,
        progress_message_id: str = "act_a2ui_inline_progress",
    ) -> None:
        self._buf: dict[str, str] = {}
        self._close_tag: dict[str, Optional[str]] = {}
        self._progress_interval_seconds = max(0.0, float(progress_interval_seconds))
        self._progress_message_id = progress_message_id
        self._suppress_started_at: dict[str, float] = {}
        self._last_progress_at: dict[str, float] = {}
        self._suppressed_chars: dict[str, int] = {}

    def _feed_text(self, key: str, delta: str) -> tuple[str, Optional[ActivitySnapshotEvent]]:
        buf = self._buf.get(key, "") + delta
        close_tag = self._close_tag.get(key)
        out_parts: list[str] = []
        progress_evt: Optional[ActivitySnapshotEvent] = None

        while buf:
            if close_tag is not None:
                lower_buf = buf.lower()
                end_idx = lower_buf.find(close_tag)
                if end_idx == -1:
                    self._suppressed_chars[key] = self._suppressed_chars.get(key, 0) + len(delta)
                    now = time.monotonic()
                    started = self._suppress_started_at.setdefault(key, now)
                    last_sent = self._last_progress_at.setdefault(key, started)
                    if (
                        self._progress_interval_seconds > 0
                        and (now - last_sent) >= self._progress_interval_seconds
                    ):
                        self._last_progress_at[key] = now
                        progress_evt = ActivitySnapshotEvent(
                            type=EventType.ACTIVITY_SNAPSHOT,
                            message_id=self._progress_message_id,
                            activity_type="PROGRESS",
                            content={
                                "phase": "a2ui_generating",
                                "status": "in_progress",
                                "message": "正在生成界面卡片…",
                                "elapsedSeconds": round(now - started, 1),
                                "bufferedChars": self._suppressed_chars.get(key, 0),
                            },
                            replace=True,
                        )
                    keep = len(close_tag) - 1
                    buf = buf[-keep:] if len(buf) > keep else buf
                    break
                buf = buf[end_idx + len(close_tag) :]
                if buf.startswith("\r\n"):
                    buf = buf[2:]
                elif buf.startswith("\n"):
                    buf = buf[1:]
                close_tag = None
                self._suppress_started_at.pop(key, None)
                self._last_progress_at.pop(key, None)
                self._suppressed_chars.pop(key, None)
                continue

            lower_buf = buf.lower()
            best_idx = -1
            best_tag = ""
            for tag in _A2UI_OPEN_TAGS:
                idx = lower_buf.find(tag)
                if idx != -1 and (best_idx == -1 or idx < best_idx):
                    best_idx = idx
                    best_tag = tag
            if best_idx != -1:
                if best_idx > 0:
                    out_parts.append(buf[:best_idx])
                buf = buf[best_idx + len(best_tag) :]
                close_tag = _A2UI_CLOSE_TAGS[best_tag]
                now = time.monotonic()
                self._suppress_started_at[key] = now
                self._last_progress_at[key] = now
                self._suppressed_chars[key] = len(buf)
                continue

            # Hold back any trailing partial prefix of an opening tag (e.g. "<a2ui")
            hold = 0
            tail_limit = min(len(buf), self._MAX_OPEN_LEN - 1)
            for k in range(tail_limit, 0, -1):
                suffix = lower_buf[-k:]
                if any(tag.startswith(suffix) for tag in _A2UI_OPEN_TAGS):
                    hold = k
                    break
            if hold > 0:
                if len(buf) > hold:
                    out_parts.append(buf[:-hold])
                buf = buf[-hold:]
            else:
                out_parts.append(buf)
                buf = ""
            break

        self._buf[key] = buf
        self._close_tag[key] = close_tag
        return "".join(out_parts), progress_evt

    def _flush(self, key: str) -> str:
        close_tag = self._close_tag.pop(key, None)
        rem = self._buf.pop(key, "")
        self._suppress_started_at.pop(key, None)
        self._last_progress_at.pop(key, None)
        self._suppressed_chars.pop(key, None)
        if close_tag is not None:
            return ""
        return rem

    def process(self, event: Any) -> list[Any]:
        etype = getattr(event, "type", None)
        if etype == EventType.TEXT_MESSAGE_CONTENT:
            msg_id = str(getattr(event, "message_id", None) or "__default__")
            cleaned, progress_evt = self._feed_text(msg_id, str(getattr(event, "delta", "") or ""))
            out: list[Any] = []
            if cleaned:
                out.append(event.model_copy(update={"delta": cleaned}))
            if progress_evt is not None:
                out.append(progress_evt)
            return out
        if etype == EventType.TEXT_MESSAGE_CHUNK:
            msg_id = str(getattr(event, "message_id", None) or "__chunk__")
            delta = getattr(event, "delta", None)
            if not delta:
                return [event]
            cleaned, progress_evt = self._feed_text(msg_id, str(delta))
            out = []
            if cleaned:
                out.append(event.model_copy(update={"delta": cleaned}))
            if progress_evt is not None:
                out.append(progress_evt)
            return out
        if etype == EventType.TEXT_MESSAGE_END:
            msg_id = str(getattr(event, "message_id", None) or "__default__")
            flushed = self._flush(msg_id)
            out = []
            if flushed:
                from ag_ui.core import TextMessageContentEvent

                out.append(
                    TextMessageContentEvent(
                        type=EventType.TEXT_MESSAGE_CONTENT,
                        message_id=msg_id,
                        delta=flushed,
                    )
                )
            out.append(event)
            return out
        return [event]


def _normalize_inline_a2ui_versions(raw: str) -> str:
    """Normalize `'version': 'v1.0'` / `'v1'` to `'1.0'` inside inline JSON blocks."""
    return re.sub(
        r'("version"\s*:\s*")v1(?:\.0)?(")',
        r"\g<1>1.0\g<2>",
        raw,
    )


def _fallback_catalogs_for_version_hint(
    raw: str, active: Sequence[CatalogApi]
) -> Optional[list[CatalogApi]]:
    active_pv = to_protocol_version(active[0].protocol_version)
    if '"version"' in raw and '"v0.9"' in raw and active_pv != ProtocolVersion.V0_9:
        return [
            get_builtin_catalog("universal", "v0.9"),
            get_builtin_catalog("basic", "v0.9"),
        ]
    if (
        '"version"' in raw
        and ('"1.0"' in raw or '"v1.0"' in raw)
        and active_pv != ProtocolVersion.V1_0
    ):
        return [
            get_builtin_catalog("universal", "1.0"),
            get_builtin_catalog("basic", "1.0"),
        ]
    return None


def parse_a2ui_response_parts(
    llm_output_text: str,
    *,
    catalogs: Sequence[CatalogApi],
    inference_format: str = "direct_json",
    surface_id: str = "main",
    fallback_text: Optional[str] = None,
) -> tuple[list[str], list[dict[str, Any]], list[str]]:
    """Parse and validate LLM text for A2UI blocks (`<a2ui-json>`, `<a2ui-express>`, or bare JSON).

    Returns `(text_chunks, validated_a2ui_messages, validation_errors)`.
    """
    raw = (llm_output_text or "").strip()
    if not raw:
        return ([fallback_text] if fallback_text else []), [], []

    normalized_raw = _normalize_inline_a2ui_versions(raw)
    active = list(catalogs)
    pv = to_protocol_version(active[0].protocol_version)
    fmt = (inference_format or "direct_json").strip().lower()
    factory = (
        ExpressFormatFactory(surface_id=surface_id, version=pv.value)
        if fmt == "express"
        else DirectJsonFormatFactory()
    )
    processor = A2uiRequestProcessor(catalogs=active, format_factory=factory)

    has_tags = processor.format.create_parser().has_format_content(normalized_raw)
    if not has_tags and fmt == "direct_json":
        # Check if bare JSON payload looks like A2UI message(s).
        stripped = normalized_raw
        if stripped.startswith("```"):
            lines = stripped.splitlines()
            if len(lines) >= 3 and lines[-1].strip() == "```":
                stripped = "\n".join(lines[1:-1]).strip()
        try:
            candidate = read_json(stripped)
            msgs = candidate if isinstance(candidate, list) else [candidate]
            if msgs and all(
                isinstance(m, dict)
                and any(
                    k in m
                    for k in (
                        "createSurface",
                        "updateComponents",
                        "updateDataModel",
                        "deleteSurface",
                        "beginRendering",
                        "surfaceUpdate",
                        "dataModelUpdate",
                    )
                )
                for m in msgs
            ):
                norm_msgs = normalize_a2ui_operations_for_wire(msgs)
                try:
                    validate_payload(active, norm_msgs)
                except A2uiError:
                    fb = _fallback_catalogs_for_version_hint(normalized_raw, active)
                    if fb is None:
                        raise
                    validate_payload(fb, norm_msgs)
                return [], norm_msgs, []
        except A2uiError as exc:
            return ([fallback_text] if fallback_text else []), [], [str(exc)]
        except Exception:
            return [raw], [], []
        return [raw], [], []

    if not has_tags:
        return [raw], [], []

    try:
        parts = processor.parse_response(normalized_raw, wrapped=True)
    except A2uiError as exc:
        fb = (
            _fallback_catalogs_for_version_hint(normalized_raw, active)
            if fmt == "direct_json"
            else None
        )
        if fb is not None:
            try:
                fb_proc = A2uiRequestProcessor(
                    catalogs=fb, format_factory=DirectJsonFormatFactory()
                )
                parts = fb_proc.parse_response(normalized_raw, wrapped=True)
            except A2uiError:
                parts = None
        else:
            parts = None
        if parts is None:
            partial_texts = [
                p.text.strip()
                for p in (getattr(exc, "partial_results", None) or ())
                if isinstance(p, TextPart) and p.text.strip()
            ]
            if not partial_texts and fallback_text:
                partial_texts = [fallback_text]
            return partial_texts, [], [str(exc)]

    texts: list[str] = []
    messages: list[dict[str, Any]] = []
    for part in parts:
        if isinstance(part, TextPart) and part.text.strip():
            texts.append(part.text.strip())
        elif isinstance(part, A2uiPart):
            messages.extend(normalize_a2ui_operations_for_wire(to_message_dicts(part.a2ui)))
    if not texts and not messages and fallback_text:
        texts.append(fallback_text)
    return texts, messages, []


def strip_a2ui_tags(text: str) -> str:
    """Remove `<a2ui-json>...</a2ui-json>` / `<a2ui-express>...</a2ui-express>` blocks from prose."""
    return _A2UI_TAG_BLOCK_RE.sub("", text or "").strip()


def a2ui_messages_to_a2a_parts(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Wrap validated A2UI messages into A2A `DataPart`s with `mimeType=application/json+a2ui`."""
    return [
        {
            "kind": "data",
            "data": dict(msg),
            "metadata": {"mimeType": A2UI_MIME_TYPE},
        }
        for msg in messages
    ]


def validate_a2ui_operations(
    operations: Sequence[Mapping[str, Any]],
    *,
    catalogs: Optional[Sequence[CatalogApi]] = None,
) -> dict[str, Any]:
    """Validate an `a2ui_operations` sequence using official `a2ui-core` + `ag-ui-a2ui-toolkit`."""
    ops = normalize_a2ui_operations_for_wire(operations)
    if not ops:
        return {
            "valid": False,
            "errors": [{"code": "empty_operations", "path": "a2ui_operations", "message": "Empty operations list"}],
        }

    # Determine version from operations (defaulting to A2UI 1.0)
    version_str = str(ops[0].get("version") or "1.0")
    pv = normalize_a2ui_protocol_version(version_str)
    active = list(catalogs) if catalogs else [get_builtin_catalog("universal", pv.value)]
    if to_protocol_version(active[0].protocol_version) != pv:
        active = [get_builtin_catalog("universal", pv.value), get_builtin_catalog("basic", pv.value)]

    try:
        validate_payload(active, ops)
    except A2uiError as exc:
        return {
            "valid": False,
            "errors": [{"code": "a2ui_schema_error", "path": "a2ui_operations", "message": str(exc)}],
        }

    # Also validate per-surface component tree & data bindings
    surface_components: dict[str, list[dict[str, Any]]] = {}
    surface_data: dict[str, dict[str, Any]] = {}
    surface_catalog_id: dict[str, str] = {}
    for op in ops:
        if isinstance(op.get("createSurface"), dict):
            cs = op["createSurface"]
            sid = str(cs.get("surfaceId") or "main")
            if cs.get("catalogId"):
                surface_catalog_id[sid] = str(cs["catalogId"])
            if isinstance(cs.get("components"), list):
                surface_components[sid] = list(cs["components"])
            if isinstance(cs.get("dataModel"), dict):
                surface_data[sid] = dict(cs["dataModel"])
        elif isinstance(op.get("updateComponents"), dict):
            uc = op["updateComponents"]
            sid = str(uc.get("surfaceId") or "main")
            if isinstance(uc.get("components"), list):
                surface_components[sid] = list(uc["components"])
        elif isinstance(op.get("updateDataModel"), dict):
            udm = op["updateDataModel"]
            sid = str(udm.get("surfaceId") or "main")
            if udm.get("path", "/") == "/" and isinstance(udm.get("value"), dict):
                surface_data[sid] = dict(udm["value"])

    by_id = {cat.catalog_id: cat.to_json() for cat in active}
    for sid, comps in surface_components.items():
        cat_doc = by_id.get(surface_catalog_id.get(sid, "")) or active[0].to_json()
        data = surface_data.get(sid, {})
        if pv == ProtocolVersion.V1_0:
            res = validate_v1_components(
                components=comps,
                data=data,
                catalog=cat_doc,
                validate_schema=False,
            )
        else:
            res = validate_a2ui_components(
                components=comps,
                data=data,
                catalog=cat_doc,
                validate_bindings=True,
            )
        if not res["valid"]:
            return res

    return {"valid": True, "errors": []}


def extract_a2ui_operations_from_payload(raw_payload: Any) -> Optional[list[dict[str, Any]]]:
    """Unwrap an `a2ui_operations` list from tool result dicts/JSON strings."""
    cur = raw_payload
    for _ in range(3):
        if isinstance(cur, str):
            try:
                cur = json.loads(cur)
            except (ValueError, TypeError):
                return None
        if isinstance(cur, Mapping):
            ops = cur.get(A2UI_OPERATIONS_KEY)
            if isinstance(ops, list) and ops:
                return [dict(o) for o in ops if isinstance(o, Mapping)]
            inner = cur.get("result")
            if isinstance(inner, (str, Mapping)):
                cur = inner
                continue
        return None
    return None


def group_a2ui_messages_by_surface(
    messages: Sequence[Mapping[str, Any]],
    *,
    default_surface_id: str = "main",
) -> dict[str, list[dict[str, Any]]]:
    """Group validated A2UI messages by `surfaceId` while preserving chronological order."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for msg in messages:
        sid = default_surface_id
        for key in (
            "createSurface",
            "updateComponents",
            "updateDataModel",
            "deleteSurface",
            "beginRendering",
            "surfaceUpdate",
            "dataModelUpdate",
        ):
            body = msg.get(key)
            if isinstance(body, Mapping) and body.get("surfaceId"):
                sid = str(body["surfaceId"])
                break
        grouped.setdefault(sid, []).append(dict(msg))
    return grouped


def build_a2ui_surface_snapshot_event(
    *,
    message_id: str,
    operations: Sequence[Mapping[str, Any]],
    inference_format: Optional[str] = None,
) -> ActivitySnapshotEvent:
    """Build the standard AG-UI `ACTIVITY_SNAPSHOT` (`activityType="a2ui-surface"`)."""
    content: dict[str, Any] = {
        A2UI_OPERATIONS_KEY: [dict(op) for op in operations],
    }
    if inference_format:
        content["inferenceFormat"] = inference_format
    return ActivitySnapshotEvent(
        type=EventType.ACTIVITY_SNAPSHOT,
        message_id=message_id,
        activity_type=A2UI_ACTIVITY_TYPE,
        content=content,
        replace=True,
    )


A2UI_RUN_RUNTIME_CONTEXT: ContextVar[Optional[dict[str, Any]]] = ContextVar(
    "saas_a2ui_run_runtime_context",
    default=None,
)


@contextmanager
def bind_a2ui_run_runtime(
    *,
    run_deadline_monotonic: Optional[float] = None,
    run_id: Optional[str] = None,
) -> Iterator[dict[str, Any]]:
    """Bind per-Run A2UI budget and call counter onto the active async context."""
    state: dict[str, Any] = {
        "run_deadline_monotonic": run_deadline_monotonic,
        "run_id": run_id,
        "call_count": 0,
    }
    token = A2UI_RUN_RUNTIME_CONTEXT.set(state)
    try:
        yield state
    finally:
        A2UI_RUN_RUNTIME_CONTEXT.reset(token)


class _MeteredA2uiLlm(BaseLlm):
    """Thin `BaseLlm` proxy for `A2UISubAgentTool` that delegates to `inner`, applies budgets, and meters usage."""

    model: str = "a2ui-subagent-model"
    inner: Any
    subagent_max_tokens: Optional[int] = 4096
    subagent_reasoning_effort: Optional[str] = "none"

    model_config = ConfigDict(arbitrary_types_allowed=True)

    def _normalized_reasoning_effort(self) -> Optional[str]:
        from saas_agent.agent_runtime.model_router import _normalize_effort_value

        return _normalize_effort_value(self.subagent_reasoning_effort)

    def _apply_subagent_model_overrides(self, llm_request: LlmRequest) -> LlmRequest:
        from saas_agent.agent_runtime.model_router import _OPENAI_ADK_VALID_EFFORTS

        cfg = getattr(llm_request, "config", None)
        if cfg is None:
            return llm_request
        updates: dict[str, Any] = {}
        new_cfg = cfg
        if self.subagent_max_tokens is not None and getattr(cfg, "max_output_tokens", None) is None:
            new_cfg = new_cfg.model_copy(update={"max_output_tokens": int(self.subagent_max_tokens)})

        eff = self._normalized_reasoning_effort()
        inner_cls_name = type(self.inner).__name__
        is_openai_chat = hasattr(self.inner, "default_reasoning_effort") or (
            "OpenAI" in inner_cls_name and "Responses" not in inner_cls_name
        )
        if eff and eff in _OPENAI_ADK_VALID_EFFORTS and is_openai_chat:
            from google.adk.integrations.openai._openai_common import OpenAIGenerateContentConfig

            dump = new_cfg.model_dump(exclude_none=True)
            dump.pop("thinking_config", None)
            dump["effort"] = eff
            new_cfg = OpenAIGenerateContentConfig.model_validate(dump)

        if new_cfg is not cfg:
            updates["config"] = new_cfg
            return llm_request.model_copy(update=updates)
        return llm_request

    async def generate_content_async(
        self,
        llm_request: LlmRequest,
        stream: bool = False,
    ) -> AsyncGenerator[LlmResponse, None]:
        from contextlib import nullcontext

        from saas_agent.agent_runtime.model_router import bind_openai_reasoning_override
        from saas_agent.agent_runtime.plugins import get_current_compaction_observer

        effective_req = self._apply_subagent_model_overrides(llm_request)
        observer = get_current_compaction_observer()
        eff = self._normalized_reasoning_effort()
        cm = (
            bind_openai_reasoning_override(effort=eff, budget_tokens=None)
            if eff
            else nullcontext()
        )
        with cm:
            async for resp in self.inner.generate_content_async(effective_req, stream=stream):
                if not getattr(resp, "partial", False):
                    usage = getattr(resp, "usage_metadata", None)
                    if usage is not None and observer is not None and observer.usage_totals is not None:
                        observer.usage_totals.accumulate_usage(usage)
                yield resp


_A2UI_TRANSIENT_LLM_ERROR_MARKERS: tuple[str, ...] = (
    "temporarily unavailable",
    "service unavailable",
    "overloaded",
    "rate limit",
    "too many requests",
    "bad gateway",
    "gateway timeout",
    "connection reset",
    "stream failed",
    "remoteprotocolerror",
    "readerror",
    "upstream",
)


def _is_transient_a2ui_llm_error(exc: BaseException) -> bool:
    """Return True when an A2UI sub-agent LLM/stream failure is transient and worth retrying."""
    if isinstance(exc, (asyncio.CancelledError, GeneratorExit, KeyboardInterrupt)):
        return False

    from saas_agent.agent_runtime.model_router import is_transient_openai_stream_error

    if is_transient_openai_stream_error(exc, stream_opened=True):
        return True

    status_code = getattr(exc, "status_code", None)
    if status_code is None:
        raw_code = getattr(exc, "code", None)
        if isinstance(raw_code, int) and not isinstance(raw_code, bool):
            status_code = raw_code

    if isinstance(status_code, int) and not isinstance(status_code, bool):
        if 400 <= status_code < 500 and status_code not in (408, 429):
            return False
        if status_code in (408, 429) or status_code >= 500:
            return True

    msg = str(exc).lower()
    return any(marker in msg for marker in _A2UI_TRANSIENT_LLM_ERROR_MARKERS)


class SaasA2UISubAgentTool(A2UISubAgentTool):
    """Hardened A2UI subagent tool with static prefix caching, local auto-repair, timeouts, and graceful fallback."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        super().__init__(cfg)
        self._attempt_timeout_seconds = float(cfg.get("attempt_timeout_seconds") or 50.0)
        self._total_timeout_seconds = float(cfg.get("total_timeout_seconds") or 95.0)
        self._max_calls_per_run = int(cfg.get("max_calls_per_run") or 2)
        self._min_remaining_run_seconds = float(cfg.get("min_remaining_run_seconds") or 60.0)
        self._heartbeat_interval_seconds = float(cfg.get("heartbeat_interval_seconds") or 2.5)
        raw_backoff = cfg.get("llm_retry_backoff_seconds")
        self._llm_retry_backoff_seconds = float(0.8 if raw_backoff is None else raw_backoff)

    @staticmethod
    def _extract_subagent_conversation(events: Sequence[Any]) -> list[types.Content]:
        """Extract conversational text turns including assistant text emitted alongside tool calls.

        Upstream ``A2UISubAgentTool._conversation_contents`` drops any event containing a
        ``FunctionCall``, which discards the parent agent's text-first response (e.g., real
        catalog ``voice_id`` and ``sample_url`` picks) when the model emits text +
        ``generate_a2ui`` in the same ADK event.
        """
        contents: list[types.Content] = []
        for ev in events:
            if getattr(ev, "partial", False):
                continue
            content = getattr(ev, "content", None)
            parts = getattr(content, "parts", None)
            if not parts:
                continue
            has_responses = (
                bool(ev.get_function_responses())
                if hasattr(ev, "get_function_responses")
                else any(getattr(p, "function_response", None) is not None for p in parts)
            )
            if has_responses:
                continue
            text_parts = [
                types.Part(text=str(p.text))
                for p in parts
                if getattr(p, "text", None) and getattr(p, "thought", None) is not True
            ]
            if text_parts:
                contents.append(
                    types.Content(
                        role=getattr(content, "role", None) or "user",
                        parts=text_parts,
                    )
                )
        return contents

    def for_run(
        self, event_queue: Any, *, inference_format: Optional[str] = None
    ) -> "SaasA2UISubAgentTool":
        from ag_ui_adk.a2ui_tool import _A2UI_AUTOINJECT_ATTR, validate_inference_format

        cfg = dict(self._cfg)
        if inference_format is not None:
            cfg["inference_format"] = validate_inference_format(inference_format)
        clone = SaasA2UISubAgentTool(cfg)
        clone.event_queue = event_queue
        if getattr(self, _A2UI_AUTOINJECT_ATTR, False):
            setattr(clone, _A2UI_AUTOINJECT_ATTR, True)
        return clone

    async def _emit_event(self, event: Any) -> None:
        if self.event_queue is not None:
            await self.event_queue.put(event)

    async def _emit_progress_snapshot(
        self,
        *,
        activity_key: str,
        attempt: int,
        max_attempts: int,
        started_at: float,
        status: str = "in_progress",
        message: Optional[str] = None,
        retry_reason: Optional[str] = None,
    ) -> None:
        elapsed = round(max(0.0, time.monotonic() - started_at), 1)
        if message is None:
            if attempt <= 1:
                message = (
                    f"正在生成界面卡片（{int(elapsed)}s）…"
                    if elapsed >= 1.0
                    else "正在生成界面卡片…"
                )
            elif retry_reason == "llm_error":
                message = f"上游服务波动，正在重试生成界面卡片（第 {attempt}/{max_attempts} 次）…"
            else:
                message = f"界面校验未通过，正在重新生成（第 {attempt}/{max_attempts} 次）…"
        await self._emit_event(
            ActivitySnapshotEvent(
                type=EventType.ACTIVITY_SNAPSHOT,
                activity_type="PROGRESS",
                message_id=f"a2ui_progress_{activity_key}",
                content={
                    "phase": "a2ui_generating",
                    "status": status,
                    "attempt": attempt,
                    "maxAttempts": max_attempts,
                    "elapsedSeconds": elapsed,
                    "message": message,
                },
                replace=True,
            )
        )

    @staticmethod
    def _degraded_payload(
        *,
        reason_code: str,
        message: str,
        attempts: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": "degraded",
            "code": reason_code,
            "degraded_to_text": True,
            "reason": reason_code,
            "message": message,
        }
        if attempts is not None:
            payload["attempts"] = attempts
        return payload

    def _log_metrics(
        self,
        *,
        run_id: Optional[str],
        intent: str,
        attempts_used: int,
        total_ms: float,
        per_attempt_ms: list[float],
        failure_categories: list[str],
        repaired: bool,
        repair_actions: list[str],
        degraded: bool,
        degraded_reason: Optional[str],
    ) -> None:
        log_fn = logger.warning if (attempts_used >= 3 or degraded) else logger.info
        log_fn(
            "a2ui_generation_metrics run_id=%s intent=%s attempts=%d total_ms=%.1f "
            "per_attempt_ms=%s failures=%s repaired=%s repair_actions=%s degraded=%s reason=%s",
            run_id or "-",
            intent,
            attempts_used,
            total_ms,
            [round(x, 1) for x in per_attempt_ms],
            failure_categories,
            repaired,
            repair_actions,
            degraded,
            degraded_reason or "-",
        )

    @staticmethod
    def _build_retry_feedback_text(
        last_errors: Sequence[Mapping[str, Any]],
        accumulated_categories: Sequence[str],
    ) -> str:
        from ag_ui_a2ui_toolkit import format_validation_errors

        lines: list[str] = [
            "Previous attempt failed A2UI validation. Fix ALL errors below and regenerate:"
        ]
        if last_errors:
            lines.append(format_validation_errors(list(last_errors)))
        prohibitions = [
            _PROHIBITION_TEXT_BY_CATEGORY[cat]
            for cat in accumulated_categories
            if cat in _PROHIBITION_TEXT_BY_CATEGORY
        ]
        if prohibitions:
            lines.append("MANDATORY CUMULATIVE CONSTRAINTS (violated in prior attempts):")
            lines.extend(f"- {p}" for p in prohibitions)
        return "\n".join(lines)

    async def _run_direct_json_attempt(
        self,
        *,
        prompt: str,
        attempt_conversation: list[Any],
    ) -> Optional[dict[str, Any]]:
        """Run one direct_json subagent attempt and return parsed `render_a2ui` args if called."""
        llm_request = self._build_llm_request(prompt, attempt_conversation)
        final_args: Optional[dict[str, Any]] = None
        async with aclosing(
            self._model.generate_content_async(llm_request, stream=True)
        ) as responses:
            async for response in responses:
                fc = self._extract_render_fc(response)
                if fc is not None and getattr(fc, "args", None):
                    final_args = self._coerce_freeform_args(dict(fc.args))
        return final_args

    async def run_async(self, *, args: dict[str, Any], tool_context: Any) -> Any:
        intent = str(args.get("intent") or "create")
        target_surface_id = args.get("target_surface_id")
        changes = args.get("changes")
        t_start = time.monotonic()

        rt_ctx = A2UI_RUN_RUNTIME_CONTEXT.get()
        run_id = rt_ctx.get("run_id") if isinstance(rt_ctx, dict) else None
        deadline = rt_ctx.get("run_deadline_monotonic") if isinstance(rt_ctx, dict) else None

        if isinstance(rt_ctx, dict):
            call_count = int(rt_ctx.get("call_count") or 0)
            if call_count >= self._max_calls_per_run:
                self._log_metrics(
                    run_id=run_id,
                    intent=intent,
                    attempts_used=0,
                    total_ms=(time.monotonic() - t_start) * 1000.0,
                    per_attempt_ms=[],
                    failure_categories=[],
                    repaired=False,
                    repair_actions=[],
                    degraded=True,
                    degraded_reason="a2ui_call_limit_reached",
                )
                return self._degraded_payload(
                    reason_code="a2ui_call_limit_reached",
                    message=(
                        "已达到单次对话卡片生成调用上限，已降级为文本展示。"
                        "请直接用清晰文本回答用户，不要再次调用 generate_a2ui。"
                    ),
                )
            if deadline is not None:
                remaining = float(deadline) - time.monotonic()
                if remaining < self._min_remaining_run_seconds:
                    self._log_metrics(
                        run_id=run_id,
                        intent=intent,
                        attempts_used=0,
                        total_ms=(time.monotonic() - t_start) * 1000.0,
                        per_attempt_ms=[],
                        failure_categories=[],
                        repaired=False,
                        repair_actions=[],
                        degraded=True,
                        degraded_reason="a2ui_insufficient_run_budget",
                    )
                    return self._degraded_payload(
                        reason_code="a2ui_insufficient_run_budget",
                        message=(
                            "当前任务剩余执行时间不足，已跳过卡片生成并降级为文本展示。"
                            "请直接用清晰文本回答用户，不要再次调用 generate_a2ui。"
                        ),
                    )
            rt_ctx["call_count"] = call_count + 1

        effective_total_timeout = self._total_timeout_seconds
        if deadline is not None:
            remaining = max(5.0, float(deadline) - time.monotonic() - 15.0)
            effective_total_timeout = min(effective_total_timeout, remaining)

        if self._inference_format == "express":
            express_activity_key = (
                getattr(tool_context, "function_call_id", None)
                or f"a2ui-express-{uuid.uuid4().hex[:8]}"
            )
            try:
                async with asyncio.timeout(effective_total_timeout):
                    return await super().run_async(args=args, tool_context=tool_context)
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                await self._emit_progress_snapshot(
                    activity_key=express_activity_key,
                    attempt=1,
                    max_attempts=1,
                    started_at=t_start,
                    status="degraded",
                    message="卡片生成超时，已切换为文本展示",
                )
                self._log_metrics(
                    run_id=run_id,
                    intent=intent,
                    attempts_used=1,
                    total_ms=(time.monotonic() - t_start) * 1000.0,
                    per_attempt_ms=[],
                    failure_categories=["attempt_timeout"],
                    repaired=False,
                    repair_actions=[],
                    degraded=True,
                    degraded_reason="a2ui_total_timeout",
                )
                return self._degraded_payload(
                    reason_code="a2ui_total_timeout",
                    message=(
                        "界面卡片生成超时，已降级为文本展示。"
                        "请直接用清晰文本输出完整结果并简要说明，不要再次调用 generate_a2ui。"
                    ),
                )
            except Exception as exc:
                logger.warning(
                    "a2ui_express_llm_error run_id=%s error=%s(%s)",
                    run_id or "-",
                    type(exc).__name__,
                    str(exc)[:300],
                )
                await self._emit_progress_snapshot(
                    activity_key=express_activity_key,
                    attempt=1,
                    max_attempts=1,
                    started_at=t_start,
                    status="degraded",
                    message="卡片生成失败，已切换为文本展示",
                )
                self._log_metrics(
                    run_id=run_id,
                    intent=intent,
                    attempts_used=1,
                    total_ms=(time.monotonic() - t_start) * 1000.0,
                    per_attempt_ms=[],
                    failure_categories=["llm_error"],
                    repaired=False,
                    repair_actions=[],
                    degraded=True,
                    degraded_reason="a2ui_llm_error",
                )
                return self._degraded_payload(
                    reason_code="a2ui_llm_error",
                    message=(
                        "界面卡片生成遇到上游服务异常，已降级为文本展示。"
                        "请直接用清晰文本输出完整结果并简要说明，不要再次调用 generate_a2ui。"
                    ),
                )

        from a2ui.core.schema import ProtocolVersion
        from ag_ui_a2ui_toolkit import prepare_a2ui_request, wrap_error_envelope
        from ag_ui_adk.a2ui_google_sdk import catalog_protocol_version, normalize_catalog_dict, render_catalog_instructions
        from ag_ui_adk.a2ui_protocol import validate_v1_components
        from ag_ui_adk.a2ui_tool import _prior_surface_configuration, _versioned_envelope
        from ag_ui_adk.event_translator import adk_events_to_messages

        events = self._session_events(tool_context)
        messages = self._normalize_a2ui_tool_results(adk_events_to_messages(events))
        base_conversation = self._extract_subagent_conversation(events)
        state, schema_value = self._state_view(tool_context)
        catalog_source = self._catalog if self._catalog is not None else schema_value

        try:
            protocol = catalog_protocol_version(catalog_source)
            if protocol not in (ProtocolVersion.V0_9, ProtocolVersion.V1_0):
                raise ValueError("ADK A2UI requires protocol version 0.9 or 1.0")
        except ValueError as error:
            return self._as_tool_return(wrap_error_envelope(str(error)))

        version = protocol.value
        validation_catalog = normalize_catalog_dict(
            catalog_source, default_catalog_id=self._default_catalog_id
        )
        catalog_id = (validation_catalog or {}).get("catalogId", self._default_catalog_id)

        effective_guidelines = (
            sanitize_v1_a2ui_guidelines(self._guidelines, direct_json=True)
            if protocol == ProtocolVersion.V1_0
            else dict(self._guidelines or {})
        )
        instructions = render_catalog_instructions(
            catalog_source, default_catalog_id=self._default_catalog_id
        )
        if instructions is not None:
            state.setdefault("ag-ui", {})["a2ui_schema"] = instructions

        prep = prepare_a2ui_request(
            intent=intent,
            target_surface_id=target_surface_id,
            changes=changes,
            messages=messages,
            state=state,
            guidelines=effective_guidelines,
        )
        if prep.get("error"):
            return self._as_tool_return(wrap_error_envelope(prep["error"]))
        if prep.get("prior"):
            try:
                prior_version, creation_attributes = _prior_surface_configuration(
                    messages, target_surface_id or self._default_surface_id
                )
                if prior_version != version:
                    raise ValueError(
                        f"Cannot change surface protocol version from {prior_version} "
                        f"to {version}; create a new surface instead"
                    )
                prep["prior_creation_attributes"] = creation_attributes
            except ValueError as error:
                return self._as_tool_return(wrap_error_envelope(str(error)))

        # Keep system prompt (`prep["prompt"]`) 100% static across attempts; inject `changes`
        # on `intent="create"` via trailing user content so KV prefix cache stays intact.
        conversation_with_changes = list(base_conversation)
        if changes and str(changes).strip() and not prep.get("is_update"):
            changes_text = f"## Additional UI Requirements\n{str(changes).strip()}"
            if not conversation_with_changes:
                conversation_with_changes.append(
                    types.Content(
                        role="user",
                        parts=[types.Part(text=f"Generate the requested A2UI surface.\n\n{changes_text}")],
                    )
                )
            else:
                conversation_with_changes.append(
                    types.Content(role="user", parts=[types.Part(text=changes_text)])
                )

        max_attempts = max(1, int((self._recovery or {}).get("maxAttempts", MAX_A2UI_ATTEMPTS)))
        activity_key = (
            getattr(tool_context, "function_call_id", None)
            or f"a2ui-render-{uuid.uuid4().hex[:8]}"
        )
        attempts: list[dict[str, Any]] = []
        per_attempt_ms: list[float] = []
        all_failure_categories: list[str] = []
        last_errors: list[dict[str, Any]] = []
        last_failure_kind: Optional[str] = None
        repaired = False
        repair_actions: list[str] = []
        degraded_reason: Optional[str] = None

        async def _heartbeat_loop(
            attempt_num: int,
            stop_event: asyncio.Event,
            retry_reason: Optional[str],
        ) -> None:
            if self._heartbeat_interval_seconds <= 0:
                return
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(
                        stop_event.wait(), timeout=self._heartbeat_interval_seconds
                    )
                    return
                except TimeoutError:
                    await self._emit_progress_snapshot(
                        activity_key=activity_key,
                        attempt=attempt_num,
                        max_attempts=max_attempts,
                        started_at=t_start,
                        retry_reason=retry_reason,
                    )

        try:
            async with asyncio.timeout(effective_total_timeout):
                for attempt in range(1, max_attempts + 1):
                    attempt_start = time.monotonic()
                    await self._emit_progress_snapshot(
                        activity_key=activity_key,
                        attempt=attempt,
                        max_attempts=max_attempts,
                        started_at=t_start,
                        retry_reason=last_failure_kind,
                    )
                    attempt_conversation = list(conversation_with_changes)
                    if last_errors:
                        feedback_text = self._build_retry_feedback_text(
                            last_errors, all_failure_categories
                        )
                        attempt_conversation.append(
                            types.Content(role="user", parts=[types.Part(text=feedback_text)])
                        )

                    stop_hb = asyncio.Event()
                    hb_task = asyncio.create_task(
                        _heartbeat_loop(attempt, stop_hb, last_failure_kind)
                    )
                    generated_args: Optional[dict[str, Any]] = None
                    timed_out = False
                    attempt_exc: Optional[Exception] = None
                    attempt_exc_transient = False
                    try:
                        async with asyncio.timeout(self._attempt_timeout_seconds):
                            generated_args = await self._run_direct_json_attempt(
                                prompt=prep["prompt"],
                                attempt_conversation=attempt_conversation,
                            )
                    except asyncio.CancelledError:
                        raise
                    except TimeoutError:
                        timed_out = True
                        generated_args = None
                    except Exception as exc:
                        attempt_exc = exc
                        attempt_exc_transient = _is_transient_a2ui_llm_error(exc)
                        generated_args = None
                        logger.warning(
                            "a2ui_subagent_llm_error run_id=%s attempt=%d/%d transient=%s error=%s(%s)",
                            run_id or "-",
                            attempt,
                            max_attempts,
                            attempt_exc_transient,
                            type(exc).__name__,
                            str(exc)[:300],
                        )
                    finally:
                        stop_hb.set()
                        hb_task.cancel()
                        try:
                            await hb_task
                        except (asyncio.CancelledError, Exception):
                            pass

                    attempt_elapsed_ms = (time.monotonic() - attempt_start) * 1000.0
                    per_attempt_ms.append(attempt_elapsed_ms)

                    if attempt_exc is not None:
                        validation_res: dict[str, Any] = {
                            "valid": False,
                            "errors": [
                                {
                                    "code": "a2ui_llm_error",
                                    "path": "llm",
                                    "message": (
                                        f"Sub-agent LLM call failed ({type(attempt_exc).__name__}): "
                                        f"{str(attempt_exc)[:300]}"
                                    ),
                                }
                            ],
                        }
                        record = {
                            "attempt": attempt,
                            "ok": False,
                            "errors": list(validation_res["errors"]),
                            "inference_format": self._inference_format,
                        }
                        attempts.append(record)
                        if self._on_a2ui_attempt:
                            self._on_a2ui_attempt(record)
                        if "llm_error" not in all_failure_categories:
                            all_failure_categories.append("llm_error")
                        last_failure_kind = "llm_error"
                        if attempt_exc_transient and attempt < max_attempts:
                            backoff = min(2.5, max(0.0, self._llm_retry_backoff_seconds) * attempt)
                            if backoff > 0:
                                await asyncio.sleep(backoff)
                            continue
                        degraded_reason = "a2ui_llm_error"
                        break

                    if timed_out:
                        validation_res = {
                            "valid": False,
                            "errors": [
                                {
                                    "code": "a2ui_attempt_timeout",
                                    "path": "components",
                                    "message": (
                                        f"Sub-agent attempt {attempt} timed out after "
                                        f"{self._attempt_timeout_seconds:.0f}s"
                                    ),
                                }
                            ],
                        }
                    elif not generated_args:
                        validation_res = {
                            "valid": False,
                            "errors": [
                                {
                                    "code": "empty_components",
                                    "path": "components",
                                    "message": "Sub-agent did not call render_a2ui",
                                }
                            ],
                        }
                    else:
                        attempt_tool_call_id = f"a2ui-render-{uuid.uuid4().hex[:8]}"
                        await self._emit_event(
                            ToolCallStartEvent(
                                type=EventType.TOOL_CALL_START,
                                tool_call_id=attempt_tool_call_id,
                                tool_call_name="render_a2ui",
                            )
                        )
                        await self._emit_event(
                            ToolCallArgsEvent(
                                type=EventType.TOOL_CALL_ARGS,
                                tool_call_id=attempt_tool_call_id,
                                delta=json.dumps(generated_args),
                            )
                        )
                        await self._emit_event(
                            ToolCallEndEvent(
                                type=EventType.TOOL_CALL_END,
                                tool_call_id=attempt_tool_call_id,
                            )
                        )
                        raw_comps = generated_args.get("components")
                        raw_data = generated_args.get("data")
                        if protocol == ProtocolVersion.V1_0:
                            validation_res = validate_v1_components(
                                components=raw_comps if isinstance(raw_comps, list) else [],
                                data=raw_data if isinstance(raw_data, dict) else {},
                                catalog=validation_catalog,
                                validate_schema=True,
                            )
                            if not validation_res["valid"]:
                                repaired_args, applied = repair_v1_a2ui_args(
                                    generated_args, validation_catalog
                                )
                                if applied:
                                    rep_comps = repaired_args.get("components")
                                    rep_data = repaired_args.get("data")
                                    recheck = validate_v1_components(
                                        components=rep_comps if isinstance(rep_comps, list) else [],
                                        data=rep_data if isinstance(rep_data, dict) else {},
                                        catalog=validation_catalog,
                                        validate_schema=True,
                                    )
                                    if recheck["valid"]:
                                        generated_args = repaired_args
                                        validation_res = recheck
                                        repaired = True
                                        for act in applied:
                                            if act not in repair_actions:
                                                repair_actions.append(act)
                        else:
                            validation_res = validate_a2ui_components(
                                components=raw_comps if isinstance(raw_comps, list) else [],
                                data=raw_data if isinstance(raw_data, dict) else {},
                                catalog=validation_catalog,
                            )

                    record = {
                        "attempt": attempt,
                        "ok": bool(validation_res["valid"]),
                        "errors": list(validation_res["errors"]),
                        "inference_format": self._inference_format,
                    }
                    attempts.append(record)
                    if self._on_a2ui_attempt:
                        self._on_a2ui_attempt(record)

                    if validation_res["valid"]:
                        assert generated_args is not None
                        envelope = _versioned_envelope(
                            version,
                            args=generated_args,
                            is_update=prep["is_update"],
                            target_surface_id=target_surface_id,
                            prior=prep.get("prior"),
                            default_surface_id=self._default_surface_id,
                            default_catalog_id=catalog_id,
                        )
                        await self._emit_progress_snapshot(
                            activity_key=activity_key,
                            attempt=attempt,
                            max_attempts=max_attempts,
                            started_at=t_start,
                            status="completed",
                            message="界面卡片生成完成",
                        )
                        self._log_metrics(
                            run_id=run_id,
                            intent=intent,
                            attempts_used=attempt,
                            total_ms=(time.monotonic() - t_start) * 1000.0,
                            per_attempt_ms=per_attempt_ms,
                            failure_categories=all_failure_categories,
                            repaired=repaired,
                            repair_actions=repair_actions,
                            degraded=False,
                            degraded_reason=None,
                        )
                        return self._as_tool_return(envelope)

                    last_failure_kind = None
                    last_errors = list(validation_res["errors"])
                    for cat in classify_a2ui_errors(last_errors):
                        if cat not in all_failure_categories:
                            all_failure_categories.append(cat)

                if degraded_reason is None:
                    degraded_reason = "a2ui_recovery_exhausted"
        except TimeoutError:
            degraded_reason = "a2ui_total_timeout"
            if "attempt_timeout" not in all_failure_categories:
                all_failure_categories.append("attempt_timeout")

        await self._emit_progress_snapshot(
            activity_key=activity_key,
            attempt=len(attempts),
            max_attempts=max_attempts,
            started_at=t_start,
            status="degraded",
            message="卡片生成失败，已切换为文本展示",
        )
        self._log_metrics(
            run_id=run_id,
            intent=intent,
            attempts_used=len(attempts),
            total_ms=(time.monotonic() - t_start) * 1000.0,
            per_attempt_ms=per_attempt_ms,
            failure_categories=all_failure_categories,
            repaired=repaired,
            repair_actions=repair_actions,
            degraded=True,
            degraded_reason=degraded_reason or "a2ui_degraded_to_text",
        )
        return self._degraded_payload(
            reason_code=degraded_reason or "a2ui_degraded_to_text",
            message=(
                "卡片生成失败或超时，已降级为文本展示。"
                "请直接用清晰文本向用户输出完整结果（音色推荐、脚本拆分等），并简要说明卡片生成失败已用文本展示，不要再次调用 generate_a2ui。"
            ),
            attempts=attempts,
        )


def build_a2ui_subagent_tool(
    *,
    model: BaseLlm,
    schema_manager: SaasA2uiSchemaManager,
    role_description: Optional[str] = None,
    workflow_description: Optional[str] = None,
    ui_description: Optional[str] = None,
    guidelines: Optional[dict[str, str]] = None,
    max_attempts: int = MAX_A2UI_ATTEMPTS,
    attempt_timeout_seconds: float = 50.0,
    total_timeout_seconds: float = 95.0,
    max_calls_per_run: int = 2,
    min_remaining_run_seconds: float = 60.0,
    subagent_max_tokens: Optional[int] = 4096,
    subagent_reasoning_effort: Optional[str] = "none",
) -> SaasA2UISubAgentTool:
    """Build a hardened `SaasA2UISubAgentTool` backed by `SaasA2uiSchemaManager` and `_MeteredA2uiLlm`."""
    primary = schema_manager.get_selected_catalog()
    catalog_doc = primary.to_json()
    catalog_doc.setdefault("protocolVersion", schema_manager.protocol_version.value)

    is_v1 = schema_manager.protocol_version == ProtocolVersion.V1_0
    merged_guidelines: dict[str, Any] = dict(guidelines or {})
    v1_defaults = (
        sanitize_v1_a2ui_guidelines(
            None, direct_json=(schema_manager.inference_format == "direct_json")
        )
        if is_v1
        else {}
    )
    if not merged_guidelines.get("generation_guidelines"):
        gen_base = v1_defaults.get("generation_guidelines") or DEFAULT_GENERATION_GUIDELINES
        extra_guidance = "\n".join(
            part
            for part in (role_description, workflow_description, ui_description)
            if part
        )
        merged_guidelines["generation_guidelines"] = (
            f"{gen_base}\n{extra_guidance}".strip() if extra_guidance else gen_base
        )
    elif is_v1:
        merged_guidelines = sanitize_v1_a2ui_guidelines(
            merged_guidelines,
            direct_json=(schema_manager.inference_format == "direct_json"),
        )
    if not merged_guidelines.get("design_guidelines"):
        merged_guidelines["design_guidelines"] = (
            v1_defaults.get("design_guidelines") or DEFAULT_DESIGN_GUIDELINES
        )

    metered_model = (
        model
        if isinstance(model, _MeteredA2uiLlm)
        else _MeteredA2uiLlm(
            model=str(getattr(model, "model", "a2ui-model")),
            inner=model,
            subagent_max_tokens=subagent_max_tokens,
            subagent_reasoning_effort=subagent_reasoning_effort,
        )
    )

    from ag_ui_a2ui_toolkit import resolve_a2ui_tool_params

    params: dict[str, Any] = {
        "model": metered_model,
        "tool_name": GENERATE_A2UI_TOOL_NAME,
        "catalog": catalog_doc,
        "default_catalog_id": primary.catalog_id,
        "default_surface_id": schema_manager.default_surface_id,
        "guidelines": merged_guidelines,
        "recovery": {"maxAttempts": max(1, int(max_attempts))},
        "inference_format": schema_manager.inference_format,
    }
    cfg = resolve_a2ui_tool_params(params)
    cfg["attempt_timeout_seconds"] = float(attempt_timeout_seconds)
    cfg["total_timeout_seconds"] = float(total_timeout_seconds)
    cfg["max_calls_per_run"] = int(max_calls_per_run)
    cfg["min_remaining_run_seconds"] = float(min_remaining_run_seconds)
    return SaasA2UISubAgentTool(cfg)


def resolve_run_a2ui_inference_format(
    run_input: Optional[RunAgentInput],
    agent_a2ui_cfg: Optional[Mapping[str, Any]] = None,
    *,
    settings: Optional[Settings] = None,
) -> str:
    """Resolve effective A2UI inference format (`direct_json` | `express`) for a Run."""
    if run_input is not None:
        fmt = run_inference_format(run_input, dict(agent_a2ui_cfg or {}))
        if fmt is not None:
            return fmt
    if agent_a2ui_cfg and agent_a2ui_cfg.get("inference_format"):
        val = str(agent_a2ui_cfg["inference_format"]).strip().lower()
        if val in ("direct_json", "express"):
            return val
    cfg = settings or get_settings()
    return (
        "express"
        if str(cfg.a2ui_default_inference_format).strip().lower() == "express"
        else "direct_json"
    )


def extract_a2ui_capabilities_from_agui_input(
    run_input: Optional[RunAgentInput],
) -> Optional[dict[str, Any]]:
    """Extract optional `a2ui_client_capabilities` from `RunAgentInput.forwarded_props`."""
    if run_input is None or not isinstance(run_input.forwarded_props, dict):
        return None
    a2ui_props = run_input.forwarded_props.get("a2ui")
    if isinstance(a2ui_props, Mapping):
        caps = a2ui_props.get("capabilities") or a2ui_props.get("clientCapabilities")
        if isinstance(caps, Mapping):
            return dict(caps)
    return None


def is_a2ui_schema_context_entry(entry: Any) -> bool:
    desc = (
        entry.get("description")
        if isinstance(entry, Mapping)
        else getattr(entry, "description", None)
    )
    return desc == A2UI_SCHEMA_CONTEXT_DESCRIPTION


def build_a2ui_schema_manager_from_cfg(
    a2ui_cfg: Optional[Mapping[str, Any]],
    *,
    settings: Optional[Settings] = None,
) -> Optional[SaasA2uiSchemaManager]:
    """Construct a `SaasA2uiSchemaManager` from an `AgentNodeSpec.a2ui` dict when enabled."""
    if not isinstance(a2ui_cfg, Mapping) or not a2ui_cfg.get("enabled"):
        return None
    cfg = settings or get_settings()
    return SaasA2uiSchemaManager(
        catalog=str(a2ui_cfg.get("catalog") or "universal"),
        protocol_version=str(a2ui_cfg.get("protocol_version") or cfg.a2ui_default_protocol_version),
        inference_format=str(
            a2ui_cfg.get("inference_format") or cfg.a2ui_default_inference_format
        ),
        allowed_components=a2ui_cfg.get("allowed_components"),
        custom_catalogs=a2ui_cfg.get("custom_catalogs"),
        accepts_inline_catalogs=bool(a2ui_cfg.get("accepts_inline_catalogs", False)),
        default_surface_id=str(a2ui_cfg.get("default_surface_id") or "main"),
        settings=cfg,
    )


def collect_agent_a2ui_catalog_ids(agent_cfg: Optional[Mapping[str, Any]]) -> list[str]:
    """Collect A2UI catalog IDs configured across root agent and nested sub-agents."""
    if not isinstance(agent_cfg, Mapping):
        return []
    ids: list[str] = []

    def _visit(node_cfg: Mapping[str, Any]) -> None:
        a2ui_cfg = node_cfg.get("a2ui")
        mgr = build_a2ui_schema_manager_from_cfg(a2ui_cfg)
        if mgr is not None:
            ids.extend(mgr.supported_catalog_ids)
        for sub in node_cfg.get("sub_agents") or ():
            if isinstance(sub, Mapping):
                _visit(sub)
        wf = node_cfg.get("workflow")
        if isinstance(wf, Mapping):
            for node in wf.get("nodes") or ():
                if isinstance(node, Mapping):
                    _visit(node)
        for a2a_entry in node_cfg.get("a2a_agents") or ():
            if isinstance(a2a_entry, Mapping):
                card = a2a_entry.get("agent_card")
                if isinstance(card, Mapping):
                    caps = card.get("capabilities")
                    exts = caps.get("extensions") if isinstance(caps, Mapping) else None
                    if isinstance(exts, list):
                        for ext in exts:
                            if isinstance(ext, Mapping) and str(ext.get("uri") or "").startswith(
                                "https://a2ui.org/a2a-extension/a2ui/"
                            ):
                                params = ext.get("params")
                                if isinstance(params, Mapping):
                                    for cid in params.get("supportedCatalogIds") or ():
                                        if cid:
                                            ids.append(str(cid))

    _visit(agent_cfg)
    return list(dict.fromkeys(ids))


__all__ = [
    "A2UI_ACTIVITY_TYPE",
    "A2UI_EXTENSION_URI_V09",
    "A2UI_EXTENSION_URI_V10",
    "A2UI_MIME_TYPE",
    "A2UI_RUN_RUNTIME_CONTEXT",
    "A2uiStreamTagFilter",
    "BASIC_CATALOG_ID_V09",
    "BASIC_CATALOG_ID_V10",
    "EXTENDED_COMPONENT_NAMES",
    "GENERATE_A2UI_TOOL_NAME",
    "RENDER_A2UI_TOOL_NAME",
    "SAAS_UNIVERSAL_CATALOG_ID_V09",
    "SAAS_UNIVERSAL_CATALOG_ID_V10",
    "SaasA2UISubAgentTool",
    "SaasA2uiSchemaManager",
    "a2ui_messages_to_a2a_parts",
    "bind_a2ui_run_runtime",
    "build_a2ui_schema_manager_from_cfg",
    "build_a2ui_subagent_tool",
    "build_a2ui_surface_snapshot_event",
    "classify_a2ui_errors",
    "collect_agent_a2ui_catalog_ids",
    "extract_a2ui_capabilities_from_agui_input",
    "extract_a2ui_operations_from_payload",
    "get_a2ui_a2a_extension_dict",
    "get_a2ui_extension_uri",
    "get_builtin_catalog",
    "group_a2ui_messages_by_surface",
    "is_a2ui_schema_context_entry",
    "list_builtin_catalog_documents",
    "normalize_a2ui_operations_for_wire",
    "normalize_a2ui_protocol_version",
    "parse_a2ui_response_parts",
    "repair_v1_a2ui_args",
    "resolve_run_a2ui_inference_format",
    "sanitize_v1_a2ui_guidelines",
    "strip_a2ui_tags",
    "validate_a2ui_operations",
]
