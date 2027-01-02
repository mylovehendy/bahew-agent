"""Phase 3 regression tests: billing/metering accuracy, A2A closure, ModelConsult, & model/Live adapters."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import sys
from types import SimpleNamespace
from typing import Any, AsyncGenerator
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

from google.adk.events.event import Event as ADKEvent
from google.adk.events.event_actions import EventActions
from google.adk.integrations.openai._openai_common import OpenAIGenerateContentConfig
from google.adk.models import FallbackModel
from google.adk.models.anthropic_llm import AnthropicGenerateContentConfig
from google.adk.models.base_llm import BaseLlm, LlmCapabilities
from google.adk.models.llm_request import LlmRequest, _is_transient_user_content
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins import LoggingPlugin
from google.adk.tools.model_consult import ModelConsultTool
from google.genai import types
import pytest

from saas_agent.agent_runtime.a2a_server import (
    _finalize_a2a_run,
    _sanitize_adk_event_for_a2a,
)
from saas_agent.agent_runtime.builtin_tools import (
    load_artifacts_tool,
    resolve_builtin_tools,
    resolve_configured_tools,
)
from saas_agent.agent_runtime.guardrails import apply_graceful_halt
from saas_agent.agent_runtime.llm_gateway_health import classify_llm_gateway_error
from saas_agent.agent_runtime.mcp_skills import SaasLoadMcpResourceTool
from saas_agent.agent_runtime.model_router import (
    ResilientGatewayLlm,
    _MeteredAuxiliaryLlm,
    _MeteredCascadeReasoningLlm,
    _get_saas_openai_llm_cls,
    _restore_llm_request,
    _snapshot_llm_request,
    resolve_adk_model,
)
from saas_agent.agent_runtime.plugins import (
    SaasLoggingPlugin,
    TokenUsageTotals,
    UsageMeteringPlugin,
    _COMPACTION_OBSERVER_CTX,
    _parse_usage_metadata_counts,
    bind_cascade_usage_totals,
    bind_compaction_observer,
    build_plugin_from_spec,
)
from saas_agent.agent_runtime.prompt_reminders import VolatileReminderPlugin
from saas_agent.agent_runtime.realtime_llm_adapter import OpenAIRealtimeConnection
from saas_agent.agent_runtime.runner.node_builder import _NodeBuilderMixin
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError
from saas_agent.domain.models import AdkSessionBindingModel, AgentModel


def _make_agent(
    *,
    provider: str = "openai",
    model_name: str = "gpt-4o",
    config: dict[str, Any] | None = None,
) -> AgentModel:
    return AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug="p3-test",
        name="p3_test",
        model_provider=provider,
        model_name=model_name,
        config=config or {},
    )


def _make_binding(agent: AgentModel) -> AdkSessionBindingModel:
    uid = uuid.uuid4()
    return AdkSessionBindingModel(
        id=uuid.uuid4(),
        app_id=agent.app_id,
        user_id=uid,
        conversation_id=uuid.uuid4(),
        agent_id=agent.id,
        adk_app_name=f"app_{agent.app_id.hex}_a_{agent.id.hex}",
        adk_user_id=f"app_{agent.app_id.hex}_u_{uid.hex}",
        adk_session_id="sess-p3",
    )


# ---------------------------------------------------------------------------
# Step 1: A2A wallet deduction & sanitization
# ---------------------------------------------------------------------------
def test_a2a_sanitize_event_strips_thoughts_and_internal_state() -> None:
    agent_default = _make_agent()
    ev = ADKEvent(
        author="agent",
        invocation_id="inv1",
        content=types.Content(
            role="model",
            parts=[
                types.Part(text="secret chain", thought=True),
                types.Part.from_text(text="public answer"),
            ],
        ),
        actions=EventActions(
            state_delta={"_ag_ui_open_interrupts": {"x": 1}, "user:theme": "dark"}
        ),
    )
    sanitized = _sanitize_adk_event_for_a2a(ev, agent_default)
    assert [p.text for p in sanitized.content.parts] == ["public answer"]
    assert sanitized.actions.state_delta == {"user:theme": "dark"}

    # When reasoning.supported=True, thought parts are preserved
    agent_reasoning = _make_agent(config={"capabilities": {"reasoning": {"supported": True}}})
    sanitized_r = _sanitize_adk_event_for_a2a(ev, agent_reasoning)
    assert len(sanitized_r.content.parts) == 2
    assert sanitized_r.actions.state_delta == {"user:theme": "dark"}


@pytest.mark.asyncio
async def test_a2a_finalize_deducts_wallet_and_skips_for_byok(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _make_agent()
    binding = _make_binding(agent)
    totals = TokenUsageTotals(prompt_tokens=100, completion_tokens=50, total_tokens=150)

    deduct_mock = AsyncMock(return_value=(uuid.uuid4(), True))
    trial_mock = AsyncMock()
    db_sess = MagicMock()

    class _FakeDbCtx:
        async def __aenter__(self):
            return db_sess

        async def __aexit__(self, *_a):
            return None

    fake_db = SimpleNamespace(session=lambda **_kw: _FakeDbCtx())
    fake_repo = SimpleNamespace(
        set_adk_invocation_id=AsyncMock(),
        mark_completed=AsyncMock(),
        mark_cancelled=AsyncMock(),
        mark_failed=AsyncMock(),
        mark_paused=AsyncMock(),
    )
    fake_coord = SimpleNamespace(
        _rate_limiter=SimpleNamespace(
            record_tokens_consumed=AsyncMock(),
            record_trial_tokens_consumed=trial_mock,
        ),
        _maybe_enqueue_memory_ingestion=AsyncMock(),
    )

    monkeypatch.setattr("saas_agent.agent_runtime.a2a_server.RunRepository", lambda _s: fake_repo)
    monkeypatch.setattr("saas_agent.agent_runtime.a2a_server.record_usage_records_and_wallet", lambda *_a, **_kw: None)
    monkeypatch.setattr("saas_agent.agent_runtime.a2a_server._deduct_wallet_usage_credits", deduct_mock)

    state = await _finalize_a2a_run(
        db_manager=fake_db,  # type: ignore[arg-type]
        coordinator=fake_coord,  # type: ignore[arg-type]
        agent=agent,
        app_id=agent.app_id,
        user_id=binding.user_id,
        conversation_id=binding.conversation_id,
        run_id=uuid.uuid4(),
        binding=binding,
        adk_invocation_id="inv-a2a",
        usage_totals=totals,
        unanswered_lro={},
        error_info=None,
        used_byok=False,
    )
    assert state == "completed"
    assert deduct_mock.await_args.kwargs["used_byok"] is False
    trial_mock.assert_awaited_once()

    # BYOK run passes used_byok=True
    await _finalize_a2a_run(
        db_manager=fake_db,  # type: ignore[arg-type]
        coordinator=fake_coord,  # type: ignore[arg-type]
        agent=agent,
        app_id=agent.app_id,
        user_id=binding.user_id,
        conversation_id=binding.conversation_id,
        run_id=uuid.uuid4(),
        binding=binding,
        adk_invocation_id="inv-a2a-2",
        usage_totals=totals,
        unanswered_lro={},
        error_info=None,
        used_byok=True,
    )
    assert deduct_mock.await_args.kwargs["used_byok"] is True


# ---------------------------------------------------------------------------
# Step 2: ModelConsultTool BYOK routing, SSRF guard & metering
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_model_consult_byok_ssrf_and_metering() -> None:
    settings = Settings(environment="development", allow_mock_model_fallback=True, allow_private_remote_urls=False)

    # 1. Bare "model_consult" routes through resolved provider and wraps in _MeteredAuxiliaryLlm
    tools = resolve_builtin_tools(
        ["model_consult"],
        model_provider="mock",
        default_model_name="mock-adv",
        settings=settings,
    )
    assert len(tools) == 1
    assert isinstance(tools[0], ModelConsultTool)
    assert isinstance(tools[0].advisor_model, _MeteredAuxiliaryLlm)
    assert tools[0].advisor_model.model == "mock-adv"

    # 2. SSRF guard blocks private api_base
    with pytest.raises(DomainError):
        resolve_configured_tools(
            {"model_consult": {"model_provider": "openai", "model": "gpt-4o", "api_base": "http://127.0.0.1:9999/v1"}},
            settings=settings,
            model_provider="openai",
        )

    # 3. _MeteredAuxiliaryLlm accumulates advisor usage into active TokenUsageTotals
    class _FakeAdvisorLlm(BaseLlm):
        model: str = "fake-advisor"

        @property
        def capabilities(self) -> LlmCapabilities:
            return LlmCapabilities(output_schema_and_tools=True)

        async def generate_content_async(
            self, llm_request: LlmRequest, stream: bool = False
        ) -> AsyncGenerator[LlmResponse, None]:
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part.from_text(text="advice")]),
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=30, candidates_token_count=12, total_token_count=42
                ),
            )

    proxy = _MeteredAuxiliaryLlm(inner=_FakeAdvisorLlm())
    assert proxy.capabilities.output_schema_and_tools is True
    totals = TokenUsageTotals()
    with bind_compaction_observer(usage_totals=totals, app_id="app-p3"):
        async for _ in proxy.generate_content_async(LlmRequest()):
            pass
    assert totals.prompt_tokens == 30
    assert totals.completion_tokens == 12
    assert totals.total_tokens == 42


# ---------------------------------------------------------------------------
# Step 3: CascadeLive double-count, UsageMeteringPlugin, Realtime, Logging
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_cascade_live_no_double_count_on_fc_and_error() -> None:
    class _CapLlm(BaseLlm):
        model: str = "cap-llm"
        mode_kind: str = "text"

        @property
        def capabilities(self) -> LlmCapabilities:
            return LlmCapabilities(output_schema_and_tools=True)

        async def generate_content_async(
            self, llm_request: LlmRequest, stream: bool = False
        ) -> AsyncGenerator[LlmResponse, None]:
            um = types.GenerateContentResponseUsageMetadata(
                prompt_token_count=50, candidates_token_count=10, total_token_count=60
            )
            if self.mode_kind == "fc":
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[types.Part(function_call=types.FunctionCall(name="ping", args={}))],
                    ),
                    partial=False,
                    usage_metadata=um,
                )
            elif self.mode_kind == "error":
                yield LlmResponse(error_code="UPSTREAM", error_message="boom", usage_metadata=um)
            else:
                yield LlmResponse(
                    content=types.Content(role="model", parts=[types.Part.from_text(text="hi")]),
                    partial=False,
                    usage_metadata=um,
                )

    # Spoken text turn -> counted once by _MeteredCascadeReasoningLlm
    totals = TokenUsageTotals()
    with bind_cascade_usage_totals(totals):
        p_txt = _MeteredCascadeReasoningLlm(inner=_CapLlm(mode_kind="text"))
        assert p_txt.capabilities.output_schema_and_tools is True
        async for _ in p_txt.generate_content_async(LlmRequest()):
            pass
    assert totals.total_tokens == 60

    # Tool-call turn -> skipped by proxy because on_event_callback receives Event.usage_metadata
    totals_fc = TokenUsageTotals()
    with bind_cascade_usage_totals(totals_fc):
        p_fc = _MeteredCascadeReasoningLlm(inner=_CapLlm(mode_kind="fc"))
        async for _ in p_fc.generate_content_async(LlmRequest()):
            pass
    assert totals_fc.total_tokens == 0

    # Error turn -> skipped by proxy for same reason
    totals_err = TokenUsageTotals()
    with bind_cascade_usage_totals(totals_err):
        p_err = _MeteredCascadeReasoningLlm(inner=_CapLlm(mode_kind="error"))
        async for _ in p_err.generate_content_async(LlmRequest()):
            pass
    assert totals_err.total_tokens == 0


@pytest.mark.asyncio
async def test_usage_metering_tool_use_tokens_cleanup_and_logging_plugin(caplog: pytest.LogCaptureFixture) -> None:
    usage = types.GenerateContentResponseUsageMetadata(
        prompt_token_count=100,
        tool_use_prompt_token_count=25,
        candidates_token_count=20,
        thoughts_token_count=5,
        total_token_count=150,
    )
    p, out, tot, r, c = _parse_usage_metadata_counts(usage)
    assert p == 125
    assert out == 25
    assert tot == 150
    assert r == 5
    assert c is None

    plugin = UsageMeteringPlugin()
    inv_ctx = SimpleNamespace(
        agent=SimpleNamespace(name="ag1"),
        branch="b1",
        invocation_id="inv1",
        run_config=SimpleNamespace(streaming_mode=None),
    )
    cb_ctx = SimpleNamespace(_invocation_context=inv_ctx)

    # ContextVar token is set and released in after_run_callback
    assert _COMPACTION_OBSERVER_CTX.get() is None
    await plugin.before_run_callback(invocation_context=inv_ctx)  # type: ignore[arg-type]
    assert _COMPACTION_OBSERVER_CTX.get() is not None
    await plugin.after_run_callback(invocation_context=inv_ctx)  # type: ignore[arg-type]
    assert _COMPACTION_OBSERVER_CTX.get() is None

    # on_model_error_callback pops stale start timestamp
    await plugin.before_model_callback(callback_context=cb_ctx, llm_request=LlmRequest())  # type: ignore[arg-type]
    assert ("b1", "ag1") in plugin._llm_call_starts
    await plugin.on_model_error_callback(
        callback_context=cb_ctx,  # type: ignore[arg-type]
        llm_request=LlmRequest(),
        error=RuntimeError("boom"),
    )
    assert ("b1", "ag1") not in plugin._llm_call_starts

    # _counted_live_event_ids is bounded
    live_ctx = SimpleNamespace(run_config=SimpleNamespace(streaming_mode=None))
    from google.adk.agents.run_config import StreamingMode
    live_ctx.run_config.streaming_mode = StreamingMode.BIDI
    for i in range(plugin._MAX_COUNTED_LIVE_EVENT_IDS + 20):
        ev = SimpleNamespace(id=f"ev-{i}", partial=False, usage_metadata=usage)
        await plugin.on_event_callback(invocation_context=live_ctx, event=ev)  # type: ignore[arg-type]
    assert len(plugin._counted_live_event_ids) == plugin._MAX_COUNTED_LIVE_EVENT_IDS

    # SaasLoggingPlugin uses logger.info instead of print()
    log_plugin = build_plugin_from_spec("logging")
    assert isinstance(log_plugin, SaasLoggingPlugin)
    assert isinstance(log_plugin, LoggingPlugin)
    with patch("builtins.print") as mock_print, caplog.at_level(logging.INFO):
        log_plugin._log("structured hello")
    mock_print.assert_not_called()
    assert any("structured hello" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_openai_realtime_usage_status_and_live_input() -> None:
    conn = OpenAIRealtimeConnection(
        llm_request=LlmRequest(),
        model="gpt-realtime",
        api_key="sk-test",
    )
    # 1. cached + reasoning without double counting
    resps = conn._map_server_event(
        {
            "type": "response.done",
            "response": {
                "status": "completed",
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 50,
                    "total_tokens": 150,
                    "input_token_details": {"cached_tokens": 40},
                    "output_token_details": {"reasoning_tokens": 20},
                },
            },
        }
    )
    assert len(resps) == 1
    p, out, tot, r, cached = _parse_usage_metadata_counts(resps[0].usage_metadata)
    assert (p, out, tot, r, cached) == (100, 50, 150, 20, 40)

    # 2. cancelled & incomplete statuses
    canc = conn._map_server_event({"type": "response.done", "response": {"status": "cancelled"}})
    assert canc[0].interrupted is True
    inc_max = conn._map_server_event(
        {"type": "response.done", "response": {"status": "incomplete", "status_details": {"reason": "max_output_tokens"}}}
    )
    assert inc_max[0].finish_reason == types.FinishReason.MAX_TOKENS
    inc_sf = conn._map_server_event(
        {"type": "response.done", "response": {"status": "incomplete", "status_details": {"reason": "content_filter"}}}
    )
    assert inc_sf[0].finish_reason == types.FinishReason.SAFETY

    # 3. Non-JSON-native function_response & LiveClientRealtimeInput(audio/video/text)
    sent: list[dict[str, Any]] = []
    async def _fake_send(payload: dict[str, Any]) -> None:
        sent.append(payload)
    conn._send_json = _fake_send  # type: ignore[method-assign]

    await conn._send_content_impl(
        types.Content(
            role="user",
            parts=[
                types.Part(
                    function_response=types.FunctionResponse(
                        id="c1",
                        name="t",
                        response={"when": dt.date(2027, 1, 2)},
                    )
                )
            ],
        ),
        trigger_response=False,
    )
    assert "2027-01-02" in sent[-1]["item"]["output"]

    await conn.send_realtime(types.LiveClientRealtimeInput(text="hello live"))
    assert sent[-1]["type"] == "response.create"
    await conn.send_realtime(
        types.LiveClientRealtimeInput(audio=types.Blob(data=b"\x01\x02", mime_type="audio/pcm"))
    )
    assert sent[-1]["type"] == "input_audio_buffer.append"


# ---------------------------------------------------------------------------
# Step 4: ResilientGatewayLlm, LiteLLM 500, 408, configs, transient & malformed JSON
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_resilient_gateway_litellm_500_408_and_malformed_json(monkeypatch: pytest.MonkeyPatch) -> None:
    class _StubDelegate(BaseLlm):
        model: str = "d1"
        supports_both: bool = True

        @property
        def capabilities(self) -> LlmCapabilities:
            return LlmCapabilities(output_schema_and_tools=self.supports_both)

        async def generate_content_async(
            self, llm_request: LlmRequest, stream: bool = False
        ) -> AsyncGenerator[LlmResponse, None]:
            yield LlmResponse()

    gw = ResilientGatewayLlm(model="alias")
    gw._delegates = [_StubDelegate(supports_both=True), _StubDelegate(supports_both=False)]
    assert gw.capabilities.output_schema_and_tools is False

    # Deep copy snapshot restores contents & live_connect_config
    req = LlmRequest(
        model="m1",
        contents=[types.Content(role="user", parts=[types.Part.from_text(text="orig")])],
        live_connect_config=types.LiveConnectConfig(response_modalities=[types.Modality.AUDIO]),
    )
    snap = _snapshot_llm_request(req)
    req.contents[0].parts[0].text = "mutated"
    req.live_connect_config.response_modalities = [types.Modality.TEXT]
    _restore_llm_request(req, snap)
    assert req.contents[0].parts[0].text == "orig"
    assert req.live_connect_config.response_modalities == [types.Modality.AUDIO]

    # LiteLLM APIResponseValidationError must NOT fail over / double-bill
    class _FakeAPIResponseValidationError(Exception):
        status_code = 500

    fake_litellm = SimpleNamespace(
        exceptions=SimpleNamespace(APIResponseValidationError=_FakeAPIResponseValidationError)
    )
    monkeypatch.setitem(sys.modules, "litellm", fake_litellm)
    assert classify_llm_gateway_error(_FakeAPIResponseValidationError("bad schema")) == (False, False)

    # Default FallbackModel includes 408
    settings = Settings(environment="development", allow_mock_model_fallback=True)
    fb = resolve_adk_model(
        model_provider="mock",
        model_name="mock-1",
        fallback_models=["mock-2"],
        settings=settings,
    )
    assert isinstance(fb, FallbackModel)
    assert 408 in fb.retriable_status_codes
    assert 529 in fb.retriable_status_codes

    # Provider-specific GenerateContentConfig subclasses preserve effort
    anth_cfg = _NodeBuilderMixin._build_generate_content_config(
        None,
        {"generate_content_config": {"effort": "high"}},
        model_provider="anthropic_native",
        model_name="claude-sonnet-4-5",
    )
    assert isinstance(anth_cfg, AnthropicGenerateContentConfig)
    assert anth_cfg.effort == "high"

    oai_cfg = _NodeBuilderMixin._build_generate_content_config(
        None,
        {"generate_content_config": {"effort": "medium"}},
        model_provider="openai_native",
        model_name="gpt-5",
    )
    assert isinstance(oai_cfg, OpenAIGenerateContentConfig)
    assert oai_cfg.effort == "medium"

    # Malformed tool call JSON yields MALFORMED_FUNCTION_CALL instead of executing with {}
    saas_oai_cls = _get_saas_openai_llm_cls()

    async def _bad_stream():
        yield SimpleNamespace(
            usage=None,
            choices=[
                SimpleNamespace(
                    finish_reason=None,
                    delta=SimpleNamespace(
                        content=None,
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id="tc_bad",
                                function=SimpleNamespace(name="calc", arguments="{broken"),
                            )
                        ],
                    ),
                )
            ],
        )
        yield SimpleNamespace(
            usage=None,
            choices=[
                SimpleNamespace(finish_reason="tool_calls", delta=SimpleNamespace(content=None, tool_calls=None))
            ],
        )

    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=_bad_stream())))
    )
    llm_obj = saas_oai_cls(model="gpt-4o", api_key="sk-test")
    llm_obj._openai_client = fake_client
    out = [r async for r in llm_obj._generate_content_streaming({"model": "gpt-4o", "messages": []})]
    assert out[-1].finish_reason == types.FinishReason.MALFORMED_FUNCTION_CALL
    assert out[-1].error_code == "MALFORMED_FUNCTION_CALL"


@pytest.mark.asyncio
async def test_transient_user_content_markers() -> None:
    # 1. SaasLoadArtifactsTool inserts via _insert_transient_user_content
    class _ArtCtx:
        async def list_artifacts(self) -> list[str]:
            return ["a.txt"]

        async def load_artifact(self, name: str) -> types.Part | None:
            return types.Part.from_text(text="body")

    req_art = LlmRequest(
        contents=[
            types.Content(
                role="user",
                parts=[types.Part(function_response=types.FunctionResponse(name="load_artifacts", response={"artifact_names": ["a.txt"]}))],
            ),
            types.Content(role="user", parts=[types.Part.from_text(text="latest user")]),
        ]
    )
    await load_artifacts_tool.process_llm_request(tool_context=_ArtCtx(), llm_request=req_art)  # type: ignore[arg-type]
    assert any(_is_transient_user_content(req_art, c) for c in req_art.contents)

    # 2. SaasLoadMcpResourceTool inserts via _insert_transient_user_content
    fake_ts = SimpleNamespace(
        list_resources=AsyncMock(return_value=["res://1"]),
        read_resource=AsyncMock(return_value=[SimpleNamespace(text="res-body", blob=None, mime_type="text/plain")]),
    )
    mcp_tool = SaasLoadMcpResourceTool(mcp_toolset=fake_ts)  # type: ignore[arg-type]
    req_mcp = LlmRequest(
        contents=[
            types.Content(
                role="user",
                parts=[types.Part(function_response=types.FunctionResponse(name="load_mcp_resource", response={"resource_names": ["res://1"]}))],
            ),
            types.Content(role="user", parts=[types.Part.from_text(text="latest user")]),
        ]
    )
    await mcp_tool.process_llm_request(tool_context=SimpleNamespace(), llm_request=req_mcp)  # type: ignore[arg-type]
    assert any(_is_transient_user_content(req_mcp, c) for c in req_mcp.contents)

    # 3. VolatileReminderPlugin & apply_graceful_halt keep tail position AND mark transient
    req_rem = LlmRequest(contents=[types.Content(role="user", parts=[types.Part.from_text(text="hi")])])
    await VolatileReminderPlugin(include_date=True, include_user_profile=False).before_model_callback(
        callback_context=SimpleNamespace(state={}),  # type: ignore[arg-type]
        llm_request=req_rem,
    )
    assert "<system-reminder>" in (req_rem.contents[-1].parts[0].text or "")
    assert _is_transient_user_content(req_rem, req_rem.contents[-1])

    req_halt = LlmRequest(contents=[types.Content(role="user", parts=[types.Part.from_text(text="hi")])])
    apply_graceful_halt(req_halt, reason="limit")
    assert "<system-reminder>" in (req_halt.contents[-1].parts[0].text or "")
    assert _is_transient_user_content(req_halt, req_halt.contents[-1])
