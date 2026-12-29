"""Regression tests for real dual-plane user flow, ADK templates, providers, and streaming."""

from __future__ import annotations

from typing import Any

import httpx
import pytest


@pytest.mark.asyncio
async def test_console_end_to_end_dual_plane_user_isolation(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Exercise the exact API flow used by `/console`: Platform -> App -> Agent -> exchange-token -> isolated Users."""
    app, _ = app_client
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        # Step 1: Register Platform Developer
        plat_resp = await client.post(
            "/v1/platform/auth/register",
            json={
                "email": "console-dev@example.com",
                "password": "DevPassword!2026",
                "display_name": "Console Dev",
            },
        )
        assert plat_resp.status_code == 201, plat_resp.text
        plat_headers = {"Authorization": f"Bearer {plat_resp.json()['access_token']}"}

        # Step 2: Create App & mint management token
        app_resp = await client.post(
            "/v1/apps",
            headers=plat_headers,
            json={"slug": "console-flow-app", "name": "Console Flow App"},
        )
        assert app_resp.status_code == 201, app_resp.text
        app_id = app_resp.json()["app_id"]
        app_tok_resp = await client.post(
            f"/v1/apps/{app_id}/token",
            headers=plat_headers,
            json={},
        )
        assert app_tok_resp.status_code == 200, app_tok_resp.text
        app_headers = {"Authorization": f"Bearer {app_tok_resp.json()['access_token']}"}

        # Step 3: Create Agent using appToken
        agent_resp = await client.post(
            "/v1/agents",
            headers=app_headers,
            json={
                "slug": "console-mock-agent",
                "name": "Console Mock Agent",
                "model_provider": "mock",
                "model_name": "mock-adk-model",
                "memory_enabled": True,
            },
        )
        assert agent_resp.status_code == 201, agent_resp.text
        agent_id = agent_resp.json()["id"]

        # Step 4: Exchange Runtime JWT for two distinct end-users (Alice & Bob)
        alice_ex = await client.post(
            "/v1/apps/users/exchange-token",
            headers=app_headers,
            json={"external_sub": "user-alice", "display_name": "Alice"},
        )
        bob_ex = await client.post(
            "/v1/apps/users/exchange-token",
            headers=app_headers,
            json={"external_sub": "user-bob", "display_name": "Bob"},
        )
        assert alice_ex.status_code == 200, alice_ex.text
        assert bob_ex.status_code == 200, bob_ex.text

        alice_headers = {"Authorization": f"Bearer {alice_ex.json()['access_token']}"}
        bob_headers = {"Authorization": f"Bearer {bob_ex.json()['access_token']}"}

        # End-user Runtime JWT cannot invoke app-management endpoints
        assert (await client.get("/v1/usage/summary", headers=alice_headers)).status_code == 403
        assert (await client.get("/v1/credentials", headers=alice_headers)).status_code == 403

        # Step 5: Alice and Bob create isolated conversations and memories
        alice_conv = await client.post(
            "/v1/conversations",
            headers=alice_headers,
            json={"agent_id": agent_id, "title": "Alice Chat"},
        )
        assert alice_conv.status_code == 201, alice_conv.text
        assert (
            await client.post(
                "/v1/memories",
                headers=alice_headers,
                json={"content": "Alice secret note", "category": "general"},
            )
        ).status_code == 201

        bob_convs = await client.get("/v1/conversations", headers=bob_headers)
        bob_mems = await client.get("/v1/memories", headers=bob_headers)
        assert bob_convs.status_code == 200 and bob_convs.json() == []
        assert bob_mems.status_code == 200 and bob_mems.json() == []

        # Refresh & Logout work for end-user
        ref_resp = await client.post(
            "/v1/auth/refresh",
            json={"refresh_token": alice_ex.json()["refresh_token"]},
        )
        assert ref_resp.status_code == 200, ref_resp.text
        new_alice_headers = {"Authorization": f"Bearer {ref_resp.json()['access_token']}"}
        assert (await client.get("/v1/users/me/usage", headers=new_alice_headers)).status_code == 200

        out_resp = await client.post(
            "/v1/auth/logout",
            headers=new_alice_headers,
            json={"refresh_token": ref_resp.json()["refresh_token"]},
        )
        assert out_resp.status_code == 204
        assert (await client.get("/v1/conversations", headers=new_alice_headers)).status_code == 401


@pytest.mark.asyncio
async def test_openai_native_streaming_surfaces_reasoning_deltas_as_thought_parts() -> None:
    """Verify `openai_native` adapter yields `Part(thought=True)` for Chat Completions reasoning deltas."""
    from types import SimpleNamespace

    from google.adk.integrations.openai import OpenAILlm
    from google.adk.models.llm_request import LlmRequest
    from google.genai import types
    from saas_agent.agent_runtime.model_router import resolve_adk_model
    from saas_agent.config import Settings

    class _FakeStream:
        def __init__(self, chunks):
            self._iter = iter(chunks)

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self._iter)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

    chunks = [
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(reasoning_content="step 1 ", content=None, tool_calls=None),
                    finish_reason=None,
                )
            ],
            usage=None,
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(reasoning="step 2", content=None, tool_calls=None),
                    finish_reason=None,
                )
            ],
            usage=None,
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(reasoning_content=None, content="Hello", tool_calls=None),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(
                prompt_tokens=10,
                completion_tokens=6,
                total_tokens=16,
                prompt_tokens_details=None,
                completion_tokens_details=None,
            ),
        ),
    ]

    llm = resolve_adk_model(
        model_provider="openai_native",
        model_name="gpt-5.6-sol",
        api_key="test-key",
        settings=Settings(),
    )
    assert isinstance(llm, OpenAILlm)

    async def _fake_create(**_kwargs):
        return _FakeStream(chunks)

    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_fake_create))
    )
    object.__setattr__(llm, "client", fake_client)

    req = LlmRequest(
        model="gpt-5.6-sol",
        contents=[types.Content(role="user", parts=[types.Part.from_text(text="hi")])],
    )
    responses = [resp async for resp in llm.generate_content_async(req, stream=True)]

    assert len(responses) == 4
    assert responses[0].partial is True
    assert responses[0].content.parts[0].thought is True
    assert responses[0].content.parts[0].text == "step 1 "
    assert responses[1].partial is True
    assert responses[1].content.parts[0].thought is True
    assert responses[1].content.parts[0].text == "step 2"
    assert responses[2].partial is True
    assert responses[2].content.parts[0].thought is not True
    assert responses[2].content.parts[0].text == "Hello"
    assert responses[3].partial is False
    assert [p.text for p in responses[3].content.parts] == ["Hello"]


@pytest.mark.asyncio
async def test_console_synced_providers_templates_and_platform_tabs(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify `/v1/models` exposes synced ADK providers and capabilities."""
    _, client = app_client

    # Verify /v1/models catalog exposes both openai_native and openai_responses plus anthropic_native
    reg = await client.post(
        "/v1/platform/auth/register",
        json={
            "email": "catalog-check@example.com",
            "password": "DevPassword!2026",
            "display_name": "Catalog Check",
        },
    )
    assert reg.status_code == 201, reg.text
    plat_headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}
    app_resp = await client.post(
        "/v1/apps",
        headers=plat_headers,
        json={"slug": "catalog-sync-app", "name": "Catalog Sync App"},
    )
    assert app_resp.status_code == 201, app_resp.text
    app_headers = {"Authorization": f"Bearer {app_resp.json()['access_token']}"}

    models_resp = await client.get("/v1/models", headers=app_headers)
    assert models_resp.status_code == 200, models_resp.text
    provider_names = {p["provider"] for p in models_resp.json()["providers"]}
    assert {"openai_native", "openai_responses", "anthropic_native", "gemini", "deepseek"}.issubset(
        provider_names
    )


@pytest.mark.asyncio
async def test_core_engine_emits_activity_snapshot_progress_before_first_token(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify Core Engine emits AG-UI `ACTIVITY_SNAPSHOT` progress events before first text & across tool calls."""
    from ag_ui.core import EventType, RunAgentInput, UserMessage
    from tests.conftest import parse_sse_frames

    _, client = app_client
    t = (
        await client.post("/v1/apps", json={"slug": "core-prog-app", "name": "Core Progress"})
    ).json()
    headers = {"Authorization": f"Bearer {t['access_token']}"}
    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "core-prog-agent",
                "name": "Core Progress Agent",
                "model_provider": "mock",
                "model_name": "mock-adk-model",
                "enabled_tools": ["calculate_math"],
            },
        )
    ).json()

    sse_resp = await client.post(
        f"/v1/agents/{agent['id']}/agui",
        headers={**headers, "Accept": "text/event-stream"},
        json=RunAgentInput(
            thread_id="core-prog-thr",
            run_id="core-prog-run",
            messages=[
                UserMessage(id="u1", role="user", content="Compute [CALL_MATH: 2 + 3]")
            ],
        ).model_dump(by_alias=True, exclude_none=True),
    )
    assert sse_resp.status_code == 200, sse_resp.text
    frames = parse_sse_frames(sse_resp.text)
    events = [f["data"] for f in frames]
    types_list = [e["type"] for e in events]

    assert types_list[0] == EventType.RUN_STARTED.value
    assert types_list[-1] == EventType.RUN_FINISHED.value

    progress_events = [
        e
        for e in events
        if e["type"] == EventType.ACTIVITY_SNAPSHOT.value
        and e.get("activityType") == "PROGRESS"
    ]
    phases = [e["content"]["phase"] for e in progress_events]
    assert "agent_started" in phases
    assert "llm_generating" in phases
    assert "tool_executing" in phases
    assert "tool_completed" in phases
    assert "completed" in phases

    first_llm_idx = next(
        i
        for i, e in enumerate(events)
        if e["type"] == EventType.ACTIVITY_SNAPSHOT.value
        and e.get("content", {}).get("phase") == "llm_generating"
    )
    first_text_idx = types_list.index(EventType.TEXT_MESSAGE_START.value)
    assert first_llm_idx < first_text_idx


@pytest.mark.asyncio
async def test_progress_heartbeat_subagent_message_id_and_whitespace_suppression(
    app_client: tuple[Any, httpx.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify P1/startup fixes: per-subagent progress messageId, waiting heartbeats, whitespace suppression, and empty-memory fast path."""
    import asyncio
    from collections.abc import AsyncGenerator
    from ag_ui.core import EventType
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_request import LlmRequest
    from google.adk.models.llm_response import LlmResponse
    from google.genai import types
    from saas_agent.agent_runtime import model_router, runner_adapter as runner_adapter_mod
    from tests.conftest import parse_sse_frames

    app, client = app_client
    boot = (
        await client.post("/v1/apps", json={"slug": "p1-ux-hb", "name": "P1 UX Heartbeat"})
    ).json()
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    class _SlowWhitespaceMockLlm(BaseLlm):
        model: str = "mock-slow-ws"

        async def generate_content_async(
            self,
            llm_request: LlmRequest,
            stream: bool = False,
        ) -> AsyncGenerator[LlmResponse, None]:
            del stream
            has_fr = any(
                getattr(part, "function_response", None) is not None
                for c in (llm_request.contents or [])
                for part in (c.parts or [])
            )
            texts = [
                part.text
                for c in (llm_request.contents or [])
                if c.role == "user"
                for part in (c.parts or [])
                if getattr(part, "text", None)
            ]
            joined = "\n".join(texts)

            if "CHILD_TASK" in joined:
                await asyncio.sleep(0.16)
                yield LlmResponse(
                    content=types.Content(role="model", parts=[types.Part.from_text(text=" child-ok")]),
                    partial=False,
                    turn_complete=True,
                    usage_metadata=types.GenerateContentResponseUsageMetadata(
                        prompt_token_count=10, candidates_token_count=4, total_token_count=14
                    ),
                )
                return

            if not has_fr:
                await asyncio.sleep(0.16)
                # Emit whitespace-only partial text before tool call (must be suppressed)
                yield LlmResponse(
                    content=types.Content(role="model", parts=[types.Part.from_text(text=" ")]),
                    partial=True,
                    turn_complete=False,
                )
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[
                            types.Part.from_text(text=" "),
                            types.Part.from_function_call(
                                name="spawn_subagent",
                                args={
                                    "role": "child_hb",
                                    "instruction": "Reply ok.",
                                    "task": "CHILD_TASK",
                                },
                            ),
                        ],
                    ),
                    partial=False,
                    turn_complete=True,
                    usage_metadata=types.GenerateContentResponseUsageMetadata(
                        prompt_token_count=12, candidates_token_count=8, total_token_count=20
                    ),
                )
                return

            # Final answer with leading space (must be preserved once non-whitespace arrives)
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part.from_text(text=" ")]),
                partial=True,
                turn_complete=False,
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part.from_text(text="done")]),
                partial=True,
                turn_complete=False,
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part.from_text(text=" done")]),
                partial=False,
                turn_complete=True,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=14, candidates_token_count=4, total_token_count=18
                ),
            )

    def _resolve(*_args: Any, **_kwargs: Any) -> _SlowWhitespaceMockLlm:
        return _SlowWhitespaceMockLlm()

    monkeypatch.setattr(model_router, "resolve_adk_model", _resolve)
    monkeypatch.setattr(runner_adapter_mod, "resolve_adk_model", _resolve)
    monkeypatch.setattr(app.state.runner_adapter._settings, "model_waiting_heartbeat_seconds", 0.06)

    # Verify empty-memory fast path skips compute_embedding_async completely
    embedding_calls = 0
    orig_compute_emb = app.state.memory_service.compute_embedding_async

    async def _counting_compute_emb(*args: Any, **kwargs: Any) -> list[float]:
        nonlocal embedding_calls
        embedding_calls += 1
        return await orig_compute_emb(*args, **kwargs)

    monkeypatch.setattr(app.state.memory_service, "compute_embedding_async", _counting_compute_emb)

    ag = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "p1-hb-agent",
                "name": "P1 Heartbeat Agent",
                "model_provider": "mock",
                "model_name": "mock-slow-ws",
                "memory_enabled": True,
                "enabled_tools": ["spawn_subagent"],
                "config": {"enable_agui_frontend_tools": False},
            },
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": ag["id"], "title": "P1 Heartbeat"},
        )
    ).json()
    resp = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json={"message": "run slow test"},
    )
    assert resp.status_code == 200
    events = [f["data"] for f in parse_sse_frames(resp.text)]

    # 1. Empty-memory user skipped embedding computation on PreloadMemoryTool
    assert embedding_calls == 0

    # 2. Periodic llm_generating heartbeats fired during slow LLM wait
    hb_events = [
        e
        for e in events
        if e["type"] == EventType.ACTIVITY_SNAPSHOT.value
        and e.get("activityType") == "PROGRESS"
        and e.get("content", {}).get("elapsedSeconds") is not None
    ]
    assert len(hb_events) >= 1

    # 3. Root and subagent PROGRESS snapshots use distinct messageIds
    root_prog_ids = {
        e["messageId"]
        for e in events
        if e["type"] == EventType.ACTIVITY_SNAPSHOT.value
        and e.get("activityType") == "PROGRESS"
        and e.get("subagentRunId") is None
    }
    sub_prog_ids = {
        e["messageId"]
        for e in events
        if e["type"] == EventType.ACTIVITY_SNAPSHOT.value
        and e.get("activityType") == "PROGRESS"
        and e.get("subagentRunId") is not None
    }
    assert root_prog_ids and sub_prog_ids
    assert root_prog_ids.isdisjoint(sub_prog_ids)

    # 4. Whitespace-only message before spawn_subagent was suppressed; real text with leading space preserved
    root_text_starts = [
        e
        for e in events
        if e["type"] == EventType.TEXT_MESSAGE_START.value and e.get("subagentRunId") is None
    ]
    assert len(root_text_starts) == 1
    root_deltas = "".join(
        e["delta"]
        for e in events
        if e["type"] == EventType.TEXT_MESSAGE_CONTENT.value and e.get("subagentRunId") is None
    )
    assert root_deltas == " done"


@pytest.mark.asyncio
async def test_openai_native_and_responses_retry_transient_sse_errors_before_first_chunk() -> None:
    """Verify transient SSE errors before first chunk retry cleanly, never retry mid-stream/4xx, and trigger FallbackModel."""
    from types import SimpleNamespace

    from google.adk.models import FallbackModel
    from google.adk.models.llm_request import LlmRequest
    from google.genai import types
    import httpx
    import openai
    from saas_agent.agent_runtime.model_router import (
        DeterministicMockLlm,
        resolve_adk_model,
    )
    from saas_agent.config import Settings

    class _ScriptedStream:
        def __init__(self, items, error_at_end=None):
            self._items = list(items)
            self._idx = 0
            self._error_at_end = error_at_end
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self._idx < len(self._items):
                item = self._items[self._idx]
                self._idx += 1
                return item
            if self._error_at_end is not None:
                err = self._error_at_end
                self._error_at_end = None
                raise err
            raise StopAsyncIteration

        async def aclose(self):
            self.closed = True

    req_obj = httpx.Request("POST", "https://example.invalid/v1/chat/completions")
    fast_settings = Settings(
        llm_stream_max_retries=2,
        llm_stream_retry_initial_delay_seconds=0.0,
        llm_stream_retry_max_delay_seconds=0.0,
    )

    def _make_native_llm(create_fn, *, retries: int = 2):
        llm = resolve_adk_model(
            model_provider="openai_native",
            model_name="gpt-6.1-terra",
            api_key="test-key",
            settings=Settings(
                llm_stream_max_retries=retries,
                llm_stream_retry_initial_delay_seconds=0.0,
                llm_stream_retry_max_delay_seconds=0.0,
            ),
        )
        object.__setattr__(
            llm,
            "client",
            SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create_fn))),
        )
        return llm

    # 1. Pre-first-chunk transient SSE APIErrors recover on 3rd attempt
    native_attempts = 0
    opened_streams: list[_ScriptedStream] = []

    async def _create_recovering(**_kwargs):
        nonlocal native_attempts
        native_attempts += 1
        if native_attempts == 1:
            s = _ScriptedStream(
                [],
                openai.APIError(
                    "Upstream service temporarily unavailable",
                    request=req_obj,
                    body={"message": "Upstream service temporarily unavailable"},
                ),
            )
        elif native_attempts == 2:
            s = _ScriptedStream(
                [],
                openai.APIError(
                    "Upstream HTTP/2 stream failed",
                    request=req_obj,
                    body={"message": "Upstream HTTP/2 stream failed"},
                ),
            )
        else:
            s = _ScriptedStream(
                [
                    SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                delta=SimpleNamespace(
                                    reasoning_content=None,
                                    content="Recovered OK",
                                    tool_calls=None,
                                ),
                                finish_reason="stop",
                            )
                        ],
                        usage=SimpleNamespace(
                            prompt_tokens=10,
                            completion_tokens=4,
                            total_tokens=14,
                            prompt_tokens_details=None,
                            completion_tokens_details=None,
                        ),
                    )
                ]
            )
        opened_streams.append(s)
        return s

    native_llm = _make_native_llm(_create_recovering)
    req = LlmRequest(
        model="gpt-6.1-terra",
        contents=[types.Content(role="user", parts=[types.Part.from_text(text="hi")])],
    )
    resps = [r async for r in native_llm.generate_content_async(req, stream=True)]
    assert native_attempts == 3
    assert all(s.closed for s in opened_streams)
    assert resps[-1].partial is False
    assert resps[-1].content.parts[0].text == "Recovered OK"

    # 2. Mid-stream error AFTER first chunk was yielded must NOT retry
    mid_attempts = 0

    async def _create_mid_fail(**_kwargs):
        nonlocal mid_attempts
        mid_attempts += 1
        return _ScriptedStream(
            [
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(
                                reasoning_content=None,
                                content="partial-1",
                                tool_calls=None,
                            ),
                            finish_reason=None,
                        )
                    ],
                    usage=None,
                )
            ],
            openai.APIError(
                "Upstream HTTP/2 stream failed",
                request=req_obj,
                body={"message": "Upstream HTTP/2 stream failed"},
            ),
        )

    mid_llm = _make_native_llm(_create_mid_fail)
    mid_yielded = []
    with pytest.raises(openai.APIError, match="Upstream HTTP/2 stream failed"):
        async for r in mid_llm.generate_content_async(req, stream=True):
            mid_yielded.append(r)
    assert mid_attempts == 1
    assert len(mid_yielded) == 1

    # 3. Non-transient SSE error must NOT retry
    bad_req_attempts = 0

    async def _create_non_transient(**_kwargs):
        nonlocal bad_req_attempts
        bad_req_attempts += 1
        return _ScriptedStream(
            [],
            openai.APIError(
                "Model not found",
                request=req_obj,
                body={"type": "invalid_request_error", "code": "model_not_found"},
            ),
        )

    bad_req_llm = _make_native_llm(_create_non_transient)
    with pytest.raises(openai.APIError, match="Model not found"):
        async for _ in bad_req_llm.generate_content_async(req, stream=True):
            pass
    assert bad_req_attempts == 1

    # 4. OpenAI Responses adapter retries pre-chunk SSE failure even after response.created
    resp_llm = resolve_adk_model(
        model_provider="openai_responses",
        model_name="gpt-5",
        api_key="test-key",
        settings=fast_settings,
    )
    resp_attempts = 0

    async def _create_responses(**_kwargs):
        nonlocal resp_attempts
        resp_attempts += 1
        if resp_attempts == 1:
            return _ScriptedStream(
                [{"type": "response.created", "response": {"id": "resp_1", "model": "gpt-5"}}],
                openai.APIError(
                    "Upstream service temporarily unavailable",
                    request=req_obj,
                    body={"message": "Upstream service temporarily unavailable"},
                ),
            )
        return _ScriptedStream(
            [
                {"type": "response.created", "response": {"id": "resp_2", "model": "gpt-5"}},
                {
                    "type": "response.output_text.delta",
                    "output_index": 0,
                    "content_index": 0,
                    "delta": "Responses OK",
                },
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_2",
                        "model": "gpt-5",
                        "status": "completed",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "Responses OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
                    },
                },
            ]
        )

    resp_llm.__dict__["_openai_client"] = SimpleNamespace(
        responses=SimpleNamespace(create=_create_responses)
    )
    resp_out = [r async for r in resp_llm.generate_content_async(req, stream=True)]
    assert resp_attempts == 2
    assert resp_out[-1].partial is False
    assert resp_out[-1].content.parts[0].text == "Responses OK"

    # 5. Exhausted transient SSE retries annotate status_code=503 so ADK FallbackModel fails over
    fb_primary = resolve_adk_model(
        model_provider="openai_native",
        model_name="gpt-6.1-terra",
        api_key="test-key",
        settings=Settings(
            llm_stream_max_retries=1,
            llm_stream_retry_initial_delay_seconds=0.0,
            llm_stream_retry_max_delay_seconds=0.0,
        ),
    )
    fb_attempts = 0

    async def _always_unavailable(**_kwargs):
        nonlocal fb_attempts
        fb_attempts += 1
        return _ScriptedStream(
            [],
            openai.APIError(
                "Upstream service temporarily unavailable",
                request=req_obj,
                body={"message": "Upstream service temporarily unavailable"},
            ),
        )

    object.__setattr__(
        fb_primary,
        "client",
        SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_always_unavailable))),
    )
    fb_chain = FallbackModel(models=[fb_primary, DeterministicMockLlm(model="mock-fallback")])
    fb_resps = [r async for r in fb_chain.generate_content_async(req, stream=True)]
    assert fb_attempts == 2
    assert fb_resps[-1].partial is False
    assert "Processed: hi" in fb_resps[-1].content.parts[0].text


def test_resolve_adk_model_supports_custom_openai_compatible_aliases_and_fails_loudly() -> None:
    """Custom OpenAI-compatible provider aliases (e.g. gfdeepseek) resolve LiteLLM openai/ prefix + keys/base; unconfigured aliases fail loudly."""
    import litellm
    from google.adk.models.lite_llm import LiteLlm

    from saas_agent.agent_runtime.model_router import resolve_adk_model
    from saas_agent.config import Settings
    from saas_agent.domain.exceptions import DomainError

    # 1. Custom provider alias using platform OpenAI-compatible key & base (e.g. gfdeepseek + deepseek-flash)
    alias_settings = Settings(
        openai_api_key="sk-gfdeepseek-test",
        openai_api_base="https://api.deepseek.com/v1",
        allow_mock_model_fallback=False,
    )
    alias_llm = resolve_adk_model(
        model_provider="gfdeepseek",
        model_name="deepseek-flash",
        settings=alias_settings,
    )
    assert isinstance(alias_llm, LiteLlm)
    assert alias_llm.model == "openai/deepseek-flash"
    assert alias_llm._additional_args.get("api_key") == "sk-gfdeepseek-test"
    assert alias_llm._additional_args.get("api_base") == "https://api.deepseek.com/v1"
    # Verify LiteLLM resolves provider without raising BadRequestError
    _m, resolved_provider, _, _ = litellm.get_llm_provider(alias_llm.model)
    assert resolved_provider == "openai"

    # 2. Custom provider alias with explicit BYOK credentials (without platform openai_api_base)
    byok_llm = resolve_adk_model(
        model_provider="gfdeepseek",
        model_name="deepseek-flash",
        api_key="sk-byok-alias",
        api_base="https://gateway.example.com/v1",
        settings=Settings(_env_file=None, allow_mock_model_fallback=False),
    )
    assert isinstance(byok_llm, LiteLlm)
    assert byok_llm.model == "openai/deepseek-flash"
    assert byok_llm._additional_args.get("api_key") == "sk-byok-alias"
    assert byok_llm._additional_args.get("api_base") == "https://gateway.example.com/v1"

    # 3. `deepseek` provider falls back to openai_api_key/openai_api_base when base URL targets DeepSeek
    ds_llm = resolve_adk_model(
        model_provider="deepseek",
        model_name="deepseek-flash",
        settings=alias_settings,
    )
    assert isinstance(ds_llm, LiteLlm)
    assert ds_llm.model == "deepseek/deepseek-flash"
    assert ds_llm._additional_args.get("api_key") == "sk-gfdeepseek-test"
    assert ds_llm._additional_args.get("api_base") == "https://api.deepseek.com/v1"

    # 4. Known LiteLLM provider (e.g. groq) gets native prefix
    groq_llm = resolve_adk_model(
        model_provider="groq",
        model_name="llama-3.3-70b-versatile",
        api_key="gsk-test",
        settings=Settings(_env_file=None, allow_mock_model_fallback=False),
    )
    assert isinstance(groq_llm, LiteLlm)
    assert groq_llm.model == "groq/llama-3.3-70b-versatile"

    # 5. Completely unconfigured/unsupported provider fails loudly with DomainError
    with pytest.raises(DomainError, match="Unsupported or unconfigured model provider"):
        resolve_adk_model(
            model_provider="nonexistent_provider_alias",
            model_name="some-model",
            settings=Settings(
                _env_file=None,
                openai_api_key=None,
                openai_api_base=None,
                deepseek_api_key=None,
                allow_mock_model_fallback=False,
            ),
        )


@pytest.mark.asyncio
async def test_subagent_delegation_deduplicates_transfer_to_agent_and_console_preset() -> None:
    """Runtime builder never emits duplicate `transfer_to_agent` declarations."""
    from collections.abc import AsyncGenerator
    import uuid
    from google.adk import Runner
    from google.adk.apps import App as ADKApp
    from google.adk.artifacts import InMemoryArtifactService
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_request import LlmRequest
    from google.adk.models.llm_response import LlmResponse
    from google.adk.sessions.in_memory_session_service import InMemorySessionService
    from google.genai import types

    from saas_agent.agent_runtime.runner_adapter import ADKRunnerAdapter, _tool_declaration_name
    from saas_agent.agent_runtime.session_adapter import AppScopedSessionAdapter
    from saas_agent.config import Settings
    from saas_agent.domain.models import AgentModel

    # Even if an AgentModel explicitly requests `transfer_to_agent` alongside `sub_agents`
    # (or duplicate tool aliases), runtime builder strips redundant `transfer_to_agent` & dedupes.
    adapter = ADKRunnerAdapter(
        settings=Settings(_env_file=None, allow_mock_model_fallback=True),
        session_adapter=AppScopedSessionAdapter(InMemorySessionService()),
    )
    app_id = uuid.uuid4()
    agent_model = AgentModel(
        id=uuid.uuid4(),
        app_id=app_id,
        slug="adk_assistant_subagent_289",
        name="多 Subagent 协作主控",
        template_type="llm_assistant",
        model_provider="mock",
        model_name="mock-adk-model",
        system_instruction="Delegate math to math_specialist and writing to writer_specialist.",
        enabled_tools=[
            "transfer_to_agent",
            "load_artifacts",
            "load_artifacts_tool",
            "calculate_math",
            "calculate_math",
        ],
        config={
            "enable_agui_frontend_tools": False,
            "sub_agents": [
                {
                    "name": "math_specialist",
                    "description": "Math specialist",
                    "instruction": "Use calculate_math.",
                    "enabled_tools": ["calculate_math", "get_current_time", "transfer_to_agent"],
                },
                {
                    "name": "writer_specialist",
                    "description": "Writer specialist",
                    "instruction": "Write celebration.",
                    "enabled_tools": [],
                },
            ],
        },
    )
    built = adapter.build_adk_agent_tree(agent_model, include_agui_toolset=False)
    root_tool_names = [_tool_declaration_name(t) for t in built.tools]
    assert "transfer_to_agent" not in root_tool_names
    assert root_tool_names.count("load_artifacts") == 1
    assert root_tool_names.count("calculate_math") == 1

    math_child = next(sa for sa in built.sub_agents if sa.name == "math_specialist")
    math_tool_names = [_tool_declaration_name(t) for t in math_child.tools]
    assert "transfer_to_agent" not in math_tool_names

    # 3. Verify end-to-end ADK Runner multi-subagent transfer sees strictly unique tool names on every LLM turn
    observed_tool_lists: list[list[str]] = []
    observed_transfer_enums: list[list[str]] = []

    class _ScriptedMultiSubagentLlm(BaseLlm):
        model: str = "scripted-subagent-model"

        @classmethod
        def supported_models(cls) -> list[str]:
            return ["scripted-subagent-model"]

        async def generate_content_async(
            self, llm_request: LlmRequest, stream: bool = False
        ) -> AsyncGenerator[LlmResponse, None]:
            decl_names = [
                fd.name
                for tool in (llm_request.config.tools or [])
                for fd in (getattr(tool, "function_declarations", None) or [])
            ]
            assert len(decl_names) == len(set(decl_names)), (
                f"Duplicate tool names in LlmRequest: {decl_names}"
            )
            observed_tool_lists.append(decl_names)

            transfer_decl = next(
                (
                    fd
                    for tool in (llm_request.config.tools or [])
                    for fd in (getattr(tool, "function_declarations", None) or [])
                    if fd.name == "transfer_to_agent"
                ),
                None,
            )
            if transfer_decl is not None:
                if transfer_decl.parameters_json_schema:
                    enum_vals = (
                        transfer_decl.parameters_json_schema.get("properties", {})
                        .get("agent_name", {})
                        .get("enum", [])
                    )
                elif transfer_decl.parameters and transfer_decl.parameters.properties:
                    enum_vals = transfer_decl.parameters.properties["agent_name"].enum or []
                else:
                    enum_vals = []
                observed_transfer_enums.append(list(enum_vals))

            step = len(observed_tool_lists)
            if step == 1:
                # Root delegates to math_specialist
                part = types.Part.from_function_call(
                    name="transfer_to_agent",
                    args={"agent_name": "math_specialist"},
                )
            elif step == 2:
                # math_specialist calls calculate_math
                part = types.Part.from_function_call(
                    name="calculate_math",
                    args={"expression": "(88 + 12) * 9"},
                )
            elif step == 3:
                # math_specialist transfers to writer_specialist
                part = types.Part.from_function_call(
                    name="transfer_to_agent",
                    args={"agent_name": "writer_specialist"},
                )
            else:
                # writer_specialist produces final celebration message
                part = types.Part.from_text(text="恭喜！计算结果 900 已顺利完成！")

            yield LlmResponse(
                content=types.Content(role="model", parts=[part]),
                partial=False,
            )

    scripted_llm = _ScriptedMultiSubagentLlm()
    built.model = scripted_llm
    for sa in built.sub_agents:
        sa.model = scripted_llm

    adk_app_name = f"app_{app_id.hex}"
    sess_svc = InMemorySessionService()
    await sess_svc.create_session(app_name=adk_app_name, user_id="u1", session_id="s1")
    adk_app = ADKApp(name=adk_app_name, root_agent=built)
    runner = Runner(
        app=adk_app,
        session_service=sess_svc,
        artifact_service=InMemoryArtifactService(),
    )
    events = [
        ev
        async for ev in runner.run_async(
            user_id="u1",
            session_id="s1",
            new_message=types.Content(
                role="user",
                parts=[types.Part.from_text(text="Calculate (88 + 12) * 9 and celebrate.")],
            ),
        )
    ]

    assert len(observed_tool_lists) == 4
    assert observed_tool_lists[0].count("transfer_to_agent") == 1
    assert set(observed_transfer_enums[0]) == {"math_specialist", "writer_specialist"}
    assert "calculate_math" in observed_tool_lists[1]
    assert observed_tool_lists[1].count("transfer_to_agent") == 1
    authors = [getattr(ev, "author", None) for ev in events]
    assert "math_specialist" in authors
    assert "writer_specialist" in authors
    final_texts = [
        p.text
        for ev in events
        for p in (getattr(getattr(ev, "content", None), "parts", None) or [])
        if getattr(p, "text", None)
    ]
    assert any("900" in t for t in final_texts)

    # 4. Standalone agent without transfer targets retains explicit tools unaffected.
    standalone_model = AgentModel(
        id=uuid.uuid4(),
        app_id=app_id,
        slug="standalone_agent",
        name="Standalone",
        template_type="llm_assistant",
        model_provider="mock",
        model_name="mock-adk-model",
        system_instruction="Standalone.",
        enabled_tools=["transfer_to_agent", "calculate_math"],
        config={"enable_agui_frontend_tools": False},
    )
    standalone_built = adapter.build_adk_agent_tree(standalone_model, include_agui_toolset=False)
    standalone_names = [_tool_declaration_name(t) for t in standalone_built.tools]
    assert standalone_names == ["transfer_to_agent", "calculate_math"]


@pytest.mark.asyncio
async def test_byok_custom_gateway_isolation_slashed_models_probe_and_partial_update(
    app_client: tuple[Any, httpx.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify BYOK gateway key/base isolation, slashed model names on custom gateways, partial update, /v1/models, and /v1/credentials/probe."""
    import uuid
    import litellm
    from google.adk.models.lite_llm import LiteLlm

    from saas_agent.agent_runtime.model_router import resolve_adk_model
    from saas_agent.config import Settings

    app, client = app_client

    # 1. Tenant BYOK api_key without api_base must NOT inherit platform openai_api_base
    platform_cfg = Settings(
        openai_api_key="sk-platform-key",
        openai_api_base="https://platform-proxy.example.com/v1/",
        allow_mock_model_fallback=False,
    )
    tenant_openai = resolve_adk_model(
        model_provider="openai_native",
        model_name="gpt-4o",
        api_key="sk-tenant-official",
        api_base=None,
        settings=platform_cfg,
    )
    assert getattr(tenant_openai, "api_key", None) == "sk-tenant-official"
    assert getattr(tenant_openai, "base_url", None) is None

    tenant_litellm = resolve_adk_model(
        model_provider="openai",
        model_name="gpt-4o",
        api_key="sk-tenant-official",
        api_base=None,
        settings=platform_cfg,
    )
    assert isinstance(tenant_litellm, LiteLlm)
    assert "api_base" not in tenant_litellm._additional_args

    # 2. Slashed model names (e.g. Qwen/Qwen2.5-72B-Instruct) on openai_compatible / custom aliases
    compat_slashed = resolve_adk_model(
        model_provider="openai-compatible",
        model_name="Qwen/Qwen2.5-72B-Instruct",
        api_key="sk-gw-key",
        api_base="https://gateway.example.com/v1/",
        settings=Settings(_env_file=None, allow_mock_model_fallback=False),
    )
    assert isinstance(compat_slashed, LiteLlm)
    assert compat_slashed.model == "Qwen/Qwen2.5-72B-Instruct"
    assert compat_slashed._additional_args.get("custom_llm_provider") == "openai"
    assert compat_slashed._additional_args.get("api_base") == "https://gateway.example.com/v1"
    _m, resolved_p, _, _ = litellm.get_llm_provider(
        compat_slashed.model,
        custom_llm_provider=compat_slashed._additional_args.get("custom_llm_provider"),
    )
    assert resolved_p == "openai"

    alias_slashed = resolve_adk_model(
        model_provider="openrouter",
        model_name="anthropic/claude-sonnet-4",
        api_key="sk-or-key",
        api_base="https://openrouter.ai/api/v1/",
        settings=Settings(_env_file=None, allow_mock_model_fallback=False),
    )
    assert isinstance(alias_slashed, LiteLlm)
    assert alias_slashed.model == "anthropic/claude-sonnet-4"
    assert alias_slashed._additional_args.get("custom_llm_provider") == "openrouter"
    _m2, resolved_or, _, _ = litellm.get_llm_provider(
        alias_slashed.model,
        custom_llm_provider=alias_slashed._additional_args.get("custom_llm_provider"),
    )
    assert resolved_or == "openrouter"

    custom_alias_slashed = resolve_adk_model(
        model_provider="my_oneapi_gw",
        model_name="Qwen/Qwen2.5-72B-Instruct",
        api_key="sk-oneapi-key",
        api_base="https://oneapi.example.com/v1/",
        settings=Settings(_env_file=None, allow_mock_model_fallback=False),
    )
    assert isinstance(custom_alias_slashed, LiteLlm)
    assert custom_alias_slashed.model == "Qwen/Qwen2.5-72B-Instruct"
    assert custom_alias_slashed._additional_args.get("custom_llm_provider") == "openai"

    # 3. API flow: upsert -> key-preserving update -> /v1/models surfaces custom alias -> probe
    boot = (
        await client.post("/v1/apps", json={"slug": "byok-gw-app", "name": "BYOK GW App"})
    ).json()
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    app_id = uuid.UUID(boot["app_id"])

    # Invalid api_base scheme rejected with 403 PermissionDeniedError (same SSRF boundary as webhooks/tools)
    bad_base = await client.post(
        "/v1/credentials",
        headers=headers,
        json={"provider": "openai_compatible", "api_key": "sk-gw-123456", "api_base": "ftp://bad.example.com"},
    )
    assert bad_base.status_code == 403

    # Create custom alias credential (trailing slash stripped)
    created = await client.post(
        "/v1/credentials",
        headers=headers,
        json={
            "provider": "openrouter",
            "api_key": "sk-or-secret-9999",
            "api_base": "https://openrouter.ai/api/v1/",
            "allowed_models": ["Qwen/Qwen2.5-72B-Instruct"],
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["api_base"] == "https://openrouter.ai/api/v1"
    assert created.json()["masked_api_key"] == "sk-o...9999"

    # Partial update preserving existing api_key
    updated = await client.post(
        "/v1/credentials",
        headers=headers,
        json={
            "provider": "openrouter",
            "api_base": "https://openrouter.ai/api/v1",
            "allowed_models": ["Qwen/Qwen2.5-72B-Instruct", "anthropic/claude-sonnet-4"],
        },
    )
    assert updated.status_code == 201, updated.text
    assert updated.json()["masked_api_key"] == "sk-o...9999"
    assert updated.json()["allowed_models"] == [
        "Qwen/Qwen2.5-72B-Instruct",
        "anthropic/claude-sonnet-4",
    ]

    # /v1/models exposes custom BYOK alias
    cat_resp = await client.get("/v1/models", headers=headers)
    assert cat_resp.status_code == 200, cat_resp.text
    or_entry = next(
        (p for p in cat_resp.json()["providers"] if p["provider"] == "openrouter"),
        None,
    )
    assert or_entry is not None
    assert or_entry["byok_configured"] is True
    assert "Qwen/Qwen2.5-72B-Instruct" in or_entry["models"]

    # anthropic_native resolves fallback anthropic BYOK in coordinator
    anth_resp = await client.post(
        "/v1/credentials",
        headers=headers,
        json={"provider": "anthropic", "api_key": "sk-ant-tenant-8888"},
    )
    assert anth_resp.status_code == 201
    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        k, b = await app.state.coordinator.resolve_app_byok_credentials(
            db_sess,
            app_id=app_id,
            model_provider="anthropic-native",
            model_name="claude-sonnet-4-20250514",
        )
    assert k == "sk-ant-tenant-8888"
    assert b is None

    # /v1/credentials/probe uses stored encrypted key when omitted & parses discovered models
    class _FakeProbeResp:
        status_code = 200
        is_success = True
        text = "{}"

        def json(self):
            return {
                "data": [
                    {"id": "Qwen/Qwen2.5-72B-Instruct"},
                    {"id": "anthropic/claude-sonnet-4"},
                ]
            }

    class _FakeAsyncClient:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def get(self, url, headers=None):
            assert url == "https://openrouter.ai/api/v1/models"
            assert headers["Authorization"] == "Bearer sk-or-secret-9999"
            return _FakeProbeResp()

    monkeypatch.setattr("saas_agent.api_gateway.routers.credentials.httpx.AsyncClient", _FakeAsyncClient)
    probe_resp = await client.post(
        "/v1/credentials/probe",
        headers=headers,
        json={"provider": "openrouter"},
    )
    assert probe_resp.status_code == 200, probe_resp.text
    pdata = probe_resp.json()
    assert pdata["ok"] is True
    assert pdata["discovered_models"] == [
        "Qwen/Qwen2.5-72B-Instruct",
        "anthropic/claude-sonnet-4",
    ]


@pytest.mark.asyncio
async def test_credentials_probe_formats_empty_timeout_transport_and_http_errors(
    app_client: tuple[Any, httpx.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify /v1/credentials/probe never returns empty error strings for timeouts, transport errors, or bare HTTP statuses."""
    app, client = app_client
    boot = (
        await client.post(
            "/v1/apps",
            json={"slug": "probe-err-app", "name": "Probe Error App"},
        )
    ).json()
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    test_secret = "sk-probe-secret-unit-test-only"

    async def _allow_url(url: str, allow_private: bool = False) -> str:
        return url

    monkeypatch.setattr(
        "saas_agent.api_gateway.routers.credentials.async_validate_remote_url",
        _allow_url,
    )

    outcome: dict[str, Any] = {}

    class _FakeProbeClient:
        def __init__(self, **_kw: Any) -> None:
            pass

        async def __aenter__(self) -> "_FakeProbeClient":
            return self

        async def __aexit__(self, *_a: Any) -> bool:
            return False

        async def get(self, url: str, headers: Any = None) -> Any:
            if "exc" in outcome:
                raise outcome["exc"]
            return outcome["resp"]

    monkeypatch.setattr(
        "saas_agent.api_gateway.routers.credentials.httpx.AsyncClient",
        _FakeProbeClient,
    )

    base_payload = {
        "provider": "openai_images",
        "api_key": test_secret,
        "api_base": "https://gateway.example.test/v1",
        "timeout_seconds": 6.0,
    }

    # 1. Empty ConnectTimeout message
    outcome.clear()
    outcome["exc"] = httpx.ConnectTimeout("")
    r1 = await client.post("/v1/credentials/probe", headers=headers, json=base_payload)
    assert r1.status_code == 200, r1.text
    d1 = r1.json()
    assert d1["ok"] is False
    assert d1["status_code"] is None
    assert d1["error_type"] == "ConnectTimeout"
    assert "ConnectTimeout" in d1["error"]
    assert "6s" in d1["error"]

    # 2. Empty ReadTimeout message
    outcome.clear()
    outcome["exc"] = httpx.ReadTimeout("")
    r2 = await client.post("/v1/credentials/probe", headers=headers, json=base_payload)
    assert r2.status_code == 200, r2.text
    d2 = r2.json()
    assert d2["ok"] is False
    assert d2["error_type"] == "ReadTimeout"
    assert "ReadTimeout" in d2["error"]

    # 3. ConnectError with message containing secret -> redacted
    outcome.clear()
    outcome["exc"] = httpx.ConnectError(
        f"Connection reset by peer while sending {test_secret}"
    )
    r3 = await client.post("/v1/credentials/probe", headers=headers, json=base_payload)
    assert r3.status_code == 200, r3.text
    d3 = r3.json()
    assert d3["ok"] is False
    assert d3["error_type"] == "ConnectError"
    assert "Connection reset by peer" in d3["error"]
    assert test_secret not in d3["error"]
    assert "***" in d3["error"]

    # 4. HTTP 403 with empty body includes reason_phrase
    outcome.clear()
    outcome["resp"] = httpx.Response(
        403,
        content=b"",
        headers={},
        request=httpx.Request("GET", "https://gateway.example.test/v1/models"),
    )
    r4 = await client.post("/v1/credentials/probe", headers=headers, json=base_payload)
    assert r4.status_code == 200, r4.text
    d4 = r4.json()
    assert d4["ok"] is False
    assert d4["status_code"] == 403
    assert d4["error_type"] == "http_error"
    assert "403" in d4["error"]
    assert "Forbidden" in d4["error"]

    # 5. HTTP 302 redirect with Location header
    outcome.clear()
    outcome["resp"] = httpx.Response(
        302,
        content=b"",
        headers={"location": "https://other.example.test/v1/models"},
        request=httpx.Request("GET", "https://gateway.example.test/v1/models"),
    )
    r5 = await client.post("/v1/credentials/probe", headers=headers, json=base_payload)
    assert r5.status_code == 200, r5.text
    d5 = r5.json()
    assert d5["ok"] is False
    assert d5["status_code"] == 302
    assert d5["error_type"] == "http_error"
    assert "redirect" in d5["error"]
    assert "https://other.example.test/v1/models" in d5["error"]


@pytest.mark.asyncio
async def test_console_all_templates_default_langgraph_and_standalone_output_schema(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify built-in default_graph LangGraph execution, ManagedAgent placeholder guard, and standalone output_schema streaming."""
    from ag_ui.core import EventType
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_request import LlmRequest
    from google.adk.models.llm_response import LlmResponse
    from google.genai import types
    from saas_agent.domain.exceptions import DomainError
    from tests.conftest import parse_sse_frames

    app, client = app_client

    boot = (
        await client.post("/v1/apps", json={"slug": "tpl-verify-app", "name": "Template Verify App"})
    ).json()
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    # 2. ManagedAgent placeholder ID fails loudly with clear DomainError
    managed_ag = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "managed-placeholder",
                "name": "Managed Placeholder",
                "template_type": "managed_agent",
                "model_provider": "gemini",
                "model_name": "gemini-2.5-flash",
                "enabled_tools": [],
                "config": {"managed_agent_id": "your-managed-agent-id"},
            },
        )
    ).json()
    from saas_agent.domain.repositories import AgentRepository
    import uuid

    async with app.state.db_manager.session(app_id=uuid.UUID(boot["app_id"])) as db_sess:
        managed_model = await AgentRepository(db_sess).get_agent(
            uuid.UUID(boot["app_id"]), uuid.UUID(managed_ag["id"])
        )
    with pytest.raises(DomainError, match="your-managed-agent-id"):
        app.state.runner_adapter.build_adk_agent_tree(managed_model)

    # 3. Built-in LangGraph default_graph executes cleanly via /runs SSE
    lg_ag = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "lg-default-agent",
                "name": "LangGraph Default",
                "template_type": "langgraph_agent",
                "model_provider": "mock",
                "model_name": "mock-adk-model",
                "enabled_tools": [],
                "config": {"graph_name": "default_graph"},
            },
        )
    ).json()
    lg_conv = (
        await client.post("/v1/conversations", headers=headers, json={"agent_id": lg_ag["id"]})
    ).json()
    lg_sse = await client.post(
        f"/v1/conversations/{lg_conv['id']}/runs?stream=true",
        headers=headers,
        json={"message": "请检查系统状态"},
    )
    assert lg_sse.status_code == 200, lg_sse.text
    lg_frames = parse_sse_frames(lg_sse.text)
    assert lg_frames[-1]["data"]["type"] == EventType.RUN_FINISHED.value
    lg_text = "".join(
        f["data"].get("delta", "")
        for f in lg_frames
        if f["data"]["type"] == EventType.TEXT_MESSAGE_CONTENT.value
    )
    assert "LangGraph default_graph" in lg_text

    # 4. Standalone root LlmAgent with output_schema streams JSON text to caller (not suppressed)
    class _JsonSchemaLlm(BaseLlm):
        model: str = "json-schema-mock"

        async def generate_content_async(self, llm_request: LlmRequest, stream: bool = False):
            del llm_request, stream
            yield LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part.from_text(
                            text='{"root_cause":"pool_exhausted","severity":"high","recommendations":["increase max_overflow"]}'
                        )
                    ],
                ),
                partial=False,
            )

    schema_ag = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "standalone-schema-agent",
                "name": "Structured Output Agent",
                "template_type": "llm_assistant",
                "model_provider": "mock",
                "model_name": "mock-adk-model",
                "enabled_tools": [],
                "config": {
                    "output_key": "diagnosis_json",
                    "output_schema": {
                        "type": "object",
                        "properties": {
                            "root_cause": {"type": "string"},
                            "severity": {"type": "string"},
                            "recommendations": {"type": "array", "items": {"type": "string"}},
                        },
                        "required": ["root_cause", "severity", "recommendations"],
                        "additionalProperties": False,
                    },
                },
            },
        )
    ).json()
    async with app.state.db_manager.session(app_id=uuid.UUID(boot["app_id"])) as db_sess:
        schema_model = await AgentRepository(db_sess).get_agent(
            uuid.UUID(boot["app_id"]), uuid.UUID(schema_ag["id"])
        )
    built_schema = app.state.runner_adapter.build_adk_agent_tree(schema_model, include_agui_toolset=False)
    built_schema.model = _JsonSchemaLlm()
    # Patch model router for this agent's run by swapping built tree cache or overriding resolve_adk_model
    from saas_agent.agent_runtime import runner_adapter as ra_mod

    orig_resolve = ra_mod.resolve_adk_model
    try:
        ra_mod.resolve_adk_model = lambda **_kw: _JsonSchemaLlm()
        app.state.runner_adapter._blueprint_cache.clear()
        sc_conv = (
            await client.post("/v1/conversations", headers=headers, json={"agent_id": schema_ag["id"]})
        ).json()
        sc_sse = await client.post(
            f"/v1/conversations/{sc_conv['id']}/runs?stream=true",
            headers=headers,
            json={"message": "Diagnose pool exhaustion"},
        )
        assert sc_sse.status_code == 200, sc_sse.text
        sc_frames = parse_sse_frames(sc_sse.text)
        assert sc_frames[-1]["data"]["type"] == EventType.RUN_FINISHED.value
        sc_text = "".join(
            f["data"].get("delta", "")
            for f in sc_frames
            if f["data"]["type"] == EventType.TEXT_MESSAGE_CONTENT.value
        )
        assert "pool_exhausted" in sc_text
    finally:
        ra_mod.resolve_adk_model = orig_resolve
        app.state.runner_adapter._blueprint_cache.clear()
