/**
 * Framework-agnostic reactive primitives compatible with React `useSyncExternalStore`,
 * Vue composables, Svelte stores, Angular signals, and vanilla JS/Node.
 */

export type Unsubscribe = () => void;

export interface ReadonlyStateStore<T> {
  readonly value: T;
  subscribe(listener: (value: T) => void, emitImmediately?: boolean): Unsubscribe;
}

export class StateStore<T> implements ReadonlyStateStore<T> {
  private current: T;
  private readonly listeners = new Set<(value: T) => void>();

  constructor(initialValue: T) {
    this.current = initialValue;
  }

  get value(): T {
    return this.current;
  }

  set(next: T): void {
    if (Object.is(this.current, next)) {
      return;
    }
    this.current = next;
    for (const listener of this.listeners) {
      listener(next);
    }
  }

  update(updater: (current: T) => T): void {
    this.set(updater(this.current));
  }

  subscribe(listener: (value: T) => void, emitImmediately = false): Unsubscribe {
    this.listeners.add(listener);
    if (emitImmediately) {
      listener(this.current);
    }
    return () => {
      this.listeners.delete(listener);
    };
  }

  asReadonly(): ReadonlyStateStore<T> {
    return this;
  }
}

export class EventChannel<T> {
  private readonly listeners = new Set<(value: T) => void>();

  emit(value: T): void {
    for (const listener of this.listeners) {
      listener(value);
    }
  }

  subscribe(listener: (value: T) => void): Unsubscribe {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }

  clear(): void {
    this.listeners.clear();
  }
}
