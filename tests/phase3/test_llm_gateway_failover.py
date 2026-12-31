"""Tests for LLM multi-gateway failover, model_map, Redis cooldown, sticky routing, and App BYOK pools."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Optional
import uuid

from google.adk.models import FallbackModel
from google.adk.models.base_llm import BaseLlm
from google.adk.models.base_llm_connection import BaseLlmConnection
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
import pytest
from sqlalchemy import select

from saas_agent.agent_runtime.llm_gateway_health import (
    LlmGatewayEndpoint,
    LlmGatewayHealthTracker,
    ProviderCredentialsMap,
    classify_llm_gateway_error,
    register_llm_health_tracker,
    unregister_llm_health_tracker,
)
from saas_agent.agent_runtime.model_router import (
    ResilientGatewayLlm,
    resolve_adk_model,
)
from saas_agent.config import Settings
from saas_agent.domain.models import AgentModel, AppCredentialModel


class _FakeStatusError(RuntimeError):
    def __init__(self, message: str, status_code: Optional[int] = None, body: Any = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class _FakeConnection(BaseLlmConnection):
    def __init__(self, label: str) -> None:
        self.label = label

    async def send_history(self, history: list[types.Content]) -> None:
        return None

    async def send_content(self, content: types.Content) -> None:
        return None

    async def send_realtime(self, blob: Any) -> None:
        return None

    async def send_context_update(self, *, system_instruction=None, tools=None) -> None:
        return None

    async def receive(self) -> AsyncGenerator[LlmResponse, None]:
        if False:  # pragma: no cover
            yield LlmResponse()

    async def close(self) -> None:
        return None


class _FakeDelegateLlm(BaseLlm):
    model: str
    _behavior: Any = None
    _calls: list[tuple[str, str]] = []
    _response_id: Optional[str] = None

    async def generate_content_async(
        self,
        llm_request: LlmRequest,
        stream: bool = False,
    ) -> AsyncGenerator[LlmResponse, None]:
        self._calls.append((self.model, getattr(llm_request, "model", "") or ""))
        result = self._behavior(llm_request, stream) if callable(self._behavior) else self._behavior
        if isinstance(result, BaseException):
            raise result
        if isinstance(result, list):
            for item in result:
                if isinstance(item, BaseException):
                    raise item
                yield item
            return
        meta = {"response_id": self._response_id} if self._response_id else None
        yield LlmResponse(
            content=types.Content(
                role="model",
                parts=[types.Part.from_text(text=f"from:{self.model}")],
            ),
            partial=False,
            turn_complete=True,
            interaction_id=self._response_id,
            custom_metadata=meta,
        )

    @asynccontextmanager
    async def connect(self, llm_request: LlmRequest) -> AsyncIterator[BaseLlmConnection]:
        self._calls.append((f"connect:{self.model}", getattr(llm_request, "model", "") or ""))
        result = self._behavior(llm_request, False) if callable(self._behavior) else self._behavior
        if isinstance(result, BaseException):
            raise result
        yield _FakeConnection(self.model)


def _make_request(
    prompt: str = "hello",
    *,
    previous_response_id: Optional[str] = None,
    resumption_handle: Optional[str] = None,
) -> LlmRequest:
    req = LlmRequest(
        model="gpt-5",
        contents=[types.Content(role="user", parts=[types.Part.from_text(text=prompt)])],
        config=types.GenerateContentConfig(),
        previous_interaction_id=previous_response_id,
    )
    if resumption_handle:
        req.live_connect_config = types.LiveConnectConfig(
            session_resumption=types.SessionResumptionConfig(handle=resumption_handle)
        )
    return req


def test_classify_llm_gateway_error_distinguishes_retriable_safety_and_model_errors() -> None:
    assert classify_llm_gateway_error(_FakeStatusError("service unavailable", 503)) == (True, True)
    assert classify_llm_gateway_error(_FakeStatusError("rate limit", 429)) == (True, True)
    assert classify_llm_gateway_error(_FakeStatusError("unauthorized", 401)) == (True, True)
    assert classify_llm_gateway_error(_FakeStatusError("No available accounts", 400)) == (True, True)
    assert classify_llm_gateway_error(TimeoutError("timed out")) == (True, True)
    assert classify_llm_gateway_error(
        _FakeStatusError("model_not_found: does not exist", 404)
    ) == (True, False)
    assert classify_llm_gateway_error(
        _FakeStatusError("content_policy_violation rejected by safety system", 400)
    ) == (False, False)
    assert classify_llm_gateway_error(
        _FakeStatusError("context_length_exceeded: maximum context length", 400)
    ) == (False, False)
    assert classify_llm_gateway_error(asyncio.CancelledError()) == (False, False)


async def test_platform_llm_failover_model_map_protocol_override_and_redis_cooldown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = Settings(
        _env_file=None,
        openai_api_key="sk-primary",
        openai_api_base="https://primary.example.test/v1",
        openai_api_fallbacks=[
            {
                "id": "fb-1",
                "name": "Backup 1",
                "gateway_provider": "openai_native",
                "api_base": "https://backup.example.test/v1",
                "api_key": "sk-backup",
                "priority": 200,
                "enabled": True,
                "model_map": {"gpt-5": "gpt-4.1-mapped", "*": "fallback-star"},
            }
        ],
        llm_gateway_cooldown_seconds=120,
    )
    tracker = LlmGatewayHealthTracker(settings=cfg)
    register_llm_health_tracker(cfg, tracker)
    try:
        built: list[tuple[str, str, Optional[str], Optional[str]]] = []
        calls: list[tuple[str, str]] = []
        primary_fail = True

        def _fake_single(*, model_provider, model_name, api_key=None, api_base=None, **kwargs):
            built.append((model_provider, model_name, api_key, api_base))
            is_primary = api_key == "sk-primary"

            def _behavior(_req, _stream):
                if is_primary and primary_fail:
                    raise _FakeStatusError("Upstream 503 unavailable", status_code=503)
                return None

            d = _FakeDelegateLlm(model=model_name)
            d._behavior = _behavior
            d._calls = calls
            return d

        monkeypatch.setattr(
            "saas_agent.agent_runtime.model_router._resolve_single_adk_model",
            _fake_single,
        )

        llm = resolve_adk_model(
            model_provider="openai_responses",
            model_name="gpt-5",
            settings=cfg,
        )
        assert isinstance(llm, ResilientGatewayLlm)
        # Verifies protocol override (openai_responses -> openai_native) & model_map
        assert built == [
            ("openai_responses", "gpt-5", "sk-primary", "https://primary.example.test/v1"),
            ("openai_native", "gpt-4.1-mapped", "sk-backup", "https://backup.example.test/v1"),
        ]

        # 1st call fails on primary -> fails over to backup -> puts primary in cooldown
        out1 = [r async for r in llm.generate_content_async(_make_request("hi 1"), stream=True)]
        assert out1[0].content.parts[0].text == "from:gpt-4.1-mapped"
        assert calls == [("gpt-5", "gpt-5"), ("gpt-4.1-mapped", "gpt-4.1-mapped")]

        # 2nd call skips cooled-down primary directly
        calls.clear()
        out2 = [r async for r in llm.generate_content_async(_make_request("hi 2"), stream=True)]
        assert out2[0].content.parts[0].text == "from:gpt-4.1-mapped"
        assert calls == [("gpt-4.1-mapped", "gpt-4.1-mapped")]

        # Reset cooldown restores primary
        await tracker.reset_health(channel_id="platform_primary:openai")
        primary_fail = False
        calls.clear()
        out3 = [r async for r in llm.generate_content_async(_make_request("hi 3"), stream=True)]
        assert out3[0].content.parts[0].text == "from:gpt-5"
        assert calls == [("gpt-5", "gpt-5")]

        # Wildcard "*" mapping applies for unmapped model names
        built.clear()
        llm_star = resolve_adk_model(
            model_provider="openai_responses",
            model_name="gpt-4o",
            settings=cfg,
        )
        assert isinstance(llm_star, ResilientGatewayLlm)
        assert built[1][1] == "fallback-star"

        # All gateways in cooldown still attempt failover and recover on success
        await tracker.record_failure("platform_primary:openai", "503 down")
        await tracker.record_failure("platform_fallback:openai:fb-1", "503 down")
        calls.clear()
        out_rec = [r async for r in llm.generate_content_async(_make_request("recover"), stream=False)]
        assert out_rec[0].content.parts[0].text == "from:gpt-5"
        health = await tracker.get_channels_health(["platform_primary:openai", "platform_fallback:openai:fb-1"])
        assert health["platform_primary:openai"]["status"] == "healthy"
    finally:
        unregister_llm_health_tracker(cfg)


async def test_midstream_error_and_non_failover_errors_and_outer_fallback_model_composition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = Settings(
        _env_file=None,
        openai_api_key="sk-primary",
        openai_api_fallbacks=[
            {
                "id": "fb-mid",
                "name": "Backup Mid",
                "api_base": "https://backup.example.test/v1",
                "api_key": "sk-backup",
                "priority": 200,
                "enabled": True,
                "model_map": {},
            }
        ],
        llm_gateway_cooldown_seconds=60,
    )
    tracker = LlmGatewayHealthTracker(settings=cfg)
    register_llm_health_tracker(cfg, tracker)
    try:
        calls: list[tuple[str, str]] = []
        mode = "midstream"

        def _fake_single(*, model_provider, model_name, api_key=None, **kwargs):
            is_primary = api_key == "sk-primary"

            def _behavior(_req, _stream):
                if not is_primary:
                    return None
                if mode == "midstream":
                    return [
                        LlmResponse(
                            content=types.Content(
                                role="model", parts=[types.Part.from_text(text="partial")]
                            ),
                            partial=True,
                        ),
                        _FakeStatusError("Upstream 503 midstream", status_code=503),
                    ]
                if mode == "safety":
                    return _FakeStatusError("content_policy_violation", status_code=400)
                if mode == "cancel":
                    return asyncio.CancelledError()
                return None

            d = _FakeDelegateLlm(model=model_name)
            d._behavior = _behavior
            d._calls = calls
            return d

        monkeypatch.setattr(
            "saas_agent.agent_runtime.model_router._resolve_single_adk_model",
            _fake_single,
        )

        # Composition with explicit agent fallback_models preserves ADK FallbackModel
        composed = resolve_adk_model(
            model_provider="openai_native",
            model_name="gpt-4o",
            fallback_models=["gpt-4o-mini"],
            settings=cfg,
        )
        assert isinstance(composed, FallbackModel)

        llm = resolve_adk_model(
            model_provider="openai_native",
            model_name="gpt-4o",
            settings=cfg,
        )
        assert isinstance(llm, ResilientGatewayLlm)

        # Mid-stream failure must NOT fail over after first chunk yielded
        with pytest.raises(_FakeStatusError, match="midstream"):
            async for _ in llm.generate_content_async(_make_request("m1"), stream=True):
                pass
        assert len(calls) == 1

        # Content safety rejection must NOT fail over and must NOT trigger cooldown
        await tracker.reset_health(channel_id="platform_primary:openai")
        mode = "safety"
        calls.clear()
        with pytest.raises(_FakeStatusError, match="content_policy_violation"):
            async for _ in llm.generate_content_async(_make_request("m2"), stream=False):
                pass
        assert len(calls) == 1
        snap = await tracker.get_channels_health(["platform_primary:openai"])
        assert snap["platform_primary:openai"]["status"] == "healthy"

        # CancelledError propagates immediately
        mode = "cancel"
        calls.clear()
        with pytest.raises(asyncio.CancelledError):
            async for _ in llm.generate_content_async(_make_request("m3"), stream=False):
                pass
        assert len(calls) == 1
    finally:
        unregister_llm_health_tracker(cfg)


async def test_sticky_live_resumption_and_responses_previous_response_id() -> None:
    cfg = Settings(_env_file=None, llm_gateway_cooldown_seconds=60)
    tracker = LlmGatewayHealthTracker(settings=cfg)

    calls: list[tuple[str, str]] = []
    d1 = _FakeDelegateLlm(model="primary-model")
    d1._calls = calls
    d1._response_id = "resp_primary_1"
    d1_fail = False

    def _d1_beh(_req, _stream):
        if d1_fail:
            raise _FakeStatusError("503 down", status_code=503)
        return None

    d1._behavior = _d1_beh

    d2 = _FakeDelegateLlm(model="backup-model")
    d2._calls = calls
    d2._response_id = "resp_backup_2"

    ep1 = LlmGatewayEndpoint(
        channel_id="ch-1",
        channel_name="Primary",
        source="platform_primary",
        provider="openai_responses",
        api_key="k1",
        api_base="https://p1.test/v1",
        upstream_model_name="primary-model",
    )
    ep2 = LlmGatewayEndpoint(
        channel_id="ch-2",
        channel_name="Backup",
        source="platform_fallback",
        provider="openai_responses",
        api_key="k2",
        api_base="https://p2.test/v1",
        upstream_model_name="backup-model",
    )

    llm = ResilientGatewayLlm(model="gpt-5")
    llm._endpoints = [ep1, ep2]
    llm._delegates = [d1, d2]
    llm._health_tracker = tracker

    # 1. Sticky Responses previous_response_id pins to backup even after primary is healthy
    d1_fail = True
    out = [r async for r in llm.generate_content_async(_make_request("turn 1"), stream=False)]
    assert out[0].custom_metadata == {"response_id": "resp_backup_2"}

    d1_fail = False
    await tracker.reset_health(channel_id="ch-1")
    calls.clear()
    out2 = [
        r
        async for r in llm.generate_content_async(
            _make_request("turn 2", previous_response_id="resp_backup_2"),
            stream=False,
        )
    ]
    assert out2[0].content.parts[0].text == "from:backup-model"
    assert calls == [("backup-model", "backup-model")]

    # 2. Sticky Live resumption handle pins to the gateway that opened the session
    d1_fail = True
    calls.clear()
    live_req = _make_request("live 1")
    async with llm.connect(live_req) as conn:
        assert isinstance(conn, _FakeConnection)
        assert conn.label == "backup-model"

    d1_fail = False
    await tracker.reset_health(channel_id="ch-1")
    calls.clear()
    live_req.live_connect_config = types.LiveConnectConfig(
        session_resumption=types.SessionResumptionConfig(handle="resume-tok-xyz")
    )
    async with llm.connect(live_req) as conn2:
        assert isinstance(conn2, _FakeConnection)
        assert conn2.label == "backup-model"
    assert calls == [("connect:backup-model", "backup-model")]


async def test_app_private_byok_multi_gateway_failover_delete_and_health_reset(
    app_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, client = app_client
    app.state.settings.llm_gateway_cooldown_seconds = 120
    tracker = app.state.llm_gateway_health
    await tracker.reset_health()

    boot = (
        await client.post(
            "/v1/apps",
            json={"slug": f"llm-byok-fo-{uuid.uuid4().hex[:6]}", "name": "LLM BYOK FO"},
        )
    ).json()
    app_id = uuid.UUID(boot["app_id"])
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    # Lifted unique index allows TWO credentials for identical provider ("openai_native")
    c1 = await client.post(
        "/v1/credentials",
        headers=headers,
        json={
            "provider": "openai_native",
            "name": "primary-gw",
            "priority": 100,
            "api_key": "sk-app-byok-1",
            "api_base": "https://byok1.example.test/v1",
        },
    )
    assert c1.status_code == 201, c1.text
    c1_id = c1.json()["id"]

    c2 = await client.post(
        "/v1/credentials",
        headers=headers,
        json={
            "provider": "openai_native",
            "name": "backup-gw",
            "priority": 200,
            "api_key": "sk-app-byok-2",
            "api_base": "https://byok2.example.test/v1",
            "model_map": {"gpt-4o": "gpt-4o-backup"},
        },
    )
    assert c2.status_code == 201, c2.text
    c2_id = c2.json()["id"]
    assert c1_id != c2_id

    # Verify prepare_agent_runtime_context returns ProviderCredentialsMap with full pool
    agent_model = AgentModel(
        id=uuid.uuid4(),
        app_id=app_id,
        slug="fo-agent",
        name="FO Agent",
        model_provider="openai_native",
        model_name="gpt-4o",
        config={},
    )
    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        eff_agent, root_k, root_b, tree_creds = (
            await app.state.coordinator.prepare_agent_runtime_context(
                db_sess,
                app_id=app_id,
                agent_model=agent_model,
            )
        )
    assert root_k == "sk-app-byok-1"
    assert root_b == "https://byok1.example.test/v1"
    assert isinstance(tree_creds, ProviderCredentialsMap)
    pool = tree_creds.get_pool("openai_native", "gpt-4o")
    assert [ep.upstream_model_name for ep in pool] == ["gpt-4o", "gpt-4o-backup"]
    assert [ep.api_key for ep in pool] == ["sk-app-byok-1", "sk-app-byok-2"]

    # Simulate failover through resolve_adk_model -> triggers cooldown on c1
    calls: list[tuple[str, str]] = []

    def _fake_single(*, model_provider, model_name, api_key=None, **kwargs):
        d = _FakeDelegateLlm(model=model_name)
        d._calls = calls
        d._behavior = (
            _FakeStatusError("503 primary byok down", status_code=503)
            if api_key == "sk-app-byok-1"
            else None
        )
        return d

    monkeypatch.setattr(
        "saas_agent.agent_runtime.model_router._resolve_single_adk_model",
        _fake_single,
    )
    llm = resolve_adk_model(
        model_provider=eff_agent.model_provider,
        model_name=eff_agent.model_name,
        api_key=root_k,
        api_base=root_b,
        provider_credentials=tree_creds,
        settings=app.state.settings,
    )
    assert isinstance(llm, ResilientGatewayLlm)
    out = [r async for r in llm.generate_content_async(_make_request("test"), stream=False)]
    assert out[0].content.parts[0].text == "from:gpt-4o-backup"
    assert calls == [("gpt-4o", "gpt-4o"), ("gpt-4o-backup", "gpt-4o-backup")]

    # GET /v1/credentials reports cooldown on c1 and healthy on c2
    listed = (await client.get("/v1/credentials", headers=headers)).json()
    by_id = {row["id"]: row for row in listed}
    assert by_id[c1_id]["health"]["status"] == "cooldown"
    assert by_id[c2_id]["health"]["status"] == "healthy"

    # Reset health on c1 restores healthy status
    rst = await client.post(f"/v1/credentials/{c1_id}/reset-health", headers=headers)
    assert rst.status_code == 200, rst.text
    assert rst.json()["health"]["status"] == "healthy"

    # Deleting by UUID removes ONLY that single row, leaving c2 intact
    del_one = await client.delete(f"/v1/credentials/{c1_id}", headers=headers)
    assert del_one.status_code == 204
    remaining = (await client.get("/v1/credentials", headers=headers)).json()
    assert [row["id"] for row in remaining] == [c2_id]

    # Backward-compatible delete by provider removes remaining rows
    del_prov = await client.delete("/v1/credentials/openai_native", headers=headers)
    assert del_prov.status_code == 204
    assert (await client.get("/v1/credentials", headers=headers)).json() == []
