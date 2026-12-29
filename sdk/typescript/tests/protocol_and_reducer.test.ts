import assert from "node:assert/strict";
import test from "node:test";
import {
  A2uiProtocolConstants,
  A2uiSurfaceEngine,
  AguiEventParser,
  AguiEventReducer,
  ConversationWebSocketClient,
  InMemoryTokenStore,
  RunPhase,
  SaasAgentClient,
  type JsonObject,
} from "../src/index.ts";

test("reduces full AG-UI 1.0 lifecycle, reasoning, subagents, a2ui-surface, state patch, and HITL interrupt", () => {
  const reducer = new AguiEventReducer();
  const events: Array<[number, string]> = [
    [1, '{"type":"RUN_STARTED","threadId":"conv-1","runId":"run-1"}'],
    [2, '{"type":"REASONING_START","messageId":"r-1"}'],
    [3, '{"type":"REASONING_MESSAGE_CONTENT","messageId":"r-1","delta":"Checking tools..."}'],
    [4, '{"type":"REASONING_END","messageId":"r-1"}'],
    [5, '{"type":"SUBAGENT_STARTED","subagentRunId":"sub-1","name":"researcher"}'],
    [6, '{"type":"ACTIVITY_SNAPSHOT","messageId":"act-1","activityType":"a2ui-surface","content":{"surfaceId":"s1","components":[]},"replace":true}'],
    [7, '{"type":"TOOL_CALL_START","toolCallId":"tc-1","toolCallName":"approve_transfer","parentMessageId":"m-1"}'],
    [8, '{"type":"TOOL_CALL_ARGS","toolCallId":"tc-1","delta":"{\\"amount\\":100}"}'],
    [9, '{"type":"TOOL_CALL_END","toolCallId":"tc-1"}'],
    [10, '{"type":"STATE_SNAPSHOT","snapshot":{"user:step":1,"user:tags":["a"]}}'],
    [11, '{"type":"STATE_DELTA","delta":[{"op":"replace","path":"/user:step","value":2},{"op":"add","path":"/user:tags/-","value":"b"}]}'],
    [12, '{"type":"TEXT_MESSAGE_START","messageId":"m-1","role":"assistant"}'],
    [13, '{"type":"TEXT_MESSAGE_CONTENT","messageId":"m-1","delta":"Please confirm."}'],
    [14, '{"type":"TEXT_MESSAGE_END","messageId":"m-1"}'],
    [15, '{"type":"SUBAGENT_FINISHED","subagentRunId":"sub-1"}'],
    [16, '{"type":"RUN_FINISHED","threadId":"conv-1","runId":"run-1","outcome":{"type":"interrupt","interrupts":[{"id":"int-1","reason":"human_approval","toolCallId":"tc-1"}]}}'],
  ];

  for (const [seq, raw] of events) {
    reducer.apply(seq, AguiEventParser.parse(raw));
  }

  // Re-applying duplicate seq should be ignored
  reducer.apply(13, AguiEventParser.parse('{"type":"TEXT_MESSAGE_CONTENT","messageId":"m-1","delta":"DUP"}'));

  const state = reducer.snapshot();
  assert.equal(state.phase, RunPhase.INTERRUPTED);
  assert.equal(state.lastSeq, 16);
  assert.equal(state.reasoningMessages[0]?.text, "Checking tools...");
  assert.equal(state.reasoningMessages[0]?.isComplete, true);
  assert.equal(state.messages[0]?.text, "Please confirm.");
  assert.equal(state.subagents["sub-1"]?.status, "finished");
  assert.equal(state.a2uiSurfaces.length, 1);
  assert.equal((state.sharedState as JsonObject)["user:step"], 2);
  assert.deepEqual((state.sharedState as JsonObject)["user:tags"], ["a", "b"]);
  assert.equal(state.interrupts[0]?.id, "int-1");
  assert.equal(state.interrupts[0]?.toolCallId, "tc-1");
  assert.equal(state.isAwaitingHumanApproval, true);
  assert.equal(state.isAwaitingBackgroundTool, false);
});

test("distinguishes background LRO tool interrupt from human approval", () => {
  const reducer = new AguiEventReducer();
  reducer.apply(1, AguiEventParser.parse('{"type":"RUN_STARTED","threadId":"c1","runId":"r1"}'));
  reducer.apply(
    2,
    AguiEventParser.parse(
      '{"type":"RUN_FINISHED","threadId":"c1","runId":"r1","outcome":{"type":"interrupt","interrupts":[{"id":"lro-1","reason":"long_running_tool","toolCallId":"tc-vid"}]}}',
    ),
  );
  const state = reducer.snapshot();
  assert.equal(state.phase, RunPhase.INTERRUPTED);
  assert.equal(state.isAwaitingBackgroundTool, true);
  assert.equal(state.isAwaitingHumanApproval, false);
});

test("parses unknown AG-UI event and WebSocket server messages safely", () => {
  const unknown = AguiEventParser.parse('{"type":"FUTURE_AGUI_EVENT","foo":"bar"}');
  assert.equal(unknown.type, "UNKNOWN");
  if (unknown.type === "UNKNOWN") {
    assert.equal(unknown.originalType, "FUTURE_AGUI_EVENT");
    assert.equal(unknown.subagentRunId, null);
  }

  const client = new SaasAgentClient({
    baseUrl: "https://agent.example.com",
    tokenStore: new InMemoryTokenStore({ access_token: "tok" }),
  });
  const ws = new ConversationWebSocketClient(client.httpClient, "conv-1");

  const liveEvt = ws.parseServerMessage(
    '{"type":"live_agui_event","live_id":"live_1","run_id":"run-9","seq":7,"event":{"type":"TEXT_MESSAGE_CHUNK","messageId":"m9","delta":"Hi"}}',
  );
  assert.equal(liveEvt.type, "live_agui_event");
  if (liveEvt.type === "live_agui_event") {
    assert.equal(liveEvt.liveId, "live_1");
    assert.equal(liveEvt.seq, 7);
    assert.equal(liveEvt.event.type, "TEXT_MESSAGE_CHUNK");
    assert.equal(liveEvt.ephemeral, false);
  }

  const liveStarted = ws.parseServerMessage(
    '{"type":"live_started","live_id":"live_1","run_id":"run-9","conversation_id":"conv-1","live_architecture":"cascade"}',
  );
  assert.equal(liveStarted.type, "live_started");
  if (liveStarted.type === "live_started") {
    assert.equal(liveStarted.liveArchitecture, "cascade");
  }

  const ephemeralAudio = ws.parseServerMessage(
    '{"type":"live_agui_event","live_id":"live_1","run_id":"run-9","seq":0,"ephemeral":true,"event":{"type":"CUSTOM","name":"adk_live_audio","value":{"mime_type":"audio/pcm;rate=24000","data_base64":"AAE="}}}',
  );
  assert.equal(ephemeralAudio.type, "live_agui_event");
  if (ephemeralAudio.type === "live_agui_event") {
    assert.equal(ephemeralAudio.seq, 0);
    assert.equal(ephemeralAudio.ephemeral, true);
  }

  const liveStopped = ws.parseServerMessage(
    '{"type":"live_stopped","live_id":"live_1","metrics":{"live_architecture":"cascade","duration_seconds":1.5}}',
  );
  assert.equal(liveStopped.type, "live_stopped");
  if (liveStopped.type === "live_stopped") {
    assert.equal(liveStopped.metrics?.live_architecture, "cascade");
  }

  const liveError = ws.parseServerMessage(
    '{"type":"live_error","live_id":"live_1","run_id":null,"code":"QUOTA_EXCEEDED","message":"Limit exceeded"}',
  );
  assert.equal(liveError.type, "live_error");
  if (liveError.type === "live_error") {
    assert.equal(liveError.code, "QUOTA_EXCEEDED");
    assert.equal(liveError.runId, null);
  }
});

test("A2uiSurfaceEngine reduces v1.0/v0.9 operations, strips inline tags, and resolves actions", () => {
  const ops: JsonObject[] = [
    {
      version: "1.0",
      createSurface: {
        surfaceId: "week_review_w49",
        catalogId: A2uiProtocolConstants.UNIVERSAL_CATALOG_ID_V10,
        components: [
          { id: "root", component: "Column", children: ["kpi_1", "items_list"] },
          { id: "kpi_1", component: "KpiCard", title: "Entries", value: { "@path": "/stats/count" } },
          { id: "items_list", component: "List", children: { componentId: "row_item", path: "/entries" } },
          { id: "row_item", component: "Text", text: { "@path": "title" } },
        ],
        dataModel: {
          stats: { count: 4 },
          entries: [{ title: "Morning reflection" }, { title: "Evening walk" }],
        },
      },
    },
    {
      version: "1.0",
      updateDataModel: {
        surfaceId: "week_review_w49",
        path: "/stats/count",
        value: 5,
      },
    },
  ];

  const surfaces = A2uiSurfaceEngine.fromActivities([
    {
      messageId: "a2ui-surface-run-1",
      activityType: "a2ui-surface",
      content: { a2ui_operations: ops },
    },
  ]);
  assert.equal(surfaces.length, 1);
  const surface = surfaces[0]!;
  assert.equal(surface.surfaceId, "week_review_w49");
  assert.equal(surface.version, "1.0");
  assert.equal(A2uiSurfaceEngine.evalNumber(surface.components.kpi_1?.value, surface.dataModel), 5);

  const children = A2uiSurfaceEngine.resolveChildren(
    surface.components.items_list?.children,
    surface.dataModel,
  );
  assert.equal(children.length, 2);
  assert.equal(
    A2uiSurfaceEngine.evalString(
      surface.components.row_item?.text,
      surface.dataModel,
      children[0]?.scopeItem,
    ),
    "Morning reflection",
  );

  const updatedModel = A2uiSurfaceEngine.setPointer(surface.dataModel, "/form/note", "Saved");
  assert.equal(A2uiSurfaceEngine.resolvePointer(updatedModel, "/form/note"), "Saved");

  const rawComplete = `我查了这周的记录。\n\n<a2ui-json>\n[{"version":"v0.9","createSurface":{"surfaceId":"s_inline","catalogId":"${A2uiProtocolConstants.UNIVERSAL_CATALOG_ID_V09}"}},{"version":"v0.9","updateComponents":{"surfaceId":"s_inline","components":[{"id":"title_txt","component":"Text","text":"Week 49"}]}}]\n</a2ui-json>`;
  const parsedComplete = A2uiSurfaceEngine.extractAndStripFromText(rawComplete);
  assert.ok(!parsedComplete.cleanText.includes("<a2ui-json>"));
  assert.equal(parsedComplete.extractedSurfaces[0]?.surfaceId, "s_inline");

  const rawStreaming = '先看事实:\n\n<a2ui-json>\n[{"version":"1.0"';
  const parsedStreaming = A2uiSurfaceEngine.extractAndStripFromText(rawStreaming);
  assert.equal(parsedStreaming.cleanText, "先看事实:");
  assert.equal(parsedStreaming.extractedSurfaces.length, 0);

  const action = A2uiSurfaceEngine.resolveAction(
    "s1",
    { event: { name: "open_entry", context: { entry_id: { "@path": "/selectedId" } } } },
    { selectedId: "ent_123" },
  );
  assert.equal(action?.name, "open_entry");
  assert.equal(action?.context.entry_id, "ent_123");

  const deleted = A2uiSurfaceEngine.reduceOperations([
    ...ops,
    { version: "1.0", deleteSurface: { surfaceId: "week_review_w49" } },
  ]);
  assert.equal(deleted.length, 0);
});
