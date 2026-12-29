# Run 执行、幂等、取消 / 暂停 / 恢复与 Worker 崩溃恢复

## 职责与边界

- **负责**：
  - 将单次 Agent 执行（`Run`）与 HTTP / SSE / WebSocket 连接生命周期解耦。
  - 写接口幂等性（`Idempotency-Key` 请求头去重与请求载荷指纹冲突校验）。
  - Worker 租约心跳（`lease_expires_at`）、主动取消（`/cancel`）、人机协同暂停与恢复（`/resume`）、进程崩溃后的孤儿任务扫描与 ADK Invocation 恢复。
- **不负责**：
  - AG-UI 事件清洗与 SSE 帧编码（由 `event_engine/` 负责）。

## 数据归属与事实来源

- **PostgreSQL 权威表**：`runs`（定义于 [`RunModel`](../../src/saas_agent/domain/models.py)），包含状态机字段、`worker_id`、`lease_expires_at`、`checkpoint_seq`、`last_event_seq`、`adk_invocation_id`、`idempotency_key`、`idempotency_fingerprint`，以及部分唯一索引 `uq_runs_app_user_idempotency_key (app_id, user_id, idempotency_key) WHERE idempotency_key IS NOT NULL`。
- **Redis 键**：
  - `agui:run:lease:{run_id}`：分布式 Worker 租约锁。
  - `agui:run:cancel:{run_id}` 与 Pub/Sub 控制信道：跨协程/进程取消信号。

## 主要运行路径

1. **幂等创建与启动 Run**：
   - 入口：`POST /v1/conversations/{conversation_id}/runs`（支持 `file_ids` 多模态附件校验）、`POST /v1/agents/{agent_id}/agui`、`POST /v1/conversations/{conversation_id}/agui` 调用 [`RunExecutionCoordinator.start_run`](../../src/saas_agent/worker/executor.py)。后台执行前通过 `_hydrate_multimodal_run_input` 将 `file_ids` 或 `saasfile://<file_id>` 解析为内联 AG-UI 媒体块。
   - 若客户端提供 `Idempotency-Key` 请求头：
     - 校验非空且长度 `<= 255`，对规范化请求载荷计算 SHA-256 指纹 `idempotency_fingerprint`。
     - 在消耗 RPM 配额前查询 [`RunRepository.find_by_idempotency_key`](../../src/saas_agent/domain/repositories.py)（按 `(app_id, user_id, idempotency_key)` 隔离）：
       - 若已存在且指纹一致：直接返回已有 `RunModel`，不重复消耗配额、不重复启动后台任务；若请求为 SSE 流，则从 `seq=0` 重放/订阅该 Run 的事件流。
       - 若已存在但指纹不一致：抛出 `ConflictError`（HTTP `409 Conflict`）。
2. **后台执行、心跳与批量 Outbox 事件发布**：
   - 混合/Worker 节点（`enable_background_workers=true`）通过 `spawn_worker_task` 启动受 `asyncio.Semaphore`（`max_concurrent_runs`，默认 `64`）约束的后台任务；纯 API 节点（`enable_background_workers=false`）仅落库 `queued` Run 并向 Redis FIFO 队列 `agui:run:dispatch_queue` 推入轻量派发描述符（[`enqueue_run_dispatch`](../../src/saas_agent/worker/executor.py)），由 Worker 节点消费协程经 [`RunRepository.claim_queued_run`](../../src/saas_agent/domain/repositories.py)（`FOR UPDATE SKIP LOCKED`）原子抢占执行。
   - 执行期周期刷新 PostgreSQL 与 Redis 租约，并通过 [`EventEngine.create_run_publisher`](../../src/saas_agent/event_engine/event_store.py)（`RunEventBatchPublisher`）实时推送流式事件到 Redis Streams（`XADD`），同时按阶段边界/批量窗口经 [`RunRepository.append_outbox_batch`](../../src/saas_agent/domain/repositories.py) 合并持久化到 PostgreSQL `run_events`；终态及暂停转换事件（`RUN_FINISHED`、`RUN_ERROR`）先提交 PostgreSQL 再推送 Redis Stream，保证客户端见终态即刻可查权威状态。
3. **取消（Cancel）**：`POST /v1/runs/{run_id}/cancel` 调用 `request_cancel`，原子更新状态、触发本地 `_abort_signals`（合作式传播至 ADK `Runner.run_async(..., abort_signal=...)` 主流与恢复流）与 `_cancel_scopes`，并向 Redis 发布取消指令，正在运行的 Runner 发出 `RUN_FINISHED (outcome=cancelled)` 并收敛为 `cancelled`。
4. **暂停与恢复（HITL Pause / Resume）**：
   - 触发 HITL / LRO 工具中断时，Run 进入 `paused` 状态并记录 `interrupt_payload`。
   - `POST /v1/runs/{run_id}/resume`（同样支持 `Idempotency-Key`）调用 [`resume_paused_run`](../../src/saas_agent/worker/executor.py) 创建子 Run（`parent_run_id` 指向原 Run，原 Run 记录 `resumed_by_run_id`）。
5. **Worker 崩溃恢复、优雅排空与多实例互斥**：
   - [`WorkerRecoveryManager.sweep_expired_runs`](../../src/saas_agent/worker/recovery.py) 在 `db_manager.session(system=True)` 下扫描 `lease_expires_at < now` 的 `running` / `cancelling` Run（按 `auto_resume_on_crash` 与 `adk_invocation_id` 自动恢复或安全收敛为 `failed`/`cancelled`），并兜底认领超过 5 秒未消费的滞留 `queued` Run（防止 Redis 队列丢失）。
   - [`WorkerRecoveryManager.sweep_pending_webhooks`](../../src/saas_agent/worker/recovery.py) 通过 Redis 锁 `"webhook_recovery"` 周期补投进程崩溃遗留的 `pending` `webhook_deliveries`。
   - 数据生命周期与备份：[`DataRetentionService`](../../src/saas_agent/infra/retention.py) 由 [`WorkerRecoveryManager.sweep_data_retention`](../../src/saas_agent/worker/recovery.py)（Redis 锁 `"data_retention_sweep"`，默认 6 小时一次）按批次清理超期的 `refresh_tokens`（7 天）、终态 `webhook_deliveries`（30 天）与终态 `run_events`（90 天），绝不删除活跃/暂停 Run 事件及审计/计费流水；[`scripts/backup_postgres.py`](../../scripts/backup_postgres.py) 提供标准库 `pg_dump` / `pg_restore` 备份、SHA-256 校验与旧备份清理（通过 `PGPASSWORD` 传递密码）。
   - 优雅停机（[`main.py`](../../src/saas_agent/main.py) `lifespan`）：按 `recovery_manager` → `platform_gateway_config` → `coordinator.shutdown()`（停止拉新任务并排空在飞 Run，默认窗口 15s）→ `webhook_dispatcher.shutdown()`（排空在飞 Webhook，默认窗口 10s）→ `knowledge`/`memory`/`event_engine`/`sandbox`/`runner`/`session`/`redis`/`db` 顺序关停。
   - 周期扫表（以及 Outbox Relay、Sandbox Reaper、`webhook_recovery` 与 `RoutineScheduler` 的 `routine_tick`）均通过 Redis `try_acquire_task_lock` 互斥锁防止多副本重复执行；可通过 `SAAS_AGENT_ENABLE_BACKGROUND_WORKERS=false` 拆分纯 API 节点，通过 `SAAS_AGENT_SCHEMA_INIT_MODE=alembic_only` 跳过启动期 DDL 并发竞争。
6. **无人值守 Cron 定时任务（`agent_routines`）**：[`worker/routines.py`](../../src/saas_agent/worker/routines.py) 提供纯标准库 5 字段 Cron 解析（`parse_cron_expression` / `next_run_after`）、受 `APP_ID_RLS_TABLES` 与 `0019_agent_routines` RLS 保护的 [`RoutineRepository`](../../src/saas_agent/worker/routines.py)（使用 `FOR UPDATE SKIP LOCKED` 原子认领到期任务并立即推进 `next_run_at` 防多副本重复触发）以及 [`RoutineScheduler`](../../src/saas_agent/worker/routines.py)（含手动即时触发 `trigger_routine_now`，不改变 `next_run_at`），通过 `RunExecutionCoordinator.start_run(..., headless_isolation=...)` 写入仅服务端可信的 `__saas_headless__` 隔离标记（自动剥离客户端伪造键）并传播至 `SandboxRuntimeBinding`。REST 接口通过 [`api_gateway/routers/routines.py`](../../src/saas_agent/api_gateway/routers/routines.py) 暴露 `POST/GET/PATCH/DELETE /v1/routines`、`POST /v1/routines/{routine_id}/trigger`（`202 Accepted`）。
7. **入站 Ambient 事件触发（`POST /v1/agents/{agent_id}/trigger`）**：由 [`api_gateway/routers/routines.py`](../../src/saas_agent/api_gateway/routers/routines.py) 提供，接收通用 `event_type` / `event_id` / `source` / `message` / `payload`，支持 `Idempotency-Key` 或由 `event_id` 派生的幂等键并在**创建会话前**先行去重（避免产生孤儿会话，载荷指纹不一致返回 `409 Conflict`），自动创建或复用会话并以默认 `headless=True` 隔离模式启动解耦后台 Run（`202 Accepted`，返回 `X-Run-Id`、`X-Conversation-Id`、`deduplicated` 及 `X-Idempotent-Replay: true`）。

## 状态迁移

- `queued` -> `running` -> `completed` | `failed` | `paused` | `cancelling` -> `cancelled`
- `queued` | `paused` -> `cancelled`

## 验证命令与测试覆盖

```powershell
python -m pytest tests/mvp/test_decoupled_run_and_reconnect.py tests/mvp/test_lifecycle_and_recovery.py tests/phase3/test_p0_commercial_hardening.py -v
```
