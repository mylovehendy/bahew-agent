"""Regression tests for Stage 2 (P1) pgvector performance, retrieval quality & ADK grounding ecosystem."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
import uuid

from google.adk.models.llm_response import LlmResponse
from google.adk.tools.vertex_ai_search_tool import VertexAiSearchTool
from google.genai import types
import pytest
from sqlalchemy import text

from saas_agent.agent_runtime.builtin_tools import (
    LazyFilesRetrievalTool,
    StateFilteredVertexAiSearchTool,
    resolve_configured_tools,
)
from saas_agent.agent_runtime.plugins import resolve_plugins
from saas_agent.agent_runtime.runner_adapter import ADKRunnerAdapter
from saas_agent.agent_runtime.session_adapter import AppScopedSessionAdapter
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError, PermissionDeniedError
from saas_agent.domain.models import AppModel
from saas_agent.memory_engine.knowledge_service import (
    KnowledgeBaseRetrievalTool,
    KnowledgeService,
)
from saas_agent.memory_engine.postgres_memory_service import (
    PostgresMemoryService,
    clear_pg_capability_cache,
    supports_pg_trgm,
    supports_pgvector_table,
    sync_pgvector_embeddings,
)


@pytest.mark.asyncio
async def test_p1_kb_embedding_metadata_batch_sync_and_cached_probes(
    app_client: tuple[Any, Any],
) -> None:
    """Verify KB persists embedding_dim/provider/model, sync_pgvector_embeddings batches into 1 SQL UPDATE, and extension probes cache."""
    app, client = app_client
    db_manager = app.state.db_manager
    kb_svc: KnowledgeService = app.state.knowledge_service

    boot = (await client.post("/v1/apps", json={"slug": "p1-kb-meta", "name": "P1 Meta"})).json()
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    kb = (
        await client.post(
            "/v1/knowledge-bases",
            headers=headers,
            json={"name": "Meta KB", "chunk_size": 120, "chunk_overlap": 20},
        )
    ).json()
    doc = (
        await client.post(
            f"/v1/knowledge-bases/{kb['id']}/documents",
            headers=headers,
            json={
                "title": "Long Spec",
                "content": ("PostgreSQL pgvector HNSW accelerates cosine search. " * 12),
            },
        )
    ).json()
    assert doc["status"] == "ready"
    assert doc["chunk_count"] >= 3

    kb_fetched = (await client.get(f"/v1/knowledge-bases/{kb['id']}", headers=headers)).json()
    assert kb_fetched["embedding_dim"] == 64
    assert kb_fetched["embedding_provider"] == "local"
    assert kb_fetched["embedding_model"] == "local-hash-64d"

    # Batched sync_pgvector_embeddings executes exactly 1 UPDATE statement when pgvector is enabled
    clear_pg_capability_cache()
    executed_sqls: list[str] = []

    class _FakeDbSession:
        bind = SimpleNamespace(url="postgresql://mock-batch/test")

        async def execute(self, stmt: Any, params: Any = None) -> Any:
            sql_text = str(stmt)
            executed_sqls.append(sql_text)
            return SimpleNamespace(scalar=lambda: True)

    fake_sess = _FakeDbSession()
    await sync_pgvector_embeddings(
        fake_sess,
        table_name="knowledge_chunks",
        rows=[(uuid.uuid4(), [0.1, 0.2]), (uuid.uuid4(), [0.3, 0.4]), (uuid.uuid4(), [0.5, 0.6])],
    )
    update_sqls = [s for s in executed_sqls if "UPDATE knowledge_chunks" in s]
    assert len(update_sqls) == 1
    assert "unnest" in update_sqls[0]

    # Repeated probes reuse cache without firing more SQL
    before_count = len(executed_sqls)
    assert await supports_pgvector_table(fake_sess, "knowledge_chunks") is True
    assert await supports_pg_trgm(fake_sess) is True
    after_trgm = len(executed_sqls)
    assert await supports_pg_trgm(fake_sess) is True
    assert await supports_pgvector_table(fake_sess, "knowledge_chunks") is True
    assert len(executed_sqls) == after_trgm == before_count + 1

    # Also verify real DB capability check works cleanly after clearing cache
    clear_pg_capability_cache()
    async with db_manager.session(system=True) as db_sess:
        _ = await supports_pgvector_table(db_sess, "knowledge_chunks")
        _ = await supports_pg_trgm(db_sess)


@pytest.mark.asyncio
async def test_p1_score_threshold_neighbor_dedup_char_budget_and_multi_kb_routing(
    app_client: tuple[Any, Any],
) -> None:
    """Verify score_threshold, neighbor dedup against hits, max_context_chars budget, and multi-KB scoping."""
    app, _client = app_client
    db_manager = app.state.db_manager
    kb_svc: KnowledgeService = app.state.knowledge_service

    app_id = uuid.uuid4()
    other_app_id = uuid.uuid4()
    async with db_manager.session(system=True) as db_sess:
        db_sess.add(AppModel(id=app_id, slug=f"p1-q-{app_id.hex[:6]}", name="P1 Quality"))
        db_sess.add(AppModel(id=other_app_id, slug=f"p1-o-{other_app_id.hex[:6]}", name="P1 Other"))
        await db_sess.flush()

    kb1 = await kb_svc.create_kb(
        app_id=app_id, name="Billing Guide", description="Invoices and refunds", chunk_size=140, chunk_overlap=0
    )
    kb2 = await kb_svc.create_kb(
        app_id=app_id, name="Security Policy", description="RLS and encryption", chunk_size=140, chunk_overlap=0
    )
    kb_other = await kb_svc.create_kb(app_id=other_app_id, name="Other App KB")

    # Multi-chunk doc where all chunks share the keyword -> consecutive hits must NOT duplicate as prev/next_chunk
    doc1 = await kb_svc.ingest_document(
        app_id=app_id,
        kb_id=kb1.id,
        title="Refunds",
        content=(
            "REFUND_ANCHOR_ALPHA section one covers monthly invoice refund rules clearly. "
            "REFUND_ANCHOR_ALPHA section two covers annual credit refund rules carefully.\n\n"
            "REFUND_ANCHOR_ALPHA section three covers enterprise wire refund processing steps. "
            "REFUND_ANCHOR_ALPHA section four covers automated billing refund settlement times.\n\n"
            "REFUND_ANCHOR_ALPHA section five covers SLA breach refund compensation policy."
        ),
    )
    assert doc1.chunk_count >= 2

    await kb_svc.ingest_document(
        app_id=app_id,
        kb_id=kb2.id,
        title="Encryption",
        content="All BYOK secrets use AES-GCM Fernet encryption at rest with strict RLS.",
    )
    await kb_svc.ingest_document(
        app_id=other_app_id,
        kb_id=kb_other.id,
        title="Secret",
        content="REFUND_ANCHOR_ALPHA SECRET_OTHER_APP",
    )

    # 1. score_threshold filters low-scoring hits
    high_thresh_hits = await kb_svc.search(
        app_id=app_id,
        kb_ids=[kb1.id, kb2.id],
        query="REFUND_ANCHOR_ALPHA",
        top_k=5,
        score_threshold=0.99,
    )
    assert high_thresh_hits == []

    # 2. Neighbor expansion deduplicates chunks that are already returned in top_pairs
    all_hits = await kb_svc.search(
        app_id=app_id,
        kb_ids=[kb1.id],
        query="REFUND_ANCHOR_ALPHA",
        top_k=5,
        expand_neighbors=True,
    )
    assert len(all_hits) >= 2
    returned_contents = {h["content"] for h in all_hits}
    for hit in all_hits:
        if "prev_chunk" in hit:
            assert hit["prev_chunk"] not in returned_contents
        if "next_chunk" in hit:
            assert hit["next_chunk"] not in returned_contents

    # 3. Multi-KB catalog description, knowledge_base_ids scoping, unauthorized rejection, and max_context_chars budget
    tool = KnowledgeBaseRetrievalTool(
        kb_svc,
        app_id=app_id,
        kb_ids=[kb1.id, kb2.id],
        knowledge_filters={"max_context_chars": 500},
        kb_catalog=[
            {"id": str(kb1.id), "name": kb1.name, "description": kb1.description},
            {"id": str(kb2.id), "name": kb2.name, "description": kb2.description},
        ],
    )
    assert "Billing Guide" in tool.description
    assert "Security Policy" in tool.description
    decl = tool._get_declaration()
    props = (decl.parameters_json_schema or {}).get("properties") or (
        decl.parameters.properties if decl.parameters else {}
    )
    assert "knowledge_base_ids" in props

    # Restrict to kb2 only
    scoped_out = await tool.run_async(
        args={"query": "Fernet encryption", "knowledge_base_ids": [str(kb2.id)]},
        tool_context=SimpleNamespace(state={}),  # type: ignore[arg-type]
    )
    assert scoped_out["count"] >= 1
    assert all(h["knowledge_base_id"] == str(kb2.id) for h in scoped_out["results"])

    # Reject out-of-scope KB id (from another app)
    blocked_out = await tool.run_async(
        args={"query": "SECRET_OTHER_APP", "knowledge_base_ids": [str(kb_other.id)]},
        tool_context=SimpleNamespace(state={}),  # type: ignore[arg-type]
    )
    assert blocked_out["count"] == 0
    assert "outside this agent's bound knowledge bases" in blocked_out["message"]

    # Budget truncation keeps at least top-1 and marks truncated=True
    big_doc_kb = await kb_svc.create_kb(app_id=app_id, name="Big KB", chunk_size=350, chunk_overlap=0)
    await kb_svc.ingest_document(
        app_id=app_id,
        kb_id=big_doc_kb.id,
        title="Big Doc",
        content="\n\n".join(f"BUDGET_TERM paragraph {i} " + ("x" * 280) for i in range(6)),
    )
    budget_tool = KnowledgeBaseRetrievalTool(
        kb_svc,
        app_id=app_id,
        kb_ids=[big_doc_kb.id],
        knowledge_filters={"max_context_chars": 500},
    )
    budget_out = await budget_tool.run_async(
        args={"query": "BUDGET_TERM", "top_k": 5},
        tool_context=SimpleNamespace(state={}),  # type: ignore[arg-type]
    )
    assert budget_out["count"] >= 1
    assert budget_out.get("truncated") is True

    # Empty hit on multi-KB tool surfaces available_knowledge_bases for Agentic retry
    empty_tool = KnowledgeBaseRetrievalTool(
        kb_svc,
        app_id=app_id,
        kb_ids=[kb1.id, kb2.id],
        knowledge_filters={"score_threshold": 0.99},
    )
    empty_out = await empty_tool.run_async(
        args={"query": "ZzzNonExistentToken99999"},
        tool_context=SimpleNamespace(state={}),  # type: ignore[arg-type]
    )
    assert empty_out["count"] == 0
    assert len(empty_out.get("available_knowledge_bases") or []) == 2


@pytest.mark.asyncio
async def test_p1_grounding_plugin_utf8_byte_offsets_and_unknown_backend() -> None:
    """Verify SaasGroundingPlugin auto-registers KB hits and annotates Chinese + English UTF-8 byte offsets."""
    plugins = resolve_plugins(["grounding"])
    assert len(plugins) == 1
    gp = plugins[0]

    answer_text = "系统采用 PostgreSQL 行级安全隔离数据。The billing tier guarantees 5-minute SLA escalation."
    kb_hits = [
        {
            "chunk_id": "ch-1",
            "knowledge_base_id": "kb-1",
            "document_id": "doc-1",
            "chunk_index": 0,
            "content": "系统采用 PostgreSQL 行级安全策略隔离多应用数据。",
            "metadata": {"title": "架构规范"},
        },
        {
            "chunk_id": "ch-2",
            "knowledge_base_id": "kb-1",
            "document_id": "doc-2",
            "chunk_index": 0,
            "content": "Platinum billing tier guarantees 5-minute SLA escalation 24/7.",
            "metadata": {"title": "SLA 手册"},
        },
    ]

    class _StateDict(dict):
        def to_dict(self) -> dict[str, Any]:
            return dict(self)

    state = _StateDict({"temp:_saas_kb_grounding_hits": kb_hits})
    cb_ctx = SimpleNamespace(
        agent_name="assistant",
        invocation_id="inv-1",
        state=state,
    )
    llm_resp = LlmResponse(
        partial=False,
        content=types.Content(
            role="model",
            parts=[types.Part.from_text(text=answer_text)],
        ),
    )
    await gp.after_model_callback(callback_context=cb_ctx, llm_response=llm_resp)  # type: ignore[arg-type]
    gm = llm_resp.grounding_metadata
    assert gm is not None
    assert gm.grounding_chunks and len(gm.grounding_chunks) == 2
    assert gm.grounding_supports and len(gm.grounding_supports) == 2

    encoded = answer_text.encode("utf-8")
    for sup in gm.grounding_supports:
        seg = sup.segment
        assert seg is not None
        assert encoded[seg.start_index : seg.end_index].decode("utf-8") == seg.text

    with pytest.raises(DomainError, match="Unsupported GroundingPlugin backend"):
        resolve_plugins([{"type": "grounding", "backend": "invalid_backend"}])


def test_p1_state_filtered_vertex_search_discovery_mode_and_lazy_files(tmp_path: Path) -> None:
    """Verify StateFilteredVertexAiSearchTool dynamic filter + guard preservation, DiscoveryEngine mode validation, and LazyFilesRetrievalTool."""
    settings = Settings(skills_dir=str(tmp_path))
    app_id = uuid.uuid4()

    # 1. StateFilteredVertexAiSearchTool combines static filter + ReadonlyContext.state values
    tools = resolve_configured_tools(
        {
            "retrieval_tools": [
                {
                    "type": "vertex_ai_search",
                    "data_store_id": "projects/p/locations/global/collections/default_collection/dataStores/ds",
                    "filter": 'status: ANY("published")',
                    "state_filters": {"owner_id": "user:uid", "tags": "user:tags"},
                }
            ]
        },
        settings=settings,
    )
    assert isinstance(tools[0], StateFilteredVertexAiSearchTool)
    built_cfg = tools[0]._build_vertex_ai_search_config(
        SimpleNamespace(state={"user:uid": "u-123", "user:tags": ["alpha", "beta"]})
    )
    assert '(status: ANY("published"))' in (built_cfg.filter or "")
    assert 'owner_id: ANY("u-123")' in (built_cfg.filter or "")
    assert 'tags: ANY("alpha", "beta")' in (built_cfg.filter or "")

    # Preserved through Gemini multi-tool guard
    adapter = ADKRunnerAdapter(
        session_adapter=AppScopedSessionAdapter(settings),
        settings=settings,
    )
    agent = adapter._build_llm_agent_from_spec(
        name="gemini_state_search",
        model="gemini-2.5-flash",
        description="Search",
        instruction="Search",
        tools=[tools[0]],
        gen_config=types.GenerateContentConfig(),
        cfg={"model_provider": "gemini"},
        is_sub_agent=True,
    )
    guarded = agent.tools[0]
    assert isinstance(guarded, StateFilteredVertexAiSearchTool)
    assert guarded.bypass_multi_tools_limit is True
    assert guarded.state_filters == {"owner_id": "user:uid", "tags": "user:tags"}

    # 2. DiscoveryEngine rejects invalid search_result_mode
    with pytest.raises(DomainError, match="Invalid DiscoveryEngine search_result_mode"):
        resolve_configured_tools(
            {
                "retrieval_tools": [
                    {
                        "type": "discovery_engine",
                        "data_store_id": "projects/p/locations/global/collections/default_collection/dataStores/ds",
                        "search_result_mode": "INVALID_MODE",
                    }
                ]
            },
            settings=settings,
        )

    # 3. LazyFilesRetrievalTool validates path eagerly without blocking on LlamaIndex indexing
    docs_dir = tmp_path / str(app_id) / "docs"
    docs_dir.mkdir(parents=True)
    file_tools = resolve_configured_tools(
        {
            "retrieval_tools": [
                {
                    "type": "files",
                    "name": "local_docs",
                    "description": "Search local docs",
                    "input_dir": "docs",
                    "embedding_model_name": "gemini-embedding-2",
                }
            ]
        },
        settings=settings,
        app_id=app_id,
    )
    assert len(file_tools) == 1
    assert isinstance(file_tools[0], LazyFilesRetrievalTool)
    assert file_tools[0]._delegate is None
    assert file_tools[0]._embedding_model_name == "gemini-embedding-2"

    # Still blocks directory escape eagerly
    with pytest.raises(PermissionDeniedError, match="escapes app directory"):
        resolve_configured_tools(
            {
                "retrieval_tools": [
                    {
                        "type": "files",
                        "name": "escape_docs",
                        "description": "Escape",
                        "input_dir": "../other_app/secret",
                    }
                ]
            },
            settings=settings,
            app_id=app_id,
        )
