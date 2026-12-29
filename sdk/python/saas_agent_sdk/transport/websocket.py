"""Bidirectional WebSocket client and binary raw PCM16 frame codec matching `ws.py`."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from dataclasses import dataclass
from enum import Enum
import json
import struct
from typing import Any, Optional, Union

from saas_agent_sdk.errors import SaasAgentNetworkError, SaasAgentProtocolError
from saas_agent_sdk.protocol.agui import AguiEvent, AguiEventParser, JsonObject, RunAgentInput
from saas_agent_sdk.transport.http_client import SaasAgentHttpClient


class WsConnectionState(str, Enum):
    DISCONNECTED = "DISCONNECTED"
    CONNECTING = "CONNECTING"
    CONNECTED = "CONNECTED"
    CLOSED = "CLOSED"


@dataclass(frozen=True)
class WsRunCreatedMessage:
    run_id: str
    conversation_id: str
    status: str
    type: str = "run_created"


@dataclass(frozen=True)
class WsAguiEventMessage:
    run_id: str
    seq: int
    event: AguiEvent
    type: str = "agui_event"


@dataclass(frozen=True)
class WsRunStatusMessage:
    run_id: str
    status: str
    type: str = "run_status"


@dataclass(frozen=True)
class WsLiveStartedMessage:
    live_id: str
    run_id: str
    conversation_id: str
    live_architecture: Optional[str] = None
    audio_transport: Optional[str] = None
    type: str = "live_started"


@dataclass(frozen=True)
class WsLiveAguiEventMessage:
    live_id: str
    run_id: str
    seq: int
    event: AguiEvent
    ephemeral: bool = False
    type: str = "live_agui_event"


@dataclass(frozen=True)
class WsLiveAudioFrameMessage:
    live_id: str
    sample_rate_hz: int
    pcm_bytes: bytes
    type: str = "live_audio_frame"


@dataclass(frozen=True)
class WsLiveStoppedMessage:
    live_id: str
    metrics: Optional[JsonObject] = None
    type: str = "live_stopped"


@dataclass(frozen=True)
class WsLiveErrorMessage:
    live_id: str
    code: str
    message: str
    run_id: Optional[str] = None
    type: str = "live_error"


@dataclass(frozen=True)
class WsUnknownMessage:
    raw_type: str
    raw: JsonObject
    type: str = "unknown"


WsServerMessage = Union[
    WsRunCreatedMessage,
    WsAguiEventMessage,
    WsRunStatusMessage,
    WsLiveStartedMessage,
    WsLiveAguiEventMessage,
    WsLiveAudioFrameMessage,
    WsLiveStoppedMessage,
    WsLiveErrorMessage,
    WsUnknownMessage,
]


@dataclass(frozen=True)
class DecodedLiveAudioFrame:
    kind: int
    sample_rate_hz: int
    live_id: str
    pcm_bytes: bytes


class LiveAudioBinaryFrame:
    """8-byte big-endian header + UTF-8 live_id + raw PCM16 binary frame codec.

    Layout: `[version:1B=1][kind:1B][sample_rate_hz:4B][live_id_len:2B][live_id][pcm]`
    """

    VERSION = 1
    KIND_CLIENT_AUDIO = 1
    KIND_AGENT_AUDIO = 2
    HEADER_BYTES = 8

    @classmethod
    def encode(
        cls,
        *,
        kind: int,
        sample_rate_hz: int,
        live_id: str,
        pcm_bytes: bytes,
    ) -> bytes:
        live_id_bytes = live_id.encode("utf-8")
        if len(live_id_bytes) > 65535:
            raise ValueError("live_id exceeds uint16 length limit")
        if sample_rate_hz <= 0:
            raise ValueError("sample_rate_hz must be positive")
        header = struct.pack("!BBIH", cls.VERSION, kind, int(sample_rate_hz), len(live_id_bytes))
        return header + live_id_bytes + pcm_bytes

    @classmethod
    def decode(cls, data: bytes) -> DecodedLiveAudioFrame:
        if len(data) < cls.HEADER_BYTES:
            raise ValueError("Binary live audio frame shorter than 8-byte header")
        version, kind, sample_rate_hz, live_id_len = struct.unpack("!BBIH", data[: cls.HEADER_BYTES])
        if version != cls.VERSION:
            raise ValueError(f"Unsupported binary live audio frame version: {version}")
        if kind not in (cls.KIND_CLIENT_AUDIO, cls.KIND_AGENT_AUDIO):
            raise ValueError(f"Unsupported binary live audio frame kind: {kind}")
        if sample_rate_hz <= 0:
            raise ValueError(f"Invalid sample_rate_hz: {sample_rate_hz}")
        if len(data) < cls.HEADER_BYTES + live_id_len:
            raise ValueError("Binary live audio frame truncated inside live_id")
        start = cls.HEADER_BYTES
        end = start + live_id_len
        live_id = data[start:end].decode("utf-8")
        pcm_bytes = data[end:]
        return DecodedLiveAudioFrame(
            kind=kind,
            sample_rate_hz=sample_rate_hz,
            live_id=live_id,
            pcm_bytes=pcm_bytes,
        )


def _to_ws_url(http_url: str) -> str:
    if http_url.startswith("https://"):
        return "wss://" + http_url[len("https://") :]
    if http_url.startswith("http://"):
        return "ws://" + http_url[len("http://") :]
    return http_url


def _as_dict(val: Any) -> Optional[JsonObject]:
    return val if isinstance(val, dict) else None


def _as_str(val: Any) -> Optional[str]:
    return val if isinstance(val, str) else None


class ConversationWebSocketClient:
    """WebSocket client authenticating via single-use ticket (`Sec-WebSocket-Protocol`)."""

    def __init__(
        self,
        http_client: SaasAgentHttpClient,
        conversation_id: str,
        *,
        ws_connect: Optional[Callable[..., Any]] = None,
    ) -> None:
        self._http = http_client
        self.conversation_id = conversation_id
        self._ws_connect = ws_connect
        self._ws: Any = None
        self._reader_task: Optional[asyncio.Task[None]] = None
        self._state = WsConnectionState.DISCONNECTED
        self._msg_listeners: list[Callable[[WsServerMessage], Any]] = []
        self._audio_listeners: list[Callable[[WsLiveAudioFrameMessage], Any]] = []
        self._error_listeners: list[Callable[[Exception], Any]] = []
        self._state_listeners: list[Callable[[WsConnectionState], Any]] = []
        self._queue: asyncio.Queue[Optional[WsServerMessage]] = asyncio.Queue()

    @property
    def connection_state(self) -> WsConnectionState:
        return self._state

    def _set_state(self, new_state: WsConnectionState) -> None:
        if self._state == new_state:
            return
        self._state = new_state
        for listener in list(self._state_listeners):
            listener(new_state)

    def on_message(self, callback: Callable[[WsServerMessage], Any]) -> Callable[[], None]:
        self._msg_listeners.append(callback)
        return lambda: self._msg_listeners.remove(callback) if callback in self._msg_listeners else None

    def on_audio_frame(
        self, callback: Callable[[WsLiveAudioFrameMessage], Any]
    ) -> Callable[[], None]:
        self._audio_listeners.append(callback)
        return lambda: self._audio_listeners.remove(callback) if callback in self._audio_listeners else None

    def on_error(self, callback: Callable[[Exception], Any]) -> Callable[[], None]:
        self._error_listeners.append(callback)
        return lambda: self._error_listeners.remove(callback) if callback in self._error_listeners else None

    def on_state_change(self, callback: Callable[[WsConnectionState], Any]) -> Callable[[], None]:
        self._state_listeners.append(callback)
        return lambda: self._state_listeners.remove(callback) if callback in self._state_listeners else None

    async def connect(self) -> None:
        if self._state == WsConnectionState.CONNECTED:
            return
        self._set_state(WsConnectionState.CONNECTING)
        try:
            ticket_resp = await self._http.post_json("/v1/auth/ws-ticket", {})
            ticket = str(ticket_resp["ticket"])
            ws_url = _to_ws_url(f"{self._http.base_url}/v1/ws/conversations/{self.conversation_id}")
            connector = self._ws_connect
            if connector is None:
                import websockets

                connector = websockets.connect
            self._ws = await connector(ws_url, subprotocols=[f"ticket.{ticket}"])
            self._set_state(WsConnectionState.CONNECTED)
            self._reader_task = asyncio.create_task(self._read_loop())
        except Exception as exc:
            self._set_state(WsConnectionState.DISCONNECTED)
            raise SaasAgentNetworkError(f"WebSocket connection failed: {exc}") from exc

    async def _read_loop(self) -> None:
        ws = self._ws
        if ws is None:
            return
        try:
            async for raw in ws:
                if isinstance(raw, str):
                    try:
                        msg = self.parse_server_message(raw)
                    except Exception as exc:
                        self._emit_error(SaasAgentProtocolError(f"Invalid WS message: {exc}"))
                        continue
                    self._queue.put_nowait(msg)
                    for cb in list(self._msg_listeners):
                        cb(msg)
                elif isinstance(raw, (bytes, bytearray, memoryview)):
                    try:
                        frame_msg = self.parse_binary_message(bytes(raw))
                    except Exception as exc:
                        self._emit_error(SaasAgentProtocolError(f"Invalid WS binary frame: {exc}"))
                        continue
                    self._queue.put_nowait(frame_msg)
                    if isinstance(frame_msg, WsLiveAudioFrameMessage):
                        for cb in list(self._audio_listeners):
                            cb(frame_msg)
                    else:
                        for cb in list(self._msg_listeners):
                            cb(frame_msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._emit_error(SaasAgentNetworkError(f"WebSocket transport error: {exc}"))
        finally:
            self._ws = None
            self._queue.put_nowait(None)
            if self._state != WsConnectionState.CLOSED:
                self._set_state(WsConnectionState.CLOSED)

    def _emit_error(self, err: Exception) -> None:
        for cb in list(self._error_listeners):
            cb(err)

    async def iter_messages(self) -> AsyncIterator[WsServerMessage]:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            yield item

    async def send_json(self, payload: JsonObject) -> bool:
        ws = self._ws
        if ws is None or self._state != WsConnectionState.CONNECTED:
            return False
        await ws.send(json.dumps(payload, ensure_ascii=False))
        return True

    async def send_bytes(self, payload: bytes) -> bool:
        ws = self._ws
        if ws is None or self._state != WsConnectionState.CONNECTED:
            return False
        await ws.send(payload)
        return True

    async def start_run(
        self,
        *,
        message: Optional[str] = None,
        agui_input: Optional[RunAgentInput] = None,
        auto_resume_on_crash: bool = False,
        after_seq: int = 0,
    ) -> bool:
        payload: JsonObject = {
            "action": "start_run",
            "auto_resume_on_crash": auto_resume_on_crash,
            "after_seq": after_seq,
        }
        if message is not None:
            payload["message"] = message
        if agui_input is not None:
            payload["agui_input"] = agui_input.to_wire_dict()
        return await self.send_json(payload)

    async def subscribe_run(self, run_id: str, after_seq: int = 0) -> bool:
        return await self.send_json(
            {"action": "subscribe_run", "run_id": run_id, "after_seq": after_seq}
        )

    async def cancel_run(self, run_id: str) -> bool:
        return await self.send_json({"action": "cancel_run", "run_id": run_id})

    async def resume_run(
        self, run_id: str, *, confirmed: bool = True, payload: Optional[JsonObject] = None
    ) -> bool:
        return await self.send_json(
            {
                "action": "resume_run",
                "run_id": run_id,
                "confirmed": confirmed,
                "payload": payload or {},
            }
        )

    async def live_start(
        self,
        *,
        live_id: Optional[str] = None,
        run_config: Optional[JsonObject] = None,
        audio_transport: Optional[str] = None,
    ) -> bool:
        msg: JsonObject = {"action": "live_start"}
        if live_id:
            msg["live_id"] = live_id
        if run_config:
            msg["run_config"] = run_config
        if audio_transport:
            msg["audio_transport"] = audio_transport
        return await self.send_json(msg)

    async def live_input_binary_pcm(
        self, live_id: str, pcm_bytes: bytes, sample_rate_hz: int = 16_000
    ) -> bool:
        frame = LiveAudioBinaryFrame.encode(
            kind=LiveAudioBinaryFrame.KIND_CLIENT_AUDIO,
            sample_rate_hz=sample_rate_hz,
            live_id=live_id,
            pcm_bytes=pcm_bytes,
        )
        return await self.send_bytes(frame)

    async def live_input_realtime_bytes(
        self, live_id: str, data: bytes, mime_type: str = "audio/pcm"
    ) -> bool:
        b64 = base64.b64encode(data).decode("ascii")
        return await self.send_json(
            {
                "action": "live_input",
                "live_id": live_id,
                "mime_type": mime_type,
                "blob_base64": b64,
            }
        )

    async def live_input_text(self, live_id: str, text: str, *, partial: bool = False) -> bool:
        return await self.send_json(
            {"action": "live_input", "live_id": live_id, "text": text, "partial": partial}
        )

    async def live_input_image_frame(
        self, live_id: str, jpeg_bytes: bytes, mime_type: str = "image/jpeg"
    ) -> bool:
        return await self.live_input_realtime_bytes(live_id, jpeg_bytes, mime_type=mime_type)

    async def live_input_state_delta(self, live_id: str, state_delta: JsonObject) -> bool:
        return await self.send_json(
            {"action": "live_input", "live_id": live_id, "state_delta": state_delta}
        )

    async def live_signal(
        self,
        live_id: str,
        *,
        activity_start: bool = False,
        activity_end: bool = False,
        audio_stream_end: bool = False,
    ) -> bool:
        msg: JsonObject = {"action": "live_input", "live_id": live_id}
        if activity_start:
            msg["activity_start"] = True
        if activity_end:
            msg["activity_end"] = True
        if audio_stream_end:
            msg["audio_stream_end"] = True
        return await self.send_json(msg)

    async def live_stop(self, live_id: str) -> bool:
        return await self.send_json({"action": "live_stop", "live_id": live_id})

    async def close(self) -> None:
        ws = self._ws
        self._ws = None
        if self._reader_task is not None:
            self._reader_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._reader_task
            self._reader_task = None
        if ws is not None:
            with suppress(Exception):
                await ws.close()
        self._set_state(WsConnectionState.CLOSED)

    @staticmethod
    def parse_server_message(raw: str) -> WsServerMessage:
        obj = _as_dict(json.loads(raw)) or {}
        msg_type = _as_str(obj.get("type")) or ""
        if msg_type == "run_created":
            return WsRunCreatedMessage(
                run_id=_as_str(obj.get("run_id")) or "",
                conversation_id=_as_str(obj.get("conversation_id")) or "",
                status=_as_str(obj.get("status")) or "",
            )
        if msg_type == "agui_event":
            seq_raw = obj.get("seq")
            return WsAguiEventMessage(
                run_id=_as_str(obj.get("run_id")) or "",
                seq=int(seq_raw) if isinstance(seq_raw, (int, float)) else 0,
                event=AguiEventParser.parse(_as_dict(obj.get("event")) or {}),
            )
        if msg_type == "run_status":
            return WsRunStatusMessage(
                run_id=_as_str(obj.get("run_id")) or "",
                status=_as_str(obj.get("status")) or "",
            )
        if msg_type == "live_started":
            return WsLiveStartedMessage(
                live_id=_as_str(obj.get("live_id")) or "",
                run_id=_as_str(obj.get("run_id")) or "",
                conversation_id=_as_str(obj.get("conversation_id")) or "",
                live_architecture=_as_str(obj.get("live_architecture")),
                audio_transport=_as_str(obj.get("audio_transport")),
            )
        if msg_type == "live_agui_event":
            seq_raw = obj.get("seq")
            return WsLiveAguiEventMessage(
                live_id=_as_str(obj.get("live_id")) or "",
                run_id=_as_str(obj.get("run_id")) or "",
                seq=int(seq_raw) if isinstance(seq_raw, (int, float)) else 0,
                event=AguiEventParser.parse(_as_dict(obj.get("event")) or {}),
                ephemeral=obj.get("ephemeral") is True,
            )
        if msg_type == "live_stopped":
            return WsLiveStoppedMessage(
                live_id=_as_str(obj.get("live_id")) or "",
                metrics=_as_dict(obj.get("metrics")),
            )
        if msg_type == "live_error":
            return WsLiveErrorMessage(
                live_id=_as_str(obj.get("live_id")) or "",
                run_id=_as_str(obj.get("run_id")),
                code=_as_str(obj.get("code")) or "",
                message=_as_str(obj.get("message")) or "",
            )
        return WsUnknownMessage(raw_type=msg_type, raw=obj)

    @staticmethod
    def parse_binary_message(data: bytes) -> WsLiveAudioFrameMessage:
        decoded = LiveAudioBinaryFrame.decode(data)
        return WsLiveAudioFrameMessage(
            live_id=decoded.live_id,
            sample_rate_hz=decoded.sample_rate_hz,
            pcm_bytes=decoded.pcm_bytes,
        )
