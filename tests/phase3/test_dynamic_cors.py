"""Regression tests for dynamic two-tier CORS (global env + per-App runtime whitelist)."""

from __future__ import annotations

import asyncio
import uuid

from asgi_lifespan import LifespanManager
import httpx
import pytest

from saas_agent.api_gateway.cors import (
    DynamicCorsManager,
    MAX_APP_CORS_ORIGINS,
    is_localhost_origin,
    normalize_cors_origin,
    validate_app_cors_allow_localhost,
    validate_app_cors_origins,
)
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError
from saas_agent.main import create_app


def test_cors_origin_normalization_and_validation() -> None:
    """Verify canonical origin parsing and strict rejection of wildcards/paths/bad schemes."""
    assert normalize_cors_origin("https://App.Example.com/") == "https://app.example.com"
    assert normalize_cors_origin("https://app.example.com:443") == "https://app.example.com"
    assert normalize_cors_origin("http://localhost:80") == "http://localhost"
    assert normalize_cors_origin("http://localhost:5173/") == "http://localhost:5173"
    assert normalize_cors_origin("http://[::1]:4173/") == "http://[::1]:4173"
    assert normalize_cors_origin("*", allow_wildcard=True) == "*"

    assert is_localhost_origin("http://localhost:5173") is True
    assert is_localhost_origin("http://127.0.0.1:3000") is True
    assert is_localhost_origin("http://[::1]:4173") is True
    assert is_localhost_origin("http://localhost.evil.com") is False
    assert is_localhost_origin("https://example.com") is False

    for bad in (
        "",
        "   ",
        "*",
        "https://*.example.com",
        "ftp://example.com",
        "example.com",
        "https://example.com/path",
        "https://example.com?foo=bar",
        "https://example.com#hash",
        "https://user:pass@example.com",
        "https://example.com:99999",
        "https://example.com:abc",
        "https://example.com\r\nX-Injected: 1",
    ):
        with pytest.raises(DomainError):
            normalize_cors_origin(bad, allow_wildcard=False)

    assert validate_app_cors_origins(
        ["https://a.example.com/", "https://A.example.com:443", "http://localhost:5173"]
    ) == ["https://a.example.com", "http://localhost:5173"]

    with pytest.raises(DomainError):
        validate_app_cors_origins("https://a.example.com")  # type: ignore[arg-type]

    with pytest.raises(DomainError):
        validate_app_cors_origins(
            [f"https://s{i}.example.com" for i in range(MAX_APP_CORS_ORIGINS + 1)]
        )

    assert validate_app_cors_allow_localhost(True) is True
    assert validate_app_cors_allow_localhost(False) is False
    with pytest.raises(DomainError):
        validate_app_cors_allow_localhost("true")  # type: ignore[arg-type]


async def _register_dev_and_app(
    client: httpx.AsyncClient,
    *,
    email: str,
    slug: str,
) -> tuple[dict[str, str], dict]:
    reg = await client.post(
        "/v1/platform/auth/register",
        json={"email": email, "password": "StrongPassword!2026", "display_name": slug},
    )
    assert reg.status_code == 201, reg.text
    dev_token = reg.json()["access_token"]
    dev_headers = {"Authorization": f"Bearer {dev_token}"}
    app_resp = await client.post(
        "/v1/apps",
        headers=dev_headers,
        json={"slug": slug, "name": slug},
    )
    assert app_resp.status_code == 201, app_resp.text
    return dev_headers, app_resp.json()


@pytest.mark.asyncio
async def test_dynamic_per_app_cors_isolation_localhost_and_platform_guard(
    test_settings: Settings,
) -> None:
    """Verify live per-App CORS reload, strict App & platform isolation, headers, 401, and revocation."""
    global_origin = "https://global-admin.example.com"
    origin_a = "https://frontend-a.example.com"
    local_vite = "http://localhost:5173"
    local_127 = "http://127.0.0.1:3000"
    local_ipv6 = "http://[::1]:4173"
    evil_localhost = "http://localhost.evil.com"

    cfg = test_settings.model_copy(
        update={
            "cors_allow_origins": [global_origin],
            "enable_background_workers": False,
        }
    )
    app = create_app(cfg)
    async with LifespanManager(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            tag = uuid.uuid4().hex[:6]
            dev_a_headers, boot_a = await _register_dev_and_app(
                client, email=f"cors-a-{tag}@example.com", slug=f"cors-app-a-{tag}"
            )
            _dev_b_headers, boot_b = await _register_dev_and_app(
                client, email=f"cors-b-{tag}@example.com", slug=f"cors-app-b-{tag}"
            )
            app_a_id = boot_a["app_id"]
            runtime_a_headers = {"X-API-Key": boot_a["api_key"]}
            runtime_b_headers = {"X-API-Key": boot_b["api_key"]}

            # 1. Invalid CORS settings are rejected cleanly on PATCH
            bad_patch = await client.patch(
                f"/v1/apps/{app_a_id}",
                headers=dev_a_headers,
                json={"settings": {"cors_allow_origins": ["*"]}},
            )
            assert bad_patch.status_code == 400

            bad_bool = await client.patch(
                f"/v1/apps/{app_a_id}",
                headers=dev_a_headers,
                json={"settings": {"cors_allow_localhost": "yes"}},
            )
            assert bad_bool.status_code == 400

            # 2. Before configuring, origin_a is rejected on preflight
            pre_before = await client.options(
                "/v1/conversations",
                headers={
                    "Origin": origin_a,
                    "Access-Control-Request-Method": "POST",
                },
            )
            assert pre_before.status_code == 400
            assert "access-control-allow-origin" not in pre_before.headers

            # 3. Configure per-App origin_a + cors_allow_localhost=True (no restart)
            patch_ok = await client.patch(
                f"/v1/apps/{app_a_id}",
                headers=dev_a_headers,
                json={
                    "settings": {
                        "cors_allow_origins": [f"{origin_a}/"],
                        "cors_allow_localhost": True,
                    }
                },
            )
            assert patch_ok.status_code == 200, patch_ok.text
            assert patch_ok.json()["settings"]["cors_allow_origins"] == [origin_a]
            assert patch_ok.json()["settings"]["cors_allow_localhost"] is True

            # 4. Preflight echoes requested headers (Authorization, Idempotency-Key, Last-Event-ID, Content-Type)
            req_headers = "Authorization, Idempotency-Key, Last-Event-ID, Content-Type"
            preflight_a = await client.options(
                f"/v1/conversations/{uuid.uuid4()}/runs",
                headers={
                    "Origin": origin_a,
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": req_headers,
                },
            )
            assert preflight_a.status_code == 200
            assert preflight_a.headers.get("access-control-allow-origin") == origin_a
            assert preflight_a.headers.get("access-control-allow-credentials") == "true"
            assert preflight_a.headers.get("access-control-allow-headers") == req_headers
            assert "Origin" in (preflight_a.headers.get("vary") or "")

            # 5. Actual authenticated request for App A gets ACAO + Expose-Headers
            actual_a = await client.get(
                "/v1/users/me",
                headers={**runtime_a_headers, "Origin": origin_a},
            )
            assert actual_a.status_code == 200
            assert actual_a.headers.get("access-control-allow-origin") == origin_a
            assert actual_a.headers.get("access-control-allow-credentials") == "true"
            expose = actual_a.headers.get("access-control-expose-headers") or ""
            for h in ("X-Run-Id", "X-Conversation-Id", "X-Request-Id"):
                assert h in expose
            assert "Origin" in (actual_a.headers.get("vary") or "")

            # 6. Cross-App strict isolation: App B MUST NOT accept App A's origin or localhost
            actual_b_origin_a = await client.get(
                "/v1/users/me",
                headers={**runtime_b_headers, "Origin": origin_a},
            )
            assert actual_b_origin_a.status_code == 200
            assert "access-control-allow-origin" not in actual_b_origin_a.headers

            actual_b_local = await client.get(
                "/v1/users/me",
                headers={**runtime_b_headers, "Origin": local_vite},
            )
            assert actual_b_local.status_code == 200
            assert "access-control-allow-origin" not in actual_b_local.headers

            # 7. Localhost toggle works for App A across localhost, 127.0.0.1, [::1], rejects spoof
            for dev_origin in (local_vite, local_127, local_ipv6):
                pf = await client.options(
                    "/v1/conversations",
                    headers={
                        "Origin": dev_origin,
                        "Access-Control-Request-Method": "GET",
                    },
                )
                assert pf.status_code == 200
                assert pf.headers.get("access-control-allow-origin") == dev_origin
                act = await client.get(
                    "/v1/users/me",
                    headers={**runtime_a_headers, "Origin": dev_origin},
                )
                assert act.status_code == 200
                assert act.headers.get("access-control-allow-origin") == dev_origin

            pf_evil = await client.options(
                "/v1/conversations",
                headers={
                    "Origin": evil_localhost,
                    "Access-Control-Request-Method": "GET",
                },
            )
            assert pf_evil.status_code == 400
            assert "access-control-allow-origin" not in pf_evil.headers

            # 8. Platform control plane strictly rejects per-App origin, allows global env origin
            pf_platform_app = await client.options(
                "/v1/platform/auth/login",
                headers={
                    "Origin": origin_a,
                    "Access-Control-Request-Method": "POST",
                },
            )
            assert pf_platform_app.status_code == 400
            assert "access-control-allow-origin" not in pf_platform_app.headers

            list_apps_app_origin = await client.get(
                "/v1/apps",
                headers={**dev_a_headers, "Origin": origin_a},
            )
            assert list_apps_app_origin.status_code == 200
            assert "access-control-allow-origin" not in list_apps_app_origin.headers

            pf_platform_global = await client.options(
                "/v1/platform/auth/login",
                headers={
                    "Origin": global_origin,
                    "Access-Control-Request-Method": "POST",
                },
            )
            assert pf_platform_global.status_code == 200
            assert pf_platform_global.headers.get("access-control-allow-origin") == global_origin

            list_apps_global = await client.get(
                "/v1/apps",
                headers={**dev_a_headers, "Origin": global_origin},
            )
            assert list_apps_global.status_code == 200
            assert list_apps_global.headers.get("access-control-allow-origin") == global_origin

            # 9. 401 unauthorized response on runtime path still returns ACAO for allowed origin
            unauth_resp = await client.get(
                "/v1/conversations",
                headers={"Authorization": "Bearer invalid-token", "Origin": origin_a},
            )
            assert unauth_resp.status_code == 401
            assert unauth_resp.headers.get("access-control-allow-origin") == origin_a

            # 10. Multi-replica Redis Pub/Sub reload sync
            sibling = DynamicCorsManager(cfg)
            sibling.bind_runtime(
                db_manager=app.state.db_manager,
                redis_manager=app.state.redis_manager,
            )
            await sibling.reload_from_db()
            sibling.start_reload_listener()
            try:
                await asyncio.sleep(0.1)
                origin_a_v2 = "https://frontend-a-v2.example.com"
                patch_v2 = await client.patch(
                    f"/v1/apps/{app_a_id}",
                    headers=dev_a_headers,
                    json={
                        "settings": {
                            "cors_allow_origins": [origin_a, origin_a_v2],
                            "cors_allow_localhost": False,
                        }
                    },
                )
                assert patch_v2.status_code == 200
                for _ in range(25):
                    if sibling.evaluate_preflight(origin_a_v2, "/v1/users/me").allowed:
                        break
                    await asyncio.sleep(0.05)
                assert sibling.evaluate_preflight(origin_a_v2, "/v1/users/me").allowed is True
                assert sibling.evaluate_preflight(local_vite, "/v1/users/me").allowed is False

                # 11. Suspension immediately revokes CORS origin
                suspend = await client.patch(
                    f"/v1/apps/{app_a_id}",
                    headers=dev_a_headers,
                    json={"status": "suspended"},
                )
                assert suspend.status_code == 200
                pf_suspended = await client.options(
                    "/v1/users/me",
                    headers={
                        "Origin": origin_a_v2,
                        "Access-Control-Request-Method": "GET",
                    },
                )
                assert pf_suspended.status_code == 400
                assert "access-control-allow-origin" not in pf_suspended.headers

                # Re-activate and verify delete also revokes CORS
                reactivate = await client.patch(
                    f"/v1/apps/{app_a_id}",
                    headers=dev_a_headers,
                    json={"status": "active"},
                )
                assert reactivate.status_code == 200
                assert (
                    await client.options(
                        "/v1/users/me",
                        headers={
                            "Origin": origin_a_v2,
                            "Access-Control-Request-Method": "GET",
                        },
                    )
                ).status_code == 200

                deleted = await client.delete(f"/v1/apps/{app_a_id}", headers=dev_a_headers)
                assert deleted.status_code == 204
                pf_deleted = await client.options(
                    "/v1/users/me",
                    headers={
                        "Origin": origin_a_v2,
                        "Access-Control-Request-Method": "GET",
                    },
                )
                assert pf_deleted.status_code == 400
            finally:
                await sibling.stop_reload_listener()


@pytest.mark.asyncio
async def test_superadmin_global_cors_override_wildcard_reset_and_rbac(
    test_settings: Settings,
) -> None:
    """Verify superadmin global CORS API overrides .env, supports localhost/wildcard, syncs via Redis, and resets."""
    env_origin = "https://env-baseline.example.com"
    override_origin = "https://override-global.example.com"
    admin_key = "superadmin-cors-test-key-2026"

    cfg = test_settings.model_copy(
        update={
            "cors_allow_origins": [env_origin],
            "platform_admin_api_key": admin_key,
            "enable_background_workers": False,
        }
    )
    app = create_app(cfg)
    async with LifespanManager(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            tag = uuid.uuid4().hex[:6]
            dev_headers, _ = await _register_dev_and_app(
                client, email=f"dev-global-cors-{tag}@example.com", slug=f"dev-gcors-{tag}"
            )
            admin_headers = {"X-Platform-Admin-Key": admin_key}

            # 1. Regular developer is blocked on GET/PUT/DELETE /v1/platform/admin/cors
            for method in ("GET", "PUT", "DELETE"):
                kwargs = {"json": {"origins": ["https://evil.example.com"]}} if method == "PUT" else {}
                resp = await client.request(
                    method,
                    "/v1/platform/admin/cors",
                    headers=dev_headers,
                    **kwargs,
                )
                assert resp.status_code in (401, 403), f"{method} returned {resp.status_code}"

            # 2. Initial state comes from .env baseline
            initial = await client.get("/v1/platform/admin/cors", headers=admin_headers)
            assert initial.status_code == 200, initial.text
            init_data = initial.json()
            assert init_data["source"] == "env"
            assert init_data["env_origins"] == [env_origin]
            assert init_data["origins"] == [env_origin]
            assert init_data["allow_localhost"] is False
            assert init_data["allow_credentials"] is True

            # 3. Sibling replica subscribes to Redis reload channel
            sibling = DynamicCorsManager(cfg)
            sibling.bind_runtime(
                db_manager=app.state.db_manager,
                redis_manager=app.state.redis_manager,
            )
            await sibling.reload_from_db()
            sibling.start_reload_listener()
            try:
                await asyncio.sleep(0.1)
                updated = await client.put(
                    "/v1/platform/admin/cors",
                    headers=admin_headers,
                    json={
                        "origins": [f"{override_origin}/", override_origin],
                        "allow_localhost": True,
                    },
                )
                assert updated.status_code == 200, updated.text
                upd_data = updated.json()
                assert upd_data["source"] == "database"
                assert upd_data["origins"] == [override_origin]
                assert upd_data["allow_localhost"] is True
                assert upd_data["env_origins"] == [env_origin]
                assert upd_data["allow_credentials"] is True

                # Override applies to BOTH platform control-plane AND runtime endpoints
                for test_origin in (override_origin, "http://localhost:5173"):
                    pf_plat = await client.options(
                        "/v1/platform/auth/login",
                        headers={
                            "Origin": test_origin,
                            "Access-Control-Request-Method": "POST",
                        },
                    )
                    assert pf_plat.status_code == 200
                    assert pf_plat.headers.get("access-control-allow-origin") == test_origin
                    assert pf_plat.headers.get("access-control-allow-credentials") == "true"

                # Env origin no longer in active override list is rejected
                pf_old_env = await client.options(
                    "/v1/platform/auth/login",
                    headers={
                        "Origin": env_origin,
                        "Access-Control-Request-Method": "POST",
                    },
                )
                assert pf_old_env.status_code == 400

                # Sibling picks up Redis broadcast
                for _ in range(25):
                    if sibling.evaluate_preflight(override_origin, "/v1/platform/auth/login").allowed:
                        break
                    await asyncio.sleep(0.05)
                assert sibling.evaluate_preflight(override_origin, "/v1/platform/auth/login").allowed is True
                assert sibling.evaluate_preflight("http://127.0.0.1:3000", "/v1/users/me").allowed is True

                # 4. Wildcard '*' disables allow_credentials per CORS spec
                wildcard = await client.put(
                    "/v1/platform/admin/cors",
                    headers=admin_headers,
                    json={"origins": ["*"], "allow_localhost": False},
                )
                assert wildcard.status_code == 200
                assert wildcard.json()["allow_credentials"] is False
                pf_wild = await client.options(
                    "/v1/platform/auth/login",
                    headers={
                        "Origin": "https://anywhere.example.com",
                        "Access-Control-Request-Method": "POST",
                    },
                )
                assert pf_wild.status_code == 200
                assert pf_wild.headers.get("access-control-allow-origin") == "*"
                assert "access-control-allow-credentials" not in pf_wild.headers

                # 5. DELETE resets back to .env baseline
                reverted = await client.delete("/v1/platform/admin/cors", headers=admin_headers)
                assert reverted.status_code == 200
                rev_data = reverted.json()
                assert rev_data["source"] == "env"
                assert rev_data["origins"] == [env_origin]
                assert rev_data["allow_localhost"] is False

                assert (
                    await client.options(
                        "/v1/platform/auth/login",
                        headers={
                            "Origin": env_origin,
                            "Access-Control-Request-Method": "POST",
                        },
                    )
                ).status_code == 200
                assert (
                    await client.options(
                        "/v1/platform/auth/login",
                        headers={
                            "Origin": override_origin,
                            "Access-Control-Request-Method": "POST",
                        },
                    )
                ).status_code == 400
            finally:
                await sibling.stop_reload_listener()
