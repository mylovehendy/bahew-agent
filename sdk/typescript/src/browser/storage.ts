import type { TokenSession, TokenStore } from "../auth.ts";
import type { RunCheckpoint, RunCheckpointStore } from "../runtime/runController.ts";

export interface StorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

const TERMINAL_STATUS_SET = new Set<string>(["completed", "failed", "cancelled"]);

function safeGetBrowserStorage(kind: "session" | "local"): StorageLike | null {
  if (typeof globalThis === "undefined") return null;
  try {
    const g = globalThis as { sessionStorage?: StorageLike; localStorage?: StorageLike };
    const storage = kind === "session" ? g.sessionStorage : g.localStorage;
    if (!storage) return null;
    // Probe access (can throw in sandboxed iframes / private mode)
    const testKey = "__saas_agent_probe__";
    storage.setItem(testKey, "1");
    storage.removeItem(testKey);
    return storage;
  } catch {
    return null;
  }
}

/**
 * Browser Web Storage-backed `TokenStore`.
 *
 * Defaults to `sessionStorage` to reduce cross-tab / long-lived XSS persistence;
 * pass `storage: localStorage` when explicit cross-tab reload persistence is required.
 * Gracefully falls back to in-memory storage during SSR / Node evaluation.
 */
export class BrowserStorageTokenStore implements TokenStore {
  private readonly storageKey: string;
  private readonly storage: StorageLike | null;
  private memoryFallback: TokenSession | null = null;

  constructor(options?: { storageKey?: string; storage?: StorageLike | null }) {
    this.storageKey = options?.storageKey ?? "saas_agent_token_session";
    this.storage = options?.storage !== undefined
      ? options.storage
      : safeGetBrowserStorage("session");
  }

  getSession(): TokenSession | null {
    if (!this.storage) {
      return this.memoryFallback;
    }
    try {
      const raw = this.storage.getItem(this.storageKey);
      if (!raw) return null;
      return JSON.parse(raw) as TokenSession;
    } catch {
      return this.memoryFallback;
    }
  }

  saveSession(session: TokenSession): void {
    this.memoryFallback = session;
    if (!this.storage) return;
    try {
      this.storage.setItem(this.storageKey, JSON.stringify(session));
    } catch {
      // Keep memory fallback on quota errors
    }
  }

  clear(): void {
    this.memoryFallback = null;
    if (!this.storage) return;
    try {
      this.storage.removeItem(this.storageKey);
    } catch {
      // Ignore storage removal errors
    }
  }
}

/**
 * Browser `localStorage`-backed `RunCheckpointStore` for page-reload and tab-recovery resilience.
 * Gracefully falls back to an in-memory map during SSR / Node evaluation.
 */
export class BrowserStorageRunCheckpointStore implements RunCheckpointStore {
  private readonly storageKey: string;
  private readonly storage: StorageLike | null;
  private readonly memory = new Map<string, RunCheckpoint>();

  constructor(options?: { storageKey?: string; storage?: StorageLike | null }) {
    this.storageKey = options?.storageKey ?? "saas_agent_run_checkpoints";
    this.storage = options?.storage !== undefined
      ? options.storage
      : safeGetBrowserStorage("local");
    this.loadFromStorage();
  }

  private loadFromStorage(): void {
    if (!this.storage) return;
    try {
      const raw = this.storage.getItem(this.storageKey);
      if (!raw) return;
      const list = JSON.parse(raw) as RunCheckpoint[];
      if (Array.isArray(list)) {
        for (const cp of list) {
          if (cp && typeof cp.localTurnId === "string") {
            this.memory.set(cp.localTurnId, cp);
          }
        }
      }
    } catch {
      // Ignore corrupted checkpoint JSON
    }
  }

  private persist(): void {
    if (!this.storage) return;
    try {
      this.storage.setItem(this.storageKey, JSON.stringify(Array.from(this.memory.values())));
    } catch {
      // Keep memory state on quota errors
    }
  }

  upsert(checkpoint: RunCheckpoint): void {
    this.memory.set(checkpoint.localTurnId, checkpoint);
    this.persist();
  }

  getByLocalTurnId(localTurnId: string): RunCheckpoint | null {
    return this.memory.get(localTurnId) ?? null;
  }

  getByRunId(runId: string): RunCheckpoint | null {
    for (const item of this.memory.values()) {
      if (item.runId === runId) return item;
    }
    return null;
  }

  listPending(conversationId?: string | null): RunCheckpoint[] {
    const out: RunCheckpoint[] = [];
    for (const cp of this.memory.values()) {
      if (
        (conversationId === undefined || conversationId === null || cp.conversationId === conversationId) &&
        !TERMINAL_STATUS_SET.has(cp.status)
      ) {
        out.push(cp);
      }
    }
    return out;
  }

  updateProgress(runId: string, lastSeq: number, status: string): void {
    const match = this.getByRunId(runId);
    if (!match) return;
    this.memory.set(match.localTurnId, {
      ...match,
      lastSeq: Math.max(match.lastSeq, lastSeq),
      status,
      updatedAtEpochMs: Date.now(),
    });
    this.persist();
  }

  delete(localTurnId: string): void {
    this.memory.delete(localTurnId);
    this.persist();
  }
}
