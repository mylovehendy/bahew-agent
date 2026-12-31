"""Closed-loop real-time Live BIDI voice session controller."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from enum import Enum
import inspect
from typing import Any, Optional, Protocol

from saas_agent_sdk.protocol.agui import (
    AguiEvent,
    CustomEvent,
    JsonObject,
    ToolCallEndEvent,
    ToolCallStartEvent,
)
from saas_agent_sdk.transport.websocket import (
    ConversationWebSocketClient,
    WsConnectionState,
    WsLiveAguiEventMessage,
    WsLiveAudioFrameMessage,
    WsLiveErrorMessage,
    WsLiveStartedMessage,
    WsLiveStoppedMessage,
    WsServerMessage,
)


class LiveAudioRoute(str, Enum):
    AUTO = "AUTO"
    SPEAKER = "SPEAKER"
    EARPIECE = "EARPIECE"
    BLUETOOTH = "BLUETOOTH"
    WIRED_HEADSET = "WIRED_HEADSET"


class LiveVoicePhase(str, Enum):
    IDLE = "IDLE"
    CONNECTING = "CONNECTING"
    LISTENING = "LISTENING"
    TOOL_RUNNING = "TOOL_RUNNING"
    SPEAKING = "SPEAKING"
    STOPPED = "STOPPED"
    ERROR = "ERROR"


@dataclass(frozen=True)
class LiveCaptionEntry:
    speaker: str  # "user" | "assistant"
    text: str
    is_final: bool


@dataclass(frozen=True)
class LiveVoiceUiState:
    phase: LiveVoicePhase = LiveVoicePhase.IDLE
    live_id: Optional[str] = None
    run_id: Optional[str] = None
    live_architecture: Optional[str] = None
    audio_transport: Optional[str] = None
    interaction_status: Optional[str] = None
    last_turn_complete_reason: Optional[str] = None
    last_usage: Optional[JsonObject] = None
    last_video_frame: Optional[JsonObject] = None
    resumption_handle: Optional[str] = None
    go_away_warning: bool = False
    is_muted: bool = False
    active_audio_route: LiveAudioRoute = LiveAudioRoute.SPEAKER
    available_audio_routes: frozenset[LiveAudioRoute] = field(
        default_factory=lambda: frozenset({LiveAudioRoute.SPEAKER})
    )
    captions: list[LiveCaptionEntry] = field(default_factory=list)
    active_tool_name: Optional[str] = None
    metrics: Optional[JsonObject] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None


class LiveAudioEngine(Protocol):
    def start_capture(
        self, live_id: str, use_binary_transport: bool = True
    ) -> None | Awaitable[None]: ...
    def enqueue_playback(self, pcm16_bytes: bytes, sample_rate_hz: int = 24_000) -> None: ...
    def flush_playback(self) -> None: ...
    def stop_capture(self) -> None: ...
    def barge_in(self) -> None: ...
    def set_muted(self, muted: bool) -> None: ...
    def set_audio_route(self, route: LiveAudioRoute) -> None: ...
    def close(self) -> None: ...


_FATAL_LIVE_ADK_ERROR_CODES = frozenset(
    {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "MAX_TOKENS", "CANCELLED"}
)


def _parse_sample_rate_hz(mime_type: Optional[str], default_rate: int = 24_000) -> int:
    if not mime_type:
        return default_rate
    for part in mime_type.lower().split(";")[1:]:
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip() == "rate":
                try:
                    rate = int(v.strip())
                    if rate > 0:
                        return rate
                except ValueError:
                    pass
    return default_rate


class LiveVoiceSessionController:
    """Unifies WebSocket signaling, full-duplex audio, barge-in, tool indicators, and captions."""

    def __init__(
        self,
        *,
        ws_client: ConversationWebSocketClient,
        audio_engine: LiveAudioEngine,
        prefer_binary_audio: bool = True,
    ) -> None:
        self._ws = ws_client
        self._audio = audio_engine
        self._prefer_binary = prefer_binary_audio
        self._state = LiveVoiceUiState()
        self._listeners: list[Callable[[LiveVoiceUiState], Any]] = []
        self._unsubs: list[Callable[[], None]] = []
        self._observing = False
        self._stopping = False
        self._saw_connected = False

    @property
    def state(self) -> LiveVoiceUiState:
        return self._state

    def subscribe(self, callback: Callable[[LiveVoiceUiState], Any]) -> Callable[[], None]:
        self._listeners.append(callback)
        callback(self._state)
        return lambda: self._listeners.remove(callback) if callback in self._listeners else None

    def _update_state(self, new_state: LiveVoiceUiState) -> None:
        self._state = new_state
        for cb in list(self._listeners):
            cb(new_state)

    async def start(
        self,
        *,
        live_id: Optional[str] = None,
        run_config: Optional[JsonObject] = None,
        resumption_handle: Optional[str] = None,
    ) -> None:
        self._stopping = False
        handle = resumption_handle.strip() if resumption_handle and resumption_handle.strip() else None
        self._update_state(
            LiveVoiceUiState(
                phase=LiveVoicePhase.CONNECTING,
                live_id=live_id,
                resumption_handle=handle,
                is_muted=self._state.is_muted,
                active_audio_route=self._state.active_audio_route,
                available_audio_routes=self._state.available_audio_routes,
            )
        )
        self._start_observing()
        try:
            await self._ws.connect()
        except Exception as exc:
            self._update_state(
                replace(
                    self._state,
                    phase=LiveVoicePhase.ERROR,
                    error_code="WS_CONNECT_ERROR",
                    error_message=str(exc) or "Failed to connect WebSocket",
                )
            )
            raise
        merged_cfg = self.merge_resumption_handle(run_config, handle)
        transport = "binary" if self._prefer_binary else "json_base64"
        await self._ws.live_start(
            live_id=live_id, run_config=merged_cfg, audio_transport=transport
        )

    async def resume(self, run_config: Optional[JsonObject] = None) -> None:
        await self.start(
            run_config=run_config,
            resumption_handle=self._state.resumption_handle,
        )

    def _start_observing(self) -> None:
        if self._observing:
            return
        self._observing = True
        self._saw_connected = self._ws.connection_state == WsConnectionState.CONNECTED

        def _on_ws_state(st: WsConnectionState) -> None:
            if st == WsConnectionState.CONNECTED:
                self._saw_connected = True
                return
            if not self._saw_connected:
                return
            active = self._state.phase in (
                LiveVoicePhase.CONNECTING,
                LiveVoicePhase.LISTENING,
                LiveVoicePhase.TOOL_RUNNING,
                LiveVoicePhase.SPEAKING,
            )
            if st in (WsConnectionState.CLOSED, WsConnectionState.DISCONNECTED) and active and not self._stopping:
                self._audio.stop_capture()
                self._audio.flush_playback()
                self._update_state(
                    replace(
                        self._state,
                        phase=LiveVoicePhase.ERROR,
                        error_code="WS_CLOSED_UNEXPECTEDLY",
                        error_message="WebSocket closed unexpectedly",
                    )
                )

        def _on_ws_error(err: Exception) -> None:
            self._audio.stop_capture()
            self._audio.flush_playback()
            self._update_state(
                replace(
                    self._state,
                    phase=LiveVoicePhase.ERROR,
                    error_code="WS_TRANSPORT_ERROR",
                    error_message=str(err) or "WebSocket transport failure",
                )
            )

        self._unsubs.extend(
            [
                self._ws.on_message(self.handle_server_message),
                self._ws.on_audio_frame(self.handle_server_message),
                self._ws.on_error(_on_ws_error),
                self._ws.on_state_change(_on_ws_state),
            ]
        )

    def handle_server_message(self, msg: WsServerMessage) -> None:
        if isinstance(msg, WsLiveStartedMessage):
            self._stopping = False
            default_transport = "binary" if self._prefer_binary else "json_base64"
            eff_transport = msg.audio_transport or default_transport
            use_binary = eff_transport == "binary"
            self._update_state(
                replace(
                    self._state,
                    phase=LiveVoicePhase.LISTENING,
                    live_id=msg.live_id,
                    run_id=msg.run_id,
                    live_architecture=msg.live_architecture,
                    audio_transport=eff_transport,
                    error_code=None,
                    error_message=None,
                )
            )
            try:
                res = self._audio.start_capture(msg.live_id, use_binary)
                if inspect.isawaitable(res):
                    asyncio.create_task(self._await_capture(msg.live_id, res))
            except Exception as exc:
                self._handle_capture_failure(msg.live_id, exc)
        elif isinstance(msg, WsLiveAudioFrameMessage):
            if msg.pcm_bytes:
                self._update_state(replace(self._state, phase=LiveVoicePhase.SPEAKING))
                self._audio.enqueue_playback(msg.pcm_bytes, msg.sample_rate_hz)
        elif isinstance(msg, WsLiveAguiEventMessage):
            self._handle_agui_event(msg.event)
        elif isinstance(msg, WsLiveErrorMessage):
            self._audio.stop_capture()
            self._audio.flush_playback()
            self._update_state(
                replace(
                    self._state,
                    phase=LiveVoicePhase.ERROR,
                    error_code=msg.code,
                    error_message=msg.message,
                )
            )
        elif isinstance(msg, WsLiveStoppedMessage):
            self._audio.stop_capture()
            self._update_state(
                replace(
                    self._state,
                    phase=LiveVoicePhase.STOPPED,
                    metrics=msg.metrics if msg.metrics is not None else self._state.metrics,
                    active_tool_name=None,
                )
            )

    async def _await_capture(self, live_id: str, aw: Awaitable[Any]) -> None:
        try:
            await aw
        except Exception as exc:
            self._handle_capture_failure(live_id, exc)

    def _handle_capture_failure(self, live_id: str, exc: Exception) -> None:
        try:
            asyncio.get_running_loop().create_task(self._ws.live_stop(live_id))
        except RuntimeError:
            pass
        self._audio.stop_capture()
        self._audio.flush_playback()
        code = "AUDIO_PERMISSION_DENIED" if isinstance(exc, PermissionError) else "AUDIO_CAPTURE_ERROR"
        self._update_state(
            replace(
                self._state,
                phase=LiveVoicePhase.ERROR,
                error_code=code,
                error_message=str(exc) or "Failed to start audio capture",
            )
        )

    def _handle_agui_event(self, event: AguiEvent) -> None:
        if isinstance(event, ToolCallStartEvent):
            self._update_state(
                replace(
                    self._state,
                    phase=LiveVoicePhase.TOOL_RUNNING,
                    active_tool_name=event.tool_call_name,
                )
            )
            return
        if isinstance(event, ToolCallEndEvent):
            next_phase = (
                LiveVoicePhase.LISTENING
                if self._state.phase == LiveVoicePhase.TOOL_RUNNING
                else self._state.phase
            )
            self._update_state(
                replace(self._state, phase=next_phase, active_tool_name=None)
            )
            return
        if not isinstance(event, CustomEvent):
            return
        payload = event.value if isinstance(event.value, dict) else {}

        if event.name == "adk_live_audio":
            b64 = payload.get("data_base64")
            if isinstance(b64, str) and b64:
                pcm = base64.b64decode(b64)
                rate = _parse_sample_rate_hz(payload.get("mime_type"), 24_000)
                self._update_state(replace(self._state, phase=LiveVoicePhase.SPEAKING))
                self._audio.enqueue_playback(pcm, rate)
        elif event.name == "adk_live_interrupted":
            self._audio.flush_playback()
            caps = list(self._state.captions)
            if caps and caps[-1].speaker == "assistant" and not caps[-1].is_final:
                caps[-1] = replace(caps[-1], is_final=True)
            self._update_state(
                replace(
                    self._state,
                    phase=LiveVoicePhase.LISTENING,
                    active_tool_name=None,
                    interaction_status=None,
                    captions=caps,
                )
            )
        elif event.name == "adk_live_interaction_status":
            status = payload.get("interaction_status")
            status_str = status if isinstance(status, str) else None
            next_phase = (
                LiveVoicePhase.LISTENING
                if status_str == "IDLE" and self._state.phase == LiveVoicePhase.SPEAKING
                else self._state.phase
            )
            self._update_state(
                replace(self._state, interaction_status=status_str, phase=next_phase)
            )
        elif event.name == "adk_live_turn_complete":
            still_working = self._state.interaction_status == "IN_PROGRESS"
            reason = payload.get("turn_complete_reason")
            reason_str = reason if isinstance(reason, str) and reason else self._state.last_turn_complete_reason
            self._update_state(
                replace(
                    self._state,
                    phase=self._state.phase if still_working else LiveVoicePhase.LISTENING,
                    active_tool_name=self._state.active_tool_name if still_working else None,
                    interaction_status=self._state.interaction_status if still_working else None,
                    last_turn_complete_reason=reason_str,
                )
            )
        elif event.name == "adk_live_usage":
            self._update_state(replace(self._state, last_usage=dict(payload)))
        elif event.name == "adk_live_video":
            self._update_state(replace(self._state, last_video_frame=dict(payload)))
        elif event.name == "adk_live_session_resumption":
            handle = payload.get("new_handle") or payload.get("newHandle")
            if isinstance(handle, str) and handle:
                self._update_state(replace(self._state, resumption_handle=handle))
        elif event.name == "adk_live_go_away":
            self._update_state(replace(self._state, go_away_warning=True))
        elif event.name == "adk_live_error":
            code = str(payload.get("error_code") or "ADK_LIVE_ERROR")
            msg_text = str(payload.get("error_message") or "Live model error")
            is_fatal = code.upper() in _FATAL_LIVE_ADK_ERROR_CODES
            if is_fatal:
                self._audio.stop_capture()
                self._audio.flush_playback()
            self._update_state(
                replace(
                    self._state,
                    phase=LiveVoicePhase.ERROR if is_fatal else self._state.phase,
                    error_code=code,
                    error_message=msg_text,
                )
            )
        elif event.name == "adk_live_input_transcription":
            self._apply_caption("user", payload)
        elif event.name == "adk_live_output_transcription":
            self._apply_caption("assistant", payload)

    def _apply_caption(self, speaker: str, payload: dict[str, Any]) -> None:
        text = payload.get("text")
        if not isinstance(text, str) or not text:
            return
        is_final = bool(
            payload["is_final"] if "is_final" in payload else payload.get("finished", False)
        )
        update_mode = str(payload.get("update_mode") or "append")
        caps = list(self._state.captions)
        if caps and caps[-1].speaker == speaker and not caps[-1].is_final:
            merged = text if update_mode == "replace" else caps[-1].text + text
            caps[-1] = LiveCaptionEntry(speaker=speaker, text=merged, is_final=is_final)
        else:
            caps.append(LiveCaptionEntry(speaker=speaker, text=text, is_final=is_final))
        self._update_state(replace(self._state, captions=caps))

    async def send_text(self, text: str) -> None:
        if self._state.live_id:
            await self._ws.live_input_text(self._state.live_id, text)

    async def send_image_frame(self, jpeg_bytes: bytes, mime_type: str = "image/jpeg") -> None:
        if self._state.live_id:
            await self._ws.live_input_image_frame(self._state.live_id, jpeg_bytes, mime_type=mime_type)

    async def update_state(self, state_delta: JsonObject) -> None:
        if self._state.live_id:
            await self._ws.live_input_state_delta(self._state.live_id, state_delta)

    async def start_speaking(self) -> None:
        if self._state.live_id:
            await self._ws.live_signal(self._state.live_id, activity_start=True)

    async def stop_speaking(self) -> None:
        if self._state.live_id:
            await self._ws.live_signal(self._state.live_id, activity_end=True)

    def set_muted(self, muted: bool) -> None:
        self._audio.set_muted(muted)
        self._update_state(replace(self._state, is_muted=muted))

    def toggle_mute(self) -> bool:
        next_val = not self._state.is_muted
        self.set_muted(next_val)
        return next_val

    def set_audio_route(self, route: LiveAudioRoute) -> None:
        self._audio.set_audio_route(route)
        self._update_state(replace(self._state, active_audio_route=route))

    def barge_in(self) -> None:
        self._audio.barge_in()
        self._update_state(replace(self._state, phase=LiveVoicePhase.LISTENING))

    async def stop(self) -> None:
        self._stopping = True
        lid = self._state.live_id
        self._audio.stop_capture()
        self._audio.flush_playback()
        sent = await self._ws.live_stop(lid) if lid else False
        if not lid or not sent:
            self._update_state(
                replace(self._state, phase=LiveVoicePhase.STOPPED, active_tool_name=None)
            )

    async def close(self) -> None:
        await self.stop()
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        self._observing = False
        self._audio.close()
        await self._ws.close()

    @staticmethod
    def merge_resumption_handle(
        run_config: Optional[JsonObject],
        resumption_handle: Optional[str],
    ) -> Optional[JsonObject]:
        handle = resumption_handle.strip() if resumption_handle and resumption_handle.strip() else None
        if not handle:
            return run_config
        existing_resumption = (
            run_config.get("session_resumption")
            if isinstance(run_config, dict) and isinstance(run_config.get("session_resumption"), dict)
            else None
        )
        if existing_resumption is not None:
            merged_resumption = (
                dict(existing_resumption)
                if "handle" in existing_resumption
                else {**existing_resumption, "handle": handle}
            )
        else:
            merged_resumption = {"handle": handle}
        return {**(run_config or {}), "session_resumption": merged_resumption}
