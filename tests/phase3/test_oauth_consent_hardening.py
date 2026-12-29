"""Tests for OAuth user consent flow hardening (Option B):
1. Outbound `adk_request_credential` secret redaction (copy-on-write, never mutating ADK events).
2. Eviction of deterministically revoked OAuth2 credentials on HTTP 400/401 while keeping on 5xx/network errors.
3. Thin `/v1/user-credentials` REST API (`GET`, `PUT`, `DELETE`) with `PostgresCredentialService` interop.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from google.adk.auth.auth_credential import (
    AuthCredential,
    AuthCredentialTypes,
    OAuth2Auth,
)
from fastapi.openapi.models import OAuth2, OAuthFlowAuthorizationCode, OAuthFlows
from google.adk.auth.auth_tool import AuthConfig
from google.genai import types
import httpx
import pytest

from saas_agent.agent_runtime.credential_service import PostgresCredentialService
from saas_agent.agent_runtime.oauth_negotiation import (
    _load_and_refresh_from_service,
    build_lookup_auth_config,
    refresh_oauth2_credential,
)
from saas_agent.agent_runtime.runner.event_helpers import (
    _build_interrupt_for_tool_call,
    sanitize_adk_event_for_client_translation,
    sanitize_auth_config_for_client,
)
from saas_agent.agent_runtime.session_adapter import (
    format_adk_app_name,
    format_adk_user_id,
)
from saas_agent.api_gateway.auth import PrincipalContext, get_current_principal
from saas_agent.api_gateway.routers import credentials as credentials_router
from saas_agent.config import Settings
from saas_agent.domain.crypto import CredentialVault
from saas_agent.domain.exceptions import DomainError, PermissionDeniedError
from saas_agent.domain.models import AdkToolCredentialModel, utcnow


def _sample_oauth_auth_config(credential_key: str = "gdrive-auth") -> AuthConfig:
    return AuthConfig(
        auth_scheme=OAuth2(
            flows=OAuthFlows(
                authorizationCode=OAuthFlowAuthorizationCode(
                    authorizationUrl="https://auth.example.com/authorize",
                    tokenUrl="https://auth.example.com/token",
                    scopes={"read": "Read files"},
                )
            )
        ),
        raw_auth_credential=AuthCredential(
            auth_type=AuthCredentialTypes.OAUTH2,
            oauth2=OAuth2Auth(
                client_id="client-123",
                client_secret="super-secret-client-secret",
            ),
        ),
        credential_key=credential_key,
    )


def test_outbound_adk_request_credential_redaction_is_copy_on_write() -> None:
    raw_auth_config = {
        "credentialKey": "gdrive-auth",
        "authScheme": {"type": "oauth2"},
        "rawAuthCredential": {
            "authType": "oauth2",
            "oauth2": {
                "clientId": "client-123",
                "clientSecret": "TOP_SECRET_CLIENT_SECRET",
                "authUri": "https://auth.example.com/authorize",
                "codeVerifier": "PKCE_VERIFIER_SECRET",
                "accessToken": "ACCESS_SECRET",
                "refreshToken": "REFRESH_SECRET",
            },
        },
        "api_key": "RAW_API_KEY",
    }

    sanitized = sanitize_auth_config_for_client(raw_auth_config)
    oauth = sanitized["rawAuthCredential"]["oauth2"]
    assert oauth["clientId"] == "client-123"
    assert oauth["authUri"] == "https://auth.example.com/authorize"
    assert sanitized["credentialKey"] == "gdrive-auth"
    assert "clientSecret" not in oauth
    assert "codeVerifier" not in oauth
    assert "accessToken" not in oauth
    assert "refreshToken" not in oauth
    assert "api_key" not in sanitized

    # Interrupt metadata strips secrets as well.
    raw_args_json = json.dumps(
        {
            "functionCallId": "fc-orig",
            "authConfig": raw_auth_config,
        }
    )
    interrupt = _build_interrupt_for_tool_call("fc-cred", "adk_request_credential", raw_args_json)
    assert interrupt.reason == "credential"
    int_oauth = interrupt.metadata["authConfig"]["rawAuthCredential"]["oauth2"]
    assert "clientSecret" not in int_oauth
    assert "codeVerifier" not in int_oauth
    assert int_oauth["clientId"] == "client-123"

    # Copy-on-write event sanitization leaves the original ADK Event untouched.
    orig_fc = types.FunctionCall(
        id="fc-cred",
        name="adk_request_credential",
        args={"functionCallId": "fc-orig", "authConfig": raw_auth_config},
    )
    orig_event = SimpleNamespace(
        content=types.Content(role="model", parts=[types.Part(function_call=orig_fc)])
    )
    cleaned_event = sanitize_adk_event_for_client_translation(orig_event)

    cleaned_args = cleaned_event.content.parts[0].function_call.args
    assert "clientSecret" not in cleaned_args["authConfig"]["rawAuthCredential"]["oauth2"]
    assert "codeVerifier" not in cleaned_args["authConfig"]["rawAuthCredential"]["oauth2"]
    assert cleaned_args["authConfig"]["rawAuthCredential"]["oauth2"]["clientId"] == "client-123"

    # Original event still carries clientSecret for server-side OAuth exchange.
    orig_args = orig_event.content.parts[0].function_call.args
    assert (
        orig_args["authConfig"]["rawAuthCredential"]["oauth2"]["clientSecret"]
        == "TOP_SECRET_CLIENT_SECRET"
    )
    assert (
        orig_args["authConfig"]["rawAuthCredential"]["oauth2"]["codeVerifier"]
        == "PKCE_VERIFIER_SECRET"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [400, 401])
async def test_revoked_oauth2_refresh_evicts_cached_credential(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
) -> None:
    auth_cfg = _sample_oauth_auth_config()
    expired_cred = AuthCredential(
        auth_type=AuthCredentialTypes.OAUTH2,
        oauth2=OAuth2Auth(
            client_id="client-123",
            client_secret="super-secret-client-secret",
            access_token="expired-token",
            refresh_token="revoked-refresh",
            expires_at=1,
        ),
    )
    cred_svc = SimpleNamespace(
        load_credential=AsyncMock(return_value=expired_cred),
        save_credential=AsyncMock(),
    )
    monkeypatch.setattr(
        "saas_agent.agent_runtime.oauth_negotiation.async_validate_remote_url",
        AsyncMock(return_value="https://auth.example.com/token"),
    )

    transport = httpx.MockTransport(
        lambda request: httpx.Response(status_code, json={"error": "invalid_grant"})
    )
    real_async_client = httpx.AsyncClient

    def _patched_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr("saas_agent.agent_runtime.oauth_negotiation.httpx.AsyncClient", _patched_client)

    res = await _load_and_refresh_from_service(
        cred_svc,
        auth_cfg,
        SimpleNamespace(),
    )
    assert res is None
    cred_svc.save_credential.assert_awaited_once()
    evicted_cfg = cred_svc.save_credential.await_args.args[0]
    assert evicted_cfg.credential_key == "gdrive-auth"
    assert evicted_cfg.exchanged_auth_credential is None


@pytest.mark.asyncio
async def test_transient_oauth2_refresh_errors_preserve_cached_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth_cfg = _sample_oauth_auth_config()
    expired_cred = AuthCredential(
        auth_type=AuthCredentialTypes.OAUTH2,
        oauth2=OAuth2Auth(
            client_id="client-123",
            access_token="expired-token",
            refresh_token="still-valid-refresh",
            expires_at=1,
        ),
    )
    monkeypatch.setattr(
        "saas_agent.agent_runtime.oauth_negotiation.async_validate_remote_url",
        AsyncMock(return_value="https://auth.example.com/token"),
    )
    real_async_client = httpx.AsyncClient

    # 1. HTTP 503 preserves credential
    cred_svc_503 = SimpleNamespace(
        load_credential=AsyncMock(return_value=expired_cred),
        save_credential=AsyncMock(),
    )
    t503 = httpx.MockTransport(lambda req: httpx.Response(503, text="unavailable"))
    monkeypatch.setattr(
        "saas_agent.agent_runtime.oauth_negotiation.httpx.AsyncClient",
        lambda *a, **kw: real_async_client(*a, transport=t503, **kw),
    )
    assert await _load_and_refresh_from_service(cred_svc_503, auth_cfg, SimpleNamespace()) is None
    cred_svc_503.save_credential.assert_not_awaited()

    # 2. Network ConnectError preserves credential
    cred_svc_err = SimpleNamespace(
        load_credential=AsyncMock(return_value=expired_cred),
        save_credential=AsyncMock(),
    )

    def _raise_connect(req):
        raise httpx.ConnectError("boom", request=req)

    t_err = httpx.MockTransport(_raise_connect)
    monkeypatch.setattr(
        "saas_agent.agent_runtime.oauth_negotiation.httpx.AsyncClient",
        lambda *a, **kw: real_async_client(*a, transport=t_err, **kw),
    )
    assert await _load_and_refresh_from_service(cred_svc_err, auth_cfg, SimpleNamespace()) is None
    cred_svc_err.save_credential.assert_not_awaited()

    # 3. Direct call with default raise_on_revoked=False still returns None on 400
    t400 = httpx.MockTransport(lambda req: httpx.Response(400, json={"error": "invalid_grant"}))
    async with real_async_client(transport=t400) as client:
        assert (
            await refresh_oauth2_credential(auth_cfg, expired_cred, http_client=client)
            is None
        )


@pytest.mark.asyncio
async def test_user_credentials_rest_api_and_postgres_service_interop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_a = uuid.uuid4()
    app_b = uuid.uuid4()
    user_1 = uuid.uuid4()
    user_2 = uuid.uuid4()
    settings = Settings(environment="development")
    vault = CredentialVault(settings)

    store: dict[tuple[uuid.UUID, uuid.UUID, str], AdkToolCredentialModel] = {}

    class _FakeScalarResult:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return list(self._rows)

    class _InMemDbSession:
        def _extract_filter_values(self, stmt):
            params = stmt.compile().params
            aid = next((v for k, v in params.items() if "app_id" in k), None)
            uid = next((v for k, v in params.items() if "user_id" in k), None)
            ck = next((v for k, v in params.items() if "credential_key" in k), None)
            return aid, uid, ck

        async def scalar(self, stmt):
            aid, uid, ck = self._extract_filter_values(stmt)
            return store.get((aid, uid, ck))

        async def scalars(self, stmt):
            aid, uid, _ = self._extract_filter_values(stmt)
            rows = [
                row
                for (r_aid, r_uid, _), row in store.items()
                if r_aid == aid and r_uid == uid
            ]
            rows.sort(key=lambda r: r.updated_at, reverse=True)
            return _FakeScalarResult(rows)

        def add(self, obj):
            if getattr(obj, "created_at", None) is None:
                obj.created_at = utcnow()
            if getattr(obj, "updated_at", None) is None:
                obj.updated_at = utcnow()
            store[(obj.app_id, obj.user_id, obj.credential_key)] = obj

        async def flush(self):
            return None

        async def execute(self, stmt):
            aid, uid, ck = self._extract_filter_values(stmt)
            store.pop((aid, uid, ck), None)
            return MagicMock()

    db_manager = MagicMock()

    @asynccontextmanager
    async def _session_ctx(*, app_id=None):
        del app_id
        yield _InMemDbSession()

    db_manager.session = _session_ctx

    audit_spy = SimpleNamespace(record_event=AsyncMock())
    monkeypatch.setattr(
        "saas_agent.api_gateway.routers.credentials.AuditLogRepository",
        lambda _sess: audit_spy,
    )

    active_principal = {"value": PrincipalContext(app_id=app_a, user_id=user_1, scopes=["*"])}

    api = FastAPI()
    api.state.db_manager = db_manager
    api.state.credential_vault = vault

    @api.exception_handler(PermissionDeniedError)
    async def _handle_perm(_req, exc: PermissionDeniedError):
        return JSONResponse(status_code=403, content={"detail": str(exc)})

    @api.exception_handler(DomainError)
    async def _handle_domain(_req, exc: DomainError):
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    api.dependency_overrides[get_current_principal] = lambda: active_principal["value"]
    api.include_router(credentials_router.user_router)

    client = TestClient(api)

    # 1. Pure App Service Key (user_id=None) rejected with 403
    active_principal["value"] = PrincipalContext(
        app_id=app_a, user_id=None, scopes=["app:manage"], is_app_client=True
    )
    assert client.get("/v1/user-credentials").status_code == 403

    # 2. Switch to user_1 in app_a
    active_principal["value"] = PrincipalContext(app_id=app_a, user_id=user_1, scopes=["*"])

    # Invalid key and missing secret rejected
    assert (
        client.put(
            "/v1/user-credentials/bad key!",
            json={"auth_type": "oauth2", "access_token": "tok"},
        ).status_code
        == 400
    )
    assert (
        client.put(
            "/v1/user-credentials/gdrive-auth",
            json={"auth_type": "oauth2"},
        ).status_code
        == 400
    )

    # PUT oauth2, http_bearer, api_key
    put_oauth = client.put(
        "/v1/user-credentials/gdrive-auth",
        json={
            "auth_type": "oauth2",
            "client_id": "cid-1",
            "access_token": "ya29.secret_access",
            "refresh_token": "1//secret_refresh",
            "expires_at": 1900000000,
        },
    )
    assert put_oauth.status_code == 200, put_oauth.text
    oauth_body = put_oauth.json()
    assert oauth_body["credential_key"] == "gdrive-auth"
    assert oauth_body["auth_type"] == "oauth2"
    assert oauth_body["has_refresh_token"] is True
    assert oauth_body["expires_at"] == 1900000000
    assert "ya29.secret_access" not in put_oauth.text
    assert "1//secret_refresh" not in put_oauth.text

    put_bearer = client.put(
        "/v1/user-credentials/notion-token",
        json={"auth_type": "http_bearer", "access_token": "ntn_secret_bearer"},
    )
    assert put_bearer.status_code == 200
    assert "ntn_secret_bearer" not in put_bearer.text

    put_api_key = client.put(
        "/v1/user-credentials/weather-key",
        json={"auth_type": "api_key", "api_key": "wk_secret_value"},
    )
    assert put_api_key.status_code == 200
    assert "wk_secret_value" not in put_api_key.text

    # 3. GET lists metadata only and isolates across user/app
    list_res = client.get("/v1/user-credentials")
    assert list_res.status_code == 200
    keys = {item["credential_key"] for item in list_res.json()}
    assert keys == {"gdrive-auth", "notion-token", "weather-key"}
    assert "ya29.secret_access" not in list_res.text
    assert "ntn_secret_bearer" not in list_res.text
    assert "wk_secret_value" not in list_res.text

    active_principal["value"] = PrincipalContext(app_id=app_a, user_id=user_2, scopes=["*"])
    assert client.get("/v1/user-credentials").json() == []
    active_principal["value"] = PrincipalContext(app_id=app_b, user_id=user_1, scopes=["*"])
    assert client.get("/v1/user-credentials").json() == []

    # 4. PostgresCredentialService seamlessly reads back the credential written via PUT
    pg_cred_svc = PostgresCredentialService(db_manager=db_manager, credential_vault=vault)
    ctx = SimpleNamespace(
        _invocation_context=SimpleNamespace(
            app_name=format_adk_app_name(app_a, uuid.uuid4()),
            user_id=format_adk_user_id(app_a, user_1),
        )
    )
    loaded = await pg_cred_svc.load_credential(
        build_lookup_auth_config("gdrive-auth"),
        ctx,  # type: ignore[arg-type]
    )
    assert loaded is not None
    assert loaded.oauth2 is not None
    assert loaded.oauth2.access_token == "ya29.secret_access"
    assert loaded.oauth2.refresh_token == "1//secret_refresh"

    # 5. DELETE removes credential for current user
    active_principal["value"] = PrincipalContext(app_id=app_a, user_id=user_1, scopes=["*"])
    del_res = client.delete("/v1/user-credentials/gdrive-auth")
    assert del_res.status_code == 204
    remaining_keys = {item["credential_key"] for item in client.get("/v1/user-credentials").json()}
    assert remaining_keys == {"notion-token", "weather-key"}
