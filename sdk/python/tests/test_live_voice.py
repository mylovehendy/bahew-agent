"""Unit tests for Python SDK WebSocket ticket auth, binary PCM frame codec, and LiveVoiceSessionController."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys

import httpx
import pytest

_SDK_PY = str(Path(__file__).resolve().parents[1])
if _SDK_PY not in sys.path:
    sys.path.insert(0, _SDK_PY)

from saas_agent_sdk import (  # noqa: E402
    LiveAudioBinaryFrame,
    LiveAudioRoute,
    LiveVoicePhase,
    LiveVoiceSessionController,
    SaasAgentAsyncClient,
)


class _FakeAudioEngine:
    def __init__(self) -> None:
        self.started: list[tuple[str, bool]] = []
        self.played: list[tuple[bytes, int]] = []
        self.flushed = 0
        self.stopped = 0
        self.muted = False
        self.route = LiveAudioRoute.SPEAKER

    def start_capture(self, live_id: str, use_binary_transport: bool = True) -> None:
        self.started.append((live_id, use_binary_transport))

    def enqueue_playback(self, pcm16_bytes: bytes, sample_rate_hz: int = 24_000) -> None:
        self.played.append((pcm16_bytes, sample_rate_hz))

    def flush_playback(self) -> None:
        self.flushed += 1

    def stop_capture(self) -> None:
        self.stopped += 1

    def barge_in(self) -> None:
        self.flushed += 1

    def set_muted(self, muted: bool) -> None:
        self.muted = muted

    def set_audio_route(self, route: LiveAudioRoute) -> None:
        self.route = route

    def close(self) -> None:
        pass


class _FakeWebSocket:
    def __init__(self) -> None:
        self.sent: list[object] = []
        self._incoming: asyncio.Queue[object] = asyncio.Queue()
        self.closed = False

    async def send(self, data: object) -> None:
        self.sent.append(data)

    async def close(self) -> None:
        self.closed = True
        await self._incoming.put(None)

    def push(self, data: object) -> None:
        self._incoming.put_nowait(data)

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self._incoming.get()
        if item is None:
            raise StopAsyncIteration
        return item


def test_binary_audio_frame_roundtrip_and_layout() -> None:
    pcm = b"\x01\x02\x03\x04\x05\x06"
    encoded = LiveAudioBinaryFrame.encode(
        kind=LiveAudioBinaryFrame.KIND_CLIENT_AUDIO,
        sample_rate_hz=16_000,
        live_id="live-abc",
        pcm_bytes=pcm,
    )
    # Exact 8-byte header: version=1, kind=1, rate=16000 (0x00003E80), len=8 (0x0008)
    assert encoded[:8] == bytes([1, 1, 0, 0, 0x3E, 0x80, 0, 8])
    decoded = LiveAudioBinaryFrame.decode(encoded)
    assert decoded.kind == LiveAudioBinaryFrame.KIND_CLIENT_AUDIO
    assert decoded.sample_rate_hz == 16_000
    assert decoded.live_id == "live-abc"
    assert decoded.pcm_bytes == pcm


@pytest.mark.asyncio
async def test_live_voice_controller_lifecycle_captions_resumption_and_barge_in() -> None:
    fake_ws = _FakeWebSocket()
    captured_subprotocols: list[list[str]] = []

    async def ws_connect(_url: str, *, subprotocols=None):
        captured_subprotocols.append(list(subprotocols or []))
        return fake_ws

    async def http_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/auth/ws-ticket":
            return httpx.Response(200, json={"ticket": "wst_secret_123", "expires_in": 60})
        return httpx.Response(404)

    audio = _FakeAudioEngine()
    async with SaasAgentAsyncClient(
        "http://test.local",
        token="jwt",
        transport=httpx.MockTransport(http_handler),
        ws_connect=ws_connect,
    ) as client:
        ws = client.open_websocket("conv-1")
        ctrl = LiveVoiceSessionController(ws_client=ws, audio_engine=audio, prefer_binary_audio=True)
        await ctrl.start(resumption_handle="h-init")
        assert captured_subprotocols == [["ticket.wst_secret_123"]]
        start_msg = json.loads(str(fake_ws.sent[0]))
        assert start_msg["action"] == "live_start"
        assert start_msg["audio_transport"] == "binary"
        assert start_msg["run_config"]["session_resumption"]["handle"] == "h-init"

        fake_ws.push(
            json.dumps(
                {
                    "type": "live_started",
                    "live_id": "live-1",
                    "run_id": "r-1",
                    "conversation_id": "conv-1",
                    "live_architecture": "cascade",
                    "audio_transport": "binary",
                }
            )
        )
        fake_ws.push(
            LiveAudioBinaryFrame.encode(
                kind=LiveAudioBinaryFrame.KIND_AGENT_AUDIO,
                sample_rate_hz=24_000,
                live_id="live-1",
                pcm_bytes=b"\x00\x01\x02\x03",
            )
        )
        fake_ws.push(
            json.dumps(
                {
                    "type": "live_agui_event",
                    "live_id": "live-1",
                    "run_id": "r-1",
                    "seq": 2,
                    "ephemeral": True,
                    "event": {
                        "type": "CUSTOM",
                        "name": "adk_live_output_transcription",
                        "value": {"text": "Hel", "is_final": False, "update_mode": "append"},
                    },
                }
            )
        )
        fake_ws.push(
            json.dumps(
                {
                    "type": "live_agui_event",
                    "live_id": "live-1",
                    "run_id": "r-1",
                    "seq": 3,
                    "ephemeral": False,
                    "event": {
                        "type": "CUSTOM",
                        "name": "adk_live_output_transcription",
                        "value": {"text": "Hello!", "is_final": True, "update_mode": "replace"},
                    },
                }
            )
        )
        fake_ws.push(
            json.dumps(
                {
                    "type": "live_agui_event",
                    "live_id": "live-1",
                    "run_id": "r-1",
                    "seq": 4,
                    "event": {
                        "type": "CUSTOM",
                        "name": "adk_live_session_resumption",
                        "value": {"new_handle": "h-next"},
                    },
                }
            )
        )
        fake_ws.push(
            json.dumps(
                {
                    "type": "live_agui_event",
                    "live_id": "live-1",
                    "run_id": "r-1",
                    "seq": 5,
                    "event": {"type": "CUSTOM", "name": "adk_live_interrupted"},
                }
            )
        )
        await asyncio.sleep(0.05)

        assert audio.started == [("live-1", True)]
        assert audio.played == [(b"\x00\x01\x02\x03", 24_000)]
        assert audio.flushed == 1
        assert ctrl.state.phase == LiveVoicePhase.LISTENING
        assert ctrl.state.resumption_handle == "h-next"
        assert len(ctrl.state.captions) == 1
        assert ctrl.state.captions[0].text == "Hello!"
        assert ctrl.state.captions[0].is_final is True

        assert ctrl.toggle_mute() is True
        ctrl.set_audio_route(LiveAudioRoute.BLUETOOTH)
        assert ctrl.state.active_audio_route == LiveAudioRoute.BLUETOOTH

        fake_ws.push(
            json.dumps(
                {
                    "type": "live_agui_event",
                    "live_id": "live-1",
                    "run_id": "r-1",
                    "seq": 6,
                    "ephemeral": False,
                    "event": {
                        "type": "CUSTOM",
                        "name": "adk_live_turn_complete",
                        "value": {
                            "turn_complete": True,
                            "turn_complete_reason": "RESPONSE_REJECTED",
                        },
                    },
                }
            )
        )
        fake_ws.push(
            json.dumps(
                {
                    "type": "live_agui_event",
                    "live_id": "live-1",
                    "run_id": "r-1",
                    "seq": 7,
                    "ephemeral": True,
                    "event": {
                        "type": "CUSTOM",
                        "name": "adk_live_usage",
                        "value": {"prompt_tokens": 120, "output_tokens": 45, "total_tokens": 165},
                    },
                }
            )
        )
        fake_ws.push(
            json.dumps(
                {
                    "type": "live_agui_event",
                    "live_id": "live-1",
                    "run_id": "r-1",
                    "seq": 8,
                    "ephemeral": True,
                    "event": {
                        "type": "CUSTOM",
                        "name": "adk_live_video",
                        "value": {"mime_type": "video/mp4", "data_base64": "AAAA"},
                    },
                }
            )
        )
        await asyncio.sleep(0.05)
        assert ctrl.state.last_turn_complete_reason == "RESPONSE_REJECTED"
        assert ctrl.state.last_usage is not None
        assert ctrl.state.last_usage["total_tokens"] == 165
        assert ctrl.state.last_video_frame is not None
        assert ctrl.state.last_video_frame["mime_type"] == "video/mp4"

        await ctrl.close()
        assert fake_ws.closed is True
