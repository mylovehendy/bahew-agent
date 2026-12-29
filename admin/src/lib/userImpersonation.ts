import {
  apiRequest,
  getApiBaseUrl,
  mintAppManagementToken,
  parseApiError,
} from "./apiClient";
import { authStore } from "./authStore";

interface CachedUserToken {
  token: string;
  expiresAt: number;
}

const tokenCache = new Map<string, CachedUserToken>();
const TOKEN_TTL_MS = 15 * 60 * 1000;
const REFRESH_MARGIN_MS = 60 * 1000;

export function clearImpersonationCache(): void {
  tokenCache.clear();
}

async function mintEndUserToken(appId: string, userId: string): Promise<string> {
  const key = `${appId}:${userId}`;
  const now = Date.now();
  const cached = tokenCache.get(key);
  if (cached && cached.expiresAt - now > REFRESH_MARGIN_MS) {
    return cached.token;
  }

  const st = authStore.getState();
  let tokenRes: { access_token: string };

  if (st.activeApp?.id && st.activeApp.id === appId) {
    tokenRes = await apiRequest<{ access_token: string }>(
      `/v1/apps/users/${encodeURIComponent(userId)}/token`,
      { method: "POST", plane: "app", json: { expires_in_minutes: 15 } },
    );
  } else if (st.mode === "platform" && st.platformAccessToken) {
    const appMgmtToken = await mintAppManagementToken(appId);
    if (!appMgmtToken) {
      throw new Error("无法获取目标应用的管理令牌，请确认应用处于 active 状态。");
    }
    tokenRes = await apiRequest<{ access_token: string }>(
      `/v1/apps/users/${encodeURIComponent(userId)}/token`,
      {
        method: "POST",
        plane: "none",
        headers: { Authorization: `Bearer ${appMgmtToken}` },
        json: { expires_in_minutes: 15 },
      },
    );
  } else {
    throw new Error("该资源属于其他应用，请先在顶部切换应用上下文到对应 App 后再操作。");
  }

  tokenCache.set(key, {
    token: tokenRes.access_token,
    expiresAt: now + TOKEN_TTL_MS,
  });
  return tokenRes.access_token;
}

export interface EndUserRequestOptions {
  appId: string;
  userId: string;
  path: string;
  method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  json?: unknown;
  query?: Record<string, string | number | boolean | undefined | null>;
}

export async function requestAsEndUser<T>(
  options: EndUserRequestOptions,
): Promise<T> {
  const { appId, userId, path, json, query } = options;
  const method = (options.method || "GET").toUpperCase();
  const baseUrl = getApiBaseUrl();

  const url = new URL(
    `${baseUrl}${path}`,
    typeof window !== "undefined" ? window.location.origin : "http://localhost",
  );
  if (query) {
    for (const [k, v] of Object.entries(query)) {
      if (v !== undefined && v !== null && v !== "") {
        url.searchParams.set(k, String(v));
      }
    }
  }
  const targetUrl = baseUrl ? url.toString() : `${url.pathname}${url.search}`;

  const execute = async (forceRefresh = false): Promise<Response> => {
    if (forceRefresh) {
      tokenCache.delete(`${appId}:${userId}`);
    }
    const token = await mintEndUserToken(appId, userId);
    const headers: Record<string, string> = {
      Authorization: `Bearer ${token}`,
    };
    if (json !== undefined) {
      headers["Content-Type"] = "application/json";
    }
    return fetch(targetUrl, {
      method,
      headers,
      body: json !== undefined ? JSON.stringify(json) : undefined,
    });
  };

  let resp = await execute(false);
  if (resp.status === 401) {
    resp = await execute(true);
  }

  if (!resp.ok) {
    const raw = await resp.text();
    throw parseApiError(resp.status, raw);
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
