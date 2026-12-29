"""Stage 2 verification: memory preload char cap, compaction window_fraction, and tool description cleandoc."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid

from google.adk.models.llm_request import LlmRequest
from google.genai import types
from pydantic import ValidationError
import pytest

from saas_agent.agent_runtime.agent_spec import (
    EventsCompactionSpec,
    validate_agent_config_payload,
)
from saas_agent.agent_runtime.model_router import (
    DEFAULT_MODEL_CONTEXT_WINDOW,
    compute_compaction_token_threshold,
    resolve_model_context_window,
)
from saas_agent.agent_runtime.plugins import (
    AguiProtocolBridgePlugin,
    SubagentEventTracker,
    normalize_tool_descriptions,
)
from saas_agent.agent_runtime.runner.app_assembly import _AppAssemblyMixin
from saas_agent.agent_runtime.session_adapter import (
    format_adk_app_name,
    format_adk_user_id,
)
from saas_agent.config import Settings
from saas_agent.memory_engine.postgres_memory_service import (
    PostgresMemoryService,
    _PRELOAD_TRUNCATED_SUFFIX,
)


def _make_memory_record(content: str, *, category: str = "fact") -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        content=content,
        category=category,
        importance=0.9,
        metadata_json={"author": "user"},
        updated_at=datetime.now(timezone.utc),
    )


@pytest.mark.asyncio
async def test_postgres_memory_service_search_memory_enforces_preload_char_cap() -> None:
    app_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    user_id = uuid.uuid4()
    app_name = format_adk_app_name(app_id, agent_id)
    adk_uid = format_adk_user_id(app_id, user_id)

    svc = PostgresMemoryService(
        db_manager=MagicMock(),
        settings=Settings(memory_search_top_k=8),
        preload_max_chars=250,
    )

    records = [
        (_make_memory_record("A" * 120), 0.95),
        (_make_memory_record("B" * 100), 0.90),  # remaining=130 -> fits
        (_make_memory_record("C" * 120), 0.85),  # remaining=30 (<64) -> dropped cleanly
    ]
    svc.search_user_memories = AsyncMock(return_value=records)  # type: ignore[method-assign]

    resp = await svc.search_memory(app_name=app_name, user_id=adk_uid, query="prefs")
    assert len(resp.memories) == 2
    texts = [m.content.parts[0].text for m in resp.memories]
    assert texts[0] == "A" * 120
    assert texts[1] == "B" * 100
    assert sum(len(t) for t in texts) <= 250

    # Single oversized record is truncated cleanly with suffix and stays within cap
    svc_single = PostgresMemoryService(
        db_manager=MagicMock(),
        settings=Settings(memory_search_top_k=8),
        preload_max_chars=100,
    )
    svc_single.search_user_memories = AsyncMock(  # type: ignore[method-assign]
        return_value=[(_make_memory_record("Z" * 500), 0.99)]
    )
    resp_single = await svc_single.search_memory(
        app_name=app_name, user_id=adk_uid, query="big"
    )
    assert len(resp_single.memories) == 1
    truncated_text = resp_single.memories[0].content.parts[0].text
    assert len(truncated_text) <= 100
    assert truncated_text.endswith(_PRELOAD_TRUNCATED_SUFFIX)

    # Under budget: verbatim entries untouched
    svc_small = PostgresMemoryService(
        db_manager=MagicMock(),
        settings=Settings(memory_search_top_k=8),
        preload_max_chars=4000,
    )
    svc_small.search_user_memories = AsyncMock(  # type: ignore[method-assign]
        return_value=[(_make_memory_record("likes dark mode"), 0.9)]
    )
    resp_small = await svc_small.search_memory(
        app_name=app_name, user_id=adk_uid, query="theme"
    )
    assert [m.content.parts[0].text for m in resp_small.memories] == ["likes dark mode"]


def test_resolve_model_context_window_and_threshold() -> None:
    assert resolve_model_context_window("gemini", "gemini-2.5-flash") == 1_000_000
    assert resolve_model_context_window("openai_responses", "gpt-4.1") == 1_000_000
    assert resolve_model_context_window("openai_responses", "gpt-5") == 400_000
    assert resolve_model_context_window("anthropic", "claude-sonnet-4-20250514") == 200_000
    assert resolve_model_context_window("openai", "openai/gpt-4o") == 128_000
    assert resolve_model_context_window("deepseek", "deepseek-chat") == 128_000
    assert (
        resolve_model_context_window("openai_compatible", "custom-local-llm")
        == DEFAULT_MODEL_CONTEXT_WINDOW
    )
    assert (
        resolve_model_context_window(
            "openai_compatible", "custom-local-llm", explicit_override=64_000
        )
        == 64_000
    )

    assert (
        compute_compaction_token_threshold(
            "gemini", "gemini-2.5-flash", window_fraction=0.75
        )
        == 750_000
    )
    assert (
        compute_compaction_token_threshold(
            "openai", "openai/gpt-4o", window_fraction=0.75
        )
        == 96_000
    )
    with pytest.raises(ValueError, match="between 0 and 1"):
        compute_compaction_token_threshold(
            "gemini", "gemini-2.5-flash", window_fraction=1.0
        )


def test_events_compaction_spec_window_fraction_validation() -> None:
    validate_agent_config_payload(
        config={
            "events_compaction": {
                "window_fraction": 0.75,
                "event_retention_size": 6,
            }
        }
    )
    validate_agent_config_payload(
        config={
            "events_compaction": {
                "window_fraction": 0.5,
                "model_context_window": 200_000,
            }
        }
    )

    for bad_payload in (
        {"window_fraction": 0.0},
        {"window_fraction": 1.0},
        {"token_threshold": 4000, "window_fraction": 0.75},
        {"model_context_window": 200_000, "compaction_interval": 3},
        {"enabled": True},
        {"event_retention_size": 4},
    ):
        with pytest.raises(ValidationError):
            EventsCompactionSpec.model_validate(bad_payload)


def test_build_compaction_config_resolves_window_fraction() -> None:
    class _StubAssembler(_AppAssemblyMixin):
        def __init__(self) -> None:
            self._settings = Settings()

        def _resolve_node_credentials(self, **kwargs: object) -> tuple[str, None]:
            return ("fake-key", None)

    assembler = _StubAssembler()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            "saas_agent.agent_runtime.runner.app_assembly.resolve_adk_model_compat",
            lambda **kwargs: SimpleNamespace(model=kwargs["model_name"]),
        )
        gemini_agent = SimpleNamespace(
            model_provider="gemini",
            model_name="gemini-2.5-flash",
            config={"events_compaction": {"window_fraction": 0.75}},
        )
        cfg_gemini = assembler._build_compaction_config(gemini_agent, api_key="k", api_base=None)
        assert cfg_gemini is not None
        assert cfg_gemini.token_threshold == 750_000
        assert cfg_gemini.event_retention_size == 4

        gpt4o_agent = SimpleNamespace(
            model_provider="openai_native",
            model_name="gpt-4o",
            config={
                "events_compaction": {
                    "window_fraction": 0.75,
                    "event_retention_size": 8,
                }
            },
        )
        cfg_gpt4o = assembler._build_compaction_config(gpt4o_agent, api_key="k", api_base=None)
        assert cfg_gpt4o is not None
        assert cfg_gpt4o.token_threshold == 96_000
        assert cfg_gpt4o.event_retention_size == 8


@pytest.mark.asyncio
async def test_normalize_tool_descriptions_cleandoc_and_bridge_plugin() -> None:
    indented_doc = "\n        Search documents.\n\n        Args:\n            query: search text.\n        "
    decl = types.FunctionDeclaration(name="search_docs", description=indented_doc)
    cfg = types.GenerateContentConfig(tools=[types.Tool(function_declarations=[decl])])
    req = LlmRequest(model="gpt-4o", contents=[], config=cfg)

    saved = normalize_tool_descriptions(req)
    assert saved > 0
    assert decl.description == "Search documents.\n\nArgs:\n    query: search text."
    # Idempotent
    assert normalize_tool_descriptions(req) == 0

    # End-to-end via AguiProtocolBridgePlugin.before_model_callback
    decl2 = types.FunctionDeclaration(name="fetch_item", description=indented_doc)
    req2 = LlmRequest(
        model="gpt-4o",
        contents=[],
        config=types.GenerateContentConfig(tools=[types.Tool(function_declarations=[decl2])]),
    )
    plugin = AguiProtocolBridgePlugin(tracker=SubagentEventTracker("root_agent"))
    await plugin.before_model_callback(
        callback_context=SimpleNamespace(_invocation_context=None, state={}),  # type: ignore[arg-type]
        llm_request=req2,
    )
    assert decl2.description == "Search documents.\n\nArgs:\n    query: search text."
