"""Bidirectional AG-UI WebSocket endpoint for Web, iOS, Android, and Desktop clients.

Supports:
- Starting a decoupled Run and streaming official AG-UI events in real time
- Reconnecting to an in-flight or completed Run (`subscribe_run` with `after_seq`)
- Cancelling an active Run (`cancel_run`)
- Resuming a paused HITL Run (`resume_run`)
"""

from __future__ import annotations

import asyncio
import base64
from contextlib import aclosing, suppress
import json
import logging
import struct
from typing import Any, Optional
import uuid

from ag_ui.core import EventType, RunAgentInput
from anyio import CancelScope
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status
from google.adk.agents.live_request_queue import LiveRequest, LiveRequestQueue
from google.genai import types

from saas_agent.agent_runtime.model_router import _pcm16_rms_normalized
from saas_agent.agent_runtime.plugins import (
    TokenUsageTotals,
    UsageMeteringPlugin,
    bind_otel_app_context,
)
from saas_agent.agent_runtime.runner_adapter import ADKRunnerAdapter
from saas_agent.agent_runtime.session_adapter import AppScopedSessionAdapter
from saas_agent.api_gateway.auth import (
    PrincipalContext,
    consume_ws_ticket,
    resolve_principal,
)
from saas_agent.api_gateway.routers.agui import project_client_identifiers
from saas_agent.api_gateway.routers.usage import (
    LIVE_AUDIO_BYTES_TOTAL,
    LIVE_SESSIONS_ACTIVE,
    LIVE_SESSIONS_TOTAL,
)
from saas_agent.domain.exceptions import (
    DomainError,
    PaymentRequiredError,
    QuotaExceededError,
)
from saas_agent.domain.models import RunStatus
from saas_agent.domain.repositories import ConversationRepository
from saas_agent.event_engine.event_store import EventEngine
from saas_agent.event_engine.sanitizer import (
    AGUIEventSanitizer,
    filter_inbound_client_state,
)
from saas_agent.worker.executor import RunExecutionCoordinator

router = APIRouter(tags=["ag-ui websocket"])
logger = logging.getLogger(__name__)

LIVE_BINARY_FRAME_VERSION = 1
LIVE_BINARY_KIND_CLIENT_AUDIO = 1
LIVE_BINARY_KIND_AGENT_AUDIO = 2
_LIVE_BINARY_HEADER_STRUCT = struct.Struct("!BBIH")


def encode_live_audio_binary_frame(
    *,
    kind: int,
    sample_rate_hz: int,
    live_id: str,
    pcm_bytes: bytes,
) -> bytes:
    """Encode raw PCM audio into an 8-byte header + UTF-8 live_id + PCM binary frame."""
    live_id_bytes = live_id.encode("utf-8")
    if len(live_id_bytes) > 65535:
        raise ValueError("live_id exceeds uint16 length limit")
    header = _LIVE_BINARY_HEADER_STRUCT.pack(
        LIVE_BINARY_FRAME_VERSION,
        int(kind),
        int(sample_rate_hz),
        len(live_id_bytes),
    )
    return header + live_id_bytes + pcm_bytes


def decode_live_audio_binary_frame(data: bytes) -> tuple[int, int, str, bytes]:
    """Decode `(kind, sample_rate_hz, live_id, pcm_bytes)` from a binary live audio frame."""
    if len(data) < _LIVE_BINARY_HEADER_STRUCT.size:
        raise ValueError("Binary live audio frame shorter than 8-byte header")
    version, kind, sample_rate_hz, live_id_len = _LIVE_BINARY_HEADER_STRUCT.unpack(
        data[: _LIVE_BINARY_HEADER_STRUCT.size]
    )
    if version != LIVE_BINARY_FRAME_VERSION:
        raise ValueError(f"Unsupported binary live audio frame version: {version}")
    if kind not in (LIVE_BINARY_KIND_CLIENT_AUDIO, LIVE_BINARY_KIND_AGENT_AUDIO):
        raise ValueError(f"Unsupported binary live audio frame kind: {kind}")
    if sample_rate_hz <= 0:
        raise ValueError(f"Invalid sample_rate_hz: {sample_rate_hz}")
    end_lid = _LIVE_BINARY_HEADER_STRUCT.size + live_id_len
    if len(data) < end_lid:
        raise ValueError("Binary live audio frame truncated inside live_id")
    live_id = data[_LIVE_BINARY_HEADER_STRUCT.size : end_lid].decode("utf-8")
    return kind, sample_rate_hz, live_id, data[end_lid:]


def _parse_pcm_sample_rate(mime_type: Optional[str], default: int = 24000) -> int:
    for param in (mime_type or "").lower().split(";")[1:]:
        key, _, val = param.partition("=")
        if key.strip() == "rate" and val.strip().isdigit():
            return int(val.strip())
    return default


def _is_transient_live_event(event: Any) -> bool:
    """Return True for high-frequency audio/video frames and interim captions kept out of PostgreSQL."""
    if getattr(event, "type", None) != EventType.CUSTOM:
        return False
    name = getattr(event, "name", None)
    if name in ("adk_live_audio", "adk_live_video"):
        return True
    if name in ("adk_live_input_transcription", "adk_live_output_transcription"):
        val = getattr(event, "value", None)
        if isinstance(val, dict) and val.get("is_final") is False:
            return True
    return False


def _estimate_base64_decoded_bytes(b64_str: str) -> int:
    if not b64_str:
        return 0
    pad = 2 if b64_str.endswith("==") else (1 if b64_str.endswith("=") else 0)
    return max(0, (len(b64_str) * 3) // 4 - pad)


async def _authenticate_websocket(
    websocket: WebSocket,
) -> tuple[Optional[PrincipalContext], Optional[str]]:
    settings = websocket.app.state.settings
    db_manager = websocket.app.state.db_manager
    redis_manager = getattr(websocket.app.state, "redis_manager", None)

    ticket = websocket.query_params.get("ticket")
    raw_query_token = websocket.query_params.get("token")
    token: Optional[str] = None
    if raw_query_token:
        if settings.is_production:
            logger.warning(
                "Rejected WebSocket '?token=' query parameter in production; use '/v1/auth/ws-ticket', Authorization header, or Sec-WebSocket-Protocol"
            )
        else:
            token = raw_query_token
    auth_header = websocket.headers.get("authorization")
    api_key = websocket.headers.get("x-api-key")
    x_user_id = websocket.headers.get("x-user-id")
    x_user_sub = websocket.headers.get("x-user-sub")
    x_app_id = websocket.headers.get("x-app-id")
    x_app_slug = websocket.headers.get("x-app-slug")
    accepted_subprotocol: Optional[str] = None

    raw_protocols = websocket.headers.get("sec-websocket-protocol")
    if raw_protocols:
        for proto in [p.strip() for p in raw_protocols.split(",") if p.strip()]:
            if proto.startswith("ticket.") and not ticket:
                ticket = proto[len("ticket.") :]
                accepted_subprotocol = proto
                break
            if proto.startswith("bearer.") and not token and not api_key:
                candidate = proto[len("bearer.") :]
                if candidate.startswith("sk-app-"):
                    api_key = candidate
                else:
                    token = candidate
                accepted_subprotocol = proto
                break

    if auth_header and auth_header.lower().startswith("bearer "):
        candidate = auth_header.split(" ", 1)[1].strip()
        if candidate.startswith("sk-app-"):
            api_key = candidate
        else:
            token = candidate

    try:
        if ticket:
            principal = await consume_ws_ticket(
                redis_manager,
                ticket=ticket,
                db_manager=db_manager,
            )
            return principal, accepted_subprotocol
        principal = await resolve_principal(
            settings=settings,
            db_manager=db_manager,
            bearer_token=token,
            raw_api_key=api_key,
            x_user_id=x_user_id,
            x_user_sub=x_user_sub,
            x_app_id=x_app_id,
            x_app_slug=x_app_slug,
            redis_manager=redis_manager,
        )
        return principal, accepted_subprotocol
    except Exception:
        return None, None


@router.websocket("/v1/ws/conversations/{conversation_id}")
async def websocket_conversation_endpoint(
    websocket: WebSocket,
    conversation_id: uuid.UUID,
) -> None:
    principal, accepted_subprotocol = await _authenticate_websocket(websocket)
    if principal is None:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    settings = websocket.app.state.settings
    db_manager = websocket.app.state.db_manager
    coordinator: RunExecutionCoordinator = websocket.app.state.coordinator
    event_engine: EventEngine = websocket.app.state.event_engine
    runner_adapter: ADKRunnerAdapter = websocket.app.state.runner_adapter
    session_adapter: AppScopedSessionAdapter = websocket.app.state.session_adapter
    max_frame_bytes = max(
        1024, int(getattr(settings, "live_max_binary_frame_bytes", 512 * 1024) or 512 * 1024)
    )
    max_queue_size = max(
        16, int(getattr(settings, "live_max_input_queue_size", 256) or 256)
    )

    # Verify app/user ownership of conversation before accepting WebSocket
    try:
        async with db_manager.session(app_id=principal.app_id) as db_session:
            conv_repo = ConversationRepository(db_session)
            _ = await conv_repo.get_conversation(
                app_id=principal.app_id,
                conversation_id=conversation_id,
                user_id=principal.user_id,
            )
    except Exception:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await websocket.accept(subprotocol=accepted_subprotocol)
    stream_tasks: set[asyncio.Task[None]] = set()
    live_task_refs: set[asyncio.Task[None]] = set()
    finalize_tasks: set[asyncio.Task[None]] = set()
    live_queues: dict[str, LiveRequestQueue] = {}
    live_tasks: dict[str, asyncio.Task[None]] = {}
    live_states: dict[str, dict[str, Any]] = {}
    live_allowed_keys: dict[str, frozenset[str]] = {}
    gracefully_stopped_lives: set[str] = set()
    client_run_projections: dict[uuid.UUID, tuple[str, str, Optional[str]]] = {}

    async def _enqueue_live_realtime(
        *,
        lid: str,
        queue: LiveRequestQueue,
        blob: types.Blob,
        state: Optional[dict[str, Any]],
    ) -> bool:
        q_inner = getattr(queue, "_queue", None)
        if q_inner is not None and q_inner.qsize() >= max_queue_size:
            now_mono = asyncio.get_running_loop().time()
            last_warn = float(state.get("last_bp_warn", -10.0)) if state else -10.0
            if now_mono - last_warn >= 5.0:
                if state is not None:
                    state["last_bp_warn"] = now_mono
                await _safe_send_json(
                    {
                        "type": "live_error",
                        "live_id": lid,
                        "run_id": str(state["run_id"]) if state and state.get("run_id") else None,
                        "code": "LIVE_BACKPRESSURE_DROPPED",
                        "message": f"Live input queue full (max={max_queue_size}); dropping realtime chunk",
                    }
                )
            return False
        queue.send_realtime(blob)
        return True

    def _is_active_pcm(mime_type: str, data_bytes: bytes) -> bool:
        base_m = (mime_type or "").lower().split(";", 1)[0].strip()
        if base_m not in ("", "audio/pcm", "audio/l16"):
            return True
        return _pcm16_rms_normalized(data_bytes) >= 0.005

    async def _safe_send_json(payload: dict[str, Any]) -> None:
        try:
            await websocket.send_json(payload)
        except RuntimeError as exc:
            raise WebSocketDisconnect(code=1006) from exc

    async def _safe_send_bytes(data: bytes) -> None:
        try:
            await websocket.send_bytes(data)
        except RuntimeError as exc:
            raise WebSocketDisconnect(code=1006) from exc

    async def _forward_run_stream(target_run_id: uuid.UUID, after_seq: int) -> None:
        async for seq_evt in event_engine.subscribe_events(
            app_id=principal.app_id,
            run_id=target_run_id,
            after_seq=after_seq,
            user_id=principal.user_id,
        ):
            payload = seq_evt.payload_dict
            proj = client_run_projections.get(target_run_id)
            if proj is not None:
                c_thread_id, c_run_id, c_parent_run_id = proj
                payload = json.loads(
                    project_client_identifiers(
                        payload,
                        client_thread_id=c_thread_id,
                        client_run_id=c_run_id,
                        client_parent_run_id=c_parent_run_id,
                    )
                )
            await _safe_send_json(
                {
                    "type": "agui_event",
                    "run_id": str(target_run_id),
                    "seq": seq_evt.seq,
                    "event": payload,
                }
            )

    try:
        while True:
            raw_ws = await websocket.receive()
            if raw_ws.get("type") == "websocket.disconnect":
                break

            raw_bytes = raw_ws.get("bytes")
            if raw_bytes is not None:
                if len(raw_bytes) > max_frame_bytes:
                    await _safe_send_json(
                        {
                            "type": "live_error",
                            "live_id": "",
                            "run_id": None,
                            "code": "LIVE_FRAME_TOO_LARGE",
                            "message": f"Binary frame ({len(raw_bytes)}B) exceeds limit ({max_frame_bytes}B)",
                        }
                    )
                    continue
                try:
                    kind, sample_rate_hz, frame_lid, pcm_bytes = (
                        decode_live_audio_binary_frame(bytes(raw_bytes))
                    )
                    if kind != LIVE_BINARY_KIND_CLIENT_AUDIO:
                        raise ValueError(f"Expected client audio frame kind=1, got {kind}")
                except ValueError as bin_exc:
                    await _safe_send_json(
                        {
                            "type": "live_error",
                            "live_id": "",
                            "run_id": None,
                            "code": "INVALID_BINARY_FRAME",
                            "message": str(bin_exc),
                        }
                    )
                    continue

                resolved_bin_lid = (
                    frame_lid
                    if frame_lid in live_queues
                    else (next(iter(live_queues)) if live_queues else frame_lid)
                )
                bin_queue = live_queues.get(resolved_bin_lid)
                if bin_queue is None:
                    await _safe_send_json(
                        {
                            "type": "live_error",
                            "live_id": frame_lid,
                            "run_id": None,
                            "code": "LIVE_SESSION_NOT_FOUND",
                            "message": f"No active live session for live_id={frame_lid!r}",
                        }
                    )
                    continue
                if pcm_bytes:
                    bin_state = live_states.get(resolved_bin_lid)
                    if bin_state is not None:
                        if _is_active_pcm("audio/pcm", pcm_bytes):
                            bin_state["last_activity_at"] = asyncio.get_running_loop().time()
                        bin_state["audio_in_bytes"] += len(pcm_bytes)
                    LIVE_AUDIO_BYTES_TOTAL.labels(
                        app_id=str(principal.app_id),
                        direction="in",
                    ).inc(len(pcm_bytes))
                    await _enqueue_live_realtime(
                        lid=resolved_bin_lid,
                        queue=bin_queue,
                        blob=types.Blob(
                            mime_type=f"audio/pcm;rate={sample_rate_hz}",
                            data=pcm_bytes,
                        ),
                        state=bin_state,
                    )
                continue

            raw_text = raw_ws.get("text")
            if raw_text is None:
                continue
            try:
                parsed_msg = json.loads(raw_text)
                if not isinstance(parsed_msg, dict):
                    raise ValueError("WebSocket message payload must be a JSON object")
                msg: dict[str, Any] = parsed_msg
            except (json.JSONDecodeError, ValueError) as json_exc:
                await _safe_send_json(
                    {
                        "type": "live_error",
                        "live_id": "",
                        "run_id": None,
                        "code": "INVALID_WS_MESSAGE",
                        "message": f"Malformed JSON WebSocket payload: {json_exc}",
                    }
                )
                continue
            action = str(msg.get("action", "")).strip()

            if action == "start_run":
                raw_agui = msg.get("agui_input")
                agui_input = (
                    RunAgentInput.model_validate(raw_agui)
                    if isinstance(raw_agui, dict)
                    else None
                )
                run_record = await coordinator.start_run(
                    app_id=principal.app_id,
                    user_id=principal.user_id,
                    conversation_id=conversation_id,
                    user_message=str(msg.get("message", "Hello")) if agui_input is None else None,
                    agui_input=agui_input,
                    auto_resume_on_crash=bool(msg.get("auto_resume_on_crash", False)),
                )
                if agui_input is not None:
                    client_run_projections[run_record.id] = (
                        agui_input.thread_id,
                        agui_input.run_id,
                        agui_input.parent_run_id,
                    )
                await websocket.send_json(
                    {
                        "type": "run_created",
                        "run_id": str(run_record.id),
                        "conversation_id": str(conversation_id),
                        "status": run_record.status,
                    }
                )
                t = asyncio.create_task(
                    _forward_run_stream(run_record.id, int(msg.get("after_seq", 0)))
                )
                stream_tasks.add(t)
                t.add_done_callback(stream_tasks.discard)

            elif action == "subscribe_run":
                target_run_id = uuid.UUID(str(msg["run_id"]))
                after_seq = int(msg.get("after_seq", 0))
                t = asyncio.create_task(_forward_run_stream(target_run_id, after_seq))
                stream_tasks.add(t)
                t.add_done_callback(stream_tasks.discard)

            elif action == "cancel_run":
                target_run_id = uuid.UUID(str(msg["run_id"]))
                cancelled = await coordinator.request_cancel(
                    app_id=principal.app_id,
                    user_id=principal.user_id,
                    run_id=target_run_id,
                )
                await websocket.send_json(
                    {
                        "type": "run_status",
                        "run_id": str(cancelled.id),
                        "status": cancelled.status,
                    }
                )

            elif action == "resume_run":
                target_run_id = uuid.UUID(str(msg["run_id"]))
                resumed = await coordinator.resume_paused_run(
                    app_id=principal.app_id,
                    user_id=principal.user_id,
                    run_id=target_run_id,
                    confirmed=bool(msg.get("confirmed", True)),
                    payload=msg.get("payload") or {},
                )
                await websocket.send_json(
                    {
                        "type": "run_status",
                        "run_id": str(resumed.id),
                        "status": resumed.status,
                    }
                )

            elif action == "live_start":
                live_id = str(msg.get("live_id") or f"live_{uuid.uuid4().hex[:12]}")
                audio_transport = str(
                    msg.get("audio_transport") or "json_base64"
                ).strip().lower()
                if audio_transport not in ("json_base64", "binary"):
                    await _safe_send_json(
                        {
                            "type": "live_error",
                            "live_id": live_id,
                            "run_id": None,
                            "code": "INVALID_AUDIO_TRANSPORT",
                            "message": (
                                f"Unsupported audio_transport {audio_transport!r}; "
                                "expected 'json_base64' or 'binary'"
                            ),
                        }
                    )
                    continue
                run_cfg_overrides = (
                    msg.get("run_config")
                    if isinstance(msg.get("run_config"), dict)
                    else None
                )
                try:
                    (
                        live_run,
                        agent_model,
                        binding,
                        byok_api_key,
                        byok_api_base,
                        tree_provider_credentials,
                    ) = await coordinator.open_live_run(
                        app_id=principal.app_id,
                        user_id=principal.user_id,
                        conversation_id=conversation_id,
                        live_id=live_id,
                        run_config_overrides=run_cfg_overrides,
                        include_tree_credentials=True,
                    )
                except (QuotaExceededError, PaymentRequiredError, DomainError) as open_exc:
                    await _safe_send_json(
                        {
                            "type": "live_error",
                            "live_id": live_id,
                            "run_id": None,
                            "code": getattr(open_exc, "code", "LIVE_START_ERROR"),
                            "message": str(open_exc),
                        }
                    )
                    continue

                live_architecture = runner_adapter.resolve_live_architecture(agent_model)
                idle_timeout_seconds = await coordinator.resolve_live_idle_timeout(
                    app_id=principal.app_id,
                    agent_model=agent_model,
                )
                max_duration_seconds = await coordinator.resolve_live_max_session_duration(
                    app_id=principal.app_id,
                    agent_model=agent_model,
                )
                now_mono = asyncio.get_running_loop().time()
                state_entry: dict[str, Any] = {
                    "run_id": live_run.id,
                    "started_at": now_mono,
                    "last_activity_at": now_mono,
                    "audio_in_bytes": 0,
                    "audio_out_bytes": 0,
                    "audio_out_chunks": 0,
                    "video_out_bytes": 0,
                    "video_out_chunks": 0,
                    "live_architecture": live_architecture,
                    "audio_transport": audio_transport,
                    "timed_out": False,
                    "max_duration_exceeded": False,
                    "external_cancelled": False,
                    "last_bp_warn": -10.0,
                    "final_metrics": None,
                }
                live_states[live_id] = state_entry
                live_allowed_keys[live_id] = runner_adapter.resolve_allowed_scoped_state_keys(
                    getattr(agent_model, "config", None) or {}
                )

                live_queue = LiveRequestQueue()
                live_queues[live_id] = live_queue

                async def _drive_live_stream(
                    _lid: str = live_id,
                    _q: LiveRequestQueue = live_queue,
                    _run_id: uuid.UUID = live_run.id,
                    _agent: Any = agent_model,
                    _binding: Any = binding,
                    _api_key: Optional[str] = byok_api_key,
                    _api_base: Optional[str] = byok_api_base,
                    _tree_creds: Any = tree_provider_credentials,
                    _overrides: Optional[dict[str, Any]] = run_cfg_overrides,
                    _state: dict[str, Any] = state_entry,
                    _idle_timeout: float = idle_timeout_seconds,
                    _max_duration: float = max_duration_seconds,
                    _arch: str = live_architecture,
                ) -> None:
                    allowed_scoped_keys = runner_adapter.resolve_allowed_scoped_state_keys(
                        getattr(_agent, "config", None) or {}
                    )
                    sanitizer = AGUIEventSanitizer.from_agent_config(
                        getattr(_agent, "config", None),
                        allowed_scoped_state_keys=allowed_scoped_keys,
                    )
                    usage_totals = TokenUsageTotals()
                    usage_plugin = UsageMeteringPlugin(totals=usage_totals)
                    last_seq = 0
                    final_status = RunStatus.COMPLETED.value
                    err_code: Optional[str] = None
                    err_message: Optional[str] = None
                    app_id_str = str(principal.app_id)
                    LIVE_SESSIONS_ACTIVE.labels(
                        app_id=app_id_str,
                        architecture=_arch,
                    ).inc()

                    def _trigger_external_cancel() -> None:
                        _state["external_cancelled"] = True
                        _q.close()

                    async def _idle_watchdog() -> None:
                        poll_interval = max(
                            0.05, min(1.0, min(_idle_timeout, _max_duration) / 4.0)
                        )
                        while True:
                            await asyncio.sleep(poll_interval)
                            now_t = asyncio.get_running_loop().time()
                            if (now_t - _state["started_at"]) >= _max_duration:
                                _state["max_duration_exceeded"] = True
                                with suppress(Exception):
                                    await _safe_send_json(
                                        {
                                            "type": "live_error",
                                            "live_id": _lid,
                                            "run_id": str(_run_id),
                                            "code": "LIVE_MAX_DURATION_EXCEEDED",
                                            "message": (
                                                f"Live session max duration exceeded ({_max_duration:.1f}s)"
                                            ),
                                        }
                                    )
                                _q.close()
                                return
                            idle_elapsed = now_t - _state["last_activity_at"]
                            if idle_elapsed >= _idle_timeout:
                                _state["timed_out"] = True
                                with suppress(Exception):
                                    await _safe_send_json(
                                        {
                                            "type": "live_error",
                                            "live_id": _lid,
                                            "run_id": str(_run_id),
                                            "code": "LIVE_IDLE_TIMEOUT",
                                            "message": (
                                                f"Live session idle timeout ({_idle_timeout:.1f}s)"
                                            ),
                                        }
                                    )
                                _q.close()
                                return

                    heartbeat_task = asyncio.create_task(
                        coordinator.live_heartbeat_loop(
                            app_id=principal.app_id,
                            run_id=_run_id,
                            on_external_cancel=_trigger_external_cancel,
                        )
                    )
                    idle_watchdog_task = asyncio.create_task(_idle_watchdog())

                    _otel_ctx = bind_otel_app_context(
                        app_id=principal.app_id,
                        user_id=principal.user_id,
                        run_id=_run_id,
                        conversation_id=conversation_id,
                    )
                    _otel_ctx.__enter__()
                    from saas_agent.sandbox.manager import (
                        SandboxRuntimeBinding,
                        bind_sandbox_runtime,
                    )

                    _sbx_ctx = bind_sandbox_runtime(
                        SandboxRuntimeBinding(
                            app_id=principal.app_id,
                            user_id=principal.user_id,
                            adk_session_id=_binding.adk_session_id,
                            conversation_id=conversation_id,
                            agent_id=_agent.id,
                            run_id=_run_id,
                            sandbox_manager=getattr(websocket.app.state, "sandbox_manager", None),
                        )
                    )
                    _sbx_ctx.__enter__()

                    async def _emit_live_event(safe_evt: Any) -> None:
                        nonlocal last_seq
                        _state["last_activity_at"] = asyncio.get_running_loop().time()
                        if (
                            getattr(safe_evt, "type", None) == EventType.CUSTOM
                            and getattr(safe_evt, "name", None) == "adk_live_audio"
                            and isinstance(getattr(safe_evt, "value", None), dict)
                        ):
                            out_b64 = safe_evt.value.get("data_base64")
                            out_mime = str(safe_evt.value.get("mime_type") or "audio/pcm;rate=24000")
                            if isinstance(out_b64, str) and out_b64:
                                if _state.get("audio_transport") == "binary":
                                    raw_pcm = base64.b64decode(out_b64)
                                    out_bytes = len(raw_pcm)
                                    _state["audio_out_bytes"] += out_bytes
                                    _state["audio_out_chunks"] += 1
                                    if out_bytes > 0:
                                        LIVE_AUDIO_BYTES_TOTAL.labels(
                                            app_id=app_id_str,
                                            direction="out",
                                        ).inc(out_bytes)
                                    out_rate = _parse_pcm_sample_rate(out_mime, 24000)
                                    await _safe_send_bytes(
                                        encode_live_audio_binary_frame(
                                            kind=LIVE_BINARY_KIND_AGENT_AUDIO,
                                            sample_rate_hz=out_rate,
                                            live_id=_lid,
                                            pcm_bytes=raw_pcm,
                                        )
                                    )
                                    return
                                out_bytes = _estimate_base64_decoded_bytes(out_b64)
                                _state["audio_out_bytes"] += out_bytes
                                _state["audio_out_chunks"] += 1
                                if out_bytes > 0:
                                    LIVE_AUDIO_BYTES_TOTAL.labels(
                                        app_id=app_id_str,
                                        direction="out",
                                    ).inc(out_bytes)
                        elif (
                            getattr(safe_evt, "type", None) == EventType.CUSTOM
                            and getattr(safe_evt, "name", None) == "adk_live_video"
                            and isinstance(getattr(safe_evt, "value", None), dict)
                        ):
                            out_v_b64 = safe_evt.value.get("data_base64")
                            if isinstance(out_v_b64, str) and out_v_b64:
                                _state["video_out_bytes"] += _estimate_base64_decoded_bytes(out_v_b64)
                                _state["video_out_chunks"] += 1

                        if _is_transient_live_event(safe_evt):
                            await _safe_send_json(
                                {
                                    "type": "live_agui_event",
                                    "live_id": _lid,
                                    "run_id": str(_run_id),
                                    "seq": 0,
                                    "ephemeral": True,
                                    "event": safe_evt.model_dump(
                                        by_alias=True, exclude_none=True
                                    ),
                                }
                            )
                            return

                        seq_evt = await event_engine.publish_event(
                            app_id=principal.app_id,
                            conversation_id=conversation_id,
                            run_id=_run_id,
                            event=safe_evt,
                        )
                        last_seq = seq_evt.seq
                        await _safe_send_json(
                            {
                                "type": "live_agui_event",
                                "live_id": _lid,
                                "run_id": str(_run_id),
                                "seq": seq_evt.seq,
                                "ephemeral": False,
                                "event": seq_evt.payload_dict,
                            }
                        )

                    try:
                        async with aclosing(
                            runner_adapter.run_live_stream(
                                agent_model=_agent,
                                session_binding=_binding,
                                live_request_queue=_q,
                                business_thread_id=str(conversation_id),
                                run_id=str(_run_id),
                                api_key=_api_key,
                                api_base=_api_base,
                                provider_credentials=_tree_creds or None,
                                extra_tools=(
                                    coordinator._build_extra_tools_for_agent(
                                        app_id=principal.app_id, agent_model=_agent
                                    )
                                    or None
                                    if getattr(runner_adapter, "_knowledge_service", None) is None
                                    else None
                                ),
                                extra_plugins=[usage_plugin],
                                run_config_overrides=_overrides,
                            )
                        ) as live_stream:
                            async for raw_evt in live_stream:
                                for safe_evt in sanitizer.process_event(raw_evt):
                                    await _emit_live_event(safe_evt)
                        for flush_evt in sanitizer.flush_Before_terminal():
                            await _emit_live_event(flush_evt)
                        if _state["max_duration_exceeded"]:
                            final_status = RunStatus.CANCELLED.value
                            err_code = "LIVE_MAX_DURATION_EXCEEDED"
                            err_message = (
                                f"Live session max duration exceeded ({_max_duration:.1f}s)"
                            )
                        elif _state["timed_out"]:
                            final_status = RunStatus.CANCELLED.value
                            err_code = "LIVE_IDLE_TIMEOUT"
                            err_message = f"Live session idle timeout ({_idle_timeout:.1f}s)"
                        elif _state["external_cancelled"]:
                            final_status = RunStatus.CANCELLED.value
                            err_message = "Live session cancelled externally"
                    except asyncio.CancelledError:
                        if _state["max_duration_exceeded"]:
                            final_status = RunStatus.CANCELLED.value
                            err_code = "LIVE_MAX_DURATION_EXCEEDED"
                            err_message = (
                                f"Live session max duration exceeded ({_max_duration:.1f}s)"
                            )
                        elif _state["timed_out"]:
                            final_status = RunStatus.CANCELLED.value
                            err_code = "LIVE_IDLE_TIMEOUT"
                            err_message = f"Live session idle timeout ({_idle_timeout:.1f}s)"
                        elif _state["external_cancelled"]:
                            final_status = RunStatus.CANCELLED.value
                            err_message = "Live session cancelled externally"
                        elif _lid in gracefully_stopped_lives:
                            final_status = RunStatus.COMPLETED.value
                        else:
                            final_status = RunStatus.CANCELLED.value
                            err_message = "Live session cancelled"
                        raise
                    except WebSocketDisconnect:
                        if _state["max_duration_exceeded"]:
                            final_status = RunStatus.CANCELLED.value
                            err_code = "LIVE_MAX_DURATION_EXCEEDED"
                            err_message = (
                                f"Live session max duration exceeded ({_max_duration:.1f}s)"
                            )
                        elif _state["timed_out"]:
                            final_status = RunStatus.CANCELLED.value
                            err_code = "LIVE_IDLE_TIMEOUT"
                            err_message = f"Live session idle timeout ({_idle_timeout:.1f}s)"
                        elif _state["external_cancelled"]:
                            final_status = RunStatus.CANCELLED.value
                            err_message = "Live session cancelled externally"
                        elif _lid in gracefully_stopped_lives:
                            final_status = RunStatus.COMPLETED.value
                            err_message = "WebSocket disconnected"
                        else:
                            final_status = RunStatus.CANCELLED.value
                            err_message = "WebSocket disconnected"
                    except Exception as live_exc:
                        final_status = RunStatus.FAILED.value
                        err_code = "LIVE_STREAM_ERROR"
                        err_message = str(live_exc)
                        with suppress(Exception):
                            await websocket.send_json(
                                {
                                    "type": "live_error",
                                    "live_id": _lid,
                                    "run_id": str(_run_id),
                                    "code": err_code,
                                    "message": err_message,
                                }
                            )
                    finally:
                        for bg_task in (heartbeat_task, idle_watchdog_task):
                            if not bg_task.done():
                                bg_task.cancel()
                            with suppress(asyncio.CancelledError, Exception):
                                await bg_task
                        LIVE_SESSIONS_ACTIVE.labels(
                            app_id=app_id_str,
                            architecture=_arch,
                        ).dec()
                        LIVE_SESSIONS_TOTAL.labels(
                            app_id=app_id_str,
                            architecture=_arch,
                            status=final_status,
                        ).inc()
                        duration_seconds = round(
                            max(
                                0.0,
                                asyncio.get_running_loop().time()
                                - _state["started_at"],
                            ),
                            3,
                        )
                        live_metrics = {
                            "live_architecture": _arch,
                            "duration_seconds": duration_seconds,
                            "audio_in_bytes": _state["audio_in_bytes"],
                            "audio_out_bytes": _state["audio_out_bytes"],
                            "audio_out_chunks": _state["audio_out_chunks"],
                        }
                        if _state["video_out_chunks"] > 0:
                            live_metrics["video_out_bytes"] = _state["video_out_bytes"]
                            live_metrics["video_out_chunks"] = _state["video_out_chunks"]
                        if usage_totals.total_tokens > 0:
                            token_usage_summary: dict[str, Any] = {
                                "prompt_tokens": usage_totals.prompt_tokens,
                                "completion_tokens": usage_totals.completion_tokens,
                                "total_tokens": usage_totals.total_tokens,
                            }
                            if usage_totals.reasoning_tokens is not None:
                                token_usage_summary["reasoning_tokens"] = usage_totals.reasoning_tokens
                            if usage_totals.cached_input_tokens is not None:
                                token_usage_summary["cached_input_tokens"] = usage_totals.cached_input_tokens
                            if usage_totals.cache_write_input_tokens is not None:
                                token_usage_summary["cache_write_input_tokens"] = (
                                    usage_totals.cache_write_input_tokens
                                )
                            live_metrics["token_usage"] = token_usage_summary
                        _state["final_metrics"] = live_metrics
                        _sbx_ctx.__exit__(None, None, None)
                        _otel_ctx.__exit__(None, None, None)
                        live_queues.pop(_lid, None)
                        live_tasks.pop(_lid, None)
                        live_allowed_keys.pop(_lid, None)
                        async def _run_finalize() -> None:
                            with CancelScope(shield=True):
                                try:
                                    await coordinator.finalize_live_run(
                                        app_id=principal.app_id,
                                        user_id=principal.user_id,
                                        conversation_id=conversation_id,
                                        run_id=_run_id,
                                        agent_model=_agent,
                                        session_binding=_binding,
                                        usage_totals=usage_totals,
                                        last_seq=last_seq,
                                        final_status=final_status,
                                        error_code=err_code,
                                        error_message=err_message,
                                        live_metrics=live_metrics,
                                    )
                                except Exception:
                                    logger.exception(
                                        "Failed to finalize live run %s (status=%s)",
                                        _run_id,
                                        final_status,
                                    )

                        fin_task = asyncio.create_task(_run_finalize())
                        finalize_tasks.add(fin_task)
                        fin_task.add_done_callback(finalize_tasks.discard)
                        with CancelScope(shield=True):
                            await asyncio.shield(fin_task)

                await _safe_send_json(
                    {
                        "type": "live_started",
                        "live_id": live_id,
                        "run_id": str(live_run.id),
                        "conversation_id": str(conversation_id),
                        "live_architecture": live_architecture,
                        "audio_transport": audio_transport,
                    }
                )
                lt = asyncio.create_task(_drive_live_stream())
                live_tasks[live_id] = lt
                live_task_refs.add(lt)
                lt.add_done_callback(live_task_refs.discard)
                stream_tasks.add(lt)
                lt.add_done_callback(stream_tasks.discard)

            elif action == "live_input":
                live_id = str(msg.get("live_id") or "")
                resolved_input_lid = (
                    live_id
                    if live_id in live_queues
                    else (next(iter(live_queues)) if live_queues else live_id)
                )
                live_queue = live_queues.get(resolved_input_lid)
                if live_queue is None:
                    await _safe_send_json(
                        {
                            "type": "live_error",
                            "live_id": live_id,
                            "run_id": None,
                            "code": "LIVE_SESSION_NOT_FOUND",
                            "message": f"No active live session for live_id={live_id!r}",
                        }
                    )
                    continue

                input_state = live_states.get(resolved_input_lid)
                allowed_keys = live_allowed_keys.get(resolved_input_lid, frozenset())
                raw_state_delta = msg.get("state_delta")
                filtered_state_delta = (
                    filter_inbound_client_state(
                        raw_state_delta,
                        allowed_user_keys=allowed_keys,
                    )
                    if isinstance(raw_state_delta, dict) and raw_state_delta
                    else {}
                )
                if (
                    msg.get("activity_start")
                    or msg.get("activity_end")
                    or msg.get("audio_stream_end")
                    or msg.get("text") is not None
                    or filtered_state_delta
                ) and input_state is not None:
                    input_state["last_activity_at"] = asyncio.get_running_loop().time()

                if msg.get("activity_start"):
                    live_queue.send_activity_start()
                if msg.get("activity_end"):
                    live_queue.send_activity_end()
                if msg.get("audio_stream_end"):
                    live_queue.send_audio_stream_end()

                def _decode_b64_checked(raw_b64: Any) -> bytes:
                    try:
                        decoded = base64.b64decode(str(raw_b64), validate=True)
                    except Exception as exc:
                        raise ValueError(f"Invalid base64 payload: {exc}") from exc
                    if len(decoded) > max_frame_bytes:
                        raise OverflowError(
                            f"Decoded blob ({len(decoded)}B) exceeds limit ({max_frame_bytes}B)"
                        )
                    return decoded

                try:
                    content_parts: list[types.Part] = []
                    if isinstance(msg.get("parts"), list):
                        for raw_part in msg["parts"]:
                            if not isinstance(raw_part, dict):
                                continue
                            if raw_part.get("text") is not None:
                                if input_state is not None:
                                    input_state["last_activity_at"] = (
                                        asyncio.get_running_loop().time()
                                    )
                                content_parts.append(
                                    types.Part.from_text(text=str(raw_part["text"]))
                                )
                            elif raw_part.get("blob_base64"):
                                part_bytes = _decode_b64_checked(raw_part["blob_base64"])
                                part_mime = str(
                                    raw_part.get("mime_type") or "application/octet-stream"
                                )
                                if part_mime.startswith("audio/") and part_bytes:
                                    if input_state is not None:
                                        if _is_active_pcm(part_mime, part_bytes):
                                            input_state["last_activity_at"] = (
                                                asyncio.get_running_loop().time()
                                            )
                                        input_state["audio_in_bytes"] += len(part_bytes)
                                    LIVE_AUDIO_BYTES_TOTAL.labels(
                                        app_id=str(principal.app_id),
                                        direction="in",
                                    ).inc(len(part_bytes))
                                elif input_state is not None:
                                    input_state["last_activity_at"] = (
                                        asyncio.get_running_loop().time()
                                    )
                                content_parts.append(
                                    types.Part(
                                        inline_data=types.Blob(
                                            mime_type=part_mime,
                                            data=part_bytes,
                                        )
                                    )
                                )
                    elif (
                        msg.get("blob_base64")
                        and msg.get("text") is None
                        and not msg.get("send_as_content")
                    ):
                        blob_bytes = _decode_b64_checked(msg["blob_base64"])
                        mime_type = str(msg.get("mime_type") or "audio/pcm")
                        if mime_type.startswith("audio/") and blob_bytes:
                            if input_state is not None:
                                if _is_active_pcm(mime_type, blob_bytes):
                                    input_state["last_activity_at"] = (
                                        asyncio.get_running_loop().time()
                                    )
                                input_state["audio_in_bytes"] += len(blob_bytes)
                            LIVE_AUDIO_BYTES_TOTAL.labels(
                                app_id=str(principal.app_id),
                                direction="in",
                            ).inc(len(blob_bytes))
                        elif input_state is not None:
                            input_state["last_activity_at"] = (
                                asyncio.get_running_loop().time()
                            )
                        await _enqueue_live_realtime(
                            lid=resolved_input_lid,
                            queue=live_queue,
                            blob=types.Blob(mime_type=mime_type, data=blob_bytes),
                            state=input_state,
                        )
                    else:
                        if msg.get("text") is not None:
                            content_parts.append(
                                types.Part.from_text(text=str(msg["text"]))
                            )
                        if msg.get("blob_base64"):
                            blob_bytes = _decode_b64_checked(msg["blob_base64"])
                            blob_mime = str(msg.get("mime_type") or "image/jpeg")
                            if blob_mime.startswith("audio/") and blob_bytes:
                                if input_state is not None:
                                    if _is_active_pcm(blob_mime, blob_bytes):
                                        input_state["last_activity_at"] = (
                                            asyncio.get_running_loop().time()
                                        )
                                    input_state["audio_in_bytes"] += len(blob_bytes)
                                LIVE_AUDIO_BYTES_TOTAL.labels(
                                    app_id=str(principal.app_id),
                                    direction="in",
                                ).inc(len(blob_bytes))
                            elif input_state is not None:
                                input_state["last_activity_at"] = (
                                    asyncio.get_running_loop().time()
                                )
                            content_parts.append(
                                types.Part(
                                    inline_data=types.Blob(
                                        mime_type=blob_mime,
                                        data=blob_bytes,
                                    )
                                )
                            )

                    if content_parts:
                        live_queue.send(
                            LiveRequest(
                                content=types.Content(role="user", parts=content_parts),
                                partial=bool(msg.get("partial", False)),
                                state_delta=filtered_state_delta or None,
                            )
                        )
                    elif filtered_state_delta:
                        live_queue.send(LiveRequest(state_delta=filtered_state_delta))
                except OverflowError as size_exc:
                    await _safe_send_json(
                        {
                            "type": "live_error",
                            "live_id": resolved_input_lid,
                            "run_id": str(input_state["run_id"])
                            if input_state and input_state.get("run_id")
                            else None,
                            "code": "LIVE_FRAME_TOO_LARGE",
                            "message": str(size_exc),
                        }
                    )
                except ValueError as b64_exc:
                    await _safe_send_json(
                        {
                            "type": "live_error",
                            "live_id": resolved_input_lid,
                            "run_id": str(input_state["run_id"])
                            if input_state and input_state.get("run_id")
                            else None,
                            "code": "INVALID_BASE64",
                            "message": str(b64_exc),
                        }
                    )

            elif action == "live_stop":
                live_id = str(msg.get("live_id") or "")
                resolved_lid = live_id if live_id in live_queues else (
                    next(iter(live_queues)) if live_queues else live_id
                )
                gracefully_stopped_lives.add(resolved_lid)
                live_queue = live_queues.pop(resolved_lid, None)
                if live_queue is not None:
                    live_queue.close()
                lt = live_tasks.get(resolved_lid)
                if lt is not None and not lt.done():
                    with suppress(asyncio.TimeoutError, asyncio.CancelledError, Exception):
                        await asyncio.wait_for(asyncio.shield(lt), timeout=2.0)
                stopped_state = live_states.pop(resolved_lid, None)
                stopped_payload: dict[str, Any] = {
                    "type": "live_stopped",
                    "live_id": live_id,
                }
                if stopped_state and stopped_state.get("final_metrics") is not None:
                    stopped_payload["metrics"] = stopped_state["final_metrics"]
                await _safe_send_json(stopped_payload)

    except WebSocketDisconnect:
        pass
    finally:
        for q in list(live_queues.values()):
            q.close()
        live_queues.clear()
        live_states.clear()
        live_allowed_keys.clear()
        with CancelScope(shield=True):
            for t in list(stream_tasks):
                if t in live_task_refs and not t.done():
                    with suppress(asyncio.TimeoutError, asyncio.CancelledError, Exception):
                        await asyncio.wait_for(asyncio.shield(t), timeout=2.0)
                if not t.done():
                    t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
                except Exception:
                    logger.exception("WebSocket background stream task failed during cleanup")
            for ft in list(finalize_tasks):
                try:
                    await ft
                except Exception:
                    logger.exception("WebSocket finalize task failed during cleanup")
