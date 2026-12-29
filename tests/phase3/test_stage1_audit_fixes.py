"""Stage 1 Regression Tests: Security Boundaries, MCP Lease, Plugin Lifecycle & Recovery."""

from __future__ import annotations

import asyncio
import socket
from types import SimpleNamespace
from typing import Any
import uuid

from google.adk import Runner
from google.adk.apps import App
from google.adk.events.event import Event as ADKEvent
from google.adk.agents.mcp_instruction_provider import McpInstructionProvider
from google.adk.plugins import BasePlugin
from google.adk.sessions import InMemorySessionService
from google.adk.tools import LongRunningFunctionTool
from google.adk.tools.authenticated_function_tool import AuthenticatedFunctionTool
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.function_tool import FunctionTool
from google.adk.tools.mcp_tool import McpToolset
from google.adk.tools.openapi_tool import OpenAPIToolset
import pytest

from saas_agent.agent_runtime.mcp_skills import (
    _PooledMcpToolset,
    build_mcp_connection_params,
    build_mcp_toolset,
    build_openapi_toolset,
    build_toolbox_toolset,
    resolve_skills_and_mcp_tools,
    validate_remote_url,
)
from saas_agent.agent_runtime.plugins import (
    AguiProtocolBridgePlugin,
    SubagentEventTracker,
    TokenUsageTotals,
    UsageMeteringPlugin,
    resolve_plugins,
)
from saas_agent.agent_runtime.runner_adapter import (
    ADKRunnerAdapter,
    register_langgraph,
)
from saas_agent.agent_runtime.session_adapter import AppScopedSessionAdapter
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError, PermissionDeniedError
from saas_agent.domain.models import AdkSessionBindingModel, AgentModel


def _make_agent(
    *,
    app_id: uuid.UUID,
    agent_id: uuid.UUID,
    version: int = 1,
    mcp_servers: list[dict[str, Any]] | None = None,
    config: dict[str, Any] | None = None,
    template_type: str = "llm_assistant",
) -> AgentModel:
    return AgentModel(
        id=agent_id,
        app_id=app_id,
        slug=f"s1-agent-{agent_id.hex[:6]}",
        name="Stage 1 Agent",
        template_type=template_type,
        model_provider="mock",
        model_name="mock-fast",
        system_instruction="Be concise.",
        enabled_tools=[],
        skills=[],
        mcp_servers=mcp_servers or [],
        plugins=[],
        config=config or {"enable_agui_frontend_tools": False},
        version=version,
    )


def test_stage1_ssrf_cannot_be_bypassed_by_tenant_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tenant `allow_private_network_access=True` must not override server SSRF policy."""
    prod_settings = Settings(
        environment="production",
        jwt_secret_key="x" * 40,
        master_encryption_key="m" * 40,
        allow_private_mcp_urls=False,
    )

    with pytest.raises(PermissionDeniedError):
        build_mcp_connection_params(
            {
                "name": "evil-mcp",
                "url": "http://127.0.0.1:8080/mcp",
                "allow_private_network_access": True,
            },
            allow_private_urls=False,
        )

    with pytest.raises(PermissionDeniedError):
        validate_remote_url("http://[::ffff:127.0.0.1]:8080/mcp", allow_private=False)

    # DNS resolution pointing to metadata/loopback must also be blocked when not allowed
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, **kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 0))
        ],
    )
    with pytest.raises(PermissionDeniedError):
        validate_remote_url("https://rebind.attacker.example/mcp", allow_private=False)
    monkeypatch.undo()

    oa_ts = build_openapi_toolset(
        {
            "spec_dict": {
                "openapi": "3.0.0",
                "info": {"title": "Private", "version": "1.0.0"},
                "servers": [{"url": "http://127.0.0.1:9000"}],
                "paths": {
                    "/p": {
                        "get": {
                            "operationId": "p_get",
                            "responses": {"200": {"description": "ok"}},
                        }
                    }
                },
            },
            "allow_private_network_access": True,
        },
        allow_private_urls=False,
    )
    assert isinstance(oa_ts, OpenAPIToolset)
    assert oa_ts._allow_private_network_access is False

    with pytest.raises(PermissionDeniedError):
        build_toolbox_toolset(
            {
                "server_url": "http://10.0.0.5:5000",
                "allow_private_network_access": True,
            },
            allow_private_urls=False,
        )

    with pytest.raises(PermissionDeniedError):
        resolve_skills_and_mcp_tools(
            [],
            [
                {
                    "name": "evil-mcp",
                    "url": "http://192.168.1.10/mcp",
                    "allow_private_network_access": True,
                }
            ],
            settings=prod_settings,
        )

    session_adapter = AppScopedSessionAdapter(prod_settings)
    adapter = ADKRunnerAdapter(session_adapter=session_adapter, settings=prod_settings)
    with pytest.raises(PermissionDeniedError):
        adapter._build_instruction(
            "fallback",
            {
                "mcp_instruction": {
                    "url": "http://127.0.0.1:8080/mcp",
                    "prompt_name": "p",
                    "allow_private_network_access": True,
                }
            },
        )
    # Public URL works for McpInstructionProvider even in production
    inst = adapter._build_instruction(
        "fallback",
        {
            "mcp_instruction": {
                "url": "https://mcp.example.com/mcp",
                "prompt_name": "p",
            }
        },
    )
    assert isinstance(inst, McpInstructionProvider)


@pytest.mark.asyncio
async def test_stage1_mcp_pool_lease_defers_force_close_until_inflight_run_exits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LRU eviction or invalidation must not close `_PooledMcpToolset` while a lease is held."""
    settings = Settings(agent_blueprint_cache_size=2)
    session_adapter = AppScopedSessionAdapter(settings)
    adapter = ADKRunnerAdapter(session_adapter=session_adapter, settings=settings)

    force_close_count = 0

    async def _tracked_super_close(self_ts: McpToolset) -> None:
        nonlocal force_close_count
        del self_ts
        force_close_count += 1

    monkeypatch.setattr(McpToolset, "close", _tracked_super_close)

    app_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    m1 = _make_agent(
        app_id=app_id,
        agent_id=agent_id,
        version=1,
        mcp_servers=[{"name": "remote", "url": "https://mcp.example.com/mcp"}],
    )
    m2 = _make_agent(
        app_id=app_id,
        agent_id=agent_id,
        version=2,
        mcp_servers=[{"name": "remote", "url": "https://mcp.example.com/mcp"}],
    )

    tree_v1 = adapter.build_adk_agent_tree(m1)
    assert any(isinstance(t, _PooledMcpToolset) for t in getattr(tree_v1, "tools", ()))

    with adapter.acquire_blueprint_lease(tree_v1):
        # Bumping version retires v1 while Run A holds a lease
        tree_v2 = adapter.build_adk_agent_tree(m2)
        assert tree_v2 is not tree_v1
        await asyncio.sleep(0)
        assert force_close_count == 0

    # Once active lease exits, deferred cleanup triggers force_close
    await asyncio.sleep(0.05)
    assert force_close_count == 1

    await adapter.close()
    assert force_close_count == 2
    await session_adapter.close()


def test_stage1_resolve_plugins_keeps_runtime_metering_and_bridge() -> None:
    """User/default plugins with the same name must not silently drop runtime extra_plugins."""
    real_totals = TokenUsageTotals()
    real_tracker = SubagentEventTracker(root_agent_name="root")
    plugins = resolve_plugins(
        ["usage_metering", "agui_protocol_bridge_plugin"]
        if False
        else [
            "usage_metering",
            AguiProtocolBridgePlugin(tracker=SubagentEventTracker(root_agent_name="decoy")),
        ],
        default_plugins=["usage_metering"],
        extra_plugins=[
            UsageMeteringPlugin(totals=real_totals),
            AguiProtocolBridgePlugin(tracker=real_tracker),
        ],
    )
    by_name = {p.name: p for p in plugins}
    assert len(plugins) == 2
    assert isinstance(by_name["usage_metering_plugin"], UsageMeteringPlugin)
    assert by_name["usage_metering_plugin"].totals is real_totals
    assert isinstance(by_name["agui_protocol_bridge_plugin"], AguiProtocolBridgePlugin)
    assert by_name["agui_protocol_bridge_plugin"].tracker is real_tracker


class _SpyClosePlugin(BasePlugin):
    def __init__(self, name: str = "spy_close_plugin") -> None:
        super().__init__(name=name)
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1


@pytest.mark.asyncio
async def test_stage1_direct_runner_closes_plugins_once_and_eval_closes_app_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`close_runner` closes plugins once for both Direct Runner and ADKAgent skip mode."""
    from google.adk.agents import LlmAgent

    settings = Settings()
    session_adapter = AppScopedSessionAdapter(settings)
    adapter = ADKRunnerAdapter(session_adapter=session_adapter, settings=settings)

    # Case 1: Direct Runner (plugin_manager._skip_closing_plugins == False)
    spy_direct = _SpyClosePlugin("spy_direct")
    app_direct = App(
        name="app_direct",
        root_agent=LlmAgent(name="root_direct", model="gemini-2.5-flash"),
        plugins=[spy_direct],
    )
    runner_direct = Runner(app=app_direct, session_service=InMemorySessionService())
    await adapter.close_runner(runner_direct, app_direct)
    assert spy_direct.close_calls == 1

    # Case 2: ADKAgent-managed Runner (_skip_closing_plugins == True)
    spy_skip = _SpyClosePlugin("spy_skip")
    app_skip = App(
        name="app_skip",
        root_agent=LlmAgent(name="root_skip", model="gemini-2.5-flash"),
        plugins=[spy_skip],
    )
    runner_skip = Runner(app=app_skip, session_service=InMemorySessionService())
    runner_skip.plugin_manager.set_skip_closing_plugins(True)
    await adapter.close_runner(runner_skip, app_skip)
    assert spy_skip.close_calls == 1

    # Case 3: close_app_resources closes plugins and unpooled toolsets, skips _PooledMcpToolset
    unpooled_closes = 0
    pooled_closes = 0

    async def _tracked_close(self_ts: McpToolset) -> None:
        nonlocal unpooled_closes, pooled_closes
        if isinstance(self_ts, _PooledMcpToolset):
            pooled_closes += 1
        else:
            unpooled_closes += 1

    monkeypatch.setattr(McpToolset, "close", _tracked_close)
    unpooled_ts = build_mcp_toolset({"url": "https://mcp.example.com/mcp"}, pooled=False)
    pooled_ts = build_mcp_toolset({"url": "https://mcp.example.com/mcp"}, pooled=True)
    spy_eval = _SpyClosePlugin("spy_eval")
    app_eval = App(
        name="app_eval",
        root_agent=LlmAgent(
            name="root_eval",
            model="gemini-2.5-flash",
            tools=[unpooled_ts, pooled_ts],
        ),
        plugins=[spy_eval],
    )
    await adapter.close_app_resources(app_eval)
    assert unpooled_closes == 1
    assert pooled_closes == 0
    assert spy_eval.close_calls == 1

    await adapter.close()
    await session_adapter.close()


@pytest.mark.asyncio
async def test_stage1_require_confirmation_preserves_lro_and_auth_tool_subclasses() -> None:
    """`_apply_require_confirmation` keeps LongRunning/Authenticated/BaseTool subclasses intact."""
    from google.adk.auth.auth_credential import AuthCredential, AuthCredentialTypes
    from google.adk.auth.auth_tool import AuthConfig

    def _lro_fn(q: str) -> str:
        return q

    def _auth_fn(x: str) -> str:
        return x

    class _CustomBaseTool(BaseTool):
        def __init__(self) -> None:
            super().__init__(name="custom_base", description="custom")

    lro_tool = LongRunningFunctionTool(_lro_fn)
    auth_cfg = AuthConfig(
        auth_scheme={"type": "http", "scheme": "bearer"},
        raw_auth_credential=AuthCredential(auth_type=AuthCredentialTypes.HTTP),
    )
    auth_tool = AuthenticatedFunctionTool(func=_auth_fn, auth_config=auth_cfg)
    custom_tool = _CustomBaseTool()

    updated = ADKRunnerAdapter._apply_require_confirmation(
        [lro_tool, auth_tool, custom_tool],
        ["_lro_fn", "_auth_fn", "custom_base"],
    )
    u_lro, u_auth, u_custom = updated
    assert isinstance(u_lro, LongRunningFunctionTool)
    assert u_lro is not lro_tool
    assert getattr(u_lro, "is_long_running", False) is True
    assert bool(lro_tool._require_confirmation) is False
    assert await u_lro.check_require_confirmation({}, SimpleNamespace()) is True

    assert isinstance(u_auth, AuthenticatedFunctionTool)
    assert u_auth is not auth_tool
    assert u_auth._credentials_manager is auth_tool._credentials_manager
    assert "credential" in u_auth._ignore_params
    assert await u_auth.check_require_confirmation({}, SimpleNamespace()) is True

    assert isinstance(u_custom, _CustomBaseTool)
    assert await u_custom.check_require_confirmation({}, SimpleNamespace()) is True


@pytest.mark.asyncio
async def test_stage1_extract_latest_invocation_id_skips_state_update_and_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`extract_latest_invocation_id` must skip both `agui-history-` and `state_update_`."""
    settings = Settings()
    session_adapter = AppScopedSessionAdapter(settings)
    adapter = ADKRunnerAdapter(session_adapter=session_adapter, settings=settings)

    fake_session = SimpleNamespace(
        state={},
        events=[
            ADKEvent(invocation_id="e-real-invocation", author="assistant"),
            ADKEvent(invocation_id="agui-history-0001", author="user"),
            ADKEvent(invocation_id="state_update_abcd1234", author="user"),
        ],
    )

    async def _fake_get_session(**_kw: Any) -> Any:
        return fake_session

    monkeypatch.setattr(session_adapter.adk_db_service, "get_session", _fake_get_session)
    binding = AdkSessionBindingModel(
        app_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        conversation_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        adk_app_name="app_x",
        adk_user_id="user_y",
        adk_session_id="adksess_z",
    )
    assert await adapter.extract_latest_invocation_id(binding) == "e-real-invocation"
    await adapter.close()


def test_stage1_langgraph_registry_app_isolation() -> None:
    """App-scoped LangGraph graphs are isolated from other apps."""
    app_a = uuid.uuid4()
    app_b = uuid.uuid4()

    class _DummyCompiledGraph:
        def invoke(self, x: Any) -> Any:
            return x

        def get_graph(self) -> Any:
            return SimpleNamespace(nodes={}, edges=[])

    register_langgraph("tenant_only_graph", _DummyCompiledGraph(), app_id=app_a)

    settings = Settings()
    session_adapter = AppScopedSessionAdapter(settings)
    adapter = ADKRunnerAdapter(session_adapter=session_adapter, settings=settings)

    agent_b = _make_agent(
        app_id=app_b,
        agent_id=uuid.uuid4(),
        template_type="langgraph_agent",
        config={"graph_name": "tenant_only_graph"},
    )
    with pytest.raises(DomainError, match="not registered"):
        adapter.build_adk_agent_tree(agent_b)
