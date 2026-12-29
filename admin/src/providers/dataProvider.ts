import type {
  BaseRecord,
  CreateParams,
  CrudFilter,
  CrudSort,
  DataProvider,
  Pagination,
  UpdateParams,
} from "@refinedev/core";
import { apiRequest, getApiBaseUrl, reconcileActiveApp, type AuthPlane } from "../lib/apiClient";
import { authStore } from "../lib/authStore";

interface ResourceRouteConfig {
  path: string;
  plane: AuthPlane;
  supportsGetOne?: boolean;
  updateMethod?: "PATCH" | "PUT" | "POST";
  createPlane?: AuthPlane;
}

const RESOURCE_ROUTES: Record<string, ResourceRouteConfig> = {
  apps: { path: "/v1/apps", plane: "platform", supportsGetOne: true, updateMethod: "PATCH" },
  agents: { path: "/v1/agents", plane: "app", supportsGetOne: true, updateMethod: "PATCH" },
  "app-users": { path: "/v1/apps/users", plane: "app", supportsGetOne: true, updateMethod: "PATCH" },
  "api-keys": { path: "/v1/apps/api-keys", plane: "app", supportsGetOne: false },
  tools: { path: "/v1/tools", plane: "app", supportsGetOne: true, updateMethod: "PATCH" },
  credentials: { path: "/v1/credentials", plane: "app", supportsGetOne: false, updateMethod: "POST" },
  "knowledge-bases": { path: "/v1/knowledge-bases", plane: "app", supportsGetOne: true, updateMethod: "PATCH" },
  files: { path: "/v1/files", plane: "app", supportsGetOne: true },
  webhooks: { path: "/v1/webhooks", plane: "app", supportsGetOne: true, updateMethod: "PATCH" },
  routines: { path: "/v1/routines", plane: "app", supportsGetOne: true, updateMethod: "PATCH" },
  sandboxes: { path: "/v1/sandboxes", plane: "app", supportsGetOne: true },
  "audit-logs": { path: "/v1/audit-logs", plane: "app", supportsGetOne: false },
  "usage-records": { path: "/v1/usage/records", plane: "app", supportsGetOne: false },
  "billing-plans": {
    path: "/v1/billing/plans",
    plane: "none",
    supportsGetOne: false,
    createPlane: "platform_admin",
  },
  "billing-ledger": { path: "/v1/billing/ledger", plane: "app", supportsGetOne: false },
  "media-models": {
    path: "/v1/platform/media/models",
    plane: "platform_admin",
    supportsGetOne: false,
    updateMethod: "PATCH",
  },
  "media-pricing": {
    path: "/v1/platform/media/pricing",
    plane: "platform_admin",
    supportsGetOne: false,
    updateMethod: "PATCH",
  },
  "media-gateways": {
    path: "/v1/platform/media/gateways",
    plane: "platform_admin",
    supportsGetOne: false,
    updateMethod: "PATCH",
  },
  "platform-users": {
    path: "/v1/platform/admin/users",
    plane: "platform_admin",
    supportsGetOne: false,
    updateMethod: "PATCH",
  },
};

function getNestedValue(obj: Record<string, unknown>, field: string): unknown {
  return field.split(".").reduce<unknown>((acc, key) => {
    if (acc && typeof acc === "object" && key in acc) {
      return (acc as Record<string, unknown>)[key];
    }
    return undefined;
  }, obj);
}

export function applyClientFilters<T extends Record<string, unknown>>(
  rows: T[],
  filters?: CrudFilter[],
): T[] {
  if (!filters || filters.length === 0) return rows;
  return rows.filter((row) =>
    filters.every((filter) => {
      if (!("field" in filter)) return true;
      const val = getNestedValue(row, filter.field);
      const target = filter.value;
      if (target === undefined || target === null || target === "") return true;

      switch (filter.operator) {
        case "eq":
          return String(val ?? "") === String(target);
        case "ne":
          return String(val ?? "") !== String(target);
        case "contains":
        case "containss":
          return String(val ?? "")
            .toLowerCase()
            .includes(String(target).toLowerCase());
        case "in":
          return Array.isArray(target) ? target.map(String).includes(String(val ?? "")) : true;
        default:
          return true;
      }
    }),
  );
}

export function applyClientSorters<T extends Record<string, unknown>>(
  rows: T[],
  sorters?: CrudSort[],
): T[] {
  if (!sorters || sorters.length === 0) return rows;
  const copy = [...rows];
  copy.sort((a, b) => {
    for (const sorter of sorters) {
      const av = getNestedValue(a, sorter.field);
      const bv = getNestedValue(b, sorter.field);
      if (av === bv) continue;
      const cmp = String(av ?? "").localeCompare(String(bv ?? ""), undefined, { numeric: true });
      return sorter.order === "desc" ? -cmp : cmp;
    }
    return 0;
  });
  return copy;
}

export function applyClientPagination<T>(rows: T[], pagination?: Pagination): T[] {
  if (!pagination || pagination.mode === "off") return rows;
  const currentPage = pagination.currentPage ?? 1;
  const pageSize = pagination.pageSize ?? 10;
  const start = (currentPage - 1) * pageSize;
  return rows.slice(start, start + pageSize);
}

export function inferPlaneForUrl(url: string): AuthPlane {
  if (
    url.startsWith("/v1/platform/media") ||
    url.startsWith("/v1/platform/admin") ||
    url === "/v1/platform/plans"
  ) {
    return "platform_admin";
  }
  if (
    url.startsWith("/v1/platform/") ||
    url === "/v1/apps" ||
    /^\/v1\/apps\/[^/]+(\/token|\/agents.*)?$/.test(url)
  ) {
    if (
      url.startsWith("/v1/apps/users") ||
      url.startsWith("/v1/apps/api-keys") ||
      url.startsWith("/v1/apps/me") ||
      url.startsWith("/v1/apps/media")
    ) {
      return "app";
    }
    return "platform";
  }
  if (
    url === "/v1/billing/plans" ||
    url === "/v1/billing/payment-providers" ||
    url === "/healthz" ||
    url === "/readyz"
  ) {
    return "none";
  }
  return "app";
}

function buildFilterQuery(filters?: CrudFilter[]): Record<string, string> {
  const query: Record<string, string> = {};
  if (!filters) return query;
  for (const f of filters) {
    if ("field" in f && f.value !== undefined && f.value !== null && f.value !== "") {
      if (f.operator === "eq" || f.operator === "contains") {
        query[f.field] = String(f.value);
      }
    }
  }
  return query;
}

export const saasAgentDataProvider: DataProvider = {
  getApiUrl: () => getApiBaseUrl(),

  getList: async <TData extends BaseRecord = BaseRecord>({
    resource,
    pagination,
    sorters,
    filters,
    meta,
  }: Parameters<DataProvider["getList"]>[0]) => {
    const st = authStore.getState();

    if (resource === "runs") {
      const usePlatformRuns =
        st.mode === "platform" && meta?.scope !== "app";
      const path = usePlatformRuns ? "/v1/platform/dashboard/runs" : "/v1/runs";
      const plane: AuthPlane = usePlatformRuns ? "platform" : "app";
      const query: Record<string, string | number> = { limit: 200 };
      const fq = buildFilterQuery(filters);
      if (fq.status) query.status = fq.status;
      if (fq.app_id && usePlatformRuns) query.app_id = fq.app_id;
      const rows = await apiRequest<TData[]>(path, { plane, query });
      const filtered = applyClientFilters(rows, filters);
      const sorted = applyClientSorters(filtered, sorters);
      return {
        data: applyClientPagination(sorted, pagination),
        total: filtered.length,
      };
    }

    const cfg = RESOURCE_ROUTES[resource];
    if (!cfg) {
      throw new Error(`Unsupported resource: ${resource}`);
    }

    const query: Record<string, string | number | boolean> = {
      ...(meta?.query || {}),
    };
    if (resource === "app-users") {
      query.limit = 500;
    } else if (resource === "audit-logs") {
      query.limit = 500;
      const fq = buildFilterQuery(filters);
      if (fq.action) query.action = fq.action;
      if (fq.resource_type) query.resource_type = fq.resource_type;
    } else if (resource === "sandboxes" || resource === "billing-ledger") {
      query.limit = 200;
    } else if (resource === "routines") {
      query.limit = 200;
      const fq = buildFilterQuery(filters);
      if (fq.status) query.status = fq.status;
      if (fq.user_id) query.user_id = fq.user_id;
    }

    const rows = await apiRequest<TData[]>(cfg.path, {
      plane: (meta?.plane as AuthPlane) ?? cfg.plane,
      query,
    });
    const filtered = applyClientFilters(rows, filters);
    const sorted = applyClientSorters(filtered, sorters);
    return {
      data: applyClientPagination(sorted, pagination),
      total: filtered.length,
    };
  },

  getOne: async <TData extends BaseRecord = BaseRecord>({
    resource,
    id,
    meta,
  }: Parameters<DataProvider["getOne"]>[0]) => {
    if (resource === "runs") {
      const data = await apiRequest<TData>(`/v1/runs/${encodeURIComponent(String(id))}`, {
        plane: "app",
      });
      return { data };
    }
    const cfg = RESOURCE_ROUTES[resource];
    if (!cfg) {
      throw new Error(`Unsupported resource: ${resource}`);
    }
    if (cfg.supportsGetOne === false) {
      const all = await apiRequest<TData[]>(cfg.path, {
        plane: (meta?.plane as AuthPlane) ?? cfg.plane,
      });
      const found = all.find((item) => String(item.id) === String(id));
      if (!found) {
        throw new Error(`Record ${id} not found in ${resource}`);
      }
      return { data: found };
    }
    const data = await apiRequest<TData>(
      `${cfg.path}/${encodeURIComponent(String(id))}`,
      { plane: (meta?.plane as AuthPlane) ?? cfg.plane },
    );
    return { data };
  },

  create: async <TData extends BaseRecord = BaseRecord, TVariables = {}>({
    resource,
    variables,
    meta,
  }: CreateParams<TVariables>) => {
    const cfg = RESOURCE_ROUTES[resource];
    if (!cfg) {
      throw new Error(`Unsupported resource: ${resource}`);
    }
    const targetPath =
      resource === "billing-plans" ? "/v1/platform/plans" : cfg.path;
    const plane = (meta?.plane as AuthPlane) ?? cfg.createPlane ?? cfg.plane;
    const raw = await apiRequest<Record<string, unknown>>(targetPath, {
      method: "POST",
      plane,
      json: variables,
    });
    const normalized =
      resource === "apps" && raw && !raw.id && raw.app_id
        ? { ...raw, id: raw.app_id }
        : raw;
    return { data: normalized as TData };
  },

  update: async <TData extends BaseRecord = BaseRecord, TVariables = {}>({
    resource,
    id,
    variables,
    meta,
  }: UpdateParams<TVariables>) => {
    const cfg = RESOURCE_ROUTES[resource];
    if (!cfg) {
      throw new Error(`Unsupported resource: ${resource}`);
    }
    const plane = (meta?.plane as AuthPlane) ?? cfg.plane;
    if (resource === "credentials") {
      const data = await apiRequest<TData>(cfg.path, {
        method: "POST",
        plane,
        json: variables,
      });
      return { data };
    }
    const pathId =
      resource === "media-models" && meta?.modelKey
        ? String(meta.modelKey)
        : String(id);
    const data = await apiRequest<TData>(
      `${cfg.path}/${encodeURIComponent(pathId)}`,
      {
        method: cfg.updateMethod || "PATCH",
        plane,
        json: variables,
      },
    );
    return { data };
  },

  deleteOne: async <TData extends BaseRecord = BaseRecord>({
    resource,
    id,
    meta,
  }: Parameters<DataProvider["deleteOne"]>[0]) => {
    const cfg = RESOURCE_ROUTES[resource];
    if (!cfg) {
      throw new Error(`Unsupported resource: ${resource}`);
    }
    const targetId =
      resource === "credentials" && meta?.provider
        ? String(meta.provider)
        : String(id);
    await apiRequest<void>(`${cfg.path}/${encodeURIComponent(targetId)}`, {
      method: "DELETE",
      plane: (meta?.plane as AuthPlane) ?? cfg.plane,
    });
    if (resource === "apps" && authStore.getState().activeApp?.id === String(id)) {
      authStore.setActiveApp(null);
      await reconcileActiveApp({ excludeAppId: String(id) }).catch(() => null);
    }
    return { data: { id } as unknown as TData };
  },

  custom: async <TData extends BaseRecord = BaseRecord>({
    url,
    method,
    payload,
    query,
    headers,
    meta,
  }: Parameters<NonNullable<DataProvider["custom"]>>[0]) => {
    const plane = (meta?.plane as AuthPlane) ?? inferPlaneForUrl(url);
    const data = await apiRequest<TData>(url, {
      method: method.toUpperCase(),
      plane,
      json: payload,
      query: query as Record<string, string | number | boolean | undefined> | undefined,
      headers: headers as Record<string, string> | undefined,
    });
    return { data };
  },
};
