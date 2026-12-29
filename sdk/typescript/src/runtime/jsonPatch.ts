import type { JsonArray, JsonObject, JsonPatchOperation, JsonValue } from "../protocol/agui.ts";

/**
 * Minimal RFC 6902 JSON Patch applier for AG-UI `STATE_DELTA` and `ACTIVITY_DELTA`.
 */
export const JsonPatchApplier = {
  apply(target: JsonValue, operations: JsonPatchOperation[]): JsonValue {
    let current = target;
    for (const op of operations) {
      current = applySingle(current, op);
    }
    return current;
  },
} as const;

function applySingle(root: JsonValue, op: JsonPatchOperation): JsonValue {
  const tokens = parsePointer(op.path);
  switch (op.op) {
    case "add":
      return setAt(root, tokens, op.value ?? null, false);
    case "replace":
      return setAt(root, tokens, op.value ?? null, true);
    case "remove":
      return removeAt(root, tokens);
    case "copy": {
      if (op.from === undefined) return root;
      const fromTokens = parsePointer(op.from);
      const value = getAt(root, fromTokens);
      if (value === undefined) return root;
      return setAt(root, tokens, value, false);
    }
    case "move": {
      if (op.from === undefined) return root;
      const fromTokens = parsePointer(op.from);
      const value = getAt(root, fromTokens);
      if (value === undefined) return root;
      const removed = removeAt(root, fromTokens);
      return setAt(removed, tokens, value, false);
    }
    case "test":
    default:
      return root;
  }
}

function parsePointer(pointer: string): string[] {
  if (pointer === "") return [];
  if (pointer === "/") return [""];
  return pointer
    .replace(/^\//, "")
    .split("/")
    .map((seg) => seg.replaceAll("~1", "/").replaceAll("~0", "~"));
}

function isPlainObject(val: JsonValue | undefined): val is JsonObject {
  return val !== null && typeof val === "object" && !Array.isArray(val);
}

function parseArrayIndex(token: string): number | null {
  if (!/^\d+$/.test(token)) return null;
  const idx = Number.parseInt(token, 10);
  return Number.isSafeInteger(idx) ? idx : null;
}

function getAt(root: JsonValue, tokens: string[]): JsonValue | undefined {
  let curr: JsonValue | undefined = root;
  for (const t of tokens) {
    if (isPlainObject(curr)) {
      if (!(t in curr)) return undefined;
      curr = curr[t];
    } else if (Array.isArray(curr)) {
      const idx = parseArrayIndex(t);
      if (idx === null || idx < 0 || idx >= curr.length) return undefined;
      curr = curr[idx];
    } else {
      return undefined;
    }
  }
  return curr;
}

function setAt(
  node: JsonValue,
  tokens: string[],
  value: JsonValue,
  replaceOnly: boolean,
): JsonValue {
  if (tokens.length === 0) return value;
  const head = tokens[0]!;
  const tail = tokens.slice(1);

  if (isPlainObject(node)) {
    const copy: JsonObject = { ...node };
    if (tail.length === 0) {
      if (!replaceOnly || head in copy) {
        copy[head] = value;
      }
    } else {
      const child = copy[head] !== undefined ? copy[head]! : {};
      copy[head] = setAt(child, tail, value, replaceOnly);
    }
    return copy;
  }

  if (Array.isArray(node)) {
    const copy: JsonArray = [...node];
    if (tail.length === 0) {
      if (head === "-" && !replaceOnly) {
        copy.push(value);
      } else {
        const idx = parseArrayIndex(head);
        if (idx !== null && idx >= 0 && idx <= copy.length) {
          if (idx < copy.length) {
            if (replaceOnly) {
              copy[idx] = value;
            } else {
              copy.splice(idx, 0, value);
            }
          } else if (!replaceOnly) {
            copy.push(value);
          }
        }
      }
    } else {
      const idx = parseArrayIndex(head);
      if (idx !== null && idx >= 0 && idx < copy.length) {
        copy[idx] = setAt(copy[idx]!, tail, value, replaceOnly);
      }
    }
    return copy;
  }

  return node;
}

function removeAt(node: JsonValue, tokens: string[]): JsonValue {
  if (tokens.length === 0) return null;
  const head = tokens[0]!;
  const tail = tokens.slice(1);

  if (isPlainObject(node)) {
    const copy: JsonObject = { ...node };
    if (tail.length === 0) {
      delete copy[head];
    } else if (copy[head] !== undefined) {
      copy[head] = removeAt(copy[head]!, tail);
    }
    return copy;
  }

  if (Array.isArray(node)) {
    const copy: JsonArray = [...node];
    const idx = parseArrayIndex(head);
    if (idx !== null && idx >= 0 && idx < copy.length) {
      if (tail.length === 0) {
        copy.splice(idx, 1);
      } else {
        copy[idx] = removeAt(copy[idx]!, tail);
      }
    }
    return copy;
  }

  return node;
}
