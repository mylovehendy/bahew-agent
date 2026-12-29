"""Phase 2 Tests: OpenAI/Qwen Realtime Adapter, OpenAI-Compatible Cascade STT/TTS, Pluggable Registry & WS Binary PCM."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncGenerator, AsyncIterator
import io
import json
from typing import Any
import uuid
import wave

from google.adk.agents import Agent
from google.adk.agents.live_request_queue import LiveRequestQueue
from google.adk.agents.run_config import RunConfig as ADKRunConfig, StreamingMode
from google.adk.live import (
    AgentSpokenOutput,
    AudioChunk,
    CascadeLive,
    EgressEvent,
    IngressEvent,
    LiveEgress,
    LiveIngress,
    UserSpeechStarted,
    UserTurnFinished,
)
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
import httpx
import pytest
from starlette.testclient import TestClient

from saas_agent.agent_runtime.agent_spec import (
    LiveConfigSpec,
    validate_agent_config_payload,
)
from saas_agent.agent_runtime.model_router import (
    OpenAICompatibleSTT,
    OpenAICompatibleTTS,
    register_live_stt_provider,
    register_live_tts_provider,
    resolve_adk_model,
    unregister_live_stt_provider,
    unregister_live_tts_provider,
)
from saas_agent.agent_runtime.realtime_llm_adapter import (
    OpenAIRealtimeConnection,
    OpenAIRealtimeLlm,
    build_realtime_ws_url,
)
from saas_agent.api_gateway.routers.ws import (
    LIVE_BINARY_KIND_AGENT_AUDIO,
    LIVE_BINARY_KIND_CLIENT_AUDIO,
    decode_live_audio_binary_frame,
    encode_live_audio_binary_frame,
)
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError
from saas_agent.main import create_app


class _FakeRealtimeSocket:
    """In-memory mock WebSocket simulating DashScope/OpenAI Realtime server."""

    def __init__(self, script_fn: Any) -> None:
        self.sent: list[dict[str, Any]] = []
        self._incoming: asyncio.Queue[str | None] = asyncio.Queue()
        self._script_fn = script_fn
        self.closed = False

    async def send(self, raw: str) -> None:
        msg = json.loads(raw)
        self.sent.append(msg)
        await self._script_fn(msg, self._incoming)

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            await self._incoming.put(None)

    def __aiter__(self) -> "_FakeRealtimeSocket":
        return self

    async def __anext__(self) -> str:
        item = await self._incoming.get()
        if item is None:
            raise StopAsyncIteration
        return item


@pytest.mark.asyncio
async def test_openai_and_qwen_realtime_url_and_constraints() -> None:
    """Verify URL normalization, model routing, and DashScope tools+enable_search guard."""
    assert (
        build_realtime_ws_url(
            provider_flavor="dashscope", model="qwen3.8-omni-flash-realtime"
        )
        == "wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model=qwen3.8-omni-flash-realtime"
    )
    assert (
        build_realtime_ws_url(
            provider_flavor="openai",
            model="gpt-realtime",
            api_base="https://proxy.example.com/v1",
        )
        == "wss://proxy.example.com/v1/realtime?model=gpt-realtime"
    )

    dev_settings = Settings(
        database_url="postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/saasagent_test",
        redis_url="redis://127.0.0.1:6379/1",
        allow_mock_model_fallback=False,
    )
    qwen_llm = resolve_adk_model(
        model_provider="qwen-realtime",
        model_name="qwen3.8-omni-flash-realtime",
        api_key="sk-dashscope-test",
        model_config={"voice": "Tina", "workspace_id": "ws-123"},
        settings=dev_settings,
    )
    assert isinstance(qwen_llm, OpenAIRealtimeLlm)
    assert qwen_llm.provider_flavor == "dashscope"
    assert qwen_llm.voice == "Tina"
    assert qwen_llm.workspace_id == "ws-123"

    openai_rt = resolve_adk_model(
        model_provider="openai-realtime",
        model_name="gpt-realtime",
        api_key="sk-openai-test",
        settings=dev_settings,
    )
    assert isinstance(openai_rt, OpenAIRealtimeLlm)
    assert openai_rt.provider_flavor == "openai"

    with pytest.raises(DomainError, match="requires live execution"):
        async for _ in qwen_llm.generate_content_async(
            types.Content(role="user", parts=[types.Part.from_text(text="hi")])  # type: ignore[arg-type]
        ):
            pass

    # DashScope forbids enable_search=True combined with function tools
    from google.adk.models.llm_request import LlmRequest

    req = LlmRequest(
        model="qwen3.8-omni-flash-realtime",
        config=types.GenerateContentConfig(
            tools=[
                types.Tool(
                    function_declarations=[
                        types.FunctionDeclaration(
                            name="ping",
                            description="Ping",
                            parameters=types.Schema(type=types.Type.OBJECT),
                        )
                    ]
                )
            ]
        ),
    )
    conn = OpenAIRealtimeConnection(
        llm_request=req,
        model="qwen3.8-omni-flash-realtime",
        api_key="sk-dashscope-test",
        provider_flavor="dashscope",
        enable_search=True,
    )
    with pytest.raises(DomainError, match="enable_search"):
        await conn.open()


@pytest.mark.asyncio
async def test_qwen_realtime_end_to_end_audio_barge_in_and_adk_tool_execution() -> None:
    """Drive `Runner.run_live()` with `OpenAIRealtimeLlm`, verifying audio, image, barge-in & tools."""
    captured_headers: dict[str, str] = {}
    captured_url: list[str] = []
    sent_types: list[str] = []
    ws_ref: list[_FakeRealtimeSocket] = []

    async def _script(msg: dict[str, Any], q: asyncio.Queue[str | None]) -> None:
        mtype = msg.get("type", "")
        sent_types.append(mtype)
        if mtype == "input_audio_buffer.commit":
            await q.put(json.dumps({"type": "response.created"}))
            await q.put(json.dumps({"type": "input_audio_buffer.speech_started"}))
            await q.put(
                json.dumps(
                    {
                        "type": "conversation.item.input_audio_transcription.completed",
                        "transcript": "Check weather in Hangzhou",
                    }
                )
            )
            await q.put(
                json.dumps(
                    {
                        "type": "response.function_call_arguments.done",
                        "call_id": "call_weather_1",
                        "name": "get_weather",
                        "arguments": json.dumps({"city": "Hangzhou"}),
                    }
                )
            )
        elif (
            mtype == "conversation.item.create"
            and msg.get("item", {}).get("type") == "function_call_output"
        ):
            # Triggered after ADK runs get_weather and feeds function_response back
            pass
        elif mtype == "response.create" and any(
            s.get("item", {}).get("type") == "function_call_output"
            for s in ws_ref[0].sent
        ):
            pcm = base64.b64encode(b"\x01\x02" * 32).decode("ascii")
            await q.put(
                json.dumps({"type": "response.output_audio.delta", "delta": pcm})
            )
            await q.put(
                json.dumps(
                    {
                        "type": "response.output_audio_transcript.done",
                        "transcript": "Hangzhou is sunny and 25 degrees.",
                    }
                )
            )
            await q.put(
                json.dumps(
                    {
                        "type": "response.done",
                        "response": {
                            "status": "completed",
                            "usage": {
                                "input_tokens": 12,
                                "output_tokens": 8,
                                "total_tokens": 20,
                            },
                        },
                    }
                )
            )

    class _FakeConnectCM:
        def __init__(self, url: str, **kwargs: Any) -> None:
            captured_url.append(url)
            captured_headers.update(kwargs.get("additional_headers") or {})
            self._sock = _FakeRealtimeSocket(_script)
            ws_ref.append(self._sock)

        async def __aenter__(self) -> _FakeRealtimeSocket:
            return self._sock

        async def __aexit__(self, *args: Any) -> None:
            await self._sock.close()

    def get_weather(city: str) -> dict[str, Any]:
        """Get current weather for a city."""
        return {"city": city, "condition": "sunny", "temp_c": 25}

    llm = OpenAIRealtimeLlm(
        model="qwen3.8-omni-flash-realtime",
        api_key="sk-dashscope-e2e",
        provider_flavor="dashscope",
        voice="Tina",
        workspace_id="ws-cn-bj",
        ws_connect=_FakeConnectCM,
    )
    agent = Agent(
        name="qwen_voice_agent",
        model=llm,
        instruction="You are a concise voice assistant.",
        tools=[get_weather],
    )
    session_service = InMemorySessionService()
    await session_service.create_session(
        app_name="test-app", user_id="u1", session_id="s1"
    )
    runner = Runner(
        app_name="test-app", agent=agent, session_service=session_service
    )
    queue = LiveRequestQueue()

    async def _drive_client() -> None:
        await asyncio.sleep(0.05)
        queue.send_realtime(
            types.Blob(mime_type="audio/pcm;rate=16000", data=b"\x00\x01" * 40)
        )
        queue.send_realtime(
            types.Blob(mime_type="image/jpeg", data=b"\xff\xd8\xff\xd9")
        )
        queue.send_activity_end()

    driver_task = asyncio.create_task(_drive_client())
    events: list[Any] = []
    async for ev in runner.run_live(
        user_id="u1",
        session_id="s1",
        live_request_queue=queue,
        run_config=ADKRunConfig(
            streaming_mode=StreamingMode.BIDI, response_modalities=["AUDIO"]
        ),
    ):
        events.append(ev)
        if getattr(ev, "turn_complete", False) is True and any(
            getattr(e, "output_transcription", None) for e in events
        ):
            queue.close()
            break

    await driver_task
    await runner.close()

    assert captured_url[0].startswith(
        "wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model=qwen3.8-omni-flash-realtime"
    )
    assert captured_headers["Authorization"] == "Bearer sk-dashscope-e2e"
    assert captured_headers["X-DashScope-WorkSpace"] == "ws-cn-bj"

    session_upd = ws_ref[0].sent[0]
    assert session_upd["type"] == "session.update"
    assert session_upd["session"]["voice"] == "Tina"
    assert session_upd["session"]["tools"][0]["name"] == "get_weather"
    assert "input_audio_buffer.append" in sent_types
    assert "input_image_buffer.append" in sent_types
    assert any(
        s.get("type") == "conversation.item.create"
        and s.get("item", {}).get("type") == "function_call_output"
        and "sunny" in s.get("item", {}).get("output", "")
        for s in ws_ref[0].sent
    )
    assert any(getattr(e, "interrupted", None) is True for e in events)
    assert any(
        getattr(getattr(e, "output_transcription", None), "text", "")
        == "Hangzhou is sunny and 25 degrees."
        for e in events
    )
    assert any(
        getattr(p, "inline_data", None) is not None
        for e in events
        for p in (getattr(getattr(e, "content", None), "parts", None) or ())
    )


@pytest.mark.asyncio
async def test_openai_compatible_cascade_stt_tts_and_pluggable_registry() -> None:
    """Verify OpenAICompatibleSTT WAV upload, OpenAICompatibleTTS streaming, and custom registry."""
    recorded_requests: list[tuple[str, bytes]] = []

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        recorded_requests.append((request.url.path, request.content))
        if request.url.path.endswith("/audio/transcriptions"):
            assert b"RIFF" in request.content and b"WAVE" in request.content
            return httpx.Response(200, json={"text": "Hello universal speech"})
        if request.url.path.endswith("/audio/speech"):
            return httpx.Response(200, content=b"\x01\x02" * 64)
        return httpx.Response(404)

    transport = httpx.MockTransport(_mock_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        stt = OpenAICompatibleSTT(
            api_key="sk-compat",
            api_base="https://speech.example.com/v1",
            model="whisper-large-v3",
            language="en",
            http_client=client,
        )

        async def _audio_gen() -> AsyncIterator[types.Blob]:
            yield types.Blob(mime_type="audio/pcm;rate=16000", data=b"\x00\x01" * 160)

        stt_events: list[IngressEvent] = [ev async for ev in stt(_audio_gen())]
        assert isinstance(stt_events[0], UserSpeechStarted)
        assert isinstance(stt_events[1], UserTurnFinished)
        assert stt_events[1].text == "Hello universal speech"

        tts = OpenAICompatibleTTS(
            api_key="sk-compat",
            api_base="https://speech.example.com/v1",
            model="cosyvoice-v2",
            voice="longxiaochun",
            sample_rate=24000,
            http_client=client,
        )

        async def _text_gen() -> AsyncIterator[str]:
            yield "First sentence. "
            yield "Second sentence!"

        tts_events: list[EgressEvent] = [
            ev async for ev in tts(_text_gen(), cancel=asyncio.Event())
        ]
        audio_chunks = [e for e in tts_events if isinstance(e, AudioChunk)]
        spoken = [e for e in tts_events if isinstance(e, AgentSpokenOutput)]
        assert len(audio_chunks) == 2
        assert audio_chunks[0].blob.mime_type == "audio/pcm;rate=24000"
        assert [s.text for s in spoken] == ["First sentence. ", "Second sentence!"]

    # Check WAV bytes were valid
    assert any(p.endswith("/audio/transcriptions") for p, _ in recorded_requests)
    assert sum(1 for p, _ in recorded_requests if p.endswith("/audio/speech")) == 2

    # Pluggable factory registry + validation
    class _CustomSTT(LiveIngress):
        async def __call__(
            self, audio: AsyncIterator[types.Blob]
        ) -> AsyncGenerator[IngressEvent, None]:
            async for _ in audio:
                pass
            if False:
                yield UserSpeechStarted()

    class _CustomTTS(LiveEgress):
        async def __call__(
            self, text: AsyncIterator[str], *, cancel: asyncio.Event
        ) -> AsyncGenerator[EgressEvent, None]:
            del cancel
            async for _ in text:
                pass
            if False:
                yield AgentSpokenOutput(text="")

    with pytest.raises(DomainError, match="Unsupported live.stt.provider"):
        validate_agent_config_payload(
            config={
                "live": {
                    "mode": "cascade",
                    "stt": {"provider": "unknown_vendor"},
                }
            }
        )

    register_live_stt_provider("volc_custom", lambda **_: _CustomSTT())
    register_live_tts_provider("volc_custom", lambda **_: _CustomTTS())
    try:
        spec = LiveConfigSpec.model_validate(
            {
                "mode": "cascade",
                "stt": {"provider": "volc_custom"},
                "tts": {"provider": "volc_custom"},
            }
        )
        cascade_model = resolve_adk_model(
            model_provider="mock",
            model_name="mock-adk-model",
            live_config=spec,
        )
        assert isinstance(cascade_model, CascadeLive)
        assert isinstance(cascade_model.stt, _CustomSTT)
        assert isinstance(cascade_model.tts, _CustomTTS)
    finally:
        unregister_live_stt_provider("volc_custom")
        unregister_live_tts_provider("volc_custom")


def test_ws_binary_raw_pcm_transport_and_model_catalog(
    test_settings: Settings,
) -> None:
    """Verify binary frame codec, WS binary PCM uplink/downlink, error guards & /v1/models."""
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None

    raw_frame = encode_live_audio_binary_frame(
        kind=LIVE_BINARY_KIND_CLIENT_AUDIO,
        sample_rate_hz=16000,
        live_id="live_bin_roundtrip",
        pcm_bytes=b"\x01\x02\x03\x04",
    )
    kind, rate, lid, pcm = decode_live_audio_binary_frame(raw_frame)
    assert (kind, rate, lid, pcm) == (1, 16000, "live_bin_roundtrip", b"\x01\x02\x03\x04")

    app = create_app(test_settings)
    with TestClient(
        app,
        headers={"X-Platform-Admin-Key": test_settings.platform_admin_api_key or ""},
    ) as sync_client:
        boot = sync_client.post(
            "/v1/apps",
            json={
                "slug": f"ws-bin-{uuid.uuid4().hex[:8]}",
                "name": "WS Binary App",
            },
        ).json()
        headers = {"Authorization": f"Bearer {boot['access_token']}"}

        # Verify /v1/models lists openai_realtime and qwen_realtime with supports_live_bidi=True
        catalog = sync_client.get("/v1/models", headers=headers).json()
        by_prov = {p["provider"]: p for p in catalog["providers"]}
        assert by_prov["openai_realtime"]["supports_live_bidi"] is True
        assert by_prov["qwen_realtime"]["supports_live_bidi"] is True

        agent = sync_client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "ws-bin-cascade",
                "name": "WS Binary Cascade",
                "model_provider": "mock",
                "model_name": "mock-adk-model",
                "config": {
                    "live": {
                        "mode": "cascade",
                        "stt": {"provider": "mock"},
                        "tts": {"provider": "mock"},
                    }
                },
            },
        ).json()
        conv = sync_client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"]},
        ).json()

        with sync_client.websocket_connect(
            f"/v1/ws/conversations/{conv['id']}?token={boot['access_token']}"
        ) as ws:
            # Invalid audio_transport rejected cleanly without dropping WS
            ws.send_json(
                {
                    "action": "live_start",
                    "live_id": "bad_tr",
                    "audio_transport": "rtp",
                }
            )
            bad_tr = ws.receive_json()
            assert bad_tr["type"] == "live_error"
            assert bad_tr["code"] == "INVALID_AUDIO_TRANSPORT"

            # Valid binary live_start
            ws.send_json(
                {
                    "action": "live_start",
                    "live_id": "bin_live_1",
                    "audio_transport": "binary",
                }
            )
            started = ws.receive_json()
            assert started["type"] == "live_started"
            assert started["audio_transport"] == "binary"
            assert started["live_architecture"] == "cascade"
            run_id = started["run_id"]

            # Malformed binary frame returns live_error without killing live session
            ws.send_bytes(b"\x99\x01")
            bad_bin = None
            for _ in range(10):
                msg = ws.receive()
                if "text" in msg and msg["text"]:
                    parsed = json.loads(msg["text"])
                    if parsed.get("type") == "live_error":
                        bad_bin = parsed
                        break
            assert bad_bin is not None
            assert bad_bin["code"] == "INVALID_BINARY_FRAME"

            # Send binary PCM uplink carrying MOCK_SPEECH marker + activity_end
            up_frame = encode_live_audio_binary_frame(
                kind=LIVE_BINARY_KIND_CLIENT_AUDIO,
                sample_rate_hz=16000,
                live_id="bin_live_1",
                pcm_bytes=b"MOCK_SPEECH:Hello binary pcm",
            )
            ws.send_bytes(up_frame)
            ws.send_json(
                {
                    "action": "live_input",
                    "live_id": "bin_live_1",
                    "activity_end": True,
                }
            )

            binary_downlink_frames: list[tuple[int, int, str, bytes]] = []
            json_events: list[dict[str, Any]] = []
            for _ in range(30):
                raw_msg = ws.receive()
                if raw_msg.get("bytes") is not None:
                    binary_downlink_frames.append(
                        decode_live_audio_binary_frame(raw_msg["bytes"])
                    )
                elif raw_msg.get("text") is not None:
                    parsed = json.loads(raw_msg["text"])
                    json_events.append(parsed)
                    if (
                        parsed.get("type") == "live_agui_event"
                        and parsed["event"].get("type") == "CUSTOM"
                        and parsed["event"].get("name") == "adk_live_turn_complete"
                    ):
                        break

            assert len(binary_downlink_frames) >= 1
            out_kind, out_rate, out_lid, out_pcm = binary_downlink_frames[0]
            assert out_kind == LIVE_BINARY_KIND_AGENT_AUDIO
            assert out_rate == 24000
            assert out_lid == "bin_live_1"
            assert len(out_pcm) > 0
            # In binary mode, adk_live_audio is NOT duplicated as JSON Base64
            assert not any(
                e.get("type") == "live_agui_event"
                and e["event"].get("name") == "adk_live_audio"
                for e in json_events
            )

            ws.send_json({"action": "live_stop", "live_id": "bin_live_1"})
            stopped = None
            for _ in range(10):
                raw_msg = ws.receive()
                if raw_msg.get("text"):
                    parsed = json.loads(raw_msg["text"])
                    if parsed.get("type") == "live_stopped":
                        stopped = parsed
                        break
            assert stopped is not None
            assert stopped["metrics"]["audio_in_bytes"] > 0
            assert stopped["metrics"]["audio_out_bytes"] > 0
            assert stopped["metrics"]["audio_out_chunks"] >= 1

        # Verify zero adk_live_audio persisted in PostgreSQL
        hist = sync_client.get(
            f"/v1/runs/{run_id}/events/history", headers=headers
        ).json()
        assert not any(
            item["payload"].get("name") == "adk_live_audio" for item in hist
        )
        assert any(
            item["payload"].get("name") == "adk_live_output_transcription"
            for item in hist
        )
