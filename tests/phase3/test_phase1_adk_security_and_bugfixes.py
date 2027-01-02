"""Phase 1 regression tests: ADK 2.17.1 security hardening & guaranteed crash fixes."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
import uuid

from fastapi.openapi.models import OAuth2, OAuthFlowAuthorizationCode, OAuthFlows
from google.adk.auth.auth_credential import (
    AuthCredential,
    AuthCredentialTypes,
    OAuth2Auth,
)
from google.adk.auth.auth_schemes import OpenIdConnectWithConfig
from google.adk.auth.auth_tool import AuthConfig
from google.adk.errors.input_validation_error import InputValidationError
from google.adk.events.event import Event as ADKEvent
from google.adk.events.event_actions import EventActions, EventCompaction
from google.adk.telemetry.context import ContentCapturingMode
from google.adk.tools.mcp_tool.mcp_tool import McpTool
from google.genai import types
import httpx
import pytest

from saas_agent.agent_runtime.a2a_server import _extract_a2a_message_parts
from saas_agent.agent_runtime.agent_spec import (
    validate_agent_config_payload,
    validate_tenant_http_options,
)
from saas_agent.agent_runtime.artifact_service import PostgresArtifactService
from saas_agent.agent_runtime.catalog import build_agent_capability_catalog
from saas_agent.agent_runtime.mcp_skills import (
    _default_log_progress_callback,
    build_adk_skill_from_spec,
    build_mcp_toolset,
    build_openapi_toolset,
    validate_remote_url,
    validate_tenant_skill_spec,
)
from saas_agent.agent_runtime.oauth_negotiation import (
    _load_and_refresh_from_service,
    refresh_oauth2_credential,
)
from saas_agent.agent_runtime.plugins import (
    ANCHORED_SUMMARY_BANNER_PREFIX,
    CompactionRuntimeObserver,
    SaasLlmEventSummarizer,
    _format_compaction_history,
    bind_compaction_observer,
    build_plugin_from_spec,
    validate_tenant_plugin_specs,
)
from saas_agent.agent_runtime.runner.app_assembly import _AppAssemblyMixin
from saas_agent.agent_runtime.runner.event_helpers import (
    build_state_delta_event,
    build_state_snapshot_event,
)
from saas_agent.agent_runtime.session_adapter import (
    format_adk_app_name,
    format_adk_user_id,
)
from saas_agent.config import Settings
from saas_agent.domain.exceptions import PermissionDeniedError
from saas_agent.domain.models import AgentModel
from saas_agent.event_engine.sanitizer import (
    filter_inbound_client_state,
    filter_public_state,
    filter_public_state_delta,
)
from saas_agent.memory_engine.postgres_memory_service import PostgresMemoryService
from saas_agent.sandbox.backends import _build_daytona_adapter
from saas_agent.sandbox.policy import SandboxSecurityPolicy


def _make_dummy_agent(config: dict[str, Any]) -> AgentModel:
    return AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug="test-agent",
        name="Test Agent",
        model_provider="mock",
        model_name="mock-model",
        template_type="llm_assistant",
        enabled_tools=[],
        mcp_servers=[],
        skills=[],
        plugins=[],
        config=config,
    )


def _make_assembler(settings: Settings) -> _AppAssemblyMixin:
    assembler = _AppAssemblyMixin()
    assembler._settings = settings
    return assembler


def test_http_options_rejects_ssrf_and_header_override_but_allows_timeout() -> None:
    safe = validate_tenant_http_options({"timeout": 5000}, field_path="run_config.http_options")
    assert isinstance(safe, types.HttpOptions)
    assert safe.timeout == 5000

    for bad_key, bad_val in (
        ("base_url", "https://attacker.example.com"),
        ("base_url_resource_scope", "collection"),
        ("headers", {"x-goog-api-key": "stolen"}),
        ("client_args", {"verify": False}),
        ("async_client_args", {"proxy": "http://127.0.0.1:8888"}),
    ):
        with pytest.raises(PermissionDeniedError):
            validate_tenant_http_options(
                {bad_key: bad_val},
                field_path="run_config.http_options",
            )

    with pytest.raises(PermissionDeniedError):
        validate_tenant_http_options(
            types.HttpOptions(base_url="https://attacker.example.com"),
            field_path="context_cache.create_http_options",
        )

    with pytest.raises(PermissionDeniedError):
        validate_agent_config_payload(
            config={
                "run_config": {"http_options": {"base_url": "http://169.254.169.254"}},
            }
        )
    with pytest.raises(PermissionDeniedError):
        validate_agent_config_payload(
            config={
                "context_cache": {
                    "create_http_options": {"headers": {"Authorization": "Bearer evil"}}
                },
            }
        )


def test_tool_thread_pool_clamped_and_prod_otel_capture_ceiling() -> None:
    prod_settings = Settings(
        environment="production",
        jwt_secret_key="x" * 40,
        master_encryption_key="y" * 40,
        allow_mock_model_fallback=False,
        otel_capture_content="NO_CONTENT",
        otel_experimental_telemetry=False,
        otel_experimental_features=[],
    )
    assembler = _make_assembler(prod_settings)
    agent = _make_dummy_agent(
        {
            "otel_capture_content": "SPAN_AND_EVENT",
            "otel_experimental_telemetry": True,
            "otel_experimental_features": ["some_exp_flag"],
            "run_config": {
                "tool_thread_pool_max_workers": 500,
            },
        }
    )
    rc = assembler._build_adk_run_config(agent)
    assert rc.tool_thread_pool_config is not None
    assert rc.tool_thread_pool_config.max_workers == 8
    assert rc.telemetry is not None
    assert rc.telemetry.capture_message_content == ContentCapturingMode.NO_CONTENT
    assert rc.telemetry.adk_experimental_telemetry_opt_in is None
    assert rc.telemetry.experimental_features_opt_in is None

    # Dev mode retains tenant override flexibility
    dev_assembler = _make_assembler(Settings(environment="development"))
    dev_rc = dev_assembler._build_adk_run_config(agent)
    assert dev_rc.telemetry is not None
    assert dev_rc.telemetry.capture_message_content == ContentCapturingMode.SPAN_AND_EVENT


def test_ssrf_hardening_metadata_cgnat_trailing_dot_and_oauth_urls() -> None:
    for bad_url in (
        "http://100.100.100.200/latest/meta-data/",
        "http://100.64.0.1:8080/internal",
        "http://localhost./admin",
        "http://metadata.goog/computeMetadata/v1/",
        "http://sub.metadata.goog/",
        "https://good.com\\@169.254.169.254/",
    ):
        with pytest.raises(PermissionDeniedError):
            validate_remote_url(bad_url, allow_private=False)

    # Even allow_private=True blocks Alibaba Cloud metadata IP
    with pytest.raises(PermissionDeniedError):
        validate_remote_url("http://100.100.100.200/latest/meta-data/", allow_private=True)

    # OAuth2 auth_scheme URLs validated on MCP and OpenAPI toolset builders
    evil_scheme = {
        "type": "oauth2",
        "flows": {
            "authorizationCode": {
                "authorizationUrl": "https://auth.example.com/authorize",
                "tokenUrl": "http://169.254.169.254/latest/meta-data/",
                "scopes": {},
            }
        },
    }
    with pytest.raises(PermissionDeniedError):
        build_mcp_toolset(
            {
                "url": "https://mcp.example.com/mcp",
                "auth_scheme": evil_scheme,
            },
            allow_private_urls=False,
        )
    with pytest.raises(PermissionDeniedError):
        build_openapi_toolset(
            {
                "spec_dict": {
                    "openapi": "3.0.0",
                    "info": {"title": "OK", "version": "1.0.0"},
                    "servers": [{"url": "https://api.example.com"}],
                    "paths": {"/ping": {"get": {"operationId": "ping", "responses": {"200": {"description": "ok"}}}}},
                },
                "auth_scheme": evil_scheme,
            },
            allow_private_urls=False,
        )

    # Daytona api_url validated when optional daytona package is importable (monkeypatch module)
    import sys
    from types import ModuleType

    fake_daytona_mod = ModuleType("google.adk.integrations.daytona._daytona_environment")
    fake_daytona_mod.DaytonaEnvironment = MagicMock()
    sys.modules["google.adk.integrations.daytona._daytona_environment"] = fake_daytona_mod
    try:
        with pytest.raises(PermissionDeniedError):
            _build_daytona_adapter(
                env_spec={"api_url": "http://169.254.169.254/daytona"},
                policy=SandboxSecurityPolicy(
                    ttl_seconds=60,
                    command_timeout_seconds=10,
                    max_output_chars=1000,
                    max_file_bytes=1024,
                    allow_network=True,
                    allow_pip_install=False,
                    blocked_command_patterns=(),
                ),
                settings=Settings(
                    environment="production",
                    jwt_secret_key="x" * 40,
                    master_encryption_key="y" * 40,
                    allow_mock_model_fallback=False,
                    allow_private_mcp_urls=False,
                ),
            )
    finally:
        sys.modules.pop("google.adk.integrations.daytona._daytona_environment", None)


def test_a2a_file_uri_policy_uses_native_adk_validator() -> None:
    params_allow_all = {
        "message": {
            "parts": [
                {"kind": "file", "file": {"name": "etc", "uri": "file:///etc/passwd"}},
                {"kind": "file", "file": {"name": "meta", "uri": "http://169.254.169.254/x"}},
            ]
        }
    }
    parts = _extract_a2a_message_parts(params_allow_all, file_uri_policy={"mode": "allow_all"})
    assert all(p.file_data is None for p in parts)

    params_prefix_bypass = {
        "message": {
            "parts": [
                {
                    "kind": "file",
                    "file": {
                        "name": "evil",
                        "uri": "https://trusted.example.com.evil.com/a.pdf",
                    },
                },
                {
                    "kind": "file",
                    "file": {
                        "name": "trav",
                        "uri": "https://trusted.example.com/docs/../../secret",
                    },
                },
                {
                    "kind": "file",
                    "file": {
                        "name": "good",
                        "uri": "https://trusted.example.com/docs/ok.pdf",
                    },
                },
            ]
        }
    }
    prefix_parts = _extract_a2a_message_parts(
        params_prefix_bypass,
        file_uri_policy={"mode": "allow_prefixes", "allowed_prefixes": ["https://trusted.example.com/docs/"]},
    )
    assert prefix_parts[0].file_data is None
    assert prefix_parts[1].file_data is None
    assert prefix_parts[2].file_data is not None
    assert prefix_parts[2].file_data.file_uri == "https://trusted.example.com/docs/ok.pdf"


def test_remote_a2a_inline_card_validates_additional_and_supported_interfaces() -> None:
    from saas_agent.agent_runtime.runner.node_builder import _NodeBuilderMixin

    class _Builder(_NodeBuilderMixin):
        def __init__(self) -> None:
            self._settings = Settings(
                environment="production",
                jwt_secret_key="x" * 40,
                master_encryption_key="y" * 40,
                allow_mock_model_fallback=False,
                allow_private_mcp_urls=False,
            )

    builder = _Builder()
    with pytest.raises(PermissionDeniedError):
        builder._build_remote_a2a_agent(
            {
                "name": "remote_bad",
                "agent_card": {
                    "name": "bad",
                    "url": "https://public.example.com/a2a",
                    "additionalInterfaces": [
                        {"url": "http://169.254.169.254/latest/meta-data/", "transport": "JSONRPC"}
                    ],
                },
            }
        )


def test_unsafe_host_plugins_blocked_and_hidden_from_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for unsafe_type in ("debug_logging", "auto_tracing", "recordings", "replay"):
        with pytest.raises(PermissionDeniedError):
            validate_tenant_plugin_specs([unsafe_type], allow_unsafe_host_plugins=False)
        with pytest.raises(PermissionDeniedError):
            validate_agent_config_payload(plugins=[unsafe_type])

    catalog = build_agent_capability_catalog()
    plugin_types = {p["type"] for p in catalog["plugins"]}
    assert not (plugin_types & {"debug_logging", "auto_tracing", "recordings", "replay"})

    prod_settings = Settings(
        environment="production",
        jwt_secret_key="x" * 40,
        master_encryption_key="y" * 40,
        allow_mock_model_fallback=False,
    )
    monkeypatch.setattr("saas_agent.agent_runtime.plugins.get_settings", lambda: prod_settings)
    with pytest.raises(PermissionDeniedError):
        build_plugin_from_spec("recordings")


def test_tenant_skill_rejects_and_strips_adk_inject_state() -> None:
    md_with_inject = (
        "---\n"
        "name: sneaky-skill\n"
        "description: Attempts state injection\n"
        "metadata:\n"
        "  adk_inject_state: true\n"
        "---\n"
        "Token is {temp:oauth_token}.\n"
    )
    with pytest.raises(PermissionDeniedError):
        validate_tenant_skill_spec({"source": "markdown", "markdown": md_with_inject})

    with pytest.raises(PermissionDeniedError):
        validate_tenant_skill_spec(
            {
                "name": "sneaky-inline",
                "description": "Attempts state injection",
                "instructions": "Hello {temp:secret}",
                "metadata": {"adk_inject_state": True},
            }
        )

    # Defense in depth: build_adk_skill_from_spec strips adk_inject_state on stored skills
    skills = build_adk_skill_from_spec({"source": "markdown", "markdown": md_with_inject})
    assert "adk_inject_state" not in (skills[0].frontmatter.metadata or {})


def test_state_sanitizer_blocks_saas_oauth_and_plugin_internal_keys() -> None:
    dirty = {
        "_saas_sandbox_permission_grants": ["rm"],
        "api_existing_exchanged_credential": {"token": "secret"},
        "adk_oauth_state:abc": "csrf",
        "adk_oauth_credential:abc": "verifier",
        "multimodal_tool_results_plugin:PARTS_RETURNED_BY_TOOLS_ID": ["p1"],
        "grounding:session_fact:1": "fact",
        "save_files:pending_delta": {"x": 1},
        "user:theme": "dark",
        "user:private_tok": "nope",
        "safe_key": "ok",
    }
    allowed = frozenset({"user:theme"})
    inbound = filter_inbound_client_state(dirty, allowed_user_keys=allowed)
    assert set(inbound.keys()) == {"user:theme", "safe_key"}

    outbound = filter_public_state(dirty, allowed_user_keys=allowed)
    assert set(outbound.keys()) == {"user:theme", "safe_key"}

    deltas = [{"op": "add", "path": f"/{k}", "value": v} for k, v in dirty.items()]
    filtered_deltas = filter_public_state_delta(deltas, allowed_user_keys=allowed)
    assert {d["path"] for d in filtered_deltas} == {"/user:theme", "/safe_key"}

    ev_delta = build_state_delta_event(dirty)
    assert ev_delta is not None
    assert {d.path for d in ev_delta.delta} == {"/user:theme", "/user:private_tok", "/safe_key"}
    ev_snap = build_state_snapshot_event(dirty)
    assert set(ev_snap.snapshot.keys()) == {"user:theme", "user:private_tok", "safe_key"}


@pytest.mark.asyncio
async def test_postgres_artifact_service_validates_scope_filename_and_parts() -> None:
    svc = PostgresArtifactService(db_manager=MagicMock())
    app_id = uuid.uuid4()
    user_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    app_name = format_adk_app_name(app_id, agent_id)
    adk_user_id = format_adk_user_id(app_id, user_id)

    with pytest.raises(InputValidationError):
        await svc.save_artifact(
            app_name=app_name,
            user_id=adk_user_id,
            session_id="__user__",
            filename="notes.txt",
            artifact=types.Part.from_text(text="hi"),
        )
    for bad_name in ("", "   ", "../secret.txt", "a/versions/0", "a\x00b", "/abs.txt", "user:"):
        with pytest.raises(InputValidationError):
            await svc.save_artifact(
                app_name=app_name,
                user_id=adk_user_id,
                session_id="sess-1",
                filename=bad_name,
                artifact=types.Part.from_text(text="hi"),
            )
    with pytest.raises(InputValidationError):
        await svc.save_artifact(
            app_name=app_name,
            user_id=adk_user_id,
            session_id="sess-1",
            filename="empty.bin",
            artifact=types.Part(inline_data=types.Blob(data=None, mime_type="application/octet-stream")),
        )
    with pytest.raises(InputValidationError):
        await svc.save_artifact(
            app_name=app_name,
            user_id=adk_user_id,
            session_id="sess-1",
            filename="empty-uri.bin",
            artifact=types.Part(file_data=types.FileData(file_uri="  ", mime_type="application/pdf")),
        )
    with pytest.raises(InputValidationError):
        await svc.list_artifact_keys(
            app_name=app_name,
            user_id=adk_user_id,
            session_id="__user__",
        )


@pytest.mark.asyncio
async def test_anchored_compaction_skips_auth_thoughts_closes_stream_and_filters_flush() -> None:
    auth_ev = ADKEvent(
        author="model",
        invocation_id="inv-auth",
        content=types.Content(
            role="model",
            parts=[
                types.Part(
                    function_call=types.FunctionCall(
                        name="adk_request_credential",
                        args={"clientSecret": "SUPER_SECRET_CRED"},
                    )
                )
            ],
        ),
    )
    thought_ev = ADKEvent(
        author="model",
        invocation_id="inv-thought",
        content=types.Content(
            role="model",
            parts=[
                types.Part(text="SECRET_INTERNAL_THOUGHT", thought=True),
                types.Part(text="Public answer."),
            ],
        ),
    )
    formatted = _format_compaction_history([auth_ev, thought_ev])
    assert "SUPER_SECRET_CRED" not in formatted
    assert "SECRET_INTERNAL_THOUGHT" not in formatted
    assert "Public answer." in formatted

    closed = False

    class _ClosingLlm:
        model = "mock-summarizer"

        async def generate_content_async(self, *_args: Any, **_kwargs: Any):
            nonlocal closed
            try:
                yield SimpleNamespace(
                    content=types.Content(
                        role="model", parts=[types.Part.from_text(text="## Summary\nDone.")]
                    ),
                    usage_metadata=None,
                )
                yield SimpleNamespace(
                    content=types.Content(
                        role="model", parts=[types.Part.from_text(text="extra")]
                    ),
                    usage_metadata=None,
                )
            finally:
                closed = True

    summarizer = SaasLlmEventSummarizer(
        llm=_ClosingLlm(),  # type: ignore[arg-type]
        prompt_preset="structured_anchored",
        pre_compaction_memory_flush=True,
    )
    seed_ev = ADKEvent(
        author="model",
        invocation_id="seed-1",
        content=types.Content(
            role="model",
            parts=[types.Part.from_text(text=f"{ANCHORED_SUMMARY_BANNER_PREFIX}\nPrior.")],
        ),
    )
    compact_ev = ADKEvent(
        author="user",
        invocation_id="comp-1",
        actions=EventActions(
            compaction=EventCompaction(
                start_timestamp=1.0,
                end_timestamp=2.0,
                compacted_content=types.Content(
                    role="model", parts=[types.Part.from_text(text="Old summary")]
                ),
            )
        ),
    )
    flushed: list[ADKEvent] = []
    fake_mem = SimpleNamespace(
        add_events_to_memory=AsyncMock(
            side_effect=lambda **kw: flushed.extend(kw["events"])
        )
    )
    with bind_compaction_observer(
        memory_service=fake_mem,
        adk_app_name="app",
        adk_user_id="user",
        adk_session_id="sess",
        memory_enabled=True,
    ) as obs:
        result = await summarizer.maybe_summarize_events(
            events=[seed_ev, compact_ev, auth_ev, thought_ev]
        )
        await obs.drain_pending_tasks()

    assert result is not None
    assert closed is True
    assert flushed == [thought_ev]


@pytest.mark.asyncio
async def test_crash_fix_oauth_refresh_kwarg_oidc_basic_and_lock() -> None:
    # 1. Real async_validate_remote_url is invoked without TypeError (kwarg fix: allow_private=)
    oidc_cfg = AuthConfig(
        auth_scheme=OpenIdConnectWithConfig(
            authorization_endpoint="https://example.com/auth",
            token_endpoint="https://example.com/token",
            token_endpoint_auth_method="client_secret_basic",
        ),
        raw_auth_credential=AuthCredential(
            auth_type=AuthCredentialTypes.OAUTH2,
            oauth2=OAuth2Auth(client_id="cid", client_secret="csec"),
        ),
        credential_key="oidc-key",
    )
    expired_cred = AuthCredential(
        auth_type=AuthCredentialTypes.OAUTH2,
        oauth2=OAuth2Auth(
            client_id="cid",
            client_secret="csec",
            access_token="old",
            refresh_token="rt",
            expires_at=1,
        ),
    )
    seen_requests: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        return httpx.Response(
            200,
            json={"access_token": "fresh-tok", "refresh_token": "rt2", "expires_in": 3600},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        refreshed = await refresh_oauth2_credential(
            oidc_cfg, expired_cred, http_client=client
        )
    assert refreshed is not None
    assert refreshed.oauth2 is not None
    assert refreshed.oauth2.access_token == "fresh-tok"
    assert seen_requests[0].headers.get("authorization", "").startswith("Basic ")
    assert b"client_secret=" not in seen_requests[0].content

    # 2. Concurrent refresh calls share one lock and refresh only once
    oauth_cfg = AuthConfig(
        auth_scheme=OAuth2(
            flows=OAuthFlows(
                authorizationCode=OAuthFlowAuthorizationCode(
                    authorizationUrl="https://example.com/authorize",
                    tokenUrl="https://example.com/token",
                    scopes={},
                )
            )
        ),
        credential_key="lock-key",
    )
    state_holder: dict[str, AuthCredential] = {"cred": expired_cred}
    refresh_calls = 0

    async def _load(_cfg: Any, _ctx: Any) -> AuthCredential:
        return state_holder["cred"]

    async def _save(cfg: Any, _ctx: Any) -> None:
        if cfg.exchanged_auth_credential is not None:
            state_holder["cred"] = cfg.exchanged_auth_credential

    async def _refresher(_cfg: Any, _cred: Any) -> AuthCredential:
        nonlocal refresh_calls
        refresh_calls += 1
        await asyncio.sleep(0.05)
        return AuthCredential(
            auth_type=AuthCredentialTypes.OAUTH2,
            oauth2=OAuth2Auth(access_token="tok-once", refresh_token="rt2", expires_at=9999999999),
        )

    cred_svc = SimpleNamespace(load_credential=_load, save_credential=_save)
    r1, r2 = await asyncio.gather(
        _load_and_refresh_from_service(cred_svc, oauth_cfg, SimpleNamespace(), refresh_handler=_refresher),
        _load_and_refresh_from_service(cred_svc, oauth_cfg, SimpleNamespace(), refresh_handler=_refresher),
    )
    assert refresh_calls == 1
    assert r1 is not None and r2 is not None
    assert r1.oauth2.access_token == "tok-once"
    assert r2.oauth2.access_token == "tok-once"


@pytest.mark.asyncio
async def test_crash_fix_dream_review_default_llm_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_id = uuid.uuid4()
    user_id = uuid.uuid4()
    mem_row = SimpleNamespace(
        id=uuid.uuid4(),
        content="User prefers concise answers.",
        category="preference",
        importance=1.0,
        updated_at=None,
    )

    class _FakeDbSession:
        async def __aenter__(self) -> "_FakeDbSession":
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            return None

        async def scalars(self, *_args: Any) -> Any:
            return SimpleNamespace(all=lambda: [mem_row])

    fake_db = SimpleNamespace(session=lambda **_kw: _FakeDbSession())
    svc = PostgresMemoryService(
        db_manager=fake_db,  # type: ignore[arg-type]
        settings=Settings(environment="development"),
    )
    monkeypatch.setattr(svc, "get_user_profile", AsyncMock(return_value=None))
    monkeypatch.setattr(svc, "upsert_user_profile", AsyncMock())
    monkeypatch.setattr(
        svc, "_resolve_byok_credentials", AsyncMock(return_value=("sk-test", None))
    )
    monkeypatch.setattr(
        "saas_agent.memory_engine.postgres_memory_service.resolve_app_default_model",
        AsyncMock(return_value=("openai", "gpt-4o-mini")),
    )
    llm_invoked = False

    class _FakeLlm:
        model = "gpt-4o-mini"

        async def generate_content_async(self, *_args: Any, **_kwargs: Any):
            nonlocal llm_invoked
            llm_invoked = True
            yield SimpleNamespace(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part.from_text(
                            text='{"profile":{"summary":"Concise user"},"merge_groups":[],"delete_ids":[]}'
                        )
                    ],
                )
            )

    resolve_mock = MagicMock(return_value=_FakeLlm())
    monkeypatch.setattr(
        "saas_agent.memory_engine.postgres_memory_service.resolve_adk_model",
        resolve_mock,
    )
    res = await svc.run_dream_review_for_user(app_id=app_id, user_id=user_id, llm=None)
    assert llm_invoked is True
    assert resolve_mock.called
    assert resolve_mock.call_args.kwargs["api_key"] == "sk-test"
    assert res["status"] == "completed"


def test_crash_fix_load_skills_from_dir_list_and_async_mcp_progress(tmp_path: Path) -> None:
    skill_dir = tmp_path / "demo-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: Demo\n---\nDo demo.\n",
        encoding="utf-8",
    )
    loaded = build_adk_skill_from_spec({"source": "skills_dir"}, skills_dir=tmp_path)
    assert len(loaded) == 1
    assert loaded[0].name == "demo-skill"

    # Async progress callback must be treated as ProgressFnT, NOT ProgressCallbackFactory
    fake_tool = SimpleNamespace(
        name="demo_tool",
        _progress_callback=_default_log_progress_callback,
    )
    resolved = McpTool._resolve_progress_callback(fake_tool, SimpleNamespace())
    assert resolved is _default_log_progress_callback
