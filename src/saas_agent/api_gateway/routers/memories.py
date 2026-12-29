"""User & App Long-Term Memory Management REST API backed by PostgresMemoryService."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional
import uuid

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel, Field

from saas_agent.api_gateway.auth import PrincipalContext, get_current_principal
from saas_agent.domain.exceptions import DomainError
from saas_agent.domain.models import MemoryRecordModel
from saas_agent.memory_engine.dream_review import UserProfileData, render_user_profile
from saas_agent.memory_engine.postgres_memory_service import PostgresMemoryService

router = APIRouter(prefix="/v1/memories", tags=["long-term memory engine"])


def _require_pg_memory_service(request: Request) -> PostgresMemoryService:
    svc = getattr(request.app.state, "memory_service", None)
    if not isinstance(svc, PostgresMemoryService):
        raise DomainError(
            "Memory CRUD/search REST endpoints require SAAS_AGENT_MEMORY_BACKEND='postgres'"
        )
    return svc


class UpsertMemoryRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=10000)
    category: str = Field(default="general", max_length=64)
    importance: float = Field(default=1.0, ge=0.0, le=10.0)
    agent_id: Optional[uuid.UUID] = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class UpdateMemoryRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=10000)
    category: Optional[str] = None
    importance: Optional[float] = Field(default=None, ge=0.0, le=10.0)
    metadata: Optional[dict[str, Any]] = None


class SearchMemoryRequest(BaseModel):
    query: str = Field(..., min_length=1)
    top_k: int = Field(default=5, ge=1, le=50)
    category: Optional[str] = Field(default=None, max_length=64)
    agent_id: Optional[uuid.UUID] = None


class MergeMemoriesRequest(BaseModel):
    memory_ids: list[uuid.UUID] = Field(..., min_length=2, max_length=50)
    merged_content: Optional[str] = Field(default=None, min_length=1, max_length=20000)
    category: Optional[str] = Field(default=None, max_length=64)
    importance: Optional[float] = Field(default=None, ge=0.0, le=10.0)


class UpsertUserMemoryProfileRequest(BaseModel):
    summary: str = Field(default="", max_length=4000)
    role: str = Field(default="", max_length=500)
    working_style: str = Field(default="", max_length=2000)
    interests: list[str] = Field(default_factory=list, max_length=100)
    durable_facts: list[str] = Field(default_factory=list, max_length=200)


class UserMemoryProfileResponse(BaseModel):
    exists: bool
    profile: Optional[UserProfileData] = None
    rendered_markdown: Optional[str] = None


class RunDreamReviewRequest(BaseModel):
    lookback_hours: int = Field(default=24, ge=1, le=720)
    memory_limit: int = Field(default=100, ge=1, le=200)
    consolidate: bool = True


class DreamReviewResponse(BaseModel):
    status: str
    reason: Optional[str] = None
    app_id: str
    user_id: str
    profile_updated: bool = False
    merged: int = 0
    deleted: int = 0
    reviewed_count: int = 0


class MemoryItemResponse(BaseModel):
    id: uuid.UUID
    app_id: uuid.UUID
    user_id: uuid.UUID
    agent_id: Optional[uuid.UUID]
    content: str
    content_hash: str
    category: str
    importance: float
    metadata: dict[str, Any]
    deduplicated: bool = False
    score: Optional[float] = None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_orm_model(
        cls,
        m: MemoryRecordModel,
        *,
        deduplicated: bool = False,
        score: Optional[float] = None,
    ) -> MemoryItemResponse:
        return cls(
            id=m.id,
            app_id=m.app_id,
            user_id=m.user_id,
            agent_id=m.agent_id,
            content=m.content,
            content_hash=m.content_hash,
            category=m.category,
            importance=m.importance,
            metadata=m.metadata_json or {},
            deduplicated=deduplicated,
            score=score,
            created_at=m.created_at,
            updated_at=m.updated_at,
        )


@router.post("", response_model=MemoryItemResponse, status_code=status.HTTP_201_CREATED)
async def create_or_dedup_memory(
    payload: UpsertMemoryRequest,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> MemoryItemResponse:
    mem_service = _require_pg_memory_service(request)
    record, created_new = await mem_service.upsert_user_memory(
        app_id=principal.app_id,
        user_id=principal.user_id,
        content=payload.content,
        category=payload.category,
        importance=payload.importance,
        agent_id=payload.agent_id,
        metadata_json=payload.metadata,
        strict_agent_check=True,
    )
    return MemoryItemResponse.from_orm_model(
        record, deduplicated=not created_new
    )


@router.get("", response_model=list[MemoryItemResponse])
async def list_memories(
    request: Request,
    category: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    principal: PrincipalContext = Depends(get_current_principal),
) -> list[MemoryItemResponse]:
    mem_service = _require_pg_memory_service(request)
    records = await mem_service.list_user_memories(
        app_id=principal.app_id,
        user_id=principal.user_id,
        category=category,
        limit=limit,
    )
    return [MemoryItemResponse.from_orm_model(r) for r in records]


@router.post("/search", response_model=list[MemoryItemResponse])
async def search_memories(
    payload: SearchMemoryRequest,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> list[MemoryItemResponse]:
    mem_service = _require_pg_memory_service(request)
    results = await mem_service.search_user_memories(
        app_id=principal.app_id,
        user_id=principal.user_id,
        query=payload.query,
        top_k=payload.top_k,
        category=payload.category,
        agent_id=payload.agent_id,
    )
    return [
        MemoryItemResponse.from_orm_model(record, score=score)
        for record, score in results
    ]


@router.post("/merge", response_model=MemoryItemResponse)
async def merge_memories(
    payload: MergeMemoriesRequest,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> MemoryItemResponse:
    """Merge multiple memories into a single consolidated memory record."""
    mem_service = _require_pg_memory_service(request)
    record = await mem_service.merge_user_memories(
        app_id=principal.app_id,
        user_id=principal.user_id,
        memory_ids=payload.memory_ids,
        merged_content=payload.merged_content,
        category=payload.category,
        importance=payload.importance,
    )
    return MemoryItemResponse.from_orm_model(record)


@router.get("/profile", response_model=UserMemoryProfileResponse)
async def get_user_memory_profile(
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> UserMemoryProfileResponse:
    """Return the structured cross-session `UserProfileData` for the authenticated user."""
    mem_service = _require_pg_memory_service(request)
    profile = await mem_service.get_user_profile(
        app_id=principal.app_id,
        user_id=principal.user_id,
    )
    if profile is None:
        return UserMemoryProfileResponse(exists=False, profile=None, rendered_markdown=None)
    return UserMemoryProfileResponse(
        exists=True,
        profile=profile,
        rendered_markdown=render_user_profile(profile),
    )


@router.put("/profile", response_model=UserMemoryProfileResponse)
async def upsert_user_memory_profile(
    payload: UpsertUserMemoryProfileRequest,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> UserMemoryProfileResponse:
    """Safety-scan and upsert the authenticated user's structured cross-session profile."""
    mem_service = _require_pg_memory_service(request)
    profile = UserProfileData(
        summary=payload.summary,
        role=payload.role,
        working_style=payload.working_style,
        interests=payload.interests,
        durable_facts=payload.durable_facts,
    )
    await mem_service.upsert_user_profile(
        app_id=principal.app_id,
        user_id=principal.user_id,
        profile=profile,
    )
    return UserMemoryProfileResponse(
        exists=True,
        profile=profile,
        rendered_markdown=render_user_profile(profile),
    )


@router.post("/dream-review", response_model=DreamReviewResponse)
async def trigger_user_dream_review(
    request: Request,
    payload: Optional[RunDreamReviewRequest] = None,
    principal: PrincipalContext = Depends(get_current_principal),
) -> DreamReviewResponse:
    """Consolidate scattered memories and refresh `UserProfileData` for the authenticated user."""
    mem_service = _require_pg_memory_service(request)
    req = payload or RunDreamReviewRequest()
    result = await mem_service.run_dream_review_for_user(
        app_id=principal.app_id,
        user_id=principal.user_id,
        lookback_hours=req.lookback_hours,
        memory_limit=req.memory_limit,
        consolidate=req.consolidate,
    )
    return DreamReviewResponse(
        status=str(result.get("status") or "completed"),
        reason=result.get("reason"),
        app_id=str(result.get("app_id") or principal.app_id),
        user_id=str(result.get("user_id") or principal.user_id),
        profile_updated=bool(result.get("profile_updated", False)),
        merged=int(result.get("merged", 0)),
        deleted=int(result.get("deleted", 0)),
        reviewed_count=int(result.get("reviewed_count", 0)),
    )


@router.put("/{memory_id}", response_model=MemoryItemResponse)
async def update_memory(
    memory_id: uuid.UUID,
    payload: UpdateMemoryRequest,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> MemoryItemResponse:
    mem_service = _require_pg_memory_service(request)
    record = await mem_service.update_user_memory(
        app_id=principal.app_id,
        user_id=principal.user_id,
        memory_id=memory_id,
        content=payload.content,
        category=payload.category,
        importance=payload.importance,
        metadata_json=payload.metadata,
    )
    return MemoryItemResponse.from_orm_model(record)


@router.delete("/{memory_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_memory(
    memory_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> None:
    mem_service = _require_pg_memory_service(request)
    await mem_service.delete_user_memory(
        app_id=principal.app_id,
        user_id=principal.user_id,
        memory_id=memory_id,
    )
