"""Tests for Knowledge/RAG metadata inheritance, SQL pre-filtering, and ADK ToolContext filtering."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
import uuid

from google.adk.models.llm_response import LlmResponse
from google.adk.tools.retrieval.base_retrieval_tool import BaseRetrievalTool
from google.genai import types
import pytest
from sqlalchemy import select, text, update

from saas_agent.agent_runtime.agent_spec import AgentNodeSpec
from saas_agent.agent_runtime.model_router import DeterministicMockLlm
from saas_agent.domain.exceptions import DomainError
from saas_agent.domain.models import KnowledgeChunkModel, KnowledgeDocumentModel, utcnow
from saas_agent.domain.repositories import AgentRepository
from saas_agent.memory_engine.knowledge_service import (
    KnowledgeBaseRetrievalTool,
    KnowledgeService,
    build_knowledge_retrieval_tool,
)


async def _bootstrap_app(client: Any, slug: str) -> dict[str, Any]:
    resp = await client.post("/v1/apps", json={"slug": slug, "name": slug})
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


async def _wait_for_run_terminal(
    client: Any,
    headers: dict[str, str],
    run_id: str,
    timeout: float = 10.0,
) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        resp = await client.get(f"/v1/runs/{run_id}", headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        if data["status"] in ("completed", "paused", "failed", "cancelled"):
            return data
        await asyncio.sleep(0.05)
    raise AssertionError(f"Run {run_id} did not reach terminal state within {timeout}s")


@pytest.mark.asyncio
async def test_kb_chunk_metadata_inheritance_sync_dedup_update_and_recovery(
    app_client: tuple[Any, Any],
) -> None:
    """Verify chunks inherit doc metadata across sync, async, dedup, PATCH metadata-only, and recovery."""
    app, client = app_client
    boot = await _bootstrap_app(client, "kb-meta-sync")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    app_id = uuid.UUID(boot["app_id"])

    # Verify GIN index on knowledge_chunks.metadata_json exists in PostgreSQL
    async with app.state.db_manager.engine.connect() as conn:
        idx_name = (
            await conn.execute(
                text(
                    "SELECT indexname FROM pg_indexes "
                    "WHERE tablename = 'knowledge_chunks' "
                    "AND indexname = 'idx_knowledge_chunks_metadata_gin'"
                )
            )
        ).scalar()
        assert idx_name == "idx_knowledge_chunks_metadata_gin"

    kb = (
        await client.post(
            "/v1/knowledge-bases",
            headers=headers,
            json={"name": "Parenting Cards"},
        )
    ).json()
    kb_id = uuid.UUID(kb["id"])

    # 1. Sync ingest inherits metadata while preserving system keys
    doc1 = (
        await client.post(
            f"/v1/knowledge-bases/{kb['id']}/documents",
            headers=headers,
            json={
                "title": "Toddler Meltdown Card",
                "content": "当2岁幼儿情绪崩溃哭闹时，先共情拥抱并提供安全角安抚。",
                "metadata": {
                    "stage_id": "toddler_1_3",
                    "dimension": "emotion",
                    "tags": ["meltdown", "soothing"],
                    "title": "should-not-overwrite-system-title",
                    "chunk_index": 999,
                },
            },
        )
    ).json()

    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        chunks = (
            await db_sess.scalars(
                select(KnowledgeChunkModel).where(
                    KnowledgeChunkModel.app_id == app_id,
                    KnowledgeChunkModel.document_id == uuid.UUID(doc1["id"]),
                )
            )
        ).all()
        assert len(chunks) >= 1
        assert chunks[0].metadata_json["stage_id"] == "toddler_1_3"
        assert chunks[0].metadata_json["dimension"] == "emotion"
        assert chunks[0].metadata_json["tags"] == ["meltdown", "soothing"]
        assert chunks[0].metadata_json["title"] == "Toddler Meltdown Card"
        assert chunks[0].metadata_json["chunk_index"] == 0

    # 2. Deduplicated ingest merges new metadata onto existing chunks
    dup_resp = await client.post(
        f"/v1/knowledge-bases/{kb['id']}/documents",
        headers=headers,
        json={
            "title": "Toddler Meltdown Card",
            "content": "当2岁幼儿情绪崩溃哭闹时，先共情拥抱并提供安全角安抚。",
            "metadata": {"priority": "high"},
            "deduplicate": True,
        },
    )
    assert dup_resp.status_code == 201
    assert dup_resp.json()["id"] == doc1["id"]

    # 3. PATCH metadata without reindex=True syncs existing chunks immediately
    patch_resp = await client.patch(
        f"/v1/knowledge-bases/{kb['id']}/documents/{doc1['id']}",
        headers=headers,
        json={
            "title": "Toddler Meltdown Card v2",
            "metadata": {"stage_id": "toddler_1_3", "dimension": "emotion_v2"},
            "reindex": False,
        },
    )
    assert patch_resp.status_code == 200
    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        ch_after = await db_sess.scalar(
            select(KnowledgeChunkModel).where(
                KnowledgeChunkModel.app_id == app_id,
                KnowledgeChunkModel.document_id == uuid.UUID(doc1["id"]),
            )
        )
        assert ch_after is not None
        assert ch_after.metadata_json["dimension"] == "emotion_v2"
        assert ch_after.metadata_json["title"] == "Toddler Meltdown Card v2"
        assert "priority" not in ch_after.metadata_json

    # 4. Async ingest & crash recovery preserve document metadata on chunks
    async_doc = (
        await client.post(
            f"/v1/knowledge-bases/{kb['id']}/documents",
            headers=headers,
            json={
                "title": "Async Infant Card",
                "content": "0-1岁婴儿夜晚惊醒情绪崩溃时的轻拍安抚步骤。",
                "metadata": {"stage_id": "infant_0_1", "dimension": "sleep"},
                "async_ingest": True,
            },
        )
    )
    assert async_doc.status_code == 202
    async_doc_id = async_doc.json()["id"]
    for _ in range(40):
        cur = (
            await client.get(
                f"/v1/knowledge-bases/{kb['id']}/documents/{async_doc_id}",
                headers=headers,
            )
        ).json()
        if cur["status"] == "ready":
            break
        await asyncio.sleep(0.05)
    assert cur["status"] == "ready"

    # Simulate crash recovery on async_doc
    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        await db_sess.execute(
            update(KnowledgeDocumentModel)
            .where(KnowledgeDocumentModel.id == uuid.UUID(async_doc_id))
            .values(
                status="processing",
                chunk_count=0,
                updated_at=utcnow() - timedelta(minutes=15),
            )
        )
    kb_svc: KnowledgeService = app.state.knowledge_service
    recovered = await kb_svc.recover_stuck_documents(stale_seconds=60.0)
    assert uuid.UUID(async_doc_id) in recovered

    hits = await kb_svc.search(
        app_id=app_id,
        kb_ids=[kb_id],
        query="",
        filters={"stage_id": "infant_0_1"},
    )
    assert len(hits) == 1
    assert hits[0]["metadata"]["stage_id"] == "infant_0_1"
    assert hits[0]["metadata"]["dimension"] == "sleep"


@pytest.mark.asyncio
async def test_kb_search_sql_prefiltering_and_rest_api(
    app_client: tuple[Any, Any],
) -> None:
    """Verify metadata pre-filtering prevents cross-stage leakage across lexical, vector, and empty queries."""
    app, client = app_client
    boot = await _bootstrap_app(client, "kb-meta-filter")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    app_id = uuid.UUID(boot["app_id"])

    kb = (
        await client.post(
            "/v1/knowledge-bases",
            headers=headers,
            json={"name": "0-18 Parenting Knowledge"},
        )
    ).json()

    docs = [
        {
            "title": "2岁幼儿情绪崩溃处理",
            "content": "情绪崩溃处理指南：当2岁幼儿发生情绪崩溃时，蹲下来拥抱并命名情绪。",
            "metadata": {"stage_id": "toddler_1_3", "dimension": "emotion"},
        },
        {
            "title": "14岁青少年情绪崩溃沟通",
            "content": "情绪崩溃处理指南：面对14岁青少年情绪崩溃，先给予独处空间并约定事后对话。",
            "metadata": {"stage_id": "teen_13_18", "dimension": "emotion"},
        },
        {
            "title": "1-6岁睡眠过渡方案",
            "content": "睡前情绪崩溃与入睡困难安抚仪式。",
            "metadata": {
                "stage_id": ["toddler_1_3", "preschool_3_6"],
                "dimension": "sleep",
            },
        },
    ]
    for d in docs:
        r = await client.post(
            f"/v1/knowledge-bases/{kb['id']}/documents",
            headers=headers,
            json=d,
        )
        assert r.status_code == 201

    # Add >60 teen filler docs so without pre-filtering teen docs could crowd candidate window
    kb_svc: KnowledgeService = app.state.knowledge_service
    for i in range(60):
        await kb_svc.ingest_document(
            app_id=app_id,
            kb_id=uuid.UUID(kb["id"]),
            title=f"Teen Filler {i}",
            content=f"青少年情绪崩溃扩展案例 {i}：情绪崩溃与学业压力疏导。",
            metadata={"stage_id": "teen_13_18", "dimension": "emotion"},
            deduplicate=False,
        )

    # 1. Stage filter blocks teen methods from toddler search
    toddler_resp = await client.post(
        f"/v1/knowledge-bases/{kb['id']}/search",
        headers=headers,
        json={
            "query": "情绪崩溃",
            "top_k": 10,
            "filters": {"stage_id": "toddler_1_3"},
        },
    )
    assert toddler_resp.status_code == 200
    toddler_hits = toddler_resp.json()
    assert len(toddler_hits) >= 1
    assert any("蹲下来拥抱" in h["content"] for h in toddler_hits)
    assert not any("14岁青少年" in h["content"] or "Teen Filler" in h["metadata"]["title"] for h in toddler_hits)

    # 2. Multi-key AND filter (stage_id + dimension) narrows to exact match
    toddler_emotion_resp = await client.post(
        f"/v1/knowledge-bases/{kb['id']}/search",
        headers=headers,
        json={
            "query": "情绪崩溃",
            "top_k": 10,
            "filters": {"stage_id": "toddler_1_3", "dimension": "emotion"},
        },
    )
    assert toddler_emotion_resp.status_code == 200
    te_hits = toddler_emotion_resp.json()
    assert len(te_hits) == 1
    assert te_hits[0]["metadata"]["title"] == "2岁幼儿情绪崩溃处理"

    # 3. Array metadata field matches scalar query AND list IN query
    preschool_sleep = await kb_svc.search(
        app_id=app_id,
        kb_ids=[uuid.UUID(kb["id"])],
        query="入睡困难",
        filters={"stage_id": ["preschool_3_6", "school_6_12"]},
    )
    assert len(preschool_sleep) == 1
    assert preschool_sleep[0]["metadata"]["dimension"] == "sleep"

    # 4. Invalid filter fails loudly with 400 DomainError
    bad_key = await client.post(
        f"/v1/knowledge-bases/{kb['id']}/search",
        headers=headers,
        json={"query": "情绪", "filters": {"stage_id;DROP": "toddler_1_3"}},
    )
    assert bad_key.status_code == 400

    empty_list = await client.post(
        f"/v1/knowledge-bases/{kb['id']}/search",
        headers=headers,
        json={"query": "情绪", "filters": {"stage_id": []}},
    )
    assert empty_list.status_code == 400


@pytest.mark.asyncio
async def test_adk_tool_context_state_guardrail_blueprint_cache_and_e2e_run(
    app_client: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify ADK ToolContext.state guardrail, Agentic RAG declaration, blueprint caching, and E2E Run."""
    app, client = app_client
    boot = await _bootstrap_app(client, "kb-adk-guard")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    app_id = uuid.UUID(boot["app_id"])

    kb = (
        await client.post(
            "/v1/knowledge-bases",
            headers=headers,
            json={"name": "Stage Guarded KB"},
        )
    ).json()

    await client.post(
        f"/v1/knowledge-bases/{kb['id']}/documents",
        headers=headers,
        json={
            "title": "2岁幼儿情绪卡",
            "content": "幼儿情绪崩溃：提供抱抱与冷静角。",
            "metadata": {"stage_id": "toddler_1_3", "dimension": "emotion"},
        },
    )
    await client.post(
        f"/v1/knowledge-bases/{kb['id']}/documents",
        headers=headers,
        json={
            "title": "15岁青春期情绪卡",
            "content": "青春期情绪崩溃：尊重边界与非暴力沟通。",
            "metadata": {"stage_id": "teen_13_18", "dimension": "emotion"},
        },
    )

    # Typo key rejected cleanly as 422 by CreateAgentRequest validation
    bad_agent = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": "typo-kf-agent",
            "name": "Typo Agent",
            "config": {"knowledge_filter": {"state_filters": {"stage_id": "user:stage_id"}}},
        },
    )
    assert bad_agent.status_code == 422

    # Valid ADK-aligned agent config: state_filters guardrail + llm_filter_fields enum
    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "parenting-rag-agent",
                "name": "Parenting RAG Agent",
                "system_instruction": "Answer parenting questions for stage {user:stage_id?}.",
                "config": {
                    "knowledge_base_ids": [kb["id"]],
                    "allow_scoped_state_keys": ["user:stage_id"],
                    "knowledge_filters": {
                        "state_filters": {"stage_id": "user:stage_id"},
                        "require_state_filters": True,
                        "llm_filter_fields": [
                            {
                                "name": "dimension",
                                "type": "string",
                                "enum": ["emotion", "sleep"],
                                "description": "Knowledge dimension",
                            }
                        ],
                    },
                    "propagate_knowledge_bases_to_subagents": True,
                    "sub_agents": [
                        {
                            "name": "emotion_specialist",
                            "instruction": "Handle emotion questions.",
                        }
                    ],
                },
            },
        )
    ).json()

    # 1. Blueprint cache remains shared across users & sub-agents inherit knowledge_filters
    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        agent_model = await AgentRepository(db_sess).get_agent(app_id, uuid.UUID(agent["id"]))
        tree_1 = app.state.runner_adapter.build_adk_agent_tree(agent_model, include_agui_toolset=False)
        tree_2 = app.state.runner_adapter.build_adk_agent_tree(agent_model, include_agui_toolset=False)
        assert tree_1 is tree_2

        root_kb_tool = next(
            t for t in tree_1.tools if isinstance(t, KnowledgeBaseRetrievalTool)
        )
        assert isinstance(root_kb_tool, BaseRetrievalTool)
        from google.adk.features import FeatureName
        from google.adk.features._feature_registry import temporary_feature_override

        decl = root_kb_tool._get_declaration()
        assert decl.parameters_json_schema is not None
        json_props = decl.parameters_json_schema.get("properties", {})
        assert "filters" in json_props
        assert "dimension" in json_props["filters"]["properties"]
        assert json_props["filters"]["properties"]["dimension"]["enum"] == ["emotion", "sleep"]
        # stage_id is a server-side ToolContext.state guardrail, not an exposed LLM param
        assert "stage_id" not in json_props["filters"]["properties"]

        with temporary_feature_override(FeatureName.JSON_SCHEMA_FOR_FUNC_DECL, False):
            legacy_decl = root_kb_tool._get_declaration()
            legacy_props = legacy_decl.parameters.properties if legacy_decl.parameters else {}
            assert "filters" in legacy_props
            assert "dimension" in legacy_props["filters"].properties
            assert legacy_props["filters"].properties["dimension"].enum == ["emotion", "sleep"]
            assert "stage_id" not in legacy_props["filters"].properties

        sub_kb_tool = next(
            t for t in tree_1.sub_agents[0].tools if isinstance(t, KnowledgeBaseRetrievalTool)
        )
        assert sub_kb_tool._state_filters == {"stage_id": "user:stage_id"}

    # 2. Direct tool call checks guardrail against LLM override & missing required state
    missing_res = await root_kb_tool.run_async(
        args={"query": "情绪崩溃", "filters": {"dimension": "emotion"}},
        tool_context=SimpleNamespace(state={}),  # type: ignore[arg-type]
    )
    assert missing_res["count"] == 0
    assert "Missing required session state" in missing_res["message"]

    # Even if LLM attempts to inject stage_id=teen_13_18, ToolContext user:stage_id=toddler_1_3 wins
    guarded_res = await root_kb_tool.run_async(
        args={
            "query": "情绪崩溃",
            "filters": {"stage_id": "teen_13_18", "dimension": "emotion"},
        },
        tool_context=SimpleNamespace(state={"user:stage_id": "toddler_1_3"}),  # type: ignore[arg-type]
    )
    assert guarded_res["count"] == 1
    assert guarded_res["results"][0]["metadata"]["stage_id"] == "toddler_1_3"
    assert guarded_res["filters"]["stage_id"] == "toddler_1_3"

    # Opt-in allow_llm_override_fields permits explicit override when configured
    override_tool = build_knowledge_retrieval_tool(
        app.state.knowledge_service,
        app_id=app_id,
        kb_ids=[uuid.UUID(kb["id"])],
        knowledge_filters={
            "state_filters": {"stage_id": "user:stage_id"},
            "allow_llm_override_fields": ["stage_id"],
            "llm_filter_fields": [
                {"name": "stage_id", "type": "string"},
                {"name": "dimension", "type": "string"},
            ],
        },
    )
    override_res = await override_tool.run_async(
        args={"query": "情绪崩溃", "filters": {"stage_id": "teen_13_18"}},
        tool_context=SimpleNamespace(state={"user:stage_id": "toddler_1_3"}),  # type: ignore[arg-type]
    )
    assert override_res["count"] == 1
    assert override_res["results"][0]["metadata"]["stage_id"] == "teen_13_18"

    # 3. End-to-end Run via POST /v1/conversations/{id}/runs with state={"user:stage_id": "toddler_1_3"}
    captured_tool_responses: list[dict[str, Any]] = []

    async def _mock_gen_with_kb_call(self: Any, llm_request: Any, stream: bool = False):
        has_fn_resp = False
        for content in reversed(llm_request.contents or []):
            for part in content.parts or []:
                if part.function_response is not None and part.function_response.name == "search_knowledge_base":
                    has_fn_resp = True
                    resp_dict = dict(part.function_response.response or {})
                    captured_tool_responses.append(resp_dict)
                    yield LlmResponse(
                        content=types.Content(
                            role="model",
                            parts=[
                                types.Part.from_text(
                                    text=f"RESULT:{resp_dict['results'][0]['metadata']['title']}"
                                )
                            ],
                        ),
                        partial=False,
                        turn_complete=True,
                    )
                    return
        if not has_fn_resp:
            yield LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                id="call_kb_1",
                                name="search_knowledge_base",
                                args={
                                    "query": "情绪崩溃",
                                    "filters": {"dimension": "emotion"},
                                },
                            )
                        )
                    ],
                ),
                partial=False,
                turn_complete=True,
            )

    monkeypatch.setattr(
        DeterministicMockLlm, "generate_content_async", _mock_gen_with_kb_call
    )

    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"], "title": "Toddler Session"},
        )
    ).json()
    run_resp = await client.post(
        f"/v1/conversations/{conv['id']}/runs",
        headers=headers,
        json={
            "message": "孩子两岁情绪崩溃怎么办？",
            "state": {"user:stage_id": "toddler_1_3"},
        },
    )
    assert run_resp.status_code in (200, 202)
    run_id = run_resp.json()["id"]
    term = await _wait_for_run_terminal(client, headers, run_id)
    assert term["status"] == "completed"
    assert len(captured_tool_responses) == 1
    assert captured_tool_responses[0]["count"] == 1
    assert captured_tool_responses[0]["results"][0]["metadata"]["stage_id"] == "toddler_1_3"

    # Verify AgentNodeSpec validation covers knowledge_filters
    spec = AgentNodeSpec.model_validate(
        {
            "name": "valid_node",
            "knowledge_base_ids": ["*"],
            "knowledge_filters": {
                "fixed_filters": {"locale": "zh-CN"},
                "state_filters": {"stage_id": "user:stage_id"},
                "allow_dynamic_filters": True,
            },
        }
    )
    assert spec.knowledge_filters is not None
    assert spec.knowledge_filters.fixed_filters == {"locale": "zh-CN"}
    with pytest.raises(DomainError):
        AgentNodeSpec.model_validate(
            {
                "name": "bad_node",
                "knowledge_filters": {"state_filters": {"bad;key": "user:x"}},
            }
        )
