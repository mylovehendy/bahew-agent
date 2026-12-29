"""Verification tests covering all 13 Live & Voice Agents audit fixes."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncGenerator, AsyncIterator
import json
import struct
import time
from typing import Any
import uuid

from google.adk.agents import Agent, LiveRequestQueue
from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.invocation_context import InvocationContext
from google.adk.agents.run_config import RunConfig as ADKRunConfig, StreamingMode
from google.adk.events.event import Event as ADKEvent
from google.adk.live import CascadeLive, IngressEvent, LiveEgress, LiveIngress, UserTurnFinished, AudioChunk, AgentSpokenOutput
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
import httpx
import pytest
from starlette.testclient import TestClient

from saas_agent.agent_runtime.agent_spec import LiveConfigSpec, validate_agent_config_payload
from saas_agent.agent_runtime.builtin_tools import (
    BUILTIN_TOOL_REGISTRY,
    apply_live_tool_options,
    get_current_time,
    register_streaming_tool,
    resolve_builtin_tools,
    unregister_streaming_tool,
)
from saas_agent.agent_runtime.callbacks import resolve_agent_callbacks
from saas_agent.agent_runtime.eval_optimizer import evaluate_agent_with_local_eval_service
from saas_agent.agent_runtime.model_router import (
    DeterministicMockLiveEgress,
    DeterministicMockLiveIngress,
    OpenAICompatibleSTT,
    resolve_adk_model,
)
from saas_agent.agent_runtime.plugins import TokenUsageTotals, bind_cascade_usage_totals
from saas_agent.agent_runtime.realtime_llm_adapter import (
    OpenAIRealtimeConnection,
    OpenAIRealtimeLlm,
)
from saas_agent.agent_runtime.runner_adapter import (
    ADKRunnerAdapter,
    _extract_adk_supplemental_agui_events,
)
from saas_agent.agent_runtime.session_adapter import AppScopedSessionAdapter
from saas_agent.api_gateway.routers.ws import (
    LIVE_BINARY_KIND_CLIENT_AUDIO,
    encode_live_audio_binary_frame,
)
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError
from saas_agent.domain.models import AgentModel
from saas_agent.main import create_app


class _FakeRealtimeSocket:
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


def test_p0_1_transcription_update_mode_replace_on_is_final() -> None:
    """Both speech_to_speech and cascade final transcriptions must emit update_mode='replace'."""
    for arch in ("speech_to_speech", "cascade"):
        partial_evt = ADKEvent(
            author="assistant",
            partial=True,
            output_transcription=types.Transcription(text="Hel", finished=False),
        )
        final_evt = ADKEvent(
            author="assistant",
            partial=False,
            output_transcription=types.Transcription(text="Hello", finished=True),
        )
        p_custom = _extract_adk_supplemental_agui_events(
            partial_evt, include_live_events=True, live_architecture=arch
        )
        f_custom = _extract_adk_supplemental_agui_events(
            final_evt, include_live_events=True, live_architecture=arch
        )
        assert p_custom[0].value["update_mode"] == "append"
        assert p_custom[0].value["is_final"] is False
        assert f_custom[0].value["update_mode"] == "replace"
        assert f_custom[0].value["is_final"] is True

        in_final = ADKEvent(
            author="user",
            partial=False,
            input_transcription=types.Transcription(text="Hi there", finished=True),
        )
        in_custom = _extract_adk_supplemental_agui_events(
            in_final, include_live_events=True, live_architecture=arch
        )
        assert in_custom[0].value["update_mode"] == "replace"


@pytest.mark.asyncio
async def test_p0_2_and_p0_3_openai_realtime_eof_and_protocol_alignment() -> None:
    """Verify OpenAIRealtimeConnection EOF clean exit, _send_content(partial), gating, image & RunConfig."""
    ws_ref: list[_FakeRealtimeSocket] = []

    async def _eof_script(msg: dict[str, Any], q: asyncio.Queue[str | None]) -> None:
        mtype = msg.get("type", "")
        if mtype == "conversation.item.create" and msg.get("item", {}).get("role") == "user":
            # Emit one message then close upstream WS cleanly to test EOF handling without deadlock.
            await q.put(json.dumps({"type": "response.created"}))
            await q.put(json.dumps({"type": "response.text.delta", "delta": "Closing cleanly"}))
            await q.put(json.dumps({"type": "response.done", "response": {"status": "completed"}}))
            await q.put(None)

    class _FakeConnectCM:
        def __init__(self, url: str, **kwargs: Any) -> None:
            del url, kwargs
            self._sock = _FakeRealtimeSocket(_eof_script)
            ws_ref.append(self._sock)

        async def __aenter__(self) -> _FakeRealtimeSocket:
            return self._sock

        async def __aexit__(self, *args: Any) -> None:
            await self._sock.close()

    llm = OpenAIRealtimeLlm(
        model="gpt-realtime",
        api_key="sk-openai-test",
        provider_flavor="openai",
        ws_connect=_FakeConnectCM,
    )
    agent = Agent(name="oa_rt", model=llm, instruction="Be concise.")
    sess_svc = InMemorySessionService()
    await sess_svc.create_session(app_name="t", user_id="u", session_id="s")
    runner = Runner(app_name="t", agent=agent, session_service=sess_svc)
    q = LiveRequestQueue()
    q.send_content(types.Content(role="user", parts=[types.Part.from_text(text="hi")]))

    # Must complete without hanging even though queue.close() is NOT called and upstream closed after 1 response.
    events: list[Any] = []
    async with asyncio.timeout(3.0):
        async for ev in runner.run_live(
            user_id="u",
            session_id="s",
            live_request_queue=q,
            run_config=ADKRunConfig(streaming_mode=StreamingMode.BIDI),
        ):
            events.append(ev)
    await runner.close()
    assert any(
        getattr(p, "text", None) == "Closing cleanly"
        for e in events
        for p in (getattr(getattr(e, "content", None), "parts", None) or ())
    )

    # Unit-test connection protocol details directly
    req = LlmRequest(
        model="gpt-realtime",
        live_connect_config=types.LiveConnectConfig(
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name="AlloyCustom")
                )
            ),
            realtime_input_config=types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(disabled=True)
            ),
            input_audio_transcription=None,
        ),
    )
    ws_direct: list[_FakeRealtimeSocket] = []

    class _DirectCM:
        def __init__(self, url: str, **kwargs: Any) -> None:
            del url, kwargs
            self._sock = _FakeRealtimeSocket(lambda _m, _q: asyncio.sleep(0))
            ws_direct.append(self._sock)

        async def __aenter__(self) -> _FakeRealtimeSocket:
            return self._sock

        async def __aexit__(self, *args: Any) -> None:
            await self._sock.close()

    conn = OpenAIRealtimeConnection(
        llm_request=req,
        model="gpt-realtime",
        api_key="sk-oa",
        provider_flavor="openai",
        ws_connect=_DirectCM,
    )
    await conn.open()
    sess_cfg = ws_direct[0].sent[0]["session"]
    assert sess_cfg["voice"] == "AlloyCustom"
    assert sess_cfg["turn_detection"] is None
    assert "input_audio_transcription" not in sess_cfg

    # 1. partial=True must NOT send response.create
    await conn._send_content(
        types.Content(role="user", parts=[types.Part.from_text(text="half sentence")]),
        partial=True,
    )
    assert ws_direct[0].sent[-1]["type"] == "conversation.item.create"

    # 2. Idle ActivityStart / speech_started must NOT emit response.cancel or interrupted
    await conn.send_realtime(types.ActivityStart())
    assert not any(s["type"] == "response.cancel" for s in ws_direct[0].sent)
    assert conn._map_server_event({"type": "input_audio_buffer.speech_started"}) == []

    # 3. Empty audio_stream_end must NOT emit input_audio_buffer.commit
    await conn.send_realtime(types.LiveClientRealtimeInput(audio_stream_end=True))
    assert not any(s["type"] == "input_audio_buffer.commit" for s in ws_direct[0].sent)

    # 4. OpenAI Realtime image blob uses conversation.item.create(input_image)
    await conn.send_realtime(types.Blob(mime_type="image/jpeg", data=b"\xff\xd8\xff"))
    last_img_msg = ws_direct[0].sent[-1]
    assert last_img_msg["type"] == "conversation.item.create"
    assert last_img_msg["item"]["content"][0]["type"] == "input_image"

    # 5. Benign upstream errors are swallowed cleanly
    assert (
        conn._map_server_event(
            {"type": "error", "error": {"code": "response_cancel_not_active", "message": "none"}}
        )
        == []
    )
    await conn.close()


@pytest.mark.asyncio
async def test_p0_5_openai_compatible_stt_rms_vad_open_mic() -> None:
    """OpenAICompatibleSTT must detect speech and flush on trailing silence in continuous streaming."""
    stt_calls: list[bytes] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        stt_calls.append(request.content)
        return httpx.Response(200, json={"text": "Open mic works"})

    loud_frame = struct.pack("<h", 8000) * 1600  # 100ms @ 16kHz loud tone
    quiet_frame = struct.pack("<h", 0) * 1600  # 100ms @ 16kHz silence

    async def _continuous_mic() -> AsyncIterator[types.Blob]:
        # Generator does NOT end before silence triggers flush!
        yield types.Blob(mime_type="audio/pcm;rate=16000", data=loud_frame)
        yield types.Blob(mime_type="audio/pcm;rate=16000", data=quiet_frame)
        yield types.Blob(mime_type="audio/pcm;rate=16000", data=quiet_frame)
        await asyncio.sleep(0.2)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        stt = OpenAICompatibleSTT(
            api_key="sk-test",
            silence_duration_ms=150,
            vad_energy_threshold=0.05,
            http_client=client,
        )
        seen: list[IngressEvent] = []
        async for ev in stt(_continuous_mic()):
            seen.append(ev)
            if isinstance(ev, UserTurnFinished):
                break

    assert len(stt_calls) == 1
    assert isinstance(seen[-1], UserTurnFinished)
    assert seen[-1].text == "Open mic works"


@pytest.mark.asyncio
async def test_p1_6_cascade_live_token_metering(test_settings: Settings) -> None:
    """CascadeLive reasoning tokens must be captured via _MeteredCascadeReasoningLlm + bind_cascade_usage_totals."""

    class _FakeTextLlm(BaseLlm):
        model: str = "fake-cascade-text"

        async def generate_content_async(
            self, llm_request: LlmRequest, stream: bool = False
        ) -> AsyncGenerator[LlmResponse, None]:
            del llm_request, stream
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part.from_text(text="Cascade reply")]),
                partial=False,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=15,
                    candidates_token_count=7,
                    total_token_count=22,
                ),
            )

    cascade = resolve_adk_model(
        model_provider="mock",
        model_name="mock-text",
        live_config={
            "mode": "cascade",
            "stt": {"provider": "mock"},
            "tts": {"provider": "mock"},
        },
        settings=test_settings,
    )
    assert isinstance(cascade, CascadeLive)
    # Swap inner reasoning LLM cleanly to simulate real text model returning usage_metadata
    cascade._llm._inner = _FakeTextLlm()  # type: ignore[attr-defined]

    agent = Agent(name="cascade_metered", model=cascade, instruction="hi")
    sess_svc = InMemorySessionService()
    await sess_svc.create_session(app_name="c", user_id="u", session_id="s")
    runner = Runner(app_name="c", agent=agent, session_service=sess_svc)
    q = LiveRequestQueue()
    q.send_content(types.Content(role="user", parts=[types.Part.from_text(text="hello")]))

    totals = TokenUsageTotals()
    with bind_cascade_usage_totals(totals):
        async for ev in runner.run_live(
            user_id="u",
            session_id="s",
            live_request_queue=q,
            run_config=ADKRunConfig(streaming_mode=StreamingMode.BIDI),
        ):
            if getattr(ev, "turn_complete", False):
                q.close()
                break
    await runner.close()
    assert totals.prompt_tokens == 15
    assert totals.completion_tokens == 7
    assert totals.total_tokens == 22


def test_p1_9_and_p1_10_live_guardrails_and_tools(test_settings: Settings) -> None:
    """Verify Live output_transcription guardrails and non-blocking / streaming tool support."""
    # 1. Live Guardrails
    cbs = resolve_agent_callbacks(
        {
            "after_model_callback": [
                {"type": "pii_redact"},
                {"type": "guardrail_blocklist", "blocked_terms": ["secretword"], "rejection_message": "Blocked speech."},
            ]
        }
    )
    pii_fn, block_fn = cbs["after_model_callback"]
    dummy_ctx: Any = None

    pii_resp = pii_fn(
        dummy_ctx,
        LlmResponse(output_transcription=types.Transcription(text="Call me at alice@example.com", finished=False)),
    )
    assert pii_resp is not None
    assert "[REDACTED_EMAIL]" in pii_resp.content.parts[0].text

    blk_resp = block_fn(
        dummy_ctx,
        LlmResponse(output_transcription=types.Transcription(text="Here is secretword info", finished=False)),
    )
    assert blk_resp is not None
    assert blk_resp.content.parts[0].text == "Blocked speech."

    # 2. Streaming tools & non-blocking tool_options
    async def _sample_stream(q: str) -> AsyncGenerator[str, None]:
        yield f"chunk:{q}"

    assert "stop_streaming" in BUILTIN_TOOL_REGISTRY
    register_streaming_tool("test_live_stream_tool", _sample_stream)
    try:
        resolved = resolve_builtin_tools(["stop_streaming", "test_live_stream_tool"])
        assert len(resolved) == 2

        live_spec = LiveConfigSpec.model_validate(
            {
                "mode": "speech_to_speech",
                "tool_options": {
                    "*": {"behavior": "NON_BLOCKING"},
                    "get_current_time": {
                        "behavior": "NON_BLOCKING",
                        "response_scheduling": "WHEN_IDLE",
                    },
                },
            }
        )
        orig_tools = resolve_builtin_tools(["get_current_time", "stop_streaming"])
        updated = apply_live_tool_options(orig_tools, live_spec.tool_options)
        assert updated[0].behavior == types.Behavior.NON_BLOCKING
        assert updated[0].response_scheduling == types.FunctionResponseScheduling.WHEN_IDLE
        assert updated[1].behavior == types.Behavior.NON_BLOCKING
        # Global registry function remains untouched
        assert not hasattr(get_current_time, "behavior")
    finally:
        unregister_streaming_tool("test_live_stream_tool")


def test_p1_7_and_p2_12_run_config_and_workflow_validation(test_settings: Settings) -> None:
    """Verify RunConfig live fields, null transcription disable, and Live Workflow rejection rules."""
    adapter = ADKRunnerAdapter(
        session_adapter=AppScopedSessionAdapter(settings=test_settings),
        settings=test_settings,
    )
    fake_agent = AgentModel(
        app_id=uuid.uuid4(),
        slug="live-cfg-agent",
        name="Live Cfg Agent",
        model_provider="mock",
        model_name="mock-live",
        system_instruction="hi",
        template_type="llm_assistant",
        config={},
    )
    rc = adapter._build_adk_run_config(
        fake_agent,
        streaming_mode=StreamingMode.BIDI,
        overrides={
            "input_audio_transcription": None,
            "output_audio_transcription": False,
            "session_resumption": False,
            "history_config": {"initial_history_in_client_content": True},
        },
    )
    assert rc.input_audio_transcription is None
    assert rc.output_audio_transcription is None
    assert rc.session_resumption is None
    assert rc.history_config is not None
    assert rc.history_config.initial_history_in_client_content is True

    # Workflow validation
    parallel_agent = AgentModel(
        app_id=uuid.uuid4(),
        slug="par-wf",
        name="Par WF",
        model_provider="mock",
        model_name="mock-model",
        system_instruction="hi",
        template_type="parallel_workflow",
        config={},
    )
    with pytest.raises(DomainError, match="not supported in Live BIDI"):
        adapter._validate_live_agent_tree(parallel_agent, Agent(name="stub"))

    # Nested workflow cascade architecture resolution
    nested_wf = AgentModel(
        app_id=uuid.uuid4(),
        slug="nested-wf",
        name="Nested WF",
        model_provider="mock",
        model_name="mock-model",
        system_instruction="hi",
        template_type="graph_workflow",
        config={
            "workflow": {
                "nodes": [
                    {
                        "name": "voice_step",
                        "mode": "task",
                        "live": {"mode": "cascade", "stt": {"provider": "mock"}, "tts": {"provider": "mock"}},
                    }
                ],
                "edges": [{"from": "START", "to": "voice_step"}],
            }
        },
    )
    assert adapter.resolve_live_architecture(nested_wf) == "cascade"
    built_wf = adapter._build_adk_agent_tree_uncached(nested_wf, include_agui_toolset=False)
    adapter._validate_live_agent_tree(nested_wf, built_wf)
    assert adapter._detect_tree_live_architecture(built_wf) == "cascade"

    # Silent-only graph_workflow must be rejected for Live BIDI
    silent_wf = AgentModel(
        app_id=uuid.uuid4(),
        slug="silent-wf",
        name="Silent WF",
        model_provider="mock",
        model_name="mock-model",
        system_instruction="hi",
        template_type="graph_workflow",
        config={
            "workflow": {
                "nodes": [{"name": "step_a", "mode": "single_turn"}],
                "edges": [{"from": "START", "to": "step_a"}],
            }
        },
    )
    built_silent = adapter._build_adk_agent_tree_uncached(silent_wf, include_agui_toolset=False)
    with pytest.raises(DomainError, match="mode='task' or mode='chat'"):
        adapter._validate_live_agent_tree(silent_wf, built_silent)


def test_p0_4_transient_live_errors_and_ws_hardening(test_settings: Settings) -> None:
    """Verify WS error guards, backpressure, max duration, state_delta, and transient live error non-poisoning."""
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit = False
    test_settings.live_max_binary_frame_bytes = 2048
    test_settings.live_max_input_queue_size = 16
    test_settings.allowed_scoped_state_keys = ["user:topic"]
    app = create_app(settings=test_settings)

    with TestClient(app) as client:
        app_resp = client.post(
            "/v1/apps",
            headers={"X-Platform-Admin-Key": test_settings.platform_admin_api_key or ""},
            json={"name": "LiveAuditApp", "slug": f"live-audit-{uuid.uuid4().hex[:8]}"},
        )
        assert app_resp.status_code in (200, 201), app_resp.text
        app_res = app_resp.json()
        headers = {"Authorization": f"Bearer {app_res['access_token']}"}

        agent_resp = client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "live-audit-agent",
                "name": "Live Audit Agent",
                "model_provider": "mock",
                "model_name": "mock-live",
                "config": {
                    "live": {
                        "mode": "speech_to_speech",
                        "idle_timeout_seconds": 30.0,
                        "max_session_duration_seconds": 0.4,
                    }
                },
            },
        )
        assert agent_resp.status_code in (200, 201), agent_resp.text
        agent = agent_resp.json()
        conv = client.post("/v1/conversations", headers=headers, json={"agent_id": agent["id"]}).json()

        with client.websocket_connect(
            f"/v1/ws/conversations/{conv['id']}?token={app_res['access_token']}"
        ) as ws:
            # 1. Malformed JSON does not kill connection
            ws.send_text("{not valid json")
            err_json = ws.receive_json()
            assert err_json["code"] == "INVALID_WS_MESSAGE"

            # 2. Unknown live_id on live_input returns LIVE_SESSION_NOT_FOUND
            ws.send_json({"action": "live_input", "live_id": "missing_id", "text": "hi"})
            err_missing = ws.receive_json()
            assert err_missing["code"] == "LIVE_SESSION_NOT_FOUND"

            # 3. Start session
            ws.send_json({"action": "live_start", "live_id": "audit_live_1"})
            started = ws.receive_json()
            assert started["type"] == "live_started"
            run_id = started["run_id"]

            # 4. Oversized binary frame rejected cleanly
            oversized = encode_live_audio_binary_frame(
                kind=LIVE_BINARY_KIND_CLIENT_AUDIO,
                sample_rate_hz=16000,
                live_id="audit_live_1",
                pcm_bytes=b"\x01\x02" * 2000,
            )
            ws.send_bytes(oversized)
            err_large = ws.receive_json()
            assert err_large["code"] == "LIVE_FRAME_TOO_LARGE"

            # 5. Invalid base64 returns INVALID_BASE64
            ws.send_json(
                {
                    "action": "live_input",
                    "live_id": "audit_live_1",
                    "blob_base64": "!!!not-base64!!!",
                    "mime_type": "image/jpeg",
                }
            )
            err_b64 = ws.receive_json()
            assert err_b64["code"] == "INVALID_BASE64"

            # 6. state_delta accepted without error
            ws.send_json(
                {
                    "action": "live_input",
                    "live_id": "audit_live_1",
                    "state_delta": {"user:topic": "finance", "system:hack": "blocked"},
                }
            )

            # 7. Max session duration watchdog fires LIVE_MAX_DURATION_EXCEEDED even if active
            max_dur_err = None
            for _ in range(30):
                frame = ws.receive_json()
                if frame.get("type") == "live_error" and frame.get("code") == "LIVE_MAX_DURATION_EXCEEDED":
                    max_dur_err = frame
                    break
            assert max_dur_err is not None

        for _ in range(30):
            r_info = client.get(f"/v1/runs/{run_id}", headers=headers).json()
            if r_info["status"] == "cancelled":
                break
            time.sleep(0.05)
        assert r_info["status"] == "cancelled"
        assert r_info["error_code"] == "RUN_CANCELLED"
        assert "max duration exceeded" in (r_info.get("error_message") or "").lower()


@pytest.mark.asyncio
async def test_p2_live_voice_evaluation_routing(
    monkeypatch: pytest.MonkeyPatch, test_settings: Settings
) -> None:
    """Verify evaluate_agent_with_local_eval_service routes live_model_config to _generate_inferences_from_root_agent_live."""
    from google.adk.evaluation.eval_case import IntermediateData, Invocation
    from google.adk.evaluation.evaluation_generator import EvaluationGenerator

    captured: dict[str, Any] = {}

    async def _fake_live_infer(**kwargs: Any) -> list[Invocation]:
        captured.update(kwargs)
        return [
            Invocation(
                invocation_id="live_inv_1",
                user_content=types.Content(role="user", parts=[types.Part.from_text(text="hi")]),
                final_response=types.Content(role="model", parts=[types.Part.from_text(text="hello")]),
                intermediate_data=IntermediateData(tool_uses=[]),
            )
        ]

    monkeypatch.setattr(
        EvaluationGenerator,
        "_generate_inferences_from_root_agent_live",
        staticmethod(_fake_live_infer),
    )

    adapter = ADKRunnerAdapter(
        session_adapter=AppScopedSessionAdapter(settings=test_settings),
        settings=test_settings,
    )
    agent_model = AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug="eval-live-agent",
        name="Eval Live Agent",
        model_provider="mock",
        model_name="mock-live",
        system_instruction="Be helpful.",
        template_type="llm_assistant",
        config={},
    )
    res = await evaluate_agent_with_local_eval_service(
        runner_adapter=adapter,
        agent=agent_model,
        app_id=agent_model.app_id,
        user_id=uuid.uuid4(),
        eval_set_id="live_eval_1",
        cases=[{"eval_id": "c1", "user_query": "hi", "expected_response": "hello"}],
        live_model_config={"timeout_seconds": 120},
    )
    assert captured["live_timeout_seconds"] == 120
    assert res["cases"][0]["invocations"][0]["actual_response"] == "hello"


@pytest.mark.asyncio
async def test_p0_4_transient_live_error_does_not_poison_terminal_status(
    test_settings: Settings,
) -> None:
    """Transient Live errors (`UNAVAILABLE`, `CASCADE_TURN_FAILED`) must NOT turn normal completion into RUN_ERROR."""
    from ag_ui.core import EventType
    from google.adk.apps import App

    async def _fake_run_live() -> AsyncGenerator[ADKEvent, None]:
        yield ADKEvent(
            author="voice_agent",
            error_code="UNAVAILABLE",
            error_message="Transient blip",
            partial=False,
        )
        yield ADKEvent(
            author="voice_agent",
            partial=False,
            output_transcription=types.Transcription(text="Recovered ok", finished=True),
            turn_complete=True,
        )

    adapter = ADKRunnerAdapter(
        session_adapter=AppScopedSessionAdapter(settings=test_settings),
        settings=test_settings,
    )
    adapter.close_runner = lambda *_a, **_kw: asyncio.sleep(0)  # type: ignore[method-assign]
    dummy_app = App(name="test_app", root_agent=Agent(name="voice_agent", model="mock"))

    emitted: list[Any] = []
    async for evt in adapter._stream_runner_with_translator(
        adk_app=dummy_app,
        guarded_session_service=InMemorySessionService(),  # type: ignore[arg-type]
        adk_events_coro=lambda _r: _fake_run_live(),
        business_thread_id="t1",
        run_id="r1",
        include_live_events=True,
        emit_state_snapshots=False,
    ):
        emitted.append(evt)

    types_emitted = [e.type for e in emitted]
    assert EventType.RUN_ERROR not in types_emitted
    assert types_emitted[-1] == EventType.RUN_FINISHED
