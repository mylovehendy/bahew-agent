import type { PlatformUser } from "../types/api";

export type AuthMode = "platform" | "api_key";

export interface ActiveAppContext {
  id: string;
  slug: string;
  name: string;
  appToken?: string | null;
}

export interface AuthSessionState {
  mode: AuthMode | null;
  platformAccessToken: string | null;
  platformRefreshToken: string | null;
  platformUser: PlatformUser | null;
  directApiKey: string | null;
  activeApp: ActiveAppContext | null;
  platformAdminKey: string | null;
}

const STORAGE_KEY = "saas_agent_admin_auth_v1";
const ADMIN_KEY_STORAGE = "saas_agent_admin_operator_key_v1";

type Listener = (state: AuthSessionState) => void;
const listeners = new Set<Listener>();

function getStorage(): Storage | null {
  try {
    if (typeof window !== "undefined" && window.localStorage) {
      return window.localStorage;
    }
  } catch {
    // Ignore storage access errors in non-browser/test environments.
  }
  return null;
}

function getSessionStorage(): Storage | null {
  try {
    if (typeof window !== "undefined" && window.sessionStorage) {
      return window.sessionStorage;
    }
  } catch {
    // Ignore storage access errors.
  }
  return null;
}

const emptyState: AuthSessionState = {
  mode: null,
  platformAccessToken: null,
  platformRefreshToken: null,
  platformUser: null,
  directApiKey: null,
  activeApp: null,
  platformAdminKey: null,
};

function loadInitialState(): AuthSessionState {
  const ls = getStorage();
  const ss = getSessionStorage();
  if (!ls) {
    return { ...emptyState };
  }
  try {
    const raw = ls.getItem(STORAGE_KEY);
    const parsed = raw ? (JSON.parse(raw) as Partial<AuthSessionState>) : {};
    const isSuper = parsed.mode === "platform" && parsed.platformUser?.role === "superadmin";
    let adminKey: string | null = null;
    if (isSuper) {
      adminKey = ss?.getItem(ADMIN_KEY_STORAGE) || null;
    } else if (ss) {
      ss.removeItem(ADMIN_KEY_STORAGE);
    }
    return {
      mode: parsed.mode ?? null,
      platformAccessToken: parsed.platformAccessToken ?? null,
      platformRefreshToken: parsed.platformRefreshToken ?? null,
      platformUser: parsed.platformUser ?? null,
      directApiKey: parsed.directApiKey ?? null,
      activeApp: parsed.activeApp ?? null,
      platformAdminKey: adminKey,
    };
  } catch {
    return { ...emptyState };
  }
}

let state: AuthSessionState = loadInitialState();

function persist(next: AuthSessionState): void {
  const ls = getStorage();
  const ss = getSessionStorage();
  if (ls) {
    try {
      const toPersist = {
        mode: next.mode,
        platformAccessToken: next.platformAccessToken,
        platformRefreshToken: next.platformRefreshToken,
        platformUser: next.platformUser,
        directApiKey: next.directApiKey,
        activeApp: next.activeApp,
      };
      ls.setItem(STORAGE_KEY, JSON.stringify(toPersist));
    } catch {
      // Ignore quota errors.
    }
  }
  if (ss) {
    try {
      if (next.platformAdminKey) {
        ss.setItem(ADMIN_KEY_STORAGE, next.platformAdminKey);
      } else {
        ss.removeItem(ADMIN_KEY_STORAGE);
      }
    } catch {
      // Ignore quota errors.
    }
  }
}

function notify(): void {
  for (const fn of listeners) {
    fn(state);
  }
}

export const authStore = {
  getState(): AuthSessionState {
    return state;
  },

  subscribe(listener: Listener): () => void {
    listeners.add(listener);
    return () => {
      listeners.delete(listener);
    };
  },

  setPlatformSession(payload: {
    accessToken: string;
    refreshToken: string;
    user: PlatformUser;
  }): void {
    const keepActiveApp =
      state.mode === "platform" && state.platformUser?.id === payload.user.id;
    state = {
      ...state,
      mode: "platform",
      platformAccessToken: payload.accessToken,
      platformRefreshToken: payload.refreshToken,
      platformUser: payload.user,
      directApiKey: null,
      activeApp: keepActiveApp ? state.activeApp : null,
      platformAdminKey: payload.user.role === "superadmin" ? state.platformAdminKey : null,
    };
    persist(state);
    notify();
  },

  setApiKeySession(payload: {
    apiKey: string;
    app: { id: string; slug: string; name: string };
  }): void {
    state = {
      ...state,
      mode: "api_key",
      platformAccessToken: null,
      platformRefreshToken: null,
      platformUser: null,
      directApiKey: payload.apiKey,
      activeApp: {
        id: payload.app.id,
        slug: payload.app.slug,
        name: payload.app.name,
        appToken: null,
      },
      platformAdminKey: null,
    };
    persist(state);
    notify();
  },

  setActiveApp(app: ActiveAppContext | null): void {
    state = {
      ...state,
      activeApp: app,
    };
    persist(state);
    notify();
  },

  setPlatformAdminKey(key: string | null): void {
    if (!(state.mode === "platform" && state.platformUser?.role === "superadmin")) {
      state = {
        ...state,
        platformAdminKey: null,
      };
      persist(state);
      notify();
      return;
    }
    const trimmed = key ? key.trim() : null;
    state = {
      ...state,
      platformAdminKey: trimmed || null,
    };
    persist(state);
    notify();
  },

  clearSession(): void {
    state = { ...emptyState };
    persist(state);
    notify();
  },
};
