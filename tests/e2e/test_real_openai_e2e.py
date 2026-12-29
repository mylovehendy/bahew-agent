"""Real End-to-End Tests against the deployed Docker server & real OpenAI API.

Zero mocks: connects directly to the live HTTP/SSE/WebSocket server
(default http://127.0.0.1:8080), PostgreSQL, Redis, and the configured
real OpenAI-compatible API endpoint.
"""

from __future__ import annotations

import json
import os
from typing import Any
import uuid

from ag_ui.core import Event, EventType, RunAgentInput, UserMessage
import httpx
from pydantic import TypeAdapter
import pytest
import websockets

from saas_agent.config import Settings
from tests.conftest import parse_sse_frames

_EVENT_ADAPTER: TypeAdapter[Event] = TypeAdapter(Event)

BASE_URL = os.getenv("SAAS_AGENT_E2E_BASE_URL", "http://127.0.0.1:8080").rstrip("/")
WS_BASE_URL = BASE_URL.replace("https://", "wss://").replace("http://", "ws://")


def _unique_slug(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


async def _bootstrap_tenant(client: httpx.AsyncClient, prefix: str) -> tuple[dict[str, str], dict[str, Any]]:
    slug = _unique_slug(prefix)
    cfg = Settings()
    req_headers: dict[str, str] = {}
    if cfg.platform_admin_api_key:
        req_headers["X-Platform-Admin-Key"] = cfg.platform_admin_api_key
    resp = await client.post(
        "/v1/apps",
        headers=req_headers,
        json={
            "slug": slug,
            "name": f"Real E2E {slug}",
            "admin_email": f"admin@{slug}.example.com",
            "admin_display_name": "E2E Admin",
        },
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    headers = {"Authorization": f"Bearer {data['access_token']}"}
    return headers, data


@pytest.mark.asyncio
async def test_real_docker_health_and_console() -> None:
    """Verify the deployed Docker server is healthy and serves Web Console & Metrics."""
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=15.0) as client:
        ready = await client.get("/readyz")
        assert ready.status_code == 200, ready.text
        ready_json = ready.json()
        assert ready_json["status"] == "ready"
        assert ready_json["postgresql"] is True
        assert ready_json["redis"] is True

        metrics = await client.get("/metrics")
        assert metrics.status_code == 200

        landing = await client.get("/")
        assert landing.status_code == 200
        assert "Bahew Agent" in landing.text
        assert "https://docs.bahew.com" in landing.text

        console = await client.get("/console")
        assert console.status_code == 404


@pytest.mark.asyncio
async def test_real_openai_default_agent_multiturn_and_usage() -> None:
    """Verify default custom OpenAI config works end-to-end across multi-turn SSE & usage metering."""
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=90.0) as client:
        headers, _tenant = await _bootstrap_tenant(client, "e2e-default")

        # Omit model_provider and model_name to verify server defaults from .env
        agent_resp = await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": _unique_slug("default-agent"),
                "name": "Real Default OpenAI Agent",
                "system_instruction": "You are a concise assistant. Always answer directly.",
                "enabled_tools": [],
            },
        )
        assert agent_resp.status_code == 201, agent_resp.text
        agent = agent_resp.json()
        assert agent["model_provider"] != "mock"
        assert agent["model_name"] != "mock-adk-model"

        conv_resp = await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"], "title": "Real Multi-turn Chat"},
        )
        assert conv_resp.status_code == 201, conv_resp.text
        conv = conv_resp.json()

        # Turn 1: Give the model a unique secret code to remember in this ADK Session
        secret_code = f"ORBIT-{uuid.uuid4().hex[:6].upper()}"
        sse1 = await client.post(
            f"/v1/conversations/{conv['id']}/runs?stream=true",
            headers=headers,
            json={
                "message": f"Remember this exact verification code: {secret_code}. Reply with 'SAVED {secret_code}'."
            },
        )
        assert sse1.status_code == 200, sse1.text
        frames1 = parse_sse_frames(sse1.text)
        events1 = [_EVENT_ADAPTER.validate_python(f["data"]) for f in frames1]
        assert events1[0].type == EventType.RUN_STARTED
        assert events1[-1].type == EventType.RUN_FINISHED
        text1 = "".join(
            f["data"]["delta"]
            for f in frames1
            if f["data"]["type"] == EventType.TEXT_MESSAGE_CONTENT.value
        )
        assert secret_code in text1, f"Unexpected Turn 1 reply: {text1}"

        # Turn 2: Ask the model to recall the code from the persisted PostgreSQL ADK Session
        sse2 = await client.post(
            f"/v1/conversations/{conv['id']}/runs?stream=true",
            headers=headers,
            json={"message": "What exact verification code did I just ask you to remember?"},
        )
        assert sse2.status_code == 200, sse2.text
        frames2 = parse_sse_frames(sse2.text)
        events2 = [_EVENT_ADAPTER.validate_python(f["data"]) for f in frames2]
        assert events2[-1].type == EventType.RUN_FINISHED
        text2 = "".join(
            f["data"]["delta"]
            for f in frames2
            if f["data"]["type"] == EventType.TEXT_MESSAGE_CONTENT.value
        )
        assert secret_code in text2, f"Session recall failed! Turn 2 reply: {text2}"

        # Verify SSE replay from PostgreSQL Outbox
        run_id = events2[0].run_id
        replay = await client.get(f"/v1/runs/{run_id}/events?after_seq=0", headers=headers)
        assert replay.status_code == 200
        replay_frames = parse_sse_frames(replay.text)
        assert len(replay_frames) == len(frames2)

        # Verify real LLM token usage was metered
        usage_resp = await client.get("/v1/usage/summary", headers=headers)
        assert usage_resp.status_code == 200, usage_resp.text
        usage = usage_resp.json()
        assert usage["total_billed_runs"] >= 2
        assert usage["total_tokens"] > 0


@pytest.mark.asyncio
async def test_real_openai_tool_calling_and_agui_protocol() -> None:
    """Verify real LLM function calling (calculate_math) via official /agui endpoint."""
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=90.0) as client:
        headers, _tenant = await _bootstrap_tenant(client, "e2e-tools")

        agent_resp = await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": _unique_slug("tool-agent"),
                "name": "Real Math Tool Agent",
                "system_instruction": (
                    "You MUST use the calculate_math tool for all arithmetic. "
                    "Do not compute arithmetic mentally."
                ),
                "enabled_tools": ["calculate_math", "get_current_time"],
            },
        )
        assert agent_resp.status_code == 201, agent_resp.text
        agent = agent_resp.json()

        thread_id = f"real-agui-thread-{uuid.uuid4().hex[:8]}"
        client_run_id = f"real-agui-run-{uuid.uuid4().hex[:8]}"
        agui_input = RunAgentInput(
            thread_id=thread_id,
            run_id=client_run_id,
            state={},
            messages=[
                UserMessage(
                    id="u-math-1",
                    role="user",
                    content="Use the calculate_math tool to compute (137 + 263) * 7, then state the exact result.",
                )
            ],
            tools=[],
            context=[],
            forwarded_props={},
        )
        resp = await client.post(
            f"/v1/agents/{agent['id']}/agui",
            headers={**headers, "Accept": "text/event-stream"},
            json=agui_input.model_dump(by_alias=True, exclude_none=True),
        )
        assert resp.status_code == 200, resp.text
        assert "\r\n\r\n" not in resp.text
        frames = parse_sse_frames(resp.text)
        events = [_EVENT_ADAPTER.validate_python(f["data"]) for f in frames]
        event_types = [e.type for e in events]

        assert event_types[0] == EventType.RUN_STARTED
        assert event_types[-1] == EventType.RUN_FINISHED
        assert EventType.TOOL_CALL_START in event_types
        assert EventType.TOOL_CALL_RESULT in event_types

        tool_results = [
            f["data"]["content"]
            for f in frames
            if f["data"]["type"] == EventType.TOOL_CALL_RESULT.value
        ]
        assert any("2800" in str(r) for r in tool_results), f"Tool results: {tool_results}"

        assistant_text = "".join(
            f["data"]["delta"]
            for f in frames
            if f["data"]["type"] == EventType.TEXT_MESSAGE_CONTENT.value
        )
        assert "2800" in assistant_text or "2,800" in assistant_text, assistant_text


@pytest.mark.asyncio
async def test_real_openai_responses_litellm_and_byok() -> None:
    """Verify openai_responses (Responses API), openai (LiteLLM), and BYOK /v1/credentials against real endpoint."""
    cfg = Settings()
    if not cfg.openai_api_key or not cfg.openai_api_base:
        pytest.skip("SAAS_AGENT_OPENAI_API_KEY and SAAS_AGENT_OPENAI_API_BASE must be set in .env")

    async with httpx.AsyncClient(base_url=BASE_URL, timeout=90.0) as client:
        headers, _tenant = await _bootstrap_tenant(client, "e2e-providers")

        # 1. Configure Tenant BYOK credential explicitly via /v1/credentials
        cred_resp = await client.post(
            "/v1/credentials",
            headers=headers,
            json={
                "provider": "openai",
                "api_key": cfg.openai_api_key,
                "api_base": cfg.openai_api_base,
            },
        )
        assert cred_resp.status_code == 201, cred_resp.text

        for provider in ("openai_responses", "openai_compatible"):
            agent_resp = await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": _unique_slug(f"prov-{provider}"),
                    "name": f"Real {provider} Agent",
                    "model_provider": provider,
                    "model_name": cfg.default_model_name or "gpt-5.6-sol",
                    "enabled_tools": [],
                },
            )
            assert agent_resp.status_code == 201, agent_resp.text
            agent = agent_resp.json()

            conv = (
                await client.post(
                    "/v1/conversations",
                    headers=headers,
                    json={"agent_id": agent["id"]},
                )
            ).json()

            sse = await client.post(
                f"/v1/conversations/{conv['id']}/runs?stream=true",
                headers=headers,
                json={"message": "Reply with the single word PONG."},
            )
            assert sse.status_code == 200, sse.text
            frames = parse_sse_frames(sse.text)
            events = [_EVENT_ADAPTER.validate_python(f["data"]) for f in frames]
            assert events[-1].type == EventType.RUN_FINISHED, f"{provider} failed: {frames}"
            text = "".join(
                f["data"]["delta"]
                for f in frames
                if f["data"]["type"] == EventType.TEXT_MESSAGE_CONTENT.value
            )
            assert "PONG" in text.upper(), f"{provider} unexpected reply: {text}"


@pytest.mark.asyncio
async def test_real_openai_websocket_memory_and_tenant_isolation() -> None:
    """Verify WebSocket streaming, long-term memory + session rotation, and strict tenant isolation."""
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=90.0) as client:
        headers_a, tenant_a = await _bootstrap_tenant(client, "e2e-mem-a")
        headers_b, _tenant_b = await _bootstrap_tenant(client, "e2e-mem-b")

        agent_resp = await client.post(
            "/v1/agents",
            headers=headers_a,
            json={
                "slug": _unique_slug("ws-mem-agent"),
                "name": "Real WS Memory Agent",
                "system_instruction": "Use memory tools when asked about user preferences.",
                "memory_enabled": True,
                "enabled_tools": ["get_current_time"],
            },
        )
        assert agent_resp.status_code == 201, agent_resp.text
        agent = agent_resp.json()

        conv = (
            await client.post(
                "/v1/conversations",
                headers=headers_a,
                json={"agent_id": agent["id"], "title": "WS Memory Chat"},
            )
        ).json()
        conv_id = conv["id"]

        # 1. Start and stream a real run via WebSocket
        token_a = tenant_a["access_token"]
        ws_url = f"{WS_BASE_URL}/v1/ws/conversations/{conv_id}?token={token_a}"
        async with websockets.connect(ws_url) as ws:
            await ws.send(
                json.dumps(
                    {
                        "action": "start_run",
                        "message": "My favorite programming language is Rust and my city is HangZhou. Confirm briefly.",
                    }
                )
            )
            ws_events: list[dict[str, Any]] = []
            while True:
                raw = await ws.recv()
                msg = json.loads(raw)
                if msg.get("type") == "agui_event":
                    ws_events.append(msg["event"])
                    if msg["event"]["type"] in ("RUN_FINISHED", "RUN_ERROR"):
                        break
            assert ws_events[0]["type"] == "RUN_STARTED"
            assert ws_events[-1]["type"] == "RUN_FINISHED"

        # 2. Store & search real user memory and verify session rotation keeps memory across ADK sessions
        mem_create = await client.post(
            "/v1/memories",
            headers=headers_a,
            json={
                "content": "User favorite language is Rust and home city is HangZhou.",
                "category": "preference",
                "importance": 0.9,
            },
        )
        assert mem_create.status_code == 201, mem_create.text

        rot = await client.post(f"/v1/conversations/{conv_id}/rotate-session", headers=headers_a)
        assert rot.status_code == 200, rot.text
        assert rot.json()["active_adk_session_id"] != conv["active_adk_session_id"]

        sse_mem = await client.post(
            f"/v1/conversations/{conv_id}/runs?stream=true",
            headers=headers_a,
            json={"message": "Based on your memory of me, what is my favorite programming language?"},
        )
        assert sse_mem.status_code == 200, sse_mem.text
        frames_mem = parse_sse_frames(sse_mem.text)
        mem_reply = "".join(
            f["data"]["delta"]
            for f in frames_mem
            if f["data"]["type"] == EventType.TEXT_MESSAGE_CONTENT.value
        )
        assert "rust" in mem_reply.lower(), f"Memory preload failed: {mem_reply}"

        # 3. Verify Tenant B cannot read Tenant A's conversation or memories
        cross_conv = await client.get(f"/v1/conversations/{conv_id}", headers=headers_b)
        assert cross_conv.status_code in (403, 404)
        cross_mem = await client.post(
            "/v1/memories/search",
            headers=headers_b,
            json={"query": "Rust HangZhou"},
        )
        assert cross_mem.status_code == 200
        assert cross_mem.json() == []


@pytest.mark.asyncio
async def test_real_openai_load_artifacts_single_and_multiturn() -> None:
    """Verify real openai_native agent loads an uploaded Artifact once (no loop) and answers follow-ups."""
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=90.0) as client:
        headers, _tenant = await _bootstrap_tenant(client, "e2e-artifact")

        agent_resp = await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": _unique_slug("artifact-agent"),
                "name": "Real Artifact Reader Agent",
                "system_instruction": (
                    "你是一名基于 Google ADK 的多租户 AI 助手。当用户明确要求调用 load_artifacts "
                    "读取 Artifact 时，请调用工具并基于日志内容直接用中文回答。"
                ),
                "memory_enabled": True,
                "enabled_tools": ["get_current_time", "calculate_math", "load_artifacts"],
                "config": {"enable_agui_frontend_tools": True, "artifacts_enabled": True},
            },
        )
        assert agent_resp.status_code == 201, agent_resp.text
        agent = agent_resp.json()

        conv = (
            await client.post(
                "/v1/conversations",
                headers=headers,
                json={"agent_id": agent["id"], "title": "Real Artifact E2E"},
            )
        ).json()
        conv_id = conv["id"]

        sample_log = (
            "[2026-11-29 10:15:02] ERROR db-pool: connection timeout after 5000ms (active=50/50)\n"
            "[2026-11-29 10:15:03] WARN worker-3: retrying transaction tx_9921 (attempt 2/3)\n"
            "[2026-11-29 10:15:05] CRITICAL api-gateway: 503 Service Unavailable on /v1/runs due to "
            "exhausted DB pool caused by unclosed idle transaction in billing_sync_job."
        )
        art_resp = await client.post(
            f"/v1/conversations/{conv_id}/artifacts",
            headers=headers,
            json={
                "filename": "incident_log.txt",
                "mime_type": "text/plain",
                "content_text": sample_log,
                "scope": "session",
            },
        )
        assert art_resp.status_code == 201, art_resp.text

        sse1 = await client.post(
            f"/v1/conversations/{conv_id}/runs?stream=true",
            headers=headers,
            json={
                "message": "我刚刚在当前会话上传了一个名为 incident_log.txt 的 Artifact 文件，请调用 load_artifacts 工具读取它并总结根因。"
            },
        )
        assert sse1.status_code == 200, sse1.text
        frames1 = parse_sse_frames(sse1.text)
        events1 = [_EVENT_ADAPTER.validate_python(f["data"]) for f in frames1]
        assert events1[0].type == EventType.RUN_STARTED
        assert events1[-1].type == EventType.RUN_FINISHED
        tool_starts = [
            f["data"]
            for f in frames1
            if f["data"]["type"] == EventType.TOOL_CALL_START.value
            and f["data"].get("toolCallName") == "load_artifacts"
        ]
        assert len(tool_starts) == 1, f"Expected single load_artifacts call, got: {tool_starts}"
        reply1 = "".join(
            f["data"]["delta"]
            for f in frames1
            if f["data"]["type"] == EventType.TEXT_MESSAGE_CONTENT.value
        )
        assert "billing_sync_job" in reply1, f"Missing root cause in reply1: {reply1}"

        # Follow-up turn must also succeed without looping
        sse2 = await client.post(
            f"/v1/conversations/{conv_id}/runs?stream=true",
            headers=headers,
            json={"message": "incident_log.txt 中提到的事务 ID 和超时毫秒数分别是多少？"},
        )
        assert sse2.status_code == 200, sse2.text
        frames2 = parse_sse_frames(sse2.text)
        events2 = [_EVENT_ADAPTER.validate_python(f["data"]) for f in frames2]
        assert events2[-1].type == EventType.RUN_FINISHED
        reply2 = "".join(
            f["data"]["delta"]
            for f in frames2
            if f["data"]["type"] == EventType.TEXT_MESSAGE_CONTENT.value
        )
        assert "tx_9921" in reply2 and "5000" in reply2, f"Follow-up failed: {reply2}"
