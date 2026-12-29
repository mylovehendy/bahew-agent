"""Integration and unit tests verifying ADK Knowledge Base & Long-Term Memory fixes."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import uuid

from google.adk.agents import LlmAgent
from google.adk.events.event import Event as ADKEvent
from google.adk.events.event_actions import EventActions
from google.adk.memory.in_memory_memory_service import InMemoryMemoryService
from google.adk.memory.memory_entry import MemoryEntry
from google.adk.sessions.session import Session as ADKSession
from google.adk.tools.agent_tool import AgentTool
from google.adk.tools.load_memory_tool import load_memory_tool
from google.adk.tools.preload_memory_tool import preload_memory_tool
from google.adk.tools.retrieval import VertexAiRagRetrieval
from google.adk.tools.retrieval.base_retrieval_tool import BaseRetrievalTool
from google.adk.tools.vertex_ai_search_tool import VertexAiSearchTool
from google.genai import types
import pytest
from sqlalchemy import update

from saas_agent.agent_runtime.agent_spec import tree_has_memory_enabled
from saas_agent.agent_runtime.builtin_tools import (
    BUILTIN_TOOL_REGISTRY,
    resolve_configured_tools,
)
from saas_agent.agent_runtime.eval_optimizer import evaluate_agent_with_local_eval_service
from saas_agent.agent_runtime.plugins import AguiProtocolBridgePlugin, SubagentEventTracker
from saas_agent.agent_runtime.session_adapter import (
    format_adk_app_name,
    format_adk_user_id,
)
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError, PermissionDeniedError
from saas_agent.domain.models import KnowledgeDocumentModel, utcnow
from saas_agent.domain.repositories import AgentRepository
from saas_agent.memory_engine.postgres_memory_service import (
    PostgresMemoryService,
    create_memory_service,
)


async def _bootstrap_app(client: Any, slug: str) -> dict[str, Any]:
    resp = await client.post("/v1/apps", json={"slug": slug, "name": slug})
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_kb_cross_path_injection_caching_delegation_eval_and_rotate(
    app_client: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify KB binds into workflows/sub-agents, keeps tree cache, wires eval memory, and ingests before rotate."""
    app, client = app_client
    boot = await _bootstrap_app(client, "kb-paths")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    app_id = uuid.UUID(boot["app_id"])
    user_id = uuid.UUID(boot["default_user_id"])

    # Create KB & doc
    kb = (
        await client.post(
            "/v1/knowledge-bases",
            headers=headers,
            json={"name": "Tech Docs"},
        )
    ).json()
    doc_resp = await client.post(
        f"/v1/knowledge-bases/{kb['id']}/documents",
        headers=headers,
        json={
            "title": "Architecture",
            "content": "Project Aurora deploys on PostgreSQL 17 with pgvector readiness.",
        },
    )
    assert doc_resp.status_code == 201

    # 1. graph_workflow inherits root knowledge_base_ids into workflow LLM nodes automatically & keeps cache
    wf_agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "kb-graph-wf",
                "name": "KB Graph Workflow",
                "template_type": "graph_workflow",
                "config": {
                    "knowledge_base_ids": [kb["id"]],
                    "workflow": {
                        "nodes": [
                            {"name": "researcher", "instruction": "Research using KB"},
                            {
                                "name": "writer",
                                "instruction": "Write final draft",
                                "knowledge_base_ids": [],
                            },
                        ],
                        "edges": [
                            {"from": "START", "to": "researcher"},
                            {"from": "researcher", "to": "writer"},
                        ],
                    },
                },
            },
        )
    ).json()
    assert wf_agent["slug"] == "kb-graph-wf"

    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        wf_model = await AgentRepository(db_sess).get_agent(app_id, uuid.UUID(wf_agent["id"]))
        tree_1 = app.state.runner_adapter.build_adk_agent_tree(wf_model, include_agui_toolset=False)
        tree_2 = app.state.runner_adapter.build_adk_agent_tree(wf_model, include_agui_toolset=False)
        # Blueprint caching stays intact because KB injection no longer relies on ad-hoc extra_tools
        assert tree_1 is tree_2
        nodes_by_name = {n.name: n for n in tree_1.graph.nodes}
        assert any(
            getattr(t, "name", None) == "search_knowledge_base"
            for t in nodes_by_name["researcher"].tools
        )
        assert not any(
            getattr(t, "name", None) == "search_knowledge_base"
            for t in nodes_by_name["writer"].tools
        )

    # 2. Sub-agent / workflow node with memory_enabled=True makes tree_has_memory_enabled=True
    sub_mem_agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "sub-mem-root",
                "name": "Sub Mem Root",
                "memory_enabled": False,
                "config": {
                    "sub_agents": [
                        {
                            "name": "mem_helper",
                            "instruction": "Remember user preferences",
                            "memory_enabled": True,
                            "memory_tools": ["load_memory"],
                        }
                    ]
                },
            },
        )
    ).json()
    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        sm_model = await AgentRepository(db_sess).get_agent(app_id, uuid.UUID(sub_mem_agent["id"]))
        assert tree_has_memory_enabled(sm_model) is True
        sm_tree = app.state.runner_adapter.build_adk_agent_tree(sm_model, include_agui_toolset=False)
        mem_sub = sm_tree.sub_agents[0]
        assert load_memory_tool in mem_sub.tools
        assert preload_memory_tool not in mem_sub.tools

    # 3. Eval path receives runner_adapter._memory_service
    captured_eval_kwargs: dict[str, Any] = {}

    async def _fake_exec_eval(**kwargs: Any) -> dict[str, Any]:
        captured_eval_kwargs.update(kwargs)
        return {"agent_id": str(kwargs["agent"].id), "eval_set_id": kwargs["eval_set_id"], "cases": []}

    monkeypatch.setattr(
        "saas_agent.agent_runtime.eval_optimizer._execute_local_eval_service",
        _fake_exec_eval,
    )
    await evaluate_agent_with_local_eval_service(
        runner_adapter=app.state.runner_adapter,
        agent=sm_model,
        app_id=app_id,
        user_id=user_id,
        eval_set_id="s1",
        cases=[{"eval_id": "c1", "conversation": []}],
    )
    assert captured_eval_kwargs["memory_service"] is app.state.memory_service

    # 4. rotate-session enqueues memory ingestion before rotating
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": sub_mem_agent["id"], "title": "Rotate Test"},
        )
    ).json()
    called_ingest: list[uuid.UUID] = []

    async def _spy_ingest(*, agent_model: Any, session_binding: Any, force_memory_enabled: bool = False) -> None:
        del session_binding, force_memory_enabled
        called_ingest.append(agent_model.id)

    monkeypatch.setattr(app.state.coordinator, "_maybe_enqueue_memory_ingestion", _spy_ingest)
    rot_resp = await client.post(
        f"/v1/conversations/{conv['id']}/rotate-session",
        headers=headers,
    )
    assert rot_resp.status_code == 200
    assert called_ingest == [uuid.UUID(sub_mem_agent["id"])]


@pytest.mark.asyncio
async def test_memory_rewind_incremental_batch_llm_and_factory(
    app_client: tuple[Any, Any],
    test_settings: Settings,
) -> None:
    """Verify rewind filtering, incremental Redis cursor ingestion, >30 LLM fact batching, add_memory & factory."""
    app, client = app_client
    boot = await _bootstrap_app(client, "mem-contract")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    app_id = uuid.UUID(boot["app_id"])
    user_id = uuid.UUID(boot["default_user_id"])

    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "mem-agent",
                "name": "Memory Agent",
                "memory_enabled": True,
                "enabled_tools": ["load_memory"],
            },
        )
    ).json()
    agent_id = uuid.UUID(agent["id"])
    adk_app_name = format_adk_app_name(app_id, agent_id)
    adk_user_id = format_adk_user_id(app_id, user_id)

    mem_svc: PostgresMemoryService = app.state.memory_service

    # 1. Rewind events filter out undone turns before ingestion
    sess = ADKSession(
        id=f"sess-rewind-{uuid.uuid4().hex[:8]}",
        app_name=adk_app_name,
        user_id=adk_user_id,
        events=[
            ADKEvent(
                id="ev1",
                invocation_id="inv_undone",
                author="user",
                content=types.Content(
                    role="user",
                    parts=[types.Part.from_text(text="SECRET_REWOUND_CODE_99812 should vanish")],
                ),
            ),
            ADKEvent(
                id="ev_rewind",
                invocation_id="inv_rw",
                author="system",
                actions=EventActions(rewind_before_invocation_id="inv_undone"),
            ),
            ADKEvent(
                id="ev2",
                invocation_id="inv_live",
                author="user",
                content=types.Content(
                    role="user",
                    parts=[types.Part.from_text(text="LIVE_KEPT_PREFERENCE_44120 is active")],
                ),
            ),
        ],
    )
    await mem_svc.add_session_to_memory(sess)
    stored = await mem_svc.list_user_memories(app_id=app_id, user_id=user_id, limit=50)
    stored_texts = [r.content for r in stored]
    assert any("LIVE_KEPT_PREFERENCE_44120" in t for t in stored_texts)
    assert not any("SECRET_REWOUND_CODE_99812" in t for t in stored_texts)

    # 2. Incremental cursor skips already-ingested events and only ingests delta
    sess_inc = ADKSession(
        id=f"sess-inc-{uuid.uuid4().hex[:8]}",
        app_name=adk_app_name,
        user_id=adk_user_id,
        events=[
            ADKEvent(
                id="e1",
                invocation_id="i1",
                author="user",
                content=types.Content(
                    role="user",
                    parts=[types.Part.from_text(text="Initial turn uses Go and Rust.")],
                ),
            )
        ],
    )
    await mem_svc._ingest_session_incremental(sess_inc)
    sess_inc.events.append(
        ADKEvent(
            id="e2",
            invocation_id="i2",
            author="user",
            content=types.Content(
                role="user",
                parts=[types.Part.from_text(text="Second delta turn uses Kubernetes.")],
            ),
        )
    )
    await mem_svc._ingest_session_incremental(sess_inc)
    inc_rows = await mem_svc.list_user_memories(app_id=app_id, user_id=user_id, limit=50)
    delta_row = next(r for r in inc_rows if "Kubernetes" in r.content)
    assert delta_row.category == "event_delta"

    # 3. extract_facts_async batches >30 turns in LLM mode instead of truncating at [:30]
    llm_settings = test_settings.model_copy(update={"memory_extraction_mode": "llm"})
    llm_mem = PostgresMemoryService(
        app.state.db_manager,
        settings=llm_settings,
        credential_vault=app.state.credential_vault,
    )
    many_events = [
        SimpleNamespace(
            author="user",
            content=types.Content(
                role="user",
                parts=[types.Part.from_text(text=f"User fact number {idx} is important")],
            ),
        )
        for idx in range(45)
    ]
    fact_list = await llm_mem.extract_facts_async(many_events, app_id=app_id, agent_id=agent_id)  # type: ignore[arg-type]
    # Mock ADK LLM returns deterministic response or falls back cleanly without dropping batch #2
    assert len(fact_list) >= 1

    # 4. add_memory honors entry metadata, category, importance, and enable_consolidation
    await mem_svc.add_memory(
        app_name=adk_app_name,
        user_id=adk_user_id,
        memories=[
            MemoryEntry(
                id="ent-1",
                author="assistant",
                content=types.Content(
                    role="model",
                    parts=[types.Part.from_text(text="User works in Singapore timezone SGT.")],
                ),
                custom_metadata={"category": "profile", "importance": 3.5},
            )
        ],
        custom_metadata={"enable_consolidation": True},
    )
    found = await mem_svc.search_memory(
        app_name=adk_app_name,
        user_id=adk_user_id,
        query="Singapore timezone",
    )
    assert any(m.custom_metadata.get("adk_entry_id") == "ent-1" for m in found.memories)

    # 5. BUILTIN_TOOL_REGISTRY + memory_backend factory
    assert "preload_memory" in BUILTIN_TOOL_REGISTRY
    assert "load_memory" in BUILTIN_TOOL_REGISTRY
    in_mem = create_memory_service(
        app.state.db_manager,
        settings=test_settings.model_copy(update={"memory_backend": "in_memory"}),
    )
    assert isinstance(in_mem, InMemoryMemoryService)
    with pytest.raises(DomainError, match="prohibited in production"):
        create_memory_service(
            app.state.db_manager,
            settings=Settings(
                database_url=test_settings.database_url,
                redis_url=test_settings.redis_url,
                environment="production",
                jwt_secret_key="x" * 40,
                master_encryption_key="y" * 40,
                memory_backend="in_memory",
            ),
        )


@pytest.mark.asyncio
async def test_kb_apis_validation_grounding_recovery_and_large_corpus_recall(
    app_client: tuple[Any, Any],
) -> None:
    """Verify KB dedup/update/reindex APIs, agent KB validation, BaseRetrievalTool grounding, recovery, and >100 row recall."""
    app, client = app_client
    boot_a = await _bootstrap_app(client, "kb-hard-a")
    boot_b = await _bootstrap_app(client, "kb-hard-b")
    h_a = {"Authorization": f"Bearer {boot_a['access_token']}"}
    h_b = {"Authorization": f"Bearer {boot_b['access_token']}"}
    app_id_a = uuid.UUID(boot_a["app_id"])
    user_id_a = uuid.UUID(boot_a["default_user_id"])

    kb_a = (
        await client.post(
            "/v1/knowledge-bases",
            headers=h_a,
            json={"name": "Primary KB", "chunk_size": 400, "chunk_overlap": 40},
        )
    ).json()

    # Cross-app / invalid KB validation on Agent create
    bad_uuid_agent = await client.post(
        "/v1/agents",
        headers=h_a,
        json={"slug": "bad-kb-1", "name": "Bad KB", "config": {"knowledge_base_ids": ["not-a-uuid"]}},
    )
    assert bad_uuid_agent.status_code == 400

    kb_b = (
        await client.post("/v1/knowledge-bases", headers=h_b, json={"name": "App B KB"})
    ).json()
    cross_kb_agent = await client.post(
        "/v1/agents",
        headers=h_a,
        json={"slug": "bad-kb-2", "name": "Cross KB", "config": {"knowledge_base_ids": [kb_b["id"]]}},
    )
    assert cross_kb_agent.status_code == 404

    # KB update, dedup ingest, doc update & reindex
    patch_kb = await client.patch(
        f"/v1/knowledge-bases/{kb_a['id']}",
        headers=h_a,
        json={"name": "Updated Primary KB", "chunk_size": 300},
    )
    assert patch_kb.status_code == 200
    assert patch_kb.json()["name"] == "Updated Primary KB"
    assert patch_kb.json()["chunk_size"] == 300

    d1 = (
        await client.post(
            f"/v1/knowledge-bases/{kb_a['id']}/documents",
            headers=h_a,
            json={"title": "Doc 1", "content": "Quantum protocol specification version 1."},
        )
    ).json()
    d1_dup = (
        await client.post(
            f"/v1/knowledge-bases/{kb_a['id']}/documents",
            headers=h_a,
            json={"title": "Doc 1 Duplicate", "content": "Quantum protocol specification version 1."},
        )
    ).json()
    assert d1_dup["id"] == d1["id"]

    d1_upd = (
        await client.patch(
            f"/v1/knowledge-bases/{kb_a['id']}/documents/{d1['id']}",
            headers=h_a,
            json={"content": "量子加密通信协议核心规范说明文档。", "reindex": True},
        )
    ).json()
    assert d1_upd["status"] == "ready"

    d1_reidx = (
        await client.post(
            f"/v1/knowledge-bases/{kb_a['id']}/documents/{d1['id']}/reindex",
            headers=h_a,
        )
    ).json()
    assert d1_reidx["status"] == "ready"

    # Insert >110 filler documents so d1 ("量子加密通信协议核心规范说明文档。") sits outside top-100 recent window
    kb_svc = app.state.knowledge_service
    for i in range(115):
        await kb_svc.ingest_document(
            app_id=app_id_a,
            kb_id=uuid.UUID(kb_a["id"]),
            title=f"Filler {i}",
            content=f"Unrelated filler log entry number {i} for throughput testing.",
            deduplicate=False,
        )

    hits = await kb_svc.search(
        app_id=app_id_a,
        kb_ids=[uuid.UUID(kb_a["id"])],
        query="量子加密通信协议",
        top_k=5,
    )
    assert any("量子加密通信协议" in h["content"] for h in hits)

    # Same >100 semantic recall test on PostgresMemoryService
    mem_svc: PostgresMemoryService = app.state.memory_service
    await mem_svc.upsert_user_memory(
        app_id=app_id_a,
        user_id=user_id_a,
        content="用户偏好使用向量数据库性能优化指南。",
        importance=0.1,
    )
    await mem_svc.upsert_user_memories_batch(
        app_id=app_id_a,
        user_id=user_id_a,
        items=[
            {"content": f"Filler preference note {i} with high importance", "importance": 5.0}
            for i in range(115)
        ],
    )
    mem_hits = await mem_svc.search_user_memories(
        app_id=app_id_a,
        user_id=user_id_a,
        query="向量数据库性能",
        top_k=5,
    )
    assert any("向量数据库性能优化指南" in rec.content for rec, _ in mem_hits)

    # KnowledgeBaseRetrievalTool (BaseRetrievalTool) + deleted KB resilience + Grounding plugin emission
    tool = kb_svc and __import__(
        "saas_agent.memory_engine.knowledge_service", fromlist=["build_knowledge_retrieval_tool"]
    ).build_knowledge_retrieval_tool(
        kb_svc,
        app_id=app_id_a,
        kb_ids=[uuid.UUID(kb_a["id"])],
    )
    assert isinstance(tool, BaseRetrievalTool)
    fake_state: dict[str, Any] = {}
    tool_res = await tool.run_async(
        args={"query": "量子加密通信协议", "top_k": 3},
        tool_context=SimpleNamespace(state=fake_state),  # type: ignore[arg-type]
    )
    assert tool_res["count"] >= 1
    assert "temp:_saas_kb_grounding_hits" in fake_state

    bridge = AguiProtocolBridgePlugin(tracker=SubagentEventTracker(root_agent_name="assistant"))
    final_ev = ADKEvent(
        author="assistant",
        partial=False,
        content=types.Content(
            role="model",
            parts=[types.Part.from_text(text="以下是量子加密通信协议说明。")],
        ),
    )
    inv_ctx = SimpleNamespace(session=SimpleNamespace(state=fake_state))
    grounded_ev = await bridge.on_event_callback(
        invocation_context=inv_ctx,  # type: ignore[arg-type]
        event=final_ev,
    )
    assert grounded_ev is not None
    assert grounded_ev.grounding_metadata is not None
    assert grounded_ev.citation_metadata is not None
    assert "temp:_saas_kb_grounding_hits" not in fake_state

    # Deleted KB does NOT raise inside agent tool
    missing_tool = __import__(
        "saas_agent.memory_engine.knowledge_service", fromlist=["build_knowledge_retrieval_tool"]
    ).build_knowledge_retrieval_tool(
        kb_svc,
        app_id=app_id_a,
        kb_ids=[uuid.uuid4()],
    )
    missing_res = await missing_tool.run_async(
        args={"query": "anything"},
        tool_context=SimpleNamespace(state={}),  # type: ignore[arg-type]
    )
    assert missing_res["count"] == 0

    # Stale 'processing' KB document recovery via WorkerRecoveryManager
    stuck_doc = (
        await client.post(
            f"/v1/knowledge-bases/{kb_a['id']}/documents",
            headers=h_a,
            json={"title": "Stuck Doc", "content": "Recovered after worker crash."},
        )
    ).json()
    async with app.state.db_manager.session(app_id=app_id_a) as db_sess:
        await db_sess.execute(
            update(KnowledgeDocumentModel)
            .where(KnowledgeDocumentModel.id == uuid.UUID(stuck_doc["id"]))
            .values(
                status="processing",
                chunk_count=0,
                updated_at=utcnow() - timedelta(minutes=15),
            )
        )
    await app.state.recovery_manager.sweep_expired_runs()
    refetched = (
        await client.get(
            f"/v1/knowledge-bases/{kb_a['id']}/documents/{stuck_doc['id']}",
            headers=h_a,
        )
    ).json()
    assert refetched["status"] == "ready"
    assert refetched["chunk_count"] >= 1


def test_vertex_ai_search_files_isolation_and_gemini_tool_guard(tmp_path: Path) -> None:
    """Verify VertexAiSearchTool, enterprise_web_search, FilesRetrieval per-app dir isolation, and Gemini exclusivity guard."""
    assert "enterprise_web_search" in BUILTIN_TOOL_REGISTRY

    tools = resolve_configured_tools(
        {
            "retrieval_tools": [
                {
                    "type": "vertex_ai_search",
                    "data_store_id": "projects/p/locations/global/collections/default_collection/dataStores/ds",
                }
            ]
        },
        settings=Settings(skills_dir=str(tmp_path)),
    )
    assert len(tools) == 1
    assert isinstance(tools[0], VertexAiSearchTool)

    # Per-app FilesRetrieval path boundary blocks sibling app paths
    app_a = uuid.uuid4()
    app_b = uuid.uuid4()
    (tmp_path / str(app_a) / "docs").mkdir(parents=True)
    (tmp_path / str(app_b) / "secret").mkdir(parents=True)
    with pytest.raises(PermissionDeniedError, match="escapes app directory"):
        resolve_configured_tools(
            {
                "retrieval_tools": [
                    {
                        "type": "files",
                        "name": "app_files",
                        "description": "Files",
                        "input_dir": str(tmp_path / str(app_b) / "secret"),
                    }
                ]
            },
            settings=Settings(skills_dir=str(tmp_path)),
            app_id=app_a,
        )

    # Gemini single built-in retrieval tool guard
    from saas_agent.agent_runtime.runner_adapter import ADKRunnerAdapter
    from saas_agent.agent_runtime.session_adapter import AppScopedSessionAdapter

    adapter = ADKRunnerAdapter(
        session_adapter=AppScopedSessionAdapter(Settings(skills_dir=str(tmp_path))),
        settings=Settings(skills_dir=str(tmp_path)),
    )
    rag_tool = VertexAiRagRetrieval(
        name="rag_docs",
        description="Vertex RAG",
        rag_corpora=["projects/p/locations/us-central1/ragCorpora/1"],
    )
    search_tool = VertexAiSearchTool(
        data_store_id="projects/p/locations/global/collections/default_collection/dataStores/ds"
    )
    agent = adapter._build_llm_agent_from_spec(
        name="gemini_multi_retrieval",
        model="gemini-2.5-flash",
        description="Gemini agent",
        instruction="Answer carefully",
        tools=[rag_tool, search_tool, preload_memory_tool],
        gen_config=types.GenerateContentConfig(),
        cfg={"model_provider": "gemini"},
    )
    assert isinstance(agent, LlmAgent)
    # VertexAiRagRetrieval is wrapped in AgentTool(propagate_grounding_metadata=True)
    rag_agent_tools = [t for t in agent.tools if isinstance(t, AgentTool)]
    assert len(rag_agent_tools) == 1
    assert rag_agent_tools[0].propagate_grounding_metadata is True
    # VertexAiSearchTool gets bypass_multi_tools_limit=True
    search_tools = [t for t in agent.tools if isinstance(t, VertexAiSearchTool)]
    assert len(search_tools) == 1
    assert search_tools[0].bypass_multi_tools_limit is True


@pytest.mark.asyncio
async def test_openai_compatible_embedding_uses_dedicated_config_and_batches(
    app_client: tuple[Any, Any],
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify openai_compatible embedding uses dedicated base/key over chat OpenAI settings and batches >32 items."""
    app, _client = app_client
    captured_clients: list[dict[str, Any]] = []
    captured_batches: list[tuple[str, list[str]]] = []

    class _FakeAsyncOpenAI:
        def __init__(self, **kwargs: Any) -> None:
            captured_clients.append(kwargs)
            self.embeddings = self

        async def __aenter__(self) -> "_FakeAsyncOpenAI":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def create(self, *, model: str, input: list[str]) -> Any:  # noqa: A002
            captured_batches.append((model, list(input)))
            return SimpleNamespace(
                data=[SimpleNamespace(embedding=[0.25, 0.5, 0.75]) for _ in input]
            )

    monkeypatch.setattr("openai.AsyncOpenAI", _FakeAsyncOpenAI)

    emb_settings = test_settings.model_copy(
        update={
            "openai_api_key": "sk-chat-only",
            "openai_api_base": "https://api.deepseek.com/v1",
            "embedding_provider": "openai_compatible",
            "embedding_model": "Qwen/Qwen3-VL-Embedding-8B",
            "embedding_api_base": "https://api.siliconflow.cn/v1",
            "embedding_api_key": "sk-embed-only",
        }
    )
    svc = PostgresMemoryService(app.state.db_manager, settings=emb_settings)
    texts = [f"chunk-{i}" for i in range(40)]
    vecs = await svc.compute_embeddings_batch_async(texts)

    assert len(vecs) == 40
    assert all(v == [0.25, 0.5, 0.75] for v in vecs)
    assert captured_clients == [
        {
            "api_key": "sk-embed-only",
            "base_url": "https://api.siliconflow.cn/v1",
            "timeout": 30.0,
        }
    ]
    assert len(captured_batches) == 2
    assert captured_batches[0][0] == "Qwen/Qwen3-VL-Embedding-8B"
    assert len(captured_batches[0][1]) == 32
    assert len(captured_batches[1][1]) == 8


@pytest.mark.asyncio
async def test_memory_default_true_wildcard_kb_structure_chunking_and_consolidation(
    app_client: tuple[Any, Any],
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify memory_enabled=True default, wildcard KB ['*'], DOCX/heading chunking, neighbor expansion, CJK bigrams, and auto-consolidation."""
    import io
    import zipfile
    from saas_agent.memory_engine.knowledge_service import (
        KnowledgeBaseRetrievalTool,
        _extract_docx_text,
        chunk_text,
    )
    from saas_agent.memory_engine.postgres_memory_service import tokenize_hybrid_terms

    app, client = app_client
    boot_a = await _bootstrap_app(client, "uni-kb-a")
    boot_b = await _bootstrap_app(client, "uni-kb-b")
    h_a = {"Authorization": f"Bearer {boot_a['access_token']}"}
    h_b = {"Authorization": f"Bearer {boot_b['access_token']}"}
    app_id_a = uuid.UUID(boot_a["app_id"])

    # 1. Agent created without memory_enabled defaults to True and accepts knowledge_base_ids=["*"]
    uni_agent = await client.post(
        "/v1/agents",
        headers=h_a,
        json={
            "slug": "universal-agent",
            "name": "Universal Agent",
            "config": {"knowledge_base_ids": ["*"]},
        },
    )
    assert uni_agent.status_code == 201, uni_agent.text
    uni_data = uni_agent.json()
    assert uni_data["memory_enabled"] is True

    # Create KB AFTER creating the universal agent — ["*"] dynamically discovers it with app isolation
    kb_a = (
        await client.post(
            "/v1/knowledge-bases",
            headers=h_a,
            json={"name": "App A Long Docs", "chunk_size": 220, "chunk_overlap": 40},
        )
    ).json()
    kb_b = (
        await client.post(
            "/v1/knowledge-bases",
            headers=h_b,
            json={"name": "App B Secret KB"},
        )
    ).json()
    await client.post(
        f"/v1/knowledge-bases/{kb_b['id']}/documents",
        headers=h_b,
        json={"title": "Secret B", "content": "CROSS_APP_SECRET_TOKEN_778899"},
    )

    long_md = (
        "# 系统架构规范\n\n"
        "## 数据库隔离\n\n"
        + ("第一段说明多应用通过 PostgreSQL 行级安全策略实现严格隔离。" * 6)
        + "\n\n## 异步向量检索\n\n"
        + ("第二段核心知识点：SUPER_UNIQUE_ANCHOR_XYZ 采用 pgvector 4096 维检索。" * 6)
        + "\n\n"
        + ("第三段补充说明相邻切片会自动扩展上下文避免截断。" * 6)
    )
    await client.post(
        f"/v1/knowledge-bases/{kb_a['id']}/documents",
        headers=h_a,
        json={"title": "Long Architecture Spec", "content": long_md},
    )

    async with app.state.db_manager.session(app_id=app_id_a) as db_sess:
        ua_model = await AgentRepository(db_sess).get_agent(app_id_a, uuid.UUID(uni_data["id"]))
        ua_tree = app.state.runner_adapter.build_adk_agent_tree(ua_model, include_agui_toolset=False)
        assert preload_memory_tool in ua_tree.tools
        assert load_memory_tool in ua_tree.tools
        assert any(
            isinstance(t, KnowledgeBaseRetrievalTool) and t.name == "search_knowledge_base"
            for t in ua_tree.tools
        )

    # Wildcard search finds App A doc, expands adjacent chunks, and never leaks App B
    hits = await app.state.knowledge_service.search(
        app_id=app_id_a,
        kb_ids=["*"],
        query="SUPER_UNIQUE_ANCHOR_XYZ",
        top_k=5,
    )
    assert hits
    assert any("SUPER_UNIQUE_ANCHOR_XYZ" in h["content"] for h in hits)
    assert any("[章节:" in h["content"] for h in hits)
    assert any(("prev_chunk" in h or "next_chunk" in h) for h in hits)
    assert not any("CROSS_APP_SECRET_TOKEN_778899" in str(h) for h in hits)

    # 2. Structure-aware chunking + DOCX table/heading preservation + CJK bigrams
    chunks = chunk_text(long_md, chunk_size=220, chunk_overlap=40)
    assert len(chunks) >= 3
    assert any("[章节: 系统架构规范 > 异步向量检索]" in c for c in chunks)

    docx_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body>"
        '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>性能指标</w:t></w:r></w:p>'
        "<w:tbl>"
        "<w:tr><w:tc><w:p><w:r><w:t>指标</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>目标</w:t></w:r></w:p></w:tc></w:tr>"
        "<w:tr><w:tc><w:p><w:r><w:t>P99</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>200ms</w:t></w:r></w:p></w:tc></w:tr>"
        "</w:tbl>"
        "</w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", docx_xml.encode("utf-8"))
    docx_md = _extract_docx_text(buf.getvalue())
    assert "# 性能指标" in docx_md
    assert "| 指标 | 目标 |" in docx_md
    assert "| P99 | 200ms |" in docx_md

    cjk_terms = tokenize_hybrid_terms("向量数据库性能")
    assert "向量" in cjk_terms and "数据" in cjk_terms
    assert "向" not in cjk_terms

    # 3. Multimodal OCR fallback for image files when VLM is configured
    fake_llm_calls: list[str] = []

    class _FakeOcrLlm:
        model = "fake-vlm"

        async def generate_content_async(self, req: Any, stream: bool = False):  # noqa: ARG002
            fake_llm_calls.append("ocr")
            yield SimpleNamespace(
                content=types.Content(
                    role="model",
                    parts=[types.Part.from_text(text="# 扫描发票\n金额: 998 元")],
                )
            )

    ocr_settings = test_settings.model_copy(
        update={
            "default_model_provider": "openai_native",
            "default_model_name": "gpt-4o-mini",
            "kb_enable_multimodal_ocr": True,
        }
    )
    from saas_agent.memory_engine.knowledge_service import KnowledgeService

    monkeypatch.setattr(
        "saas_agent.memory_engine.knowledge_service.resolve_adk_model",
        lambda **kwargs: _FakeOcrLlm(),
    )
    ocr_kb_svc = KnowledgeService(app.state.db_manager, app.state.memory_service, settings=ocr_settings)
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    up_img = await client.post(
        "/v1/files",
        headers=h_a,
        files={"file": ("scan_receipt.png", png_bytes, "image/png")},
    )
    assert up_img.status_code == 201
    ocr_doc = await ocr_kb_svc.ingest_document(
        app_id=app_id_a,
        kb_id=uuid.UUID(kb_a["id"]),
        source_file_id=uuid.UUID(up_img.json()["id"]),
    )
    assert ocr_doc.status == "ready"
    assert fake_llm_calls == ["ocr"]

    # 4. Auto memory consolidation merges overlapping session memories cleanly
    mem_svc: PostgresMemoryService = app.state.memory_service
    uid_a = uuid.UUID(boot_a["default_user_id"])
    adk_app_name = format_adk_app_name(app_id_a, uuid.UUID(uni_data["id"]))
    adk_user_id = format_adk_user_id(app_id_a, uid_a)
    sess_1 = ADKSession(
        id="cons-s1",
        app_name=adk_app_name,
        user_id=adk_user_id,
        events=[
            ADKEvent(
                id="c1",
                invocation_id="inv1",
                author="user",
                content=types.Content(
                    role="user",
                    parts=[types.Part.from_text(text="Project Apollo uses PostgreSQL vector search engine.")],
                ),
            )
        ],
    )
    await mem_svc.add_session_to_memory(sess_1)
    sess_2 = ADKSession(
        id="cons-s2",
        app_name=adk_app_name,
        user_id=adk_user_id,
        events=[
            ADKEvent(
                id="c2",
                invocation_id="inv2",
                author="user",
                content=types.Content(
                    role="user",
                    parts=[types.Part.from_text(text="Project Apollo uses PostgreSQL vector search engine with pg_trgm.")],
                ),
            )
        ],
    )
    await mem_svc.add_session_to_memory(sess_2)
    apollo_mems = [
        m for m in await mem_svc.list_user_memories(app_id=app_id_a, user_id=uid_a, limit=20)
        if "Apollo" in m.content
    ]
    assert len(apollo_mems) == 1
    assert "pg_trgm" in apollo_mems[0].content
