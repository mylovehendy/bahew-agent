"""Regression tests for Stage 1 (P0) Knowledge Base hardening & ADK grounding alignment."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any
import uuid

from google.adk.agents import LlmAgent
from google.adk.events.event import Event as ADKEvent
from google.adk.tools.agent_tool import AgentTool
from google.adk.tools.retrieval import VertexAiRagRetrieval
from google.adk.tools.vertex_ai_search_tool import VertexAiSearchTool
from google.genai import types
import pytest
from sqlalchemy import func, select, update

from saas_agent.agent_runtime.plugins import (
    AguiProtocolBridgePlugin,
    KnowledgeGroundingPlugin,
    SubagentEventTracker,
)
from saas_agent.agent_runtime.runner_adapter import ADKRunnerAdapter
from saas_agent.agent_runtime.session_adapter import AppScopedSessionAdapter
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError
from saas_agent.domain.models import (
    AgentModel,
    AppModel,
    KnowledgeChunkModel,
    KnowledgeDocumentModel,
    utcnow,
)
from saas_agent.memory_engine.knowledge_service import (
    KnowledgeBaseRetrievalTool,
    KnowledgeService,
    attach_kb_grounding_to_event,
    merge_citation_metadata,
    merge_grounding_metadata,
)
from saas_agent.memory_engine.postgres_memory_service import PostgresMemoryService


class _StubCtxLlm:
    def __init__(self, reply_text: str) -> None:
        self.model = "stub-ctx-llm"
        self.reply_text = reply_text

    async def generate_content_async(self, req: Any, stream: bool = False):  # noqa: ARG002
        yield SimpleNamespace(
            content=types.Content(
                role="model",
                parts=[types.Part.from_text(text=self.reply_text)],
            )
        )


@pytest.mark.asyncio
async def test_p0_gemini_embedding_batching_task_type_retry_and_fail_loud(
    app_client: tuple[Any, Any],
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gemini embedding defaults to gemini-embedding-001, batches at 32, passes task_type/title, retries transient errors, and fails loud when requested."""
    app, _client = app_client
    monkeypatch.setattr("asyncio.sleep", lambda _d: _noop_coro())

    calls: list[dict[str, Any]] = []
    attempts = {"count": 0}

    class _FakeGeminiModels:
        async def embed_content(self, **kwargs: Any) -> Any:
            calls.append(kwargs)
            attempts["count"] += 1
            if attempts["count"] == 1:
                err = RuntimeError("429 resource exhausted")
                err.status_code = 429  # type: ignore[attr-defined]
                raise err
            contents = kwargs["contents"]
            batch = contents if isinstance(contents, list) else [contents]
            return SimpleNamespace(
                embeddings=[SimpleNamespace(values=[0.1, 0.2, 0.3]) for _ in batch]
            )

    fake_client = SimpleNamespace(aio=SimpleNamespace(models=_FakeGeminiModels()))
    emb_settings = test_settings.model_copy(
        update={
            "embedding_provider": "gemini",
            "embedding_model": None,
            "embedding_api_key": "gk-test-key",
        }
    )
    svc = PostgresMemoryService(app.state.db_manager, settings=emb_settings)
    monkeypatch.setattr(svc, "_get_gemini_client", lambda *_a, **_kw: fake_client)

    vecs = await svc.compute_embeddings_batch_async(
        [f"doc-{i}" for i in range(70)],
        raise_on_error=True,
        task_type="RETRIEVAL_DOCUMENT",
        title="Arch Guide",
    )
    assert len(vecs) == 70
    assert all(v == [0.1, 0.2, 0.3] for v in vecs)
    # 1 transient failure + 3 successful batches (32, 32, 6)
    assert len(calls) == 4
    assert all(c["model"] == "gemini-embedding-001" for c in calls)
    assert [len(c["contents"]) for c in calls] == [32, 32, 32, 6]
    cfg = calls[0]["config"]
    assert isinstance(cfg, types.EmbedContentConfig)
    assert cfg.task_type == "RETRIEVAL_DOCUMENT"
    assert cfg.title == "Arch Guide"

    # Query task_type omits title
    q_vec = await svc.compute_embedding_async(
        "search query",
        raise_on_error=True,
        task_type="RETRIEVAL_QUERY",
        title="Ignored Title",
    )
    assert q_vec == [0.1, 0.2, 0.3]
    q_cfg = calls[-1]["config"]
    assert q_cfg.task_type == "RETRIEVAL_QUERY"
    assert q_cfg.title is None

    # Non-retriable 401 fails loudly immediately (no 64-dim hash fallback, no retry storm)
    calls.clear()

    class _FailAuthGeminiModels:
        async def embed_content(self, **kwargs: Any) -> Any:
            calls.append(kwargs)
            err = RuntimeError("401 unauthorized")
            err.status_code = 401  # type: ignore[attr-defined]
            raise err

    monkeypatch.setattr(
        svc,
        "_get_gemini_client",
        lambda *_a, **_kw: SimpleNamespace(aio=SimpleNamespace(models=_FailAuthGeminiModels())),
    )
    with pytest.raises(DomainError, match="Embedding provider 'gemini' failed"):
        await svc.compute_embedding_async("hello", raise_on_error=True)
    assert len(calls) == 1

    # Missing key with raise_on_error=True fails loudly for OpenAI too
    no_key_svc = PostgresMemoryService(
        app.state.db_manager,
        settings=test_settings.model_copy(
            update={
                "embedding_provider": "openai_compatible",
                "embedding_model": "text-embedding-3-small",
                "embedding_api_key": None,
                "openai_api_key": None,
            }
        ),
    )
    with pytest.raises(DomainError, match="without API key"):
        await no_key_svc.compute_embedding_async("hello", raise_on_error=True)


async def _noop_coro() -> None:
    return None


@pytest.mark.asyncio
async def test_p0_kb_ingest_fails_loud_and_search_falls_back_to_lexical(
    app_client: tuple[Any, Any],
    test_settings: Settings,
) -> None:
    """Ingest must not store corrupt 64-dim hashes on embedding failure; search falls back to lexical recall."""
    app, _client = app_client
    db_manager = app.state.db_manager
    mem_svc: PostgresMemoryService = app.state.memory_service
    kb_svc: KnowledgeService = app.state.knowledge_service

    app_id = uuid.uuid4()
    async with db_manager.session(system=True) as db_sess:
        db_sess.add(AppModel(id=app_id, slug=f"p0-kb-{app_id.hex[:6]}", name="P0 KB App"))
        await db_sess.flush()

    kb = await kb_svc.create_kb(app_id=app_id, name="Fail Loud KB")

    # 1. Sync ingest fails -> document marked 'failed' and 0 corrupt chunks persisted
    orig_batch = mem_svc.compute_embeddings_batch_async

    async def _fail_emb(*_a: Any, **_kw: Any) -> list[list[float]]:
        raise DomainError("Embedding provider 'openai_compatible' failed: 503 outage")

    mem_svc.compute_embeddings_batch_async = _fail_emb  # type: ignore[method-assign]
    try:
        with pytest.raises(DomainError, match="503 outage"):
            await kb_svc.ingest_document(
                app_id=app_id,
                kb_id=kb.id,
                title="Bad Embed Doc",
                content="Should never be stored with 64-dim hash fallback.",
            )
    finally:
        mem_svc.compute_embeddings_batch_async = orig_batch  # type: ignore[method-assign]

    docs = await kb_svc.list_documents(app_id=app_id, kb_id=kb.id)
    assert len(docs) == 1
    assert docs[0].status == "failed"
    assert "503 outage" in (docs[0].metadata_json or {}).get("error", "")
    async with db_manager.session(app_id=app_id) as db_sess:
        chunk_count = await db_sess.scalar(
            select(func.count(KnowledgeChunkModel.id)).where(
                KnowledgeChunkModel.document_id == docs[0].id
            )
        )
        assert chunk_count == 0

    # 2. Successful ingest followed by failing query embedding -> lexical FTS/trgm fallback works
    good_doc = await kb_svc.ingest_document(
        app_id=app_id,
        kb_id=kb.id,
        title="Quantum Docs",
        content="The HYPERION_LEXICAL_BEACON protocol guarantees zero silent corruption.",
    )
    assert good_doc.status == "ready"

    orig_single = mem_svc.compute_embedding_async

    async def _fail_query_emb(*_a: Any, **_kw: Any) -> list[float]:
        raise DomainError("Embedding provider 'openai_compatible' failed: timeout")

    mem_svc.compute_embedding_async = _fail_query_emb  # type: ignore[method-assign]
    try:
        hits_weighted = await kb_svc.search(
            app_id=app_id,
            kb_ids=[kb.id],
            query="HYPERION_LEXICAL_BEACON",
            top_k=5,
            fusion_mode="weighted",
        )
        assert len(hits_weighted) == 1
        assert "HYPERION_LEXICAL_BEACON" in hits_weighted[0]["content"]
        assert hits_weighted[0]["score"] > 0.5

        hits_rrf = await kb_svc.search(
            app_id=app_id,
            kb_ids=[kb.id],
            query="HYPERION_LEXICAL_BEACON",
            top_k=5,
            fusion_mode="rrf",
        )
        assert len(hits_rrf) == 1
        assert "HYPERION_LEXICAL_BEACON" in hits_rrf[0]["content"]
    finally:
        mem_svc.compute_embedding_async = orig_single  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_p0_tool_strips_raw_content_and_recovery_is_atomic_contextual(
    app_client: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tool output strips redundant raw_content/context_prefix; crash recovery preserves old chunks on error and keeps contextual_enrichment."""
    app, _client = app_client
    db_manager = app.state.db_manager
    mem_svc: PostgresMemoryService = app.state.memory_service
    kb_svc: KnowledgeService = app.state.knowledge_service

    app_id = uuid.uuid4()
    async with db_manager.session(system=True) as db_sess:
        db_sess.add(AppModel(id=app_id, slug=f"p0-rec-{app_id.hex[:6]}", name="P0 Rec App"))
        await db_sess.flush()

    kb = await kb_svc.create_kb(app_id=app_id, name="Contextual KB")
    stub_llm = _StubCtxLlm("Document context about billing escalation.")
    doc = await kb_svc.ingest_document(
        app_id=app_id,
        kb_id=kb.id,
        title="Billing Policy",
        content="Enterprise billing disputes are escalated within two business hours.",
        contextual_enrichment=True,
        llm=stub_llm,
    )
    assert doc.status == "ready"
    assert doc.chunk_count >= 1

    # KnowledgeService.search preserves raw_content for internal/audit callers
    raw_hits = await kb_svc.search(
        app_id=app_id, kb_ids=[kb.id], query="billing disputes escalated", top_k=3
    )
    assert raw_hits[0]["metadata"].get("raw_content")

    # KnowledgeBaseRetrievalTool strips raw_content/context_prefix and records retrieval_queries
    tool = KnowledgeBaseRetrievalTool(kb_svc, app_id=app_id, kb_ids=[kb.id])
    state: dict[str, Any] = {}
    tool_out = await tool.run_async(
        args={"query": "billing disputes escalated", "top_k": 3},
        tool_context=SimpleNamespace(state=state),  # type: ignore[arg-type]
    )
    assert tool_out["count"] >= 1
    assert "raw_content" not in tool_out["results"][0]["metadata"]
    assert "context_prefix" not in tool_out["results"][0]["metadata"]
    assert tool_out["results"][0]["metadata"].get("contextualized") is True
    assert state.get("temp:_saas_kb_retrieval_queries") == ["billing disputes escalated"]

    # Simulate stuck 'processing' doc while old chunks exist
    async with db_manager.session(app_id=app_id) as db_sess:
        await db_sess.execute(
            update(KnowledgeDocumentModel)
            .where(KnowledgeDocumentModel.id == doc.id)
            .values(status="processing", updated_at=utcnow() - timedelta(minutes=15))
        )

    # First recovery fails on embedding -> old chunks MUST survive atomically and status restores to 'ready'
    orig_batch = mem_svc.compute_embeddings_batch_async

    async def _fail_emb(*_a: Any, **_kw: Any) -> list[list[float]]:
        raise DomainError("transient recovery outage")

    mem_svc.compute_embeddings_batch_async = _fail_emb  # type: ignore[method-assign]
    try:
        await kb_svc.recover_stuck_documents(stale_seconds=60.0)
    finally:
        mem_svc.compute_embeddings_batch_async = orig_batch  # type: ignore[method-assign]

    after_fail_doc = await kb_svc.get_document(app_id=app_id, kb_id=kb.id, document_id=doc.id)
    assert after_fail_doc.status == "ready"
    assert after_fail_doc.chunk_count >= 1
    assert "transient recovery outage" in (after_fail_doc.metadata_json or {}).get(
        "last_reindex_error", ""
    )
    survived = await kb_svc.search(app_id=app_id, kb_ids=[kb.id], query="billing disputes")
    assert len(survived) >= 1

    # Second recovery succeeds -> preserves contextual_enrichment=True
    async with db_manager.session(app_id=app_id) as db_sess:
        await db_sess.execute(
            update(KnowledgeDocumentModel)
            .where(KnowledgeDocumentModel.id == doc.id)
            .values(status="processing", updated_at=utcnow() - timedelta(minutes=15))
        )
    monkeypatch.setattr(
        kb_svc,
        "_resolve_aux_llm",
        lambda **_kw: _return_coro((_StubCtxLlm("Recovered contextual summary."), "stub-ctx-llm")),
    )
    recovered_ids = await kb_svc.recover_stuck_documents(stale_seconds=60.0)
    assert doc.id in recovered_ids
    rec_hits = await kb_svc.search(app_id=app_id, kb_ids=[kb.id], query="billing disputes")
    assert rec_hits[0]["content"].startswith("[Context: Recovered contextual summary.]")


async def _return_coro(val: Any) -> Any:
    return val


@pytest.mark.asyncio
async def test_p0_grounding_merge_multi_agent_consume_and_non_agui_plugin(
    app_client: tuple[Any, Any],
    test_settings: Settings,
) -> None:
    """Verify grounding merges with existing web metadata, avoids premature sub-agent pop, and auto-installs KnowledgeGroundingPlugin on non-AG-UI apps."""
    # 1. Direct merge_grounding_metadata + merge_citation_metadata deduplication & index shifting
    existing_gm = types.GroundingMetadata(
        grounding_chunks=[
            types.GroundingChunk(
                web=types.GroundingChunkWeb(uri="https://example.com/a", title="Web A")
            )
        ],
        grounding_supports=[
            types.GroundingSupport(
                grounding_chunk_indices=[0],
                segment=types.Segment(text="web claim"),
            )
        ],
        retrieval_queries=["web q1"],
    )
    added_gm = types.GroundingMetadata(
        grounding_chunks=[
            types.GroundingChunk(
                retrieved_context=types.GroundingChunkRetrievedContext(
                    uri="kb://kb1/documents/d1#chunk=0", title="Doc 1", text="chunk 0"
                )
            ),
            types.GroundingChunk(
                web=types.GroundingChunkWeb(uri="https://example.com/a", title="Web A")
            ),
        ],
        grounding_supports=[
            types.GroundingSupport(
                grounding_chunk_indices=[0, 1],
                segment=types.Segment(text="kb+web claim"),
            )
        ],
        retrieval_queries=["web q1", "kb q1"],
    )
    merged = merge_grounding_metadata(existing_gm, added_gm)
    assert len(merged.grounding_chunks or []) == 2
    assert merged.retrieval_queries == ["web q1", "kb q1"]
    assert merged.grounding_supports[1].grounding_chunk_indices == [1, 0]

    merged_cm = merge_citation_metadata(
        types.CitationMetadata(citations=[types.Citation(uri="https://example.com/a", title="Web A")]),
        types.CitationMetadata(
            citations=[
                types.Citation(uri="https://example.com/a", title="Web A"),
                types.Citation(uri="kb://kb1/documents/d1#chunk=0", title="Doc 1"),
            ]
        ),
    )
    assert len(merged_cm.citations or []) == 2

    # 2. Multi-agent AguiProtocolBridgePlugin: sub-agent attaches WITHOUT popping; root attaches AND pops
    shared_state: dict[str, Any] = {
        "temp:_saas_kb_grounding_hits": [
            {
                "chunk_id": "c1",
                "knowledge_base_id": "kb1",
                "document_id": "d1",
                "chunk_index": 0,
                "content": "KB authoritative fact.",
                "metadata": {"title": "Handbook"},
            }
        ],
        "temp:_saas_kb_retrieval_queries": ["authoritative fact"],
    }
    bridge = AguiProtocolBridgePlugin(tracker=SubagentEventTracker(root_agent_name="root_agent"))
    inv_ctx = SimpleNamespace(session=SimpleNamespace(state=shared_state))

    sub_ev = ADKEvent(
        author="research_sub_agent",
        partial=False,
        content=types.Content(role="model", parts=[types.Part.from_text(text="Sub summary.")]),
        grounding_metadata=existing_gm,
    )
    sub_out = await bridge.on_event_callback(invocation_context=inv_ctx, event=sub_ev)  # type: ignore[arg-type]
    assert sub_out is not None
    assert len(sub_out.grounding_metadata.grounding_chunks) == 2
    assert "authoritative fact" in sub_out.grounding_metadata.retrieval_queries
    assert "temp:_saas_kb_grounding_hits" in shared_state

    root_ev = ADKEvent(
        author="root_agent",
        partial=False,
        content=types.Content(role="model", parts=[types.Part.from_text(text="Final root reply.")]),
    )
    root_out = await bridge.on_event_callback(invocation_context=inv_ctx, event=root_ev)  # type: ignore[arg-type]
    assert root_out is not None
    assert root_out.grounding_metadata is not None
    assert "temp:_saas_kb_grounding_hits" not in shared_state
    assert "temp:_saas_kb_retrieval_queries" not in shared_state

    # 3. Non-AG-UI app automatically installs KnowledgeGroundingPlugin when tree has KB tool
    app, _client = app_client
    app_id = uuid.uuid4()
    kb_id = uuid.uuid4()
    agent_model = AgentModel(
        id=uuid.uuid4(),
        app_id=app_id,
        slug="non-agui-kb",
        name="non_agui_kb",
        model_provider="mock",
        model_name="mock-model",
        config={"knowledge_base_ids": [str(kb_id)]},
    )
    adk_app = app.state.runner_adapter.build_resumable_adk_app(
        app_name=f"app_{app_id.hex}_a_{agent_model.id.hex}",
        agent_model=agent_model,
        extra_plugins=[],
        include_agui_toolset=False,
    )
    kg_plugins = [p for p in adk_app.plugins if isinstance(p, KnowledgeGroundingPlugin)]
    assert len(kg_plugins) == 1

    non_agui_state: dict[str, Any] = {
        "temp:_saas_kb_grounding_hits": [
            {
                "chunk_id": "c2",
                "knowledge_base_id": str(kb_id),
                "document_id": "d2",
                "chunk_index": 1,
                "content": "Eval grounding evidence.",
                "metadata": {"title": "Eval Doc"},
            }
        ],
        "temp:_saas_kb_retrieval_queries": ["eval evidence"],
    }
    eval_ev = ADKEvent(
        author=adk_app.root_agent.name,
        partial=False,
        content=types.Content(role="model", parts=[types.Part.from_text(text="Eval answer.")]),
    )
    eval_out = await kg_plugins[0].on_event_callback(
        invocation_context=SimpleNamespace(session=SimpleNamespace(state=non_agui_state)),  # type: ignore[arg-type]
        event=eval_ev,
    )
    assert eval_out is not None
    assert eval_out.grounding_metadata.retrieval_queries == ["eval evidence"]
    assert eval_out.citation_metadata is not None
    assert "temp:_saas_kb_grounding_hits" not in non_agui_state

    # attach_kb_grounding_to_event returns None cleanly on non-dict state
    assert attach_kb_grounding_to_event(eval_ev, None) is None


def test_p0_gemini_single_tool_guard_for_transfer_and_sub_agents() -> None:
    """Gemini guard must trigger when sub_agents is non-empty or is_sub_agent=True even with a single retrieval tool."""
    settings = Settings()
    adapter = ADKRunnerAdapter(
        session_adapter=AppScopedSessionAdapter(settings),
        settings=settings,
    )
    helper_sub = LlmAgent(name="helper_sub", model="gemini-2.5-flash", instruction="Help")

    # Root with 1 VertexAiSearchTool + sub_agents -> bypass_multi_tools_limit=True
    root_with_subs = adapter._build_llm_agent_from_spec(
        name="root_transfer",
        model="gemini-2.5-flash",
        description="Root with sub-agents",
        instruction="Route or search",
        tools=[
            VertexAiSearchTool(
                data_store_id="projects/p/locations/global/collections/default_collection/dataStores/ds"
            )
        ],
        gen_config=types.GenerateContentConfig(),
        cfg={"model_provider": "gemini"},
        sub_agents=[helper_sub],
    )
    assert isinstance(root_with_subs.tools[0], VertexAiSearchTool)
    assert root_with_subs.tools[0].bypass_multi_tools_limit is True

    # Sub-agent with 1 VertexAiSearchTool -> bypass_multi_tools_limit=True
    sub_search = adapter._build_llm_agent_from_spec(
        name="sub_search",
        model="gemini-2.5-flash",
        description="Sub search",
        instruction="Search",
        tools=[
            VertexAiSearchTool(
                data_store_id="projects/p/locations/global/collections/default_collection/dataStores/ds"
            )
        ],
        gen_config=types.GenerateContentConfig(),
        cfg={"model_provider": "gemini"},
        is_sub_agent=True,
    )
    assert isinstance(sub_search.tools[0], VertexAiSearchTool)
    assert sub_search.tools[0].bypass_multi_tools_limit is True

    # Sub-agent with 1 VertexAiRagRetrieval -> wrapped in AgentTool(propagate_grounding_metadata=True)
    sub_rag = adapter._build_llm_agent_from_spec(
        name="sub_rag",
        model="gemini-2.5-flash",
        description="Sub rag",
        instruction="RAG",
        tools=[
            VertexAiRagRetrieval(
                name="rag_docs",
                description="Vertex RAG",
                rag_corpora=["projects/p/locations/us-central1/ragCorpora/1"],
            )
        ],
        gen_config=types.GenerateContentConfig(),
        cfg={"model_provider": "gemini"},
        is_sub_agent=True,
    )
    assert isinstance(sub_rag.tools[0], AgentTool)
    assert sub_rag.tools[0].propagate_grounding_metadata is True
