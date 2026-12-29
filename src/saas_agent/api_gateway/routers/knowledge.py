"""Knowledge Base & RAG Document Management REST API."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Optional
import uuid

from fastapi import APIRouter, Depends, Query, Request, Response, status
from pydantic import BaseModel, Field

from saas_agent.api_gateway.auth import (
    PrincipalContext,
    get_current_principal,
    require_scopes,
)
from saas_agent.domain.models import (
    KnowledgeBaseModel,
    KnowledgeChunkModel,
    KnowledgeDocumentModel,
)
from saas_agent.memory_engine.knowledge_service import KnowledgeService

router = APIRouter(prefix="/v1/knowledge-bases", tags=["knowledge & rag"])


class CreateKnowledgeBaseRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    description: Optional[str] = None
    chunk_size: int = Field(default=800, ge=100, le=8000)
    chunk_overlap: int = Field(default=120, ge=0, le=2000)


class UpdateKnowledgeBaseRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    description: Optional[str] = None
    chunk_size: Optional[int] = Field(default=None, ge=100, le=8000)
    chunk_overlap: Optional[int] = Field(default=None, ge=0, le=2000)
    is_active: Optional[bool] = None


class KnowledgeBaseResponse(BaseModel):
    id: uuid.UUID
    app_id: uuid.UUID
    name: str
    description: Optional[str]
    chunk_size: int
    chunk_overlap: int
    embedding_dim: int = 64
    embedding_provider: Optional[str] = None
    embedding_model: Optional[str] = None
    is_active: bool
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_orm_model(cls, kb: KnowledgeBaseModel) -> KnowledgeBaseResponse:
        return cls(
            id=kb.id,
            app_id=kb.app_id,
            name=kb.name,
            description=kb.description,
            chunk_size=kb.chunk_size,
            chunk_overlap=kb.chunk_overlap,
            embedding_dim=kb.embedding_dim,
            embedding_provider=kb.embedding_provider,
            embedding_model=kb.embedding_model,
            is_active=kb.is_active,
            created_at=kb.created_at,
            updated_at=kb.updated_at,
        )


class IngestDocumentRequest(BaseModel):
    title: Optional[str] = Field(default=None, max_length=255)
    content: Optional[str] = Field(default=None, max_length=1_000_000)
    source_type: str = Field(default="text", max_length=32)
    source_file_id: Optional[uuid.UUID] = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    async_ingest: bool = False
    deduplicate: bool = True
    contextual_enrichment: bool = False
    visibility: Literal["app", "user_private"] = "app"
    reject_unsafe: bool = False


class UpdateDocumentRequest(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=255)
    content: Optional[str] = Field(default=None, max_length=1_000_000)
    metadata: Optional[dict[str, Any]] = None
    reindex: bool = False
    async_ingest: bool = False
    contextual_enrichment: Optional[bool] = None
    visibility: Optional[Literal["app", "user_private"]] = None


class KnowledgeDocumentResponse(BaseModel):
    id: uuid.UUID
    app_id: uuid.UUID
    knowledge_base_id: uuid.UUID
    title: str
    source_type: str
    source_file_id: Optional[uuid.UUID]
    owner_user_id: Optional[uuid.UUID] = None
    visibility: str = "app"
    content_hash: str
    status: str
    chunk_count: int
    metadata: dict[str, Any]
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_orm_model(cls, doc: KnowledgeDocumentModel) -> KnowledgeDocumentResponse:
        return cls(
            id=doc.id,
            app_id=doc.app_id,
            knowledge_base_id=doc.knowledge_base_id,
            title=doc.title,
            source_type=doc.source_type,
            source_file_id=doc.source_file_id,
            owner_user_id=doc.owner_user_id,
            visibility=doc.visibility or "app",
            content_hash=doc.content_hash,
            status=doc.status,
            chunk_count=doc.chunk_count,
            metadata=doc.metadata_json or {},
            created_at=doc.created_at,
            updated_at=doc.updated_at,
        )


class KnowledgeChunkResponse(BaseModel):
    id: uuid.UUID
    app_id: uuid.UUID
    knowledge_base_id: uuid.UUID
    document_id: uuid.UUID
    chunk_index: int
    content: str
    token_estimate: int
    metadata: dict[str, Any]
    created_at: datetime

    @classmethod
    def from_orm_model(cls, chunk: KnowledgeChunkModel) -> KnowledgeChunkResponse:
        return cls(
            id=chunk.id,
            app_id=chunk.app_id,
            knowledge_base_id=chunk.knowledge_base_id,
            document_id=chunk.document_id,
            chunk_index=chunk.chunk_index,
            content=chunk.content,
            token_estimate=chunk.token_estimate,
            metadata=chunk.metadata_json or {},
            created_at=chunk.created_at,
        )


class KnowledgeReindexResponse(BaseModel):
    knowledge_base_id: str
    queued_documents: int
    document_ids: list[str]
    async_ingest: bool


class KnowledgeSearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=4000)
    top_k: int = Field(default=5, ge=1, le=50)
    filters: Optional[dict[str, Any]] = None
    fusion_mode: Literal["weighted", "rrf"] = "weighted"
    rrf_k: int = Field(default=60, ge=1, le=500)
    expand_neighbors: Optional[bool] = None
    score_threshold: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    rerank: bool = False


class KnowledgeMultiSearchRequest(BaseModel):
    kb_ids: list[str] = Field(default_factory=lambda: ["*"])
    query: str = Field(..., min_length=1, max_length=4000)
    top_k: int = Field(default=8, ge=1, le=50)
    filters: Optional[dict[str, Any]] = None
    fusion_mode: Literal["weighted", "rrf"] = "weighted"
    rrf_k: int = Field(default=60, ge=1, le=500)
    expand_neighbors: Optional[bool] = None
    score_threshold: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    synthesize_answer: bool = False
    rerank: bool = False


class KnowledgeMultiSearchResponse(BaseModel):
    results: list[dict[str, Any]]
    count: int
    answer: Optional[str] = None
    citations: list[dict[str, Any]] = Field(default_factory=list)
    synthesized: bool = False


def _effective_acl_user_id(principal: PrincipalContext) -> Optional[uuid.UUID]:
    scopes = set(principal.scopes or ())
    if "app:manage" in scopes or "agents:write" in scopes or "*" in scopes:
        return None
    return principal.user_id


@router.post("", response_model=KnowledgeBaseResponse, status_code=status.HTTP_201_CREATED)
async def create_knowledge_base(
    payload: CreateKnowledgeBaseRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:write")),
) -> KnowledgeBaseResponse:
    svc: KnowledgeService = request.app.state.knowledge_service
    kb = await svc.create_kb(
        app_id=principal.app_id,
        name=payload.name,
        description=payload.description,
        chunk_size=payload.chunk_size,
        chunk_overlap=payload.chunk_overlap,
    )
    return KnowledgeBaseResponse.from_orm_model(kb)


@router.get("", response_model=list[KnowledgeBaseResponse])
async def list_knowledge_bases(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    principal: PrincipalContext = Depends(get_current_principal),
) -> list[KnowledgeBaseResponse]:
    svc: KnowledgeService = request.app.state.knowledge_service
    rows = await svc.list_kbs(app_id=principal.app_id, limit=limit, offset=offset)
    return [KnowledgeBaseResponse.from_orm_model(r) for r in rows]


@router.post("/search", response_model=KnowledgeMultiSearchResponse)
async def search_knowledge_bases_multi(
    payload: KnowledgeMultiSearchRequest,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> KnowledgeMultiSearchResponse:
    svc: KnowledgeService = request.app.state.knowledge_service
    hits = await svc.search(
        app_id=principal.app_id,
        kb_ids=payload.kb_ids,
        query=payload.query,
        top_k=payload.top_k,
        filters=payload.filters,
        expand_neighbors=payload.expand_neighbors,
        fusion_mode=payload.fusion_mode,
        rrf_k=payload.rrf_k,
        score_threshold=payload.score_threshold,
        user_id=_effective_acl_user_id(principal),
        rerank=payload.rerank,
        raise_on_missing_kb=False,
    )
    if payload.synthesize_answer and hits:
        synth = await svc.synthesize_grounded_answer(
            app_id=principal.app_id,
            query=payload.query,
            hits=hits,
        )
        return KnowledgeMultiSearchResponse(
            results=hits,
            count=len(hits),
            answer=synth.get("answer"),
            citations=synth.get("citations", []),
            synthesized=bool(synth.get("synthesized")),
        )
    return KnowledgeMultiSearchResponse(results=hits, count=len(hits))


@router.get("/{kb_id}", response_model=KnowledgeBaseResponse)
async def get_knowledge_base(
    kb_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> KnowledgeBaseResponse:
    svc: KnowledgeService = request.app.state.knowledge_service
    kb = await svc.get_kb(app_id=principal.app_id, kb_id=kb_id)
    return KnowledgeBaseResponse.from_orm_model(kb)


@router.patch("/{kb_id}", response_model=KnowledgeBaseResponse)
async def update_knowledge_base(
    kb_id: uuid.UUID,
    payload: UpdateKnowledgeBaseRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:write")),
) -> KnowledgeBaseResponse:
    svc: KnowledgeService = request.app.state.knowledge_service
    kb = await svc.update_kb(
        app_id=principal.app_id,
        kb_id=kb_id,
        name=payload.name,
        description=payload.description,
        chunk_size=payload.chunk_size,
        chunk_overlap=payload.chunk_overlap,
        is_active=payload.is_active,
    )
    return KnowledgeBaseResponse.from_orm_model(kb)


@router.delete("/{kb_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_knowledge_base(
    kb_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:write")),
) -> None:
    svc: KnowledgeService = request.app.state.knowledge_service
    await svc.delete_kb(app_id=principal.app_id, kb_id=kb_id)


@router.post(
    "/{kb_id}/reindex",
    response_model=KnowledgeReindexResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def reindex_knowledge_base(
    kb_id: uuid.UUID,
    request: Request,
    response: Response,
    async_ingest: bool = Query(default=True),
    contextual_enrichment: Optional[bool] = Query(default=None),
    principal: PrincipalContext = Depends(require_scopes("agents:write")),
) -> KnowledgeReindexResponse:
    svc: KnowledgeService = request.app.state.knowledge_service
    res = await svc.reindex_kb(
        app_id=principal.app_id,
        kb_id=kb_id,
        async_ingest=async_ingest,
        contextual_enrichment=contextual_enrichment,
    )
    if not async_ingest:
        response.status_code = status.HTTP_200_OK
    return KnowledgeReindexResponse(**res)


@router.post(
    "/{kb_id}/documents",
    response_model=KnowledgeDocumentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def ingest_knowledge_document(
    kb_id: uuid.UUID,
    payload: IngestDocumentRequest,
    request: Request,
    response: Response,
    principal: PrincipalContext = Depends(require_scopes("agents:write")),
) -> KnowledgeDocumentResponse:
    svc: KnowledgeService = request.app.state.knowledge_service
    doc = await svc.ingest_document(
        app_id=principal.app_id,
        kb_id=kb_id,
        title=payload.title,
        content=payload.content,
        source_type=payload.source_type,
        source_file_id=payload.source_file_id,
        metadata=payload.metadata,
        async_ingest=payload.async_ingest,
        deduplicate=payload.deduplicate,
        contextual_enrichment=payload.contextual_enrichment,
        owner_user_id=principal.user_id,
        visibility=payload.visibility,
        reject_unsafe=payload.reject_unsafe,
    )
    if payload.async_ingest and doc.status == "processing":
        response.status_code = status.HTTP_202_ACCEPTED
    return KnowledgeDocumentResponse.from_orm_model(doc)


@router.patch("/{kb_id}/documents/{document_id}", response_model=KnowledgeDocumentResponse)
async def update_knowledge_document(
    kb_id: uuid.UUID,
    document_id: uuid.UUID,
    payload: UpdateDocumentRequest,
    request: Request,
    response: Response,
    principal: PrincipalContext = Depends(require_scopes("agents:write")),
) -> KnowledgeDocumentResponse:
    svc: KnowledgeService = request.app.state.knowledge_service
    doc = await svc.update_document(
        app_id=principal.app_id,
        kb_id=kb_id,
        document_id=document_id,
        title=payload.title,
        content=payload.content,
        metadata=payload.metadata,
        reindex=payload.reindex,
        async_ingest=payload.async_ingest,
        contextual_enrichment=payload.contextual_enrichment,
        visibility=payload.visibility,
    )
    if payload.async_ingest and doc.status == "processing":
        response.status_code = status.HTTP_202_ACCEPTED
    return KnowledgeDocumentResponse.from_orm_model(doc)


@router.post("/{kb_id}/documents/{document_id}/reindex", response_model=KnowledgeDocumentResponse)
async def reindex_knowledge_document(
    kb_id: uuid.UUID,
    document_id: uuid.UUID,
    request: Request,
    response: Response,
    async_ingest: bool = Query(default=False),
    contextual_enrichment: Optional[bool] = Query(default=None),
    principal: PrincipalContext = Depends(require_scopes("agents:write")),
) -> KnowledgeDocumentResponse:
    svc: KnowledgeService = request.app.state.knowledge_service
    doc = await svc.reindex_document(
        app_id=principal.app_id,
        kb_id=kb_id,
        document_id=document_id,
        async_ingest=async_ingest,
        contextual_enrichment=contextual_enrichment,
    )
    if async_ingest and doc.status == "processing":
        response.status_code = status.HTTP_202_ACCEPTED
    return KnowledgeDocumentResponse.from_orm_model(doc)


@router.get(
    "/{kb_id}/documents/{document_id}/chunks",
    response_model=list[KnowledgeChunkResponse],
)
async def list_knowledge_document_chunks(
    kb_id: uuid.UUID,
    document_id: uuid.UUID,
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    principal: PrincipalContext = Depends(get_current_principal),
) -> list[KnowledgeChunkResponse]:
    svc: KnowledgeService = request.app.state.knowledge_service
    rows = await svc.list_document_chunks(
        app_id=principal.app_id,
        kb_id=kb_id,
        document_id=document_id,
        limit=limit,
        offset=offset,
    )
    return [KnowledgeChunkResponse.from_orm_model(r) for r in rows]


@router.get("/{kb_id}/documents/{document_id}", response_model=KnowledgeDocumentResponse)
async def get_knowledge_document(
    kb_id: uuid.UUID,
    document_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> KnowledgeDocumentResponse:
    svc: KnowledgeService = request.app.state.knowledge_service
    doc = await svc.get_document(
        app_id=principal.app_id,
        kb_id=kb_id,
        document_id=document_id,
    )
    return KnowledgeDocumentResponse.from_orm_model(doc)


@router.get("/{kb_id}/documents", response_model=list[KnowledgeDocumentResponse])
async def list_knowledge_documents(
    kb_id: uuid.UUID,
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    principal: PrincipalContext = Depends(get_current_principal),
) -> list[KnowledgeDocumentResponse]:
    svc: KnowledgeService = request.app.state.knowledge_service
    rows = await svc.list_documents(
        app_id=principal.app_id, kb_id=kb_id, limit=limit, offset=offset
    )
    return [KnowledgeDocumentResponse.from_orm_model(r) for r in rows]


@router.delete("/{kb_id}/documents/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_knowledge_document(
    kb_id: uuid.UUID,
    document_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(require_scopes("agents:write")),
) -> None:
    svc: KnowledgeService = request.app.state.knowledge_service
    await svc.delete_document(
        app_id=principal.app_id, kb_id=kb_id, document_id=document_id
    )


@router.post("/{kb_id}/search")
async def search_knowledge_base(
    kb_id: uuid.UUID,
    payload: KnowledgeSearchRequest,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> list[dict[str, Any]]:
    svc: KnowledgeService = request.app.state.knowledge_service
    return await svc.search(
        app_id=principal.app_id,
        kb_ids=[kb_id],
        query=payload.query,
        top_k=payload.top_k,
        filters=payload.filters,
        fusion_mode=payload.fusion_mode,
        rrf_k=payload.rrf_k,
        expand_neighbors=payload.expand_neighbors,
        score_threshold=payload.score_threshold,
        user_id=_effective_acl_user_id(principal),
        rerank=payload.rerank,
    )
