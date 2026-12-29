import { SaasAgentApiError, SaasAgentNetworkError } from "../error.ts";
import type { AguiSseFrame } from "../protocol/agui.ts";
import {
  isRunStatusTerminal,
  normalizeRunStatus,
  RunStatus,
  type CreateRunRequest,
  type ResumeRunRequest,
  type RunInfo,
} from "../protocol/models.ts";
import type { SaasAgentHttpClient } from "../transport/httpClient.ts";
import { generateUuid } from "../utils/encoding.ts";
import { StateStore, type ReadonlyStateStore } from "./observable.ts";
import { AguiEventReducer, createInitialRunUiState, type RunUiState } from "./reducer.ts";

export interface RunCheckpoint {
  localTurnId: string;
  conversationId: string;
  idempotencyKey: string;
  runId: string | null;
  lastSeq: number;
  status: string;
  updatedAtEpochMs: number;
}

export interface RunCheckpointStore {
  upsert(checkpoint: RunCheckpoint): void | Promise<void>;
  getByLocalTurnId(localTurnId: string): RunCheckpoint | null | Promise<RunCheckpoint | null>;
  getByRunId(runId: string): RunCheckpoint | null | Promise<RunCheckpoint | null>;
  listPending(conversationId?: string | null): RunCheckpoint[] | Promise<RunCheckpoint[]>;
  updateProgress(runId: string, lastSeq: number, status: string): void | Promise<void>;
  delete(localTurnId: string): void | Promise<void>;
}

const TERMINAL_STATUS_SET = new Set<string>(["completed", "failed", "cancelled"]);

export class InMemoryRunCheckpointStore implements RunCheckpointStore {
  private readonly items = new Map<string, RunCheckpoint>();

  upsert(checkpoint: RunCheckpoint): void {
    this.items.set(checkpoint.localTurnId, checkpoint);
  }

  getByLocalTurnId(localTurnId: string): RunCheckpoint | null {
    return this.items.get(localTurnId) ?? null;
  }

  getByRunId(runId: string): RunCheckpoint | null {
    for (const item of this.items.values()) {
      if (item.runId === runId) return item;
    }
    return null;
  }

  listPending(conversationId?: string | null): RunCheckpoint[] {
    const out: RunCheckpoint[] = [];
    for (const cp of this.items.values()) {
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
    this.items.set(match.localTurnId, {
      ...match,
      lastSeq: Math.max(match.lastSeq, lastSeq),
      status,
      updatedAtEpochMs: Date.now(),
    });
  }

  delete(localTurnId: string): void {
    this.items.delete(localTurnId);
  }
}

export interface NetworkMonitor {
  readonly isOnline: ReadonlyStateStore<boolean>;
}

export class AlwaysOnlineNetworkMonitor implements NetworkMonitor {
  private readonly store = new StateStore<boolean>(true);
  readonly isOnline: ReadonlyStateStore<boolean> = this.store.asReadonly();
}

export interface ResiliencePolicy {
  maxStreamReconnectAttempts: number;
  initialBackoffMs: number;
  maxBackoffMs: number;
  createRunRetriesOnNetworkError: number;
}

export const DEFAULT_RESILIENCE_POLICY: ResiliencePolicy = {
  maxStreamReconnectAttempts: 12,
  initialBackoffMs: 500,
  maxBackoffMs: 15_000,
  createRunRetriesOnNetworkError: 3,
};

function isAbortError(err: unknown): boolean {
  return (
    (err instanceof DOMException && err.name === "AbortError") ||
    (err instanceof Error && err.name === "AbortError")
  );
}

function delayWithSignal(ms: number, signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) {
    return Promise.reject(signal.reason ?? new DOMException("Aborted", "AbortError"));
  }
  return new Promise<void>((resolve, reject) => {
    const timer = setTimeout(() => {
      if (signal) signal.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      clearTimeout(timer);
      reject(signal?.reason ?? new DOMException("Aborted", "AbortError"));
    };
    if (signal) {
      signal.addEventListener("abort", onAbort, { once: true });
    }
  });
}

/**
 * Coordinates resilient decoupled Run execution, idempotency, `after_seq`
 * reconnection, LRO run-chain following, HITL resume, and post-reload recovery.
 */
export class ResilientRunController {
  private readonly httpClient: SaasAgentHttpClient;
  private readonly checkpointStore: RunCheckpointStore;
  private readonly networkMonitor: NetworkMonitor;
  private readonly policy: ResiliencePolicy;

  constructor(options: {
    httpClient: SaasAgentHttpClient;
    checkpointStore?: RunCheckpointStore;
    networkMonitor?: NetworkMonitor;
    policy?: Partial<ResiliencePolicy>;
  }) {
    this.httpClient = options.httpClient;
    this.checkpointStore = options.checkpointStore ?? new InMemoryRunCheckpointStore();
    this.networkMonitor = options.networkMonitor ?? new AlwaysOnlineNetworkMonitor();
    this.policy = { ...DEFAULT_RESILIENCE_POLICY, ...options.policy };
  }

  /**
   * Executes a decoupled Run:
   * 1. Persists local checkpoint with deterministic `Idempotency-Key` BEFORE network call.
   * 2. Creates the Run (`POST /v1/conversations/{id}/runs?stream=false`), retrying network errors safely.
   * 3. Streams `/v1/runs/{runId}/events?after_seq={lastSeq}` with automatic backoff + network-aware reconnect.
   */
  async *sendMessageAndStream(
    conversationId: string,
    request: CreateRunRequest,
    options?: {
      localTurnId?: string;
      idempotencyKey?: string;
      signal?: AbortSignal;
    },
  ): AsyncGenerator<AguiSseFrame> {
    const localTurnId = options?.localTurnId ?? generateUuid();
    const idempotencyKey = options?.idempotencyKey ?? generateUuid();
    const initialCheckpoint: RunCheckpoint = {
      localTurnId,
      conversationId,
      idempotencyKey,
      runId: null,
      lastSeq: 0,
      status: "queued_local",
      updatedAtEpochMs: Date.now(),
    };
    await this.checkpointStore.upsert(initialCheckpoint);

    const runInfo = await this.createRunIdempotent(
      conversationId,
      request,
      idempotencyKey,
      options?.signal,
    );
    await this.checkpointStore.upsert({
      ...initialCheckpoint,
      runId: runInfo.id,
      status: runInfo.status,
      updatedAtEpochMs: Date.now(),
    });

    yield* this.streamAndPersist(runInfo.id, 0, options?.signal);
  }

  /**
   * Subscribes/reconnects to an existing Run from `afterSeq` with deduplication and auto-reconnect.
   */
  async *streamRunWithReconnect(
    runId: string,
    afterSeq = 0,
    signal?: AbortSignal,
  ): AsyncGenerator<AguiSseFrame> {
    yield* this.streamAndPersist(runId, afterSeq, signal);
  }

  /**
   * Streams `runId` from `afterSeq` and automatically continues into any child `resumed_by_run_id`
   * Run (e.g., when a server-side LRO video task finishes and auto-resumes a paused Run).
   */
  async *followRunChain(
    runId: string,
    afterSeq = 0,
    signal?: AbortSignal,
  ): AsyncGenerator<AguiSseFrame> {
    const visited = new Set<string>();
    let currentRunId: string | null = runId;
    let currentAfterSeq = afterSeq;

    while (currentRunId !== null && !visited.has(currentRunId)) {
      visited.add(currentRunId);
      yield* this.streamAndPersist(currentRunId, currentAfterSeq, signal);

      let latest: RunInfo | null = null;
      try {
        latest = await this.httpClient.getJson<RunInfo>(`/v1/runs/${currentRunId}`, { signal });
      } catch (err) {
        if (isAbortError(err)) throw err;
        break;
      }

      const nextRunId: string | null | undefined = latest.resumed_by_run_id;
      if (nextRunId && nextRunId.trim().length > 0 && !visited.has(nextRunId)) {
        await this.checkpointStore.updateProgress(
          currentRunId,
          latest.last_event_seq,
          RunStatus.COMPLETED,
        );
        const existingChild = await this.checkpointStore.getByRunId(nextRunId);
        if (!existingChild) {
          await this.checkpointStore.upsert({
            localTurnId: generateUuid(),
            conversationId: latest.conversation_id,
            idempotencyKey: `resume-chain-${nextRunId}`,
            runId: nextRunId,
            lastSeq: 0,
            status: RunStatus.RUNNING,
            updatedAtEpochMs: Date.now(),
          });
        }
        currentRunId = nextRunId;
        currentAfterSeq = 0;
      } else {
        currentRunId = null;
      }
    }
  }

  /**
   * Resumes a paused HITL Run and automatically streams the newly created child Run.
   */
  async *resumeRunAndStream(
    pausedRunId: string,
    request: ResumeRunRequest,
    options?: { idempotencyKey?: string; signal?: AbortSignal },
  ): AsyncGenerator<AguiSseFrame> {
    const idempotencyKey = options?.idempotencyKey ?? generateUuid();
    const resumed = await this.httpClient.postJson<RunInfo>(
      `/v1/runs/${pausedRunId}/resume`,
      request,
      {
        headers: { "Idempotency-Key": idempotencyKey },
        signal: options?.signal,
      },
    );
    const existing = await this.checkpointStore.getByRunId(pausedRunId);
    await this.checkpointStore.upsert({
      localTurnId: generateUuid(),
      conversationId: resumed.conversation_id,
      idempotencyKey,
      runId: resumed.id,
      lastSeq: 0,
      status: resumed.status,
      updatedAtEpochMs: Date.now(),
    });
    if (existing) {
      await this.checkpointStore.updateProgress(pausedRunId, existing.lastSeq, RunStatus.COMPLETED);
    }
    yield* this.streamAndPersist(resumed.id, 0, options?.signal);
  }

  /**
   * Inspects local checkpoints left unfinished before page reload/tab close and reconciles
   * their authoritative status from `GET /v1/runs/{run_id}`, automatically advancing any
   * paused LRO Run to its `resumed_by_run_id` child Run if the server already resumed it.
   */
  async reconcilePendingRuns(
    conversationId?: string | null,
    signal?: AbortSignal,
  ): Promise<RunInfo[]> {
    const pending = await this.checkpointStore.listPending(conversationId);
    const activeOrPaused: RunInfo[] = [];
    const seenRunIds = new Set<string>();

    for (const cp of pending) {
      let currentId: string | null = cp.runId;
      let currentCheckpointSeq = cp.lastSeq;
      const visited = new Set<string>();

      while (currentId !== null && !visited.has(currentId)) {
        visited.add(currentId);
        let latest: RunInfo | null = null;
        try {
          latest = await this.httpClient.getJson<RunInfo>(`/v1/runs/${currentId}`, { signal });
        } catch (err) {
          if (isAbortError(err)) throw err;
          break;
        }

        const nextRunId: string | null | undefined = latest.resumed_by_run_id;
        if (nextRunId && nextRunId.trim().length > 0 && !visited.has(nextRunId)) {
          await this.checkpointStore.updateProgress(
            currentId,
            Math.max(currentCheckpointSeq, latest.last_event_seq),
            RunStatus.COMPLETED,
          );
          const existingChild = await this.checkpointStore.getByRunId(nextRunId);
          if (!existingChild) {
            await this.checkpointStore.upsert({
              localTurnId: generateUuid(),
              conversationId: latest.conversation_id,
              idempotencyKey: `reconcile-child-${nextRunId}`,
              runId: nextRunId,
              lastSeq: 0,
              status: RunStatus.RUNNING,
              updatedAtEpochMs: Date.now(),
            });
            currentCheckpointSeq = 0;
          } else {
            currentCheckpointSeq = existingChild.lastSeq;
          }
          currentId = nextRunId;
        } else {
          await this.checkpointStore.updateProgress(currentId, currentCheckpointSeq, latest.status);
          if (
            (!isRunStatusTerminal(latest.status) || latest.last_event_seq > currentCheckpointSeq) &&
            !seenRunIds.has(latest.id)
          ) {
            seenRunIds.add(latest.id);
            activeOrPaused.push(latest);
          }
          currentId = null;
        }
      }
    }
    return activeOrPaused;
  }

  /**
   * Folds an async iterable of `AguiSseFrame` into immutable `RunUiState` snapshots
   * with optional high-frequency delta coalescing (default 33ms).
   */
  async *observeReducedState(
    frames: AsyncIterable<AguiSseFrame>,
    options?: { coalesceWindowMs?: number; initialState?: RunUiState },
  ): AsyncGenerator<RunUiState> {
    const coalesceWindowMs = options?.coalesceWindowMs ?? 33;
    const reducer = new AguiEventReducer(options?.initialState ?? createInitialRunUiState());
    let lastEmitAtMs = 0;
    let dirty = false;

    for await (const frame of frames) {
      const updated = reducer.apply(frame.seq, frame.event);
      const isBoundary =
        frame.event.type !== "TEXT_MESSAGE_CONTENT" &&
        frame.event.type !== "REASONING_MESSAGE_CONTENT" &&
        frame.event.type !== "TOOL_CALL_ARGS";
      const now = Date.now();
      if (isBoundary || coalesceWindowMs <= 0 || now - lastEmitAtMs >= coalesceWindowMs) {
        yield updated;
        lastEmitAtMs = now;
        dirty = false;
      } else {
        dirty = true;
      }
    }
    if (dirty) {
      yield reducer.snapshot();
    }
  }

  private async createRunIdempotent(
    conversationId: string,
    request: CreateRunRequest,
    idempotencyKey: string,
    signal?: AbortSignal,
  ): Promise<RunInfo> {
    let attempt = 0;
    while (true) {
      try {
        return await this.httpClient.postJson<RunInfo>(
          `/v1/conversations/${conversationId}/runs`,
          request,
          {
            query: { stream: "false" },
            headers: { "Idempotency-Key": idempotencyKey },
            signal,
          },
        );
      } catch (err) {
        if (isAbortError(err)) throw err;
        if (err instanceof SaasAgentNetworkError) {
          attempt++;
          if (attempt > this.policy.createRunRetriesOnNetworkError) throw err;
          await this.waitOnlineOrBackoff(attempt, signal);
          continue;
        }
        if (err instanceof SaasAgentApiError) {
          if (!err.isRetryable || attempt >= this.policy.createRunRetriesOnNetworkError) throw err;
          attempt++;
          await this.waitOnlineOrBackoff(attempt, signal);
          continue;
        }
        throw err;
      }
    }
  }

  private async *streamAndPersist(
    runId: string,
    startAfterSeq: number,
    signal?: AbortSignal,
  ): AsyncGenerator<AguiSseFrame> {
    let watermark = startAfterSeq;
    let attempts = 0;
    let sawTerminal = false;

    while (!sawTerminal) {
      if (signal?.aborted) {
        throw signal.reason ?? new DOMException("Aborted", "AbortError");
      }
      try {
        for await (const frame of this.httpClient.streamSse(`/v1/runs/${runId}/events`, {
          method: "GET",
          query: { after_seq: String(watermark) },
          headers: { "Last-Event-ID": String(watermark) },
          signal,
        })) {
          attempts = 0;
          const frameSeq = frame.seq;
          if (frameSeq !== null && frameSeq <= watermark && watermark > 0) {
            continue;
          }
          if (frameSeq !== null && frameSeq > watermark) {
            watermark = frameSeq;
          }
          if (frame.event.type === "RUN_FINISHED") {
            sawTerminal = true;
            const status =
              frame.event.outcome?.type === "interrupt"
                ? RunStatus.PAUSED
                : frame.event.outcome?.type === "cancelled"
                  ? RunStatus.CANCELLED
                  : RunStatus.COMPLETED;
            await this.checkpointStore.updateProgress(runId, watermark, status);
          } else if (frame.event.type === "RUN_ERROR") {
            sawTerminal = true;
            await this.checkpointStore.updateProgress(runId, watermark, RunStatus.FAILED);
          } else {
            await this.checkpointStore.updateProgress(runId, watermark, RunStatus.RUNNING);
          }
          yield frame;
        }

        if (!sawTerminal) {
          const runInfo = await this.httpClient.getJson<RunInfo>(`/v1/runs/${runId}`, { signal });
          await this.checkpointStore.updateProgress(runId, watermark, runInfo.status);
          const normStatus = normalizeRunStatus(runInfo.status);
          if (isRunStatusTerminal(normStatus) || normStatus === RunStatus.PAUSED) {
            sawTerminal = true;
          } else {
            attempts++;
            if (attempts > this.policy.maxStreamReconnectAttempts) {
              throw new SaasAgentNetworkError(
                `SSE stream ended before terminal state for run ${runId}`,
              );
            }
            await this.waitOnlineOrBackoff(attempts, signal);
          }
        }
      } catch (err) {
        if (isAbortError(err)) throw err;
        if (err instanceof SaasAgentNetworkError) {
          attempts++;
          if (attempts > this.policy.maxStreamReconnectAttempts) throw err;
          await this.waitOnlineOrBackoff(attempts, signal);
          continue;
        }
        if (err instanceof SaasAgentApiError) {
          if (!err.isRetryable || attempts >= this.policy.maxStreamReconnectAttempts) throw err;
          attempts++;
          await this.waitOnlineOrBackoff(attempts, signal);
          continue;
        }
        throw err;
      }
    }
  }

  private async waitOnlineOrBackoff(attempt: number, signal?: AbortSignal): Promise<void> {
    if (!this.networkMonitor.isOnline.value) {
      await new Promise<void>((resolve, reject) => {
        if (signal?.aborted) {
          reject(signal.reason ?? new DOMException("Aborted", "AbortError"));
          return;
        }
        const unsubscribe = this.networkMonitor.isOnline.subscribe((online) => {
          if (online) {
            unsubscribe();
            if (signal) signal.removeEventListener("abort", onAbort);
            resolve();
          }
        });
        const onAbort = () => {
          unsubscribe();
          reject(signal?.reason ?? new DOMException("Aborted", "AbortError"));
        };
        if (signal) {
          signal.addEventListener("abort", onAbort, { once: true });
        }
      });
      return;
    }

    const exp = this.policy.initialBackoffMs * (1 << Math.min(attempt - 1, 6));
    const capped = Math.min(exp, this.policy.maxBackoffMs);
    const jitter = Math.floor(Math.random() * Math.max(100, Math.floor(capped / 4)));
    await delayWithSignal(capped + jitter, signal);
  }
}
