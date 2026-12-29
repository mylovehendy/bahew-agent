"""Comprehensive tests for A2UI (Agent-to-UI) integration across AG-UI, A2A, and ADK Runtime."""

from __future__ import annotations

import json
from typing import Any

from ag_ui.core import EventType, RunAgentInput, StateSnapshotEvent, UserMessage
from google.adk.tools.function_tool import FunctionTool
import httpx
import pytest

from saas_agent.agent_runtime.a2ui_service import (
    A2UI_ACTIVITY_TYPE,
    A2UI_EXTENSION_URI_V09,
    A2UI_MIME_TYPE,
    BASIC_CATALOG_ID_V09,
    SAAS_UNIVERSAL_CATALOG_ID_V09,
    SAAS_UNIVERSAL_CATALOG_ID_V10,
    SaasA2uiSchemaManager,
    a2ui_messages_to_a2a_parts,
    parse_a2ui_response_parts,
    validate_a2ui_operations,
)
from saas_agent.agent_runtime.agent_spec import validate_agent_config_payload
from saas_agent.agent_runtime.model_router import DeterministicMockLlm
from saas_agent.domain.exceptions import DomainError, PermissionDeniedError
from saas_agent.event_engine.sanitizer import AGUIEventSanitizer
from tests.conftest import parse_sse_frames


async def _bootstrap_app_and_user(
    client: httpx.AsyncClient, slug: str
) -> tuple[dict[str, Any], dict[str, str], dict[str, str]]:
    app_resp = await client.post(
        "/v1/apps",
        json={"slug": slug, "name": f"A2UI App {slug}"},
    )
    assert app_resp.status_code == 201, app_resp.text
    app_data = app_resp.json()
    app_headers = {"X-API-Key": app_data["api_key"]}

    tok_resp = await client.post(
        "/v1/apps/users/exchange-token",
        headers=app_headers,
        json={"external_sub": f"user-{slug}", "display_name": "A2UI User"},
    )
    assert tok_resp.status_code == 200, tok_resp.text
    user_headers = {"Authorization": f"Bearer {tok_resp.json()['access_token']}"}
    return app_data, app_headers, user_headers


def test_a2ui_universal_catalog_validates_forms_cards_charts_tables_v09_and_v10() -> None:
    """Verify v0.9 & 1.0 Universal Catalogs validate Form, KpiCard, Chart, Table, ProgressBar, Badge, CodeBlock."""
    ops_v09 = [
        {
            "version": "v0.9",
            "createSurface": {
                "surfaceId": "exec_overview",
                "catalogId": SAAS_UNIVERSAL_CATALOG_ID_V09,
            },
        },
        {
            "version": "v0.9",
            "updateComponents": {
                "surfaceId": "exec_overview",
                "components": [
                    {
                        "id": "root",
                        "component": "Column",
                        "children": ["kpi_row", "rev_chart", "orders_tbl", "cfg_form", "meta_code"],
                    },
                    {"id": "kpi_row", "component": "Row", "children": ["kpi_1", "status_badge", "goal_bar"]},
                    {
                        "id": "kpi_1",
                        "component": "KpiCard",
                        "title": "ARR",
                        "value": 125000,
                        "prefix": "$",
                        "delta": "+18%",
                        "trend": "up",
                        "status": "success",
                    },
                    {"id": "status_badge", "component": "Badge", "text": "Healthy", "variant": "success"},
                    {"id": "goal_bar", "component": "ProgressBar", "label": "Q4 Goal", "value": 82, "max": 100},
                    {
                        "id": "rev_chart",
                        "component": "Chart",
                        "title": "Monthly Trend",
                        "chartType": "area",
                        "xField": "month",
                        "yField": "revenue",
                        "data": {"path": "/series"},
                    },
                    {
                        "id": "orders_tbl",
                        "component": "Table",
                        "title": "Accounts",
                        "columns": [{"key": "name", "title": "Account"}, {"key": "arr", "title": "ARR", "align": "right"}],
                        "rows": {"path": "/accounts"},
                    },
                    {
                        "id": "cfg_form",
                        "component": "Form",
                        "title": "Filter",
                        "children": ["fld_q", "fld_range", "fld_date", "btn_apply"],
                        "submitAction": {"event": {"name": "apply_filter"}},
                    },
                    {"id": "fld_q", "component": "TextField", "label": "Search", "value": {"path": "/filter/q"}},
                    {"id": "fld_range", "component": "Slider", "label": "Min ARR", "min": 0, "max": 100000, "value": {"path": "/filter/minArr"}},
                    {"id": "fld_date", "component": "DateTimeInput", "label": "Since", "value": {"path": "/filter/since"}},
                    {"id": "btn_apply", "component": "Button", "child": "btn_txt", "variant": "primary", "action": {"event": {"name": "apply_filter"}}},
                    {"id": "btn_txt", "component": "Text", "text": "Apply"},
                    {"id": "meta_code", "component": "CodeBlock", "language": "json", "code": "{\"ok\": true}"},
                ],
            },
        },
        {
            "version": "v0.9",
            "updateDataModel": {
                "surfaceId": "exec_overview",
                "path": "/",
                "value": {
                    "series": [{"month": "Jan", "revenue": 40000}, {"month": "Feb", "revenue": 52000}],
                    "accounts": [{"name": "Acme", "arr": 50000}],
                    "filter": {"q": "", "minArr": 10000, "since": "2026-01-01"},
                },
            },
        },
    ]
    res_09 = validate_a2ui_operations(ops_v09)
    assert res_09["valid"], res_09

    ops_v10 = [
        {
            "version": "1.0",
            "createSurface": {
                "surfaceId": "exec_v1",
                "catalogId": SAAS_UNIVERSAL_CATALOG_ID_V10,
                "components": [
                    {"id": "root", "component": "Column", "children": ["kpi_1", "rev_chart", "tbl_1"]},
                    {"id": "kpi_1", "component": "KpiCard", "title": "MRR", "value": "$48,200", "trend": "up"},
                    {
                        "id": "rev_chart",
                        "component": "Chart",
                        "chartType": "pie",
                        "xField": "seg",
                        "yField": "pct",
                        "data": {"@path": "/segments"},
                    },
                    {
                        "id": "tbl_1",
                        "component": "Table",
                        "columns": [{"key": "seg", "title": "Segment"}],
                        "rows": {"@path": "/segments"},
                    },
                ],
                "dataModel": {"segments": [{"seg": "Enterprise", "pct": 70}, {"seg": "SMB", "pct": 30}]},
            },
        }
    ]
    res_10 = validate_a2ui_operations(ops_v10)
    assert res_10["valid"], res_10


def test_a2ui_schema_manager_pruning_custom_catalogs_and_security() -> None:
    """Verify prompt generation, allowed_components pruning, custom catalogs, and path guard."""
    mgr = SaasA2uiSchemaManager(
        catalog="universal",
        protocol_version="v0.9",
        allowed_components=["Column", "Card", "Text", "Chart", "Table"],
    )
    prompt = mgr.generate_system_prompt(
        role_description="Analytics Agent",
        workflow_description="Render charts and tables.",
        ui_description="Prefer Chart and Table.",
        include_schema=True,
        include_examples=True,
    )
    assert "Analytics Agent" in prompt
    assert "Chart" in prompt
    assert "Table" in prompt
    assert "Slider" not in mgr.get_selected_catalog().components

    # Custom inline catalog works cleanly
    custom_mgr = SaasA2uiSchemaManager(
        catalog="custom",
        protocol_version="v0.9",
        custom_catalogs=[
            {
                "catalogId": "https://example.com/custom.json",
                "protocolVersion": "v0.9",
                "components": {
                    "MetricTile": {
                        "type": "object",
                        "properties": {
                            "component": {"const": "MetricTile"},
                            "label": {"type": "string"},
                        },
                        "required": ["component", "label"],
                    }
                },
            }
        ],
    )
    assert custom_mgr.supported_catalog_ids == ["https://example.com/custom.json"]

    # Filesystem catalog path is blocked by default
    with pytest.raises(PermissionDeniedError):
        SaasA2uiSchemaManager(
            catalog="custom",
            custom_catalogs=[{"catalog_path": "/etc/passwd"}],
        )

    # Agent config validation rejects invalid protocol version
    with pytest.raises(DomainError):
        validate_agent_config_payload(
            config={"a2ui": {"enabled": True, "protocol_version": "0.1"}}
        )


def test_a2ui_dynamic_catalog_negotiation_and_sanitizer_strips_system_prefix() -> None:
    """Verify client capabilities select BasicCatalog vs UniversalCatalog and system:* state never leaks."""
    mgr = SaasA2uiSchemaManager(catalog="universal", protocol_version="v0.9")
    selected_basic = mgr.get_selected_catalog(
        client_ui_capabilities={"v0.9": {"supportedCatalogIds": [BASIC_CATALOG_ID_V09]}}
    )
    assert selected_basic.catalog_id == BASIC_CATALOG_ID_V09

    selected_uni = mgr.get_selected_catalog(
        client_ui_capabilities={"v0.9": {"supportedCatalogIds": [SAAS_UNIVERSAL_CATALOG_ID_V09]}}
    )
    assert selected_uni.catalog_id == SAAS_UNIVERSAL_CATALOG_ID_V09

    sanitizer = AGUIEventSanitizer()
    snap = StateSnapshotEvent(
        type=EventType.STATE_SNAPSHOT,
        snapshot={
            "system:a2ui_enabled": True,
            "system:a2ui_catalog": {"catalogId": "secret"},
            "visible_key": "ok",
        },
    )
    out = sanitizer.process_event(snap)
    assert len(out) == 1
    assert out[0].snapshot == {"visible_key": "ok"}


def test_a2ui_parse_and_a2a_datapart_conversion() -> None:
    """Verify `<a2ui-json>` parsing and A2A DataPart conversion with `application/json+a2ui`."""
    mgr = SaasA2uiSchemaManager(catalog="universal", protocol_version="v0.9")
    sample_ops = [
        {"version": "v0.9", "createSurface": {"surfaceId": "s1", "catalogId": SAAS_UNIVERSAL_CATALOG_ID_V09}},
        {
            "version": "v0.9",
            "updateComponents": {
                "surfaceId": "s1",
                "components": [{"id": "root", "component": "Text", "text": "Hello A2UI"}],
            },
        },
    ]
    raw = f"Summary text.\n<a2ui-json>\n{json.dumps(sample_ops)}\n</a2ui-json>"
    texts, msgs, errs = parse_a2ui_response_parts(
        raw, catalogs=[mgr.get_selected_catalog()]
    )
    assert errs == []
    assert texts == ["Summary text."]
    assert len(msgs) == 2

    parts = a2ui_messages_to_a2a_parts(msgs)
    assert len(parts) == 2
    assert all(p["kind"] == "data" and p["metadata"]["mimeType"] == A2UI_MIME_TYPE for p in parts)


@pytest.mark.asyncio
async def test_a2ui_agui_tool_mode_dashboard_and_form_end_to_end(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify end-to-end AG-UI `tool` mode (`generate_a2ui`) emits `a2ui-surface` and meters tokens."""
    _app, client = app_client
    _app_data, app_headers, user_headers = await _bootstrap_app_and_user(client, "a2ui-tool")

    create_resp = await _app_client_post_agent(
        app_client[1],
        app_headers,
        {
            "slug": "a2ui-tool-agent",
            "name": "A2UI Tool Agent",
            "model_provider": "mock",
            "model_name": "mock-adk-model",
            "config": {
                "a2ui": {
                    "enabled": True,
                    "mode": "tool",
                    "protocol_version": "v0.9",
                    "catalog": "universal",
                    "inference_format": "direct_json",
                }
            },
        },
    )
    agent_id = create_resp["id"]

    # Capabilities & Catalog discovery endpoints
    cap_resp = await app_client[1].get(
        f"/v1/agents/{agent_id}/agui/capabilities", headers=user_headers
    )
    assert cap_resp.status_code == 200, cap_resp.text
    a2ui_cap = cap_resp.json()["custom"]["a2ui"]
    assert a2ui_cap["enabled"] is True
    assert a2ui_cap["mimeType"] == A2UI_MIME_TYPE
    assert "Chart" in a2ui_cap["supportedComponents"]
    assert "Table" in a2ui_cap["supportedComponents"]
    assert "Form" in a2ui_cap["supportedComponents"]
    assert "KpiCard" in a2ui_cap["supportedComponents"]

    cat_resp = await app_client[1].get("/v1/a2ui/catalogs", headers=user_headers)
    assert cat_resp.status_code == 200
    assert cat_resp.json()["count"] == 4

    cat_v1_resp = await app_client[1].get(
        "/v1/a2ui/catalogs/universal?version=1.0", headers=user_headers
    )
    assert cat_v1_resp.status_code == 200
    assert cat_v1_resp.json()["catalogId"] == SAAS_UNIVERSAL_CATALOG_ID_V10
    assert "Chart" in cat_v1_resp.json()["components"]

    # Execute AG-UI streaming endpoint for Dashboard (KpiCard + Chart + Table)
    agui_resp = await app_client[1].post(
        f"/v1/agents/{agent_id}/agui",
        headers={**user_headers, "Accept": "text/event-stream"},
        json={
            "threadId": "thr-a2ui-dash",
            "runId": "run-a2ui-dash",
            "state": {},
            "messages": [{"id": "m1", "role": "user", "content": "[CALL_A2UI_DASHBOARD] Show metrics"}],
            "tools": [],
            "context": [],
            "forwardedProps": {},
        },
    )
    assert agui_resp.status_code == 200, agui_resp.text
    run_id = agui_resp.headers["X-Run-Id"]
    frames = parse_sse_frames(agui_resp.text)
    events = [f["data"] for f in frames if isinstance(f.get("data"), dict)]
    a2ui_snaps = [
        ev
        for ev in events
        if ev.get("type") == "ACTIVITY_SNAPSHOT" and ev.get("activityType") == A2UI_ACTIVITY_TYPE
    ]
    assert len(a2ui_snaps) >= 1, f"Expected a2ui-surface snapshot, got {[e.get('type') for e in events]}"
    ops = a2ui_snaps[-1]["content"]["a2ui_operations"]
    assert validate_a2ui_operations(ops)["valid"] is True
    comp_types = {
        c["component"]
        for op in ops
        if isinstance(op.get("updateComponents"), dict)
        for c in op["updateComponents"]["components"]
    }
    assert {"KpiCard", "Chart", "Table"} <= comp_types

    # Verify subagent tokens were metered into RunModel / RUN_FINISHED usage alongside main agent tokens
    finished_evs = [ev for ev in events if ev.get("type") == "RUN_FINISHED"]
    assert len(finished_evs) == 1
    usage = finished_evs[0].get("usage") or []
    total_toks = (
        sum(int(u.get("totalTokens") or 0) for u in usage if isinstance(u, dict))
        if isinstance(usage, list)
        else int(usage.get("totalTokens") or 0)
    )
    assert total_toks >= 80
    run_resp = await app_client[1].get(f"/v1/runs/{run_id}", headers=user_headers)
    assert run_resp.status_code == 200
    assert run_resp.json()["status"] == "completed"

    # Also verify Form generation in tool mode
    form_resp = await app_client[1].post(
        f"/v1/agents/{agent_id}/agui",
        headers={**user_headers, "Accept": "text/event-stream"},
        json={
            "threadId": "thr-a2ui-form",
            "runId": "run-a2ui-form",
            "state": {},
            "messages": [{"id": "m2", "role": "user", "content": "[CALL_A2UI_FORM] Build setup form"}],
            "tools": [],
            "context": [],
            "forwardedProps": {},
        },
    )
    assert form_resp.status_code == 200
    form_events = [
        f["data"] for f in parse_sse_frames(form_resp.text) if isinstance(f.get("data"), dict)
    ]
    form_snaps = [
        ev
        for ev in form_events
        if ev.get("type") == "ACTIVITY_SNAPSHOT" and ev.get("activityType") == A2UI_ACTIVITY_TYPE
    ]
    assert len(form_snaps) >= 1
    form_ops = form_snaps[-1]["content"]["a2ui_operations"]
    assert validate_a2ui_operations(form_ops)["valid"] is True
    form_comp_types = {
        c["component"]
        for op in form_ops
        if isinstance(op.get("updateComponents"), dict)
        for c in op["updateComponents"]["components"]
    }
    assert {"Form", "TextField", "ChoicePicker", "CheckBox", "Button"} <= form_comp_types


@pytest.mark.asyncio
async def test_a2ui_agui_prompt_mode_v10_and_a2a_datapart_and_console(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify A2UI 1.0 `prompt` mode, A2A AgentCard aggregation + DataPart, and `/console` renderer."""
    _app, client = app_client
    _app_data, app_headers, user_headers = await _bootstrap_app_and_user(client, "a2ui-prompt")

    agent_payload = {
        "slug": "a2ui-prompt-orchestrator",
        "name": "A2UI 1.0 Orchestrator",
        "model_provider": "mock",
        "model_name": "mock-adk-model",
        "config": {
            "a2ui": {
                "enabled": True,
                "mode": "prompt",
                "protocol_version": "1.0",
                "catalog": "universal",
                "accepts_inline_catalogs": True,
            },
            "a2a_agents": [
                {
                    "name": "remote_chart_agent",
                    "agent_card": {
                        "name": "RemoteChart",
                        "url": "https://example.com/a2a",
                        "capabilities": {
                            "extensions": [
                                {
                                    "uri": A2UI_EXTENSION_URI_V09,
                                    "params": {"supportedCatalogIds": ["https://example.com/charts.json"]},
                                }
                            ]
                        },
                    },
                }
            ],
        },
    }
    created = await _app_client_post_agent(app_client[1], app_headers, agent_payload)
    agent_id = created["id"]

    # 1. AgentCard advertises A2UI extension + aggregated subagent catalog + application/json+a2ui outputMode
    card_resp = await app_client[1].get(f"/v1/agents/{agent_id}/agent-card", headers=app_headers)
    assert card_resp.status_code == 200, card_resp.text
    card = card_resp.json()
    assert A2UI_MIME_TYPE in (card.get("defaultOutputModes") or [])
    exts = (card.get("capabilities") or {}).get("extensions") or []
    a2ui_exts = [e for e in exts if str(e.get("uri", "")).startswith("https://a2ui.org/a2a-extension/a2ui/")]
    assert len(a2ui_exts) == 1
    cat_ids = a2ui_exts[0]["params"]["supportedCatalogIds"]
    assert SAAS_UNIVERSAL_CATALOG_ID_V10 in cat_ids
    assert "https://example.com/charts.json" in cat_ids

    # 2. A2A `message/send` with `a2ui_client_capabilities` returns DataPart (`application/json+a2ui`)
    a2a_resp = await app_client[1].post(
        f"/v1/agents/{agent_id}/a2a",
        headers=user_headers,
        json={
            "jsonrpc": "2.0",
            "id": "rpc-a2ui-1",
            "method": "message/send",
            "params": {
                "message": {
                    "role": "user",
                    "parts": [{"kind": "text", "text": "[CALL_A2UI_FORM] Need workspace form"}],
                    "metadata": {
                        "a2ui_client_capabilities": {
                            "1.0": {"supportedCatalogIds": [SAAS_UNIVERSAL_CATALOG_ID_V10]}
                        }
                    },
                }
            },
        },
    )
    assert a2a_resp.status_code == 200, a2a_resp.text
    task_res = a2a_resp.json()["result"]
    assert task_res["status"]["state"] == "completed"
    data_parts = [
        p
        for art in task_res["artifacts"]
        for p in art.get("parts") or []
        if p.get("kind") == "data" and (p.get("metadata") or {}).get("mimeType") == A2UI_MIME_TYPE
    ]
    assert len(data_parts) >= 1
    assert data_parts[0]["data"]["version"] == "1.0"
    assert validate_a2ui_operations([d["data"] for d in data_parts])["valid"] is True

    # 2b. A2A `message/stream` also emits artifact-update with A2UI DataPart (`application/json+a2ui`)
    a2a_stream_resp = await app_client[1].post(
        f"/v1/agents/{agent_id}/a2a",
        headers={**user_headers, "Accept": "text/event-stream"},
        json={
            "jsonrpc": "2.0",
            "id": "rpc-a2ui-stream",
            "method": "message/stream",
            "params": {
                "message": {
                    "role": "user",
                    "parts": [{"kind": "text", "text": "[CALL_A2UI_DASHBOARD] Stream dashboard"}],
                }
            },
        },
    )
    assert a2a_stream_resp.status_code == 200, a2a_stream_resp.text
    stream_frames = [
        f["data"] for f in parse_sse_frames(a2a_stream_resp.text) if isinstance(f.get("data"), dict)
    ]
    stream_a2ui_parts = [
        p
        for fr in stream_frames
        if isinstance(fr.get("result"), dict) and fr["result"].get("kind") == "artifact-update"
        for p in (fr["result"].get("artifact") or {}).get("parts") or []
        if p.get("kind") == "data" and (p.get("metadata") or {}).get("mimeType") == A2UI_MIME_TYPE
    ]
    assert len(stream_a2ui_parts) >= 1

    # 3. AG-UI prompt mode emits A2UI 1.0 `a2ui-surface`
    agui_resp = await app_client[1].post(
        f"/v1/agents/{agent_id}/agui",
        headers={**user_headers, "Accept": "text/event-stream"},
        json={
            "threadId": "thr-a2ui-v1",
            "runId": "run-a2ui-v1",
            "state": {},
            "messages": [{"id": "m1", "role": "user", "content": "[CALL_A2UI_FORM] Build form"}],
            "tools": [],
            "context": [],
            "forwardedProps": {},
        },
    )
    assert agui_resp.status_code == 200
    events = [f["data"] for f in parse_sse_frames(agui_resp.text) if isinstance(f.get("data"), dict)]
    snaps = [
        e for e in events if e.get("type") == "ACTIVITY_SNAPSHOT" and e.get("activityType") == A2UI_ACTIVITY_TYPE
    ]
    assert len(snaps) == 1
    assert snaps[0]["content"]["a2ui_operations"][0]["version"] == "1.0"

    # 4. Fixed-schema backend tool returning `a2ui_operations` also auto-emits `a2ui-surface`
    def fixed_kpi_tool() -> dict[str, Any]:
        return {
            "a2ui_operations": [
                {"version": "v0.9", "createSurface": {"surfaceId": "fixed_kpi", "catalogId": SAAS_UNIVERSAL_CATALOG_ID_V09}},
                {
                    "version": "v0.9",
                    "updateComponents": {
                        "surfaceId": "fixed_kpi",
                        "components": [{"id": "root", "component": "KpiCard", "title": "Uptime", "value": "99.99%"}],
                    },
                },
            ]
        }

    fixed_agent = await _app_client_post_agent(
        app_client[1],
        app_headers,
        {
            "slug": "a2ui-fixed-tool-agent",
            "name": "Fixed A2UI Agent",
            "model_provider": "mock",
            "model_name": "mock-adk-model",
            "config": {},
        },
    )
    conv_resp = await app_client[1].post(
        "/v1/conversations",
        headers=user_headers,
        json={"agent_id": fixed_agent["id"], "title": "Fixed A2UI Conv"},
    )
    assert conv_resp.status_code == 201
    conv_id = conv_resp.json()["id"]

    import uuid as _uuid
    from saas_agent.domain.repositories import AgentRepository

    db_mgr = _app.state.db_manager
    session_adapter = _app.state.session_adapter
    runner_adapter = _app.state.runner_adapter
    app_uuid = _uuid.UUID(fixed_agent["app_id"])
    agent_uuid = _uuid.UUID(fixed_agent["id"])
    conv_uuid = _uuid.UUID(conv_id)
    async with db_mgr.session(app_id=app_uuid) as db_sess:
        agent_model = await AgentRepository(db_sess).get_agent(app_uuid, agent_uuid)
        me_resp = await app_client[1].get("/v1/users/me", headers=user_headers)
        assert me_resp.status_code == 200
        user_uuid = _uuid.UUID(me_resp.json()["id"])
        binding = await session_adapter.ensure_session_for_conversation(
            db_sess,
            app_id=app_uuid,
            user_id=user_uuid,
            conversation_id=conv_uuid,
            agent_id=agent_uuid,
        )

    fixed_events = []
    async for ev in runner_adapter.run_agui_stream(
        agent_model=agent_model,
        session_binding=binding,
        run_input=RunAgentInput(
            thread_id=conv_id,
            run_id="run-fixed-a2ui",
            state={},
            messages=[UserMessage(id="u1", role="user", content="[CALL_TOOL:fixed_kpi_tool|{}]")],
            tools=[],
            context=[],
            forwarded_props={},
        ),
        extra_tools=[FunctionTool(fixed_kpi_tool)],
    ):
        fixed_events.append(ev)

    fixed_snaps = [
        ev
        for ev in fixed_events
        if ev.type == EventType.ACTIVITY_SNAPSHOT and ev.activity_type == A2UI_ACTIVITY_TYPE
    ]
    assert len(fixed_snaps) == 1
    assert fixed_snaps[0].content["a2ui_operations"][1]["updateComponents"]["components"][0]["component"] == "KpiCard"


@pytest.mark.asyncio
async def test_a2ui_v10_defaults_stream_tag_stripping_and_history_cleanup(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    """Verify A2UI defaults to 1.0, strips <a2ui-json>/<a2ui> blocks from streams & history, and forwards props."""
    from ag_ui.core import (
        TextMessageContentEvent,
        TextMessageEndEvent,
        TextMessageStartEvent,
    )
    from saas_agent.agent_runtime.a2ui_service import (
        A2uiStreamTagFilter,
        get_a2ui_a2a_extension_dict,
        normalize_a2ui_protocol_version,
    )
    from saas_agent.agent_runtime.agent_spec import A2uiConfigSpec
    from saas_agent.config import Settings

    # 1. Verify official A2UI 1.0 defaults
    assert Settings().a2ui_default_protocol_version == "1.0"
    assert A2uiConfigSpec().protocol_version == "1.0"
    assert normalize_a2ui_protocol_version(None).value == "1.0"
    assert SaasA2uiSchemaManager().protocol_version.value == "1.0"
    ext = get_a2ui_a2a_extension_dict([SAAS_UNIVERSAL_CATALOG_ID_V10])
    assert ext["uri"].endswith("/v1.0")

    # 2. Verify streaming A2uiStreamTagFilter strips split <a2ui-json> and <a2ui> blocks cleanly
    tag_filter = A2uiStreamTagFilter()
    chunks = [
        "先把手里的事实整理给你看一下:\n\n<a2ui",
        '-json>\n[{"version":"1.0","createSurface":{"surfaceId":"w49","catalogId":"',
        SAAS_UNIVERSAL_CATALOG_ID_V10,
        '","components":[{"id":"root","component":"Text","text":"Hi"}]}}]\n</a2ui-json>\n后续建议如下。',
    ]
    emitted_deltas: list[str] = []
    for ev in [
        TextMessageStartEvent(type=EventType.TEXT_MESSAGE_START, message_id="m1", role="assistant"),
        *[
            TextMessageContentEvent(type=EventType.TEXT_MESSAGE_CONTENT, message_id="m1", delta=c)
            for c in chunks
        ],
        TextMessageEndEvent(type=EventType.TEXT_MESSAGE_END, message_id="m1"),
    ]:
        for out_ev in tag_filter.process(ev):
            if out_ev.type == EventType.TEXT_MESSAGE_CONTENT:
                emitted_deltas.append(out_ev.delta)
    joined = "".join(emitted_deltas)
    assert "<a2ui-json>" not in joined
    assert "createSurface" not in joined
    assert "先把手里的事实整理给你看一下:" in joined
    assert "后续建议如下。" in joined

    # 3. Verify hybrid/prompt AG-UI stream & /conversations/{id}/messages do not leak <a2ui-json>
    _app, client = app_client
    _app_data, app_headers, user_headers = await _bootstrap_app_and_user(client, "a2ui-v1-strip")
    agent = await _app_client_post_agent(
        client,
        app_headers,
        {
            "slug": "a2ui-v1-hybrid",
            "name": "A2UI 1.0 Hybrid",
            "model_provider": "mock",
            "model_name": "mock-adk-model",
            "config": {
                "a2ui": {"enabled": True, "mode": "hybrid"}
            },
        },
    )
    cap_resp = await client.get(f"/v1/agents/{agent['id']}/agui/capabilities", headers=user_headers)
    assert cap_resp.status_code == 200
    assert cap_resp.json()["custom"]["a2ui"]["protocolVersion"] == "1.0"

    conv_resp = await client.post(
        "/v1/conversations",
        headers=user_headers,
        json={"agent_id": agent["id"], "title": "A2UI Strip Test"},
    )
    assert conv_resp.status_code == 201
    conv_id = conv_resp.json()["id"]

    # Send prompt-mode run via /v1/conversations/{id}/runs with forwarded_props
    run_resp = await client.post(
        f"/v1/conversations/{conv_id}/runs?stream=true",
        headers={**user_headers, "Accept": "text/event-stream"},
        json={
            "message": "[CALL_A2UI_DASHBOARD] Render weekly snapshot",
            "forwarded_props": {
                "a2ui": {"capabilities": {"1.0": {"supportedCatalogIds": [SAAS_UNIVERSAL_CATALOG_ID_V10]}}}
            },
        },
    )
    assert run_resp.status_code == 200, run_resp.text
    events = [f["data"] for f in parse_sse_frames(run_resp.text) if isinstance(f.get("data"), dict)]
    snaps = [
        e for e in events if e.get("type") == "ACTIVITY_SNAPSHOT" and e.get("activityType") == A2UI_ACTIVITY_TYPE
    ]
    assert len(snaps) >= 1
    assert snaps[-1]["content"]["a2ui_operations"][0]["version"] == "1.0"
    stream_text = "".join(
        e.get("delta", "")
        for e in events
        if e.get("type") == "TEXT_MESSAGE_CONTENT"
    )
    assert "<a2ui-json>" not in stream_text

    # Historical messages endpoint also strips <a2ui-json>
    hist_resp = await client.get(f"/v1/conversations/{conv_id}/messages", headers=user_headers)
    assert hist_resp.status_code == 200
    for m in hist_resp.json():
        if m.get("role") == "assistant" and isinstance(m.get("content"), str):
            assert "<a2ui-json>" not in m["content"]

    # Validate normalized v1.0 ("v1.0" + @catalogId) payload cleanly
    v1_alias_ops = [
        {
            "version": "v1.0",
            "createSurface": {
                "surfaceId": "alias_v1",
                "catalogId": SAAS_UNIVERSAL_CATALOG_ID_V10,
                "components": [
                    {
                        "id": "root",
                        "component": "Text",
                        "@catalogId": SAAS_UNIVERSAL_CATALOG_ID_V10,
                        "text": {"@path": "/msg"},
                    }
                ],
                "dataModel": {"msg": "Hello 1.0"},
            },
        }
    ]
    assert validate_a2ui_operations(v1_alias_ops)["valid"] is True


async def _app_client_post_agent(
    client: httpx.AsyncClient, headers: dict[str, str], body: dict[str, Any]
) -> dict[str, Any]:
    resp = await client.post("/v1/agents", headers=headers, json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()
