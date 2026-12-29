import type { JsonObject, JsonValue } from "../protocol/agui.ts";
import type { ActivitySurfaceState } from "./reducer.ts";

export const A2uiProtocolConstants = {
  PROTOCOL_VERSION_V10: "1.0",
  PROTOCOL_VERSION_V09: "v0.9",
  BASIC_CATALOG_ID_V10: "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json",
  UNIVERSAL_CATALOG_ID_V10: "https://saasagent.dev/a2ui/v1_0/universal_catalog.json",
  BASIC_CATALOG_ID_V09: "https://a2ui.org/specification/v0_9/catalogs/basic/catalog.json",
  UNIVERSAL_CATALOG_ID_V09: "https://saasagent.dev/a2ui/v0_9/universal_catalog.json",

  /**
   * Builds AG-UI `forwardedProps.a2ui` capabilities advertising A2UI 1.0 support.
   */
  defaultV10ForwardedProps(
    supportedCatalogIds: string[] = [
      "https://saasagent.dev/a2ui/v1_0/universal_catalog.json",
      "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json",
    ],
  ): JsonObject {
    return {
      a2ui: {
        capabilities: {
          "1.0": {
            supportedCatalogIds: [...supportedCatalogIds],
          },
        },
      },
    };
  },
} as const;

export interface A2uiSurfaceModel {
  surfaceId: string;
  version: string;
  catalogId?: string | null;
  components: Record<string, JsonObject>;
  dataModel: JsonObject;
  rootId: string;
}

export interface A2uiParsedTextResult {
  cleanText: string;
  extractedSurfaces: A2uiSurfaceModel[];
}

export interface A2uiResolvedAction {
  name: string;
  surfaceId: string;
  context: JsonObject;
}

interface MutableSurface {
  surfaceId: string;
  version: string;
  catalogId?: string | null;
  components: Map<string, JsonObject>;
  dataModel: JsonObject;
}

const COMPLETE_BLOCK_REGEX = /<a2ui(?:-(?:json|express))?>\s*([\s\S]*?)\s*<\/a2ui(?:-(?:json|express))?>/gi;
const JSON_BLOCK_REGEX = /<a2ui-json>\s*([\s\S]*?)\s*<\/a2ui-json>/gi;
const UNCLOSED_TAIL_REGEX = /<a2ui(?:-(?:json|express))?>[\s\S]*$/i;

function isJsonObject(val: JsonValue | undefined): val is JsonObject {
  return val !== null && typeof val === "object" && !Array.isArray(val);
}

function asString(val: JsonValue | undefined): string | null {
  return typeof val === "string" ? val : null;
}

function normalizeVersion(raw: string | null): string {
  const trimmed = raw?.trim();
  if (!trimmed) return A2uiProtocolConstants.PROTOCOL_VERSION_V10;
  if (trimmed === "v1.0" || trimmed === "v1" || trimmed === "1.0") {
    return A2uiProtocolConstants.PROTOCOL_VERSION_V10;
  }
  if (trimmed === "v0.9" || trimmed === "0.9") {
    return A2uiProtocolConstants.PROTOCOL_VERSION_V09;
  }
  return trimmed;
}

function applyOperations(
  surfaces: Map<string, MutableSurface>,
  operations: JsonObject[],
): void {
  for (const op of operations) {
    const normVer = normalizeVersion(asString(op.version));

    const cs = isJsonObject(op.createSurface) ? op.createSurface : null;
    if (cs) {
      const rawSid = asString(cs.surfaceId);
      const sid = rawSid && rawSid.trim().length > 0 ? rawSid : "main";
      const st: MutableSurface = {
        surfaceId: sid,
        version: normVer,
        catalogId: asString(cs.catalogId),
        components: new Map<string, JsonObject>(),
        dataModel: isJsonObject(cs.dataModel) ? cs.dataModel : {},
      };
      if (Array.isArray(cs.components)) {
        for (const item of cs.components) {
          if (!isJsonObject(item)) continue;
          const id = asString(item.id);
          if (!id) continue;
          st.components.set(id, item);
        }
      }
      surfaces.set(sid, st);
      continue;
    }

    const uc = isJsonObject(op.updateComponents) ? op.updateComponents : null;
    if (uc) {
      const rawSid = asString(uc.surfaceId);
      const sid = rawSid && rawSid.trim().length > 0 ? rawSid : "main";
      let st = surfaces.get(sid);
      if (!st) {
        st = {
          surfaceId: sid,
          version: normVer,
          catalogId: null,
          components: new Map<string, JsonObject>(),
          dataModel: {},
        };
        surfaces.set(sid, st);
      }
      if (Array.isArray(uc.components)) {
        for (const item of uc.components) {
          if (!isJsonObject(item)) continue;
          const id = asString(item.id);
          if (!id) continue;
          st.components.set(id, item);
        }
      }
      continue;
    }

    const udm = isJsonObject(op.updateDataModel) ? op.updateDataModel : null;
    if (udm) {
      const rawSid = asString(udm.surfaceId);
      const sid = rawSid && rawSid.trim().length > 0 ? rawSid : "main";
      let st = surfaces.get(sid);
      if (!st) {
        st = {
          surfaceId: sid,
          version: normVer,
          catalogId: null,
          components: new Map<string, JsonObject>(),
          dataModel: {},
        };
        surfaces.set(sid, st);
      }
      const path = asString(udm.path) ?? "/";
      const value = udm.value;
      if (path === "/" || path === "") {
        if (isJsonObject(value)) {
          st.dataModel = value;
        } else if (value === undefined || value === null) {
          st.dataModel = {};
        }
      } else {
        const effectiveValue = value === null ? undefined : value;
        st.dataModel = A2uiSurfaceEngine.setPointer(st.dataModel, path, effectiveValue);
      }
      continue;
    }

    const ds = isJsonObject(op.deleteSurface) ? op.deleteSurface : null;
    if (ds) {
      const sid = asString(ds.surfaceId);
      if (sid && sid.trim().length > 0) {
        surfaces.delete(sid);
      }
    }
  }
}

function toImmutableSurface(st: MutableSurface): A2uiSurfaceModel {
  const components: Record<string, JsonObject> = {};
  for (const [id, comp] of st.components.entries()) {
    components[id] = comp;
  }
  return {
    surfaceId: st.surfaceId,
    version: st.version,
    catalogId: st.catalogId ?? null,
    components,
    dataModel: st.dataModel,
    rootId: "root",
  };
}

function setPointerRecursive(
  current: JsonValue | undefined,
  segments: string[],
  index: number,
  value: JsonValue | undefined,
): JsonObject {
  const key = segments[index]!;
  const obj = isJsonObject(current) ? current : {};
  const copy: JsonObject = { ...obj };
  if (index === segments.length - 1) {
    if (value === undefined) {
      delete copy[key];
    } else {
      copy[key] = value;
    }
  } else {
    copy[key] = setPointerRecursive(obj[key], segments, index + 1, value);
  }
  return copy;
}

/**
 * Pure-TypeScript A2UI v1.0 / v0.9 state reducer, JSON Pointer binder,
 * and defensive inline-tag parser matching Android `A2uiSurfaceEngine.kt`.
 */
export const A2uiSurfaceEngine = {
  fromActivities(activities: ActivitySurfaceState[]): A2uiSurfaceModel[] {
    const surfaces = new Map<string, MutableSurface>();
    for (const act of activities) {
      if (act.activityType !== "a2ui-surface") continue;
      const opsEl = act.content.a2ui_operations;
      if (Array.isArray(opsEl)) {
        const ops = opsEl.filter((item): item is JsonObject => isJsonObject(item));
        applyOperations(surfaces, ops);
      } else if (act.content.surfaceId !== undefined && Array.isArray(act.content.components)) {
        const sid = asString(act.content.surfaceId) ?? "main";
        const comps = act.content.components.filter((item): item is JsonObject => isJsonObject(item));
        const dm = isJsonObject(act.content.dataModel) ? act.content.dataModel : {};
        let st = surfaces.get(sid);
        if (!st) {
          st = {
            surfaceId: sid,
            version: A2uiProtocolConstants.PROTOCOL_VERSION_V10,
            catalogId: null,
            components: new Map<string, JsonObject>(),
            dataModel: {},
          };
          surfaces.set(sid, st);
        }
        for (const comp of comps) {
          const id = asString(comp.id);
          if (!id) continue;
          st.components.set(id, comp);
        }
        st.dataModel = dm;
      }
    }
    return Array.from(surfaces.values(), toImmutableSurface);
  },

  reduceOperations(operations: JsonObject[]): A2uiSurfaceModel[] {
    const surfaces = new Map<string, MutableSurface>();
    applyOperations(surfaces, operations);
    return Array.from(surfaces.values(), toImmutableSurface);
  },

  /**
   * Strips `<a2ui-json>` / `<a2ui-express>` / `<a2ui>` blocks (including unclosed streaming tails)
   * and parses any complete `<a2ui-json>` blocks into `A2uiSurfaceModel`s as a defensive fallback.
   */
  extractAndStripFromText(rawText: string): A2uiParsedTextResult {
    if (rawText.trim().length === 0) {
      return { cleanText: rawText, extractedSurfaces: [] };
    }
    const ops: JsonObject[] = [];
    const blockRegex = new RegExp(JSON_BLOCK_REGEX.source, JSON_BLOCK_REGEX.flags);
    let match: RegExpExecArray | null;
    while ((match = blockRegex.exec(rawText)) !== null) {
      const payload = (match[1] ?? "").trim();
      if (!payload) continue;
      try {
        const parsed = JSON.parse(payload) as JsonValue;
        if (Array.isArray(parsed)) {
          for (const item of parsed) {
            if (isJsonObject(item)) ops.push(item);
          }
        } else if (isJsonObject(parsed)) {
          ops.push(parsed);
        }
      } catch {
        // Ignore malformed inline JSON fallback blocks
      }
    }

    let stripped = rawText.replace(new RegExp(COMPLETE_BLOCK_REGEX.source, COMPLETE_BLOCK_REGEX.flags), "");
    stripped = stripped.replace(UNCLOSED_TAIL_REGEX, "");
    stripped = stripped.replace(/\n{3,}/g, "\n\n").trim();
    const extractedSurfaces = ops.length > 0 ? A2uiSurfaceEngine.reduceOperations(ops) : [];
    return { cleanText: stripped, extractedSurfaces };
  },

  resolvePointer(root: JsonValue | undefined, pointer: string | null | undefined): JsonValue | undefined {
    if (!pointer || pointer === "/") return root;
    const segments = pointer.replace(/^\//, "").split("/");
    let cur: JsonValue | undefined = root;
    for (const raw of segments) {
      const seg = raw.replaceAll("~1", "/").replaceAll("~0", "~");
      if (isJsonObject(cur)) {
        cur = cur[seg];
      } else if (Array.isArray(cur)) {
        if (!/^\d+$/.test(seg)) return undefined;
        const idx = Number.parseInt(seg, 10);
        cur = cur[idx];
      } else {
        return undefined;
      }
      if (cur === undefined) return undefined;
    }
    return cur;
  },

  setPointer(root: JsonObject, pointer: string, value: JsonValue | undefined): JsonObject {
    if (pointer === "" || pointer === "/") {
      return isJsonObject(value) ? value : root;
    }
    const segments = pointer
      .replace(/^\//, "")
      .split("/")
      .map((seg) => seg.replaceAll("~1", "/").replaceAll("~0", "~"));
    return setPointerRecursive(root, segments, 0, value);
  },

  bindingPath(raw: JsonValue | undefined): string | null {
    if (!isJsonObject(raw)) return null;
    return asString(raw["@path"]) ?? asString(raw.path);
  },

  evalValue(
    raw: JsonValue | undefined,
    dataModel: JsonObject,
    scopeItem?: JsonValue,
  ): JsonValue | undefined {
    if (raw === undefined || raw === null) return undefined;
    if (isJsonObject(raw)) {
      const ptr = A2uiSurfaceEngine.bindingPath(raw);
      if (ptr !== null) {
        if (ptr.startsWith("/")) {
          return A2uiSurfaceEngine.resolvePointer(dataModel, ptr);
        }
        if (scopeItem !== undefined) {
          return A2uiSurfaceEngine.resolvePointer(scopeItem, `/${ptr}`);
        }
        return undefined;
      }
      if ("@call" in raw || "call" in raw) {
        return undefined;
      }
    }
    return raw;
  },

  evalString(
    raw: JsonValue | undefined,
    dataModel: JsonObject,
    scopeItem?: JsonValue,
  ): string | null {
    const resolved = A2uiSurfaceEngine.evalValue(raw, dataModel, scopeItem);
    if (resolved === undefined || resolved === null) return null;
    if (typeof resolved === "string") return resolved;
    if (typeof resolved === "number" || typeof resolved === "boolean") return String(resolved);
    return JSON.stringify(resolved);
  },

  evalNumber(
    raw: JsonValue | undefined,
    dataModel: JsonObject,
    scopeItem?: JsonValue,
  ): number | null {
    const resolved = A2uiSurfaceEngine.evalValue(raw, dataModel, scopeItem);
    if (typeof resolved === "number" && Number.isFinite(resolved)) return resolved;
    if (typeof resolved === "string") {
      const n = Number(resolved);
      return Number.isFinite(n) ? n : null;
    }
    return null;
  },

  evalBoolean(
    raw: JsonValue | undefined,
    dataModel: JsonObject,
    scopeItem?: JsonValue,
  ): boolean | null {
    const resolved = A2uiSurfaceEngine.evalValue(raw, dataModel, scopeItem);
    if (typeof resolved === "boolean") return resolved;
    if (resolved === "true") return true;
    if (resolved === "false") return false;
    return null;
  },

  resolveChildren(
    childrenEl: JsonValue | undefined,
    dataModel: JsonObject,
    scopeItem?: JsonValue,
  ): Array<{ componentId: string; scopeItem: JsonValue | undefined }> {
    if (Array.isArray(childrenEl)) {
      return childrenEl
        .filter((item): item is string => typeof item === "string")
        .map((componentId) => ({ componentId, scopeItem }));
    }
    if (isJsonObject(childrenEl)) {
      const compId = asString(childrenEl.componentId);
      const path = asString(childrenEl["@path"]) ?? asString(childrenEl.path);
      if (!compId || !path) return [];
      const arr = A2uiSurfaceEngine.evalValue({ "@path": path }, dataModel, scopeItem);
      if (!Array.isArray(arr)) return [];
      return arr.map((item) => ({ componentId: compId, scopeItem: item }));
    }
    return [];
  },

  resolveAction(
    surfaceId: string,
    actionEl: JsonValue | undefined,
    dataModel: JsonObject,
    scopeItem?: JsonValue,
  ): A2uiResolvedAction | null {
    if (!isJsonObject(actionEl)) return null;
    const evtObj = isJsonObject(actionEl.event) ? actionEl.event : actionEl;
    const rawName = asString(evtObj.name);
    const name = rawName && rawName.trim().length > 0 ? rawName : "user_action";
    const rawCtx = isJsonObject(evtObj.context) ? evtObj.context : undefined;
    const context: JsonObject = {};
    if (rawCtx) {
      for (const [k, v] of Object.entries(rawCtx)) {
        const evaluated = A2uiSurfaceEngine.evalValue(v, dataModel, scopeItem);
        context[k] = evaluated === undefined ? null : evaluated;
      }
    }
    return { name, surfaceId, context };
  },
} as const;
