"""App Webhook Dispatcher with HMAC-SHA256 Signing, SSRF Validation, and Retries."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import timedelta
import hashlib
import hmac
import json
import logging
import time
from typing import Any, Optional
import uuid

import httpx
from sqlalchemy import select

from saas_agent.agent_runtime.mcp_skills import async_validate_remote_url
from saas_agent.config import Settings, get_settings
from saas_agent.domain.crypto import CredentialVault
from saas_agent.domain.exceptions import ResourceNotFoundError
from saas_agent.domain.models import WebhookDeliveryModel, WebhookEndpointModel, utcnow
from saas_agent.infra.database import DatabaseManager

logger = logging.getLogger(__name__)


def sign_webhook_payload(*, secret: str, timestamp: int, body_bytes: bytes) -> str:
    """Compute HMAC-SHA256 signature header value `t=<ts>,v1=<hex>`."""
    signed_content = f"{timestamp}.".encode("utf-8") + body_bytes
    mac = hmac.new(secret.encode("utf-8"), signed_content, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={mac}"


class WebhookDispatcher:
    """Dispatches signed asynchronous HTTP webhook deliveries with retry and audit records."""

    def __init__(
        self,
        db_manager: DatabaseManager,
        credential_vault: CredentialVault,
        settings: Optional[Settings] = None,
        *,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        retry_delays: tuple[float, ...] = (0.2, 0.8),
        shutdown_drain_timeout_seconds: float = 10.0,
    ) -> None:
        self._db = db_manager
        self._vault = credential_vault
        self._settings = settings or get_settings()
        self._transport = transport
        self._retry_delays = retry_delays
        self._shutdown_drain_timeout = max(0.0, float(shutdown_drain_timeout_seconds))
        self._tasks: set[asyncio.Task[None]] = set()
        self._in_flight_ids: set[uuid.UUID] = set()
        self._draining = False

    def set_transport(self, transport: Optional[httpx.AsyncBaseTransport]) -> None:
        """Allow swapping HTTP transport in automated tests."""
        self._transport = transport

    async def shutdown(self, drain_timeout_seconds: Optional[float] = None) -> None:
        """Drain in-flight webhook deliveries gracefully before cancelling remaining tasks."""
        self._draining = True
        pending_tasks = [t for t in self._tasks if not t.done()]
        if pending_tasks:
            timeout = (
                self._shutdown_drain_timeout
                if drain_timeout_seconds is None
                else max(0.0, float(drain_timeout_seconds))
            )
            if timeout > 0:
                _done, still_pending = await asyncio.wait(pending_tasks, timeout=timeout)
            else:
                still_pending = set(pending_tasks)
            for task in still_pending:
                task.cancel()
            if still_pending:
                await asyncio.gather(*still_pending, return_exceptions=True)
        self._tasks.clear()
        self._in_flight_ids.clear()

    async def emit_event(
        self,
        *,
        app_id: uuid.UUID,
        event_type: str,
        payload: dict[str, Any],
    ) -> list[uuid.UUID]:
        """Enqueue persisted delivery records for matching active webhooks and schedule dispatch."""
        delivery_ids: list[uuid.UUID] = []
        async with self._db.session(app_id=app_id) as db_session:
            endpoints = (
                await db_session.scalars(
                    select(WebhookEndpointModel).where(
                        WebhookEndpointModel.app_id == app_id,
                        WebhookEndpointModel.is_active.is_(True),
                    )
                )
            ).all()
            for ep in endpoints:
                subscribed = list(ep.events or [])
                if subscribed and "*" not in subscribed and event_type not in subscribed:
                    continue
                delivery = WebhookDeliveryModel(
                    app_id=app_id,
                    webhook_id=ep.id,
                    event_type=event_type,
                    payload=payload,
                    status="pending",
                    attempt_count=0,
                    max_attempts=len(self._retry_delays) + 1,
                )
                db_session.add(delivery)
                await db_session.flush()
                delivery_ids.append(delivery.id)

        for did in delivery_ids:
            self._schedule_delivery(app_id=app_id, delivery_id=did)
        return delivery_ids

    def _schedule_delivery(self, *, app_id: uuid.UUID, delivery_id: uuid.UUID) -> None:
        self._in_flight_ids.add(delivery_id)
        task = asyncio.create_task(self._deliver_with_retries(app_id=app_id, delivery_id=delivery_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def recover_pending_deliveries(
        self,
        *,
        limit: int = 100,
        stale_grace_seconds: float = 15.0,
    ) -> list[uuid.UUID]:
        """Re-schedule `pending` webhook deliveries left behind by crashes or restarts."""
        if self._draining:
            return []
        now = utcnow()
        stale_cutoff = now - timedelta(seconds=max(0.0, float(stale_grace_seconds)))
        claim_until = now + timedelta(seconds=60)
        to_dispatch: list[tuple[uuid.UUID, uuid.UUID]] = []

        from sqlalchemy import and_, or_

        async with self._db.session(system=True) as db_session:
            stmt = (
                select(WebhookDeliveryModel)
                .where(
                    WebhookDeliveryModel.status == "pending",
                    WebhookDeliveryModel.attempt_count < WebhookDeliveryModel.max_attempts,
                    or_(
                        and_(
                            WebhookDeliveryModel.next_retry_at.is_not(None),
                            WebhookDeliveryModel.next_retry_at <= now,
                        ),
                        and_(
                            WebhookDeliveryModel.next_retry_at.is_(None),
                            WebhookDeliveryModel.created_at <= stale_cutoff,
                        ),
                    ),
                )
                .order_by(WebhookDeliveryModel.created_at.asc())
                .with_for_update(skip_locked=True)
                .limit(limit)
            )
            rows = (await db_session.scalars(stmt)).all()
            for row in rows:
                if row.id in self._in_flight_ids:
                    continue
                row.next_retry_at = claim_until
                to_dispatch.append((row.app_id, row.id))
            if to_dispatch:
                await db_session.flush()

        for app_id, did in to_dispatch:
            self._schedule_delivery(app_id=app_id, delivery_id=did)
        return [did for _aid, did in to_dispatch]

    async def send_test_ping(
        self,
        *,
        app_id: uuid.UUID,
        webhook_id: uuid.UUID,
    ) -> WebhookDeliveryModel:
        """Synchronously send a signed `webhook.test` delivery once and return the record."""
        async with self._db.session(app_id=app_id) as db_session:
            ep = await db_session.scalar(
                select(WebhookEndpointModel).where(
                    WebhookEndpointModel.id == webhook_id,
                    WebhookEndpointModel.app_id == app_id,
                )
            )
            if ep is None:
                raise ResourceNotFoundError("Webhook", str(webhook_id))
            delivery = WebhookDeliveryModel(
                app_id=app_id,
                webhook_id=ep.id,
                event_type="webhook.test",
                payload={"event": "webhook.test", "webhook_id": str(ep.id)},
                status="pending",
                attempt_count=0,
                max_attempts=1,
            )
            db_session.add(delivery)
            await db_session.flush()
            delivery_id = delivery.id

        await self._attempt_once(app_id=app_id, delivery_id=delivery_id)
        async with self._db.session(app_id=app_id) as db_session:
            updated = await db_session.scalar(
                select(WebhookDeliveryModel).where(
                    WebhookDeliveryModel.id == delivery_id,
                    WebhookDeliveryModel.app_id == app_id,
                )
            )
            if updated is None:
                raise ResourceNotFoundError("WebhookDelivery", str(delivery_id))
            return updated

    async def _deliver_with_retries(
        self,
        *,
        app_id: uuid.UUID,
        delivery_id: uuid.UUID,
    ) -> None:
        self._in_flight_ids.add(delivery_id)
        try:
            async with self._db.session(app_id=app_id) as db_session:
                row = await db_session.scalar(
                    select(WebhookDeliveryModel).where(
                        WebhookDeliveryModel.id == delivery_id,
                        WebhookDeliveryModel.app_id == app_id,
                    )
                )
                if row is None or row.status != "pending":
                    return
                attempts_done = int(row.attempt_count)
                max_attempts = int(row.max_attempts)

            remaining = max(0, max_attempts - attempts_done)
            for idx in range(remaining):
                attempt_num = attempts_done + idx + 1
                is_last = attempt_num >= max_attempts
                delay: Optional[float] = None
                if not is_last and self._retry_delays:
                    delay_idx = min(attempt_num - 1, len(self._retry_delays) - 1)
                    delay = float(self._retry_delays[delay_idx])
                succeeded = await self._attempt_once(
                    app_id=app_id,
                    delivery_id=delivery_id,
                    next_retry_delay=delay,
                )
                if succeeded:
                    return
                if not is_last and delay is not None and delay > 0:
                    await asyncio.sleep(delay)
        finally:
            self._in_flight_ids.discard(delivery_id)

    async def _attempt_once(
        self,
        *,
        app_id: uuid.UUID,
        delivery_id: uuid.UUID,
        next_retry_delay: Optional[float] = None,
    ) -> bool:
        async with self._db.session(app_id=app_id) as db_session:
            delivery = await db_session.scalar(
                select(WebhookDeliveryModel).where(
                    WebhookDeliveryModel.id == delivery_id,
                    WebhookDeliveryModel.app_id == app_id,
                )
            )
            if delivery is None:
                return True
            ep = await db_session.scalar(
                select(WebhookEndpointModel).where(
                    WebhookEndpointModel.id == delivery.webhook_id,
                    WebhookEndpointModel.app_id == app_id,
                )
            )
            if ep is None:
                delivery.status = "failed"
                delivery.last_error = "Webhook endpoint deleted"
                await db_session.flush()
                return True
            target_url = ep.url
            secret = self._vault.decrypt_secret(ep.encrypted_secret)
            event_type = delivery.event_type
            body_obj = {
                "id": str(delivery.id),
                "event": event_type,
                "created_at": delivery.created_at.isoformat(),
                "data": delivery.payload,
            }

        status_code: Optional[int] = None
        err_msg: Optional[str] = None
        ok = False
        try:
            await async_validate_remote_url(
                target_url,
                allow_private=self._settings.allow_private_webhook_urls,
            )
            body_bytes = json.dumps(body_obj, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            )
            ts = int(time.time())
            sig = sign_webhook_payload(secret=secret, timestamp=ts, body_bytes=body_bytes)
            headers = {
                "Content-Type": "application/json",
                "X-SaasAgent-Event": event_type,
                "X-SaasAgent-Delivery": str(delivery_id),
                "X-SaasAgent-Timestamp": str(ts),
                "X-SaasAgent-Signature": sig,
            }
            client_kwargs: dict[str, Any] = {"timeout": 10.0}
            if self._transport is not None:
                client_kwargs["transport"] = self._transport
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.post(target_url, content=body_bytes, headers=headers)
                status_code = resp.status_code
                if 200 <= resp.status_code < 300:
                    ok = True
                else:
                    err_msg = f"HTTP {resp.status_code}: {resp.text[:300]}"
        except Exception as exc:
            err_msg = str(exc)[:500]

        async with self._db.session(app_id=app_id) as db_session:
            delivery = await db_session.scalar(
                select(WebhookDeliveryModel).where(
                    WebhookDeliveryModel.id == delivery_id,
                    WebhookDeliveryModel.app_id == app_id,
                )
            )
            if delivery is None:
                return ok
            delivery.attempt_count += 1
            delivery.last_status_code = status_code
            delivery.last_error = err_msg
            if ok:
                delivery.status = "delivered"
                delivery.delivered_at = utcnow()
                delivery.next_retry_at = None
            elif delivery.attempt_count >= delivery.max_attempts:
                delivery.status = "failed"
                delivery.next_retry_at = None
            else:
                delivery.status = "pending"
                delivery.next_retry_at = (
                    utcnow() + timedelta(seconds=next_retry_delay)
                    if next_retry_delay is not None
                    else None
                )
            await db_session.flush()

        return ok
