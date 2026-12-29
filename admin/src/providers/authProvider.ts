import type { AuthProvider } from "@refinedev/core";
import { isPlatformSuperadmin } from "../lib/adminAccess";
import { apiRequest, getApiBaseUrl, parseApiError, reconcileActiveApp } from "../lib/apiClient";
import { authStore } from "../lib/authStore";
import { clearImpersonationCache } from "../lib/userImpersonation";
import type { PlatformAuthTokenResponse, PlatformUser } from "../types/api";

export interface LoginVariables {
  mode?: "platform" | "api_key";
  email?: string;
  password?: string;
  apiKey?: string;
}

export interface RegisterVariables {
  email: string;
  password: string;
  display_name: string;
  turnstile_token?: string;
}

async function autoSelectFirstAppIfNeeded(): Promise<void> {
  await reconcileActiveApp({ forceRefreshToken: true }).catch(() => null);
}

export const authProvider: AuthProvider = {
  login: async (params: LoginVariables) => {
    if (params.mode === "api_key" && params.apiKey) {
      const apiKey = params.apiKey.trim();
      const resp = await fetch(`${getApiBaseUrl()}/v1/apps/me`, {
        headers: { "X-API-Key": apiKey },
      });
      if (!resp.ok) {
        const err = parseApiError(resp.status, await resp.text());
        return {
          success: false,
          error: err,
        };
      }
      const appInfo = (await resp.json()) as {
        id: string;
        slug: string;
        name: string;
        is_app_client?: boolean;
      };
      if (appInfo.is_app_client === false) {
        return {
          success: false,
          error: {
            name: "InsufficientScope",
            message: "该 API Key 缺少 app:manage 管理权限，无法进入管理后台",
          },
        };
      }
      authStore.setApiKeySession({
        apiKey,
        app: {
          id: appInfo.id,
          slug: appInfo.slug,
          name: appInfo.name,
        },
      });
      return {
        success: true,
        redirectTo: "/agents",
      };
    }

    try {
      const data = await apiRequest<PlatformAuthTokenResponse>("/v1/platform/auth/login", {
        method: "POST",
        plane: "none",
        json: {
          email: params.email?.trim() || "",
          password: params.password || "",
        },
      });
      authStore.setPlatformSession({
        accessToken: data.access_token,
        refreshToken: data.refresh_token,
        user: data.user,
      });
      await autoSelectFirstAppIfNeeded();
      return {
        success: true,
        redirectTo: "/",
      };
    } catch (error) {
      return {
        success: false,
        error: error as Error,
      };
    }
  },

  register: async (params: RegisterVariables) => {
    try {
      const data = await apiRequest<PlatformAuthTokenResponse>("/v1/platform/auth/register", {
        method: "POST",
        plane: "none",
        json: {
          email: params.email.trim(),
          password: params.password,
          display_name: params.display_name.trim(),
          turnstile_token: params.turnstile_token || undefined,
        },
      });
      authStore.setPlatformSession({
        accessToken: data.access_token,
        refreshToken: data.refresh_token,
        user: data.user,
      });
      authStore.setActiveApp(null);
      return {
        success: true,
        redirectTo: "/",
        successNotification: {
          message: "开发者账号注册成功",
          description: data.verification_token
            ? `开发模式验证 Token: ${data.verification_token}`
            : undefined,
        },
      };
    } catch (error) {
      return {
        success: false,
        error: error as Error,
      };
    }
  },

  logout: async () => {
    const st = authStore.getState();
    if (st.mode === "platform" && st.platformAccessToken) {
      await apiRequest("/v1/platform/auth/logout", {
        method: "POST",
        plane: "platform",
        json: { refresh_token: st.platformRefreshToken },
      }).catch(() => undefined);
    }
    authStore.clearSession();
    clearImpersonationCache();
    return {
      success: true,
      redirectTo: "/login",
    };
  },

  check: async () => {
    const st = authStore.getState();
    if (st.mode === "api_key" && st.directApiKey) {
      return { authenticated: true };
    }
    if (st.mode === "platform" && st.platformAccessToken) {
      try {
        const user = await apiRequest<PlatformUser>("/v1/platform/auth/me", {
          plane: "platform",
        });
        const refreshedState = authStore.getState();
        if (refreshedState.platformAccessToken && refreshedState.platformRefreshToken) {
          authStore.setPlatformSession({
            accessToken: refreshedState.platformAccessToken,
            refreshToken: refreshedState.platformRefreshToken,
            user,
          });
        }
        await reconcileActiveApp().catch(() => null);
        return { authenticated: true };
      } catch {
        authStore.clearSession();
        return {
          authenticated: false,
          logout: true,
          redirectTo: "/login",
        };
      }
    }
    return {
      authenticated: false,
      redirectTo: "/login",
    };
  },

  onError: async (error: { statusCode?: number; code?: string }) => {
    if (error?.statusCode === 401 && error?.code === "UNAUTHENTICATED") {
      return {
        logout: true,
        redirectTo: "/login",
        error: error as unknown as Error,
      };
    }
    return { error: error as unknown as Error };
  },

  getIdentity: async () => {
    const st = authStore.getState();
    if (st.mode === "platform" && st.platformUser) {
      return {
        id: st.platformUser.id,
        name: st.platformUser.display_name,
        email: st.platformUser.email,
        mode: "platform",
      };
    }
    if (st.mode === "api_key" && st.activeApp) {
      return {
        id: st.activeApp.id,
        name: `App Key (${st.activeApp.name})`,
        email: st.activeApp.slug,
        mode: "api_key",
      };
    }
    return null;
  },

  getPermissions: async () => {
    const st = authStore.getState();
    const isSuperadmin = isPlatformSuperadmin(st);
    return {
      mode: st.mode,
      role: st.platformUser?.role ?? null,
      isSuperadmin,
      hasActiveApp: Boolean(st.activeApp?.id),
      hasPlatformAdminKey: isSuperadmin && Boolean(st.platformAdminKey),
    };
  },
};
