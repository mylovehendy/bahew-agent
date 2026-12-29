import type { HttpError } from "@refinedev/core";
import type { ApiErrorPayload, AppSummary, PlatformAuthTokenResponse } from "../types/api";
import { isPlatformSuperadmin } from "./adminAccess";
import { authStore, type ActiveAppContext } from "./authStore";

export type AuthPlane = "none" | "platform" | "app" | "platform_admin";

export class ApiClientError extends Error implements HttpError {
  statusCode: number;
  code: string;
  errors?: Record<string, string>;

  constructor(statusCode: number, code: string, message: string) {
    super(message);
    this.name = "ApiClientError";
    this.statusCode = statusCode;
    this.code = code;
  }
}

export function getApiBaseUrl(): string {
  const envBase = (import.meta as unknown as { env?: Record<string, string> }).env?.VITE_API_BASE_URL;
  return envBase ? envBase.replace(/\/+$/, "") : "";
}

export function parseApiError(statusCode: number, rawBody: string): ApiClientError {
  let code = `HTTP_${statusCode}`;
  let message = rawBody || `请求失败 (${statusCode})`;
  try {
    const parsed = JSON.parse(rawBody) as ApiErrorPayload;
    if (parsed.error?.message) {
      code = parsed.error.code || code;
      message = parsed.error.message;
    } else if (typeof parsed.detail === "string") {
      message = parsed.detail;
    } else if (Array.isArray(parsed.detail)) {
      message = parsed.detail
        .map((d) => {
          const loc = Array.isArray(d.loc) ? d.loc.join(".") : "";
          return loc ? `${loc}: ${d.msg ?? "invalid"}` : (d.msg ?? "invalid");
        })
        .join("; ");
    }
  } catch {
    // Keep raw text when response is not JSON.
  }
  return new ApiClientError(statusCode, code, message);
}

let refreshPlatformPromise: Promise<string | null> | null = null;
let inFlightAppTokenRefresh: { appId: string; promise: Promise<string | null> } | null = null;
let reconcileActiveAppPromise: Promise<ActiveAppContext | null> | null = null;

async function refreshPlatformAccessToken(): Promise<string | null> {
  if (refreshPlatformPromise) return refreshPlatformPromise;
  const current = authStore.getState();
  if (!current.platformRefreshToken) return null;

  refreshPlatformPromise = (async () => {
    try {
      const resp = await fetch(`${getApiBaseUrl()}/v1/platform/auth/refresh`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ refresh_token: current.platformRefreshToken }),
      });
      if (!resp.ok) {
        authStore.clearSession();
        return null;
      }
      const data = (await resp.json()) as PlatformAuthTokenResponse;
      authStore.setPlatformSession({
        accessToken: data.access_token,
        refreshToken: data.refresh_token,
        user: data.user,
      });
      return data.access_token;
    } catch {
      return null;
    } finally {
      refreshPlatformPromise = null;
    }
  })();

  return refreshPlatformPromise;
}

async function mintAppManagementTokenWithStatus(
  appId: string,
): Promise<{ token: string | null; status: number }> {
  const current = authStore.getState();
  if (!current.platformAccessToken) return { token: null, status: 401 };
  const resp = await fetch(`${getApiBaseUrl()}/v1/apps/${encodeURIComponent(appId)}/token`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${current.platformAccessToken}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ expires_in_minutes: 120 }),
  });
  if (resp.status === 401 && current.platformRefreshToken) {
    const newPlatformTok = await refreshPlatformAccessToken();
    if (!newPlatformTok) return { token: null, status: 401 };
    const retry = await fetch(`${getApiBaseUrl()}/v1/apps/${encodeURIComponent(appId)}/token`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${newPlatformTok}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ expires_in_minutes: 120 }),
    });
    if (!retry.ok) return { token: null, status: retry.status };
    const retryData = (await retry.json()) as { access_token: string };
    return { token: retryData.access_token, status: retry.status };
  }
  if (!resp.ok) {
    return { token: null, status: resp.status };
  }
  const data = (await resp.json()) as { access_token: string };
  return { token: data.access_token, status: resp.status };
}

export async function mintAppManagementToken(appId: string): Promise<string | null> {
  const res = await mintAppManagementTokenWithStatus(appId);
  return res.token;
}

export async function reconcileActiveApp(options?: {
  excludeAppId?: string;
  forceRefreshToken?: boolean;
}): Promise<ActiveAppContext | null> {
  const st = authStore.getState();
  if (st.mode !== "platform" || !st.platformAccessToken) {
    return st.activeApp;
  }
  if (reconcileActiveAppPromise) {
    return reconcileActiveAppPromise;
  }

  const run = async (): Promise<ActiveAppContext | null> => {
    let apps: AppSummary[];
    try {
      apps = await apiRequest<AppSummary[]>("/v1/apps", { plane: "platform" });
    } catch {
      const latest = authStore.getState().activeApp;
      if (options?.excludeAppId && latest?.id === options.excludeAppId) {
        authStore.setActiveApp(null);
        return null;
      }
      return latest;
    }

    const currentActive = authStore.getState().activeApp;
    const matched =
      currentActive?.id && currentActive.id !== options?.excludeAppId
        ? apps.find((a) => a.id === currentActive.id)
        : undefined;

    if (matched) {
      let nextToken: string | null = currentActive?.appToken ?? null;
      if (matched.status === "active" && (!nextToken || options?.forceRefreshToken)) {
        const res = await mintAppManagementTokenWithStatus(matched.id);
        nextToken = res.token;
      } else if (matched.status !== "active") {
        nextToken = null;
      }
      const nextContext: ActiveAppContext = {
        id: matched.id,
        slug: matched.slug,
        name: matched.name,
        appToken: nextToken,
      };
      if (
        currentActive?.name !== nextContext.name ||
        currentActive?.slug !== nextContext.slug ||
        (currentActive?.appToken ?? null) !== (nextContext.appToken ?? null)
      ) {
        authStore.setActiveApp(nextContext);
      }
      return nextContext;
    }

    if (apps.length === 0) {
      if (currentActive !== null) {
        authStore.setActiveApp(null);
      }
      return null;
    }

    const target = apps.find((a) => a.status === "active") || apps[0];
    const token =
      target.status === "active"
        ? (await mintAppManagementTokenWithStatus(target.id)).token
        : null;
    const nextApp: ActiveAppContext = {
      id: target.id,
      slug: target.slug,
      name: target.name,
      appToken: token,
    };
    authStore.setActiveApp(nextApp);
    return nextApp;
  };

  const promise = run().finally(() => {
    if (reconcileActiveAppPromise === promise) {
      reconcileActiveAppPromise = null;
    }
  });
  reconcileActiveAppPromise = promise;
  return promise;
}

async function refreshAppTokenForCurrentContext(appId: string): Promise<string | null> {
  if (inFlightAppTokenRefresh && inFlightAppTokenRefresh.appId === appId) {
    return inFlightAppTokenRefresh.promise;
  }

  const run = async (): Promise<string | null> => {
    const res = await mintAppManagementTokenWithStatus(appId);
    if (res.token) {
      const latest = authStore.getState();
      if (latest.activeApp?.id === appId) {
        authStore.setActiveApp({ ...latest.activeApp, appToken: res.token });
      }
      return res.token;
    }
    const latest = authStore.getState();
    if (res.status === 404 && latest.mode === "platform" && latest.activeApp?.id === appId) {
      const recovered = await reconcileActiveApp({
        excludeAppId: appId,
        forceRefreshToken: true,
      });
      return recovered?.appToken ?? null;
    }
    return null;
  };

  const promise = run().finally(() => {
    if (inFlightAppTokenRefresh?.promise === promise) {
      inFlightAppTokenRefresh = null;
    }
  });
  inFlightAppTokenRefresh = { appId, promise };
  return promise;
}

async function ensureAppToken(): Promise<{ headerName: string; headerValue: string } | null> {
  const st = authStore.getState();
  if (st.mode === "api_key" && st.directApiKey) {
    return { headerName: "X-API-Key", headerValue: st.directApiKey };
  }
  if (st.activeApp?.appToken) {
    return { headerName: "Authorization", headerValue: `Bearer ${st.activeApp.appToken}` };
  }
  if (st.activeApp?.id && st.platformAccessToken) {
    const tok = await refreshAppTokenForCurrentContext(st.activeApp.id);
    if (tok) {
      return { headerName: "Authorization", headerValue: `Bearer ${tok}` };
    }
  }
  return null;
}

export interface RequestOptions {
  method?: string;
  plane?: AuthPlane;
  json?: unknown;
  body?: BodyInit;
  query?: Record<string, string | number | boolean | undefined | null>;
  headers?: Record<string, string>;
  includeAdminKeyIfPresent?: boolean;
}

export async function apiRequest<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const method = (options.method || "GET").toUpperCase();
  const plane: AuthPlane = options.plane ?? "app";
  const baseUrl = getApiBaseUrl();

  const url = new URL(`${baseUrl}${path}`, typeof window !== "undefined" ? window.location.origin : "http://localhost");
  if (options.query) {
    for (const [key, val] of Object.entries(options.query)) {
      if (val !== undefined && val !== null && val !== "") {
        url.searchParams.set(key, String(val));
      }
    }
  }
  const targetUrl = baseUrl ? url.toString() : `${url.pathname}${url.search}`;

  const buildHeaders = async (): Promise<Record<string, string>> => {
    const hdrs: Record<string, string> = { ...(options.headers || {}) };
    const st = authStore.getState();

    if (plane === "platform") {
      if (!st.platformAccessToken) {
        throw new ApiClientError(401, "UNAUTHENTICATED", "请先登录平台开发者账号");
      }
      hdrs["Authorization"] = `Bearer ${st.platformAccessToken}`;
    } else if (plane === "app") {
      const cred = await ensureAppToken();
      if (!cred) {
        throw new ApiClientError(
          401,
          "NO_ACTIVE_APP",
          "请先在顶部选择或创建一个应用（App），或使用 App API Key 登录",
        );
      }
      hdrs[cred.headerName] = cred.headerValue;
    } else if (plane === "platform_admin") {
      if (!isPlatformSuperadmin(st)) {
        throw new ApiClientError(403, "FORBIDDEN", "此操作仅限平台超级管理员访问");
      }
      if (st.platformAdminKey) {
        hdrs["X-Platform-Admin-Key"] = st.platformAdminKey;
      } else if (st.platformAccessToken) {
        hdrs["Authorization"] = `Bearer ${st.platformAccessToken}`;
      } else {
        throw new ApiClientError(403, "FORBIDDEN", "此操作仅限平台超级管理员访问");
      }
    }

    if (options.includeAdminKeyIfPresent && isPlatformSuperadmin(st) && st.platformAdminKey) {
      hdrs["X-Platform-Admin-Key"] = st.platformAdminKey;
    }

    if (options.json !== undefined) {
      hdrs["Content-Type"] = "application/json";
    }
    return hdrs;
  };

  let lastAuthorizationHeader: string | undefined;

  const execute = async (): Promise<Response> => {
    const headers = await buildHeaders();
    lastAuthorizationHeader = headers["Authorization"];
    const body = options.json !== undefined ? JSON.stringify(options.json) : options.body;
    return fetch(targetUrl, { method, headers, body });
  };

  let resp = await execute();

  if (resp.status === 401) {
    const st = authStore.getState();
    if (
      (plane === "platform" ||
        (plane === "platform_admin" && !st.platformAdminKey && st.mode === "platform")) &&
      st.platformRefreshToken
    ) {
      const refreshed = await refreshPlatformAccessToken();
      if (refreshed) {
        resp = await execute();
      }
    } else if (plane === "app" && st.mode === "platform" && st.activeApp?.id) {
      const latestToken = authStore.getState().activeApp?.appToken;
      const latestAuthHeader = latestToken ? `Bearer ${latestToken}` : undefined;
      if (latestAuthHeader && latestAuthHeader !== lastAuthorizationHeader) {
        resp = await execute();
      } else {
        const freshAppToken = await refreshAppTokenForCurrentContext(st.activeApp.id);
        if (freshAppToken) {
          resp = await execute();
        }
      }
    }
  } else if (resp.status === 403) {
    const st = authStore.getState();
    if (plane === "app" && st.mode === "platform" && st.activeApp?.id) {
      const clonedText = await resp.clone().text();
      const parsed = parseApiError(403, clonedText);
      if (/app is deleted/i.test(parsed.message)) {
        const recovered = await reconcileActiveApp({
          excludeAppId: st.activeApp.id,
          forceRefreshToken: true,
        });
        if (recovered?.appToken) {
          resp = await execute();
        }
      }
    }
  }

  if (!resp.ok) {
    const text = await resp.text();
    throw parseApiError(resp.status, text);
  }

  if (resp.status === 204) {
    return undefined as T;
  }

  const ct = resp.headers.get("content-type") || "";
  if (ct.includes("application/json")) {
    return (await resp.json()) as T;
  }
  return (await resp.text()) as unknown as T;
}
