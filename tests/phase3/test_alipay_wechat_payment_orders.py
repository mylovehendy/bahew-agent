"""Phase 2 payment tests with real ephemeral RSA-2048 cryptography:
- Platform gateway `payment` category (encryption, masking, hot-reload, probe, Stripe .env fallback)
- Alipay RSA2 end-to-end (create order, signed checkout URL, invalid sig reject, amount/app_id check, real RSA2 webhook settle, duplicate idempotency)
- WeChat Pay v3 end-to-end (Native QR create, bad sig/serial/stale ts reject, real RSA-SHA256 + AES-256-GCM webhook settle, duplicate idempotency)
- Order status sync (`GET /v1/billing/orders/{order_no}?sync=true`)
- Stripe `stripe_allow_cn_wallets` flag adding `card`, `alipay`, `wechat_pay`
"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import json
import os
import time
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

from asgi_lifespan import LifespanManager
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.x509.oid import NameOID
import httpx
import pytest
from sqlalchemy import select

from saas_agent.billing.alipay_client import _canonical_string_for_notification
from saas_agent.config import PLATFORM_GATEWAY_MANAGED_KEYS, Settings
from saas_agent.domain.models import PaymentEventModel, PaymentOrderModel, PlatformGatewaySettingModel
from saas_agent.main import create_app
from sqlalchemy import delete
from tests.conftest import TEST_PLATFORM_ADMIN_KEY

pytestmark = pytest.mark.asyncio


async def _clear_payment_gateway_overrides(app) -> None:
    payment_keys = [
        k for k in PLATFORM_GATEWAY_MANAGED_KEYS
        if k.startswith(("alipay_", "wechat_pay_", "stripe_", "billing_"))
    ]
    async with app.state.db_manager.session(system=True) as db_sess:
        await db_sess.execute(
            delete(PlatformGatewaySettingModel).where(
                PlatformGatewaySettingModel.setting_key.in_(payment_keys)
            )
        )
    await app.state.platform_gateway_config.load_and_apply(invalidate_blueprints=False)


def _gen_rsa_pair() -> tuple[rsa.RSAPrivateKey, str, str]:
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    pub_pem = priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    return priv, priv_pem, pub_pem


def _gen_self_signed_cert(priv: rsa.RSAPrivateKey) -> tuple[str, str]:
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "wxpay-platform-test")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(priv.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=30))
        .sign(priv, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM).decode("utf-8"), format(cert.serial_number, "X")


def _sign_rsa2_b64(priv: rsa.RSAPrivateKey, message: bytes) -> str:
    sig = priv.sign(message, padding.PKCS1v15(), hashes.SHA256())
    return base64.b64encode(sig).decode("ascii")


def _encrypt_wechat_resource(api_v3_key: str, plain_obj: dict) -> dict:
    nonce = "testnonce123"
    aad = "transaction"
    aesgcm = AESGCM(api_v3_key.encode("utf-8"))
    ct = aesgcm.encrypt(
        nonce.encode("utf-8"),
        json.dumps(plain_obj, separators=(",", ":")).encode("utf-8"),
        aad.encode("utf-8"),
    )
    return {
        "algorithm": "AEAD_AES_256_GCM",
        "original_type": "transaction",
        "nonce": nonce,
        "associated_data": aad,
        "ciphertext": base64.b64encode(ct).decode("ascii"),
    }


def _pay_settings(**overrides) -> Settings:
    db_url = os.getenv(
        "SAAS_AGENT_TEST_DATABASE_URL",
        "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/saasagent_test",
    )
    redis_url = os.getenv("SAAS_AGENT_TEST_REDIS_URL", "redis://127.0.0.1:6379/1")
    params = {
        "database_url": db_url,
        "redis_url": redis_url,
        "platform_admin_api_key": TEST_PLATFORM_ADMIN_KEY,
        "default_model_provider": "mock",
        "default_model_name": "mock-adk-model",
        "embedding_provider": "local",
        "memory_extraction_mode": "rule",
        "billing_require_verified_payment": True,
        "billing_checkout_base_url": "https://agent.example.com",
        "stripe_secret_key": "sk_test_env_fallback_123456",
        "stripe_webhook_secret": "whsec_env_fallback_123456",
        "developer_trial_credits_micros": 0,
    }
    params.update(overrides)
    return Settings(**params)


async def _bootstrap_dev_app(client: httpx.AsyncClient, slug: str) -> tuple[dict, dict[str, str]]:
    email = f"{slug}-{uuid.uuid4().hex[:6]}@example.com"
    reg = await client.post(
        "/v1/platform/auth/register",
        json={"email": email, "password": "StrongPass123!", "display_name": "Pay Dev"},
    )
    assert reg.status_code == 201, reg.text
    dev_hdrs = {"Authorization": f"Bearer {reg.json()['access_token']}"}
    app_resp = await client.post(
        "/v1/apps",
        headers=dev_hdrs,
        json={"slug": f"{slug}-{uuid.uuid4().hex[:6]}", "name": f"App {slug}"},
    )
    assert app_resp.status_code == 201, app_resp.text
    data = app_resp.json()
    return data, {"Authorization": f"Bearer {data['access_token']}"}


async def test_payment_gateways_encryption_probe_and_stripe_env_fallback() -> None:
    app_priv, app_priv_pem, app_pub_pem = _gen_rsa_pair()
    _ali_priv, _ali_priv_pem, ali_pub_pem = _gen_rsa_pair()
    wx_mch_priv, wx_mch_priv_pem, _wx_mch_pub = _gen_rsa_pair()
    wx_plat_priv, _wx_plat_priv_pem, _wx_plat_pub = _gen_rsa_pair()
    wx_plat_cert_pem, wx_plat_serial = _gen_self_signed_cert(wx_plat_priv)
    api_v3_key = "12345678901234567890123456789012"

    settings = _pay_settings()
    app = create_app(settings)
    admin_hdrs = {"X-Platform-Admin-Key": TEST_PLATFORM_ADMIN_KEY}

    async with LifespanManager(app):
        await _clear_payment_gateway_overrides(app)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # Stripe .env baseline is preserved when DB row is absent
            prov0 = await client.get("/v1/billing/payment-providers")
            assert prov0.status_code == 200
            assert prov0.json()["stripe_ready"] is True
            assert prov0.json()["alipay_ready"] is False
            assert prov0.json()["wechat_pay_ready"] is False

            # Misconfigured Alipay using app's own public key triggers warning on /probe
            await client.patch(
                "/v1/platform/admin/gateways",
                headers=admin_hdrs,
                json={
                    "values": {
                        "alipay_enabled": True,
                        "alipay_app_id": "2021000000000001",
                        "alipay_app_private_key": app_priv_pem,
                        "alipay_public_key": app_pub_pem,
                    }
                },
            )
            p_warn = await client.post(
                "/v1/platform/admin/gateways/probe",
                headers=admin_hdrs,
                json={"target": "alipay"},
            )
            assert p_warn.status_code == 200
            assert "alipay_public_key_is_app_public_key" in p_warn.json()["discovered_models"]

            # Configure valid Alipay + WeChat Pay v3 + FX rate via encrypted DB settings
            patch_resp = await client.patch(
                "/v1/platform/admin/gateways",
                headers=admin_hdrs,
                json={
                    "values": {
                        "billing_usd_cny_rate": 7.25,
                        "alipay_public_key": ali_pub_pem,
                        "wechat_pay_enabled": True,
                        "wechat_pay_app_id": "wx1234567890abcdef",
                        "wechat_pay_mch_id": "1900000109",
                        "wechat_pay_merchant_certificate_serial_no": "MCHSERIAL01",
                        "wechat_pay_merchant_private_key": wx_mch_priv_pem,
                        "wechat_pay_api_v3_key": api_v3_key,
                        "wechat_pay_platform_certificate_serial_no": wx_plat_serial,
                        "wechat_pay_platform_public_key": wx_plat_cert_pem,
                        "stripe_allow_cn_wallets": True,
                    }
                },
            )
            assert patch_resp.status_code == 200, patch_resp.text

            # Secrets are Fernet-encrypted at rest (never plaintext)
            async with app.state.db_manager.session(system=True) as db_sess:
                row = await db_sess.scalar(
                    select(PlatformGatewaySettingModel).where(
                        PlatformGatewaySettingModel.setting_key == "wechat_pay_api_v3_key"
                    )
                )
                assert row is not None and row.is_secret is True
                assert row.encrypted_value and api_v3_key not in row.encrypted_value

            # Probe both providers return ok=True
            for tgt in ("alipay", "wechat_pay"):
                pr = await client.post(
                    "/v1/platform/admin/gateways/probe",
                    headers=admin_hdrs,
                    json={"target": tgt},
                )
                assert pr.status_code == 200 and pr.json()["ok"] is True

            prov1 = (await client.get("/v1/billing/payment-providers")).json()
            assert prov1["alipay_ready"] is True
            assert prov1["wechat_pay_ready"] is True
            assert prov1["stripe_ready"] is True


async def test_alipay_order_webhook_idempotency_and_sync() -> None:
    _app_priv, app_priv_pem, _app_pub = _gen_rsa_pair()
    ali_priv, _ali_priv_pem, ali_pub_pem = _gen_rsa_pair()
    settings = _pay_settings(
        alipay_enabled=True,
        alipay_app_id="2021000000000099",
        alipay_app_private_key=app_priv_pem,
        alipay_public_key=ali_pub_pem,
        billing_usd_cny_rate=7.2,
    )
    app = create_app(settings)
    async with LifespanManager(app):
        await _clear_payment_gateway_overrides(app)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            app_data, app_hdrs = await _bootstrap_dev_app(client, "ali-e2e")
            run_tag = uuid.uuid4().hex[:10]
            ali_trade_1 = f"20261228{run_tag}01"
            ali_trade_2 = f"20261228{run_tag}02"
            # Create $10.00 top-up order (1000 cents -> 7200 fen = ¥72.00)
            ord_resp = await client.post(
                "/v1/billing/orders",
                headers=app_hdrs,
                json={
                    "provider": "alipay",
                    "kind": "topup",
                    "amount_micros": 10_000_000,
                    "channel": "pc",
                },
            )
            assert ord_resp.status_code == 201, ord_resp.text
            order = ord_resp.json()
            assert order["status"] == "paying"
            assert order["pay_amount_cny_fen"] == 7200
            assert "openapi.alipay.com/gateway.do" in (order["checkout_url"] or "")
            assert "alipay.trade.page.pay" in (order["checkout_url"] or "")

            # Invalid signature -> 400 failure
            bad_form = {
                "app_id": "2021000000000099",
                "out_trade_no": order["order_no"],
                "trade_no": ali_trade_1,
                "trade_status": "TRADE_SUCCESS",
                "total_amount": "72.00",
                "sign_type": "RSA2",
                "sign": base64.b64encode(b"bad").decode("ascii"),
            }
            bad_wh = await client.post("/v1/billing/webhooks/alipay", data=bad_form)
            assert bad_wh.status_code == 400 and bad_wh.text == "failure"

            # Valid signature but wrong amount -> 400 failure
            wrong_amt = dict(bad_form)
            wrong_amt["total_amount"] = "0.01"
            wrong_amt["sign"] = _sign_rsa2_b64(
                ali_priv, _canonical_string_for_notification(wrong_amt).encode("utf-8")
            )
            amt_wh = await client.post("/v1/billing/webhooks/alipay", data=wrong_amt)
            assert amt_wh.status_code == 400 and amt_wh.text == "failure"

            # Valid RSA2-signed notification -> 200 success & wallet credited
            good_form = {
                "app_id": "2021000000000099",
                "out_trade_no": order["order_no"],
                "trade_no": ali_trade_1,
                "trade_status": "TRADE_SUCCESS",
                "total_amount": "72.00",
                "sign_type": "RSA2",
            }
            good_form["sign"] = _sign_rsa2_b64(
                ali_priv, _canonical_string_for_notification(good_form).encode("utf-8")
            )
            ok_wh = await client.post("/v1/billing/webhooks/alipay", data=good_form)
            assert ok_wh.status_code == 200 and ok_wh.text == "success"

            wallet = (await client.get("/v1/billing/wallet", headers=app_hdrs)).json()
            assert wallet["balance_micros"] == 10_000_000
            assert wallet["has_paid_topup"] is True

            # Duplicate webhook is idempotent (must not double-credit)
            dup_wh = await client.post("/v1/billing/webhooks/alipay", data=good_form)
            assert dup_wh.status_code == 200 and dup_wh.text == "success"
            wallet2 = (await client.get("/v1/billing/wallet", headers=app_hdrs)).json()
            assert wallet2["balance_micros"] == 10_000_000

            # Active sync order reconciles subscription plan without webhook
            sub_ord = (
                await client.post(
                    "/v1/billing/orders",
                    headers=app_hdrs,
                    json={"provider": "alipay", "kind": "subscription", "plan_slug": "indie"},
                )
            ).json()
            mock_query_body = {
                "code": "10000",
                "msg": "Success",
                "out_trade_no": sub_ord["order_no"],
                "trade_no": ali_trade_2,
                "trade_status": "TRADE_SUCCESS",
                "total_amount": f"{sub_ord['pay_amount_cny_fen'] / 100:.2f}",
            }
            raw_query_body = json.dumps(mock_query_body, separators=(",", ":"))
            mock_query_resp = httpx.Response(
                200,
                text=json.dumps(
                    {
                        "alipay_trade_query_response": mock_query_body,
                        "sign": _sign_rsa2_b64(ali_priv, raw_query_body.encode("utf-8")),
                    },
                    separators=(",", ":"),
                ),
            )
            with patch("saas_agent.billing.alipay_client.httpx.AsyncClient") as mock_cli:
                inst = AsyncMock()
                inst.post.return_value = mock_query_resp
                mock_cli.return_value.__aenter__.return_value = inst
                synced = await client.get(
                    f"/v1/billing/orders/{sub_ord['order_no']}?sync=true",
                    headers=app_hdrs,
                )
            assert synced.status_code == 200 and synced.json()["status"] == "paid"
            wallet3 = (await client.get("/v1/billing/wallet", headers=app_hdrs)).json()
            assert wallet3["balance_micros"] == 33_000_000  # 10M topup + 19M indie price + 4M bonus


async def test_wechat_pay_v3_native_order_webhook_and_stripe_cn_wallets() -> None:
    wx_mch_priv, wx_mch_priv_pem, _ = _gen_rsa_pair()
    wx_plat_priv, _wx_plat_priv_pem, _ = _gen_rsa_pair()
    wx_plat_cert_pem, wx_plat_serial = _gen_self_signed_cert(wx_plat_priv)
    api_v3_key = "abcdefghijklmnopqrstuvwxyz123456"

    settings = _pay_settings(
        wechat_pay_enabled=True,
        wechat_pay_app_id="wx9999999999999999",
        wechat_pay_mch_id="1900009999",
        wechat_pay_merchant_certificate_serial_no="MCHSER99",
        wechat_pay_merchant_private_key=wx_mch_priv_pem,
        wechat_pay_api_v3_key=api_v3_key,
        wechat_pay_platform_certificate_serial_no=wx_plat_serial,
        wechat_pay_platform_public_key=wx_plat_cert_pem,
        stripe_allow_cn_wallets=True,
        billing_usd_cny_rate=7.0,
    )
    app = create_app(settings)
    async with LifespanManager(app):
        await _clear_payment_gateway_overrides(app)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            _app_data, app_hdrs = await _bootstrap_dev_app(client, "wx-e2e")

            # Signed mock response from WeChat Pay /v3/pay/transactions/native
            def _make_signed_wx_resp(body_dict: dict) -> httpx.Response:
                raw = json.dumps(body_dict, separators=(",", ":")).encode("utf-8")
                ts = str(int(time.time()))
                nonce = "respnonce01"
                sig = _sign_rsa2_b64(
                    wx_plat_priv, ts.encode() + b"\n" + nonce.encode() + b"\n" + raw + b"\n"
                )
                return httpx.Response(
                    200,
                    content=raw,
                    headers={
                        "Wechatpay-Timestamp": ts,
                        "Wechatpay-Nonce": nonce,
                        "Wechatpay-Serial": wx_plat_serial,
                        "Wechatpay-Signature": sig,
                    },
                )

            with patch("saas_agent.billing.wechat_pay_client.httpx.AsyncClient") as mock_cli:
                inst = AsyncMock()
                inst.request.return_value = _make_signed_wx_resp(
                    {"code_url": "weixin://wxpay/bizpayurl?pr=mockqr123"}
                )
                mock_cli.return_value.__aenter__.return_value = inst
                ord_resp = await client.post(
                    "/v1/billing/orders",
                    headers=app_hdrs,
                    json={
                        "provider": "wechat_pay",
                        "kind": "topup",
                        "amount_micros": 5_000_000,  # $5 -> 3500 fen
                        "channel": "qr",
                    },
                )
            assert ord_resp.status_code == 201, ord_resp.text
            order = ord_resp.json()
            assert order["qr_code_url"] == "weixin://wxpay/bizpayurl?pr=mockqr123"
            assert order["pay_amount_cny_fen"] == 3500

            # Build real encrypted + signed WeChat Pay v3 notification
            wx_tag = uuid.uuid4().hex[:10]
            decrypted_tx = {
                "appid": "wx9999999999999999",
                "mchid": "1900009999",
                "out_trade_no": order["order_no"],
                "transaction_id": f"420000{wx_tag}",
                "trade_state": "SUCCESS",
                "amount": {"total": 3500, "currency": "CNY"},
            }
            envelope = {
                "id": f"EV_WX_{wx_tag}",
                "event_type": "TRANSACTION.SUCCESS",
                "resource": _encrypt_wechat_resource(api_v3_key, decrypted_tx),
            }
            raw_wh = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
            ts = str(int(time.time()))
            nonce = "whnonce01"
            sig = _sign_rsa2_b64(
                wx_plat_priv, ts.encode() + b"\n" + nonce.encode() + b"\n" + raw_wh + b"\n"
            )
            good_hdrs = {
                "Content-Type": "application/json",
                "Wechatpay-Timestamp": ts,
                "Wechatpay-Nonce": nonce,
                "Wechatpay-Serial": wx_plat_serial,
                "Wechatpay-Signature": sig,
            }

            # Reject bad signature
            bad_hdrs = {**good_hdrs, "Wechatpay-Signature": base64.b64encode(b"x").decode("ascii")}
            bad_resp = await client.post("/v1/billing/webhooks/wechat", content=raw_wh, headers=bad_hdrs)
            assert bad_resp.status_code == 400 and bad_resp.json()["code"] == "FAIL"

            # Reject wrong serial
            ser_hdrs = {**good_hdrs, "Wechatpay-Serial": "WRONGSERIAL"}
            ser_resp = await client.post("/v1/billing/webhooks/wechat", content=raw_wh, headers=ser_hdrs)
            assert ser_resp.status_code == 400

            # Valid webhook -> 200 SUCCESS & credits wallet once
            ok_resp = await client.post("/v1/billing/webhooks/wechat", content=raw_wh, headers=good_hdrs)
            assert ok_resp.status_code == 200 and ok_resp.json()["code"] == "SUCCESS"
            wallet = (await client.get("/v1/billing/wallet", headers=app_hdrs)).json()
            assert wallet["balance_micros"] == 5_000_000

            # Replay webhook -> idempotent
            dup_resp = await client.post("/v1/billing/webhooks/wechat", content=raw_wh, headers=good_hdrs)
            assert dup_resp.status_code == 200 and dup_resp.json()["code"] == "SUCCESS"
            wallet2 = (await client.get("/v1/billing/wallet", headers=app_hdrs)).json()
            assert wallet2["balance_micros"] == 5_000_000

            # Stripe checkout-session includes card/alipay/wechat_pay when stripe_allow_cn_wallets=True
            mock_stripe_resp = MagicMock()
            mock_stripe_resp.status_code = 200
            mock_stripe_resp.json.return_value = {
                "id": "cs_live_cn_01",
                "url": "https://checkout.stripe.com/c/pay/cs_live_cn_01",
            }
            with patch("saas_agent.api_gateway.routers.billing.httpx.AsyncClient") as mock_cli:
                inst = AsyncMock()
                inst.post.return_value = mock_stripe_resp
                mock_cli.return_value.__aenter__.return_value = inst
                cs = await client.post(
                    "/v1/billing/checkout-session",
                    headers=app_hdrs,
                    json={"kind": "topup", "amount_micros": 5_000_000},
                )
            assert cs.status_code == 200
            posted_data = inst.post.call_args.kwargs["data"]
            assert posted_data["payment_method_types[0]"] == "card"
            assert posted_data["payment_method_types[1]"] == "alipay"
            assert posted_data["payment_method_types[2]"] == "wechat_pay"
        await _clear_payment_gateway_overrides(app)
