/**
 * Helpers for safely reading `@refinedev/core` v5 query results.
 *
 * Refine v5's `useCustom()` returns `result.data = query.data?.data || EMPTY_OBJECT` (`{}`),
 * which is truthy while loading, disabled, or errored and causes runtime `TypeError`s on
 * nested property access (e.g. `overview?.usage.total_tokens`) or `.map`/Antd Table `dataSource`.
 * Always derive custom query payloads from `query.data?.data` (genuinely `undefined` until resolved).
 */

export interface CustomQueryLike<T> {
  query?: {
    data?: {
      data?: T;
    };
  };
  result?: {
    data?: T;
  };
}

export function getCustomData<T>(hookResult?: CustomQueryLike<T> | null): T | undefined {
  if (!hookResult) return undefined;
  if (hookResult.query) {
    return hookResult.query.data?.data ?? undefined;
  }
  const raw = hookResult.result?.data;
  if (raw === null) {
    return undefined;
  }
  if (
    raw &&
    typeof raw === "object" &&
    !Array.isArray(raw) &&
    Object.keys(raw as Record<string, unknown>).length === 0
  ) {
    return undefined;
  }
  return raw;
}

export function getCustomList<T>(hookResult?: CustomQueryLike<T[]> | null): T[] {
  const data = getCustomData(hookResult);
  return Array.isArray(data) ? data : [];
}
