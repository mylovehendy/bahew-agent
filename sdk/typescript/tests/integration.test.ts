import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import http from "node:http";
import test from "node:test";
import {
  ApiErrorKind,
  BrowserAttachmentProcessor,
  BrowserNetworkMonitor,
  BrowserStorageRunCheckpointStore,
  BrowserStorageTokenStore,
  InMemoryRunCheckpointStore,
  InMemoryTokenStore,
  RunPhase,
  SaasAgentApiError,
  SaasAgentClient,
  SaasAgentError,
  type StorageLike,
  verifyWebhookSignature,
} from "../src/index.ts";

interface MockRouteHandler {
  (req: http.IncomingMessage, res: http.ServerResponse, url: URL, body: string): void;
}

async function withTestServer(
  handler: MockRouteHandler,
  fn: (baseUrl: string) => Promise<void>,
): Promise<void> {
  const server = http.createServer((req, res) => {
    const chunks: Buffer[] = [];
    req.on("data", (c: Buffer) => chunks.push(c));
    req.on("end", () => {
      const body = Buffer.concat(chunks).toString("utf8");
      const url = new URL(req.url ?? "/", "http://127.0.0.1");
      handler(req, res, url, body);
    });
  });

  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const addr = server.address();
  assert.ok(addr && typeof addr === "object");
  const baseUrl = `http://127.0.0.1:${addr.port}`;

  try {
    await fn(baseUrl);
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
}

function sendJson(res: http.ServerResponse, status: number, data: unknown): void {
  const payload = Buffer.from(JSON.stringify(data), "utf8");
  res.writeHead(status, {
    "Content-Type": "application/json",
    "Content-Length": payload.byteLength,
  });
  res.end(payload);
}

function createMemoryStorage(): StorageLike {
  const map = new Map<string, string>();
  return {
    getItem: (k) => map.get(k) ?? null,
    setItem: (k, v) => {
      map.set(k, v);
    },
    removeItem: (k) => {
      map.delete(k);
    },
  };
}

test("single-flight token refresh prevents concurrent refresh-token reuse", async () => {
  let refreshCalls = 0;

  await withTestServer(
    (req, res, url) => {
      if (url.pathname === "/v1/auth/refresh") {
        refreshCalls++;
        const count = refreshCalls;
        setTimeout(() => {
          sendJson(res, 200, {
            access_token: `jwt-new-${count}`,
            refresh_token: `rt-new-${count}`,
            token_type: "bearer",
            expires_in: 3600,
            user_id: "u-1",
            app_id: "a-1",
            scopes: ["runs:write"],
          });
        }, 40);
        return;
      }
      if (url.pathname === "/v1/apps/me") {
        if (req.headers.authorization === "Bearer jwt-expired") {
          sendJson(res, 401, { error: { code: "UNAUTHENTICATED", message: "Expired" } });
          return;
        }
        sendJson(res, 200, {
          id: "a-1",
          slug: "diary",
          name: "AI Diary",
          status: "active",
          rpm_limit: 60,
          tpm_limit: 100000,
          max_concurrent_runs: 10,
          current_user_id: "u-1",
          auth_type: "jwt",
          is_app_client: false,
        });
        return;
      }
      sendJson(res, 404, { error: { code: "NOT_FOUND", message: "Unknown" } });
    },
    async (baseUrl) => {
      const store = new InMemoryTokenStore({
        access_token: "jwt-expired",
        refresh_token: "rt-initial",
        expires_in: 3600,
      });
      const client = new SaasAgentClient({ baseUrl, tokenStore: store });

      const results = await Promise.all(
        Array.from({ length: 8 }, () => client.apps.getMyApp()),
      );

      assert.equal(refreshCalls, 1);
      assert.ok(results.every((r) => r.slug === "diary"));
      assert.equal(store.getSession()?.access_token, "jwt-new-1");
      assert.equal(store.getSession()?.refresh_token, "rt-new-1");
    },
  );
});

test("decoupled Run reconnects with after_seq and deduplicates events", async () => {
  let streamCalls = 0;
  let capturedIdempotencyKey: string | undefined;
  let capturedSecondAfterSeq: string | null = null;
  let capturedSecondLastEventId: string | undefined;

  await withTestServer(
    (req, res, url) => {
      if (url.pathname === "/v1/conversations/conv-1/runs" && req.method === "POST") {
        capturedIdempotencyKey = req.headers["idempotency-key"] as string | undefined;
        assert.equal(url.searchParams.get("stream"), "false");
        sendJson(res, 202, {
          id: "run-1",
          app_id: "a-1",
          user_id: "u-1",
          conversation_id: "conv-1",
          agent_id: "ag-1",
          adk_session_id: "sess-1",
          status: "queued",
          checkpoint_seq: 0,
          last_event_seq: 0,
          auto_resume_on_crash: false,
          created_at: "2026-12-01T00:00:00Z",
        });
        return;
      }
      if (url.pathname === "/v1/runs/run-1/events") {
        streamCalls++;
        if (streamCalls === 1) {
          res.writeHead(200, { "Content-Type": "text/event-stream" });
          res.write('id: 1\ndata: {"type":"RUN_STARTED","threadId":"conv-1","runId":"run-1"}\n\n');
          res.write('id: 2\ndata: {"type":"TEXT_MESSAGE_START","messageId":"m-1","role":"assistant"}\n\n');
          res.write('id: 3\ndata: {"type":"TEXT_MESSAGE_CONTENT","messageId":"m-1","delta":"Hello "}\n\n');
          res.end();
          return;
        }
        capturedSecondAfterSeq = url.searchParams.get("after_seq");
        capturedSecondLastEventId = req.headers["last-event-id"] as string | undefined;
        res.writeHead(200, { "Content-Type": "text/event-stream" });
        // Duplicate seq 3 must be filtered out
        res.write('id: 3\ndata: {"type":"TEXT_MESSAGE_CONTENT","messageId":"m-1","delta":"Hello "}\n\n');
        res.write('id: 4\ndata: {"type":"TEXT_MESSAGE_CONTENT","messageId":"m-1","delta":"World!"}\n\n');
        res.write('id: 5\ndata: {"type":"TEXT_MESSAGE_END","messageId":"m-1"}\n\n');
        res.write('id: 6\ndata: {"type":"RUN_FINISHED","threadId":"conv-1","runId":"run-1"}\n\n');
        res.end();
        return;
      }
      if (url.pathname === "/v1/runs/run-1") {
        sendJson(res, 200, {
          id: "run-1",
          app_id: "a-1",
          user_id: "u-1",
          conversation_id: "conv-1",
          agent_id: "ag-1",
          adk_session_id: "sess-1",
          status: "running",
          checkpoint_seq: 3,
          last_event_seq: 3,
          auto_resume_on_crash: false,
          created_at: "2026-12-01T00:00:00Z",
        });
        return;
      }
      sendJson(res, 404, { error: { code: "NOT_FOUND", message: "Unknown" } });
    },
    async (baseUrl) => {
      const checkpointStore = new InMemoryRunCheckpointStore();
      const client = new SaasAgentClient({
        baseUrl,
        token: "jwt-ok",
        checkpointStore,
        resiliencePolicy: { initialBackoffMs: 10, maxBackoffMs: 50 },
      });

      const frames = client.runs.sendMessageAndStream("conv-1", {
        message: "Say hi",
        idempotencyKey: "idem-fixed-1",
      });

      const states = [];
      for await (const s of client.runs.observeUiState(frames, { coalesceWindowMs: 0 })) {
        states.push(s);
      }
      const finalState = states[states.length - 1]!;

      assert.equal(capturedIdempotencyKey, "idem-fixed-1");
      assert.equal(streamCalls, 2);
      assert.equal(capturedSecondAfterSeq, "3");
      assert.equal(capturedSecondLastEventId, "3");
      assert.equal(finalState.phase, RunPhase.COMPLETED);
      assert.equal(finalState.lastSeq, 6);
      assert.equal(finalState.messages[0]?.text, "Hello World!");
      assert.equal(checkpointStore.getByRunId("run-1")?.lastSeq, 6);
      assert.equal(checkpointStore.getByRunId("run-1")?.status, "completed");
    },
  );
});

test("typed error mapping, multipart upload with metadata_json, and reconcilePendingRuns", async () => {
  let receivedMetadataJson: string | undefined;

  await withTestServer(
    (req, res, url, body) => {
      if (url.pathname === "/v1/files" && req.method === "POST") {
        if (body.includes("metadata_json") && body.includes("source")) {
          receivedMetadataJson = body;
        }
        sendJson(res, 201, {
          id: "file-1",
          app_id: "a-1",
          user_id: "u-1",
          filename: "note.txt",
          content_type: "text/plain",
          size_bytes: 5,
          sha256: "abc",
          storage_backend: "local",
          purpose: "attachment",
          metadata: { source: "web" },
          created_at: "2026-12-01T00:00:00Z",
        });
        return;
      }
      if (url.pathname === "/v1/runs/run-paused") {
        sendJson(res, 200, {
          id: "run-paused",
          app_id: "a-1",
          user_id: "u-1",
          conversation_id: "conv-1",
          agent_id: "ag-1",
          adk_session_id: "sess-1",
          status: "paused",
          checkpoint_seq: 4,
          last_event_seq: 4,
          auto_resume_on_crash: false,
          created_at: "2026-12-01T00:00:00Z",
        });
        return;
      }
      if (url.pathname === "/v1/conversations/conv-1/runs") {
        sendJson(res, 402, {
          error: { code: "PAYMENT_REQUIRED", message: "Balance insufficient" },
        });
        return;
      }
      sendJson(res, 404, { error: { code: "NOT_FOUND", message: "Not found" } });
    },
    async (baseUrl) => {
      const checkpointStore = new InMemoryRunCheckpointStore();
      checkpointStore.upsert({
        localTurnId: "turn-1",
        conversationId: "conv-1",
        idempotencyKey: "idem-1",
        runId: "run-paused",
        lastSeq: 4,
        status: "running",
        updatedAtEpochMs: Date.now(),
      });

      const client = new SaasAgentClient({ baseUrl, token: "jwt-ok", checkpointStore });

      const uploaded = await client.files.upload({
        filename: "note.txt",
        contentType: "text/plain",
        data: new TextEncoder().encode("hello"),
        metadata: { source: "web" },
      });
      assert.equal(uploaded.id, "file-1");
      assert.ok(receivedMetadataJson);

      const pending = await client.runs.reconcilePending("conv-1");
      assert.equal(pending.length, 1);
      assert.equal(pending[0]?.status, "paused");

      await assert.rejects(
        () => client.runs.create("conv-1", { message: "blocked" }),
        (err: unknown) =>
          err instanceof SaasAgentApiError &&
          err.statusCode === 402 &&
          err.kind === ApiErrorKind.PAYMENT_REQUIRED &&
          !err.isRetryable,
      );
    },
  );
});

test("media catalog, image/video generation, credits, resolveMediaUrl, and LRO followRunChain", async () => {
  await withTestServer(
    (req, res, url) => {
      if (url.pathname === "/v1/media/models") {
        sendJson(res, 200, [
          {
            model_key: "img-pro",
            modality: "image",
            display_name: "Img Pro",
            capabilities: {},
            is_active: true,
            pricing_rules: [
              { id: "p1", billing_mode: "per_image", resolution: "1024x1024", quality: "high", credits_per_unit: 5 },
            ],
            gateway_bindings: [],
          },
        ]);
        return;
      }
      if (url.pathname === "/v1/media/images/generate") {
        sendJson(res, 200, {
          status: "completed",
          task_id: "img-t1",
          model_key: "img-pro",
          gateway_provider: "hubway",
          credits_charged: 5,
          filename: "img.png",
          version: 1,
          media_url: "/v1/media/artifacts/tok123",
          artifacts: [],
          a2ui_operations: [],
        });
        return;
      }
      if (url.pathname === "/v1/media/videos/generate") {
        sendJson(res, 202, {
          status: "queued",
          task_id: "vid-t1",
          model_key: "vid-lite",
          resolution: "768P",
          duration: 5,
          reserved_credits: 20,
          a2ui_operations: [],
        });
        return;
      }
      if (url.pathname === "/v1/users/me/credits") {
        sendJson(res, 200, {
          wallet_id: "w-1",
          app_id: "a-1",
          user_id: "u-1",
          balance_credits: 100,
          enforce_balance: true,
          updated_at: "2026-12-01T00:00:00Z",
        });
        return;
      }
      if (url.pathname === "/v1/users/me/credits/ledger") {
        sendJson(res, 200, [
          {
            id: "l-1",
            entry_type: "deduct",
            amount_credits: -5,
            balance_after_credits: 95,
            specs_json: {},
            created_at: "2026-12-01T00:00:00Z",
          },
        ]);
        return;
      }
      if (url.pathname === "/v1/runs/run-lro-parent/events") {
        res.writeHead(200, { "Content-Type": "text/event-stream" });
        res.write('id: 1\ndata: {"type":"RUN_STARTED","threadId":"c1","runId":"run-lro-parent"}\n\n');
        res.write('id: 2\ndata: {"type":"RUN_FINISHED","threadId":"c1","runId":"run-lro-parent","outcome":{"type":"interrupt","interrupts":[{"id":"int-lro","reason":"long_running_tool"}]}}\n\n');
        res.end();
        return;
      }
      if (url.pathname === "/v1/runs/run-lro-parent") {
        sendJson(res, 200, {
          id: "run-lro-parent",
          resumed_by_run_id: "run-lro-child",
          app_id: "a-1",
          user_id: "u-1",
          conversation_id: "c1",
          agent_id: "ag-1",
          adk_session_id: "s1",
          status: "paused",
          checkpoint_seq: 2,
          last_event_seq: 2,
          auto_resume_on_crash: true,
          created_at: "2026-12-01T00:00:00Z",
        });
        return;
      }
      if (url.pathname === "/v1/runs/run-lro-child/events") {
        res.writeHead(200, { "Content-Type": "text/event-stream" });
        res.write('id: 1\ndata: {"type":"RUN_STARTED","threadId":"c1","runId":"run-lro-child"}\n\n');
        res.write('id: 2\ndata: {"type":"TEXT_MESSAGE_CONTENT","messageId":"m2","delta":"Video ready"}\n\n');
        res.write('id: 3\ndata: {"type":"RUN_FINISHED","threadId":"c1","runId":"run-lro-child"}\n\n');
        res.end();
        return;
      }
      if (url.pathname === "/v1/runs/run-lro-child") {
        sendJson(res, 200, {
          id: "run-lro-child",
          parent_run_id: "run-lro-parent",
          app_id: "a-1",
          user_id: "u-1",
          conversation_id: "c1",
          agent_id: "ag-1",
          adk_session_id: "s1",
          status: "completed",
          checkpoint_seq: 3,
          last_event_seq: 3,
          auto_resume_on_crash: true,
          created_at: "2026-12-01T00:00:00Z",
        });
        return;
      }
      sendJson(res, 404, { error: { code: "NOT_FOUND", message: "Unknown" } });
    },
    async (baseUrl) => {
      const checkpointStore = new InMemoryRunCheckpointStore();
      checkpointStore.upsert({
        localTurnId: "t-lro",
        conversationId: "c1",
        idempotencyKey: "k-lro",
        runId: "run-lro-parent",
        lastSeq: 1,
        status: "paused",
        updatedAtEpochMs: Date.now(),
      });

      const client = new SaasAgentClient({ baseUrl, token: "jwt-ok", checkpointStore });

      const models = await client.media.listModels("image");
      assert.equal(models[0]?.model_key, "img-pro");

      const img = await client.media.generateImages({ prompt: "sky" });
      assert.equal(client.resolveMediaUrl(img.media_url), `${baseUrl}/v1/media/artifacts/tok123`);
      assert.equal(client.resolveMediaUrl("https://cdn.example.com/a.png"), "https://cdn.example.com/a.png");

      const vid = await client.media.generateVideo({ prompt: "pan" });
      assert.equal(vid.reserved_credits, 20);

      const wallet = await client.users.getMyCredits();
      assert.equal(wallet.balance_credits, 100);
      const ledger = await client.users.getMyCreditLedger(10);
      assert.equal(ledger[0]?.amount_credits, -5);

      const reconciled = await client.runs.reconcilePending("c1");
      assert.equal(reconciled.length, 1);
      assert.equal(reconciled[0]?.id, "run-lro-child");

      const events = [];
      for await (const frame of client.runs.followRunChain("run-lro-parent", 0)) {
        events.push(frame.event.type);
      }
      assert.deepEqual(events, [
        "RUN_STARTED",
        "RUN_FINISHED",
        "RUN_STARTED",
        "TEXT_MESSAGE_CONTENT",
        "RUN_FINISHED",
      ]);
    },
  );
});

test("memories CRUD, routines CRUD + trigger, user credentials, and knowledge APIs", async () => {
  const seenMethods: string[] = [];

  await withTestServer(
    (req, res, url) => {
      seenMethods.push(`${req.method} ${url.pathname}`);
      if (url.pathname === "/v1/memories/mem-1" && req.method === "PUT") {
        sendJson(res, 200, {
          id: "mem-1",
          app_id: "a-1",
          user_id: "u-1",
          content: "Updated fact",
          content_hash: "h2",
          category: "preference",
          importance: 0.9,
          metadata: {},
          created_at: "2026-12-01T00:00:00Z",
          updated_at: "2026-12-01T00:00:01Z",
        });
        return;
      }
      if (url.pathname === "/v1/routines" && req.method === "POST") {
        sendJson(res, 201, {
          id: "rt-1",
          app_id: "a-1",
          user_id: "u-1",
          agent_id: "ag-1",
          name: "Daily",
          prompt: "Digest",
          cron_expression: "0 9 * * *",
          timezone: "UTC",
          status: "active",
          allowed_secret_keys: [],
          config: {},
          run_count: 0,
          created_at: "2026-12-01T00:00:00Z",
          updated_at: "2026-12-01T00:00:00Z",
        });
        return;
      }
      if (url.pathname === "/v1/routines/rt-1/trigger" && req.method === "POST") {
        sendJson(res, 202, {
          routine_id: "rt-1",
          run_id: "run-rt-1",
          conversation_id: "conv-rt-1",
          status: "queued",
          created_at: "2026-12-01T00:00:00Z",
        });
        return;
      }
      if (url.pathname === "/v1/agents/ag-1/trigger" && req.method === "POST") {
        assert.equal(req.headers["idempotency-key"], "evt-1");
        sendJson(res, 202, {
          run_id: "run-evt-1",
          conversation_id: "conv-evt-1",
          agent_id: "ag-1",
          status: "queued",
          event_type: "invoice.created",
          event_id: "evt-1",
          deduplicated: false,
          created_at: "2026-12-01T00:00:00Z",
        });
        return;
      }
      if (url.pathname === "/v1/user-credentials/gdrive%2Fauth" && req.method === "PUT") {
        sendJson(res, 200, {
          credential_key: "gdrive/auth",
          auth_type: "oauth2",
          has_refresh_token: true,
          expires_at: 1900000000,
          created_at: "2026-12-01T00:00:00Z",
          updated_at: "2026-12-01T00:00:00Z",
        });
        return;
      }
      if (url.pathname === "/v1/user-credentials" && req.method === "GET") {
        sendJson(res, 200, []);
        return;
      }
      if (url.pathname === "/v1/user-credentials/gdrive%2Fauth" && req.method === "DELETE") {
        res.writeHead(204);
        res.end();
        return;
      }
      if (url.pathname === "/v1/knowledge-bases/kb-1/search" && req.method === "POST") {
        sendJson(res, 200, [{ chunk_id: "c1", content: "Refund policy", score: 0.92, metadata: {} }]);
        return;
      }
      if (url.pathname === "/v1/knowledge-bases/search" && req.method === "POST") {
        sendJson(res, 200, {
          results: [{ chunk_id: "c1", content: "SLA", score: 0.88, metadata: {} }],
          count: 1,
          answer: "SLA is 99.9% [1]",
          citations: [{ index: 1, chunk_id: "c1" }],
          synthesized: true,
        });
        return;
      }
      if (url.pathname === "/v1/knowledge-bases/kb-1/documents/doc-1/chunks" && req.method === "GET") {
        sendJson(res, 200, [
          {
            id: "c1",
            app_id: "a-1",
            knowledge_base_id: "kb-1",
            document_id: "doc-1",
            chunk_index: 0,
            content: "Chunk 0",
            token_estimate: 10,
            metadata: {},
          },
        ]);
        return;
      }
      sendJson(res, 404, { error: { code: "NOT_FOUND", message: "Unknown" } });
    },
    async (baseUrl) => {
      const client = new SaasAgentClient({ baseUrl, token: "jwt-ok" });

      const updated = await client.memories.update("mem-1", {
        content: "Updated fact",
        category: "preference",
      });
      assert.equal(updated.content, "Updated fact");

      const rt = await client.routines.create({
        agent_id: "ag-1",
        name: "Daily",
        prompt: "Digest",
        cron_expression: "0 9 * * *",
      });
      assert.equal(rt.id, "rt-1");
      const trigRt = await client.routines.triggerNow("rt-1");
      assert.equal(trigRt.run_id, "run-rt-1");

      const trigAg = await client.apps.triggerAgent(
        "ag-1",
        { event_type: "invoice.created", event_id: "evt-1" },
        "evt-1",
      );
      assert.equal(trigAg.deduplicated, false);

      const cred = await client.userCredentials.upsert("gdrive/auth", {
        auth_type: "oauth2",
        access_token: "at",
        refresh_token: "rt",
      });
      assert.equal(cred.has_refresh_token, true);
      assert.deepEqual(await client.userCredentials.list(), []);
      await client.userCredentials.delete("gdrive/auth");

      const hits = await client.knowledge.search("kb-1", "refund", {
        topK: 3,
        fusionMode: "rrf",
        scoreThreshold: 0.01,
      });
      assert.equal(hits[0]?.content, "Refund policy");

      const multi = await client.knowledge.searchMulti({
        kb_ids: ["*"],
        query: "SLA",
        synthesize_answer: true,
      });
      assert.equal(multi.synthesized, true);
      assert.equal(multi.citations.length, 1);

      const chunks = await client.knowledge.listDocumentChunks("kb-1", "doc-1", {
        limit: 10,
        offset: 0,
      });
      assert.equal(chunks[0]?.chunk_index, 0);
      assert.ok(seenMethods.includes("PUT /v1/memories/mem-1"));
    },
  );
});

test("browser adapters and verifyWebhookSignature work cleanly in Node", async () => {
  const tokenStore = new BrowserStorageTokenStore({ storage: createMemoryStorage() });
  tokenStore.saveSession({ access_token: "tok-1", refresh_token: "rt-1" });
  assert.equal(tokenStore.getSession()?.access_token, "tok-1");
  tokenStore.clear();
  assert.equal(tokenStore.getSession(), null);

  const cpStore = new BrowserStorageRunCheckpointStore({ storage: createMemoryStorage() });
  cpStore.upsert({
    localTurnId: "t1",
    conversationId: "c1",
    idempotencyKey: "k1",
    runId: "r1",
    lastSeq: 2,
    status: "running",
    updatedAtEpochMs: 1,
  });
  cpStore.updateProgress("r1", 5, "running");
  assert.equal(cpStore.getByRunId("r1")?.lastSeq, 5);
  assert.equal(cpStore.listPending("c1").length, 1);

  const target = new EventTarget();
  const monitor = new BrowserNetworkMonitor({ target, initialOnline: true });
  target.dispatchEvent(new Event("offline"));
  assert.equal(monitor.isOnline.value, false);
  target.dispatchEvent(new Event("online"));
  assert.equal(monitor.isOnline.value, true);
  monitor.close();

  const client = new SaasAgentClient({ baseUrl: "https://example.com" });
  const processor = new BrowserAttachmentProcessor(client);
  await assert.rejects(
    () => processor.preparePayload(new Blob([], { type: "text/plain" }), { filename: "empty.txt" }),
    (err: unknown) => err instanceof SaasAgentError,
  );
  await assert.rejects(
    () =>
      processor.preparePayload(new Blob([new Uint8Array(32)], { type: "text/plain" }), {
        filename: "big.txt",
        maxUploadBytes: 10,
      }),
    (err: unknown) => err instanceof SaasAgentError,
  );

  const secret = "whsec_test_123";
  const ts = 1700000000;
  const rawBody = '{"event":"run.completed"}';
  const expectedMac = createHmac("sha256", secret).update(`${ts}.${rawBody}`).digest("hex");
  const sigHeader = `t=${ts},v1=${expectedMac}`;

  assert.equal(
    await verifyWebhookSignature({ secret, signatureHeader: sigHeader, timestampHeader: ts, rawBody }),
    true,
  );
  assert.equal(
    await verifyWebhookSignature({
      secret: "wrong",
      signatureHeader: sigHeader,
      timestampHeader: ts,
      rawBody,
    }),
    false,
  );
  assert.equal(
    await verifyWebhookSignature({
      secret,
      signatureHeader: sigHeader,
      timestampHeader: ts,
      rawBody,
      toleranceSeconds: 60,
      nowEpochSeconds: ts + 120,
    }),
    false,
  );
});

test("synced end-user endpoints: tokens, usage records, models, artifacts, adk-sessions, knowledge reads, sandboxes, and resume status", async () => {
  const seen: string[] = [];

  await withTestServer(
    (req, res, url, body) => {
      seen.push(`${req.method} ${url.pathname}`);
      if (url.pathname === "/v1/users/me/token" && req.method === "POST") {
        sendJson(res, 200, {
          access_token: "jwt-fresh",
          refresh_token: "rt-fresh",
          token_type: "bearer",
          expires_in: 1800,
          user_id: "u-1",
          app_id: "a-1",
          scopes: ["runs:write"],
        });
        return;
      }
      if (url.pathname === "/v1/users/me/usage/records" && req.method === "GET") {
        assert.equal(url.searchParams.get("limit"), "15");
        sendJson(res, 200, [
          {
            id: "ur-1",
            run_id: "r-1",
            conversation_id: "c-1",
            agent_id: "ag-1",
            model_provider: "openai",
            model_name: "gpt-4o",
            prompt_tokens: 10,
            completion_tokens: 20,
            total_tokens: 30,
            cost_usd_micros: 123,
            created_at: "2026-12-26T00:00:00Z",
          },
        ]);
        return;
      }
      if (url.pathname === "/v1/models" && req.method === "GET") {
        sendJson(res, 200, {
          default_provider: "gemini",
          default_model: "gemini-2.5-flash",
          providers: [
            {
              provider: "gemini",
              display_name: "Google Gemini",
              models: ["gemini-2.5-flash"],
              platform_configured: true,
              byok_configured: false,
              byok_allowed_models: [],
              supports_byok: true,
              supports_live_bidi: true,
            },
          ],
        });
        return;
      }
      if (url.pathname === "/v1/conversations/c-1/rotate-session" && req.method === "POST") {
        sendJson(res, 200, {
          id: "c-1",
          app_id: "a-1",
          user_id: "u-1",
          agent_id: "ag-1",
          title: "Rotated",
          status: "active",
          active_adk_session_id: "sess-2",
          session_generation: 2,
          metadata: {},
          created_at: "2026-12-26T00:00:00Z",
          updated_at: "2026-12-26T00:00:01Z",
        });
        return;
      }
      if (url.pathname === "/v1/conversations/c-1/adk-sessions" && req.method === "GET") {
        sendJson(res, 200, [
          {
            id: "b-1",
            app_id: "a-1",
            user_id: "u-1",
            conversation_id: "c-1",
            agent_id: "ag-1",
            adk_app_name: "app_a",
            adk_user_id: "app_u",
            adk_session_id: "sess-2",
            generation: 2,
            status: "active",
            created_at: "2026-12-26T00:00:01Z",
          },
        ]);
        return;
      }
      if (url.pathname === "/v1/conversations/c-1/artifacts" && req.method === "POST") {
        sendJson(res, 201, {
          filename: "user:report.png",
          version: 1,
          mime_type: "image/png",
          canonical_uri: "artifact://user:report.png#1",
          custom_metadata: {},
        });
        return;
      }
      if (url.pathname === "/v1/conversations/c-1/artifacts" && req.method === "GET") {
        sendJson(res, 200, ["user:report.png"]);
        return;
      }
      if (req.url?.startsWith("/v1/conversations/c-1/artifacts/user%3Areport.png/versions") && req.method === "GET") {
        sendJson(res, 200, [
          {
            filename: "user:report.png",
            version: 1,
            mime_type: "image/png",
            canonical_uri: "artifact://user:report.png#1",
            custom_metadata: {},
          },
        ]);
        return;
      }
      if (req.url?.startsWith("/v1/conversations/c-1/artifacts/charts/q1%202026.png") && req.method === "GET") {
        assert.equal(url.searchParams.get("version"), "1");
        sendJson(res, 200, {
          filename: "charts/q1 2026.png",
          version: 1,
          mime_type: "image/png",
          content_text: null,
          content_base64: "AAEC",
          canonical_uri: "artifact://charts/q1 2026.png#1",
          custom_metadata: {},
        });
        return;
      }
      if (req.url === "/v1/conversations/c-1/artifacts/user%3Areport.png" && req.method === "DELETE") {
        res.writeHead(204);
        res.end();
        return;
      }
      if (url.pathname === "/v1/knowledge-bases" && req.method === "GET") {
        assert.equal(url.searchParams.get("limit"), "10");
        assert.equal(url.searchParams.get("offset"), "5");
        sendJson(res, 200, [
          {
            id: "kb-1",
            app_id: "a-1",
            name: "Docs",
            chunk_size: 800,
            chunk_overlap: 120,
            embedding_dim: 64,
            is_active: true,
            created_at: "2026-12-26T00:00:00Z",
            updated_at: "2026-12-26T00:00:00Z",
          },
        ]);
        return;
      }
      if (url.pathname === "/v1/knowledge-bases/kb-1" && req.method === "GET") {
        sendJson(res, 200, {
          id: "kb-1",
          app_id: "a-1",
          name: "Docs",
          chunk_size: 800,
          chunk_overlap: 120,
          embedding_dim: 64,
          is_active: true,
          created_at: "2026-12-26T00:00:00Z",
          updated_at: "2026-12-26T00:00:00Z",
        });
        return;
      }
      if (url.pathname === "/v1/knowledge-bases/kb-1/documents" && req.method === "GET") {
        sendJson(res, 200, [
          {
            id: "doc-1",
            app_id: "a-1",
            knowledge_base_id: "kb-1",
            title: "Guide",
            source_type: "text",
            visibility: "app",
            content_hash: "h1",
            status: "indexed",
            chunk_count: 3,
            metadata: {},
            created_at: "2026-12-26T00:00:00Z",
            updated_at: "2026-12-26T00:00:00Z",
          },
        ]);
        return;
      }
      if (url.pathname === "/v1/knowledge-bases/kb-1/documents/doc-1" && req.method === "GET") {
        sendJson(res, 200, {
          id: "doc-1",
          app_id: "a-1",
          knowledge_base_id: "kb-1",
          title: "Guide",
          source_type: "text",
          visibility: "app",
          content_hash: "h1",
          status: "indexed",
          chunk_count: 3,
          metadata: {},
          created_at: "2026-12-26T00:00:00Z",
          updated_at: "2026-12-26T00:00:00Z",
        });
        return;
      }
      if (url.pathname === "/v1/sandboxes" && req.method === "GET") {
        sendJson(res, 200, [
          {
            id: "sbx-1",
            app_id: "a-1",
            user_id: "u-1",
            adk_session_id: "s-1",
            scope: "session",
            env_key: "default",
            backend_type: "e2b",
            working_dir: "/workspace",
            status: "active",
            ttl_seconds: 600,
            expires_at: "2026-12-26T01:00:00Z",
            last_active_at: "2026-12-26T00:00:00Z",
            resource_limits: {},
            policy_snapshot: {},
            recovery_count: 0,
            created_at: "2026-12-26T00:00:00Z",
            updated_at: "2026-12-26T00:00:00Z",
          },
        ]);
        return;
      }
      if (url.pathname === "/v1/sandboxes/sbx-1" && req.method === "GET") {
        sendJson(res, 200, {
          id: "sbx-1",
          app_id: "a-1",
          user_id: "u-1",
          adk_session_id: "s-1",
          scope: "session",
          env_key: "default",
          backend_type: "e2b",
          working_dir: "/workspace",
          status: "active",
          ttl_seconds: 600,
          expires_at: "2026-12-26T01:00:00Z",
          last_active_at: "2026-12-26T00:00:00Z",
          resource_limits: {},
          policy_snapshot: {},
          recovery_count: 0,
          created_at: "2026-12-26T00:00:00Z",
          updated_at: "2026-12-26T00:00:00Z",
        });
        return;
      }
      if (url.pathname === "/v1/sandboxes/sbx-1/renew" && req.method === "POST") {
        const parsed = JSON.parse(body) as { ttl_seconds?: number };
        assert.equal(parsed.ttl_seconds, 900);
        sendJson(res, 200, {
          id: "sbx-1",
          app_id: "a-1",
          user_id: "u-1",
          adk_session_id: "s-1",
          scope: "session",
          env_key: "default",
          backend_type: "e2b",
          working_dir: "/workspace",
          status: "active",
          ttl_seconds: 900,
          expires_at: "2026-12-26T01:15:00Z",
          last_active_at: "2026-12-26T00:00:00Z",
          resource_limits: {},
          policy_snapshot: {},
          recovery_count: 0,
          created_at: "2026-12-26T00:00:00Z",
          updated_at: "2026-12-26T00:00:00Z",
        });
        return;
      }
      if (url.pathname === "/v1/sandboxes/sbx-1" && req.method === "DELETE") {
        res.writeHead(204);
        res.end();
        return;
      }
      if (url.pathname === "/v1/sandboxes/sbx-1/audit-logs" && req.method === "GET") {
        sendJson(res, 200, [
          {
            id: "al-1",
            app_id: "a-1",
            action: "sandbox.exec",
            resource_type: "sandbox",
            resource_id: "sbx-1",
            details: {},
            created_at: "2026-12-26T00:00:00Z",
          },
        ]);
        return;
      }
      if (url.pathname === "/v1/runs/run-p/resume" && req.method === "POST") {
        const parsed = JSON.parse(body) as { status?: string };
        assert.equal(parsed.status, "completed");
        sendJson(res, 200, {
          id: "run-c",
          app_id: "a-1",
          user_id: "u-1",
          conversation_id: "c-1",
          agent_id: "ag-1",
          adk_session_id: "s-1",
          status: "queued",
          checkpoint_seq: 0,
          last_event_seq: 0,
          auto_resume_on_crash: false,
          created_at: "2026-12-26T00:00:00Z",
        });
        return;
      }
      if (url.pathname === "/v1/runs/run-c/events") {
        res.writeHead(200, { "Content-Type": "text/event-stream" });
        res.write('id: 1\ndata: {"type":"RUN_FINISHED","threadId":"c-1","runId":"run-c"}\n\n');
        res.end();
        return;
      }
      sendJson(res, 404, { error: { code: "NOT_FOUND", message: `${req.method} ${req.url}` } });
    },
    async (baseUrl) => {
      const client = new SaasAgentClient({ baseUrl, token: "jwt-ok" });

      const tok = await client.users.issueMyToken(30);
      assert.equal(tok.access_token, "jwt-fresh");
      const records = await client.users.listMyUsageRecords(15);
      assert.equal(records[0]?.total_tokens, 30);
      const models = await client.apps.listModels();
      assert.equal(models.default_provider, "gemini");

      const rotated = await client.conversations.rotateSession("c-1");
      assert.equal(rotated.session_generation, 2);
      const sessions = await client.conversations.listAdkSessions("c-1");
      assert.equal(sessions[0]?.adk_session_id, "sess-2");

      const saved = await client.conversations.saveArtifact("c-1", {
        filename: "user:report.png",
        mime_type: "image/png",
        content_base64: "AAEC",
        scope: "user",
      });
      assert.equal(saved.version, 1);
      assert.deepEqual(await client.conversations.listArtifacts("c-1"), ["user:report.png"]);
      const versions = await client.conversations.listArtifactVersions("c-1", "user:report.png");
      assert.equal(versions.length, 1);
      const detail = await client.conversations.getArtifact("c-1", "charts/q1 2026.png", 1);
      assert.equal(detail.content_base64, "AAEC");
      await client.conversations.deleteArtifact("c-1", "user:report.png");

      const kbs = await client.knowledge.list({ limit: 10, offset: 5 });
      assert.equal(kbs[0]?.name, "Docs");
      const kb = await client.knowledge.get("kb-1");
      assert.equal(kb.id, "kb-1");
      const docs = await client.knowledge.listDocuments("kb-1", { limit: 10, offset: 0 });
      assert.equal(docs[0]?.title, "Guide");
      const doc = await client.knowledge.getDocument("kb-1", "doc-1");
      assert.equal(doc.id, "doc-1");

      const sbxList = await client.sandboxes.list({ limit: 10, offset: 0 });
      assert.equal(sbxList[0]?.id, "sbx-1");
      const sbx = await client.sandboxes.get("sbx-1");
      assert.equal(sbx.backend_type, "e2b");
      const renewed = await client.sandboxes.renew("sbx-1", 900);
      assert.equal(renewed.ttl_seconds, 900);
      const logs = await client.sandboxes.listAuditLogs("sbx-1", { limit: 20, offset: 0 });
      assert.equal(logs[0]?.action, "sandbox.exec");
      await client.sandboxes.delete("sbx-1");

      const frames = [];
      for await (const frame of client.runs.resumeAndStream("run-p", {
        confirmed: true,
        status: "completed",
      })) {
        frames.push(frame);
      }
      assert.equal(frames.length, 1);
      assert.ok(seen.includes("POST /v1/models") === false);
    },
  );
});
