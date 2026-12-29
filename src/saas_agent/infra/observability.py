"""Pure ASGI observability middleware, request correlation ID, and JSON structured logging."""

from __future__ import annotations

from contextvars import ContextVar
from datetime import datetime, timezone
import json
import logging
import re
import time
from typing import Any
import uuid

from opentelemetry import trace
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from saas_agent.api_gateway.routers.usage import (
    HTTP_REQUEST_DURATION_SECONDS,
    HTTP_REQUESTS_TOTAL,
)
from saas_agent.config import Settings

REQUEST_ID_CTX: ContextVar[str] = ContextVar("saas_request_id", default="")

_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_TRACER = trace.get_tracer("saas_agent.http")
_JSON_HANDLER_ATTR = "_saas_json_log_handler"


class JsonLogFormatter(logging.Formatter):
    """Formats log records as single-line JSON with request_id and active OTel trace context."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": REQUEST_ID_CTX.get() or None,
        }
        span = trace.get_current_span()
        span_ctx = span.get_span_context() if span is not None else None
        if span_ctx is not None and getattr(span_ctx, "is_valid", False):
            payload["trace_id"] = format(span_ctx.trace_id, "032x")
            payload["span_id"] = format(span_ctx.span_id, "016x")
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_structured_logging(settings: Settings) -> None:
    """Attach JSON formatter on the root logger in production (idempotent)."""
    if not settings.is_production:
        return
    root_logger = logging.getLogger()
    if any(getattr(h, _JSON_HANDLER_ATTR, False) for h in root_logger.handlers):
        return
    handler = logging.StreamHandler()
    handler.setFormatter(JsonLogFormatter())
    setattr(handler, _JSON_HANDLER_ATTR, True)
    root_logger.addHandler(handler)


def _normalize_request_id(headers: list[tuple[bytes, bytes]]) -> str:
    for raw_key, raw_val in headers:
        if raw_key.lower() == b"x-request-id":
            candidate = raw_val.decode("latin-1", errors="ignore").strip()
            if _SAFE_REQUEST_ID_RE.match(candidate):
                return candidate
            break
    return uuid.uuid4().hex


class ObservabilityMiddleware:
    """Pure ASGI middleware providing zero-buffering `X-Request-Id`, HTTP OTel spans, and metrics."""

    def __init__(self, app: ASGIApp, *, otel_enabled: bool = True) -> None:
        self._app = app
        self._otel_enabled = otel_enabled

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return

        req_id = _normalize_request_id(list(scope.get("headers") or ()))
        method = str(scope.get("method") or "GET").upper()
        raw_path = str(scope.get("path") or "/")
        status_code = 500
        start = time.monotonic()
        ctx_token = REQUEST_ID_CTX.set(req_id)

        async def _send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 500))
                headers = list(message.get("headers") or [])
                has_req_id = any(k.lower() == b"x-request-id" for k, _v in headers)
                if not has_req_id:
                    headers.append((b"x-request-id", req_id.encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            if self._otel_enabled:
                with _TRACER.start_as_current_span(f"HTTP {method}") as span:
                    span.set_attribute("http.method", method)
                    span.set_attribute("http.target", raw_path)
                    span.set_attribute("http.request_id", req_id)
                    try:
                        await self._app(scope, receive, _send_wrapper)
                    except Exception as exc:
                        span.record_exception(exc)
                        raise
                    finally:
                        route_obj = scope.get("route")
                        route_label = getattr(route_obj, "path", None) or "unmatched"
                        span.set_attribute("http.route", route_label)
                        span.set_attribute("http.status_code", status_code)
            else:
                await self._app(scope, receive, _send_wrapper)
        finally:
            REQUEST_ID_CTX.reset(ctx_token)
            if raw_path != "/metrics":
                elapsed = max(0.0, time.monotonic() - start)
                route_obj = scope.get("route")
                route_label = getattr(route_obj, "path", None) or "unmatched"
                HTTP_REQUESTS_TOTAL.labels(
                    method=method,
                    route=route_label,
                    status_code=str(status_code),
                ).inc()
                HTTP_REQUEST_DURATION_SECONDS.labels(
                    method=method,
                    route=route_label,
                ).observe(elapsed)
