export type ThemeMode = "light" | "dark";

const STORAGE_KEY = "saas_agent_admin_theme_v1";

type Listener = (mode: ThemeMode) => void;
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

function loadInitialMode(): ThemeMode {
  const ls = getStorage();
  if (!ls) return "light";
  try {
    const raw = ls.getItem(STORAGE_KEY);
    return raw === "dark" ? "dark" : "light";
  } catch {
    return "light";
  }
}

let currentMode: ThemeMode = loadInitialMode();

function persistMode(mode: ThemeMode): void {
  const ls = getStorage();
  if (!ls) return;
  try {
    ls.setItem(STORAGE_KEY, mode);
  } catch {
    // Ignore quota errors.
  }
}

function notify(): void {
  for (const fn of listeners) {
    fn(currentMode);
  }
}

export const themeStore = {
  getMode(): ThemeMode {
    return currentMode;
  },

  setMode(mode: ThemeMode): void {
    if (mode === currentMode) return;
    currentMode = mode;
    persistMode(mode);
    notify();
  },

  toggle(): ThemeMode {
    const next: ThemeMode = currentMode === "dark" ? "light" : "dark";
    currentMode = next;
    persistMode(next);
    notify();
    return next;
  },

  subscribe(listener: Listener): () => void {
    listeners.add(listener);
    return () => {
      listeners.delete(listener);
    };
  },
};
