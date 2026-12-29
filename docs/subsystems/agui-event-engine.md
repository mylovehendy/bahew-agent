# AG-UI 事件转换、序号、持久化与重放

> 源码：`src/saas_agent/event_engine/sanitizer.py`、`src/saas_agent/event_engine/event_store.py`、`src/saas_agent/api_gateway/routers/{agui,runs,ws}.py`

## 职责与边界

- **负责**：
  - 通过 [`AGUIEventSanitizer`](../../src/saas_agent/event_engine/sanitizer.py) 强制校验并清洗 `ag_ui.core.BaseEvent`：确保输出严格符合官方 AG-UI 1.0 事件语义，控制内部推理透传等级，并过滤非公开状态键。
  - 通过 [`EventEngine`](../../src/saas_agent/event_engine/event_store.py) 实现 **PostgreSQL Transactional Outbox + Redis Streams 实时分发**，为每个 Run 分配单调递增序号 `seq`（1..N），支持 `Last-Event-ID` 与 `?after_seq=` 断线重放以及 Redis 故障时的 PostgreSQL 自动回退。
  - 通过 [`project_client_identifiers`](../../src/saas_agent/api_gateway/routers/agui.py) 将服务端内部 UUID 投影回客户端原始 `threadId` / `runId` / `parentRunId`。
- **不负责**：
  - ADK `Runner` 流式执行编排与子代理树构建（见 [agent-runtime.md](agent-runtime.md)）。
  - Live BIDI 高频瞬态音频帧持久化（瞬态音频与未定稿字幕仅直推 WebSocket，见 [live-bidi.md](live-bidi.md)）。

## 数据归属与事实来源

- **PostgreSQL 权威表**：`run_events`（`APP_ID_RLS_TABLES`，受 `FORCE RLS` 保护），唯一约束 `UQ(run_id, seq)`，索引 `idx_run_events_run_seq` 与 `idx_run_events_outbox_pending`。
- **Redis Stream**：`agui:stream:run:{run_id}`（`maxlen=10000`、`EXPIRE = redis_stream_ttl_seconds`），仅作实时分发加速层，PostgreSQL 为唯一持久化事实来源。

## 主要运行路径

1. **入站与出站状态白名单过滤（[`sanitizer.py`](../../src/saas_agent/event_engine/sanitizer.py)）**：
   - [`filter_inbound_client_state`](../../src/saas_agent/event_engine/sanitizer.py) 拒绝客户端覆写 `system:`、`app:`、`_adk_`、`ui:register:`、`ui:emitted:` 等内部前缀键。
   - [`filter_public_state`](../../src/saas_agent/event_engine/sanitizer.py) / [`filter_public_state_delta`](../../src/saas_agent/event_engine/sanitizer.py) 对下发给客户端的 `STATE_SNAPSHOT` / `STATE_DELTA` 仅放行显式白名单内的 `user:*` 键（经 [`validate_user_scoped_state_whitelist`](../../src/saas_agent/event_engine/sanitizer.py) 校验）。
2. **分级推理透传**：未开启 `capabilities.reasoning.supported=True` 时，将 `REASONING_*` / `part.thought` 收敛为 `STEP_STARTED(stepName="thinking")` / `STEP_FINISHED`；显式开启时按 AG-UI 1.0 透传官方 `REASONING_*`（及可选 `encrypted=True`）。
3. **高吞吐批量 Outbox 发布（[`RunEventBatchPublisher`](../../src/saas_agent/event_engine/event_store.py)）**：
   - 流式增量分片实时 `XADD` 到 Redis Streams，并按阶段边界/批量窗口合并写入 PostgreSQL `run_events`。
   - **终态强一致红线**：终态及状态转换事件（`RUN_FINISHED`、`RUN_ERROR` 或携带 `after_append` 回调的事件）必须先提交 PostgreSQL 再推送 Redis Stream，确保客户端见到终态时轮询 `/v1/runs/{id}` 立即可见终态状态。
   - 后台协程 `_relay_loop` 经 Redis 互斥锁 `"outbox_relay"` 补发 `outbox_published=False` 的事件；`rebuild_redis_stream_from_postgres` 支持 Redis 数据丢失后的全量重建。
4. **多协议统一出口**：
   - `POST /v1/agents/{id}/agui`、`POST /v1/conversations/{id}/agui`（[`agui.py`](../../src/saas_agent/api_gateway/routers/agui.py)）与 `POST /v1/conversations/{id}/runs` / `GET /v1/runs/{id}/events`（[`runs.py`](../../src/saas_agent/api_gateway/routers/runs.py)）共用 `EventEngine.subscribe_events` 与零缓冲 `EventSourceResponse`。
   - `GET /v1/ws/conversations/{id}`（[`ws.py`](../../src/saas_agent/api_gateway/routers/ws.py)）对持久化事件同样复用 `EventEngine`。

## 重要约束与失败行为

- Redis `XREAD` 不可用或发生序号断层（gap）时，自动无缝回退至 PostgreSQL `list_events_after_seq` 追平，保证事件不丢不重且严格按 `seq` 递增。
- `GET /v1/runs/{id}/events` 在打开 SSE 响应前预校验 `app_id` 与 `user_id` 归属权，越权请求同步返回 `404`/`403`。

## 验证命令与测试覆盖

```powershell
.venv\Scripts\python.exe -m pytest -o "pythonpath=src" tests/mvp/test_decoupled_run_and_reconnect.py tests/phase3/test_agui_adk_consistency.py -v
```
