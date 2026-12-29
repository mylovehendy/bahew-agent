"""Pure-async WeChat Pay v3 (Native QR) client adapted from dev2_OpenHarness_SaaS."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import ipaddress
import json
import re
import secrets
import time
from typing import Any, Mapping, Optional
from urllib.parse import quote, urlparse, urlunparse

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import httpx

from saas_agent.billing.alipay_client import (
    PaymentConfigurationError,
    PaymentProviderError,
)
from saas_agent.config import Settings

WECHAT_PAY_PROVIDER = "wechat_pay"
WECHAT_PAY_MAX_RESPONSE_BYTES = 512 * 1024
WECHAT_PAY_ALLOWED_HOSTS: frozenset[str] = frozenset({"api.mch.weixin.qq.com"})
WECHAT_PAY_AUTH_SCHEMA = "WECHATPAY2-SHA256-RSA2048"
WECHAT_PAY_SIGNATURE_MAX_SKEW_SECONDS = 300


@dataclass(frozen=True)
class WeChatPayConfig:
    enabled: bool
    app_id: str
    mch_id: str
    gateway_url: str
    merchant_certificate_serial_no: str
    merchant_private_key: str
    api_v3_key: str
    platform_certificate_serial_no: str
    platform_public_key: str
    public_base_url: str
    order_expire_minutes: int
    usd_cny_rate: float

    @property
    def config_ready(self) -> bool:
        return bool(wechat_pay_configuration_status_from_config(self)["config_ready"])


def load_wechat_pay_config(settings: Settings) -> WeChatPayConfig:
    return WeChatPayConfig(
        enabled=bool(settings.wechat_pay_enabled),
        app_id=(settings.wechat_pay_app_id or "").strip(),
        mch_id=(settings.wechat_pay_mch_id or "").strip(),
        gateway_url=(settings.wechat_pay_gateway_url or "https://api.mch.weixin.qq.com").strip(),
        merchant_certificate_serial_no=(
            settings.wechat_pay_merchant_certificate_serial_no or ""
        ).strip(),
        merchant_private_key=(settings.wechat_pay_merchant_private_key or "").strip(),
        api_v3_key=(settings.wechat_pay_api_v3_key or "").strip(),
        platform_certificate_serial_no=(
            settings.wechat_pay_platform_certificate_serial_no or ""
        ).strip(),
        platform_public_key=(settings.wechat_pay_platform_public_key or "").strip(),
        public_base_url=(settings.billing_checkout_base_url or "").strip(),
        order_expire_minutes=max(1, int(settings.billing_order_expire_minutes or 30)),
        usd_cny_rate=float(settings.billing_usd_cny_rate or 0),
    )


def wechat_pay_configuration_status_from_config(config: WeChatPayConfig) -> dict[str, Any]:
    missing: list[str] = []
    invalid: list[str] = []

    if not config.enabled:
        missing.append("wechat_pay_enabled")
    if not config.app_id:
        missing.append("wechat_pay_app_id")
    if not config.mch_id:
        missing.append("wechat_pay_mch_id")
    if not config.gateway_url:
        missing.append("wechat_pay_gateway_url")
    if not config.merchant_certificate_serial_no:
        missing.append("wechat_pay_merchant_certificate_serial_no")
    if not config.merchant_private_key:
        missing.append("wechat_pay_merchant_private_key")
    if len(config.api_v3_key.encode("utf-8")) != 32:
        missing.append("wechat_pay_api_v3_key")
    if not config.platform_certificate_serial_no:
        missing.append("wechat_pay_platform_certificate_serial_no")
    if not config.platform_public_key:
        missing.append("wechat_pay_platform_public_key")
    if not config.public_base_url:
        missing.append("billing_checkout_base_url")
    if config.usd_cny_rate <= 0:
        missing.append("billing_usd_cny_rate")

    if config.gateway_url and not _is_valid_wechat_pay_gateway_url(config.gateway_url):
        invalid.append("wechat_pay_gateway_url")
    if config.public_base_url and not _is_valid_public_base_url(config.public_base_url):
        invalid.append("billing_checkout_base_url")

    if config.merchant_private_key:
        try:
            _load_private_key(config.merchant_private_key)
        except PaymentConfigurationError:
            invalid.append("wechat_pay_merchant_private_key")
    if config.platform_public_key:
        try:
            _load_public_key(config.platform_public_key)
        except PaymentConfigurationError:
            invalid.append("wechat_pay_platform_public_key")
        else:
            cert_serial = _certificate_serial_no_from_pem(config.platform_public_key)
            if cert_serial and cert_serial != config.platform_certificate_serial_no.upper():
                invalid.append("wechat_pay_platform_certificate_serial_no")

    return {
        "provider": WECHAT_PAY_PROVIDER,
        "enabled": config.enabled,
        "config_ready": not missing and not invalid,
        "missing": missing,
        "invalid": invalid,
        "warnings": [],
        "usd_cny_rate": config.usd_cny_rate,
        "order_expire_minutes": config.order_expire_minutes,
    }


def wechat_pay_configuration_status(settings: Settings) -> dict[str, Any]:
    return wechat_pay_configuration_status_from_config(load_wechat_pay_config(settings))


def ensure_wechat_pay_ready(config: WeChatPayConfig) -> None:
    st = wechat_pay_configuration_status_from_config(config)
    if not st["config_ready"]:
        problems = [*st["missing"], *st["invalid"]]
        raise PaymentConfigurationError(
            f"WeChat Pay checkout is not configured: {', '.join(problems)}"
        )


def build_wechat_pay_urls(config: WeChatPayConfig) -> dict[str, str]:
    base_url = _normalize_public_base_url(config.public_base_url)
    return {
        "notify_url": f"{base_url}/v1/billing/webhooks/wechat",
        "return_url": f"{base_url}/admin/billing?billing=success&provider=wechat_pay",
    }


def wechat_pay_amount_to_fen(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def wechat_pay_payload_summary(payload: Mapping[str, Any]) -> dict[str, Any]:
    allowed_keys = {
        "id",
        "create_time",
        "event_type",
        "resource_type",
        "summary",
        "appid",
        "mchid",
        "out_trade_no",
        "transaction_id",
        "trade_type",
        "trade_state",
        "trade_state_desc",
        "bank_type",
        "success_time",
        "code",
        "message",
        "code_url",
    }
    summary: dict[str, Any] = {
        key: payload.get(key)
        for key in sorted(allowed_keys)
        if payload.get(key) not in (None, "")
    }
    amount = payload.get("amount")
    if isinstance(amount, dict):
        summary["amount"] = {
            k: amount.get(k)
            for k in ("total", "payer_total", "currency", "payer_currency")
            if amount.get(k) not in (None, "")
        }
    resource = payload.get("resource")
    if isinstance(resource, dict):
        summary["resource"] = {
            k: resource.get(k)
            for k in ("algorithm", "original_type", "associated_data")
            if resource.get(k) not in (None, "")
        }
    return summary


class AsyncWeChatPayClient:
    """Async WeChat Pay v3 Native QR client with strict RSA-SHA256 & AES-256-GCM verification."""

    def __init__(
        self, config: WeChatPayConfig, *, http_client: Optional[httpx.AsyncClient] = None
    ) -> None:
        ensure_wechat_pay_ready(config)
        self.config = config
        self.gateway_url = _normalize_wechat_pay_gateway_url(config.gateway_url)
        self.private_key = _load_private_key(config.merchant_private_key)
        self.platform_public_key = _load_public_key(config.platform_public_key)
        self._http_client = http_client

    async def native(
        self,
        *,
        order_no: str,
        description: str,
        total_amount_fen: int,
        expire_minutes: int,
        notify_url: str,
    ) -> dict[str, Any]:
        expire_time = datetime.now(timezone.utc) + timedelta(minutes=max(1, int(expire_minutes)))
        body = {
            "appid": self.config.app_id,
            "mchid": self.config.mch_id,
            "description": description[:127],
            "out_trade_no": order_no,
            "time_expire": expire_time.replace(microsecond=0).isoformat(),
            "notify_url": notify_url,
            "amount": {
                "total": int(total_amount_fen),
                "currency": "CNY",
            },
        }
        return await self._request_json("POST", "/v3/pay/transactions/native", body=body)

    async def query(self, *, order_no: str) -> dict[str, Any]:
        path = f"/v3/pay/transactions/out-trade-no/{quote(order_no, safe='')}"
        return await self._request_json("GET", path, query={"mchid": self.config.mch_id})

    async def close(self, *, order_no: str) -> dict[str, Any]:
        path = f"/v3/pay/transactions/out-trade-no/{quote(order_no, safe='')}/close"
        return await self._request_json("POST", path, body={"mchid": self.config.mch_id})

    def verify_notification(self, headers: Mapping[str, str], raw_body: bytes) -> bool:
        timestamp = _header(headers, "Wechatpay-Timestamp")
        nonce = _header(headers, "Wechatpay-Nonce")
        signature = _header(headers, "Wechatpay-Signature")
        serial_no = _header(headers, "Wechatpay-Serial")
        if not timestamp or not nonce or not signature or not serial_no:
            return False
        if not _is_fresh_timestamp(timestamp):
            return False
        if serial_no != self.config.platform_certificate_serial_no:
            return False
        message = timestamp.encode("utf-8") + b"\n" + nonce.encode("utf-8") + b"\n" + raw_body + b"\n"
        return _verify_rsa_signature(self.platform_public_key, message, signature)

    def decrypt_notification_payload(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        resource = payload.get("resource")
        if not isinstance(resource, dict):
            raise PaymentProviderError("WeChat Pay notification resource is missing")
        if str(resource.get("algorithm") or "") != "AEAD_AES_256_GCM":
            raise PaymentProviderError("WeChat Pay notification resource algorithm is unsupported")
        nonce = str(resource.get("nonce") or "")
        associated_data = str(resource.get("associated_data") or "")
        ciphertext = str(resource.get("ciphertext") or "")
        if not nonce or not ciphertext:
            raise PaymentProviderError("WeChat Pay notification resource is incomplete")
        try:
            aesgcm = AESGCM(self.config.api_v3_key.encode("utf-8"))
            plaintext = aesgcm.decrypt(
                nonce.encode("utf-8"),
                base64.b64decode(ciphertext),
                associated_data.encode("utf-8") if associated_data else None,
            )
            decoded = json.loads(plaintext.decode("utf-8"))
        except Exception as exc:
            raise PaymentProviderError(
                "WeChat Pay notification resource could not be decrypted"
            ) from exc
        if not isinstance(decoded, dict):
            raise PaymentProviderError("WeChat Pay notification resource shape is invalid")
        return decoded

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        body: Optional[dict[str, Any]] = None,
        query: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        canonical_url = path
        if query:
            canonical_url = f"{canonical_url}?{_query_string(query)}"
        raw_body = (
            "" if body is None else json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        )
        url = f"{self.gateway_url}{canonical_url}"
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": self._authorization_header(method.upper(), canonical_url, raw_body),
        }

        async def _send(client: httpx.AsyncClient) -> httpx.Response:
            return await client.request(
                method.upper(),
                url,
                content=raw_body.encode("utf-8") if raw_body else None,
                headers=headers,
                follow_redirects=False,
            )

        try:
            if self._http_client is not None:
                response = await _send(self._http_client)
            else:
                async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=3.5)) as client:
                    response = await _send(client)
        except httpx.HTTPError as exc:
            raise PaymentProviderError(f"WeChat Pay gateway request failed: {exc}") from exc

        if 300 <= response.status_code < 400:
            raise PaymentProviderError("WeChat Pay gateway redirect was refused")
        content = response.content
        if len(content) > WECHAT_PAY_MAX_RESPONSE_BYTES:
            raise PaymentProviderError("WeChat Pay gateway response is too large")

        is_success = 200 <= response.status_code < 300
        has_sig = bool(_header(response.headers, "Wechatpay-Signature"))
        if content and (is_success or has_sig):
            if not self.verify_notification(response.headers, content):
                raise PaymentProviderError("WeChat Pay gateway response signature is invalid")

        if response.status_code == 204:
            return {"code": "SUCCESS"}
        if not content:
            return {}
        try:
            payload = json.loads(content.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PaymentProviderError("WeChat Pay gateway returned invalid JSON") from exc
        if not isinstance(payload, dict):
            raise PaymentProviderError("WeChat Pay gateway response shape is invalid")
        if not is_success:
            raise PaymentProviderError(
                str(payload.get("message") or "WeChat Pay gateway rejected the request"),
                code=str(payload.get("code") or "") or None,
            )
        return payload

    def _authorization_header(self, method: str, canonical_url: str, body: str) -> str:
        timestamp = str(int(time.time()))
        nonce = secrets.token_urlsafe(24)
        message = f"{method}\n{canonical_url}\n{timestamp}\n{nonce}\n{body}\n"
        signature = self.private_key.sign(
            message.encode("utf-8"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        return (
            f'{WECHAT_PAY_AUTH_SCHEMA} mchid="{self.config.mch_id}",'
            f'nonce_str="{nonce}",timestamp="{timestamp}",'
            f'serial_no="{self.config.merchant_certificate_serial_no}",'
            f'signature="{base64.b64encode(signature).decode("ascii")}"'
        )


def _header(headers: Mapping[str, str], name: str) -> str:
    value = headers.get(name)
    if value is None:
        value = headers.get(name.lower())
    return str(value or "").strip()


def _query_string(query: dict[str, str]) -> str:
    return "&".join(
        f"{quote(str(k), safe='')}={quote(str(v), safe='')}" for k, v in sorted(query.items())
    )


def _normalize_wechat_pay_gateway_url(raw_url: str) -> str:
    parsed = urlparse(str(raw_url or "").strip().rstrip("/"))
    if parsed.scheme != "https" or not parsed.netloc:
        raise PaymentConfigurationError("WeChat Pay gateway URL must be an absolute https URL")
    if parsed.username or parsed.password:
        raise PaymentConfigurationError("WeChat Pay gateway URL cannot include credentials")
    host = (parsed.hostname or "").lower()
    if host not in WECHAT_PAY_ALLOWED_HOSTS:
        raise PaymentConfigurationError("WeChat Pay gateway host is not allowed")
    netloc = host if parsed.port is None else f"{host}:{parsed.port}"
    return urlunparse((parsed.scheme, netloc, "", "", "", "")).rstrip("/")


def _is_valid_wechat_pay_gateway_url(raw_url: str) -> bool:
    try:
        _normalize_wechat_pay_gateway_url(raw_url)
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
    raise PaymentConfigurationError("WeChat Pay merchant private key is invalid") from last_err


def _load_public_key(raw_key: str) -> Any:
    normalized = _normalize_pem_text(raw_key)
    if "BEGIN CERTIFICATE" in normalized:
        try:
            return x509.load_pem_x509_certificate(normalized.encode("utf-8")).public_key()
        except ValueError as exc:
            raise PaymentConfigurationError("WeChat Pay platform certificate is invalid") from exc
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
    raise PaymentConfigurationError("WeChat Pay platform public key is invalid") from last_err


def _certificate_serial_no_from_pem(raw_key: str) -> Optional[str]:
    normalized = _normalize_pem_text(raw_key)
    if "BEGIN CERTIFICATE" not in normalized:
        return None
    try:
        cert = x509.load_pem_x509_certificate(normalized.encode("utf-8"))
    except ValueError as exc:
        raise PaymentConfigurationError("WeChat Pay platform certificate is invalid") from exc
    return format(cert.serial_number, "X")


def _normalize_pem_text(raw_key: str) -> str:
    return str(raw_key or "").replace("\\n", "\n").strip()


def _wrap_pem(raw_key: str, label: str) -> bytes:
    body = re.sub(r"\s+", "", raw_key)
    lines = "\n".join(body[i : i + 64] for i in range(0, len(body), 64))
    return f"-----BEGIN {label}-----\n{lines}\n-----END {label}-----\n".encode("utf-8")


def _verify_rsa_signature(public_key: Any, message: bytes, signature: str) -> bool:
    try:
        public_key.verify(
            base64.b64decode(signature),
            message,
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        return True
    except (InvalidSignature, ValueError):
        return False


def _is_fresh_timestamp(timestamp: str) -> bool:
    try:
        signed_at = int(timestamp)
    except (TypeError, ValueError):
        return False
    return abs(int(time.time()) - signed_at) <= WECHAT_PAY_SIGNATURE_MAX_SKEW_SECONDS
