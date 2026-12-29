"""Pure-async Alipay OpenAPI (RSA2) client adapted from dev2_OpenHarness_SaaS."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
import ipaddress
import json
import re
from typing import Any, Mapping, Optional
from urllib.parse import urlencode, urlparse, urlunparse

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
import httpx

from saas_agent.config import Settings

ALIPAY_PROVIDER = "alipay"
ALIPAY_SIGN_TYPE = "RSA2"
ALIPAY_CHARSET = "utf-8"
ALIPAY_VERSION = "1.0"
ALIPAY_MAX_RESPONSE_BYTES = 512 * 1024
ALIPAY_ALLOWED_HOSTS: frozenset[str] = frozenset(
    {
        "openapi.alipay.com",
        "openapi-sandbox.dl.alipaydev.com",
    }
)


class PaymentConfigurationError(RuntimeError):
    """Raised when a payment provider is not configured or has invalid credentials/URLs."""


class PaymentProviderError(RuntimeError):
    """Raised when an upstream payment gateway rejects or fails a request."""

    def __init__(
        self,
        message: str,
        *,
        code: Optional[str] = None,
        sub_code: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.sub_code = sub_code


@dataclass(frozen=True)
class AlipayConfig:
    enabled: bool
    app_id: str
    gateway_url: str
    app_private_key: str
    alipay_public_key: str
    seller_id: str
    public_base_url: str
    order_expire_minutes: int
    usd_cny_rate: float

    @property
    def config_ready(self) -> bool:
        return bool(alipay_configuration_status_from_config(self)["config_ready"])


def load_alipay_config(settings: Settings) -> AlipayConfig:
    return AlipayConfig(
        enabled=bool(settings.alipay_enabled),
        app_id=(settings.alipay_app_id or "").strip(),
        gateway_url=(settings.alipay_gateway_url or "https://openapi.alipay.com/gateway.do").strip(),
        app_private_key=(settings.alipay_app_private_key or "").strip(),
        alipay_public_key=(settings.alipay_public_key or "").strip(),
        seller_id=(settings.alipay_seller_id or "").strip(),
        public_base_url=(settings.billing_checkout_base_url or "").strip(),
        order_expire_minutes=max(1, int(settings.billing_order_expire_minutes or 30)),
        usd_cny_rate=float(settings.billing_usd_cny_rate or 0),
    )


def alipay_configuration_status_from_config(config: AlipayConfig) -> dict[str, Any]:
    missing: list[str] = []
    invalid: list[str] = []
    warnings: list[str] = []

    if not config.enabled:
        missing.append("alipay_enabled")
    if not config.app_id:
        missing.append("alipay_app_id")
    if not config.gateway_url:
        missing.append("alipay_gateway_url")
    if not config.app_private_key:
        missing.append("alipay_app_private_key")
    if not config.alipay_public_key:
        missing.append("alipay_public_key")
    if not config.public_base_url:
        missing.append("billing_checkout_base_url")
    if config.usd_cny_rate <= 0:
        missing.append("billing_usd_cny_rate")

    if config.gateway_url and not _is_valid_alipay_gateway_url(config.gateway_url):
        invalid.append("alipay_gateway_url")
    if config.public_base_url and not _is_valid_public_base_url(config.public_base_url):
        invalid.append("billing_checkout_base_url")

    priv = None
    pub = None
    if config.app_private_key:
        try:
            priv = _load_private_key(config.app_private_key)
        except PaymentConfigurationError:
            invalid.append("alipay_app_private_key")
    if config.alipay_public_key:
        try:
            pub = _load_public_key(config.alipay_public_key)
        except PaymentConfigurationError:
            invalid.append("alipay_public_key")

    if priv is not None and pub is not None:
        try:
            priv_pub_der = priv.public_key().public_bytes(
                encoding=serialization.Encoding.DER,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            pub_der = pub.public_bytes(
                encoding=serialization.Encoding.DER,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            if priv_pub_der == pub_der:
                warnings.append("alipay_public_key_is_app_public_key")
        except Exception:
            pass

    return {
        "provider": ALIPAY_PROVIDER,
        "enabled": config.enabled,
        "config_ready": not missing and not invalid,
        "missing": missing,
        "invalid": invalid,
        "warnings": warnings,
        "usd_cny_rate": config.usd_cny_rate,
        "order_expire_minutes": config.order_expire_minutes,
    }


def alipay_configuration_status(settings: Settings) -> dict[str, Any]:
    return alipay_configuration_status_from_config(load_alipay_config(settings))


def ensure_alipay_ready(config: AlipayConfig) -> None:
    st = alipay_configuration_status_from_config(config)
    if not st["config_ready"]:
        problems = [*st["missing"], *st["invalid"]]
        raise PaymentConfigurationError(
            f"Alipay checkout is not configured: {', '.join(problems)}"
        )


def usd_cents_to_cny_fen(usd_cents: int, rate: float) -> int:
    """Convert USD cents to CNY fen using Decimal ROUND_CEILING (min 1 fen)."""
    if usd_cents <= 0:
        return 0
    if rate <= 0:
        raise PaymentConfigurationError("billing_usd_cny_rate must be positive")
    cny_fen = (Decimal(int(usd_cents)) * Decimal(str(rate))).quantize(
        Decimal("1"), rounding=ROUND_CEILING
    )
    return max(1, int(cny_fen))


def cny_fen_to_yuan_text(value: int) -> str:
    amount = (Decimal(int(value)) / Decimal("100")).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return f"{amount:.2f}"


def alipay_amount_to_fen(value: Any) -> int:
    try:
        amount = Decimal(str(value or "0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return int((amount * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except Exception:
        return 0


def build_alipay_urls(config: AlipayConfig) -> dict[str, str]:
    base_url = _normalize_public_base_url(config.public_base_url)
    return {
        "notify_url": f"{base_url}/v1/billing/webhooks/alipay",
        "return_url": f"{base_url}/admin/billing?billing=success&provider=alipay",
    }


def alipay_payload_summary(payload: Mapping[str, Any]) -> dict[str, Any]:
    allowed_keys = {
        "app_id",
        "seller_id",
        "out_trade_no",
        "trade_no",
        "trade_status",
        "total_amount",
        "receipt_amount",
        "buyer_pay_amount",
        "gmt_payment",
        "code",
        "msg",
        "sub_code",
        "sub_msg",
        "qr_code",
    }
    return {
        key: payload.get(key)
        for key in sorted(allowed_keys)
        if payload.get(key) not in (None, "")
    }


class AsyncAlipayClient:
    """Async Alipay RSA2 client supporting page.pay, precreate, query, close, and webhook verify."""

    def __init__(self, config: AlipayConfig, *, http_client: Optional[httpx.AsyncClient] = None) -> None:
        ensure_alipay_ready(config)
        self.config = config
        self.gateway_url = _parse_alipay_gateway_url_normalized(config.gateway_url)
        self.private_key = _load_private_key(config.app_private_key)
        self.public_key = _load_public_key(config.alipay_public_key)
        self._http_client = http_client

    def page_pay_url(
        self,
        *,
        order_no: str,
        subject: str,
        total_amount_yuan: str,
        expire_minutes: int,
        notify_url: str,
        return_url: str,
    ) -> str:
        biz_content: dict[str, Any] = {
            "out_trade_no": order_no,
            "product_code": "FAST_INSTANT_TRADE_PAY",
            "total_amount": total_amount_yuan,
            "subject": subject[:128],
            "timeout_express": f"{max(1, int(expire_minutes))}m",
        }
        params = self._signed_request_params(
            "alipay.trade.page.pay",
            biz_content,
            notify_url=notify_url,
            return_url=return_url,
        )
        return f"{self.gateway_url}?{urlencode(params)}"

    async def precreate(
        self,
        *,
        order_no: str,
        subject: str,
        total_amount_yuan: str,
        expire_minutes: int,
        notify_url: str,
    ) -> dict[str, Any]:
        biz_content = {
            "out_trade_no": order_no,
            "total_amount": total_amount_yuan,
            "subject": subject[:128],
            "timeout_express": f"{max(1, int(expire_minutes))}m",
        }
        params = self._signed_request_params(
            "alipay.trade.precreate",
            biz_content,
            notify_url=notify_url,
        )
        return await self._post_gateway("alipay_trade_precreate_response", params)

    async def query(self, *, order_no: str) -> dict[str, Any]:
        params = self._signed_request_params(
            "alipay.trade.query",
            {"out_trade_no": order_no},
        )
        return await self._post_gateway("alipay_trade_query_response", params)

    async def close(self, *, order_no: str) -> dict[str, Any]:
        params = self._signed_request_params(
            "alipay.trade.close",
            {"out_trade_no": order_no},
        )
        return await self._post_gateway("alipay_trade_close_response", params)

    def verify_notification(self, payload: Mapping[str, str]) -> bool:
        sign_type = str(payload.get("sign_type") or "").strip().upper()
        if sign_type and sign_type != ALIPAY_SIGN_TYPE:
            return False
        signature = str(payload.get("sign") or "")
        if not signature:
            return False
        canonical = _canonical_string_for_notification(payload)
        return _verify_rsa2_signature(self.public_key, canonical, signature)

    def _signed_request_params(
        self,
        method: str,
        biz_content: dict[str, Any],
        *,
        notify_url: Optional[str] = None,
        return_url: Optional[str] = None,
    ) -> dict[str, str]:
        params: dict[str, str] = {
            "app_id": self.config.app_id,
            "method": method,
            "charset": ALIPAY_CHARSET,
            "sign_type": ALIPAY_SIGN_TYPE,
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "version": ALIPAY_VERSION,
            "biz_content": json.dumps(biz_content, ensure_ascii=False, separators=(",", ":")),
        }
        if notify_url:
            params["notify_url"] = notify_url
        if return_url:
            params["return_url"] = return_url
        canonical = _canonical_string_for_request(params)
        signature = self.private_key.sign(
            canonical.encode(ALIPAY_CHARSET),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        params["sign"] = base64.b64encode(signature).decode("ascii")
        return params

    async def _post_gateway(self, response_key: str, params: dict[str, str]) -> dict[str, Any]:
        query_params = {k: v for k, v in params.items() if k != "biz_content"}
        body_data = {"biz_content": params["biz_content"]} if "biz_content" in params else {}
        url = f"{self.gateway_url}?{urlencode(query_params)}" if query_params else self.gateway_url

        async def _send(client: httpx.AsyncClient) -> httpx.Response:
            return await client.post(url, data=body_data, follow_redirects=False)

        try:
            if self._http_client is not None:
                response = await _send(self._http_client)
            else:
                async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=3.5)) as client:
                    response = await _send(client)
        except httpx.HTTPError as exc:
            raise PaymentProviderError(f"Alipay gateway request failed: {exc}") from exc

        if 300 <= response.status_code < 400:
            raise PaymentProviderError("Alipay gateway redirect was refused")
        content = response.content
        if len(content) > ALIPAY_MAX_RESPONSE_BYTES:
            raise PaymentProviderError("Alipay gateway response is too large")

        raw_text: Optional[str] = None
        for encoding in (ALIPAY_CHARSET, "gbk", "gb2312"):
            try:
                raw_text = content.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        if raw_text is None:
            raise PaymentProviderError("Alipay gateway returned an unreadable response")
        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise PaymentProviderError("Alipay gateway returned an invalid JSON response") from exc
        body = payload.get(response_key)
        if not isinstance(body, dict):
            raise PaymentProviderError("Alipay gateway response shape is invalid")
        if str(body.get("code") or "") != "10000":
            raise PaymentProviderError(
                str(body.get("sub_msg") or body.get("msg") or "Alipay gateway rejected the request"),
                code=str(body.get("code") or "") or None,
                sub_code=str(body.get("sub_code") or "") or None,
            )
        signature = str(payload.get("sign") or "")
        if not signature:
            raise PaymentProviderError("Alipay gateway response signature is missing")
        signed_body = _extract_response_body_text(raw_text, response_key, body)
        if not _verify_rsa2_signature(self.public_key, signed_body, signature):
            raise PaymentProviderError("Alipay gateway response signature is invalid")
        return body


def _canonical_string_for_request(params: Mapping[str, Any]) -> str:
    return "&".join(
        f"{k}={params[k]}"
        for k in sorted(params)
        if k != "sign" and params.get(k) not in (None, "")
    )


def _canonical_string_for_notification(params: Mapping[str, Any]) -> str:
    return "&".join(
        f"{k}={params[k]}"
        for k in sorted(params)
        if k not in {"sign", "sign_type"} and params.get(k) not in (None, "")
    )


def _verify_rsa2_signature(public_key: Any, message: str, signature: str) -> bool:
    try:
        public_key.verify(
            base64.b64decode(signature),
            message.encode(ALIPAY_CHARSET),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        return True
    except (InvalidSignature, ValueError):
        return False


def _extract_response_body_text(raw_text: str, response_key: str, body: dict[str, Any]) -> str:
    key_token = json.dumps(response_key, ensure_ascii=False)
    key_index = raw_text.find(key_token)
    if key_index >= 0:
        colon_index = raw_text.find(":", key_index + len(key_token))
        if colon_index >= 0:
            value_start = colon_index + 1
            while value_start < len(raw_text) and raw_text[value_start].isspace():
                value_start += 1
            try:
                _value, value_length = json.JSONDecoder().raw_decode(raw_text[value_start:])
                return raw_text[value_start : value_start + value_length]
            except json.JSONDecodeError:
                pass
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"))


def _parse_alipay_gateway_url_normalized(raw_url: str) -> str:
    parsed = urlparse(str(raw_url or "").strip())
    if parsed.scheme != "https" or not parsed.netloc:
        raise PaymentConfigurationError("Alipay gateway URL must be an absolute https URL")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise PaymentConfigurationError("Alipay gateway URL contains disallowed components")
    host = (parsed.hostname or "").lower()
    if host not in ALIPAY_ALLOWED_HOSTS:
        raise PaymentConfigurationError("Alipay gateway host is not allowed")
    path = parsed.path or "/gateway.do"
    if not path.endswith("/gateway.do"):
        raise PaymentConfigurationError("Alipay gateway path must end with /gateway.do")
    netloc = host if parsed.port is None else f"{host}:{parsed.port}"
    return urlunparse((parsed.scheme, netloc, path, "", "", ""))


def _is_valid_alipay_gateway_url(raw_url: str) -> bool:
    try:
        _parse_alipay_gateway_url_normalized(raw_url)
        return True
    except PaymentConfigurationError:
        return False


def _normalize_public_base_url(raw_url: str) -> str:
    parsed = urlparse(str(raw_url or "").strip().rstrip("/"))
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise PaymentConfigurationError("Payment public base URL must be an absolute http(s) URL")
    if parsed.username or parsed.password:
        raise PaymentConfigurationError("Payment public base URL cannot include credentials")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise PaymentConfigurationError(
            "Payment public base URL cannot include path, query, or fragment"
        )
    if parsed.scheme != "https" and not _is_localhost_name(parsed.hostname or ""):
        raise PaymentConfigurationError("Payment public base URL must use https outside localhost")
    return urlunparse((parsed.scheme, parsed.netloc.lower(), "", "", "", "")).rstrip("/")


def _is_valid_public_base_url(raw_url: str) -> bool:
    try:
        _normalize_public_base_url(raw_url)
        return True
    except PaymentConfigurationError:
        return False


def _is_localhost_name(hostname: str) -> bool:
    host = str(hostname or "").strip().lower().strip("[]")
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _load_private_key(raw_key: str) -> Any:
    normalized = _normalize_pem_text(raw_key)
    candidates = (
        [normalized.encode("utf-8")]
        if "BEGIN" in normalized
        else [
            _wrap_pem(normalized, "PRIVATE KEY"),
            _wrap_pem(normalized, "RSA PRIVATE KEY"),
        ]
    )
    last_err: Optional[Exception] = None
    for pem in candidates:
        try:
            return serialization.load_pem_private_key(pem, password=None)
        except (ValueError, TypeError) as exc:
            last_err = exc
    raise PaymentConfigurationError("Alipay app private key is invalid") from last_err


def _load_public_key(raw_key: str) -> Any:
    normalized = _normalize_pem_text(raw_key)
    if "BEGIN CERTIFICATE" in normalized:
        try:
            return x509.load_pem_x509_certificate(normalized.encode("utf-8")).public_key()
        except ValueError as exc:
            raise PaymentConfigurationError("Alipay certificate is invalid") from exc
    candidates = (
        [normalized.encode("utf-8")]
        if "BEGIN" in normalized
        else [
            _wrap_pem(normalized, "PUBLIC KEY"),
            _wrap_pem(normalized, "RSA PUBLIC KEY"),
        ]
    )
    last_err: Optional[Exception] = None
    for pem in candidates:
        try:
            return serialization.load_pem_public_key(pem)
        except (ValueError, TypeError) as exc:
            last_err = exc
    raise PaymentConfigurationError("Alipay public key is invalid") from last_err


def _normalize_pem_text(raw_key: str) -> str:
    return str(raw_key or "").replace("\\n", "\n").strip()


def _wrap_pem(raw_key: str, label: str) -> bytes:
    body = re.sub(r"\s+", "", raw_key)
    lines = "\n".join(body[i : i + 64] for i in range(0, len(body), 64))
    return f"-----BEGIN {label}-----\n{lines}\n-----END {label}-----\n".encode("utf-8")
