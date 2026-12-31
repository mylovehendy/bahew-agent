"""Tests for DB-backed, Fernet-encrypted platform built-in gateway settings."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy import select, text

from saas_agent.agent_runtime.model_router import resolve_adk_model
from saas_agent.api_gateway.auth import (
    create_platform_access_token,
    hash_password,
)
from saas_agent.config import Settings
from saas_agent.domain.crypto import CredentialVault
from saas_agent.domain.models import (
    MediaGatewayBindingModel,
    PlatformGatewaySettingModel,
    PlatformUserModel,
    PlatformUserRole,
)
from saas_agent.infra.database import ALL_RLS_TABLES
from saas_agent.infra.platform_gateway_config import PlatformGatewayConfigService
from tests.conftest import TEST_PLATFORM_ADMIN_KEY

pytestmark = pytest.mark.asyncio


async def _seed_platform_user(app, *, role: str) -> tuple[uuid.UUID, str]:
    email = f"{role}-{uuid.uuid4().hex[:8]}@example.com"
    async with app.state.db_manager.session(system=True) as db_sess:
        pu = PlatformUserModel(
            email=email,
            password_hash=hash_password("StrongPass@2026!"),
            display_name=f"Test {role}",
            role=role,
            email_verified=True,
        )
        db_sess.add(pu)
        await db_sess.flush()
        token, _ = create_platform_access_token(
            platform_user_id=pu.id,
            email=pu.email,
            role=pu.role,
            settings=app.state.settings,
        )
        return pu.id, token


async def test_platform_gateway_authorization_matrix(app_client) -> None:
    app, client = app_client
    _, dev_token = await _seed_platform_user(app, role=PlatformUserRole.DEVELOPER.value)
    _, super_token = await _seed_platform_user(app, role=PlatformUserRole.SUPERADMIN.value)

    create_app_resp = await client.post(
        "/v1/apps",
        json={"slug": f"gw-auth-{uuid.uuid4().hex[:6]}", "name": "GW Auth App"},
    )
    assert create_app_resp.status_code == 201
    app_data = create_app_resp.json()
    app_api_key = app_data["api_key"]
    end_user_jwt = app_data["access_token"]

    # Unauthenticated -> 401
    resp_unauth = await client.get("/v1/platform/admin/gateways", headers={"X-Platform-Admin-Key": ""})
    assert resp_unauth.status_code in (401, 403)

    # Regular developer JWT -> 401/403
    resp_dev = await client.get(
        "/v1/platform/admin/gateways",
        headers={"Authorization": f"Bearer {dev_token}", "X-Platform-Admin-Key": ""},
    )
    assert resp_dev.status_code in (401, 403)

    # App API Key -> 401/403
    resp_app_key = await client.get(
        "/v1/platform/admin/gateways",
        headers={"X-API-Key": app_api_key, "X-Platform-Admin-Key": ""},
    )
    assert resp_app_key.status_code in (401, 403)

    # End-user Runtime JWT -> 401/403
    resp_user = await client.get(
        "/v1/platform/admin/gateways",
        headers={"Authorization": f"Bearer {end_user_jwt}", "X-Platform-Admin-Key": ""},
    )
    assert resp_user.status_code in (401, 403)

    # Superadmin Platform JWT -> 200
    resp_super = await client.get(
        "/v1/platform/admin/gateways",
        headers={"Authorization": f"Bearer {super_token}", "X-Platform-Admin-Key": ""},
    )
    assert resp_super.status_code == 200
    assert len(resp_super.json()["items"]) == 60

    # X-Platform-Admin-Key -> 200
    resp_key = await client.get(
        "/v1/platform/admin/gateways",
        headers={"X-Platform-Admin-Key": TEST_PLATFORM_ADMIN_KEY},
    )
    assert resp_key.status_code == 200


async def test_platform_gateway_rls_system_only_isolation(app_client) -> None:
    app, client = app_client
    assert "platform_gateway_settings" in ALL_RLS_TABLES

    create_app_resp = await client.post(
        "/v1/apps",
        json={"slug": f"gw-rls-{uuid.uuid4().hex[:6]}", "name": "GW RLS App"},
    )
    assert create_app_resp.status_code == 201
    app_id = uuid.UUID(create_app_resp.json()["app_id"])

    patch_resp = await client.patch(
        "/v1/platform/admin/gateways",
        json={"values": {"openai_api_key": "sk-platform-secret-rls-9999"}},
    )
    assert patch_resp.status_code == 200

    async with app.state.db_manager.session(system=True) as sys_sess:
        rel = (
            await sys_sess.execute(
                text(
                    "SELECT relrowsecurity, relforcerowsecurity "
                    "FROM pg_class WHERE relname = 'platform_gateway_settings'"
                )
            )
        ).one()
        assert rel[0] is True
        assert rel[1] is True

    # App-scoped session cannot see any rows
    async with app.state.db_manager.session(app_id=app_id) as app_sess:
        visible = (
            await app_sess.scalars(select(PlatformGatewaySettingModel))
        ).all()
        assert visible == []

    # App-scoped session cannot insert rows either (WITH CHECK fails)
    with pytest.raises(Exception):
        async with app.state.db_manager.session(app_id=app_id) as app_sess:
            app_sess.add(
                PlatformGatewaySettingModel(
                    setting_key="google_api_key",
                    category="llm",
                    is_secret=True,
                    encrypted_value="tampered",
                )
            )
            await app_sess.flush()


async def test_settings_ignores_env_vars_for_platform_gateways(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SAAS_AGENT_OPENAI_API_KEY", "sk-should-be-ignored-from-env")
    monkeypatch.setenv("SAAS_AGENT_DEFAULT_MODEL_PROVIDER", "openai_responses")
    monkeypatch.setenv("SAAS_AGENT_IMAGE_GATEWAY_API_KEY", "sk-img-should-be-ignored")
    monkeypatch.setenv("SAAS_AGENT_E2B_API_KEY", "e2b-should-be-ignored")
    monkeypatch.setenv("SAAS_AGENT_APP_NAME", "EnvLoadedAppName")

    cfg = Settings(_env_file=None)
    assert cfg.app_name == "EnvLoadedAppName"
    assert cfg.openai_api_key is None
    assert cfg.default_model_provider == "gemini"
    assert cfg.image_gateway_api_key is None
    assert cfg.e2b_api_key is None

    # Explicit constructor kwargs still work (used by tests/conftest.py).
    explicit = Settings(_env_file=None, openai_api_key="sk-explicit", default_model_provider="mock")
    assert explicit.openai_api_key == "sk-explicit"
    assert explicit.default_model_provider == "mock"


async def test_e2b_and_elevenlabs_do_not_fallback_to_os_getenv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from saas_agent.agent_runtime.model_router import _resolve_live_egress, _resolve_live_ingress
    from saas_agent.sandbox.backends import E2BSandboxAdapter
    from saas_agent.sandbox.policy import SandboxSecurityPolicy

    monkeypatch.setenv("E2B_API_KEY", "e2b-env-must-not-be-used")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "el-env-must-not-be-used")

    cfg = Settings(_env_file=None, e2b_api_key=None, elevenlabs_api_key=None)
    policy = SandboxSecurityPolicy(
        ttl_seconds=60,
        command_timeout_seconds=10,
        allow_network=False,
        allow_pip_install=False,
    )
    with pytest.raises(Exception, match="e2b_api_key"):
        E2BSandboxAdapter(env_spec={}, policy=policy, settings=cfg)

    class _SpeechSpec:
        provider = "elevenlabs"
        model = "scribe_v1"
        api_key = None

    with pytest.raises(Exception, match="ElevenLabs API key"):
        _resolve_live_ingress(
            stt_spec=_SpeechSpec(),
            primary_provider="elevenlabs",
            primary_api_key=None,
            primary_api_base=None,
            provider_credentials=None,
            cfg=cfg,
        )
    with pytest.raises(Exception, match="ElevenLabs API key"):
        _resolve_live_egress(
            tts_spec=_SpeechSpec(),
            primary_provider="elevenlabs",
            primary_api_key=None,
            primary_api_base=None,
            provider_credentials=None,
            cfg=cfg,
        )


async def test_platform_gateway_encryption_hot_reload_clear_reset_and_models_catalog(
    app_client,
) -> None:
    app, client = app_client
    app.state.settings.openai_api_key = None
    app.state.settings.openai_api_base = None
    # Rebuild service with clean default baseline
    await app.state.platform_gateway_config.stop_reload_listener()
    app.state.platform_gateway_config = PlatformGatewayConfigService(
        db_manager=app.state.db_manager,
        credential_vault=app.state.credential_vault,
        settings=app.state.settings,
        redis_manager=app.state.redis_manager,
        runner_adapter=app.state.runner_adapter,
    )

    create_app_resp = await client.post(
        "/v1/apps",
        json={"slug": f"gw-hot-{uuid.uuid4().hex[:6]}", "name": "GW Hot App"},
    )
    app_api_key = create_app_resp.json()["api_key"]

    secret_val = "sk-db-override-super-secret-value-987654"
    initial_version = app.state.settings.platform_gateway_config_version

    # 1. Update LLM gateway & defaults in DB
    patch_resp = await client.patch(
        "/v1/platform/admin/gateways",
        json={
            "values": {
                "default_model_provider": "openai_native",
                "default_model_name": "gpt-4.1",
                "openai_api_base": "https://db.openai.example/v1/",
                "openai_api_key": secret_val,
                "google_api_base": "https://gemini-proxy.example",
                "google_api_key": "AIza-db-gemini-secret-1111",
                "anthropic_api_base": "https://claude-proxy.example",
                "deepseek_api_base": "https://ds-proxy.example/v1",
                "apimart_webhook_secrets": ["whsec_one_123456", "whsec_two_654321"],
            }
        },
    )
    assert patch_resp.status_code == 200
    body = patch_resp.json()
    assert body["version"] > initial_version
    for item in body["items"]:
        assert "env_var" not in item
        assert item["source"] in ("database", "default")
    items_by_key = {item["key"]: item for item in body["items"]}

    # Plaintext secrets never returned
    raw_json_text = patch_resp.text
    assert secret_val not in raw_json_text
    assert "AIza-db-gemini-secret-1111" not in raw_json_text
    assert "whsec_one_123456" not in raw_json_text
    assert items_by_key["openai_api_key"]["value"] is None
    assert items_by_key["openai_api_key"]["is_configured"] is True
    assert items_by_key["openai_api_key"]["masked_value"] == CredentialVault.mask_secret(secret_val)
    assert items_by_key["openai_api_key"]["source"] == "database"
    assert items_by_key["apimart_webhook_secrets"]["secret_count"] == 2
    assert items_by_key["openai_api_base"]["value"] == "https://db.openai.example/v1"

    # Encrypted at rest in DB
    async with app.state.db_manager.session(system=True) as sys_sess:
        db_row = await sys_sess.scalar(
            select(PlatformGatewaySettingModel).where(
                PlatformGatewaySettingModel.setting_key == "openai_api_key"
            )
        )
        assert db_row is not None
        assert db_row.value_json is None
        assert db_row.encrypted_value is not None
        assert secret_val not in db_row.encrypted_value
        assert app.state.credential_vault.decrypt_secret(db_row.encrypted_value) == f'"{secret_val}"'

    # Hot-reloaded onto live settings
    assert app.state.settings.openai_api_key == secret_val
    assert app.state.settings.openai_api_base == "https://db.openai.example/v1"
    assert app.state.settings.default_model_provider == "openai_native"
    assert app.state.settings.default_model_name == "gpt-4.1"
    assert app.state.settings.apimart_webhook_secrets == ["whsec_one_123456", "whsec_two_654321"]

    # GET /v1/models reflects live DB config
    models_resp = await client.get("/v1/models", headers={"X-API-Key": app_api_key})
    assert models_resp.status_code == 200
    catalog = models_resp.json()
    assert catalog["default_provider"] == "openai_native"
    assert catalog["default_model"] == "gpt-4.1"
    prov_map = {p["provider"]: p for p in catalog["providers"]}
    assert prov_map["openai_native"]["platform_configured"] is True
    assert prov_map["gemini"]["platform_configured"] is True

    # 2. Updating another field without openai_api_key preserves secret
    patch2 = await client.patch(
        "/v1/platform/admin/gateways",
        json={"values": {"default_model_name": "gpt-4o-mini"}},
    )
    assert patch2.status_code == 200
    assert app.state.settings.openai_api_key == secret_val
    assert app.state.settings.default_model_name == "gpt-4o-mini"

    # 3. Simulated restart: fresh Settings & service instance load DB overrides
    fresh_settings = Settings(
        database_url=app.state.settings.database_url,
        redis_url=app.state.settings.redis_url,
        platform_admin_api_key=TEST_PLATFORM_ADMIN_KEY,
        openai_api_key="sk-should-be-overridden",
        default_model_provider="mock",
        default_model_name="mock-adk-model",
    )
    fresh_svc = PlatformGatewayConfigService(
        db_manager=app.state.db_manager,
        credential_vault=app.state.credential_vault,
        settings=fresh_settings,
    )
    await fresh_svc.load_and_apply()
    assert fresh_settings.openai_api_key == secret_val
    assert fresh_settings.default_model_name == "gpt-4o-mini"
    assert fresh_settings.google_api_base == "https://gemini-proxy.example"

    # 4. Explicit clear ("") deletes secret row and reverts cleanly to unconfigured default
    clear_resp = await client.patch(
        "/v1/platform/admin/gateways",
        json={"values": {"openai_api_key": ""}},
    )
    assert clear_resp.status_code == 200
    assert app.state.settings.openai_api_key is None
    clear_items = {item["key"]: item for item in clear_resp.json()["items"]}
    assert clear_items["openai_api_key"]["source"] == "default"
    assert clear_items["openai_api_key"]["is_configured"] is False
    async with app.state.db_manager.session(system=True) as sys_sess:
        cleared_row = await sys_sess.scalar(
            select(PlatformGatewaySettingModel).where(
                PlatformGatewaySettingModel.setting_key == "openai_api_key"
            )
        )
        assert cleared_row is None

    # 5. Reset deletes DB row and restores baseline default
    reset_resp = await client.patch(
        "/v1/platform/admin/gateways",
        json={"reset_keys": ["default_model_name"]},
    )
    assert reset_resp.status_code == 200
    assert app.state.settings.default_model_name == "mock-adk-model"
    reset_items = {item["key"]: item for item in reset_resp.json()["items"]}
    assert reset_items["default_model_name"]["source"] == "default"


async def test_platform_gateway_media_sync_and_webhook_secret_hot_reload(app_client) -> None:
    app, client = app_client
    async with app.state.db_manager.session(system=True) as db_sess:
        await app.state.media_service.ensure_seeded(db_sess)
        # Add one custom global binding that should NOT be overwritten by sync
        db_sess.add(
            MediaGatewayBindingModel(
                app_id=None,
                model_key="custom-image-model",
                gateway_provider="openai_images",
                api_base="https://custom-image-vendor.example/v1",
                upstream_model_name="custom-image-model",
                priority=100,
                weight=100,
                is_active=True,
            )
        )
        await db_sess.flush()

    old_img_base = (app.state.settings.image_gateway_base_url or "").rstrip("/")
    app.state.settings.image_gateway_base_url = old_img_base or None

    # Re-snapshot baseline with known base URL
    await app.state.platform_gateway_config.stop_reload_listener()
    app.state.platform_gateway_config = PlatformGatewayConfigService(
        db_manager=app.state.db_manager,
        credential_vault=app.state.credential_vault,
        settings=app.state.settings,
        redis_manager=app.state.redis_manager,
        runner_adapter=app.state.runner_adapter,
    )

    resp = await client.patch(
        "/v1/platform/admin/gateways",
        json={
            "values": {
                "image_gateway_base_url": "https://new-img-gw.example/v1/",
                "image_gateway_api_key": "sk-new-img-key-5555",
                "apimart_webhook_secrets": ["whsec_live_test_999"],
            },
            "sync_global_media_bindings": True,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["synced_media_bindings"] >= 1

    async with app.state.db_manager.session(system=True) as db_sess:
        bindings = (
            await db_sess.scalars(
                select(MediaGatewayBindingModel).where(MediaGatewayBindingModel.app_id.is_(None))
            )
        ).all()
        by_model = {b.model_key: b.api_base for b in bindings}
        assert by_model.get("gpt-image-2") == "https://new-img-gw.example/v1"
        assert by_model.get("custom-image-model") == "https://custom-image-vendor.example/v1"

    # Webhook receiver immediately enforces the newly configured secret
    bad_wh = await client.post(
        "/v1/webhooks/media/apimart/callback",
        json={"id": "task_123", "status": "completed"},
        headers={"X-Webhook-Signature": "sha256=deadbeef"},
    )
    assert bad_wh.status_code == 401


async def test_platform_gateway_probe_and_ssrf_validation(app_client) -> None:
    app, client = app_client

    # 1. Legacy import-env endpoint is removed
    imp = await client.post("/v1/platform/admin/gateways/import-env", json={"overwrite": False})
    assert imp.status_code in (404, 405)

    # 2. Save image gateway directly via admin API
    save_resp = await client.patch(
        "/v1/platform/admin/gateways",
        json={
            "values": {
                "image_gateway_base_url": "https://img-admin.example/v1",
                "image_gateway_api_key": "sk-admin-img-key-8888",
            }
        },
    )
    assert save_resp.status_code == 200
    assert "sk-admin-img-key-8888" not in save_resp.text

    # 3. Probe uses saved credentials & extracts discovered models
    mock_ok_resp = httpx.Response(
        200,
        json={"data": [{"id": "gpt-image-2"}, {"id": "flux-pro"}]},
        request=httpx.Request("GET", "https://img-admin.example/v1/models"),
    )
    with patch("saas_agent.api_gateway.routers.platform_gateways.async_validate_remote_url", new=AsyncMock(side_effect=lambda u, **_: u)):
        with patch("httpx.AsyncClient.get", new=AsyncMock(return_value=mock_ok_resp)):
            probe_ok = await client.post(
                "/v1/platform/admin/gateways/probe",
                json={"target": "image_gateway"},
            )
    assert probe_ok.status_code == 200
    assert probe_ok.json()["ok"] is True
    assert probe_ok.json()["discovered_models"] == ["gpt-image-2", "flux-pro"]

    # 4. Probe redacts secret from error message
    secret_probe_key = "sk-top-secret-probe-token-42"
    with patch("saas_agent.api_gateway.routers.platform_gateways.async_validate_remote_url", new=AsyncMock(side_effect=lambda u, **_: u)):
        with patch(
            "httpx.AsyncClient.get",
            new=AsyncMock(side_effect=httpx.ConnectError(f"failed with {secret_probe_key}")),
        ):
            probe_err = await client.post(
                "/v1/platform/admin/gateways/probe",
                json={"target": "openai", "api_key": secret_probe_key, "api_base": "https://probe.example/v1"},
            )
    assert probe_err.status_code == 200
    assert probe_err.json()["ok"] is False
    assert secret_probe_key not in (probe_err.json()["error"] or "")
    assert "***" in (probe_err.json()["error"] or "")

    # 5. SSRF protection in production mode rejects private URLs (403 PermissionDeniedError)
    app.state.settings.environment = "production"
    app.state.settings.allow_private_mcp_urls = False
    ssrf_resp = await client.patch(
        "/v1/platform/admin/gateways",
        json={"values": {"openai_api_base": "http://127.0.0.1:9999/v1"}},
    )
    assert ssrf_resp.status_code == 403


async def test_byok_key_does_not_inherit_platform_provider_base_urls() -> None:
    cfg = Settings(
        google_api_key="plat-google-key",
        google_api_base="https://platform-gemini-proxy.example",
        anthropic_api_key="plat-anth-key",
        anthropic_api_base="https://platform-claude-proxy.example",
        deepseek_api_key="plat-ds-key",
        deepseek_api_base="https://platform-ds-proxy.example/v1",
        allow_mock_model_fallback=False,
    )

    # Platform Gemini uses platform google_api_base
    plat_gem = resolve_adk_model(
        model_provider="gemini",
        model_name="gemini-2.5-flash",
        settings=cfg,
    )
    assert getattr(plat_gem, "base_url", None) == "https://platform-gemini-proxy.example"

    # BYOK Gemini without api_base must NOT inherit platform google_api_base
    byok_gem = resolve_adk_model(
        model_provider="gemini",
        model_name="gemini-2.5-flash",
        api_key="byok-google-key",
        settings=cfg,
    )
    assert getattr(byok_gem, "base_url", None) is None

    # Platform Anthropic uses platform anthropic_api_base
    plat_anth = resolve_adk_model(
        model_provider="anthropic_native",
        model_name="claude-sonnet-4-20250514",
        settings=cfg,
    )
    assert "platform-claude-proxy.example" in str(plat_anth.client.base_url)

    # BYOK Anthropic without api_base must NOT inherit platform anthropic_api_base
    byok_anth = resolve_adk_model(
        model_provider="anthropic_native",
        model_name="claude-sonnet-4-20250514",
        api_key="byok-anth-key",
        settings=cfg,
    )
    assert "platform-claude-proxy.example" not in str(byok_anth.client.base_url)

    # Platform DeepSeek uses platform deepseek_api_base
    plat_ds = resolve_adk_model(
        model_provider="deepseek",
        model_name="deepseek-chat",
        settings=cfg,
    )
    assert plat_ds._additional_args.get("api_base") == "https://platform-ds-proxy.example/v1"

    # BYOK DeepSeek without api_base must NOT inherit platform deepseek_api_base
    byok_ds = resolve_adk_model(
        model_provider="deepseek",
        model_name="deepseek-chat",
        api_key="byok-ds-key",
        settings=cfg,
    )
    assert byok_ds._additional_args.get("api_base") is None


async def test_platform_gateway_probe_local_embedding_short_circuits(app_client) -> None:
    _, client = app_client
    mock_get = AsyncMock(side_effect=AssertionError("httpx GET must not be called for local embedding"))
    with patch("httpx.AsyncClient.get", new=mock_get):
        resp = await client.post(
            "/v1/platform/admin/gateways/probe",
            json={"target": "embedding", "embedding_provider": "local"},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["target"] == "embedding"
    assert body["api_base"] == "local://builtin"
    assert body["probe_url"] == "local://builtin"
    assert body["status_code"] == 200
    assert body["discovered_models"] == ["local-hash-embedding"]
    assert mock_get.await_count == 0


async def test_platform_gateway_default_image_and_video_model_override_env_and_tool_declarations(
    app_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    from google.adk.integrations.openai._openai_responses_llm import (
        _function_declaration_to_response_tool,
    )
    from saas_agent.agent_runtime.builtin_tools import resolve_builtin_tools
    from saas_agent.media_engine.providers import GeneratedImagePayload

    app, client = app_client
    media_svc = app.state.media_service
    app.state.settings.default_image_model = "gpt-image-2"
    app.state.settings.default_video_model = "MiniMax-H3-Lite"
    app.state.settings.image_gateway_base_url = "https://z.hubway.cc/v1"
    app.state.settings.image_gateway_api_key = "sk-test-img"

    async with app.state.db_manager.session(system=True) as sys_sess:
        await media_svc.ensure_seeded(sys_sess)

    await app.state.platform_gateway_config.stop_reload_listener()
    app.state.platform_gateway_config = PlatformGatewayConfigService(
        db_manager=app.state.db_manager,
        credential_vault=app.state.credential_vault,
        settings=app.state.settings,
        redis_manager=app.state.redis_manager,
        runner_adapter=app.state.runner_adapter,
    )

    patch_resp = await client.patch(
        "/v1/platform/admin/gateways",
        json={
            "values": {
                "default_image_model": "gpt-image-2.5-sunburst",
                "default_video_model": "MiniMax-H3-Lite",
            }
        },
    )
    assert patch_resp.status_code == 200, patch_resp.text
    assert app.state.settings.default_image_model == "gpt-image-2.5-sunburst"

    img_tool, vid_tool = resolve_builtin_tools(
        ["generate_image", "generate_video"],
        settings=app.state.settings,
    )
    img_decl = img_tool._get_declaration()
    assert img_decl is not None
    assert "gpt-image-2.5-sunburst" in (img_decl.description or "")
    assert "e.g. 'gpt-image-2'" not in (img_decl.description or "")
    assert "gpt-image-2'" not in (img_decl.description or "")
    if isinstance(img_decl.parameters_json_schema, dict):
        model_desc = img_decl.parameters_json_schema["properties"]["model"]["description"]
    else:
        model_desc = img_decl.parameters.properties["model"].description
    assert "gpt-image-2.5-sunburst" in (model_desc or "")

    resp_tool = _function_declaration_to_response_tool(img_decl)
    assert "gpt-image-2.5-sunburst" in (resp_tool.get("description") or "")
    assert "gpt-image-2.5-sunburst" in (
        resp_tool["parameters"]["properties"]["model"].get("description") or ""
    )

    vid_decl = vid_tool._get_declaration()
    assert vid_decl is not None
    assert "MiniMax-H3-Lite" in (vid_decl.description or "")

    # Hot-updating default_image_model updates the tool declaration without restart
    patch_resp2 = await client.patch(
        "/v1/platform/admin/gateways",
        json={"values": {"default_image_model": "gpt-image-2.6"}},
    )
    assert patch_resp2.status_code == 200, patch_resp2.text
    img_decl2 = img_tool._get_declaration()
    assert img_decl2 is not None
    assert "gpt-image-2.6" in (img_decl2.description or "")

    # Create an app and user with credits, then test REST image generation fallback
    create_app_resp = await client.post(
        "/v1/apps",
        json={"slug": f"gw-img-def-{uuid.uuid4().hex[:6]}", "name": "GW Img Default App"},
    )
    assert create_app_resp.status_code == 201, create_app_resp.text
    app_data = create_app_resp.json()
    app_headers = {"X-API-Key": app_data["api_key"]}
    user_resp = await client.post(
        "/v1/apps/users/exchange-token",
        headers=app_headers,
        json={"external_sub": f"u-gw-{uuid.uuid4().hex[:6]}", "display_name": "GW EndUser"},
    )
    assert user_resp.status_code == 200, user_resp.text
    user_data = user_resp.json()
    user_id = user_data["id"]
    user_headers = {"Authorization": f"Bearer {user_data['access_token']}"}

    topup_resp = await client.post(
        f"/v1/apps/users/{user_id}/credits/topup",
        headers=app_headers,
        json={"amount_credits": 100},
    )
    assert topup_resp.status_code == 200, topup_resp.text

    seen_models: list[str] = []

    async def _fake_generate_image(*, model: str, **kwargs):
        seen_models.append(model)
        return [GeneratedImagePayload(data=b"\x89PNG\r\n\x1a\nFAKEPNG", mime_type="image/png")]

    monkeypatch.setattr(media_svc._image_gw, "generate_image", _fake_generate_image)

    # 1. Omitted model -> uses admin-configured default_image_model ("gpt-image-2.6")
    gen_omit = await client.post(
        "/v1/media/images/generate",
        headers=user_headers,
        json={"prompt": "test omitted model"},
    )
    assert gen_omit.status_code == 200, gen_omit.text
    assert gen_omit.json()["model_key"] == "gpt-image-2.6"

    # 2. Whitespace model -> falls back to admin-configured default_image_model
    gen_ws = await client.post(
        "/v1/media/images/generate",
        headers=user_headers,
        json={"prompt": "test whitespace model", "model": "   "},
    )
    assert gen_ws.status_code == 200, gen_ws.text
    assert gen_ws.json()["model_key"] == "gpt-image-2.6"

    # 3. Explicit model -> honors caller override
    gen_exp = await client.post(
        "/v1/media/images/generate",
        headers=user_headers,
        json={"prompt": "test explicit model", "model": "gpt-image-2.5"},
    )
    assert gen_exp.status_code == 200, gen_exp.text
    assert gen_exp.json()["model_key"] == "gpt-image-2.5"

    assert seen_models == ["gpt-image-2.6", "gpt-image-2.6", "gpt-image-2.5"]


async def test_platform_media_fallback_pool_encryption_validation_probe_and_health(
    app_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, client = app_client
    media_svc = app.state.media_service

    # 1. Save image & video fallback pools with model_map and cooldown setting
    img_secret = "sk-img-backup-secret-xyz-1234"
    vid_secret = "sk-vid-backup-secret-abc-9876"
    patch_resp = await client.patch(
        "/v1/platform/admin/gateways",
        json={
            "values": {
                "media_gateway_cooldown_seconds": 45,
                "image_gateway_fallbacks": [
                    {
                        "id": "img-bk-1",
                        "name": "Image Backup 1",
                        "gateway_provider": "openai_images",
                        "api_base": "https://img-backup.example.test/v1/",
                        "api_key": img_secret,
                        "priority": 200,
                        "enabled": True,
                        "model_map": {"gpt-image-2": "flux-pro-mapped", "*": "generic-img"},
                        "adapter_config": {"submit_path": "/images/generations"},
                    }
                ],
                "video_gateway_fallbacks": [
                    {
                        "id": "vid-bk-1",
                        "name": "Video Backup 1",
                        "gateway_provider": "apimart_video",
                        "api_base": "https://vid-backup.example.test/v1",
                        "api_key": vid_secret,
                        "priority": 250,
                        "enabled": True,
                        "model_map": {"MiniMax-H3-Lite": "minimax-video-alt"},
                    }
                ],
            }
        },
    )
    assert patch_resp.status_code == 200, patch_resp.text
    snap = patch_resp.json()
    raw_snap_text = str(snap)
    assert img_secret not in raw_snap_text
    assert vid_secret not in raw_snap_text

    by_key = {item["key"]: item for item in snap["items"]}
    assert by_key["media_gateway_cooldown_seconds"]["value"] == 45
    assert by_key["image_gateway_fallbacks"]["is_secret"] is True
    img_fb_list = by_key["image_gateway_fallbacks"]["value"]
    assert len(img_fb_list) == 1
    assert img_fb_list[0]["id"] == "img-bk-1"
    assert img_fb_list[0]["api_base"] == "https://img-backup.example.test/v1"
    assert img_fb_list[0]["has_api_key"] is True
    assert "api_key" not in img_fb_list[0]
    assert img_fb_list[0]["model_map"] == {"gpt-image-2": "flux-pro-mapped", "*": "generic-img"}
    vid_fb_list = by_key["video_gateway_fallbacks"]["value"]
    # apimart_video normalized to canonical openai_async_videos
    assert vid_fb_list[0]["gateway_provider"] == "openai_async_videos"

    # Encrypted at rest in DB
    async with app.state.db_manager.session(system=True) as sys_sess:
        db_row = await sys_sess.scalar(
            select(PlatformGatewaySettingModel).where(
                PlatformGatewaySettingModel.setting_key == "image_gateway_fallbacks"
            )
        )
        assert db_row is not None
        assert db_row.encrypted_value is not None
        assert img_secret not in db_row.encrypted_value
        assert db_row.value_json is None

    # 2. Updating name/model_map while omitting api_key preserves saved secret
    update_resp = await client.patch(
        "/v1/platform/admin/gateways",
        json={
            "values": {
                "image_gateway_fallbacks": [
                    {
                        "id": "img-bk-1",
                        "name": "Image Backup Renamed",
                        "gateway_provider": "openai_images",
                        "api_base": "https://img-backup.example.test/v1",
                        "priority": 180,
                        "enabled": True,
                        "model_map": {"gpt-image-2": "flux-pro-v2"},
                    }
                ]
            }
        },
    )
    assert update_resp.status_code == 200, update_resp.text
    assert app.state.settings.image_gateway_fallbacks[0]["api_key"] == img_secret
    assert app.state.settings.image_gateway_fallbacks[0]["name"] == "Image Backup Renamed"
    assert app.state.settings.image_gateway_fallbacks[0]["model_map"] == {"gpt-image-2": "flux-pro-v2"}

    # 3. Validation rejects duplicate IDs, missing key on new entry, and bad adapter_config
    dup_resp = await client.patch(
        "/v1/platform/admin/gateways",
        json={
            "values": {
                "image_gateway_fallbacks": [
                    {"id": "dup-1", "api_base": "https://a.example.test/v1", "api_key": "k1"},
                    {"id": "dup-1", "api_base": "https://b.example.test/v1", "api_key": "k2"},
                ]
            }
        },
    )
    assert dup_resp.status_code == 400

    nokey_resp = await client.patch(
        "/v1/platform/admin/gateways",
        json={
            "values": {
                "image_gateway_fallbacks": [
                    {"id": "brand-new", "api_base": "https://c.example.test/v1"},
                ]
            }
        },
    )
    assert nokey_resp.status_code == 400

    bad_adapter_resp = await client.patch(
        "/v1/platform/admin/gateways",
        json={
            "values": {
                "image_gateway_fallbacks": [
                    {
                        "id": "img-bk-1",
                        "api_base": "https://img-backup.example.test/v1",
                        "adapter_config": {"submit_path": "http://evil.local/steal"},
                    }
                ]
            }
        },
    )
    assert bad_adapter_resp.status_code == 400

    # 4. Probe saved fallback by fallback_id uses decrypted stored secret
    seen_probe_auth: list[str] = []

    async def _allow_remote(url: str, allow_private: bool = False) -> str:
        return url

    class _FakeProbeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url: str, headers=None):
            seen_probe_auth.append((headers or {}).get("Authorization", ""))
            return httpx.Response(200, json={"data": [{"id": "flux-pro-v2"}]})

    monkeypatch.setattr("saas_agent.api_gateway.routers.platform_gateways.async_validate_remote_url", _allow_remote)
    monkeypatch.setattr("saas_agent.api_gateway.routers.platform_gateways.httpx.AsyncClient", _FakeProbeClient)

    probe_resp = await client.post(
        "/v1/platform/admin/gateways/probe",
        json={"target": "image_gateway", "fallback_id": "img-bk-1"},
    )
    assert probe_resp.status_code == 200, probe_resp.text
    assert probe_resp.json()["ok"] is True
    assert probe_resp.json()["discovered_models"] == ["flux-pro-v2"]
    assert seen_probe_auth == [f"Bearer {img_secret}"]

    # 5. Media health endpoint reflects cooldown & reset clears it
    await media_svc._record_gateway_failure("platform_fallback:img-bk-1", "HTTP 503 upstream down")
    health_resp = await client.get("/v1/platform/admin/gateways/media-health")
    assert health_resp.status_code == 200, health_resp.text
    h_items = {it["channel_id"]: it for it in health_resp.json()["items"]}
    assert h_items["platform_fallback:img-bk-1"]["status"] == "cooldown"
    assert h_items["platform_fallback:img-bk-1"]["cooldown_remaining_seconds"] > 0

    reset_resp = await client.post(
        "/v1/platform/admin/gateways/media-health/reset",
        json={"channel_id": "platform_fallback:img-bk-1"},
    )
    assert reset_resp.status_code == 200, reset_resp.text
    h_items_after = {it["channel_id"]: it for it in reset_resp.json()["items"]}
    assert h_items_after["platform_fallback:img-bk-1"]["status"] == "healthy"


async def test_media_gateways_have_no_hardcoded_relay_defaults_and_probe_fails_loud(
    app_client,
) -> None:
    defaults = Settings(_env_file=None)
    assert defaults.image_gateway_base_url is None
    assert defaults.video_gateway_base_url is None

    app, client = app_client
    app.state.settings.image_gateway_base_url = None
    app.state.settings.video_gateway_base_url = None

    for target in ("image_gateway", "video_gateway"):
        resp = await client.post(
            "/v1/platform/admin/gateways/probe",
            json={"target": target},
        )
        assert resp.status_code == 400, f"{target}: {resp.status_code} {resp.text}"
        err_msg = resp.json()["error"]["message"].lower()
        assert "not configured" in err_msg


async def test_platform_llm_fallback_pool_encryption_validation_probe_and_health(
    app_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, client = app_client
    tracker = app.state.llm_gateway_health

    oai_secret = "sk-oai-backup-secret-xyz-5555"
    gem_secret = "AIza-gem-backup-secret-abc-7777"
    patch_resp = await client.patch(
        "/v1/platform/admin/gateways",
        json={
            "values": {
                "llm_gateway_cooldown_seconds": 75,
                "openai_api_fallbacks": [
                    {
                        "id": "oai-bk-1",
                        "name": "OpenAI Backup 1",
                        "gateway_provider": "openai_native",
                        "api_base": "https://oai-backup.example.test/v1/",
                        "api_key": oai_secret,
                        "priority": 200,
                        "enabled": True,
                        "model_map": {"gpt-5": "gpt-4.1", "*": "gpt-4o-mini"},
                    }
                ],
                "google_api_fallbacks": [
                    {
                        "id": "gem-bk-1",
                        "name": "Gemini Backup Official",
                        "gateway_provider": "",
                        "api_base": "",
                        "api_key": gem_secret,
                        "priority": 250,
                        "enabled": True,
                        "model_map": {"gemini-2.5-pro": "gemini-2.5-flash"},
                    }
                ],
            }
        },
    )
    assert patch_resp.status_code == 200, patch_resp.text
    snap = patch_resp.json()
    raw_snap_text = str(snap)
    assert oai_secret not in raw_snap_text
    assert gem_secret not in raw_snap_text

    by_key = {item["key"]: item for item in snap["items"]}
    assert by_key["llm_gateway_cooldown_seconds"]["value"] == 75
    oai_fb = by_key["openai_api_fallbacks"]["value"][0]
    assert oai_fb["id"] == "oai-bk-1"
    assert oai_fb["api_base"] == "https://oai-backup.example.test/v1"
    assert oai_fb["has_api_key"] is True
    assert "api_key" not in oai_fb
    assert oai_fb["model_map"] == {"gpt-5": "gpt-4.1", "*": "gpt-4o-mini"}

    # Optional api_base is allowed for LLM fallbacks
    gem_fb = by_key["google_api_fallbacks"]["value"][0]
    assert gem_fb["api_base"] == ""
    assert gem_fb["gateway_provider"] == ""
    assert gem_fb["has_api_key"] is True

    # Encrypted at rest in DB
    async with app.state.db_manager.session(system=True) as sys_sess:
        db_row = await sys_sess.scalar(
            select(PlatformGatewaySettingModel).where(
                PlatformGatewaySettingModel.setting_key == "openai_api_fallbacks"
            )
        )
        assert db_row is not None
        assert db_row.encrypted_value is not None
        assert oai_secret not in db_row.encrypted_value
        assert db_row.value_json is None

    # Updating metadata with blank api_key preserves saved secret
    upd_resp = await client.patch(
        "/v1/platform/admin/gateways",
        json={
            "values": {
                "openai_api_fallbacks": [
                    {
                        "id": "oai-bk-1",
                        "name": "OpenAI Backup Renamed",
                        "gateway_provider": "openai_responses",
                        "api_base": "https://oai-backup.example.test/v1",
                        "priority": 150,
                        "enabled": True,
                        "model_map": {"gpt-5": "gpt-4.1-mini"},
                    }
                ]
            }
        },
    )
    assert upd_resp.status_code == 200, upd_resp.text
    assert app.state.settings.openai_api_fallbacks[0]["api_key"] == oai_secret
    assert app.state.settings.openai_api_fallbacks[0]["name"] == "OpenAI Backup Renamed"
    assert app.state.settings.openai_api_fallbacks[0]["gateway_provider"] == "openai_responses"

    # Probe saved fallback by fallback_id uses decrypted stored secret
    seen_auth: list[str] = []

    async def _allow_remote(url: str, allow_private: bool = False) -> str:
        return url

    class _FakeProbeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url: str, headers=None):
            seen_auth.append((headers or {}).get("Authorization", ""))
            return httpx.Response(200, json={"data": [{"id": "gpt-4.1-mini"}]})

    monkeypatch.setattr(
        "saas_agent.api_gateway.routers.platform_gateways.async_validate_remote_url",
        _allow_remote,
    )
    monkeypatch.setattr(
        "saas_agent.api_gateway.routers.platform_gateways.httpx.AsyncClient",
        _FakeProbeClient,
    )
    probe_resp = await client.post(
        "/v1/platform/admin/gateways/probe",
        json={"target": "openai", "fallback_id": "oai-bk-1"},
    )
    assert probe_resp.status_code == 200, probe_resp.text
    assert probe_resp.json()["ok"] is True
    assert probe_resp.json()["discovered_models"] == ["gpt-4.1-mini"]
    assert seen_auth == [f"Bearer {oai_secret}"]

    # Health endpoint reflects cooldown & reset clears it
    await tracker.record_failure("platform_fallback:openai:oai-bk-1", "HTTP 503 upstream down")
    health_resp = await client.get("/v1/platform/admin/gateways/llm-health")
    assert health_resp.status_code == 200, health_resp.text
    h_items = {it["channel_id"]: it for it in health_resp.json()["items"]}
    assert h_items["platform_fallback:openai:oai-bk-1"]["status"] == "cooldown"
    assert h_items["platform_fallback:openai:oai-bk-1"]["cooldown_remaining_seconds"] > 0

    reset_resp = await client.post(
        "/v1/platform/admin/gateways/llm-health/reset",
        json={"channel_id": "platform_fallback:openai:oai-bk-1"},
    )
    assert reset_resp.status_code == 200, reset_resp.text
    h_items_after = {it["channel_id"]: it for it in reset_resp.json()["items"]}
    assert h_items_after["platform_fallback:openai:oai-bk-1"]["status"] == "healthy"



