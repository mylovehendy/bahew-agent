"""End-user self-service endpoints (`/v1/users/me`, token refresh, and personal usage)."""

from __future__ import annotations

from datetime import datetime
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Query, Request, Response, status
from pydantic import BaseModel, Field

from saas_agent.api_gateway.auth import (
    DEFAULT_USER_SCOPES,
    PrincipalContext,
    get_current_principal,
    issue_user_access_token,
    issue_ws_ticket,
    revoke_jwt_jti,
)
from saas_agent.domain.exceptions import (
    InvalidStateTransitionError,
    PermissionDeniedError,
)
from saas_agent.domain.models import AppStatus, UserModel, UserStatus
from saas_agent.domain.repositories import AppRepository, RefreshTokenRepository

router = APIRouter(prefix="/v1/users", tags=["users"])
auth_router = APIRouter(prefix="/v1/auth", tags=["runtime auth"])


class IssueTokenRequest(BaseModel):
    expires_in_minutes: Optional[int] = Field(default=None, ge=1, le=43200)


class UserTokenResponse(BaseModel):
    access_token: str
    refresh_token: Optional[str] = None
    token_type: str = "bearer"
    expires_in: int
    user_id: uuid.UUID
    app_id: uuid.UUID
    scopes: list[str]


class RuntimeRefreshRequest(BaseModel):
    refresh_token: str = Field(..., min_length=8, max_length=512)
    expires_in_minutes: Optional[int] = Field(default=None, ge=1, le=43200)


class RuntimeLogoutRequest(BaseModel):
    refresh_token: Optional[str] = Field(default=None, max_length=512)
    revoke_all: bool = False


class WsTicketResponse(BaseModel):
    ticket: str
    expires_in: int


class UpdateMyProfileRequest(BaseModel):
    display_name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    email: Optional[str] = Field(default=None, max_length=255)


class UserProfileResponse(BaseModel):
    id: uuid.UUID
    app_id: uuid.UUID
    external_sub: str
    display_name: str
    email: Optional[str] = None
    status: str
    auth_type: str
    is_app_client: bool
    delegated: bool
    scopes: list[str]
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_model(
        cls, user: UserModel, principal: PrincipalContext
    ) -> UserProfileResponse:
        return cls(
            id=user.id,
            app_id=user.app_id,
            external_sub=user.external_sub,
            display_name=user.display_name,
            email=user.email,
            status=user.status,
            auth_type=principal.auth_type,
            is_app_client=principal.is_app_client,
            delegated=principal.delegated,
            scopes=list(principal.scopes),
            created_at=user.created_at,
            updated_at=user.updated_at,
        )


class UserUsageSummaryResponse(BaseModel):
    app_id: uuid.UUID
    user_id: uuid.UUID
    total_billed_runs: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost_usd_micros: int


class UserUsageRecordItem(BaseModel):
    id: uuid.UUID
    run_id: uuid.UUID
    conversation_id: uuid.UUID
    agent_id: uuid.UUID
    model_provider: str
    model_name: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost_usd_micros: int
    created_at: datetime


@router.get("/me", response_model=UserProfileResponse)
async def get_my_profile(
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> UserProfileResponse:
    """Return the currently authenticated user's profile and effective session context."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        user = await AppRepository(db_session).get_user(
            principal.app_id, principal.user_id
        )
        return UserProfileResponse.from_model(user, principal)


@router.patch("/me", response_model=UserProfileResponse)
async def update_my_profile(
    payload: UpdateMyProfileRequest,
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> UserProfileResponse:
    """Update the authenticated user's own display_name or email (never status)."""
    db_manager = request.app.state.db_manager
    clear_email = "email" in payload.model_fields_set and payload.email is None
    async with db_manager.session(app_id=principal.app_id) as db_session:
        user = await AppRepository(db_session).update_user(
            principal.app_id,
            principal.user_id,
            display_name=payload.display_name,
            email=payload.email,
            clear_email=clear_email,
        )
        return UserProfileResponse.from_model(user, principal)


@router.post("/me/token", response_model=UserTokenResponse)
async def refresh_my_token(
    request: Request,
    payload: Optional[IssueTokenRequest] = None,
    principal: PrincipalContext = Depends(get_current_principal),
) -> UserTokenResponse:
    """Issue a fresh JWT for the authenticated active user without privilege escalation."""
    db_manager = request.app.state.db_manager
    settings = request.app.state.settings
    expires_in_minutes = payload.expires_in_minutes if payload is not None else None

    async with db_manager.session(app_id=principal.app_id) as db_session:
        user = await AppRepository(db_session).get_user(
            principal.app_id, principal.user_id
        )
        if user.status != UserStatus.ACTIVE.value:
            raise InvalidStateTransitionError(
                "Cannot issue access token for a disabled user"
            )
        # Delegated API key calls must only mint end-user scoped JWTs (never app:manage).
        token_scopes = (
            list(DEFAULT_USER_SCOPES)
            if principal.delegated or not principal.is_app_client
            else list(principal.scopes)
        )
        token, expires_in = issue_user_access_token(
            app_id=principal.app_id,
            user_id=user.id,
            scopes=token_scopes,
            settings=settings,
            expires_in_minutes=expires_in_minutes,
        )
        _, refresh_raw = await RefreshTokenRepository(db_session).issue_token(
            subject_type="runtime",
            app_id=principal.app_id,
            user_id=user.id,
            scopes=token_scopes,
            expires_days=settings.refresh_token_expire_days,
        )
        return UserTokenResponse(
            access_token=token,
            refresh_token=refresh_raw,
            expires_in=expires_in,
            user_id=user.id,
            app_id=principal.app_id,
            scopes=token_scopes,
        )


@auth_router.post("/refresh", response_model=UserTokenResponse)
async def refresh_runtime_token(
    payload: RuntimeRefreshRequest,
    request: Request,
) -> UserTokenResponse:
    """Rotate a Runtime Refresh Token and return a new Access + Refresh Token pair."""
    db_manager = request.app.state.db_manager
    settings = request.app.state.settings

    async with db_manager.session(system=True) as db_session:
        _, new_rt, new_raw = await RefreshTokenRepository(db_session).rotate_token(
            raw_token=payload.refresh_token,
            expected_subject_type="runtime",
            expires_days=settings.refresh_token_expire_days,
        )
        assert new_rt.app_id is not None and new_rt.user_id is not None
        app_repo = AppRepository(db_session)
        app = await app_repo.get_app(new_rt.app_id)
        request.state.cors_app_id = app.id
        if app.status != AppStatus.ACTIVE.value:
            raise PermissionDeniedError(f"App is {app.status}")
        user = await app_repo.get_user(new_rt.app_id, new_rt.user_id)
        if user.status != UserStatus.ACTIVE.value:
            raise PermissionDeniedError(f"User is {user.status}")

        token_scopes = list(new_rt.scopes or DEFAULT_USER_SCOPES)
        token, expires_in = issue_user_access_token(
            app_id=app.id,
            user_id=user.id,
            scopes=token_scopes,
            settings=settings,
            expires_in_minutes=payload.expires_in_minutes,
        )
        return UserTokenResponse(
            access_token=token,
            refresh_token=new_raw,
            expires_in=expires_in,
            user_id=user.id,
            app_id=app.id,
            scopes=token_scopes,
        )


@auth_router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout_runtime_user(
    request: Request,
    payload: Optional[RuntimeLogoutRequest] = None,
    principal: PrincipalContext = Depends(get_current_principal),
) -> Response:
    """Revoke the current Runtime JWT (`jti`) and optional/all Runtime Refresh Tokens."""
    redis_manager = getattr(request.app.state, "redis_manager", None)
    await revoke_jwt_jti(
        redis_manager,
        jti=principal.jti,
        exp=principal.exp,
    )
    if payload is not None:
        db_manager = request.app.state.db_manager
        async with db_manager.session(system=True) as db_session:
            rt_repo = RefreshTokenRepository(db_session)
            if payload.revoke_all:
                await rt_repo.revoke_all_for_runtime_user(
                    principal.app_id, principal.user_id
                )
            elif payload.refresh_token:
                await rt_repo.revoke_token(
                    payload.refresh_token,
                    expected_subject_type="runtime",
                )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@auth_router.post("/ws-ticket", response_model=WsTicketResponse)
async def create_ws_ticket(
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> WsTicketResponse:
    """Issue a short-lived, single-use WebSocket ticket so JWTs stay out of query strings."""
    settings = request.app.state.settings
    redis_manager = getattr(request.app.state, "redis_manager", None)
    ticket, expires_in = await issue_ws_ticket(
        redis_manager,
        principal=principal,
        ttl_seconds=settings.ws_ticket_ttl_seconds,
    )
    return WsTicketResponse(ticket=ticket, expires_in=expires_in)


@router.get("/me/usage", response_model=UserUsageSummaryResponse)
async def get_my_usage_summary(
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> UserUsageSummaryResponse:
    """Return aggregated token and cost usage scoped strictly to the authenticated user."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        summary = await AppRepository(db_session).get_user_usage_summary(
            principal.app_id, principal.user_id
        )
        return UserUsageSummaryResponse(
            app_id=principal.app_id,
            user_id=principal.user_id,
            **summary,
        )


@router.get("/me/usage/records", response_model=list[UserUsageRecordItem])
async def list_my_usage_records(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    principal: PrincipalContext = Depends(get_current_principal),
) -> list[UserUsageRecordItem]:
    """Return recent token usage records scoped strictly to the authenticated user."""
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        records = await AppRepository(db_session).list_user_usage_records(
            principal.app_id, principal.user_id, limit=limit
        )
        return [
            UserUsageRecordItem(
                id=r.id,
                run_id=r.run_id,
                conversation_id=r.conversation_id,
                agent_id=r.agent_id,
                model_provider=r.model_provider,
                model_name=r.model_name,
                prompt_tokens=r.prompt_tokens,
                completion_tokens=r.completion_tokens,
                total_tokens=r.total_tokens,
                cost_usd_micros=r.cost_usd_micros,
                created_at=r.created_at,
            )
            for r in records
        ]
