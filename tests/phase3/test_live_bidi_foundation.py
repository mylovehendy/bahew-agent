"""Phase 3 Tests: ADK Live BIDI Foundation, CascadeLive, Hot/Cold Split & Guardrails."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncGenerator, AsyncIterator
import time
from types import SimpleNamespace
from typing import Any
import uuid

from google.adk.live import (
    AgentSpokenOutput,
    AudioChunk,
    CascadeLive,
    EgressEvent,
    GeminiSTT,
    GeminiTTS,
    LiveEgress,
)
from google.genai import types
import pytest
from starlette.testclient import TestClient

from saas_agent.agent_runtime.agent_spec import (
    LiveConfigSpec,
    collect_agent_provider_targets,
    validate_agent_config_payload,
)
from saas_agent.agent_runtime.model_router import (
    RegexRedactingLiveEgress,
    resolve_adk_model,
)
from saas_agent.agent_runtime.runner_adapter import _extract_adk_supplemental_agui_events
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError
from saas_agent.domain.models import AgentModel
from saas_agent.main import create_app


def test_live_config_spec_validation_and_provider_target_collection() -> None:
    """Validate LiveConfigSpec rules, typo interception, regex check, and BYOK target collection."""
    s2s = LiveConfigSpec.model_validate({"mode": "speech_to_speech"})
    assert s2s.mode == "speech_to_speech"
    assert s2s.stt is None and s2s.tts is None

    cascade = LiveConfigSpec.model_validate({"mode": "cascade"})
    assert cascade.stt is not None and cascade.stt.provider == "gemini"
    assert cascade.tts is not None and cascade.tts.provider == "gemini"

    with pytest.raises(DomainError, match="live_config"):
        validate_agent_config_payload(config={"live_config": {"mode": "cascade"}})

    with pytest.raises(DomainError, match="only allowed when live.mode == 'cascade'"):
        validate_agent_config_payload(
            config={
                "live": {
                    "mode": "speech_to_speech",
                    "stt": {"provider": "gemini"},
                }
            }
        )

    with pytest.raises(DomainError, match="Invalid regex"):
        validate_agent_config_payload(
            config={
                "live": {
                    "mode": "cascade",
                    "tts": {"provider": "mock", "redact_patterns": ["[unclosed"]},
                }
            }
        )

    agent_stub = AgentModel(
        app_id=uuid.uuid4(),
        slug="cascade-byok-agent",
        name="Cascade BYOK",
        model_provider="openai_native",
        model_name="gpt-5",
        config={
            "live": {
                "mode": "cascade",
                "stt": {"provider": "elevenlabs", "model": "scribe_v2_realtime"},
                "tts": {"provider": "gemini", "model": "gemini-3.8-flash-lite-tts"},
            }
        },
    )
    targets = collect_agent_provider_targets(agent_stub)
    assert ("openai_native", "gpt-5") in targets
    assert ("elevenlabs", "scribe_v2_realtime") in targets
    assert ("gemini", "gemini-3.8-flash-lite-tts") in targets


@pytest.mark.asyncio
async def test_cascade_model_resolution_byok_isolation_and_pre_tts_redaction() -> None:
    """Verify CascadeLive resolution, strict BYOK isolation, prod mock rejection, and delta redaction."""
    dev_settings = Settings(
        database_url="postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/saasagent_test",
        redis_url="redis://127.0.0.1:6379/1",
        allow_mock_model_fallback=True,
    )
    model = resolve_adk_model(
        model_provider="openai_native",
        model_name="gpt-5",
        api_key="sk-openai-primary-secret",
        provider_credentials={
            ("gemini", None): ("AIza-isolated-gemini-key", None),
        },
        live_config={
            "mode": "cascade",
            "stt": {"provider": "gemini"},
            "tts": {
                "provider": "gemini",
                "voice": "Aoede",
                "redact_patterns": [r"sk-[A-Za-z0-9]+"],
            },
        },
        settings=dev_settings,
    )
    assert isinstance(model, CascadeLive)
    assert isinstance(model.stt, GeminiSTT)
    assert isinstance(model.tts, RegexRedactingLiveEgress)
    assert isinstance(model.tts._tts, GeminiTTS)
    assert model.stt._llm.client_kwargs["api_key"] == "AIza-isolated-gemini-key"
    assert model.tts._tts._llm.client_kwargs["api_key"] == "AIza-isolated-gemini-key"

    prod_settings = Settings(
        environment="production",
        jwt_secret_key="x" * 40,
        master_encryption_key="y" * 40,
        database_url="postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/saasagent_test",
        redis_url="redis://127.0.0.1:6379/1",
    )
    with pytest.raises(DomainError, match="prohibited in production"):
        resolve_adk_model(
            model_provider="openai_native",
            model_name="gpt-5",
            api_key="sk-openai-primary-secret",
            live_config={
                "mode": "cascade",
                "stt": {"provider": "mock"},
                "tts": {"provider": "mock"},
            },
            settings=prod_settings,
        )

    # Verify RegexRedactingLiveEgress redacts patterns split across streamed LLM deltas
    captured_texts: list[str] = []

    class _CaptureTTS(LiveEgress):
        async def __call__(
            self, text: AsyncIterator[str], *, cancel: asyncio.Event
        ) -> AsyncGenerator[EgressEvent, None]:
            del cancel
            buf = ""
            async for delta in text:
                buf += delta
            captured_texts.append(buf)
            yield AudioChunk(
                blob=types.Blob(mime_type="audio/pcm;rate=24000", data=b"\x00\x01" * 16)
            )
            yield AgentSpokenOutput(text=buf)

    redactor = RegexRedactingLiveEgress(
        _CaptureTTS(),
        [r"sk-[A-Za-z0-9]+"],
        replacement="[MASKED]",
    )

    async def _split_deltas() -> AsyncIterator[str]:
        for chunk in ("Here is your key sk-", "secret999.", " Done!"):
            yield chunk

    events = [evt async for evt in redactor(_split_deltas(), cancel=asyncio.Event())]
    assert captured_texts == ["Here is your key [MASKED]. Done!"]
    assert any(isinstance(e, AgentSpokenOutput) and "[MASKED]" in e.text for e in events)


def test_unified_transcription_semantics_across_speech_to_speech_and_cascade() -> None:
    """Verify `is_final`, `update_mode`, and `live_architecture` across both Live architectures."""
    partial_evt = SimpleNamespace(
        partial=True,
        author="voice_bot",
        input_transcription={"text": "Hello", "finished": False},
        output_transcription={"text": "Hi ", "finished": False},
        actions=None,
        content=None,
    )
    s2s_events = {
        e.name: e.value
        for e in _extract_adk_supplemental_agui_events(
            partial_evt,
            include_live_events=True,
            live_architecture="speech_to_speech",
        )
    }
    assert s2s_events["adk_live_input_transcription"]["is_final"] is False
    assert s2s_events["adk_live_input_transcription"]["update_mode"] == "append"
    assert s2s_events["adk_live_input_transcription"]["live_architecture"] == "speech_to_speech"
    assert s2s_events["adk_live_output_transcription"]["update_mode"] == "append"

    cascade_partial = {
        e.name: e.value
        for e in _extract_adk_supplemental_agui_events(
            partial_evt,
            include_live_events=True,
            live_architecture="cascade",
        )
    }
    assert cascade_partial["adk_live_input_transcription"]["is_final"] is False
    assert cascade_partial["adk_live_input_transcription"]["update_mode"] == "replace"
    assert cascade_partial["adk_live_input_transcription"]["live_architecture"] == "cascade"
    assert cascade_partial["adk_live_output_transcription"]["update_mode"] == "append"

    final_evt = SimpleNamespace(
        partial=False,
        author="voice_bot",
        input_transcription={"text": "Hello world", "finished": True},
        output_transcription={"text": "Hi there.", "finished": True},
        actions=None,
        content=None,
    )
    cascade_final = {
        e.name: e.value
        for e in _extract_adk_supplemental_agui_events(
            final_evt,
            include_live_events=True,
            live_architecture="cascade",
        )
    }
    assert cascade_final["adk_live_input_transcription"]["is_final"] is True
    assert cascade_final["adk_live_input_transcription"]["update_mode"] == "replace"
    assert cascade_final["adk_live_output_transcription"]["is_final"] is True
    assert cascade_final["adk_live_output_transcription"]["update_mode"] == "replace"


def test_cascade_live_dual_mode_text_and_voice_and_hot_cold_split(
    test_settings: Settings,
) -> None:
    """Verify one CascadeLive Agent serves both HTTP text Runs and WS voice Runs with hot/cold DB split."""
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None

    app = create_app(test_settings)
    with TestClient(
        app,
        headers={"X-Platform-Admin-Key": test_settings.platform_admin_api_key or ""},
    ) as sync_client:
        boot = sync_client.post(
            "/v1/apps",
            json={
                "slug": f"cascade-dual-{uuid.uuid4().hex[:8]}",
                "name": "Cascade Dual App",
            },
        ).json()
        headers = {"Authorization": f"Bearer {boot['access_token']}"}
        agent = sync_client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "cascade-dual-agent",
                "name": "Cascade Dual Agent",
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
        assert agent["config"]["live"]["mode"] == "cascade"

        # 1. Text mode (run_async)
        text_conv = sync_client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"], "title": "Text Mode Conv"},
        ).json()
        text_run = sync_client.post(
            f"/v1/conversations/{text_conv['id']}/runs",
            headers=headers,
            json={"message": "Hello cascade text"},
        ).json()
        for _ in range(50):
            r = sync_client.get(f"/v1/runs/{text_run['id']}", headers=headers).json()
            if r["status"] == "completed":
                break
            time.sleep(0.05)
        assert r["status"] == "completed"
        text_hist = sync_client.get(
            f"/v1/runs/{text_run['id']}/events/history", headers=headers
        ).json()
        text_output = "".join(
            ev["payload"].get("delta", "")
            for ev in text_hist
            if ev["payload"].get("type") == "TEXT_MESSAGE_CONTENT"
        )
        assert "Processed: Hello cascade text" in text_output

        # 2. Voice mode (run_live over WebSocket)
        voice_conv = sync_client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"], "title": "Voice Mode Conv"},
        ).json()
        with sync_client.websocket_connect(
            f"/v1/ws/conversations/{voice_conv['id']}?token={boot['access_token']}"
        ) as ws:
            ws.send_json({"action": "live_start", "live_id": "live_cascade_1"})
            started = ws.receive_json()
            assert started["type"] == "live_started"
            assert started["live_architecture"] == "cascade"
            live_run_id = started["run_id"]

            audio_b64 = base64.b64encode(b"MOCK_SPEECH:Hello cascade voice").decode("ascii")
            ws.send_json(
                {
                    "action": "live_input",
                    "live_id": "live_cascade_1",
                    "mime_type": "audio/pcm;rate=16000",
                    "blob_base64": audio_b64,
                }
            )
            ws.send_json(
                {
                    "action": "live_input",
                    "live_id": "live_cascade_1",
                    "activity_end": True,
                }
            )

            frames: list[dict[str, Any]] = []
            for _ in range(30):
                frame = ws.receive_json()
                frames.append(frame)
                if (
                    frame.get("type") == "live_agui_event"
                    and frame["event"].get("type") == "CUSTOM"
                    and frame["event"].get("name") == "adk_live_turn_complete"
                ):
                    break

            ws.send_json({"action": "live_stop", "live_id": "live_cascade_1"})
            stopped = None
            for _ in range(10):
                msg = ws.receive_json()
                if msg.get("type") == "live_stopped":
                    stopped = msg
                    break
            assert stopped is not None
            assert stopped["metrics"]["live_architecture"] == "cascade"
            assert stopped["metrics"]["audio_in_bytes"] > 0
            assert stopped["metrics"]["audio_out_bytes"] > 0
            assert stopped["metrics"]["audio_out_chunks"] >= 1

        # Verify WS frames had ephemeral audio & interim caption, and persistent final frames
        ws_live_events = [f for f in frames if f.get("type") == "live_agui_event"]
        audio_frames = [
            f for f in ws_live_events if f["event"].get("name") == "adk_live_audio"
        ]
        assert len(audio_frames) >= 1
        assert all(f["ephemeral"] is True and f["seq"] == 0 for f in audio_frames)

        interim_inputs = [
            f
            for f in ws_live_events
            if f["event"].get("name") == "adk_live_input_transcription"
            and f["event"].get("value", {}).get("is_final") is False
        ]
        assert len(interim_inputs) >= 1
        assert all(f["ephemeral"] is True and f["seq"] == 0 for f in interim_inputs)
        assert all(
            f["event"]["value"]["update_mode"] == "replace" for f in interim_inputs
        )

        final_outputs = [
            f
            for f in ws_live_events
            if f["event"].get("name") == "adk_live_output_transcription"
            and f["event"].get("value", {}).get("is_final") is True
        ]
        assert len(final_outputs) >= 1
        assert final_outputs[0]["ephemeral"] is False
        assert final_outputs[0]["seq"] > 0
        assert "Hello cascade voice" in final_outputs[0]["event"]["value"]["text"]

        # Verify PostgreSQL event history contains ZERO audio chunks or interim captions
        for _ in range(40):
            live_run = sync_client.get(f"/v1/runs/{live_run_id}", headers=headers).json()
            if live_run["status"] == "completed":
                break
            time.sleep(0.05)
        assert live_run["status"] == "completed"

        db_hist = sync_client.get(
            f"/v1/runs/{live_run_id}/events/history", headers=headers
        ).json()
        db_custom_names = [
            item["payload"].get("name")
            for item in db_hist
            if item["payload"].get("type") == "CUSTOM"
        ]
        assert "adk_live_audio" not in db_custom_names
        assert "adk_live_turn_complete" in db_custom_names
        assert "adk_live_input_transcription" in db_custom_names
        assert "adk_live_output_transcription" in db_custom_names
        for item in db_hist:
            if (
                item["payload"].get("type") == "CUSTOM"
                and item["payload"].get("name")
                in ("adk_live_input_transcription", "adk_live_output_transcription")
            ):
                assert item["payload"]["value"]["is_final"] is True


def test_live_concurrency_quotas_idle_timeout_and_external_cancel(
    test_settings: Settings,
) -> None:
    """Verify per-user live concurrency quota, idle timeout watchdog, and external cancel via heartbeat."""
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None

    fast_settings = test_settings.model_copy(
        update={
            "live_max_concurrent_per_user": 1,
            "run_heartbeat_interval_seconds": 1,
            "run_lease_ttl_seconds": 5,
        }
    )
    app = create_app(fast_settings)
    with TestClient(
        app,
        headers={"X-Platform-Admin-Key": fast_settings.platform_admin_api_key or ""},
    ) as sync_client:
        boot = sync_client.post(
            "/v1/apps",
            json={
                "slug": f"live-guard-{uuid.uuid4().hex[:8]}",
                "name": "Live Guard App",
            },
        ).json()
        headers = {"Authorization": f"Bearer {boot['access_token']}"}
        agent = sync_client.post(
            "/v1/agents",
            headers=headers,
            json={"slug": "live-guard-agent", "name": "Live Guard Agent"},
        ).json()
        conv = sync_client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"]},
        ).json()

        # 1. Concurrency quota + external cancel via POST /v1/runs/{id}/cancel
        with sync_client.websocket_connect(
            f"/v1/ws/conversations/{conv['id']}?token={boot['access_token']}"
        ) as ws:
            ws.send_json({"action": "live_start", "live_id": "live_slot_1"})
            started = ws.receive_json()
            assert started["type"] == "live_started"
            run_id_1 = started["run_id"]

            ws.send_json({"action": "live_start", "live_id": "live_slot_2"})
            err = None
            for _ in range(10):
                frame = ws.receive_json()
                if frame.get("type") == "live_error":
                    err = frame
                    break
            assert err is not None
            assert err["live_id"] == "live_slot_2"
            assert err["code"] == "QUOTA_EXCEEDED"
            assert err["run_id"] is None

            cancel_resp = sync_client.post(
                f"/v1/runs/{run_id_1}/cancel", headers=headers
            )
            assert cancel_resp.status_code == 200

            for _ in range(40):
                r1 = sync_client.get(f"/v1/runs/{run_id_1}", headers=headers).json()
                if r1["status"] == "cancelled":
                    break
                time.sleep(0.1)
            assert r1["status"] == "cancelled"

        # 2. Idle timeout watchdog
        idle_agent = sync_client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "live-idle-agent",
                "name": "Live Idle Agent",
                "config": {"live": {"mode": "speech_to_speech", "idle_timeout_seconds": 0.35}},
            },
        ).json()
        idle_conv = sync_client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": idle_agent["id"]},
        ).json()
        with sync_client.websocket_connect(
            f"/v1/ws/conversations/{idle_conv['id']}?token={boot['access_token']}"
        ) as ws:
            ws.send_json({"action": "live_start", "live_id": "live_idle_1"})
            started_idle = ws.receive_json()
            assert started_idle["type"] == "live_started"
            idle_run_id = started_idle["run_id"]

            timeout_msg = None
            for _ in range(20):
                frame = ws.receive_json()
                if frame.get("type") == "live_error":
                    timeout_msg = frame
                    break
            assert timeout_msg is not None
            assert timeout_msg["code"] == "LIVE_IDLE_TIMEOUT"

        for _ in range(40):
            r_idle = sync_client.get(f"/v1/runs/{idle_run_id}", headers=headers).json()
            if r_idle["status"] == "cancelled":
                break
            time.sleep(0.05)
        assert r_idle["status"] == "cancelled"
