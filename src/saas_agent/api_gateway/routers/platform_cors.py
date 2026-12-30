"""Superadmin management API for global `SAAS_AGENT_CORS_ALLOW_ORIGINS` overrides."""

from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from saas_agent.api_gateway.auth import (
    PlatformPrincipalContext,
    authorize_platform_superadmin,
)
from saas_agent.api_gateway.cors import DynamicCorsManager

router = APIRouter(prefix="/v1/platform/admin/cors", tags=["platform cors"])


class PlatformCorsSettingsResponse(BaseModel):
    origins: list[str] = Field(default_factory=list)
    allow_localhost: bool = False
    source: Literal["database", "env"]
    env_origins: list[str] = Field(default_factory=list)
    allow_credentials: bool = True
    allowed_headers: list[str] = Field(default_factory=list)
    exposed_headers: list[str] = Field(default_factory=list)
    updated_at: Optional[str] = None


class UpdatePlatformCorsRequest(BaseModel):
    origins: list[str] = Field(default_factory=list)
    allow_localhost: bool = False


def _get_cors_manager(request: Request) -> DynamicCorsManager:
    return request.app.state.cors_manager


@router.get("", response_model=PlatformCorsSettingsResponse)
async def get_platform_cors_settings(
    request: Request,
    _platform_ctx: Optional[PlatformPrincipalContext] = Depends(
        authorize_platform_superadmin
    ),
) -> PlatformCorsSettingsResponse:
    """Return effective global CORS allowlist and its provenance (DB override vs `.env`)."""
    cors_manager = _get_cors_manager(request)
    await cors_manager.reload_from_db()
    return PlatformCorsSettingsResponse(**cors_manager.get_global_settings_snapshot())


@router.put("", response_model=PlatformCorsSettingsResponse)
async def update_platform_cors_settings(
    payload: UpdatePlatformCorsRequest,
    request: Request,
    platform_ctx: Optional[PlatformPrincipalContext] = Depends(
        authorize_platform_superadmin
    ),
) -> PlatformCorsSettingsResponse:
    """Persist global CORS allowlist override in PostgreSQL and reload all replicas."""
    cors_manager = _get_cors_manager(request)
    snapshot = await cors_manager.update_global_settings(
        origins=payload.origins,
        allow_localhost=payload.allow_localhost,
        actor_user_id=platform_ctx.platform_user_id if platform_ctx is not None else None,
    )
    return PlatformCorsSettingsResponse(**snapshot)


@router.delete("", response_model=PlatformCorsSettingsResponse)
async def reset_platform_cors_settings(
    request: Request,
    _platform_ctx: Optional[PlatformPrincipalContext] = Depends(
        authorize_platform_superadmin
    ),
) -> PlatformCorsSettingsResponse:
    """Clear DB global CORS override and revert to `.env` `SAAS_AGENT_CORS_ALLOW_ORIGINS`."""
    cors_manager = _get_cors_manager(request)
    snapshot = await cors_manager.reset_global_settings()
    return PlatformCorsSettingsResponse(**snapshot)
