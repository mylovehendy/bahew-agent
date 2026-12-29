"""App Webhook Subscription, Secret Rotation, Test Ping & Delivery Logs REST API."""

from __future__ import annotations

from datetime import datetime
import secrets
from typing import Any, Optional
import uuid

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import desc, select

from saas_agent.agent_runtime.mcp_skills import async_validate_remote_url
from saas_agent.api_gateway.auth import PrincipalContext, require_app_client
from saas_agent.domain.crypto import CredentialVault
from saas_agent.domain.exceptions import ResourceNotFoundError
from saas_agent.domain.models import (
    WebhookDeliveryModel,
    WebhookEndpointModel,
    utcnow,
)
from saas_agent.domain.repositories import AuditLogRepository
from saas_agent.event_engine.webhooks import WebhookDispatcher

router = APIRouter(prefix="/v1/webhooks", tags=["webhooks"])


class CreateWebhookRequest(BaseModel):
    url: str = Field(..., min_length=8, max_length=1024)
    description: Optional[str] = None
    secret: Optional[str] = Field(default=None, min_length=16, max_length=256)
    events: list[str] = Field(
        default_factory=lambda: [
            "run.completed",
            "run.failed",
            "run.paused",
            "run.cancelled",
        ]
    )


class UpdateWebhookRequest(BaseModel):
    url: Optional[str] = Field(default=None, min_length=8, max_length=1024)
    description: Optional[str] = None
    events: Optional[list[str]] = None
    is_active: Optional[bool] = None


class WebhookResponse(BaseModel):
    id: uuid.UUID
    app_id: uuid.UUID
    url: str
    description: Optional[str]
    events: list[str]
    is_active: bool
    signing_secret: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_orm_model(
        cls,
        ep: WebhookEndpointModel,
        *,
        signing_secret: Optional[str] = None,
    ) -> WebhookResponse:
        return cls(
            id=ep.id,
            app_id=ep.app_id,
            url=ep.url,
            description=ep.description,
            events=list(ep.events or []),
            is_active=ep.is_active,
            signing_secret=signing_secret,
            created_at=ep.created_at,
            updated_at=ep.updated_at,
        )


class WebhookDeliveryResponse(BaseModel):
    id: uuid.UUID
    webhook_id: uuid.UUID
    event_type: str
    payload: dict[str, Any]
    status: str
    attempt_count: int
    max_attempts: int
    last_status_code: Optional[int]
    last_error: Optional[str]
    delivered_at: Optional[datetime]
    created_at: datetime

    @classmethod
    def from_orm_model(cls, d: WebhookDeliveryModel) -> WebhookDeliveryResponse:
        return cls(
            id=d.id,
            webhook_id=d.webhook_id,
            event_type=d.event_type,
            payload=dict(d.payload or {}),
            status=d.status,
            attempt_count=d.attempt_count,
            max_attempts=d.max_attempts,
            last_status_code=d.last_status_code,
            last_error=d.last_error,
            delivered_at=d.delivered_at,
            created_at=d.created_at,
        )


@router.post("", response_model=WebhookResponse, status_code=status.HTTP_201_CREATED)
async def create_webhook(
    payload: CreateWebhookRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> WebhookResponse:
    settings = request.app.state.settings
    await async_validate_remote_url(
        payload.url,
        allow_private=settings.allow_private_webhook_urls,
    )
    vault: CredentialVault = request.app.state.credential_vault
    raw_secret = payload.secret or f"whsec_{secrets.token_urlsafe(32)}"
    encrypted = vault.encrypt_secret(raw_secret)

    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        ep = WebhookEndpointModel(
            app_id=principal.app_id,
            url=payload.url.strip(),
            description=payload.description,
            encrypted_secret=encrypted,
            events=list(payload.events or []),
            is_active=True,
        )
        db_session.add(ep)
        await db_session.flush()
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="webhook.create",
            resource_type="webhook",
            resource_id=str(ep.id),
            details={"url": ep.url, "events": ep.events},
            ip_address=request.client.host if request.client else None,
        )
        return WebhookResponse.from_orm_model(ep, signing_secret=raw_secret)


@router.get("", response_model=list[WebhookResponse])
async def list_webhooks(
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> list[WebhookResponse]:
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        rows = (
            await db_session.scalars(
                select(WebhookEndpointModel)
                .where(WebhookEndpointModel.app_id == principal.app_id)
                .order_by(desc(WebhookEndpointModel.created_at))
            )
        ).all()
        return [WebhookResponse.from_orm_model(r) for r in rows]


@router.get("/{webhook_id}", response_model=WebhookResponse)
async def get_webhook(
    webhook_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> WebhookResponse:
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        ep = await db_session.scalar(
            select(WebhookEndpointModel).where(
                WebhookEndpointModel.id == webhook_id,
                WebhookEndpointModel.app_id == principal.app_id,
            )
        )
        if ep is None:
            raise ResourceNotFoundError("Webhook", str(webhook_id))
        return WebhookResponse.from_orm_model(ep)


@router.patch("/{webhook_id}", response_model=WebhookResponse)
async def update_webhook(
    webhook_id: uuid.UUID,
    payload: UpdateWebhookRequest,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> WebhookResponse:
    settings = request.app.state.settings
    if payload.url is not None:
        await async_validate_remote_url(
            payload.url,
            allow_private=settings.allow_private_webhook_urls,
        )
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        ep = await db_session.scalar(
            select(WebhookEndpointModel).where(
                WebhookEndpointModel.id == webhook_id,
                WebhookEndpointModel.app_id == principal.app_id,
            )
        )
        if ep is None:
            raise ResourceNotFoundError("Webhook", str(webhook_id))
        if payload.url is not None:
            ep.url = payload.url.strip()
        if payload.description is not None:
            ep.description = payload.description
        if payload.events is not None:
            ep.events = list(payload.events)
        if payload.is_active is not None:
            ep.is_active = payload.is_active
        ep.updated_at = utcnow()
        await db_session.flush()
        return WebhookResponse.from_orm_model(ep)


@router.delete("/{webhook_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_webhook(
    webhook_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> None:
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        ep = await db_session.scalar(
            select(WebhookEndpointModel).where(
                WebhookEndpointModel.id == webhook_id,
                WebhookEndpointModel.app_id == principal.app_id,
            )
        )
        if ep is None:
            raise ResourceNotFoundError("Webhook", str(webhook_id))
        await db_session.delete(ep)
        await AuditLogRepository(db_session).record_event(
            app_id=principal.app_id,
            actor_user_id=principal.user_id,
            action="webhook.delete",
            resource_type="webhook",
            resource_id=str(webhook_id),
            ip_address=request.client.host if request.client else None,
        )


@router.get("/{webhook_id}/deliveries", response_model=list[WebhookDeliveryResponse])
async def list_webhook_deliveries(
    webhook_id: uuid.UUID,
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    principal: PrincipalContext = Depends(require_app_client),
) -> list[WebhookDeliveryResponse]:
    db_manager = request.app.state.db_manager
    async with db_manager.session(app_id=principal.app_id) as db_session:
        ep = await db_session.scalar(
            select(WebhookEndpointModel.id).where(
                WebhookEndpointModel.id == webhook_id,
                WebhookEndpointModel.app_id == principal.app_id,
            )
        )
        if ep is None:
            raise ResourceNotFoundError("Webhook", str(webhook_id))
        rows = (
            await db_session.scalars(
                select(WebhookDeliveryModel)
                .where(
                    WebhookDeliveryModel.app_id == principal.app_id,
                    WebhookDeliveryModel.webhook_id == webhook_id,
                )
                .order_by(desc(WebhookDeliveryModel.created_at))
                .limit(limit)
                .offset(offset)
            )
        ).all()
        return [WebhookDeliveryResponse.from_orm_model(r) for r in rows]


@router.post("/{webhook_id}/test", response_model=WebhookDeliveryResponse)
async def test_webhook_delivery(
    webhook_id: uuid.UUID,
    request: Request,
    principal: PrincipalContext = Depends(require_app_client),
) -> WebhookDeliveryResponse:
    dispatcher: WebhookDispatcher = request.app.state.webhook_dispatcher
    delivery = await dispatcher.send_test_ping(
        app_id=principal.app_id,
        webhook_id=webhook_id,
    )
    return WebhookDeliveryResponse.from_orm_model(delivery)
