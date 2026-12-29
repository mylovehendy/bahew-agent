"""Tests for server-injected `system:*` identity state and `OpenAPIToolset` header state mapping."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from saas_agent.agent_runtime.mcp_skills import _build_openapi_header_provider, build_openapi_toolset
from saas_agent.event_engine.sanitizer import AGUIEventSanitizer, filter_inbound_client_state


def test_openapi_header_provider_merges_static_and_system_state() -> None:
    provider = _build_openapi_header_provider(
        {
            "headers": {"X-Internal-Secret": "sec-123"},
            "forward_app_headers": True,
            "header_state_mapping": {"X-Custom-User": "system:external_sub"},
        }
    )
    assert provider is not None
    ctx = SimpleNamespace(
        state={
            "system:app_id": "app-uuid-1",
            "system:user_id": "user-uuid-2",
            "system:external_sub": "demo_u_42",
        }
    )
    headers = provider(ctx)
    assert headers == {
        "X-Internal-Secret": "sec-123",
        "X-App-Id": "app-uuid-1",
        "X-User-Id": "user-uuid-2",
        "X-User-Sub": "demo_u_42",
        "X-Custom-User": "demo_u_42",
    }


def test_client_cannot_spoof_or_read_system_identity_state() -> None:
    inbound = filter_inbound_client_state(
        {
            "system:external_sub": "demo_u_99999",
            "system:user_id": "spoofed",
            "user:locale": "zh-CN",
        },
        allowed_user_keys=frozenset({"user:locale"}),
    )
    assert "system:external_sub" not in inbound
    assert "system:user_id" not in inbound
    assert inbound == {"user:locale": "zh-CN"}

    sanitizer = AGUIEventSanitizer(allowed_scoped_state_keys=frozenset({"user:locale"}))
    from ag_ui.core import EventType, StateSnapshotEvent

    snap = StateSnapshotEvent(
        type=EventType.STATE_SNAPSHOT,
        snapshot={
            "system:external_sub": "demo_u_42",
            "system:user_id": "user-uuid-2",
            "user:locale": "zh-CN",
        },
    )
    emitted = sanitizer.process_event(snap)
    assert len(emitted) == 1
    assert emitted[0].snapshot == {"user:locale": "zh-CN"}


@pytest.mark.asyncio
async def test_build_openapi_toolset_with_header_state_mapping() -> None:
    ts = build_openapi_toolset(
        {
            "spec_dict": {
                "openapi": "3.0.0",
                "info": {"title": "DemoAppInternal", "version": "1.0.0"},
                "servers": [{"url": "https://appapi.example.com"}],
                "paths": {
                    "/internal/demo/entries/search": {
                        "get": {
                            "operationId": "search_journal_entries",
                            "summary": "Search user journal entries",
                            "responses": {"200": {"description": "OK"}},
                        }
                    }
                },
            },
            "headers": {"X-Internal-Secret": "sec-123"},
            "header_state_mapping": {"X-User-Sub": "system:external_sub"},
        }
    )
    tools = await ts.get_tools()
    assert len(tools) == 1
    assert tools[0]._header_provider is not None
    got = tools[0]._header_provider(SimpleNamespace(state={"system:external_sub": "demo_u_42"}))
    assert got == {"X-Internal-Secret": "sec-123", "X-User-Sub": "demo_u_42"}


def test_agent_write_rejects_registered_tool_ids_typo_without_breaking_legacy_spec() -> None:
    """Reject `registered_tool_ids` on write payloads while keeping legacy AgentNodeSpec readable."""
    from pydantic import ValidationError

    from saas_agent.agent_runtime.agent_spec import (
        AgentNodeSpec,
        validate_agent_config_payload,
    )
    from saas_agent.api_gateway.routers.agents import (
        CreateAgentRequest,
        UpdateAgentRequest,
    )
    from saas_agent.domain.exceptions import DomainError

    with pytest.raises(ValidationError) as create_exc:
        CreateAgentRequest(
            slug="typo-bot",
            name="Typo Bot",
            config={"registered_tool_ids": ["id-1"]},
        )
    assert "registered_tool_slugs" in str(create_exc.value)

    with pytest.raises(ValidationError) as update_exc:
        UpdateAgentRequest(config={"registered_tool_ids": ["id-1"]})
    assert "registered_tool_slugs" in str(update_exc.value)

    with pytest.raises(DomainError) as nested_exc:
        validate_agent_config_payload(
            config={"sub_agents": [{"name": "child", "registered_tool_ids": ["id-1"]}]}
        )
    assert "registered_tool_slugs" in str(nested_exc.value)

    legacy = AgentNodeSpec.model_validate(
        {"name": "legacy_bot", "registered_tool_ids": ["id-1"]}
    )
    assert legacy.name == "legacy_bot"


@pytest.mark.asyncio
async def test_provision_scripts_and_openapi_tool_hydration_use_registered_tool_slugs(
    monkeypatch,
) -> None:
    """Verify provision scripts reference tool slugs and `_hydrate_registered_tools` loads OpenAPI tools."""
    import importlib.util
    from datetime import datetime, timezone
    from pathlib import Path
    import uuid

    from saas_agent.domain.models import AgentModel, ToolRegistrationModel
    from saas_agent.worker.executor import RunExecutionCoordinator

    scripts_dir = Path(__file__).resolve().parents[2] / "scripts"

    def _load_script(filename: str):
        spec = importlib.util.spec_from_file_location(filename[:-3], scripts_dir / filename)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    prov_demo = _load_script("provision_demo.py")
    demo_specs = prov_demo.build_agent_specs("kb-1", prov_demo.OPENAPI_TOOL_SLUG, None, None)
    demo_assistant = next(s for s in demo_specs if s["slug"] == "demo-assistant")
    assert demo_assistant["config"]["registered_tool_slugs"] == [prov_demo.OPENAPI_TOOL_SLUG]
    for s in demo_specs:
        assert "registered_tool_ids" not in s["config"]

    oa_spec_dict = prov_demo.build_openapi_spec("https://appapi.example.com")
    ts = build_openapi_toolset({"spec_dict": oa_spec_dict})
    tool_names = [t.name for t in await ts.get_tools()]
    assert "search_demo_items" in tool_names

    app_id = uuid.uuid4()
    tool_row = ToolRegistrationModel(
        id=uuid.uuid4(),
        app_id=app_id,
        slug=prov_demo.OPENAPI_TOOL_SLUG,
        name="Acme Demo Context",
        kind="openapi",
        config={"headers": {"X-Internal-Secret": "sec"}, "spec_dict": oa_spec_dict},
        is_enabled=True,
    )

    class _StubToolRepo:
        def __init__(self, _session) -> None:
            pass

        async def list_tools_by_slugs(self, req_app_id, slugs):
            assert req_app_id == app_id
            assert slugs == [prov_demo.OPENAPI_TOOL_SLUG]
            return [tool_row]

    monkeypatch.setattr("saas_agent.worker.executor.ToolRepository", _StubToolRepo)

    now = datetime.now(timezone.utc)
    agent_model = AgentModel(
        id=uuid.uuid4(),
        app_id=app_id,
        slug="demo-assistant",
        name="Demo Catalog Assistant",
        description="desc",
        template_type="llm_assistant",
        system_instruction="sys",
        model_provider="gemini",
        model_name="gemini-2.5-flash",
        temperature=0.45,
        enabled_tools=["get_current_time"],
        mcp_servers=[],
        skills=[],
        plugins=[],
        memory_enabled=True,
        version=1,
        publish_status="published",
        published_version=1,
        is_active=True,
        config={"registered_tool_slugs": [prov_demo.OPENAPI_TOOL_SLUG]},
        created_at=now,
        updated_at=now,
    )
    hydrated = await RunExecutionCoordinator._hydrate_registered_tools(
        SimpleNamespace(), None, app_id=app_id, agent_model=agent_model
    )
    openapi_tools = (hydrated.config or {}).get("openapi_tools") or []
    assert len(openapi_tools) == 1
    assert "/internal/demo/items/search" in openapi_tools[0]["spec_dict"]["paths"]
