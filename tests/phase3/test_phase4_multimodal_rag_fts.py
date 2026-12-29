"""Phase 4 integration tests: Multimodal file attachments in Runs, PDF/DOCX/HTML RAG parsing, async KB ingest, and FTS GIN retrieval."""

from __future__ import annotations

import asyncio
import io
import uuid
import zipfile

from ag_ui.core import ImageInputContent, InputContentUrlSource, RunAgentInput, UserMessage
import pytest

from saas_agent.domain.models import KnowledgeBaseModel, KnowledgeChunkModel, KnowledgeDocumentModel, MemoryRecordModel
from saas_agent.memory_engine.postgres_memory_service import compute_content_hash, compute_semantic_embedding


def _build_minimal_pdf(text_content: str) -> bytes:
    """Build a valid single-page PDF containing uncompressed ASCII text stream."""
    escaped = text_content.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream_data = f"BT\n/F1 12 Tf\n72 720 Td\n({escaped}) Tj\nET\n".encode("latin-1")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n"
        ),
        (
            f"4 0 obj\n<< /Length {len(stream_data)} >>\nstream\n".encode("latin-1")
            + stream_data
            + b"endstream\nendobj\n"
        ),
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("latin-1"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("latin-1"))
    out.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "latin-1"
        )
    )
    return bytes(out)


def _build_minimal_docx(paragraphs: list[str]) -> bytes:
    """Build a valid minimal `.docx` OOXML archive."""
    body_xml = "".join(
        f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs
    )
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body_xml}</w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))
    return buf.getvalue()


async def _wait_for_run(client, headers, run_id: str, timeout: float = 10.0) -> dict:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        resp = await client.get(f"/v1/runs/{run_id}", headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        if data["status"] in ("completed", "paused", "failed", "cancelled"):
            return data
        await asyncio.sleep(0.1)
    raise AssertionError(f"Run {run_id} did not terminate within {timeout}s")


@pytest.mark.asyncio
async def test_multimodal_file_ids_and_binary_ref_hydrate_into_adk_parts(
    app_client,
) -> None:
    """Verify uploaded `/v1/files` attach cleanly via `file_ids` and `BinaryInputContent(id=...)` with user isolation."""
    app, client = app_client

    app_data = (
        await client.post("/v1/apps", json={"slug": "mm-app", "name": "Multimodal App"})
    ).json()
    headers_a = {"Authorization": f"Bearer {app_data['access_token']}"}
    user_b = (
        await client.post(
            "/v1/apps/users",
            headers=headers_a,
            json={"external_sub": "mm-user-b", "display_name": "User B"},
        )
    ).json()
    headers_b = {"Authorization": f"Bearer {user_b['access_token']}"}

    # Tiny valid PNG header bytes
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    up_resp = await client.post(
        "/v1/files",
        headers=headers_a,
        files={"file": ("diagram.png", png_bytes, "image/png")},
    )
    assert up_resp.status_code == 201
    file_id = up_resp.json()["id"]

    agent = (
        await client.post(
            "/v1/agents",
            headers=headers_a,
            json={"slug": "mm-bot", "name": "MM Bot", "model_provider": "mock"},
        )
    ).json()
    conv_a = (
        await client.post(
            "/v1/conversations",
            headers=headers_a,
            json={"agent_id": agent["id"], "title": "MM Conv A"},
        )
    ).json()
    conv_b = (
        await client.post(
            "/v1/conversations",
            headers=headers_b,
            json={"agent_id": agent["id"], "title": "MM Conv B"},
        )
    ).json()

    # Cross-user isolation: User B cannot attach User A's file_id
    forbidden = await client.post(
        f"/v1/conversations/{conv_b['id']}/runs",
        headers=headers_b,
        json={"message": "Steal file", "file_ids": [file_id]},
    )
    assert forbidden.status_code == 404

    # User A attaches file_ids=[file_id] -> completes and ADK Session stores inline_data Part
    run1 = await client.post(
        f"/v1/conversations/{conv_a['id']}/runs",
        headers=headers_a,
        json={"message": "Inspect this image", "file_ids": [file_id]},
    )
    assert run1.status_code == 202
    done1 = await _wait_for_run(client, headers_a, run1.json()["id"])
    assert done1["status"] == "completed"

    # Also test AG-UI ImageInputContent(source=InputContentUrlSource(value="saasfile://<file_id>")) via agui_input
    agui_in = RunAgentInput(
        thread_id=conv_a["id"],
        run_id=f"run_{uuid.uuid4().hex[:8]}",
        state={},
        messages=[
            UserMessage(
                id="m-mm-2",
                role="user",
                content=[
                    ImageInputContent(
                        source=InputContentUrlSource(
                            value=f"saasfile://{file_id}",
                            mime_type="image/png",
                        ),
                        metadata={"filename": "diagram.png"},
                    )
                ],
            )
        ],
        tools=[],
        context=[],
        forwarded_props={},
    )
    run2 = await client.post(
        f"/v1/conversations/{conv_a['id']}/runs",
        headers=headers_a,
        json={"agui_input": agui_in.model_dump(by_alias=True, exclude_none=True)},
    )
    assert run2.status_code == 202
    done2 = await _wait_for_run(client, headers_a, run2.json()["id"])
    assert done2["status"] == "completed"

    # Verify ADK Session actually persisted the hydrated inline_data Blob(mime_type='image/png')
    async with app.state.db_manager.session(app_id=uuid.UUID(app_data["app_id"])) as db_sess:
        from saas_agent.domain.repositories import ConversationRepository

        binding = await ConversationRepository(db_sess).get_verified_session_binding(
            app_id=uuid.UUID(app_data["app_id"]),
            adk_session_id=done1["adk_session_id"],
            user_id=uuid.UUID(app_data["default_user_id"]),
        )
    adk_sess = await app.state.session_adapter.adk_db_service.get_session(
        app_name=binding.adk_app_name,
        user_id=binding.adk_user_id,
        session_id=binding.adk_session_id,
    )
    assert adk_sess is not None
    inline_blobs = [
        p.inline_data
        for evt in adk_sess.events
        if evt.content and evt.content.parts
        for p in evt.content.parts
        if getattr(p, "inline_data", None) is not None
    ]
    assert len(inline_blobs) >= 2
    assert any(b.mime_type == "image/png" and b.data == png_bytes for b in inline_blobs)


@pytest.mark.asyncio
async def test_rag_multiformat_pdf_docx_html_parsing_and_async_ingest(
    app_client,
) -> None:
    """Verify PDF, DOCX, HTML file ingestion and async_ingest=true background indexing."""
    _app, client = app_client

    app_data = (
        await client.post("/v1/apps", json={"slug": "rag-fmt-app", "name": "RAG Format App"})
    ).json()
    headers = {"Authorization": f"Bearer {app_data['access_token']}"}
    kb = (
        await client.post(
            "/v1/knowledge-bases",
            headers=headers,
            json={"name": "multi-format-kb", "chunk_size": 400, "chunk_overlap": 40},
        )
    ).json()
    kb_id = kb["id"]

    # 1. PDF ingestion via /v1/files
    pdf_bytes = _build_minimal_pdf("Polaris vector index specification 2026")
    pdf_file = (
        await client.post(
            "/v1/files",
            headers=headers,
            files={"file": ("spec.pdf", pdf_bytes, "application/pdf")},
        )
    ).json()
    pdf_doc = await client.post(
        f"/v1/knowledge-bases/{kb_id}/documents",
        headers=headers,
        json={"source_file_id": pdf_file["id"]},
    )
    assert pdf_doc.status_code == 201, pdf_doc.text
    assert pdf_doc.json()["status"] == "ready"
    assert pdf_doc.json()["chunk_count"] >= 1

    # 2. DOCX ingestion via /v1/files
    docx_bytes = _build_minimal_docx(
        ["Aurora architecture notes", "Subagent delegation supports depth limits"]
    )
    docx_file = (
        await client.post(
            "/v1/files",
            headers=headers,
            files={
                "file": (
                    "notes.docx",
                    docx_bytes,
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
            },
        )
    ).json()
    docx_doc = await client.post(
        f"/v1/knowledge-bases/{kb_id}/documents",
        headers=headers,
        json={"source_file_id": docx_file["id"]},
    )
    assert docx_doc.status_code == 201, docx_doc.text
    assert docx_doc.json()["status"] == "ready"

    # 3. HTML ingestion strips <script> and indexes visible body text asynchronously (202)
    html_bytes = b"<html><head><script>console.log('ignored_secret_script')</script></head><body><h1>Gin Index</h1><p>PostgreSQL tsvector full text retrieval</p></body></html>"
    html_file = (
        await client.post(
            "/v1/files",
            headers=headers,
            files={"file": ("guide.html", html_bytes, "text/html")},
        )
    ).json()
    html_doc = await client.post(
        f"/v1/knowledge-bases/{kb_id}/documents",
        headers=headers,
        json={"source_file_id": html_file["id"], "async_ingest": True},
    )
    assert html_doc.status_code == 202
    html_doc_id = html_doc.json()["id"]

    for _ in range(30):
        status_resp = await client.get(
            f"/v1/knowledge-bases/{kb_id}/documents/{html_doc_id}",
            headers=headers,
        )
        assert status_resp.status_code == 200
        if status_resp.json()["status"] == "ready":
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError("Async KB ingestion did not reach ready state")

    # Search confirms PDF, DOCX, and HTML content are all searchable while <script> was stripped
    pdf_hits = (
        await client.post(
            f"/v1/knowledge-bases/{kb_id}/search",
            headers=headers,
            json={"query": "Polaris specification", "top_k": 3},
        )
    ).json()
    assert any("Polaris" in h["content"] for h in pdf_hits)

    docx_hits = (
        await client.post(
            f"/v1/knowledge-bases/{kb_id}/search",
            headers=headers,
            json={"query": "Subagent delegation", "top_k": 3},
        )
    ).json()
    assert any("Subagent delegation" in h["content"] for h in docx_hits)

    script_hits = (
        await client.post(
            f"/v1/knowledge-bases/{kb_id}/search",
            headers=headers,
            json={"query": "ignored_secret_script", "top_k": 3},
        )
    ).json()
    assert not any("ignored_secret_script" in h["content"] for h in script_hits)


@pytest.mark.asyncio
async def test_postgresql_fts_gin_finds_oldest_record_beyond_500_row_cutoff(
    app_client,
) -> None:
    """Verify PostgreSQL `to_tsvector` GIN candidate stage surfaces oldest items beyond top-500 importance/recency."""
    app, client = app_client

    app_data = (
        await client.post("/v1/apps", json={"slug": "fts-scale-app", "name": "FTS Scale App"})
    ).json()
    headers = {"Authorization": f"Bearer {app_data['access_token']}"}
    app_id = uuid.UUID(app_data["app_id"])
    user_id = uuid.UUID(app_data["default_user_id"])

    # Seed 520 memories: 1 low-importance needle + 519 high-importance distractors
    needle_text = "User legacy project codename is quantum_entanglement_token_42"
    dummy_vec = compute_semantic_embedding("filler operational telemetry event")
    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        db_sess.add(
            MemoryRecordModel(
                app_id=app_id,
                user_id=user_id,
                content=needle_text,
                content_hash=compute_content_hash(needle_text),
                embedding=compute_semantic_embedding(needle_text),
                category="project",
                importance=0.1,
            )
        )
        for i in range(519):
            txt = f"Routine operational telemetry note number {i} without target keyword"
            db_sess.add(
                MemoryRecordModel(
                    app_id=app_id,
                    user_id=user_id,
                    content=txt,
                    content_hash=compute_content_hash(txt),
                    embedding=dummy_vec,
                    category="telemetry",
                    importance=9.0,
                )
            )
        await db_sess.flush()

    mem_hits = (
        await client.post(
            "/v1/memories/search",
            headers=headers,
            json={"query": "quantum_entanglement_token_42", "top_k": 3},
        )
    ).json()
    assert any("quantum_entanglement_token_42" in m["content"] for m in mem_hits)

    # Also seed 520 KB chunks: 1 needle chunk + 519 newer distractor chunks
    kb = (
        await client.post("/v1/knowledge-bases", headers=headers, json={"name": "scale-kb"})
    ).json()
    kb_id = uuid.UUID(kb["id"])
    async with app.state.db_manager.session(app_id=app_id) as db_sess:
        doc = KnowledgeDocumentModel(
            app_id=app_id,
            knowledge_base_id=kb_id,
            title="Large Archive",
            source_type="text",
            content_hash="scale_hash_01",
            raw_text="archive",
            status="ready",
            chunk_count=520,
        )
        db_sess.add(doc)
        await db_sess.flush()
        needle_chunk = "Archive secret: nebula_gateway_protocol_99 endpoint configuration"
        db_sess.add(
            KnowledgeChunkModel(
                app_id=app_id,
                knowledge_base_id=kb_id,
                document_id=doc.id,
                chunk_index=0,
                content=needle_chunk,
                embedding=compute_semantic_embedding(needle_chunk),
                token_estimate=6,
            )
        )
        for i in range(1, 520):
            db_sess.add(
                KnowledgeChunkModel(
                    app_id=app_id,
                    knowledge_base_id=kb_id,
                    document_id=doc.id,
                    chunk_index=i,
                    content=f"Standard archive filler paragraph {i}",
                    embedding=dummy_vec,
                    token_estimate=5,
                )
            )
        await db_sess.flush()

    kb_hits = (
        await client.post(
            f"/v1/knowledge-bases/{kb_id}/search",
            headers=headers,
            json={"query": "nebula_gateway_protocol_99", "top_k": 3},
        )
    ).json()
    assert any("nebula_gateway_protocol_99" in h["content"] for h in kb_hits)
