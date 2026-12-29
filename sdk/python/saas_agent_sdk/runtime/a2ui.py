"""Pure-Python A2UI v1.0 / v0.9 state reducer, JSON Pointer binder, and tag parser."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import re
from typing import Any, Optional

_COMPLETE_BLOCK_RE = re.compile(
    r"<a2ui(?:-(?:json|express))?>\s*([\s\S]*?)\s*</a2ui(?:-(?:json|express))?>",
    re.IGNORECASE,
)
_JSON_BLOCK_RE = re.compile(r"<a2ui-json>\s*([\s\S]*?)\s*</a2ui-json>", re.IGNORECASE)
_UNCLOSED_TAIL_RE = re.compile(r"<a2ui(?:-(?:json|express))?>[\s\S]*$", re.IGNORECASE)
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_DIGITS_RE = re.compile(r"^\d+$")


class A2uiProtocolConstants:
    PROTOCOL_VERSION_V10 = "1.0"
    PROTOCOL_VERSION_V09 = "v0.9"
    BASIC_CATALOG_ID_V10 = "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json"
    UNIVERSAL_CATALOG_ID_V10 = "https://saasagent.dev/a2ui/v1_0/universal_catalog.json"
    BASIC_CATALOG_ID_V09 = "https://a2ui.org/specification/v0_9/catalogs/basic/catalog.json"
    UNIVERSAL_CATALOG_ID_V09 = "https://saasagent.dev/a2ui/v0_9/universal_catalog.json"

    @classmethod
    def default_v10_forwarded_props(
        cls,
        supported_catalog_ids: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        catalogs = list(
            supported_catalog_ids
            if supported_catalog_ids is not None
            else [cls.UNIVERSAL_CATALOG_ID_V10, cls.BASIC_CATALOG_ID_V10]
        )
        return {"a2ui": {"capabilities": {"1.0": {"supportedCatalogIds": catalogs}}}}


@dataclass(frozen=True)
class A2uiSurfaceModel:
    surface_id: str
    version: str
    components: dict[str, dict[str, Any]] = field(default_factory=dict)
    data_model: dict[str, Any] = field(default_factory=dict)
    catalog_id: Optional[str] = None
    root_id: str = "root"


@dataclass(frozen=True)
class A2uiParsedTextResult:
    clean_text: str
    extracted_surfaces: list[A2uiSurfaceModel] = field(default_factory=list)


@dataclass(frozen=True)
class A2uiResolvedAction:
    name: str
    surface_id: str
    context: dict[str, Any] = field(default_factory=dict)


@dataclass
class _MutableSurface:
    surface_id: str
    version: str
    catalog_id: Optional[str] = None
    components: dict[str, dict[str, Any]] = field(default_factory=dict)
    data_model: dict[str, Any] = field(default_factory=dict)


def _normalize_version(raw: Optional[str]) -> str:
    if not raw or not raw.strip():
        return A2uiProtocolConstants.PROTOCOL_VERSION_V10
    trimmed = raw.strip()
    if trimmed in ("v1.0", "v1", "1.0"):
        return A2uiProtocolConstants.PROTOCOL_VERSION_V10
    if trimmed in ("v0.9", "0.9"):
        return A2uiProtocolConstants.PROTOCOL_VERSION_V09
    return trimmed


def _to_immutable(st: _MutableSurface) -> A2uiSurfaceModel:
    return A2uiSurfaceModel(
        surface_id=st.surface_id,
        version=st.version,
        catalog_id=st.catalog_id,
        components=dict(st.components),
        data_model=dict(st.data_model),
        root_id="root",
    )


def _apply_operations(
    surfaces: dict[str, _MutableSurface],
    operations: list[dict[str, Any]],
) -> None:
    for op in operations:
        raw_ver = op.get("version")
        norm_ver = _normalize_version(raw_ver if isinstance(raw_ver, str) else None)

        cs = op.get("createSurface")
        if isinstance(cs, dict):
            raw_sid = cs.get("surfaceId")
            sid = raw_sid if isinstance(raw_sid, str) and raw_sid.strip() else "main"
            cat_id = cs.get("catalogId")
            dm = cs.get("dataModel")
            st = _MutableSurface(
                surface_id=sid,
                version=norm_ver,
                catalog_id=cat_id if isinstance(cat_id, str) else None,
                components={},
                data_model=dict(dm) if isinstance(dm, dict) else {},
            )
            raw_comps = cs.get("components")
            if isinstance(raw_comps, list):
                for item in raw_comps:
                    if isinstance(item, dict) and isinstance(item.get("id"), str):
                        st.components[item["id"]] = item
            surfaces[sid] = st
            continue

        uc = op.get("updateComponents")
        if isinstance(uc, dict):
            raw_sid = uc.get("surfaceId")
            sid = raw_sid if isinstance(raw_sid, str) and raw_sid.strip() else "main"
            st = surfaces.get(sid)
            if st is None:
                st = _MutableSurface(surface_id=sid, version=norm_ver)
                surfaces[sid] = st
            raw_comps = uc.get("components")
            if isinstance(raw_comps, list):
                for item in raw_comps:
                    if isinstance(item, dict) and isinstance(item.get("id"), str):
                        st.components[item["id"]] = item
            continue

        udm = op.get("updateDataModel")
        if isinstance(udm, dict):
            raw_sid = udm.get("surfaceId")
            sid = raw_sid if isinstance(raw_sid, str) and raw_sid.strip() else "main"
            st = surfaces.get(sid)
            if st is None:
                st = _MutableSurface(surface_id=sid, version=norm_ver)
                surfaces[sid] = st
            raw_path = udm.get("path")
            path = raw_path if isinstance(raw_path, str) else "/"
            value = udm.get("value")
            if path in ("/", ""):
                if isinstance(value, dict):
                    st.data_model = dict(value)
                elif value is None:
                    st.data_model = {}
            else:
                st.data_model = A2uiSurfaceEngine.set_pointer(
                    st.data_model,
                    path,
                    value,
                    delete_if_none=True,
                )
            continue

        ds = op.get("deleteSurface")
        if isinstance(ds, dict):
            sid = ds.get("surfaceId")
            if isinstance(sid, str) and sid.strip():
                surfaces.pop(sid, None)


def _set_pointer_recursive(
    current: Any,
    segments: list[str],
    index: int,
    value: Any,
    delete_if_none: bool,
) -> dict[str, Any]:
    key = segments[index]
    copy_obj = dict(current) if isinstance(current, dict) else {}
    if index == len(segments) - 1:
        if delete_if_none and value is None:
            copy_obj.pop(key, None)
        else:
            copy_obj[key] = value
    else:
        copy_obj[key] = _set_pointer_recursive(
            copy_obj.get(key), segments, index + 1, value, delete_if_none
        )
    return copy_obj


class A2uiSurfaceEngine:
    """A2UI v1.0 / v0.9 reducer, JSON Pointer binder, and inline-tag fallback parser."""

    @staticmethod
    def from_activities(activities: list[Any]) -> list[A2uiSurfaceModel]:
        surfaces: dict[str, _MutableSurface] = {}
        for act in activities:
            if getattr(act, "activity_type", None) != "a2ui-surface":
                continue
            content = getattr(act, "content", None)
            if not isinstance(content, dict):
                continue
            ops_el = content.get("a2ui_operations")
            if isinstance(ops_el, list):
                ops = [item for item in ops_el if isinstance(item, dict)]
                _apply_operations(surfaces, ops)
            elif "surfaceId" in content and isinstance(content.get("components"), list):
                raw_sid = content.get("surfaceId")
                sid = raw_sid if isinstance(raw_sid, str) else "main"
                st = surfaces.get(sid)
                if st is None:
                    st = _MutableSurface(
                        surface_id=sid,
                        version=A2uiProtocolConstants.PROTOCOL_VERSION_V10,
                    )
                    surfaces[sid] = st
                for comp in content["components"]:
                    if isinstance(comp, dict) and isinstance(comp.get("id"), str):
                        st.components[comp["id"]] = comp
                dm = content.get("dataModel")
                st.data_model = dict(dm) if isinstance(dm, dict) else {}
        return [_to_immutable(s) for s in surfaces.values()]

    @staticmethod
    def reduce_operations(operations: list[dict[str, Any]]) -> list[A2uiSurfaceModel]:
        surfaces: dict[str, _MutableSurface] = {}
        _apply_operations(surfaces, operations)
        return [_to_immutable(s) for s in surfaces.values()]

    @staticmethod
    def extract_and_strip_from_text(raw_text: str) -> A2uiParsedTextResult:
        if not raw_text.strip():
            return A2uiParsedTextResult(clean_text=raw_text, extracted_surfaces=[])
        ops: list[dict[str, Any]] = []
        for match in _JSON_BLOCK_RE.finditer(raw_text):
            payload = (match.group(1) or "").strip()
            if not payload:
                continue
            try:
                parsed = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, list):
                ops.extend(item for item in parsed if isinstance(item, dict))
            elif isinstance(parsed, dict):
                ops.append(parsed)

        stripped = _COMPLETE_BLOCK_RE.sub("", raw_text)
        stripped = _UNCLOSED_TAIL_RE.sub("", stripped)
        stripped = _MULTI_NEWLINE_RE.sub("\n\n", stripped).strip()
        surfaces = A2uiSurfaceEngine.reduce_operations(ops) if ops else []
        return A2uiParsedTextResult(clean_text=stripped, extracted_surfaces=surfaces)

    @staticmethod
    def resolve_pointer(root: Any, pointer: Optional[str]) -> Any:
        if not pointer or pointer == "/":
            return root
        raw = pointer[1:] if pointer.startswith("/") else pointer
        curr = root
        for seg_raw in raw.split("/"):
            seg = seg_raw.replace("~1", "/").replace("~0", "~")
            if isinstance(curr, dict):
                if seg not in curr:
                    return None
                curr = curr[seg]
            elif isinstance(curr, list):
                if not _DIGITS_RE.match(seg):
                    return None
                idx = int(seg)
                if idx < 0 or idx >= len(curr):
                    return None
                curr = curr[idx]
            else:
                return None
        return curr

    @staticmethod
    def set_pointer(
        root: dict[str, Any],
        pointer: str,
        value: Any,
        *,
        delete_if_none: bool = False,
    ) -> dict[str, Any]:
        if pointer in ("", "/"):
            return dict(value) if isinstance(value, dict) else dict(root)
        raw = pointer[1:] if pointer.startswith("/") else pointer
        segments = [seg.replace("~1", "/").replace("~0", "~") for seg in raw.split("/")]
        return _set_pointer_recursive(root, segments, 0, value, delete_if_none)

    @staticmethod
    def binding_path(raw: Any) -> Optional[str]:
        if not isinstance(raw, dict):
            return None
        p = raw.get("@path")
        if isinstance(p, str):
            return p
        p2 = raw.get("path")
        return p2 if isinstance(p2, str) else None

    @staticmethod
    def eval_value(raw: Any, data_model: dict[str, Any], scope_item: Any = None) -> Any:
        if raw is None:
            return None
        if isinstance(raw, dict):
            ptr = A2uiSurfaceEngine.binding_path(raw)
            if ptr is not None:
                if ptr.startswith("/"):
                    return A2uiSurfaceEngine.resolve_pointer(data_model, ptr)
                if scope_item is not None:
                    return A2uiSurfaceEngine.resolve_pointer(scope_item, f"/{ptr}")
                return None
            if "@call" in raw or "call" in raw:
                return None
        return raw

    @staticmethod
    def eval_string(
        raw: Any, data_model: dict[str, Any], scope_item: Any = None
    ) -> Optional[str]:
        resolved = A2uiSurfaceEngine.eval_value(raw, data_model, scope_item)
        if resolved is None:
            return None
        if isinstance(resolved, str):
            return resolved
        if isinstance(resolved, bool):
            return "true" if resolved else "false"
        if isinstance(resolved, (int, float)):
            return str(resolved)
        return json.dumps(resolved, ensure_ascii=False)

    @staticmethod
    def eval_number(
        raw: Any, data_model: dict[str, Any], scope_item: Any = None
    ) -> Optional[float]:
        resolved = A2uiSurfaceEngine.eval_value(raw, data_model, scope_item)
        if isinstance(resolved, bool):
            return None
        if isinstance(resolved, (int, float)) and math.isfinite(resolved):
            return float(resolved)
        if isinstance(resolved, str):
            try:
                num = float(resolved)
                return num if math.isfinite(num) else None
            except ValueError:
                return None
        return None

    @staticmethod
    def eval_boolean(
        raw: Any, data_model: dict[str, Any], scope_item: Any = None
    ) -> Optional[bool]:
        resolved = A2uiSurfaceEngine.eval_value(raw, data_model, scope_item)
        if isinstance(resolved, bool):
            return resolved
        if resolved == "true":
            return True
        if resolved == "false":
            return False
        return None

    @staticmethod
    def resolve_children(
        children_el: Any,
        data_model: dict[str, Any],
        scope_item: Any = None,
    ) -> list[tuple[str, Any]]:
        if isinstance(children_el, list):
            return [(c, scope_item) for c in children_el if isinstance(c, str)]
        if isinstance(children_el, dict):
            comp_id = children_el.get("componentId")
            path = children_el.get("@path") or children_el.get("path")
            if not isinstance(comp_id, str) or not isinstance(path, str):
                return []
            arr = A2uiSurfaceEngine.eval_value({"@path": path}, data_model, scope_item)
            if not isinstance(arr, list):
                return []
            return [(comp_id, item) for item in arr]
        return []

    @staticmethod
    def resolve_action(
        surface_id: str,
        action_el: Any,
        data_model: dict[str, Any],
        scope_item: Any = None,
    ) -> Optional[A2uiResolvedAction]:
        if not isinstance(action_el, dict):
            return None
        evt_obj = action_el["event"] if isinstance(action_el.get("event"), dict) else action_el
        raw_name = evt_obj.get("name")
        name = raw_name if isinstance(raw_name, str) and raw_name.strip() else "user_action"
        raw_ctx = evt_obj.get("context")
        context: dict[str, Any] = {}
        if isinstance(raw_ctx, dict):
            for k, v in raw_ctx.items():
                context[k] = A2uiSurfaceEngine.eval_value(v, data_model, scope_item)
        return A2uiResolvedAction(name=name, surface_id=surface_id, context=context)
