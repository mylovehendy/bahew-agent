"""Phase 2 hardening integration tests: Billing/Stripe webhook, WS ticket, OIDC JWKS, Email sender."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid

from asgi_lifespan import LifespanManager
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
import httpx
import jwt
import pytest
from sqlalchemy import text
from starlette.testclient import TestClient

from saas_agent.agent_runtime.plugins import TokenUsageTotals
from saas_agent.api_gateway.auth import clear_oidc_jwks_cache
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError
from saas_agent.domain.models import RunStatus
from saas_agent.infra.email import create_email_sender
from saas_agent.main import create_app


def _sign_stripe_payload(body: bytes, secret: str, ts: int | None = None) -> str:
    timestamp = int(time.time()) if ts is None else ts
    signed = f"{timestamp}.".encode("utf-8") + body
    sig = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={sig}"


@pytest.mark.asyncio
async def test_billing_verified_payment_guard_stripe_webhook_and_live_wallet_deduction(
    test_settings: Settings,
) -> None:
    """Verify paid subscription/topup guard, Stripe HMAC webhook idempotency, and Live Run deduction."""
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None
    strict_settings = test_settings.model_copy(
        update={
            "billing_require_verified_payment": True,
            "stripe_webhook_secret": "whsec_test_stripe_secret_2026",
        }
    )
    app = create_app(strict_settings)
    async with LifespanManager(app):
        await app.state.redis_manager.client.flushdb()
        async with app.state.db_manager.engine.begin() as conn:
            await conn.execute(
                text("TRUNCATE TABLE refresh_tokens, apps, platform_users, plans CASCADE")
            )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Platform-Admin-Key": strict_settings.platform_admin_api_key or ""},
        ) as client:
            app_data = (
                await client.post("/v1/apps", json={"slug": "stripe-app", "name": "Stripe App"})
            ).json()
            app_headers = {"Authorization": f"Bearer {app_data['access_token']}"}

            # Free tier remains self-serve
            free_sub = await client.post(
                "/v1/billing/subscription",
                headers=app_headers,
                json={"plan_slug": "free", "enforce_balance": True},
            )
            assert free_sub.status_code == 200

            # Direct paid plan upgrade without X-Platform-Admin-Key is blocked with 402
            paid_blocked = await client.post(
                "/v1/billing/subscription",
                headers={**app_headers, "X-Platform-Admin-Key": ""},
                json={"plan_slug": "pro", "enforce_balance": True},
            )
            assert paid_blocked.status_code == 402

            # Direct wallet topup without X-Platform-Admin-Key is blocked with 403
            topup_blocked = await client.post(
                "/v1/billing/wallet/topup",
                headers={**app_headers, "X-Platform-Admin-Key": ""},
                json={"amount_micros": 1_000_000},
            )
            assert topup_blocked.status_code == 403

            # Checkout session creation succeeds in dev/test mode
            cs = await client.post(
                "/v1/billing/checkout-session",
                headers={**app_headers, "X-Platform-Admin-Key": ""},
                json={"kind": "subscription", "plan_slug": "pro", "enforce_balance": True},
            )
            assert cs.status_code == 200
            cs_data = cs.json()
            assert cs_data["mode"] == "test"
            assert cs_data["amount_cents"] == 4900
            assert cs_data["metadata"]["plan_slug"] == "pro"

            # Stripe webhook rejects invalid signature
            evt_payload = {
                "id": "evt_sub_pro_001",
                "type": "checkout.session.completed",
                "data": {
                    "object": {
                        "id": cs_data["session_id"],
                        "metadata": cs_data["metadata"],
                    }
                },
            }
            raw_body = json.dumps(evt_payload).encode("utf-8")
            bad_wh = await client.post(
                "/v1/billing/webhooks/stripe",
                content=raw_body,
                headers={"Stripe-Signature": "t=1700000000,v1=deadbeef"},
            )
            assert bad_wh.status_code == 401

            # Valid Stripe webhook activates pro plan and grants $49 plan + $10 bonus = $59 credits
            valid_sig = _sign_stripe_payload(raw_body, strict_settings.stripe_webhook_secret or "")
            ok_wh = await client.post(
                "/v1/billing/webhooks/stripe",
                content=raw_body,
                headers={"Stripe-Signature": valid_sig},
            )
            assert ok_wh.status_code == 200
            assert ok_wh.json()["status"] == "processed"

            wallet_before = (await client.get("/v1/billing/wallet", headers=app_headers)).json()
            assert wallet_before["balance_micros"] == 59_000_000  # 0 free + 49M pro price + 10M bonus

            # Duplicate webhook delivery is idempotent (must not double-grant)
            dup_wh = await client.post(
                "/v1/billing/webhooks/stripe",
                content=raw_body,
                headers={"Stripe-Signature": valid_sig},
            )
            assert dup_wh.status_code == 200
            assert dup_wh.json()["status"] == "duplicate_ignored"
            wallet_dup = (await client.get("/v1/billing/wallet", headers=app_headers)).json()
            assert wallet_dup["balance_micros"] == 59_000_000

            # Live BIDI Run completion also deducts wallet credits atomically
            agent = (
                await client.post(
                    "/v1/agents",
                    headers=app_headers,
                    json={"slug": "live-bill-bot", "name": "Live Bill Bot", "model_provider": "mock"},
                )
            ).json()
            conv = (
                await client.post(
                    "/v1/conversations",
                    headers=app_headers,
                    json={"agent_id": agent["id"]},
                )
            ).json()
            coordinator = app.state.coordinator
            live_run, agent_model, binding, _, _ = await coordinator.open_live_run(
                app_id=uuid.UUID(app_data["app_id"]),
                user_id=uuid.UUID(app_data["default_user_id"]),
                conversation_id=uuid.UUID(conv["id"]),
                live_id="live-bill-01",
            )
            await coordinator.finalize_live_run(
                app_id=uuid.UUID(app_data["app_id"]),
                user_id=uuid.UUID(app_data["default_user_id"]),
                conversation_id=uuid.UUID(conv["id"]),
                run_id=live_run.id,
                agent_model=agent_model,
                session_binding=binding,
                usage_totals=TokenUsageTotals(
                    prompt_tokens=1000, completion_tokens=500, total_tokens=1500, model_calls=1
                ),
                last_seq=1,
                final_status=RunStatus.COMPLETED.value,
            )
            wallet_after = (await client.get("/v1/billing/wallet", headers=app_headers)).json()
            assert wallet_after["balance_micros"] < wallet_dup["balance_micros"]


def test_websocket_one_time_ticket_and_subprotocol_auth(test_settings: Settings) -> None:
    """Verify `/v1/auth/ws-ticket` single-use ticket via query param and Sec-WebSocket-Protocol."""
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None
    app = create_app(test_settings)
    with TestClient(
        app,
        headers={"X-Platform-Admin-Key": test_settings.platform_admin_api_key or ""},
    ) as sync_client:
        t = sync_client.post(
            "/v1/apps",
            json={"slug": "ws-ticket-app", "name": "WS Ticket App"},
        ).json()
        headers = {"Authorization": f"Bearer {t['access_token']}"}
        agent = sync_client.post(
            "/v1/agents",
            headers=headers,
            json={"slug": "ws-t-agent", "name": "WS T Agent"},
        ).json()
        conv = sync_client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"]},
        ).json()

        # Issue single-use ticket #1 -> connect via ?ticket= -> works once, second use rejected
        t1 = sync_client.post("/v1/auth/ws-ticket", headers=headers)
        assert t1.status_code == 200
        ticket1 = t1.json()["ticket"]
        assert ticket1.startswith("wst_")

        with sync_client.websocket_connect(
            f"/v1/ws/conversations/{conv['id']}?ticket={ticket1}"
        ) as ws:
            ws.send_json({"action": "start_run", "message": "Hello via WS ticket"})
            msg = ws.receive_json()
            assert msg["type"] == "run_created"

        with pytest.raises(Exception):
            with sync_client.websocket_connect(
                f"/v1/ws/conversations/{conv['id']}?ticket={ticket1}"
            ):
                pass

        # Issue ticket #2 -> connect via Sec-WebSocket-Protocol: ticket.<wst>
        t2 = sync_client.post("/v1/auth/ws-ticket", headers=headers).json()["ticket"]
        with sync_client.websocket_connect(
            f"/v1/ws/conversations/{conv['id']}",
            subprotocols=[f"ticket.{t2}"],
        ) as ws2:
            assert ws2.accepted_subprotocol == f"ticket.{t2}"
            ws2.send_json({"action": "start_run", "message": "Hello via subprotocol ticket"})
            msg2 = ws2.receive_json()
            assert msg2["type"] == "run_created"


@pytest.mark.asyncio
async def test_oidc_jwks_verification_per_app_and_global_isolation(
    app_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify OIDC RS256 JWKS verification, auto-provisioning, and cross-app isolation."""
    clear_oidc_jwks_cache()
    app, client = app_client

    private_key_a = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk_a = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key_a.public_key()))
    jwk_a["kid"] = "key-app-a"
    jwk_a["use"] = "sig"
    jwk_a["alg"] = "RS256"

    private_key_b = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk_b = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key_b.public_key()))
    jwk_b["kid"] = "key-app-b"
    jwk_b["use"] = "sig"
    jwk_b["alg"] = "RS256"

    jwks_map = {
        "https://idp-a.example.com/.well-known/jwks.json": {"keys": [jwk_a]},
        "https://idp-b.example.com/.well-known/jwks.json": {"keys": [jwk_b]},
    }

    async def _fake_fetch(jwks_url: str, *, settings: Settings, force_refresh: bool = False):
        del settings, force_refresh
        return jwt.PyJWKSet.from_dict(jwks_map[jwks_url])

    monkeypatch.setattr("saas_agent.api_gateway.auth._fetch_oidc_jwk_set", _fake_fetch)

    # Register developer and two isolated Apps with distinct OIDC IdPs
    dev = (
        await client.post(
            "/v1/platform/auth/register",
            json={
                "email": "oidc-dev@example.com",
                "password": "DevPassword!123",
                "display_name": "OIDC Dev",
            },
        )
    ).json()
    dh = {"Authorization": f"Bearer {dev['access_token']}"}
    app_a = (
        await client.post("/v1/apps", headers=dh, json={"slug": "oidc-app-a", "name": "OIDC A"})
    ).json()
    app_b = (
        await client.post("/v1/apps", headers=dh, json={"slug": "oidc-app-b", "name": "OIDC B"})
    ).json()

    await client.patch(
        f"/v1/apps/{app_a['app_id']}",
        headers=dh,
        json={
            "settings": {
                "oidc": {
                    "jwks_url": "https://idp-a.example.com/.well-known/jwks.json",
                    "issuer": "https://idp-a.example.com/",
                    "audience": "api-app-a",
                }
            }
        },
    )
    await client.patch(
        f"/v1/apps/{app_b['app_id']}",
        headers=dh,
        json={
            "settings": {
                "oidc": {
                    "jwks_url": "https://idp-b.example.com/.well-known/jwks.json",
                    "issuer": "https://idp-b.example.com/",
                    "audience": "api-app-b",
                }
            }
        },
    )

    now = int(time.time())
    token_a = jwt.encode(
        {
            "sub": "oidc-alice-001",
            "iss": "https://idp-a.example.com/",
            "aud": "api-app-a",
            "name": "OIDC Alice",
            "email": "alice@example.com",
            "iat": now,
            "exp": now + 600,
        },
        private_key_a,
        algorithm="RS256",
        headers={"kid": "key-app-a"},
    )

    # App A token authenticates & auto-provisions User inside App A
    me_a = await client.get(
        "/v1/users/me",
        headers={"Authorization": f"Bearer {token_a}", "X-App-Slug": "oidc-app-a"},
    )
    assert me_a.status_code == 200
    assert me_a.json()["app_id"] == app_a["app_id"]
    assert me_a.json()["external_sub"] == "oidc-alice-001"
    assert me_a.json()["auth_type"] == "oidc"

    # Cross-app isolation: App A's OIDC token MUST be rejected when targeting App B
    cross_b = await client.get(
        "/v1/users/me",
        headers={"Authorization": f"Bearer {token_a}", "X-App-Slug": "oidc-app-b"},
    )
    assert cross_b.status_code == 401

    # Global OIDC setting works via signed `app_id` claim without X-App-Slug
    app.state.settings.oidc_jwks_url = "https://idp-a.example.com/.well-known/jwks.json"
    app.state.settings.oidc_issuer = "https://idp-a.example.com/"
    app.state.settings.oidc_audience = "global-api"
    global_token = jwt.encode(
        {
            "sub": "oidc-global-bob",
            "iss": "https://idp-a.example.com/",
            "aud": "global-api",
            "app_id": app_a["app_id"],
            "iat": now,
            "exp": now + 600,
        },
        private_key_a,
        algorithm="RS256",
        headers={"kid": "key-app-a"},
    )
    me_global = await client.get(
        "/v1/users/me",
        headers={"Authorization": f"Bearer {global_token}"},
    )
    assert me_global.status_code == 200
    assert me_global.json()["external_sub"] == "oidc-global-bob"


@pytest.mark.asyncio
async def test_platform_email_sender_webhook_dispatch_and_fail_loud(
    app_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify EmailSender factory fail-loud and webhook delivery on register & password reset."""
    app, client = app_client

    with pytest.raises(DomainError):
        create_email_sender(app.state.settings.model_copy(update={"email_backend": "unknown"}))
    with pytest.raises(DomainError):
        create_email_sender(app.state.settings.model_copy(update={"email_backend": "smtp", "smtp_host": None}))

    sent_emails: list[dict] = []

    class _RecordingEmailSender:
        async def send_verification_email(self, **kwargs) -> None:
            sent_emails.append({"kind": "verify", **kwargs})

        async def send_password_reset_email(self, **kwargs) -> None:
            sent_emails.append({"kind": "reset", **kwargs})

    app.state.email_sender = _RecordingEmailSender()

    reg = await client.post(
        "/v1/platform/auth/register",
        json={
            "email": "mail-dev@example.com",
            "password": "DevPassword!123",
            "display_name": "Mail Dev",
        },
    )
    assert reg.status_code == 201
    reset_req = await client.post(
        "/v1/platform/auth/password-reset/request",
        json={"email": "mail-dev@example.com"},
    )
    assert reset_req.status_code == 202

    assert [e["kind"] for e in sent_emails] == ["verify", "reset"]
    assert sent_emails[0]["to_email"] == "mail-dev@example.com"
    assert sent_emails[0]["token"] == reg.json()["verification_token"]
    assert sent_emails[1]["token"] == reset_req.json()["reset_token"]


@pytest.mark.asyncio
async def test_saas_billing_role_boundaries_and_superadmin_platform_endpoints(
    test_settings: Settings,
) -> None:
    """Verify developer vs superadmin wallet/plan/quota boundaries under strict billing."""
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None
    strict_settings = test_settings.model_copy(
        update={
            "billing_require_verified_payment": True,
            "stripe_webhook_secret": "whsec_test_boundary_2026",
            "platform_superadmin_email": "root-billing@example.com",
            "platform_superadmin_password": "RootPassword!123",
        }
    )
    app = create_app(strict_settings)
    async with LifespanManager(app):
        await app.state.redis_manager.client.flushdb()
        async with app.state.db_manager.engine.begin() as conn:
            await conn.execute(
                text("TRUNCATE TABLE refresh_tokens, apps, platform_users, plans CASCADE")
            )
        # Re-bootstrap superadmin after truncating platform_users
        from saas_agent.main import ensure_platform_superadmin
        await ensure_platform_superadmin(app.state.db_manager, strict_settings)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            # Register regular developer
            dev = (
                await client.post(
                    "/v1/platform/auth/register",
                    json={
                        "email": "dev-boundary@example.com",
                        "password": "DevPassword!123",
                        "display_name": "Dev Boundary",
                    },
                )
            ).json()
            dev_hdrs = {"Authorization": f"Bearer {dev['access_token']}"}

            # Login as bootstrapped superadmin (no X-Platform-Admin-Key header)
            sup = (
                await client.post(
                    "/v1/platform/auth/login",
                    json={
                        "email": "root-billing@example.com",
                        "password": "RootPassword!123",
                    },
                )
            ).json()
            sup_hdrs = {"Authorization": f"Bearer {sup['access_token']}"}

            # Self-serve app creation caps initial quotas and initializes enforce_balance=True wallet
            app_resp = await client.post(
                "/v1/apps",
                headers=dev_hdrs,
                json={
                    "slug": "dev-strict-app",
                    "name": "Dev Strict App",
                    "rpm_limit": 99999,
                    "tpm_limit": 99999999,
                    "max_concurrent_runs": 500,
                },
            )
            assert app_resp.status_code == 201, app_resp.text
            app_data = app_resp.json()
            app_id = app_data["app_id"]
            app_hdrs = {"Authorization": f"Bearer {app_data['access_token']}"}

            app_detail = (await client.get(f"/v1/apps/{app_id}", headers=dev_hdrs)).json()
            assert app_detail["rpm_limit"] == 120
            assert app_detail["tpm_limit"] == 200_000
            assert app_detail["max_concurrent_runs"] == 10

            # Developer shared wallet starts with $1.00 (1,000,000 micros) trial credit and enforce_balance=True
            wallet = (await client.get("/v1/billing/wallet", headers=app_hdrs)).json()
            assert wallet["wallet_scope"] == "developer"
            assert wallet["balance_micros"] == 1_000_000
            assert wallet["paid_balance_micros"] == 0
            assert wallet["trial_balance_micros"] == 1_000_000
            assert wallet["is_trial_restricted"] is True
            assert wallet["enforce_balance"] is True
            assert wallet["verified_payment_required"] is True

            # Regular developer cannot disable enforce_balance via PATCH /v1/billing/wallet
            assert (
                await client.patch(
                    "/v1/billing/wallet",
                    headers=app_hdrs,
                    json={"enforce_balance": False},
                )
            ).status_code == 403

            # Regular developer cannot stack free plan credits on top of the $1.00 trial grant or disable enforce_balance
            sub1 = await client.post(
                "/v1/billing/subscription",
                headers=app_hdrs,
                json={"plan_slug": "free", "enforce_balance": False},
            )
            assert sub1.status_code == 200
            w1 = (await client.get("/v1/billing/wallet", headers=app_hdrs)).json()
            assert w1["balance_micros"] == 1_000_000
            assert w1["enforce_balance"] is True
            assert w1["is_trial_restricted"] is True

            sub2 = await client.post(
                "/v1/billing/subscription",
                headers=app_hdrs,
                json={"plan_slug": "free", "enforce_balance": False},
            )
            assert sub2.status_code == 200
            w2 = (await client.get("/v1/billing/wallet", headers=app_hdrs)).json()
            assert w2["balance_micros"] == 1_000_000
            assert w2["enforce_balance"] is True

            # Regular developer cannot modify platform-reserved quota fields or invalid media settings
            assert (
                await client.patch(
                    f"/v1/apps/{app_id}",
                    headers=dev_hdrs,
                    json={"settings": {"storage_quota_bytes": 99999999999}},
                )
            ).status_code == 403
            assert (
                await client.patch(
                    f"/v1/apps/{app_id}",
                    headers=dev_hdrs,
                    json={"settings": {"credit_deduction_scope": "invalid"}},
                )
            ).status_code == 400
            ok_policy = await client.patch(
                f"/v1/apps/{app_id}",
                headers=dev_hdrs,
                json={"settings": {"credit_deduction_scope": "APP", "default_user_signup_credits": 50}},
            )
            assert ok_policy.status_code == 200
            assert ok_policy.json()["settings"]["credit_deduction_scope"] == "app"
            assert ok_policy.json()["settings"]["default_user_signup_credits"] == 50

            # Regular developer is denied on /v1/platform/apps/{id}/* endpoints
            assert (
                await client.post(
                    f"/v1/platform/apps/{app_id}/wallet/topup",
                    headers=dev_hdrs,
                    json={"amount_micros": 1_000_000},
                )
            ).status_code in (401, 403)
            assert (
                await client.patch(
                    f"/v1/platform/apps/{app_id}/wallet",
                    headers=dev_hdrs,
                    json={"enforce_balance": False},
                )
            ).status_code in (401, 403)
            assert (
                await client.post(
                    f"/v1/platform/apps/{app_id}/subscription",
                    headers=dev_hdrs,
                    json={"plan_slug": "pro"},
                )
            ).status_code in (401, 403)

            # Superadmin JWT (without X-Platform-Admin-Key) can top up, toggle enforce, and switch plan
            sup_topup = await client.post(
                f"/v1/platform/apps/{app_id}/wallet/topup",
                headers=sup_hdrs,
                json={"amount_micros": 10_000_000, "description": "Offline wire"},
            )
            assert sup_topup.status_code == 200
            assert sup_topup.json()["balance_micros"] == 11_000_000
            assert sup_topup.json()["has_paid_topup"] is True
            assert sup_topup.json()["is_trial_restricted"] is False

            sup_toggle = await client.patch(
                f"/v1/platform/apps/{app_id}/wallet",
                headers=sup_hdrs,
                json={"enforce_balance": False},
            )
            assert sup_toggle.status_code == 200
            assert sup_toggle.json()["enforce_balance"] is False

            sup_sub = await client.post(
                f"/v1/platform/apps/{app_id}/subscription",
                headers=sup_hdrs,
                json={"plan_slug": "pro", "enforce_balance": True},
            )
            assert sup_sub.status_code == 200
            assert sup_sub.json()["plan"]["slug"] == "pro"
            w_final = (await client.get("/v1/billing/wallet", headers=app_hdrs)).json()
            assert w_final["balance_micros"] == 70_000_000  # 1M trial + 10M topup + 49M pro price + 10M bonus
            assert w_final["enforce_balance"] is True
