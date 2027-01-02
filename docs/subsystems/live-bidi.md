# Live BIDI 实时语音与多模态流式架构（Speech-to-speech & CascadeLive）

## 职责与边界

- **负责**：
  - 在统一的 WebSocket 入口 [`websocket_conversation_endpoint`](../../src/saas_agent/api_gateway/routers/ws.py) 与 [`ADKRunnerAdapter.run_live_stream`](../../src/saas_agent/agent_runtime/runner_adapter.py) 下同时承载 Google ADK 两种 Live 语音架构：
    - **Speech-to-speech**：原生音频模型直连 Gemini Live API，以及经 [`OpenAIRealtimeLlm`](../../src/saas_agent/agent_runtime/realtime_llm_adapter.py) / [`OpenAIRealtimeConnection`](../../src/saas_agent/agent_runtime/realtime_llm_adapter.py) 接入的 **OpenAI Realtime**（`openai_realtime`）与 **阿里云百炼千问 Omni Realtime**（`qwen_realtime` / DashScope），支持双工音频、图片帧（按 `provider_flavor` 分别编码为 OpenAI `input_image` / DashScope `input_image_buffer.append`）、`LiveClientRealtimeInput(audio/video/text)`、`RunConfig` 会话音色/VAD/转录开关读取、`_send_content(partial)` 语义、`response_active` 与空缓冲保护、`response.done` 的 `cached_tokens`/`reasoning_tokens`/`cancelled`/`incomplete` 映射、非 JSON 原生工具返回值安全序列化、EOF 优雅收尾及 ADK 自动函数工具执行。
    - **Cascade（`CascadeLive`）**：通过 [`LiveConfigSpec`](../../src/saas_agent/agent_runtime/agent_spec.py) 与 [`resolve_adk_model`](../../src/saas_agent/agent_runtime/model_router.py) 将任意文本推理模型（含 `FallbackModel`）封装进 [`_MeteredCascadeReasoningLlm`](../../src/saas_agent/agent_runtime/model_router.py)（透传 `capabilities` 且避免与 `UsageMeteringPlugin.on_event_callback` 重复计费工具/错误轮次）捕获真实推理 Token 用量，并与流式 STT（`LiveIngress`：`gemini` / `elevenlabs` / 带 PCM-16 RMS 能量端点检测与 `max_segment_seconds` 上限保护的 [`OpenAICompatibleSTT`](../../src/saas_agent/agent_runtime/model_router.py) / 自定义注册工厂）和 TTS（`LiveEgress`：`gemini` / `elevenlabs` / `openai_compatible` / 自定义注册工厂）组装为 `google.adk.live.CascadeLive`；同一 Agent 在纯文本 `run_async` 请求下自动跳过语音阶段直连内层文本模型。
  - 支持 WebSocket 二进制裸 PCM 帧传输（`live_start.audio_transport="binary"`，8 字节大端帧头 `[version:1B][kind:1B][sample_rate_hz:4B][live_id_len:2B] + live_id + pcm`，向下兼容默认 `json_base64`），消除移动端 Base64 编解码与约 33% 带宽开销。
  - 提供 TTS 合成前正则脱敏包装器 [`RegexRedactingLiveEgress`](../../src/saas_agent/agent_runtime/model_router.py) 与 Live `after_model_callback` 护栏（`pii_redact` 与 `guardrail_blocklist` 同时校验 `output_transcription`，触发拦截时按 ADK `ReconnectMode.RESTART` 阻断语音播放）。
  - 在实时字幕事件（`adk_live_input_transcription`、`adk_live_output_transcription`）上统一注入 `is_final`、`update_mode`（`append` / `replace`：`is_final=True` 统一为 `replace`，避免全量定稿字幕重复拼接）与 `live_architecture`，屏蔽 Speech-to-speech 增量分片与 Cascade 全量假设字幕的端侧差异。
  - 执行事件冷热分流（[`_is_transient_live_event`](../../src/saas_agent/api_gateway/routers/ws.py)）：高频音频帧（`adk_live_audio`）、Live Avatar 视频帧（`adk_live_video`）与未定稿字幕（`is_final=False`）仅通过 WebSocket 实时下发（`ephemeral=True, seq=0`），不写入 PostgreSQL `run_events` 与 Redis Streams；生命周期、工具调用、定稿字幕、打断、实时用量（`adk_live_usage`）、`save_live_blob=True` 用户侧 `artifact://` 归档引用（`adk_model_artifact`）与错误事件正常落库并分配单调 `seq`（`adk_live_turn_complete` 同步携带 `turn_complete_reason`，`live_stopped.metrics` 按需携带 `video_out_bytes`/`video_out_chunks` 与 `token_usage`）。
  - 支持 Live 非阻塞工具与流式工具（`LiveConfigSpec.tool_options` 配置 `behavior="NON_BLOCKING"` / `response_scheduling`、内置 `stop_streaming`、`register_streaming_tool`，以及 [`wrap_non_blocking_live_tool`](../../src/saas_agent/agent_runtime/builtin_tools.py) / `register_non_blocking_live_tool` / `NonBlockingLiveTool`：Native Live 模式下以 `Behavior.NON_BLOCKING` + 默认 `SILENT` 占位，超阈值发射一次 `WHEN_IDLE` `still_working` 提示并最终以 `WHEN_IDLE` 返回结果；Cascade 模式下切换为同步返回 `pending` 并在后台完成后经 `cascaded_callback` 回传）、`RunConfig` 完整 Live 配置（含显式 `None`/`False` 关闭转录、恢复或滑动窗口压缩、`history_config`、`avatar_config`、`translation_config`，按 `live_default_session_resumption` 自动开启重连恢复，并对 `speech_to_speech` 默认开启 `ContextWindowCompressionConfig(sliding_window=SlidingWindow())` 防止长音视频流撞上下文窗口上限）、Live Workflow 拓扑预校验（拒绝 `parallel_workflow`/`loop_workflow` 与无说话节点的静默图）、以及基于 ADK `EvaluationGenerator._generate_inferences_from_root_agent_live` 的语音评测（`live_model_config` / `user_simulator_config`）。
  - 提供 Live 会话生产护栏：应用/用户级并发 Live 配额（[`verify_live_session_quotas`](../../src/saas_agent/api_gateway/rate_limit.py)）、Redis + PostgreSQL 租约心跳与外部取消联动（[`RunExecutionCoordinator.live_heartbeat_loop`](../../src/saas_agent/worker/executor.py)）、静音帧不续命的空闲超时与绝对会话时长看门狗（`LIVE_IDLE_TIMEOUT` / `LIVE_MAX_DURATION_EXCEEDED`）、上行队列背压丢弃保护（`LIVE_BACKPRESSURE_DROPPED`）、帧大小上限（`LIVE_FRAME_TOO_LARGE`）、会话中 `state_delta` 状态热更新及音频字节/会话 Prometheus 指标（[`usage.py`](../../src/saas_agent/api_gateway/routers/usage.py)）。
- **不负责**：
  - WebRTC / 电话 SIP 网关接入与客户端硬件回声消除（AEC）。
  - Live `BIDI` 模式下的动态子代理委派工具（`spawn_subagent` 在 Live `BIDI` 下不可用，见 [agent-runtime.md](agent-runtime.md)）。
  - 模型对话文本 Token 计价细节与普通 SSE/HTTP Run 崩溃恢复（见 [run-execution-recovery.md](run-execution-recovery.md)）。

## 数据归属与事实来源

- **PostgreSQL 权威表**：
  - `agents.config["live"]`：声明式 [`LiveConfigSpec`](../../src/saas_agent/agent_runtime/agent_spec.py)（`mode`、`stt`、`tts`、`idle_timeout_seconds`）。
  - `app_credentials`：由 [`collect_agent_provider_targets`](../../src/saas_agent/agent_runtime/agent_spec.py) 自动收集 `cascade` 模式下的 `stt.provider` / `tts.provider` 目标并解析独立 BYOK 凭据。
  - `runs`：`input_payload` 记录 `mode="live_bidi"`、`live_id`、`live_architecture` 及结束后的 `live_metrics`（`duration_seconds`、`audio_in_bytes`、`audio_out_bytes`、`audio_out_chunks`）；`status`、`lease_expires_at` 与 `cancel_requested_at` 为并发计数与取消事实来源。
  - `run_events`：仅持久化控制类、文本消息、工具调用、定稿字幕与终态事件；不存储实时 PCM 音频块与未定稿字幕。
- **配置来源（[`Settings`](../../src/saas_agent/config.py) 与 `AppModel.settings`）**：
  - `live_max_concurrent_per_app`（默认 `10`，可用 `AppModel.settings.live_max_concurrent_per_app` 覆盖）、`live_max_concurrent_per_user`（默认 `2`，可用 `AppModel.settings.live_max_concurrent_per_user` 覆盖）。
  - `live_default_idle_timeout_seconds`（默认 `300.0`）、`live_max_idle_timeout_seconds`（默认 `1800.0`），可由 `AppModel.settings.live_idle_timeout_seconds` 或 `Agent.config.live.idle_timeout_seconds` 覆盖并受上限约束。
  - `live_max_session_duration_seconds`（默认 `3600.0`），可由 `AppModel.settings.live_max_session_duration_seconds` 或 `Agent.config.live.max_session_duration_seconds` 覆盖并受全局上限约束。
  - `live_max_input_queue_size`（默认 `256`）、`live_max_binary_frame_bytes`（默认 `524288`）、`live_default_session_resumption`（默认 `True`）。
  - `elevenlabs_api_key`：可选平台默认 ElevenLabs 密钥。
  - `dashscope_api_key` / `dashscope_api_base`：可选平台默认阿里云百炼（千问 Omni Realtime）密钥与网关地址。
- **Prometheus 指标**：
  - `saas_agent_live_sessions_active{app_id, architecture}`
  - `saas_agent_live_sessions_total{app_id, architecture, status}`
  - `saas_agent_live_audio_bytes_total{app_id, direction}`

## 主要运行路径

1. **配置校验与模型装配**：
   - `POST /v1/agents` / `PATCH /v1/agents/{id}` 经 `validate_agent_config_payload` 校验 `LiveConfigSpec`（拦截 `live_config` 拼写错误、禁止在 `mode="speech_to_speech"` 下配置 `stt`/`tts`、预校验 `tts.redact_patterns` 正则表达式）。
   - 执行期 [`resolve_adk_model`](../../src/saas_agent/agent_runtime/model_router.py) 对 `openai_realtime` / `qwen_realtime` 解析 BYOK 或平台密钥构造 [`OpenAIRealtimeLlm`](../../src/saas_agent/agent_runtime/realtime_llm_adapter.py)（对 DashScope 强校验禁止同时开启 `enable_search` 与 function `tools`）；对 `live.mode == "cascade"` 通过 [`_resolve_live_ingress`](../../src/saas_agent/agent_runtime/model_router.py)（支持 `gemini` / `elevenlabs` / [`OpenAICompatibleSTT`](../../src/saas_agent/agent_runtime/model_router.py) / `register_live_stt_provider` / 非生产 `mock`）与 [`_resolve_live_egress`](../../src/saas_agent/agent_runtime/model_router.py)（支持 `gemini` / `elevenlabs` / [`OpenAICompatibleTTS`](../../src/saas_agent/agent_runtime/model_router.py) / `register_live_tts_provider` / 非生产 `mock` + 可选 [`RegexRedactingLiveEgress`](../../src/saas_agent/agent_runtime/model_router.py)）封装为 `CascadeLive`；STT/TTS 严格按各自 Provider 隔离解析 BYOK 凭据，绝不串用主 LLM 的其他 Provider 密钥。
2. **WebSocket 会话建立与运行（`/v1/ws/conversations/{conversation_id}`）**：
   - 客户端发送 `{"action": "live_start", "audio_transport": "binary" | "json_base64", ...}` -> [`RunExecutionCoordinator.open_live_run`](../../src/saas_agent/worker/executor.py) 依次校验常规 Run 配额与 `verify_live_session_quotas`，创建并标记 `running` 态 `RunModel`，获取初始 Redis 租约。
   - 服务端回推 `{"type": "live_started", "live_id": ..., "run_id": ..., "conversation_id": ..., "live_architecture": "speech_to_speech" | "cascade", "audio_transport": "binary" | "json_base64"}`，同时启动 [`ADKRunnerAdapter.run_live_stream`](../../src/saas_agent/agent_runtime/runner_adapter.py)、`live_heartbeat_loop` 与空闲超时看门狗。
   - 客户端通过 Binary WebSocket Frame（`kind=1`）或 `action="live_input"` 推入 `audio/pcm` / `image/jpeg`（`blob_base64`）、文本、`parts` 多模态内容及 `activity_start` / `activity_end` / `audio_stream_end` 信号；每次有效输入与输出均刷新 `last_activity_at`。
   - 下游事件经 `AGUIEventSanitizer` 过滤后，[`_is_transient_live_event`](../../src/saas_agent/api_gateway/routers/ws.py) 判定为瞬态的事件不写入 PostgreSQL 与 Redis Streams：`adk_live_audio` 在 `audio_transport="binary"` 下直接以 Binary WebSocket Frame（`kind=2`）下发，否则与未定稿字幕一起以 `ephemeral=true, seq=0` JSON 帧下发；持久化事件先经 `EventEngine.publish_event` 落库再推送（`ephemeral=false, seq=N`）。
   - Android SDK 提供 [`LiveVoiceSessionController`](../../sdk/android/saas-agent-core/src/main/kotlin/com/saasagent/sdk/runtime/LiveVoiceSessionController.kt)、[`LiveAudioBinaryFrame`](../../sdk/android/saas-agent-core/src/main/kotlin/com/saasagent/sdk/transport/ConversationWebSocketClient.kt) 与 [`AndroidLiveAudioEngine`](../../sdk/android/saas-agent-android/src/main/kotlin/com/saasagent/sdk/android/AndroidLiveAudioEngine.kt) 闭环封装；TypeScript/Web SDK 同等提供 [`LiveVoiceSessionController`](../../sdk/typescript/src/runtime/liveVoiceController.ts)、[`LiveAudioBinaryFrame`](../../sdk/typescript/src/transport/websocket.ts) 与 [`BrowserLiveAudioEngine`](../../sdk/typescript/src/browser/liveAudioEngine.ts) 闭环封装。
3. **关闭、指标结算与记忆摄取**：
   - 客户端发送 `action="live_stop"` 后关闭 `LiveRequestQueue`，等待流式任务收尾并回推附带 `metrics` 的 `live_stopped` 帧；`finalize_live_run` 将 `live_metrics` 写入 `RunModel.input_payload`、释放 Redis 租约，并对 `completed` / `cancelled` 会话触发长期记忆异步摄取。

## 状态迁移与失败行为

- `live_start` 触发应用或用户并发 Live 上限 / 常规配额 / 余额不足时：保留 WebSocket 连接不断开，直接下发 `{"type": "live_error", "live_id": ..., "run_id": null, "code": "QUOTA_EXCEEDED" | "PAYMENT_REQUIRED" | ..., "message": ...}`。
- 空闲超时或绝对时长触发：看门狗分别下发 `live_error(code="LIVE_IDLE_TIMEOUT" | "LIVE_MAX_DURATION_EXCEEDED")`，关闭 `LiveRequestQueue` 并取消流任务，Run 收敛为 `cancelled`；仅发送静音 PCM 帧不会刷新 `last_activity_at`。
- 上行帧超限 / 队列积压 / 畸形消息：分别下发 `live_error(code="LIVE_FRAME_TOO_LARGE" | "LIVE_BACKPRESSURE_DROPPED" | "INVALID_WS_MESSAGE" | "INVALID_BASE64" | "LIVE_SESSION_NOT_FOUND")` 并保持 WebSocket 连接不断开。
- 单轮瞬时 Live 错误（`UNAVAILABLE`、`DEADLINE_EXCEEDED`、`RESOURCE_EXHAUSTED`、`UNKNOWN`、`CASCADE_TURN_FAILED`）不会毒化会话终态，仅作为可观测事件下发并在后续正常轮次自动恢复；致命错误（如 `SAFETY`、`MAX_TOKENS`、`CANCELLED`）仍收敛为终态失败。
- 外部调用 `POST /v1/runs/{run_id}/cancel` 或 Redis 取消标志置位：`live_heartbeat_loop` 在下一次心跳间隔内触发取消回调，关闭队列与任务并将 Run 收敛为 `cancelled`。
- 生产环境（`SAAS_AGENT_ENVIRONMENT=production`）禁止将 `live.stt.provider` 或 `live.tts.provider` 设为 `"mock"`，且在缺少 Gemini/ElevenLabs 密钥时直接 fail-loud 抛出 `DomainError`；未安装 `elevenlabs` 可选依赖包时显式提示安装 `google-adk[elevenlabs]`。

## 验证命令与测试覆盖

```powershell
python -m pytest tests/phase3/test_live_audit_fixes.py tests/phase3/test_live_bidi_foundation.py tests/phase3/test_live_phase2_universal.py tests/phase3/test_p1_adk_audit_fixes.py tests/phase3/test_stage3_stream_and_isolation.py tests/phase3/test_adk_full_coverage.py -k "live or Live or realtime or Realtime or cascade or Cascade or guardrail or eval" -v
```
