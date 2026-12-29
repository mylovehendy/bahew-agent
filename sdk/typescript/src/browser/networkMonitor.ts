import { StateStore, type ReadonlyStateStore } from "../runtime/observable.ts";
import type { NetworkMonitor } from "../runtime/runController.ts";

/**
 * Browser connectivity monitor wrapping `navigator.onLine` and `window` online/offline events.
 * Safe to instantiate during SSR / Node evaluation (defaults to online).
 */
export class BrowserNetworkMonitor implements NetworkMonitor {
  private readonly store: StateStore<boolean>;
  private readonly onOnline: () => void;
  private readonly onOffline: () => void;
  private readonly target: EventTarget | null;

  constructor(options?: { target?: EventTarget | null; initialOnline?: boolean }) {
    const hasNavigator = typeof navigator !== "undefined" && typeof navigator.onLine === "boolean";
    const initial = options?.initialOnline ?? (hasNavigator ? navigator.onLine : true);
    this.store = new StateStore<boolean>(initial);
    this.target = options?.target !== undefined
      ? options.target
      : typeof window !== "undefined"
        ? window
        : null;

    this.onOnline = () => this.store.set(true);
    this.onOffline = () => this.store.set(false);

    if (this.target && typeof this.target.addEventListener === "function") {
      this.target.addEventListener("online", this.onOnline);
      this.target.addEventListener("offline", this.onOffline);
    }
  }

  get isOnline(): ReadonlyStateStore<boolean> {
    return this.store.asReadonly();
  }

  close(): void {
    if (this.target && typeof this.target.removeEventListener === "function") {
      this.target.removeEventListener("online", this.onOnline);
      this.target.removeEventListener("offline", this.onOffline);
    }
  }
}
