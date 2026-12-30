"""Phase 3 tests: Agent capability catalog & declarative App blueprint export/apply."""

from __future__ import annotations

import pytest

from saas_agent.agent_runtime.builtin_tools import BUILTIN_TOOL_REGISTRY


async def _bootstrap_app(client, slug: str = "bp-app", name: str = "Blueprint App") -> dict:
    resp = await client.post("/v1/apps", json={"slug": slug, "name": name})
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_agent_catalog_endpoint_exposes_live_registries_and_schema(app_client) -> None:
    _, client = app_client
    app_data = await _bootstrap_app(client, slug="catalog-app")
    headers = {"X-API-Key": app_data["api_key"]}

    resp = await client.get("/v1/agents/catalog", headers=headers)
    assert resp.status_code == 200, resp.text
    data = resp.json()

    assert data["adk_version"] == "2.0"

    template_ids = {t["id"] for t in data["template_types"]}
    assert template_ids == {
        "llm_assistant",
        "sequential_workflow",
        "parallel_workflow",
        "loop_workflow",
        "graph_workflow",
        "managed_agent",
        "langgraph_agent",
    }

    tool_names = {t["name"] for t in data["builtin_tools"]}
    for reg_name in BUILTIN_TOOL_REGISTRY:
        assert reg_name in tool_names, f"Missing builtin tool '{reg_name}' in catalog"
    assert {"web_search", "code_interpreter", "model_consult"} <= tool_names

    plugin_types = {p["type"] for p in data["plugins"]}
    assert {
        "logging",
        "reflect_retry_tool",
        "runtime_guardrails",
        "exfil_guard",
        "llm_safety_judge",
        "tool_output_pruning",
    } <= plugin_types

    callbacks = data["callbacks"]
    assert "before_agent_callback" in callbacks
    assert "after_agent_callback" in callbacks
    assert "after_model_callback" in callbacks
    assert any(c["name"] == "collect_research_sources" for c in callbacks["after_agent_callback"])

    node_kinds = {n["kind"] for n in data["workflow_node_kinds"]}
    assert {
        "llm_agent",
        "join",
        "router",
        "transform",
        "human_input",
        "escalation_checker",
        "tool",
        "workflow",
        "a2a",
    } == node_kinds

    pattern_ids = {p["id"] for p in data["orchestration_patterns"]}
    assert pattern_ids == {
        "single_agent",
        "sub_agents_tree",
        "workflow_pipeline",
        "registered_agent_delegation",
        "dynamic_subagents",
    }

    preset_ids = {p["id"] for p in data["presets"]}
    assert {"deep_research", "knowledge_rag", "voice_assistant"} <= preset_ids

    props = data["config_schema"].get("properties", {})
    for expected_key in (
        "sub_agents",
        "workflow",
        "a2ui",
        "live",
        "delegation",
        "events_compaction",
        "registered_tool_slugs",
        "knowledge_base_ids",
    ):
        assert expected_key in props, f"Missing '{expected_key}' in config_schema"

    assert len(data["validation_notes"]) >= 5


@pytest.mark.asyncio
async def test_blueprint_dry_run_validates_without_mutating_database(app_client) -> None:
    _, client = app_client
    app_data = await _bootstrap_app(client, slug="dry-run-app")
    headers = {"X-API-Key": app_data["api_key"]}

    blueprint = {
        "schema_version": "1.0",
        "dry_run": True,
        "publish_agents": True,
        "knowledge_bases": [
            {
                "ref": "faq",
                "name": "Product FAQ",
                "description": "Core help docs",
                "documents": [
                    {
                        "title": "Refund Policy",
                        "content": "Full refund within 14 days of purchase.",
                    }
                ],
            }
        ],
        "tools": [
            {
                "slug": "calc-helper",
                "name": "Calculator Helper",
                "kind": "builtin",
                "config": {"tool_name": "calculate_math"},
            }
        ],
        "agents": [
            {
                "slug": "orchestrator",
                "name": "Main Orchestrator",
                "template_type": "llm_assistant",
                "system_instruction": "Route specialized requests to faq-specialist.",
                "enabled_tools": ["list_registered_agents", "call_registered_agent"],
                "plugins": ["runtime_guardrails"],
            },
            {
                "slug": "faq-specialist",
                "name": "FAQ Specialist",
                "template_type": "llm_assistant",
                "system_instruction": "Answer questions strictly from the Product FAQ knowledge base.",
                "knowledge_base_refs": ["faq"],
                "config": {"registered_tool_slugs": ["calc-helper"]},
            },
        ],
        "routines": [
            {
                "name": "daily-summary",
                "agent_slug": "orchestrator",
                "prompt": "Summarize today's open items.",
                "cron_expression": "0 9 * * *",
                "timezone": "UTC",
            }
        ],
    }

    resp = await client.post("/v1/apps/me/blueprint/apply", json=blueprint, headers=headers)
    assert resp.status_code == 200, resp.text
    result = resp.json()
    assert result["dry_run"] is True
    assert result["valid"] is True
    assert result["summary"]["knowledge_bases_created"] == 1
    assert result["summary"]["tools_created"] == 1
    assert result["summary"]["agents_created"] == 2
    assert result["summary"]["routines_created"] == 1
    assert result["summary"]["documents_ingested"] == 0
    assert result["agent_ids_by_slug"] == {}

    # Confirm zero database mutations occurred.
    export_resp = await client.get("/v1/apps/me/blueprint", headers=headers)
    assert export_resp.status_code == 200, export_resp.text
    exported = export_resp.json()
    assert exported["knowledge_bases"] == []
    assert exported["tools"] == []
    assert exported["agents"] == []
    assert exported["routines"] == []


@pytest.mark.asyncio
async def test_blueprint_apply_idempotent_multi_agent_orchestration_and_export(app_client) -> None:
    _, client = app_client
    app_data = await _bootstrap_app(client, slug="apply-app")
    headers = {"X-API-Key": app_data["api_key"]}

    blueprint = {
        "schema_version": "1.0",
        "dry_run": False,
        "publish_agents": True,
        "knowledge_bases": [
            {
                "ref": "policy",
                "name": "Support Policy KB",
                "description": "Support escalation rules",
                "documents": [
                    {
                        "title": "Escalation Guide",
                        "content": "Security incidents escalate immediately to the on-call team.",
                    }
                ],
            }
        ],
        "tools": [
            {
                "slug": "time-tool",
                "name": "UTC Time Tool",
                "kind": "builtin",
                "config": {"tool_name": "get_current_time"},
            }
        ],
        "agents": [
            {
                "slug": "coordinator",
                "name": "Support Coordinator",
                "template_type": "llm_assistant",
                "system_instruction": "Coordinate support queries and delegate to policy_reviewer or policy-specialist.",
                "enabled_tools": ["list_registered_agents", "call_registered_agent"],
                "plugins": ["logging", "runtime_guardrails"],
                "config": {
                    "registered_tool_slugs": ["time-tool"],
                    "sub_agents": [
                        {
                            "name": "policy_reviewer",
                            "description": "Reviews replies against policy.",
                            "instruction": "Search the policy KB before approving.",
                            "knowledge_base_ids": ["ref:policy"],
                            "use_as_tool": True,
                        }
                    ],
                },
            },
            {
                "slug": "policy-specialist",
                "name": "Policy Specialist",
                "template_type": "llm_assistant",
                "system_instruction": "Answer policy questions with citations.",
                "knowledge_base_refs": ["ref:policy"],
            },
        ],
        "routines": [
            {
                "name": "morning-check",
                "agent_slug": "coordinator",
                "prompt": "Check pending policy reviews.",
                "cron_expression": "30 8 * * 1-5",
                "timezone": "UTC",
            }
        ],
    }

    # 1. Initial apply
    r1 = await client.post("/v1/apps/me/blueprint/apply", json=blueprint, headers=headers)
    assert r1.status_code == 200, r1.text
    d1 = r1.json()
    assert d1["dry_run"] is False
    assert d1["summary"]["knowledge_bases_created"] == 1
    assert d1["summary"]["tools_created"] == 1
    assert d1["summary"]["agents_created"] == 2
    assert d1["summary"]["routines_created"] == 1
    assert d1["summary"]["documents_ingested"] == 1
    assert set(d1["agent_ids_by_slug"].keys()) == {"coordinator", "policy-specialist"}

    coord_id = d1["agent_ids_by_slug"]["coordinator"]
    kb_id = d1["knowledge_bases"][0]["id"]
    assert kb_id

    # Seed document is searchable.
    search_resp = await client.post(
        f"/v1/knowledge-bases/{kb_id}/search",
        json={"query": "security incidents escalate", "top_k": 3},
        headers=headers,
    )
    assert search_resp.status_code == 200, search_resp.text
    assert len(search_resp.json()) >= 1

    # Export matches provisioned resources and contains no secrets.
    exp_resp = await client.get("/v1/apps/me/blueprint", headers=headers)
    assert exp_resp.status_code == 200, exp_resp.text
    exported = exp_resp.json()
    assert len(exported["knowledge_bases"]) == 1
    assert exported["knowledge_bases"][0]["document_count"] == 1
    assert len(exported["tools"]) == 1
    assert len(exported["agents"]) == 2
    assert len(exported["routines"]) == 1
    assert exported["routines"][0]["agent_slug"] == "coordinator"
    coord_exported = next(a for a in exported["agents"] if a["slug"] == "coordinator")
    assert coord_exported["version"] == 1
    assert coord_exported["published_version"] == 1
    assert coord_exported["config"]["sub_agents"][0]["knowledge_base_ids"] == [kb_id]

    # 2. Re-apply identical blueprint -> 100% unchanged, no version bump.
    r2 = await client.post("/v1/apps/me/blueprint/apply", json=blueprint, headers=headers)
    assert r2.status_code == 200, r2.text
    d2 = r2.json()
    assert d2["summary"]["knowledge_bases_unchanged"] == 1
    assert d2["summary"]["tools_unchanged"] == 1
    assert d2["summary"]["agents_unchanged"] == 2
    assert d2["summary"]["routines_unchanged"] == 1
    assert all(a["version"] == 1 for a in d2["agents"])

    # 3. Update one agent's system_instruction -> only that agent bumps version.
    updated_bp = {**blueprint}
    updated_bp["agents"] = [
        {**blueprint["agents"][0], "system_instruction": "Updated coordinator prompt v2."},
        blueprint["agents"][1],
    ]
    r3 = await client.post("/v1/apps/me/blueprint/apply", json=updated_bp, headers=headers)
    assert r3.status_code == 200, r3.text
    d3 = r3.json()
    assert d3["summary"]["agents_updated"] == 1
    assert d3["summary"]["agents_unchanged"] == 1
    coord_res = next(a for a in d3["agents"] if a["key"] == "coordinator")
    spec_res = next(a for a in d3["agents"] if a["key"] == "policy-specialist")
    assert coord_res["version"] == 2
    assert coord_res["published_version"] == 2
    assert spec_res["version"] == 1

    # 4. Soft-delete coordinator and re-apply -> cleanly reactivates and republishes.
    del_resp = await client.delete(f"/v1/agents/{coord_id}", headers=headers)
    assert del_resp.status_code == 204
    r4 = await client.post("/v1/apps/me/blueprint/apply", json=updated_bp, headers=headers)
    assert r4.status_code == 200, r4.text
    d4 = r4.json()
    assert d4["summary"]["agents_updated"] == 1
    coord_reactivated = next(a for a in d4["agents"] if a["key"] == "coordinator")
    assert coord_reactivated["id"] == coord_id
    assert coord_reactivated["version"] == 3
    assert coord_reactivated["published_version"] == 3

    get_coord = await client.get(f"/v1/agents/{coord_id}", headers=headers)
    assert get_coord.status_code == 200


@pytest.mark.asyncio
async def test_blueprint_apply_atomicity_validation_errors_and_security(app_client, monkeypatch) -> None:
    app, client = app_client
    monkeypatch.setattr(app.state.settings, "allow_private_mcp_urls", False)
    app_a = await _bootstrap_app(client, slug="sec-app-a")
    app_b = await _bootstrap_app(client, slug="sec-app-b")
    headers_a = {"X-API-Key": app_a["api_key"]}
    headers_b = {"X-API-Key": app_b["api_key"]}

    # End-user JWT and delegated App API Key must be forbidden (403).
    tok_resp = await client.post(
        "/v1/apps/users/exchange-token",
        json={"external_sub": "end-user-1", "create_if_missing": True},
        headers=headers_a,
    )
    assert tok_resp.status_code == 200, tok_resp.text
    user_jwt = tok_resp.json()["access_token"]
    for bad_headers in (
        {"Authorization": f"Bearer {user_jwt}"},
        {"X-API-Key": app_a["api_key"], "X-User-Sub": "end-user-1"},
    ):
        assert (await client.get("/v1/apps/me/blueprint", headers=bad_headers)).status_code == 403
        assert (
            await client.post(
                "/v1/apps/me/blueprint/apply",
                json={"agents": []},
                headers=bad_headers,
            )
        ).status_code == 403

    # Failing blueprints must reject AND roll back earlier KB/tool writes in the same payload.
    failing_cases = [
        # Unknown registered tool slug
        {
            "knowledge_bases": [{"name": "Atomic KB 1"}],
            "agents": [
                {
                    "slug": "bad-reg-tool",
                    "name": "Bad",
                    "config": {"registered_tool_slugs": ["nonexistent-tool"]},
                }
            ],
        },
        # Unknown builtin tool typo
        {
            "knowledge_bases": [{"name": "Atomic KB 2"}],
            "agents": [
                {
                    "slug": "bad-builtin-tool",
                    "name": "Bad",
                    "enabled_tools": ["get_curent_time_typo"],
                }
            ],
        },
        # Unknown plugin
        {
            "knowledge_bases": [{"name": "Atomic KB 3"}],
            "agents": [
                {
                    "slug": "bad-plugin",
                    "name": "Bad",
                    "plugins": ["not_a_real_plugin"],
                }
            ],
        },
        # Unknown KB ref
        {
            "knowledge_bases": [{"name": "Atomic KB 4"}],
            "agents": [
                {
                    "slug": "bad-kb-ref",
                    "name": "Bad",
                    "knowledge_base_refs": ["ref:missing"],
                }
            ],
        },
        # SSRF private URL on MCP server tool
        {
            "knowledge_bases": [{"name": "Atomic KB 5"}],
            "tools": [
                {
                    "slug": "ssrf-mcp",
                    "name": "SSRF MCP",
                    "kind": "mcp_server",
                    "config": {"url": "http://127.0.0.1:9999/mcp", "transport": "streamable_http"},
                }
            ],
        },
        # Invalid routine cron
        {
            "knowledge_bases": [{"name": "Atomic KB 6"}],
            "agents": [{"slug": "good-ag", "name": "Good"}],
            "routines": [
                {
                    "name": "bad-cron",
                    "agent_slug": "good-ag",
                    "prompt": "Run",
                    "cron_expression": "not a cron",
                }
            ],
        },
        # Routine referencing unknown agent_slug
        {
            "knowledge_bases": [{"name": "Atomic KB 7"}],
            "agents": [{"slug": "only-ag", "name": "Only"}],
            "routines": [
                {
                    "name": "orphan-routine",
                    "agent_slug": "missing-agent",
                    "prompt": "Run",
                    "cron_expression": "0 9 * * *",
                }
            ],
        },
    ]

    for idx, bad_bp in enumerate(failing_cases):
        resp = await client.post("/v1/apps/me/blueprint/apply", json=bad_bp, headers=headers_a)
        assert resp.status_code in (400, 403, 422), f"Case {idx} unexpectedly returned {resp.status_code}: {resp.text}"

    # Verify zero partial writes leaked into App A.
    exp_a = await client.get("/v1/apps/me/blueprint", headers=headers_a)
    assert exp_a.status_code == 200
    assert exp_a.json()["knowledge_bases"] == []
    assert exp_a.json()["tools"] == []
    assert exp_a.json()["agents"] == []
    assert exp_a.json()["routines"] == []

    # Cross-App isolation: App A applies an agent; App B export stays empty.
    ok_resp = await client.post(
        "/v1/apps/me/blueprint/apply",
        json={"agents": [{"slug": "app-a-agent", "name": "App A Agent"}]},
        headers=headers_a,
    )
    assert ok_resp.status_code == 200, ok_resp.text

    exp_b = await client.get("/v1/apps/me/blueprint", headers=headers_b)
    assert exp_b.status_code == 200
    assert exp_b.json()["agents"] == []
