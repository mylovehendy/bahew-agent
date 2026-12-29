"""Transactional email sender for platform email verification and password reset."""

from __future__ import annotations

import asyncio
from email.message import EmailMessage
import logging
import smtplib
from typing import Protocol

import httpx

from saas_agent.agent_runtime.mcp_skills import validate_remote_url
from saas_agent.config import Settings, get_settings
from saas_agent.domain.exceptions import DomainError

logger = logging.getLogger(__name__)


class EmailSender(Protocol):
    """Protocol for dispatching platform verification and password-reset emails."""

    async def send_verification_email(
        self, *, to_email: str, display_name: str, token: str, expires_minutes: int
    ) -> None: ...

    async def send_password_reset_email(
        self, *, to_email: str, display_name: str, token: str, expires_minutes: int
    ) -> None: ...


class NoopEmailSender:
    """Development no-op sender that logs metadata without exposing secrets."""

    async def send_verification_email(
        self, *, to_email: str, display_name: str, token: str, expires_minutes: int
    ) -> None:
        del display_name, token
        logger.info("Email backend=noop: skipped verification email to %s (ttl=%sm)", to_email, expires_minutes)

    async def send_password_reset_email(
        self, *, to_email: str, display_name: str, token: str, expires_minutes: int
    ) -> None:
        del display_name, token
        logger.info("Email backend=noop: skipped password reset email to %s (ttl=%sm)", to_email, expires_minutes)


class SmtpEmailSender:
    """SMTP email sender executing blocking socket I/O in a worker thread."""

    def __init__(self, settings: Settings) -> None:
        if not settings.smtp_host or not settings.smtp_host.strip():
            raise DomainError("email_backend='smtp' requires SAAS_AGENT_SMTP_HOST")
        self._host = settings.smtp_host.strip()
        self._port = settings.smtp_port
        self._username = settings.smtp_username
        self._password = settings.smtp_password
        self._use_tls = settings.smtp_use_tls
        self._from_address = settings.email_from_address

    def _send_sync(self, *, to_email: str, subject: str, body: str) -> None:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = self._from_address
        msg["To"] = to_email
        msg.set_content(body)
        with smtplib.SMTP(self._host, self._port, timeout=15) as smtp:
            if self._use_tls:
                smtp.starttls()
            if self._username and self._password:
                smtp.login(self._username, self._password)
            smtp.send_message(msg)

    async def send_verification_email(
        self, *, to_email: str, display_name: str, token: str, expires_minutes: int
    ) -> None:
        body = (
            f"Hello {display_name},\n\n"
            f"Your email verification token is: {token}\n"
            f"This token expires in {expires_minutes} minutes.\n"
        )
        await asyncio.to_thread(
            self._send_sync,
            to_email=to_email,
            subject="Verify your SaaS Agent Server account",
            body=body,
        )

    async def send_password_reset_email(
        self, *, to_email: str, display_name: str, token: str, expires_minutes: int
    ) -> None:
        body = (
            f"Hello {display_name},\n\n"
            f"Your password reset token is: {token}\n"
            f"This token expires in {expires_minutes} minutes.\n"
        )
        await asyncio.to_thread(
            self._send_sync,
            to_email=to_email,
            subject="Reset your SaaS Agent Server password",
            body=body,
        )


class WebhookEmailSender:
    """HTTP webhook email dispatcher validated against SSRF policies."""

    def __init__(self, settings: Settings) -> None:
        if not settings.email_webhook_url:
            raise DomainError("email_backend='webhook' requires SAAS_AGENT_EMAIL_WEBHOOK_URL")
        self._url = validate_remote_url(
            settings.email_webhook_url,
            allow_private=not settings.is_production or settings.allow_private_webhook_urls,
        )
        self._from_address = settings.email_from_address

    async def _post(self, payload: dict[str, object]) -> None:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(self._url, json=payload)
            resp.raise_for_status()

    async def send_verification_email(
        self, *, to_email: str, display_name: str, token: str, expires_minutes: int
    ) -> None:
        await self._post(
            {
                "template": "platform_email_verification",
                "from": self._from_address,
                "to": to_email,
                "display_name": display_name,
                "token": token,
                "expires_minutes": expires_minutes,
            }
        )

    async def send_password_reset_email(
        self, *, to_email: str, display_name: str, token: str, expires_minutes: int
    ) -> None:
        await self._post(
            {
                "template": "platform_password_reset",
                "from": self._from_address,
                "to": to_email,
                "display_name": display_name,
                "token": token,
                "expires_minutes": expires_minutes,
            }
        )


def create_email_sender(settings: Settings | None = None) -> EmailSender:
    """Construct the configured `EmailSender` and fail loudly on invalid configuration."""
    cfg = settings or get_settings()
    backend = (cfg.email_backend or "noop").strip().lower()
    if backend == "noop":
        return NoopEmailSender()
    if backend == "smtp":
        return SmtpEmailSender(cfg)
    if backend == "webhook":
        return WebhookEmailSender(cfg)
    raise DomainError(f"Unsupported SAAS_AGENT_EMAIL_BACKEND: '{cfg.email_backend}'")
